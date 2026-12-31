"""toolchain.py — the compiler of a kernel, kept with its snapshot (kpatch-build)

A patch has to be compiled by the compiler that built the kernel
(build.check_compiler()).  A host that is kept for years gets another one
with an update.  'snapshot --compiler' therefore copies the one of the
build into the archive, in a directory of its own of the build directory:

    kpb-compiler/bin/NAME        a shell script under the name the compile
                                 commands use (cc, clang); starts
    kpb-compiler/usr/bin/...     the compiler, with
    kpb-compiler/usr/lib/...     the shared libraries it loads, and
    .../usr/lib/clang/VERSION/   the headers that come with it

It finds the last by its own place, and the libraries by LD_LIBRARY_PATH,
which only the script sets, for the compiler alone.  Not taken: the C
library and the loader, which belong to the kernel of the host they run
on and go on running the programs of older releases.

Only clang can be taken so: gcc is many programs that find each other by
the paths they were built with.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import re
import shutil
import subprocess

from . import elf

DIR = "kpb-compiler"

# The C library in its parts, the loader and what the kernel maps.
HOST_LIBS = re.compile(r"(ld-|ld\.so|linux-(vdso|gate)|\[vdso\]|"
                       r"lib(c|m|sys|thr|pthread|dl|rt|util|resolv|"
                       r"c\.musl.*)\.so)")
_LDD = re.compile(r"\s*(\S+) => (.*?)(?: \(0x[0-9a-f]+\))?\s*\Z")

SCRIPT = """\
#!/bin/sh
# The compiler of the kernel in this build directory: kpatch-build snapshot
d=${0%%/*}/..
LD_LIBRARY_PATH=$d/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
export LD_LIBRARY_PATH
exec "$d/usr/bin/%s" "$@"
"""


class ToolchainError(ValueError):
    pass


def word_at(argv):
    """Where the compiler is in a compile command."""
    return 1 if len(argv) > 1 and os.path.basename(argv[0]) == "ccache" \
        else 0


def _ask(argv, env, what):
    try:
        p = subprocess.run(argv, env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True)
    except (OSError, ValueError) as e:
        raise ToolchainError("%s: %s" % (argv[0], getattr(
            e, "strerror", None) or e))
    if p.returncode != 0:
        raise ToolchainError("%s: cannot tell %s: %s" % (
            " ".join(argv), what, (p.stderr or p.stdout).strip()[-500:] or
            "exit status %d" % p.returncode))
    return p.stdout


def libraries(exe, env):
    """{name: path} of the shared libraries that the program loads, but
    for those of the host (HOST_LIBS)."""
    try:
        f = elf.ElfFile(exe)
        static = f.section(".interp") is None
        f.close()
    except (elf.ElfError, OSError) as e:
        raise ToolchainError("%s is no program that can be taken along (%s)"
                             % (exe, e))
    if static:
        return {}
    libs = {}
    for line in _ask(["ldd", exe], env, "the libraries of %s" %
                     exe).splitlines():
        m = _LDD.match(line)
        if m is None or HOST_LIBS.match(os.path.basename(m.group(1))):
            continue
        name, path = os.path.basename(m.group(1)), m.group(2)
        if not os.path.isabs(path) or not os.path.isfile(path):
            raise ToolchainError("%s needs %s, which is not there" %
                                 (exe, name))
        libs[name] = path
    return libs


def _put(src, dst):
    """A copy with the times and the mode of the file; another name for
    the same file where that can be, since these are large."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    src = os.path.realpath(src)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def take(argv, env, where):
    """Put the compiler of the command argv into where, a new directory;
    returns (the word of the command that names it, the script and all the
    files, as paths in where)."""
    word = argv[word_at(argv)]
    found = shutil.which(word, path=env.get("PATH", os.defpath))
    if found is None:
        raise ToolchainError("the compiler %s is not there" % word)
    exe = os.path.realpath(found)
    try:
        said = _ask([found, "--version"], env, "its version")
        if "clang" not in said:
            raise ToolchainError("%s is not clang: only clang can be taken "
                                 "along" % found)
        libs = libraries(exe, env)
        res = _ask([found, "-print-resource-dir"], env,
                   "where its headers are").strip()
        inc = os.path.join(res, "include")
        if not os.path.isabs(res) or not os.path.isdir(inc):
            raise ToolchainError("%s: no headers in %s" % (found, res))
        # Under the name it is called by: clang takes the target from one
        # like x86_64-unknown-freebsd15.0-clang.
        run = os.path.join(where, "usr", "bin", os.path.basename(word))
        lib = os.path.join(where, "usr", "lib")
        own = os.path.join(lib, "clang", os.path.basename(res))
        _put(exe, run)
        for name, path in sorted(libs.items()):
            _put(path, os.path.join(lib, name))
        for part in ("include", "share"):
            top = os.path.join(res, part)
            for d, _subdirs, names in os.walk(top, followlinks=True):
                for n in names:
                    p = os.path.join(d, n)
                    if os.path.isfile(p):
                        _put(p, os.path.join(own, os.path.relpath(p, res)))
        script = os.path.join(where, "bin", os.path.basename(word))
        os.makedirs(os.path.dirname(script))
        with open(script, "w") as fh:
            fh.write(SCRIPT % os.path.basename(word))
        os.chmod(script, 0o755)
        # It has to find in where all that was put there.
        lenv = dict(env, LD_LIBRARY_PATH=lib)
        for name, path in sorted(libraries(run, lenv).items()):
            if os.path.dirname(os.path.realpath(path)) != \
                    os.path.realpath(lib):
                raise ToolchainError(
                    "%s would load %s, not the copy of it" % (run, path))
        res = _ask([script, "-print-resource-dir"], env,
                   "where its headers are").strip()
        if os.path.realpath(res) != os.path.realpath(own):
            raise ToolchainError("the copy of %s looks for its headers in "
                                 "%s" % (found, res))
    except OSError as e:
        raise ToolchainError("%s: %s" % (e.filename, e.strerror or e))
    files = []
    for d, _subdirs, names in os.walk(where):
        files += [os.path.relpath(os.path.join(d, n), where) for n in names]
    return word, os.path.relpath(script, where), sorted(files)
