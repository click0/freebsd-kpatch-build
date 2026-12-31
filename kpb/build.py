"""build.py — drive the full build of a live patch on a FreeBSD host (kpatch-build)

Pipeline:
  1. apply the source patch to the kernel tree;
  2. find the objects the patched files go into and how each of them is
     compiled: from the meta files of a kernel built in meta mode
     (bmeta.py), else by asking make(1) in the kernel build directory
     what is now out of date ("make -n"); the same two ways for the
     objects of the modules built with the kernel, whose build
     directories lie under 'modules' there;
  3. compile those files with the same command plus -ffunction-sections
     -fdata-sections, once patched and once (after reverting) original;
  4. compare the object pairs (diff.py) and extract changed code (extract.py);
  5. generate metadata and build the module with buildpatch.mk.

The source tree is always reverted, and file timestamps restored, even when a
step fails.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import concurrent.futures
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from . import (a64, bmeta, diff, elf, extract, layout, macros, members, meta,
               module, patchmap, snapshot, toolchain)
from .kernel import (KernelError, KernelImage, ModuleImage, OtherModules,
                     REQUEST_PATH, comment_strings)

COMPILERS = re.compile(r"(^|/)(cc|c\+\+|clang(\+\+)?(-\d+)?|gcc\d*|"
                       r"(x86_64|aarch64)-[\w.-]+-(cc|gcc|clang))$")
DROP_WITH_ARG = {"-MF", "-MT", "-MQ", "-o"}
DROP_FLAGS = {"-MD", "-MMD", "-MP", "-Werror"}
EXTRA_FLAGS = ["-ffunction-sections", "-fdata-sections", "-Wno-error"]
# Flags that begin as those that ask for debug information do.
NOT_DEBUG = ("-g0", "-gz", "-gline-tables-only", "-g1")
ALWAYS_REBUILT = {"vers.c"}
# Sources that are never linked: genassym.sh and genoffset.sh make headers
# of the sizes of their symbols (assym.inc, ia32_assym.h, offset.inc, ...),
# which tell assembly code, and inline functions, the layout of structures.
GENASSYM = re.compile(r"(genassym|genoffset)\.c$")
ASSYM_PART = re.compile(r"(sign|w[0-3])$")
KERNEL = extract.KERNEL
# The modules of a kernel are built by a make of their own, in
# sys/modules, with their objects under 'modules' of the kernel's build
# directory.
MODULES_TARGET = "modules-all"
MODULES_DIR = "modules"
SUBDIR_MARK = re.compile(r"^===> (\S+) \(all\)\s*$")
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)


class BuildError(Exception):
    pass


class Stopped(BaseException):
    """A signal asked the build to end.  Not an error of the build:
    nothing that handles one of those and goes on may keep it."""

    def __init__(self, signum):
        BaseException.__init__(self, "stopped by signal %d" % signum)
        self.signum = signum


# The signals that end a build: the one of the keyboard, which Python
# raises as KeyboardInterrupt, and those that would end the process
# with the tree still patched.
STOP_SIGNALS = [getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP")
                if hasattr(signal, n)]


class held:
    """Nothing ends the build in here: a patch(1) that is ended halfway,
    or one whose end is not written down, leaves a tree that the way
    back does not fit.  The signals wait (also for the commands started
    in here, which take the mask over) and come when it is left."""

    def __enter__(self):
        self.old = None
        if hasattr(signal, "pthread_sigmask"):
            self.old = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
        return self

    def __exit__(self, *exc):
        if self.old is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, self.old)
        return False


class Stops:
    """While the tree is patched, SIGTERM and SIGHUP end the build as an
    error does, with the sources and their timestamps put back first,
    not the process where it stands.  Only the first one: a second
    must not end the way back.  A signal that is ignored stays so."""

    def __init__(self):
        self.old = {}
        self.stopping = threading.Event()

    def begin(self):
        if threading.current_thread() is not threading.main_thread():
            return              # handlers are the main thread's
        for num in STOP_SIGNALS:
            if num == signal.SIGINT:
                continue
            if signal.getsignal(num) is signal.SIG_DFL:
                self.old[num] = signal.signal(num, self.handler)

    def handler(self, signum, _frame):
        if not self.stopping.is_set():
            self.stopping.set()
            raise Stopped(signum)

    def end(self):
        while self.old:
            num, old = self.old.popitem()
            signal.signal(num, old)


def log(msg):
    print("kpatch-build: " + msg, file=sys.stderr, flush=True)


def run(argv, cwd=None, env=None, capture=False):
    try:
        p = subprocess.run(argv, cwd=cwd, env=env, check=False,
                           stdout=subprocess.PIPE if capture else None,
                           stderr=subprocess.PIPE if capture else None,
                           universal_newlines=True)
    except OSError as e:
        raise BuildError("%s: %s" % (argv[0], e))
    if p.returncode != 0:
        err = (p.stderr or "").strip()[-2000:] if capture else ""
        raise BuildError("command failed (%d): %s\n%s" %
                         (p.returncode, " ".join(shlex.quote(a) for a in argv),
                          err))
    return p.stdout if capture else None


# -- patch handling ----------------------------------------------------------

def patched_files(patch_path, strip, removed=False):
    """Files a patch changes or adds; with removed, also those it
    deletes."""
    files = []
    for old, path, _hunks in patchmap.walk(patchmap.read_text(patch_path)):
        if path == "/dev/null":
            if not removed or old in (None, "/dev/null"):
                continue
            path = old
        name = patchmap.stripped(path, strip)
        if name not in files:
            files.append(name)
    return files


class TreeLocks:
    """One build at a time in a tree: while the patch of one is in it,
    another would compile that patch into its own objects.  The next one
    waits.  A file system that has no locks is left as it is."""

    def __init__(self):
        self.fds = []

    def take(self, dirs):
        # In one order for all, so that two builds with two trees each do
        # not wait for one another.
        for d in sorted({os.path.realpath(d) for d in dirs}):
            fd = os.open(d, os.O_RDONLY)
            self.fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log("waiting for another kpatch-build that works in %s" % d)
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                pass

    def release(self):
        while self.fds:
            os.close(self.fds.pop())


def no_backups():
    """The option that keeps patch(1) from leaving FILE.orig in the tree,
    or from writing over one that is there.  FreeBSD's makes one of each
    file it patches, GNU's of a file with a hunk that has moved; neither
    knows the option of the other."""
    try:
        said = subprocess.run(["patch", "--version"], check=False,
                              stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,
                              universal_newlines=True).stdout
    except OSError:
        said = ""                       # the real call tells the user
    return ["--no-backup-if-mismatch"] if "GNU patch" in said else \
        ["-V", "none"]


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


class SourcePatch:
    """Applies patches to the tree and guarantees the revert."""

    def __init__(self, srcdir, patches, strip):
        self.srcdir = srcdir
        self.patches = patches
        self.strip = strip
        self.applied = []
        self.mtimes = {}
        self.files = []         # every file the patches touch
        self.texts = {}         # file -> before and after them (check())
        self.raws = {}          # the same, as bytes
        self.rewritten = {}     # file -> what the patches made of it
        self.quiet = no_backups()
        for p in patches:
            for f in patched_files(p, strip, removed=True):
                full = os.path.join(srcdir, f)
                if full not in self.files:
                    self.files.append(full)
                if os.path.exists(full) and full not in self.mtimes:
                    st = os.stat(full)
                    self.mtimes[full] = (st.st_atime_ns, st.st_mtime_ns)

    def _patch(self, p, reverse=False, dry=False, where=None):
        argv = ["patch", "-p%d" % self.strip, "-s", "-f", "-N", "-d",
                where or self.srcdir] + self.quiet + [
                "-i", os.path.abspath(p)]
        if reverse:
            argv.insert(1, "-R")
        if dry:
            argv.insert(1, "--dry-run")
        run(argv, capture=True)

    def check(self):
        """Whether the patches apply, one after the other: a later one may
        change what an earlier one has made.  Tried on copies, which also
        tell what the patches make of each file."""
        with tempfile.TemporaryDirectory(prefix="kpb-check.") as tmp:
            for full in self.files:
                to = os.path.join(tmp, os.path.relpath(full, self.srcdir))
                os.makedirs(os.path.dirname(to), exist_ok=True)
                if os.path.exists(full):
                    shutil.copy(full, to)
            for p in self.patches:
                try:
                    self._patch(p, where=tmp)
                except BuildError as e:
                    try:
                        self._patch(p, reverse=True, dry=True)
                    except BuildError:
                        pass
                    else:
                        # What a build that was killed leaves behind.
                        raise BuildError(
                            "%s is in the sources of %s already: take it "
                            "out (patch -R) and build again what was built "
                            "from them since" % (p, self.srcdir))
                    raise BuildError("%s does not apply to %s%s: %s" % (
                        p, self.srcdir,
                        " with the patches before it"
                        if p != self.patches[0] else "", e))
            for full in self.files:
                there = os.path.join(tmp, os.path.relpath(full, self.srcdir))
                if os.path.exists(full) and os.path.exists(there):
                    real = os.path.realpath(full)
                    self.texts[real] = (patchmap.read_text(full),
                                        patchmap.read_text(there))
                    self.raws[real] = (read_bytes(full), read_bytes(there))

    def line_context(self, path):
        """The patchmap.LineContext of a source file that the patches
        change, or None."""
        texts = self.texts.get(os.path.realpath(path))
        return None if texts is None else patchmap.LineContext(*texts)

    def apply(self):
        for p in self.patches:
            with held():
                self._patch(p)
                self.applied.append(p)
        # bmake compares times in whole seconds: a file patched in the
        # second in which its object was made would look no newer than
        # the object, and make -n would leave it out (a module built
        # right before the patch).  The patched files are dated in the
        # next second; restore_times() gives them their own times back.
        ahead = int(time.time()) + 1
        with held():
            for f in self.files:
                try:
                    st = os.stat(f)
                except FileNotFoundError:
                    continue
                if st.st_mtime < ahead:
                    os.utime(f, ns=(st.st_atime_ns, ahead * 10 ** 9))

    def rewrite(self, path, data):
        """Other contents for a file that the patches are in, until the
        revert, which begins by putting back what they made of it."""
        with held():
            self.rewritten.setdefault(path, self.raws[path][1])
            with open(path, "wb") as fh:
                fh.write(data)

    def revert(self):
        while self.rewritten:
            with held():
                path = next(iter(self.rewritten))
                with open(path, "wb") as fh:
                    fh.write(self.rewritten[path])
                del self.rewritten[path]
        while self.applied:
            with held():
                self._patch(self.applied.pop(), reverse=True)

    def restore_times(self):
        with held():
            for path, (atime, mtime) in self.mtimes.items():
                if os.path.exists(path):
                    os.utime(path, ns=(atime, mtime))
        # Objects are untouched, so make(1) sees the tree as before.


# -- compile command discovery ----------------------------------------------

class CompileCmd:
    def __init__(self, src, obj, argv, cwd=None):
        self.src = src
        self.obj = obj
        self.argv = argv
        self.cwd = cwd          # where it runs: the line's last 'cd'
        self.module = None      # the .ko the object is part of, if any
        self.external = False   # of a module built outside the kernel build

    @property
    def target(self):
        """The name of what the object is part of, as records have it."""
        return os.path.basename(self.module) if self.module else KERNEL

    def variant(self, out, sections=True):
        """The command with another output; sections=False leaves the
        code as the build's own command compiles it."""
        argv = []
        skip = False
        for a in self.argv:
            if skip:
                skip = False
                continue
            if a in DROP_WITH_ARG:
                skip = True
                continue
            if a in DROP_FLAGS or a.startswith(("-MF", "-MT", "-MQ")):
                continue
            argv.append(a)
        if not sections or not self.src.endswith(".c"):
            return argv + ["-Wno-error", "-o", out]
        # The debug information says how structures are laid out
        # (layout.py); -g changes nothing of the code.
        if not any(a.startswith("-g") and a not in NOT_DEBUG for a in argv):
            argv.append("-g")
        return argv + EXTRA_FLAGS + ["-o", out]


SEPARATORS = (";", "&&", "||", "|", "&")


def shell_commands(line, cwd):
    """The simple commands of one shell line, as (directory, argv).  A
    'cd DIR' moves the commands after it, to the end of the line or of
    the subshell it stands in.  Enough for the lines make runs, not a
    shell parser: quotes are undone first, so a quoted ';' at the end of
    a word is taken for a real one."""
    try:
        toks = shlex.split(line)
    except ValueError:
        return []
    out, cur, stack = [], [], []

    def end():
        nonlocal cwd
        if cur:
            out.append((cwd, list(cur)))
            if cur[0] == "cd" and len(cur) == 2:
                cwd = os.path.normpath(os.path.join(cwd, cur[1]))
            del cur[:]

    for t in toks:
        while not cur and t[:1] == "(":
            stack.append(cwd)
            t = t[1:]
        tail = []
        while len(t) > 1 and (t[-1] == ";" or (t[-1] == ")" and
                                               len(stack) > tail.count(")"))):
            tail.insert(0, t[-1])
            t = t[:-1]
        for w in [t] + tail:
            if w in SEPARATORS:
                end()
            elif w == ")" and stack and (tail or not cur or t == ")"):
                end()
                cwd = stack.pop()
            elif w:
                cur.append(w)
    end()
    return out


def split_commands(line):
    return [argv for _cwd, argv in shell_commands(line, os.curdir)]


def parse_make_n(output, objdir, start=None):
    """Extract compile commands from 'make -n' output.  start: where
    make ran, when that is not objdir (a directory of a module)."""
    result = {}
    objdir = os.path.normpath(objdir)
    start = objdir if start is None else os.path.normpath(start)
    for line in output.splitlines():
        # A line is one shell: 'cd DIR && cc -c file.c' compiles in DIR.
        for cwd, argv in shell_commands(line, start):
            ci = 0
            if os.path.basename(argv[0]) == "ccache":
                ci = 1
            if len(argv) <= ci or not COMPILERS.search(argv[ci]):
                continue
            if "-c" not in argv:
                continue
            srcs = [a for a in argv if a.endswith((".c", ".S", ".s"))
                    and not a.startswith("-")]
            if len(srcs) != 1:
                continue
            src = srcs[0]
            if not os.path.isabs(src):
                src = os.path.normpath(os.path.join(cwd, src))
            obj = None
            if "-o" in argv[:-1]:
                obj = argv[argv.index("-o") + 1]
            if not obj:
                obj = os.path.splitext(os.path.basename(src))[0] + ".o"
            if cwd != objdir:
                # Named as make names it: by its place in objdir.
                full = os.path.normpath(os.path.join(cwd, obj))
                obj = os.path.relpath(full, objdir) \
                    if full.startswith(objdir + os.sep) else full
            result[obj] = CompileCmd(src, obj, argv, cwd)
    return result


def make_argv(args):
    """The make(1) command; bmake with FreeBSD's share/mk on other hosts."""
    return shlex.split(getattr(args, "make", None) or "make")


def discover(objdir, target, env, make=("make",)):
    out = run(list(make) + ["-n", target], cwd=objdir, env=env,
              capture=True)
    return parse_make_n(out, objdir)


def submake(line, cwd):
    """What a line of 'make -n modules-all' would run for the modules:
    'cd SYSDIR/modules; MAKEOBJDIRPREFIX=... VAR=value ... make all'.
    Returns (directory, variables, argv), or None for another line."""
    for d, argv in shell_commands(line, cwd):
        env, i = {}, 0
        while i < len(argv):
            m = ASSIGNMENT.match(argv[i])
            if m is None:
                break
            env[m.group(1)] = m.group(2)
            i += 1
        if "MAKEOBJDIRPREFIX" in env and i < len(argv):
            return d, env, argv[i:]
    return None


def module_file(moddir):
    """The module that the objects of a module's build directory are
    linked into."""
    kos = sorted(glob.glob(os.path.join(glob.escape(moddir), "*.ko")))
    if len(kos) != 1:
        raise BuildError("%s in %s; build the modules of the kernel first"
                         % ("no module" if not kos else "%d modules" %
                            len(kos), moddir))
    return kos[0]


def discover_modules(objdir, env, make=("make",)):
    """The compile commands of the modules built with the kernel that
    are now out of date, like discover(): every command with the module
    its object is part of.  The kernel's make only prints the make it
    would run in sys/modules; that one is asked in its turn ('-n'), and
    names each directory before the commands it would run there."""
    objdir = os.path.normpath(objdir)
    if not os.path.isdir(os.path.join(objdir, MODULES_DIR)):
        return {}
    out = run(list(make) + ["-n", MODULES_TARGET], cwd=objdir, env=env,
              capture=True)
    result = {}
    for line in out.splitlines():
        sub = submake(line, objdir)
        if sub is None:
            continue
        top, variables, argv = sub
        prefix = variables["MAKEOBJDIRPREFIX"]
        out2 = run(argv + ["-n"], cwd=top, env=dict(env, **variables),
                   capture=True)
        moddir, lines = None, []

        def flush():
            if moddir is None or not lines:
                return
            cmds = parse_make_n("\n".join(lines), objdir, moddir)
            if cmds:
                ko = module_file(moddir)
                for c in cmds.values():
                    c.module = ko
                result.update(cmds)

        for l2 in out2.splitlines():
            m = SUBDIR_MARK.match(l2)
            if m is None:
                lines.append(l2)
                continue
            flush()
            # make's object directory: the prefix, then the full path of
            # the source directory.
            moddir = prefix + os.path.normpath(os.path.join(top, m.group(1)))
            lines = []
        flush()
    return result


def external_modules(dirs, env, make=("make",), margs=()):
    """Modules built outside the kernel build (a port, a driver of one's
    own): for the directory of each one's Makefile, where its make puts
    the objects.  Returns [(source directory, build directory)]."""
    found = []
    for d in dirs:
        if not os.path.isdir(d):
            raise BuildError("--module-dir %s: no such directory" % d)
        out = run(list(make) + list(margs) + ["-V", ".OBJDIR"], cwd=d,
                  env=env, capture=True).strip()
        mobj = os.path.normpath(os.path.join(d, out)) if out else ""
        if not mobj or not os.path.isdir(mobj):
            raise BuildError("--module-dir %s: make does not say where "
                             "its objects are (make -V .OBJDIR: %r)" %
                             (d, out))
        if mobj in (m for _d, m in found):
            raise BuildError("--module-dir %s: the build directory %s is "
                             "that of another module" % (d, mobj))
        found.append((d, mobj))
    return found


def discover_external(mods, objdir, env, make=("make",), margs=()):
    """The compile commands of those modules that are now out of date,
    as discover_modules() gives them: make is asked in the directory of
    each module's Makefile, with the arguments its build was given."""
    result = {}
    for d, mobj in mods:
        out = run(list(make) + list(margs) + ["-n"], cwd=d, env=env,
                  capture=True)
        cmds = parse_make_n(out, objdir, mobj)
        if cmds:
            ko = module_file(mobj)
            for c in cmds.values():
                c.module = ko
            result.update(cmds)
    return result


def module_dirs(objdir):
    """The build directories of the modules built with the kernel: those
    under 'modules' of objdir that hold a module or its objects."""
    top = os.path.join(objdir, MODULES_DIR)
    found = []
    for d, subdirs, names in os.walk(top):
        subdirs.sort()
        if any(n.endswith((".ko", ".o", ".o" + bmeta.SUFFIX))
               for n in names):
            found.append(d)
            del subdirs[:]
    return found


def discover_meta(objdir, files, modules=True, external=None, unread=None):
    """The same answer from the meta files of a kernel built in meta mode
    (bmeta.py): the compile commands of the objects that depend on one of
    files (the files a patch touches), as bmake ran them, without a look
    at any timestamp of the sources.  With modules, also those of the
    modules built with the kernel, each with its module, as
    discover_modules() gives them.  external: the build directories of
    modules built outside the kernel build; then only those are looked
    at.  unread: a list for the files that no object reads, which are
    reported here otherwise.  Raises bmeta.MetaError when the meta files
    cannot tell, and BuildError for what no way of asking would make
    right."""
    objdir = os.path.normpath(objdir)
    real = bmeta.Resolver()
    want = {real(objdir, f): f for f in files}
    cmds, generated, incomplete = {}, [], []
    direct, used = set(), set()

    def one_directory(where):
        """The targets of one directory of the build: objdir, or the
        directory of a module."""
        rwhere = os.path.realpath(where)
        hits = []
        for m in bmeta.scan(where):
            if real(m.cwd, ".") != rwhere:
                raise bmeta.MetaError("%s was written in %s" %
                                      (m.path, m.cwd))
            # Named as make names it: by its place in objdir, or by its
            # path where it is not there (parse_make_n()).
            name = os.path.normpath(os.path.join(where, m.target))
            if name.startswith(objdir + os.sep):
                name = os.path.relpath(name, objdir)
            cc = parse_make_n("\n".join(m.shell_commands()), objdir,
                              where).get(name)
            deps = m.reads
            if deps is None and cc is not None:
                deps = bmeta.read_depend(
                    os.path.join(where, ".depend." + m.target), m.cwd)
            known = set(m.mentions())
            if deps is not None:
                known |= deps
            hit = sorted(want[r] for r in {real(*d) for d in known}
                         if r in want)
            if cc is None:
                if hit and m.target not in ALWAYS_REBUILT:
                    generated.append("%s (from %s)" % (name, hit[0]))
                continue
            direct.add(real(m.cwd, cc.src))
            if deps is None and \
                    os.path.basename(cc.src) not in ALWAYS_REBUILT:
                incomplete.append(name)
            if not hit:
                continue
            used.update(hit)
            obj = os.path.join(where, m.target)
            if m.reads is not None and os.path.exists(obj) and \
                    os.stat(obj).st_mtime_ns > os.stat(m.path).st_mtime_ns:
                raise bmeta.MetaError(
                    "%s is newer than its meta file; was the kernel "
                    "rebuilt without meta mode?" % obj)
            hits.append(cc)
            cmds[name] = cc
        return hits

    if external is None:
        one_directory(objdir)
        moddirs = module_dirs(objdir) if modules else []
    else:
        moddirs = list(external)
    for moddir in moddirs:
        try:
            hits = one_directory(moddir)
        except bmeta.NoMeta:
            raise bmeta.MetaError("the module in %s was not built in meta "
                                  "mode" % moddir)
        if hits:
            ko = module_file(moddir)
            for cc in hits:
                cc.module = ko
    if generated:
        raise BuildError("the patch changes what the build generates other "
                         "files from, not supported: %s" %
                         ", ".join(sorted(generated)))
    if incomplete and any(r not in direct for r in want):
        raise bmeta.MetaError(
            "no dependency data for %s (neither filemon data nor a .depend "
            "file)" % incomplete[0])
    for f in files:
        if f in used or not os.path.exists(f):
            continue
        if unread is not None:
            unread.append(f)
        else:
            log("note: no object of the %s reads %s" %
                ("modules" if external is not None else "kernel or "
                 "its modules" if moddirs else "kernel", f))
    return cmds


def select_depend(cmds, objdir, files):
    """Of the commands that make -n printed in a build directory unpacked
    from the snapshot of a kernel built without meta mode (those of every
    object: none is there), the commands of the objects that read one of
    files (the files a patch touches), as the .depend files the compiler
    wrote tell: the answer of discover_meta() without meta files.
    BuildError where the .depend files cannot tell."""
    objdir = os.path.normpath(objdir)
    real = bmeta.Resolver()
    want = {real(objdir, f): f for f in files}
    found, used, direct, unknown = {}, set(), set(), []
    for name in sorted(cmds):
        c = cmds[name]
        where = c.cwd or objdir
        obj = os.path.normpath(os.path.join(objdir, name))
        try:
            deps = bmeta.read_depend(os.path.join(
                os.path.dirname(obj), ".depend." + os.path.basename(obj)),
                where)
        except bmeta.MetaError as e:
            raise BuildError(str(e))
        src = real(where, c.src)
        direct.add(src)
        if deps is None:
            unknown.append(name)
            deps = set()
        hit = ({src} | {real(*d) for d in deps}) & set(want)
        if hit:
            used |= hit
            found[name] = c
    if unknown and any(r not in direct for r in want):
        raise BuildError(
            "no .depend file for %s: without meta files nothing tells "
            "whether it reads %s" % (unknown[0], ", ".join(
                sorted(want[r] for r in want if r not in direct))))
    for r in sorted(want):
        f = want[r]
        if r in used or not os.path.exists(f):
            continue
        if not f.endswith((".c", ".h")):
            raise BuildError(
                "no object reads %s, as their .depend files tell: the "
                "build may make other files from it, which a snapshot "
                "without meta files cannot tell; not supported" % f)
        log("note: no object of the kernel or its modules reads %s" % f)
    return found


# -- compiler identity --------------------------------------------------------

def compiler_version(cc_argv, env):
    out = run(cc_argv + ["--version"], env=env, capture=True)
    first = out.splitlines()[0] if out else ""
    m = re.search(r"clang version (\d+\.\d+\.\d+)", first)
    if m:
        return ("clang", m.group(1)), first
    m = re.search(r"(\d+\.\d+\.\d+)", first)
    return (("gcc", m.group(1)) if m else None), first


# Flags that select the compiler and its target, which come along for
# --version and for the object of compiler_marks().  Each also comes as
# two arguments: the kernel's commands say '-target x86_64-...'.
SELECTING = ("-target", "--target", "--sysroot", "-B")


def compiler_argv(cmd):
    """Compiler part of a compile command (keeps ccache/target flags)."""
    argv = list(cmd.argv)
    i = 1 if os.path.basename(argv[0]) == "ccache" else 0
    cc = argv[i:i + 1]
    rest = argv[i + 1:]
    k = 0
    while k < len(rest):
        a = rest[k]
        if a in SELECTING and k + 1 < len(rest):
            cc += rest[k:k + 2]
            k += 2
            continue
        if a.startswith(SELECTING):
            cc.append(a)
        k += 1
    return cc


def with_compiler(cmds, word, run):
    """Have the compile commands that name their compiler with word start
    run instead."""
    for c in cmds:
        i = toolchain.word_at(c.argv)
        if c.argv[i] == word:
            c.argv = [run] + c.argv[i + 1:]


def compiler_env(env, run):
    """The environment in which make takes run for the compiler: by its
    name, or in place of the one that buildenv has put into CC."""
    env = dict(env, CCACHE_DISABLE="1", PATH=os.pathsep.join(
        [os.path.dirname(run), env.get("PATH", os.defpath)]))
    try:
        argv = shlex.split(env.get("CC", ""))
    except ValueError as e:
        raise BuildError("CC in the environment: %s" % e)
    if argv:
        env["CC"] = " ".join(shlex.quote(a) for a in [run] + argv[
            toolchain.word_at(argv) + 1:])
    return env


def compiler_of_build(objdir, how, make, env):
    """The compile command that says which compiler built the kernel in
    objdir: one of its meta files, or what make has for CC."""
    if how == "meta":
        try:
            for m in bmeta.scan(objdir):
                for c in parse_make_n("\n".join(m.shell_commands()), objdir,
                                      objdir).values():
                    if c.src.endswith(".c"):
                        return c
        except bmeta.MetaError as e:
            raise BuildError(str(e))
        raise BuildError("no meta file of %s has a compile command" % objdir)
    argv = shlex.split(run(list(make) + ["-V", "CC"], cwd=objdir, env=env,
                           capture=True))
    if not argv:
        raise BuildError("%s -V CC says nothing in %s" % (" ".join(make),
                                                          objdir))
    return CompileCmd("", "", argv, objdir)


def take_compiler(objdir, make, where):
    """Copy the compiler of the kernel in objdir into the directory where
    and make sure that the copy is that compiler; what snapshot.save()
    wants to know of it."""
    env = dict(os.environ, CCACHE_DISABLE="1")
    kimg = KernelImage(kernel_image_path(objdir))
    cmd = compiler_of_build(objdir, snapshot.commands_of(objdir), make, env)
    tree = os.path.join(where, toolchain.DIR)
    os.mkdir(tree)
    taken = toolchain.take(cmd.argv, env, tree)
    with_compiler([cmd], taken[0], os.path.join(tree, taken[1]))
    check_compiler(kimg, cmd, env, os.path.join(where, "ident"))
    return tree, taken


IDENT_SOURCE = "int kpb_ident;\n"


def compiler_marks(cc_argv, env, workdir):
    """What the compiler writes into the .comment of an object it makes:
    the strings the .comment of a kernel holds of the compiler that
    built it.  Linux's kpatch-build compares the two the same way."""
    os.makedirs(workdir, exist_ok=True)
    src = os.path.join(workdir, "kpb-ident.c")
    obj = os.path.join(workdir, "kpb-ident.o")
    with open(src, "w") as fh:
        fh.write(IDENT_SOURCE)
    run(cc_argv + ["-c", "-o", obj, src], cwd=workdir, env=env,
        capture=True)
    try:
        return comment_strings(elf.ElfFile(obj))
    except elf.ElfError as e:
        raise BuildError("%s: %s" % (obj, e))


def check_compiler(kimg, cmd, env, workdir):
    """The compiler of cmd must be the one that built the kernel: of its
    version, and writing what the kernel's .comment has of its compiler.
    Another build of the same version (another vendor's, another
    revision) can make other code from the same source."""
    cc = compiler_argv(cmd)
    ver, line = compiler_version(cc, env)
    kvers = kimg.compiler_versions()
    if not kvers:
        log("warning: kernel image has no .comment; compiler not verified")
        return
    advice = ("Different inlining decisions can silently leave old code "
              "in place.  Build inside 'make buildenv' of the same tree, "
              "or pass --skip-compiler-check if you know what you are "
              "doing.")
    if ver not in kvers:
        raise BuildError(
            "compiler mismatch: kernel built with %s, current compiler is "
            "'%s'.  %s" % (", ".join("%s %s" % v for v in sorted(kvers)),
                           line, advice))
    try:
        marks = compiler_marks(cc, env, workdir)
    except BuildError as e:
        raise BuildError("the compiler '%s' made no object that tells "
                         "what it writes into .comment (%s); pass "
                         "--skip-compiler-check to compare its version "
                         "only" % (line, str(e).strip()))
    if not marks:
        log("warning: the compiler writes no .comment; only its version "
            "was compared")
        return
    kids = kimg.compiler_ids
    other = [m for m in marks if m not in kids]
    if other:
        raise BuildError(
            "compiler mismatch: the kernel was built by %s, the current "
            "compiler writes '%s': %s %s of another build.  %s" % (
                " and ".join("'%s'" % k for k in kids
                             if KernelImage.ident_version(k) == ver)
                or "another compiler", other[0], ver[0], ver[1], advice))


def running_build_id():
    try:
        out = subprocess.run(["sysctl", "-n", "kern.build_id"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.strip().lower() or None


# -- the pipeline -------------------------------------------------------------

class Asked:
    """One build that is asked for its compile commands: that of the
    kernel (with the modules built with it), or the make of the modules
    built outside it."""

    def __init__(self, name, where, how, from_meta, from_make):
        self.name = name            # for messages
        self.where = where          # its build directories
        self.how = how              # "auto", "meta" or "make"
        self.from_meta = from_meta  # before the patches are applied
        self.from_make = from_make  # with the patches applied
        self.unread = None          # files no object reads (meta files)
        self.cmds = None            # {object: CompileCmd}, once known


def output_names(cmds):
    """{object: file name} for the copies compiled here: the object's
    own name, with a number in front when the kernel and a module, or
    two modules, have an object of that name."""
    names, taken = {}, set()
    for i, c in enumerate(cmds):
        name = os.path.basename(c.obj)
        if name in taken:
            name = "%d_%s" % (i, name)
        taken.add(name)
        names[c.obj] = name
    return names


# __DATE__ and __TIME__ of every compile of one run, unless the build
# was given its own: the original and the patched objects of a source
# that uses them must not differ by the second in which each was made.
EPOCH = str(int(time.time()))

# __DATE__ and __TIME__ as the compiler writes them ("Dec 20 2026",
# "22:14:26").
STAMP = re.compile(rb"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
                   rb"[ 123][0-9] [0-9]{4}|[0-2][0-9]:[0-5][0-9]:[0-6][0-9]")


def compile_all(cmds, outdir, objdir, env, jobs, sections=True, stop=None,
                include=None):
    """Compile some commands into a directory: {object: the file made}.
    include: a header for every C source to begin with."""
    os.makedirs(outdir, exist_ok=True)
    names = output_names(cmds)
    env = dict(os.environ if env is None else env)
    env.setdefault("SOURCE_DATE_EPOCH", EPOCH)

    def one(c):
        if stop is not None and stop.stopping.is_set():
            # The pool is left only when every command given to it is
            # over: those not begun yet must not hold the way back up.
            raise BuildError("stopped")
        out = os.path.join(outdir, names[c.obj])
        argv = c.variant(out, sections)
        if include is not None and c.src.endswith(".c"):
            argv += ["-include", include]
        run(argv, cwd=c.cwd or objdir, env=env, capture=True)
        return out

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        return dict(zip([c.obj for c in cmds], ex.map(one, cmds)))


def macro_values(cmds, names, outdir, objdir, env, jobs, stop=None):
    """{object: macros.values()} of the C sources of some commands, for the
    tree as it is.  A source that cannot be asked has none: a warning is all
    that depends on it."""
    cmds = [c for c in cmds if c.src.endswith(".c")]
    if not names or not cmds:
        return {}
    os.makedirs(outdir, exist_ok=True)
    files = output_names(cmds)

    def one(c):
        if stop is not None and stop.stopping.is_set():
            raise BuildError("stopped")
        base = os.path.join(outdir, os.path.splitext(files[c.obj])[0])
        with open(base + ".c", "w") as fh:
            fh.write(macros.probe(c.src, names))
        argv = [base + ".c" if a.endswith(".c") and not a.startswith("-")
                else a for a in c.variant(base + ".i", False) if a != "-c"]
        try:
            run(argv + ["-E", "-P", "-w"], cwd=c.cwd or objdir, env=env,
                capture=True)
            text = read_bytes(base + ".i").decode("utf-8", "replace")
        except (BuildError, OSError) as e:
            return e
        os.unlink(base + ".i")          # as long as all its headers
        return macros.values(text)

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        got = dict(zip([c.obj for c in cmds], ex.map(one, cmds)))
    failed = sorted(o for o, v in got.items() if not isinstance(v, dict))
    if failed:
        said = str(got[failed[0]]).strip().splitlines()
        log("note: the values of macros in %s are not known: %s" % (
            listed(failed), next((t for t in said if "error:" in t),
                                 said[-1])))
    return {o: v for o, v in got.items() if isinstance(v, dict)}


def warn_of_macros(diffs, cmds, before, after):
    """Tell of the macros that have another value in the new code, once for
    the kernel and for each module.  diffs: those of cmds, in their
    order."""
    found = {}                  # target -> (TUDiff, {name: values}, files)
    for d, c in zip(diffs, cmds):
        if not d.has_changes:
            continue
        got = macros.moved(before.get(c.obj, {}), after.get(c.obj, {}))
        if got:
            _d, known, files = found.setdefault(d.target, (d, {}, []))
            for name, was, now in got:
                known.setdefault(name, (was, now))
            files.append(d.srcfile)
    for d, known, files in found.values():
        d.warnings.append(macros.other_values(known, files))


# What a build may add to an object, or lay down otherwise, after the
# compiler made it: ctfconvert(1) appends its section, writes the symbol
# table and its strings again and can drop the debug information.
NOT_CODE = (".debug", ".SUNW_ctf", ".ctf", ".llvm_addrsig")
LAYOUT_TYPES = frozenset((elf.SHT_NULL, elf.SHT_SYMTAB, elf.SHT_STRTAB,
                          elf.SHT_RELA, elf.SHT_GROUP,
                          elf.SHT_LLVM_ADDRSIG))


def object_parts(path):
    """What an object holds, as [(section, type, contents, loaded)]: its
    sections but NOT_CODE and LAYOUT_TYPES, then the relocations of each
    of them, by what they name, and the symbols it defines."""
    ef = elf.ElfFile(path)
    kept = [s for s in ef.sections if s.type not in LAYOUT_TYPES and
            not s.name.startswith(NOT_CODE)]
    index = {s.index: s.name for s in kept}

    def place(sym):
        return index.get(sym.shndx, sym.shndx if sym.shndx == elf.SHN_UNDEF
                         or sym.shndx >= elf.SHN_LORESERVE else "?")
    parts = [(s.name, s.type, s.data if s.type != elf.SHT_NOBITS
              else s.size, s.is_alloc) for s in kept]
    parts += [("the relocations of " + s.name, elf.SHT_RELA,
               [(r.offset, r.type, r.addend, ef.symbols[r.sym].name,
                 place(ef.symbols[r.sym]), ef.symbols[r.sym].value)
                for r in ef.relas_for(s.index)], s.is_alloc) for s in kept]
    parts.append(("the symbols", elf.SHT_SYMTAB, sorted(
        (y.name, y.bind, y.type, y.value, y.size, str(place(y)))
        for y in ef.symbols if y.name and y.shndx != elf.SHN_UNDEF and
        y.type != elf.STT_FILE), True))
    return parts


def same_code(a, b, stamped=None):
    """The names of the sections in which two objects differ, debug
    information aside (it holds the path of the output); none for two
    compiles of one source with one command.  A section that is not
    loaded and differs only in a date and time of the build
    (__DATE__ and __TIME__, as __FBSDID() with them puts into
    .comment) does not count; the names of those, and of loaded
    sections that differ only so, go into stamped."""
    pa, pb = object_parts(a), object_parts(b)
    if [x[:2] for x in pa] != [x[:2] for x in pb]:
        return ["the list of sections"]
    res = []
    for x, y in zip(pa, pb):
        if x[2] == y[2]:
            continue
        if isinstance(x[2], bytes) and \
                STAMP.sub(b"?", x[2]) == STAMP.sub(b"?", y[2]):
            if stamped is not None:
                stamped.append(x[0])
            if not x[3]:
                continue
        res.append(x[0])
    return res


def assembly_names(path):
    """What an object of GENASSYM tells: {name: the sizes of the symbols
    that spell its value}."""
    res = {}
    for y in elf.ElfFile(path).symbols:
        if y.name and y.type == elf.STT_OBJECT and \
                y.shndx != elf.SHN_UNDEF:
            name = ASSYM_PART.sub("", y.name)
            res.setdefault(name, []).append((y.name, y.size))
    return {k: sorted(v) for k, v in res.items()}


def settle_assembly(cmds, orig, patched):
    """The commands without those of assembly sources and of GENASSYM.
    make builds all of the former again when a header changes that one of
    the latter reads; they are out of it when both sources of the tree
    give the same.  An error if they do not: there is no way to patch
    them."""
    left = []
    same = 0
    for c in cmds:
        a, b = orig[c.obj], patched[c.obj]
        if GENASSYM.search(c.src):
            na, nb = assembly_names(a), assembly_names(b)
            names = sorted(n for n in set(na) | set(nb)
                           if na.get(n) != nb.get(n))
            if names:
                raise BuildError(
                    "the patch changes the layout of structures that "
                    "assembly code or inline functions know from %s (%s): "
                    "not supported" % (os.path.basename(c.src),
                                       listed(names)))
        elif not c.src.endswith(".c"):
            if same_code(a, b):
                raise BuildError(
                    "the patch changes the code of %s through a header: "
                    "assembly is not supported" % c.src)
            same += 1
        else:
            left.append(c)
    if same:
        log("%d assembly object(s) stay as they are" % same)
    return left


def other_functions(path, image):
    """The functions of an object, compiled as the build of the kernel
    compiles it, whose code in the kernel (or in the module; image) is
    not that: names, in the object's order.  Only what the linker fills
    in is left out of the comparison.  A function that cannot be told
    from another of its name is not looked at, nor a weak one, which
    another file's may stand in for."""
    ef = elf.ElfFile(path)
    arm64 = ef.e_machine == elf.EM_AARCH64
    files = [s.name for s in ef.symbols if s.type == elf.STT_FILE]
    res = []
    for sym in ef.symbols:
        if sym.type != elf.STT_FUNC or not sym.name or not sym.size or \
                sym.shndx in (elf.SHN_UNDEF, elf.SHN_XINDEX) or \
                sym.shndx >= elf.SHN_LORESERVE or sym.bind == elf.STB_WEAK:
            continue
        try:
            _pos, there = image.find(sym.name, files[0] if files else None,
                                     want_local=sym.local)
        except KernelError:
            if not image.matches(sym.name):
                res.append(sym.name)
            continue
        code = image.code(there)
        if code is None:
            continue
        mine = bytearray(ef.sec(sym.shndx).data[sym.value:sym.value +
                                                sym.size])
        code = bytearray(code)
        if len(mine) != len(code):
            res.append(sym.name)
            continue
        for r in ef.relas_for(sym.shndx):
            at = r.offset - sym.value
            if not 0 <= at < sym.size:
                continue
            wide = a64.WIDE_RELOCS if arm64 else (elf.R_X86_64_64,
                                                  elf.R_X86_64_PC64)
            first, last = at, at + (8 if r.type in wide else 4)
            if not arm64 and r.type in elf.RELAXABLE_GOT_RELOCS:
                first = max(at - 3, 0)      # the instruction may be another
            for code_ in (mine, code):
                code_[first:last] = bytes(len(code_[first:last]))
        if mine != code:
            res.append(sym.name)
    return res


def listed(names, n=4):
    return ", ".join(names[:n]) + (" and %d more" % (len(names) - n)
                                   if len(names) > n else "")


def check_external(built, again):
    """The object of a module built outside the kernel build against what
    its source gives with the commands of its make now.  The tool cannot
    see which arguments that build was given, and with others (or with
    sources changed since) the new code would not be the module's code
    with the patch in it."""
    stamped = []
    other = same_code(built, again, stamped)
    if other and set(other) <= set(stamped):
        raise BuildError(
            "%s differs from what its source gives with the commands "
            "of this make only in a date and time of its build (%s, "
            "__DATE__ or __TIME__): build the module with "
            "SOURCE_DATE_EPOCH set, and the patch with the same "
            "value" % (built, ", ".join(other)))
    if other:
        raise BuildError(
            "%s is not what its source gives with the commands of "
            "this make (%s differ%s): rebuild the module, or give "
            "the arguments its make was given (--module-make-arg)" % (
                built, listed(other), "s" if len(other) == 1 else ""))
    if stamped:
        log("%s: %s differ%s only in a date and time of the build "
            "(__DATE__, __TIME__), which no code reads" % (
                built, ", ".join(stamped),
                "s" if len(stamped) == 1 else ""))


def check_in_tree(src, built, again, image, what):
    """The same for an object of the kernel build: again is what its
    source in the tree gives now.  A tree that has changed since the
    kernel was built (an update, another fix) would put those changes
    into the patch as well, where nobody has asked for them: the diff
    of the two compiles shows only the functions, not what else is new
    in them.  image: the kernel, or the module (what: its name)."""
    stamped = []
    names = other_functions(again, image)
    if names:
        said = "%s of %s not the code that this source gives now" % (
            listed(["%s()" % n for n in names]),
            what + (" is" if len(names) == 1 else " are"))
    else:
        # No object: a build directory from a snapshot, which has
        # compared the sources themselves.
        if not os.path.isfile(built):
            return
        other = [n for n in same_code(built, again, stamped)
                 if n not in stamped]
        if not other:
            return
        said = "%s differ%s in %s and in what this source gives now" % (
            listed(other), "s" if len(other) == 1 else "", built)
    raise BuildError(
        "%s: %s.  The tree is not the one that was built, or the build had "
        "other options; the patch would carry those differences too.  Take "
        "the sources the kernel was built from, or build and boot a new "
        "kernel (--skip-build-check builds the patch anyway)" % (src, said))


def built_path(c, objdir):
    """Where the build left the object of a command."""
    return c.obj if os.path.isabs(c.obj) else os.path.join(objdir, c.obj)


def newer_sources(cmds, sps, objdir):
    """The sources newer than their objects that no patch touches: make
    builds their objects again because the tree has changed since."""
    mine = {os.path.realpath(os.path.join(sp.srcdir, f))
            for sp in sps for f in sp.files}
    res = []
    for c in cmds:
        try:
            if os.path.realpath(c.src) not in mine and \
                    os.stat(c.src).st_mtime > \
                    os.stat(built_path(c, objdir)).st_mtime:
                res.append(c.src)
        except OSError:
            continue
    return sorted(res)


def check_same_build(cmds, images, kimg, workdir, objdir, env, jobs):
    """Whether the sources, compiled as the build does it, still give
    the code that is patched: see check_external(), check_in_tree().
    cmds: the commands of the objects to check."""
    cmds = [c for c in cmds if not c.external or
            os.path.isfile(built_path(c, objdir))]
    again = compile_all(cmds, os.path.join(workdir, "asbuilt"), objdir,
                        env, jobs, False)
    for c in cmds:
        built = built_path(c, objdir)
        try:
            if c.external:
                check_external(built, again[c.obj])
            else:
                check_in_tree(c.src, built, again[c.obj],
                              images.get(c.module, kimg),
                              c.target if c.module else "the kernel")
        except elf.ElfError as e:
            raise BuildError("%s: %s" % (built, e))


def finalize_command():
    """Command line that runs 'kpatch-build finalize' with this Python."""
    tool = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "kpatch-build")
    return "%s %s finalize" % (shlex.quote(sys.executable), shlex.quote(tool))


def obj_hooks_of(args):
    """{module: {"coming": function, "going": function, "check": function,
    "cancel": function}} from the --obj-coming, --obj-going, --obj-check and
    --obj-cancel arguments (MODULE.ko=FUNC)."""
    res = {}
    for h in module.OBJHOOK_NAMES + module.OBJCHECK_NAMES:
        for item in getattr(args, "obj_" + h, None) or ():
            obj, sep, fn = item.partition("=")
            if not sep or not obj or not fn:
                raise BuildError("--obj-%s %r: MODULE.ko=FUNC expected" %
                                 (h, item))
            if h in res.setdefault(obj, {}):
                raise BuildError("--obj-%s given twice for %s" % (h, obj))
            res[obj][h] = fn
    return res


def check_replace(kimg, buildpatch):
    """A cumulative patch (--replace) is a set flag that only kernel/ of
    this repository knows and only the tool's own writer sets."""
    if buildpatch:
        raise BuildError("--replace cannot be used with --buildpatch: "
                         "buildpatch(8) writes no set flags")
    side = kimg.live_patch_side
    if side != "livepatch":
        raise BuildError("--replace needs a kernel with 'options "
                         "LIVEPATCH' (kernel/ of kpatch-build); this one "
                         "has %s" % ("the upstream code, which has no "
                                     "cumulative patches" if side else
                                     "no live-patching code"))


def check_per_thread(kimg, buildpatch, extractions=()):
    """A set that is switched thread by thread (--per-thread) is one
    more thing only kernel/ of this repository has; and each of its
    functions must start in a way that allows it."""
    if buildpatch:
        raise BuildError("--per-thread cannot be used with --buildpatch: "
                         "buildpatch(8) writes no set flags")
    side = kimg.live_patch_side
    if side != "livepatch":
        raise BuildError("--per-thread needs a kernel with 'options "
                         "LIVEPATCH' (kernel/ of kpatch-build); this one "
                         "has %s" % ("the upstream code, which switches "
                                     "all threads at once" if side else
                                     "no live-patching code"))
    bad = ["'%s' %s" % (f.name, f.per_thread_problem)
           for x in extractions for f in x.funcs if f.per_thread_problem]
    if bad:
        raise BuildError("--per-thread: the kernel cannot switch these "
                         "thread by thread: %s" % "; ".join(bad))


def check_targets(kimg, buildpatch):
    """A patch for a module, like a cumulative one, is something only
    kernel/ of this repository takes."""
    if buildpatch:
        raise BuildError("a patch for a module cannot be built with "
                         "--buildpatch: the upstream code patches only "
                         "the kernel (--only kernel leaves the modules "
                         "out)")
    side = kimg.live_patch_side
    if side != "livepatch":
        raise BuildError("a patch for a module needs a kernel with "
                         "'options LIVEPATCH' (kernel/ of kpatch-build); "
                         "this one has %s (--only kernel leaves the "
                         "modules out)" % (
                             "the upstream code, which patches only the "
                             "kernel" if side else "no live-patching code"))


# kern_livepatch.c: what asks the hooks for a module that can refuse.
_HAS_CHECKS = "livepatch_objhooks_check"


# The hooks of a patch call this one of kernel/.
_HAS_STATES = "livepatch_state_prev"


def states_of(args):
    """[(name, version)] of the --state options: NAME=VERSION, or NAME for
    version 1."""
    res = []
    for given in getattr(args, "state", None) or ():
        name, eq, version = given.partition("=")
        if eq and not re.match(r"[0-9]+\Z", version):
            raise BuildError("--state %s: not NAME=VERSION, a number from 1 "
                             "on" % given)
        res.append((name, int(version) if eq else 1))
    try:
        return module.check_states(res)
    except module.ModuleError as e:
        raise BuildError("--state: %s" % e)


def check_state_side(kimg, buildpatch):
    """Whether the kernel compares the states of a patch with those of the
    patches it replaces."""
    if buildpatch:
        raise BuildError("--state cannot be used with --buildpatch: "
                         "buildpatch(8) writes no such records")
    if kimg.live_patch_side != "livepatch" or \
            not kimg.matches(_HAS_STATES):
        raise BuildError("--state needs a kernel with 'options LIVEPATCH' "
                         "(kernel/ of kpatch-build); this one has %s" % (
                             "an older version of it"
                             if kimg.live_patch_side == "livepatch"
                             else "none"))


def check_module_hooks(kimg, obj_hooks):
    """Hooks for a module that can refuse, and the argument of all of them,
    came with one version of kernel/."""
    if kimg.matches(_HAS_CHECKS):
        return
    for obj in sorted(obj_hooks):
        for h in module.OBJCHECK_NAMES:
            if obj_hooks[obj].get(h):
                raise BuildError("--obj-%s for %s: the kernel has an older "
                                 "version of kernel/ of kpatch-build, whose "
                                 "hooks for a module cannot refuse" % (h,
                                                                       obj))
    log("warning: the kernel has an older version of kernel/ of "
        "kpatch-build, which does not give the hooks for a module that "
        "module: their argument is no pointer there")


# kern_livepatch.c: what reads the list of static data of a patch, and what
# has a class of drivers look for its methods again.
_HAS_DATA = "livepatch_read_data"
_HAS_TABLES = "livepatch_kobj_forget"


def check_data(kimg, buildpatch, per_thread=False, extractions=None):
    """Static data that a patch changes (--change-data) is written by
    kernel/ of this repository only."""
    if buildpatch:
        raise BuildError("--change-data cannot be used with --buildpatch: "
                         "buildpatch(8) writes no records of data")
    side = kimg.live_patch_side
    if side != "livepatch" or not kimg.matches(_HAS_DATA):
        raise BuildError("--change-data needs a kernel with 'options "
                         "LIVEPATCH' (kernel/ of kpatch-build); this one "
                         "has %s" % (
                             "an older version of that code, which changes "
                             "no data" if side == "livepatch" else
                             "the upstream code, which changes no data"
                             if side else "no live-patching code"))
    tables = sorted({r.table for x in extractions or () for r in x.data
                     if r.table})
    if tables and not kimg.matches(_HAS_TABLES):
        raise BuildError("--change-data %s: the kernel has an older version "
                         "of kernel/ of kpatch-build, which cannot give a "
                         "driver another table of methods" % tables[0])
    if per_thread and extractions is not None and \
            not any(x.funcs for x in extractions):
        raise BuildError("--per-thread: the patch changes data and no "
                         "function; data changes for every thread at once")


def check_chosen(diffs, chosen):
    """Every name of --change-data is that of data the patch changes."""
    there = {c.name for d in diffs for c in d.data + d.tables}
    failed = {n for n in chosen
              if any("'%s'" % n in e for d in diffs for e in d.errors)}
    left = sorted(set(chosen) - there - failed)
    if left:
        raise BuildError("--change-data %s: the patch does not change the "
                         "first value of static data of that name%s" % (
                             left[0], "" if not there else
                             " (it does that of %s)" %
                             ", ".join(sorted(there))))


def check_layouts(found, allowed):
    """Every name of --layout-ok is that of a structure with another
    layout."""
    there = {layout.plain(f.name) for f in found}
    left = sorted({layout.plain(n) for n in allowed} - there)
    if left:
        raise BuildError("--layout-ok %s: the patch does not change the "
                         "layout of a structure of that name%s" % (
                             left[0], "" if not there else " (it does that "
                             "of %s)" % ", ".join(sorted(there))))


def check_variables(kimg, extractions):
    """The kernel has some room for the per-CPU variables of all modules
    together, and some for their VNET variables."""
    for set_name, what, var in (
            ("set_pcpu", "per-CPU", "pcpu_entry_modspace"),
            ("set_vnet", "VNET", "vnet_entry_modspace")):
        align = extract.COPY_ALIGN[set_name]
        need = sum(-(-v.size // align) * align for x in extractions
                   for v in x.variables if v.set == set_name)
        if not need:
            continue
        room = [s.size for s in kimg.matches(var)]
        if not room:
            raise BuildError("the kernel has no room for %s variables of a "
                             "module (no '%s')" % (what, var))
        if need > max(room):
            raise BuildError("the new %s variables have %d bytes; the kernel "
                             "has %d for those of all modules" %
                             (what, need, max(room)))


def check_limits(kimg, extractions):
    """kernel/ of this repository refuses a module with more records than
    it takes; its message at kldload names no number."""
    check_variables(kimg, extractions)
    if kimg.live_patch_side != "livepatch":
        return
    funcs = sum(len(x.funcs) for x in extractions)
    if funcs > module.MAX_FUNCS:
        raise BuildError("the patch changes %d functions; the kernel side "
                         "takes %d in one module" % (funcs,
                                                     module.MAX_FUNCS))
    relocs = sum(len(x.relocs) for x in extractions)
    if relocs > module.MAX_RELOCS:
        raise BuildError("the patch refers to %d symbols by position; the "
                         "kernel side takes %d in one module" %
                         (relocs, module.MAX_RELOCS))
    places = len(module.data_order(extractions))
    if places > module.MAX_DATA:
        raise BuildError("the patch changes static data in %d places; the "
                         "kernel side takes %d in one module" %
                         (places, module.MAX_DATA))


def check_request_path(kimg, extractions):
    """A switch of all threads at once waits until no thread is in a
    function of the set.  The one that asks for the switch is a thread."""
    bad = sorted({f.name for x in extractions for f in x.funcs
                  if f.obj == KERNEL and f.name in REQUEST_PATH})
    if bad:
        raise BuildError(
            "the thread that enables a patch is in %s itself: %s" % (
                " and ".join("%s()" % n for n in bad),
                "only a switch thread by thread gets past that "
                "(--per-thread)" if kimg.live_patch_side == "livepatch" else
                "this kernel, which switches all threads at once, can never "
                "enable it"))


def own_hooks(extractions, hooks, obj_hooks):
    """obj_hooks with the names the linker knows: a hook that a patch adds
    to a file of several modules is one function for each of them
    (extract.shared_globals())."""
    made = {name for ex in extractions for name in ex.provides}
    names = sorted({t[0] for t in module.targets_of(extractions)} | {KERNEL})
    for fn in hooks.values():
        there = [n for n in names if fn and
                 extract.shared_name(n, fn) in made]
        if there:
            raise BuildError("the hook %s is new in %s; give it to one file "
                             "only" % (fn, " and in ".join(there)))
    return {obj: {h: extract.shared_name(obj, fn)
                  if fn and extract.shared_name(obj, fn) in made else fn
                  for h, fn in fns.items()}
            for obj, fns in (obj_hooks or {}).items()}


def write_module_sources(kmoddir, name, extractions, kimg, hooks, sources,
                         srcdir, objdir, kpath, extra, buildpatch=None,
                         replace=False, replaces=None, obj_hooks=None,
                         per_thread=False, states=()):
    """kpb_meta.c and Makefile; the kernel's record format unless
    buildpatch names buildpatch(8) (then buildpatch.h records)."""
    objs = [x.out_path for x in extractions]
    targets = bool(module.targets_of(extractions))
    if replace:
        check_replace(kimg, buildpatch)
    if per_thread:
        check_per_thread(kimg, buildpatch, extractions)
    else:
        check_request_path(kimg, extractions)
    if states:
        check_state_side(kimg, buildpatch)
    if targets:
        check_targets(kimg, buildpatch)
    data = bool(module.data_order(extractions))
    if data:
        check_data(kimg, buildpatch, per_thread, extractions)
    check_limits(kimg, extractions)
    if obj_hooks and not targets:
        raise BuildError("hooks for %s, but the patch changes no module" %
                         ", ".join(sorted(obj_hooks)))
    if obj_hooks:
        check_module_hooks(kimg, obj_hooks)
    obj_hooks = own_hooks(extractions, hooks, obj_hooks)
    stubs = module.brings_stubs(extractions, kimg.elf.e_machine, per_thread)
    if buildpatch:
        with open(os.path.join(kmoddir, "kpb_meta.c"), "w") as fh:
            fh.write(meta.render_meta_c(name, extractions, hooks, sources))
        with open(os.path.join(kmoddir, "Makefile"), "w") as fh:
            fh.write(meta.render_makefile(
                name, objs, srcdir, objdir, kpath,
                "buildpatch" if buildpatch == "auto" else buildpatch, extra))
        return
    with open(os.path.join(kmoddir, "kpb_meta.c"), "w") as fh:
        fh.write(module.render_meta_c(name, extractions, kimg.build_id,
                                      hooks, sources, replace,
                                      replaces or (), obj_hooks,
                                      per_thread, stubs, states))
    with open(os.path.join(kmoddir, module.RELOCS_LIST), "w") as fh:
        fh.write(module.render_relocs_list(extractions))
    with open(os.path.join(kmoddir, "Makefile"), "w") as fh:
        fh.write(module.render_makefile(name, objs, srcdir,
                                        finalize_command(), extra, targets,
                                        bool(replaces),
                                        module.hook_kinds(obj_hooks),
                                        stubs, data, bool(states)))


def check_module(ko, name, extractions, kimg, per_thread=False, states=()):
    """Read the finished module back and compare it with what was meant."""
    try:
        pm = module.PatchModule(ko)
    except module.ModuleError as e:
        raise BuildError("module check: %s" % e)
    funcs = [f for x in extractions for f in x.funcs]
    relocs = module.reloc_order(extractions)
    problems = []
    if pm.build_id != kimg.build_id:
        problems.append("build-id differs from the kernel's")
    if [st["name"] for st in pm.sets] != [name]:
        problems.append("unexpected sets %r" % [st["name"] for st in pm.sets])
    else:
        got = [(f["old_sym"], f["sympos"], f["old_obj"])
               for f in pm.sets[0]["funcs"]]
        if got != [(f.name, f.sympos, f.obj) for f in funcs]:
            problems.append("function records %r" % got)
    if [(r["sym"], r["sympos"], r["obj"]) for r in pm.relocs] != \
            [(r.real_name, r.sympos, r.obj) for r in relocs]:
        problems.append("relocation records differ")
    if [(r["set"], r["sym"], r["sympos"], r["obj"], r["off"], r["size"],
         bool(r["flags"] & module.DATA_VOP),
         bool(r["flags"] & module.DATA_BYPASS),
         bool(r["flags"] & module.DATA_KOBJ)) for r in pm.data] != \
            [(name, r.name, r.sympos, r.obj, r.off, r.size, r.vop, r.bypass,
              bool(r.table)) for r in module.data_order(extractions)]:
        problems.append("records of static data differ")
    got = [(o["name"], o["funcs"], o["id"]) for o in pm.objs]
    if got != module.targets_of(extractions):
        problems.append("module list %r" % got)
    if [(r["set"], r["name"], r["version"], r["flags"])
            for r in pm.states] != [(name, n, v, 0) for n, v in states]:
        problems.append("states %r" % pm.states)
    want = {r.local_name: i for i, r in enumerate(relocs)}
    if pm.marked != want:
        problems.append("marked symbols %r, expected %r" % (pm.marked, want))
    problems += module.set_problems(pm) + module.stub_problems(pm)
    if pm.stubs is None and \
            module.brings_stubs(extractions, pm.elf.e_machine, per_thread):
        problems.append("no room for stubs")
    if per_thread != any(st["flags"] & module.SET_PERTHREAD
                         for st in pm.sets):
        problems.append("the set is%s marked as switched thread by thread"
                        % ("" if not per_thread else " not"))
    if problems:
        raise BuildError("module check of %s failed: %s" %
                         (ko, "; ".join(problems)))


def find_buildpatch(args, workdir, env):
    if args.buildpatch and args.buildpatch != "auto":
        return os.path.abspath(args.buildpatch)
    found = shutil.which("buildpatch")
    if found:
        return found
    tooldir = os.path.join(args.srcdir, "tools", "tools", "buildpatch")
    if not os.path.isdir(tooldir):
        raise BuildError("buildpatch not found and %s does not exist; is the "
                         "live-patching branch applied to the tree?" % tooldir)
    bpobj = os.path.join(workdir, "buildpatch-obj")
    os.makedirs(bpobj, exist_ok=True)
    benv = dict(env, MAKEOBJDIR=bpobj)
    log("building buildpatch from %s" % tooldir)
    run(make_argv(args) + ["-C", tooldir, "all"], env=benv, capture=True)
    path = os.path.join(bpobj, "buildpatch")
    if not os.path.exists(path):
        raise BuildError("buildpatch build did not produce %s" % path)
    return path


def kernel_image_path(objdir):
    for name in ("kernel.full", "kernel"):
        p = os.path.join(objdir, name)
        if os.path.exists(p):
            return p
    raise BuildError("no kernel.full or kernel in %s; build the kernel "
                     "first" % objdir)


def other_modules(objdir, images, by_data=True):
    """Where the modules are that one of images (their files) may depend
    on: built with the kernel, or next to it."""
    return OtherModules([os.path.join(objdir, MODULES_DIR)] + sorted(
        {os.path.dirname(os.path.abspath(p)) for p in images}), by_data)


MEMBERS_H = "kpb_members.h"
MEMBERS_C = "kpb_members.c"


def check_members(kimg, buildpatch):
    """The members of --keep-layout are kept by kernel/ of this
    repository only."""
    if buildpatch:
        raise BuildError("--keep-layout cannot be used with --buildpatch: "
                         "the members are kept by kernel/ of kpatch-build")
    side = kimg.live_patch_side
    if side != "livepatch" or not kimg.matches(members.HAS_MEMBERS):
        raise BuildError("--keep-layout needs a kernel with 'options "
                         "LIVEPATCH' (kernel/ of kpatch-build); this one "
                         "has %s" % (
                             "an older version of that code, which keeps no "
                             "members beside an object"
                             if side == "livepatch" else
                             "the upstream code, which has no shadow "
                             "variables" if side else
                             "no live-patching code"))


def look_for_uses(cmds, header, objdir, env, jobs, stop):
    """[(command, [members.Error])] of what the compiler says to some
    commands, whose sources are as members.Rewriter has made them."""
    env = dict(env)
    env.setdefault("SOURCE_DATE_EPOCH", EPOCH)

    def one(c):
        if stop is not None and stop.stopping.is_set():
            raise BuildError("stopped")
        cwd = c.cwd or objdir
        argv = [a for a in c.variant(os.devnull, False) if a != "-c"] + \
            members.FLAGS + ["-include", header]
        try:
            p = subprocess.run(argv, cwd=cwd, env=env, check=False,
                               stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE)
        except OSError as e:
            raise BuildError("%s: %s" % (argv[0], e))
        text = p.stderr.decode("latin-1")
        found = members.errors_of(text, cwd)
        if p.returncode != 0 and not found:
            raise BuildError("command failed (%d): %s\n%s" % (
                p.returncode, " ".join(shlex.quote(a) for a in argv),
                text.strip()[-2000:]))
        return found

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        return list(zip(cmds, ex.map(one, cmds)))


def keep_layouts(names, sps, cmds, workdir, objdir, env, jobs, stop):
    """Give the structures of --keep-layout their old definition in the
    patched sources, and write each use of a new member as a call that finds
    it beside its object (members.py).  The sources go back to what the
    patches made of them with SourcePatch.revert().  Returns the
    members.Rewriter and the header that the sources need."""
    ccs = [c for c in cmds if c.src.endswith(".c")]
    if ccs:
        ver, line = compiler_version(compiler_argv(ccs[0]), env)
        if ver is None or ver[0] != "clang":
            raise BuildError("--keep-layout: the uses of a new member are "
                             "found by the messages of clang; the compiler "
                             "is '%s'" % line)
    owners = {path: sp for sp in sps for path in sp.raws}
    # Bytes as characters: the compiler counts columns in bytes, and what
    # is no UTF-8 stays as it is.
    texts = {path: [b.decode("latin-1") for b in sp.raws[path]]
             for path, sp in owners.items()}
    compiled = {os.path.realpath(c.src) for c in ccs}
    header = os.path.join(workdir, MEMBERS_H)
    written = {p: t[1] for p, t in texts.items()}

    def write(rw, finish=lambda t: t):
        for path, src in rw.sources.items():
            text = finish(src.text)
            if text != written[path]:
                owners[path].rewrite(path, text.encode("latin-1"))
                written[path] = text

    def rewrite(peek):
        """(the Rewriter, the errors that are left)."""
        rw = members.Rewriter([members.Source(p, t[1])
                               for p, t in texts.items()], peek)
        for name in names:
            rw.keep(name, {p: t[0] for p, t in texts.items()}, compiled)
        with open(header, "w", encoding="latin-1") as fh:
            fh.write(members.header(rw.members.values()))
        write(rw)
        todo = ccs if rw.wide else \
            [c for c in ccs if os.path.realpath(c.src) in rw.sources]
        if rw.members and peek:
            log("looking for the uses of %s in %d source(s)" % (
                listed(["'%s'" % m.name for _k, m in
                        sorted(rw.members.items())]), len(todo)))
        for _ in range(members.ROUNDS):
            found = look_for_uses(todo, header, objdir, env, jobs, stop)
            errors = [e for _c, es in found for e in es]
            left = rw.step(errors)
            if len(left) == len(errors):
                break
            write(rw)
            todo = [c for c, es in found if es]
        return rw, left

    try:
        rw, left = rewrite(True)
        if left and any(m.reads for m in rw.members.values()):
            # What looks like a value can be the argument of a macro that
            # gives it another one.
            rw, left = rewrite(False)
        if left:
            said = []
            for e in left:
                if members.refused(e) not in said:
                    said.append(members.refused(e))
            raise members.MemberError("the patched sources do not compile "
                                      "with the old layout: %s" % (
                                          "; ".join(said[:4]) + (
                                              "; and %d more" %
                                              (len(said) - 4)
                                              if len(said) > 4 else "")))
        write(rw, members.finished)
    except members.MemberError as e:
        raise BuildError("--keep-layout: %s" % e)
    return rw, header


def member_sizes(rw, paths):
    """{members.Member: bytes} of the members that the new code uses."""
    using = [p for p in paths if b"livepatch_member_" in read_bytes(p)]
    try:
        found = members.sizes(rw.used(), using)
    except members.MemberError as e:
        raise BuildError("--keep-layout: %s" % e)
    for ch in rw.changes:
        for m in ch.members:
            if m not in found:
                log("note: %s: the new member '%s' is used nowhere" % (
                    ch.struct, m.name))
                continue
            log("%s: '%s' (%d byte(s)) is kept beside each object; %d use(s), "
                "%d of them only read it" % (ch.struct, m.name, found[m],
                                             m.uses, m.reads))
        for name in ch.gone:
            log("note: %s keeps '%s', which the patch takes out: in an "
                "object made while the patch is enabled nothing sets it, "
                "and the old code uses it once the patch is disabled" % (
                    ch.struct, name))
    return found


def write_members(kmoddir, found, hooks, extractions):
    """The files of the module that tell the kernel its members; the hooks
    of the module then."""
    own_hooks(extractions, hooks, None)
    with open(os.path.join(kmoddir, MEMBERS_H), "w",
              encoding="latin-1") as fh:
        fh.write(members.header(sorted(found, key=lambda m: m.title)))
    text, hooks = members.hooks_file(found, hooks)
    with open(os.path.join(kmoddir, MEMBERS_C), "w") as fh:
        fh.write(text)
    return hooks


def analyze(pairs, kimg, kmoddir, line_ctx=None, keep_line_only=False,
            touched=None, others=None, chosen=(), layouts=()):
    """pairs: list of (srcfile, orig_obj, patched_obj), with the
    kernel.ModuleImage as a fourth item for an object of a module;
    line_ctx: {patched_obj: patchmap.LineContext}; touched: the
    patchmap.Touched of the patches; others: the kernel.OtherModules
    those modules may depend on; chosen: the names of static data that
    the kernel shall change (--change-data); layouts: those of structures
    that may have another layout (--layout-ok).  Returns report."""
    units, extractions = [], []
    os.makedirs(kmoddir, exist_ok=True)
    for pair in pairs:
        srcfile, o, p = pair[:3]
        target = pair[3] if len(pair) > 3 else None
        oi = diff.ObjInfo(o, srcfile)
        pi = diff.ObjInfo(p, srcfile)
        d = diff.diff_objects(oi, pi, (line_ctx or {}).get(p), touched,
                              chosen)
        if keep_line_only and d.line_only:
            kept, d.line_only = d.line_only, []
            d.changed = sorted(d.changed + kept)
            diff.settle_parts(oi, pi, d)
            d.line_only = kept
            d.kept_line_only = True
        d.target = target.name if target is not None else KERNEL
        units.append((target, d, pi))
    exposed = extract.exposed_statics([(t, d) for t, d, _pi in units])
    shared = extract.shared_globals(units)
    added = extract.added_globals(units)
    for (_t, d, _pi), names in zip(units, extract.wanted_data(units)):
        d.wanted = names
    layout.check([d for _t, d, _pi in units], layouts)
    for target, d, pi in units:
        if not d.has_changes or d.errors:
            continue
        tu = len(extractions)
        out = os.path.join(kmoddir, "kpb_tu%d.o" % tu)
        extractions.append(extract.extract(d, pi, kimg, tu, out, target,
                                           others, exposed, shared, added))
    extract.settle_externals(extractions)
    check_parts([d for _t, d, _pi in units], kimg)
    return [d for _t, d, _pi in units], extractions


def shared_sysctls(diffs):
    """[(name, [kernel or module])] of the new sysctls that several
    objects bring, a file of the kernel and of a module or of two: the
    kernel registers the one it sees first, of the object that comes
    first here, and what a sysctl sets is that object's own copy."""
    where = {}
    for d in diffs:
        for n in d.new_sysctls:
            where.setdefault(n, []).append(getattr(d, "target", KERNEL))
    return sorted((n, w) for n, w in where.items() if len(w) > 1)


_FAIL_POINT = re.compile(r"(?:^|\.)_fail_point_(\w+?)(?:\.\d+)?$")
_LETS_GO = "livepatch_fail_points_gone"     # kern_livepatch.c


def kept_fail_points(diffs, kimg):
    """The names of the fail points (fail(9)) that the patch adds, when
    the kernel does not let go of one that is still set as the patch is
    unloaded: kern_fail.c finds it in a list then, and looks it up."""
    if kimg.matches(_LETS_GO):
        return []
    return sorted({m.group(1) for d in diffs
                   for m in map(_FAIL_POINT.search, d.new_objects) if m})


_HAS_PARTS = "livepatch_cold_part"          # kern_livepatch.c


def check_parts(diffs, kimg):
    """Warn of a changed function that gcc has made two of, when the kernel
    looks for threads in the first only."""
    if not any(d.old_parts for d in diffs) or kimg.matches(_HAS_PARTS):
        return
    for d in diffs:
        for name in sorted(d.old_parts):
            d.warnings.append(
                "a part of '%s' is elsewhere in the kernel ('%s', what gcc "
                "takes for seldom run): the kernel does not see a thread "
                "that is in that part during a switch, and it goes on in the "
                "code it was in" % (d.old_parts[name], name))


_COPIES = {"set_pcpu": " (every CPU has its own)",
           "set_vnet": " (every network stack has its own)"}


def print_report(diffs, extractions, fh=sys.stderr):
    for d in diffs:
        if not (d.has_changes or d.errors or d.warnings):
            continue
        where = getattr(d, "target", KERNEL)
        print("  %s%s:" % (d.srcfile, "" if where == KERNEL else
                           " (%s)" % where), file=fh)
        kept = getattr(d, "kept_line_only", False)
        for n in d.changed:
            if not (kept and n in d.line_only):
                print("    changed  %s" % n, file=fh)
        for n in d.line_only:
            print("    line     %s (only __LINE__ values differ; %s)" %
                  (n, "patched anyway, --keep-line-only" if kept else
                   "left out"), file=fh)
        for n in getattr(d, "line_data", ()):
            print("    line     %s (static data that differs only in the "
                  "line it names; the kernel's is used)" % n, file=fh)
        for n in d.new_funcs:
            print("    new      %s" % n, file=fh)
        for n in sorted(d.parts):
            print("    part     %s (of %s)" % (n, d.parts[n]), file=fh)
        tables = getattr(d, "tables", ())
        for n in d.new_objects:
            if n not in d.new_sysctls and n not in d.constants and \
                    all(n != t.new_name for t in tables):
                print("    new data %s%s" % (n, _COPIES.get(
                    getattr(d, "copies", {}).get(n), "")), file=fh)
        for n in sorted(getattr(d, "constants", {})):
            print("    constant %s (the patch brings the new one, for %s)" %
                  (n, ", ".join(d.constants[n])), file=fh)
        for c in getattr(d, "data", ()):
            print("    data     %s (static data; the kernel writes %d "
                  "place(s) of it when the patch is enabled, and what was "
                  "there when it is disabled)" % (c.name, len(c.places)),
                  file=fh)
        for t in tables:
            print("    methods  %s (the patch brings the new table; the "
                  "kernel gives it to %s when the patch is enabled, and the "
                  "old one when it is disabled)" % (
                      t.name, ", ".join(c for c, _new in t.classes)), file=fh)
        for f in getattr(d, "layouts", ()):
            if f.allowed:
                print("    layout   %s (%s; let pass by --layout-ok)" %
                      (f.name, f.text()), file=fh)
        for n in d.new_sysctls:
            print("    sysctl   %s (new; there while the patch is loaded)" %
                  n, file=fh)
        for n in sorted(getattr(d, "renamed", {})):
            print("    renamed  %s, %s in the original (numbered by the "
                  "compiler)" % (n, d.renamed[n]), file=fh)
        for w in d.warnings:
            print("    warning: %s" % w, file=fh)
        for e in d.errors:
            print("    ERROR: %s" % e, file=fh)
    for ex in extractions:
        if ex.relaxed:
            print("    note: %d GOT reference(s) rewritten as direct ones" %
                  ex.relaxed, file=fh)
        if ex.probe_sites:
            print("    note: %d DTrace SDT probe site(s) of the new code go "
                  "into the patch" % ex.probe_sites, file=fh)
        for n, w, h, t in sorted({(r.name, r.obj, r.heir_of, bool(r.table))
                                  for r in ex.data if r.heir_of}):
            print("    data     %s%s %s from %s" % (
                n, "" if w == KERNEL else " (%s)" % w, "inherits methods"
                if t else "takes its operation", h), file=fh)
        for r in ex.relocs:
            print("    static ref %s (%s, sympos %d%s)" %
                  (r.real_name, r.srcfile, r.sympos,
                   "" if r.obj == KERNEL else ", " + r.obj), file=fh)
        for w in ex.warnings:
            print("    warning: %s" % w, file=fh)
        for e in ex.errors:
            print("    ERROR: %s" % e, file=fh)
    untyped = [d.srcfile for d in diffs if getattr(d, "typed", None) is False]
    if untyped:
        print("  note: no debug information (-g) in the objects of %s: "
              "whether the patch gives a structure another layout was not "
              "looked at" % layout.named(untyped), file=fh)
    for name, where in shared_sysctls(diffs) if extractions else ():
        print("  note: the sysctl %s is new in %s: the kernel registers the "
              "first alone, and says of the rest that it \"failed to "
              "unregister\" them when the patch is unloaded" %
              (name, " and in ".join("the kernel" if w == KERNEL else w
                                     for w in where)), file=fh)


def without_problems(diffs, extractions):
    """The kernel and the modules that the patch changes and that no
    problem was found in, when there is one elsewhere."""
    changed = {getattr(d, "target", KERNEL) for d in diffs if d.changed}
    bad = {getattr(d, "target", KERNEL) for d in diffs if d.errors}
    changed |= {getattr(d, "target", KERNEL) for d in diffs
                if d.data or d.tables}
    bad |= {KERNEL if x.target is None else x.target.name
            for x in extractions if x.errors}
    return sorted(changed - bad) if bad else []


def report_json(diffs, extractions, kimg, kept=None):
    """kept: {members.Member: bytes}, of --keep-layout."""
    return {
        "kernel": kimg.path, "build_id": kimg.build_id_hex,
        "units": [dict(d.as_dict(), object=getattr(d, "target", KERNEL))
                  for d in diffs],
        "modules": [
            {"name": name, "functions": nfuncs, "id": "%08x" % ident}
            for name, nfuncs, ident in module.targets_of(extractions)],
        "patched_functions": [
            {"name": f.name, "file": f.srcfile, "sympos": f.sympos,
             "object": f.obj, "replacement": f.new_name}
            for ex in extractions for f in ex.funcs],
        "static_references": [
            {"name": r.real_name, "file": r.srcfile, "sympos": r.sympos,
             "object": r.obj, "symbol": r.local_name}
            for ex in extractions for r in ex.relocs],
        "static_data": [
            {"name": r.name, "sympos": r.sympos, "object": r.obj,
             "offset": r.off, "size": r.size, "vnode_operation": r.vop,
             "taken_from": r.heir_of, "methods": r.table}
            for ex in extractions for r in ex.data],
        "kept_members": [
            {"name": m.title, "id": "%08x" % m.id, "size": size,
             "uses": m.uses, "only_read": m.reads}
            for m, size in sorted((kept or {}).items(),
                                  key=lambda x: x[0].title)],
    }


def build(args):
    locks = TreeLocks()
    try:
        return build_locked(args, locks)
    finally:
        locks.release()


def build_locked(args, locks):
    env = dict(os.environ)
    srcdir = os.path.abspath(args.srcdir)
    objdir = os.path.abspath(args.objdir)
    workdir = os.path.abspath(args.workdir)
    os.makedirs(workdir, exist_ok=True)
    kpath = kernel_image_path(objdir)
    kimg = KernelImage(kpath)
    log("kernel image %s, build-id %s" % (kpath, kimg.build_id_hex))
    if args.check_running:
        rid = running_build_id()
        if rid != kimg.build_id_hex:
            raise BuildError("running kernel build-id %s differs from %s" %
                             (rid, kimg.build_id_hex))
    target = args.make_target or os.path.basename(kpath)
    obj_hooks = obj_hooks_of(args)
    replaces = list(getattr(args, "replace_set", None) or ())
    replace = bool(getattr(args, "replace", False)) or bool(replaces)
    if replace:
        check_replace(kimg, args.buildpatch)
        module.check_replaces(args.name, replaces)
    states = states_of(args)
    if states:
        check_state_side(kimg, args.buildpatch)
    per_thread = bool(getattr(args, "per_thread", False))
    if per_thread:
        check_per_thread(kimg, args.buildpatch)
    chosen = list(getattr(args, "change_data", None) or ())
    layouts = list(getattr(args, "layout_ok", None) or ())
    if chosen:
        check_data(kimg, args.buildpatch)
    keep = list(getattr(args, "keep_layout", None) or ())
    if keep:
        check_members(kimg, args.buildpatch)
    only = set(getattr(args, "only", None) or ())
    # Modules built outside the kernel build: the patches are for their
    # sources.  The tree of the kernel is left alone, unless patches
    # for it come along (--kernel-patch): then the one patch module
    # changes the kernel and the module.
    ext = [os.path.abspath(d) for d in getattr(args, "module_dir", None)
           or ()]
    margs = list(getattr(args, "module_make_arg", None) or ())
    psrc = getattr(args, "module_src", None)
    kpatches = list(getattr(args, "kernel_patch", None) or ())
    kstrip = getattr(args, "kernel_strip", None)
    emods = ksp = msp = None
    if kstrip is not None and not kpatches:
        raise BuildError("--kernel-strip goes with --kernel-patch")
    if ext:
        check_targets(kimg, args.buildpatch)
        if not any(a.startswith("SYSDIR=") for a in margs):
            margs.append("SYSDIR=" + os.path.join(srcdir, "sys"))
        if psrc is None and len(ext) > 1:
            raise BuildError("several --module-dir: say with --module-src "
                             "which directory the patches are for")
        psrc = os.path.abspath(psrc or ext[0])
        emods = external_modules(ext, env, make_argv(args), margs)
        locks.take([psrc, srcdir] if kpatches else [psrc])
        msp = SourcePatch(psrc, args.patches, args.strip)
        if kpatches:
            ksp = SourcePatch(srcdir, kpatches,
                              args.strip if kstrip is None else kstrip)
    elif margs or psrc is not None or kpatches:
        raise BuildError("--module-make-arg, --module-src and "
                         "--kernel-patch go with --module-dir")
    else:
        locks.take([srcdir])
        ksp = SourcePatch(srcdir, args.patches, args.strip)
    # The kernel's build answers for the kernel and the modules built
    # with it (intree); the make of a module built outside it for that
    # module.
    sps = [sp for sp in (ksp, msp) if sp is not None]
    intree = only != {KERNEL}

    how = khow = getattr(args, "commands", None) or "auto"
    depend = False
    # A build directory unpacked from a snapshot (snapshot.py): the
    # kernel's objects are not there for make to look at, and nothing
    # but the manifest says whether these are the sources of the build.
    snap = snapshot.load(objdir)
    own, kenv = None, env
    if snap is not None:
        n = snapshot.check(snap, srcdir, objdir, kimg.build_id_hex)
        log("build directory from a snapshot%s: %d source file(s) are as "
            "the build read them%s" % (
                " of revision %s" % snap["revision"]
                if snap["revision"] else "", n,
                "" if snap["modules"] else "; the modules are not in it"))
        own = snapshot.own_compiler(snap, objdir)
        if own is not None:
            # For what the kernel's build compiled, and for make, whose
            # makefiles ask the compiler what it can do.  A module that
            # was built outside it has a compiler of its own.
            log("compiler of the snapshot: %s" % own[1])
            kenv = compiler_env(env, own[1])
        elif snap["compiler"] is not None:
            log("note: the compiler of the snapshot is not in %s; taking "
                "that of the host" % objdir)
        if ksp is not None and snap["commands"] == "make":
            # A kernel built without meta mode: make, which finds no
            # object, tells the commands of all of them, and the
            # .depend files which of those read the patch.
            if how == "meta":
                raise BuildError("--commands meta: the snapshot is of a "
                                 "kernel built without meta mode; the "
                                 "commands come from make there")
            khow, depend = "make", True
        elif ksp is not None:
            if how == "make":
                raise BuildError("--commands make: a snapshot has no "
                                 "objects for make to compare; the "
                                 "commands are in its meta files")
            khow = "meta"
        if ksp is not None:
            if not snap["modules"]:
                mine = {os.path.basename(module_file(m))
                        for _d, m in emods or ()}
                if only - {KERNEL} - mine:
                    raise BuildError("--only %s: the snapshot was made "
                                     "without the modules" % ", ".join(
                                         sorted(only - {KERNEL} - mine)))
                intree = False
    for sp in sps:
        sp.check()
    given = macros.changed([t for sp in sps for t in sp.texts.values()])

    def kept(found):
        return {k: v for k, v in found.items()
                if os.path.basename(v.src) not in ALWAYS_REBUILT}

    def kernel_make():
        found = kept(discover(objdir, target, kenv, make_argv(args)))
        if intree:
            found.update(discover_modules(objdir, kenv, make_argv(args)))
        if depend:
            log("compile commands from make, of the objects whose .depend "
                "files name a patched file")
            found = select_depend(found, objdir, ksp.files)
        return found

    def external_make():
        return kept(discover_external(emods, objdir, env, make_argv(args),
                                      margs))

    # Each build is asked for itself.  The kernel's build does not
    # read the sources of a module built outside it; that module may
    # read what a patch for the kernel's tree changes.  With one build
    # discover_meta() reports the files nothing reads itself.
    kpart = mpart = None
    if ksp is not None:
        kpart = Asked("the kernel build", objdir, khow, lambda unread: (
            discover_meta(objdir, ksp.files, intree,
                          unread=None if msp is None else unread)),
                      kernel_make)
    if msp is not None:
        mdirs = [m for _d, m in emods]
        mpart = Asked("the modules", ", ".join(mdirs), how, lambda unread: (
            discover_meta(objdir, [f for sp in sps for f in sp.files],
                          True, mdirs, None if ksp is None else unread)),
                      external_make)
    parts = [part for part in (kpart, mpart) if part is not None]
    # The meta files answer for the tree as it is; make is asked about
    # the patched one.
    for part in parts:
        if part.how == "make":
            continue
        try:
            unread = []
            part.cmds = kept(part.from_meta(unread))
            part.unread = unread
            log("compile commands from the meta files of %s" % part.where)
        except bmeta.MetaError as e:
            if part.how == "meta":
                raise BuildError("--commands meta: %s" % e)
            if not isinstance(e, bmeta.NoMeta):
                log("meta files not used (%s); asking make" % e)
    if len(parts) > 1 and mpart.unread is not None:
        # A file of the module's sources that the module does not read;
        # a file of the tree that neither build reads, when the
        # kernel's build could tell.
        for f in mpart.unread:
            if f not in ksp.files:
                log("note: no object of the modules reads %s" % f)
            elif kpart.unread is not None and f in kpart.unread:
                log("note: no object of the kernel build or the modules "
                    "reads %s" % f)
    asked = [part for part in parts if part.cmds is None and
             not (depend and part is kpart)]
    # Whatever happens, the tree gets its sources and their timestamps
    # back, so the next make(1) there rebuilds nothing because of us.
    # That holds for a signal that ends the build too (Stops), but for
    # SIGKILL: after one of those the tree is to be looked at.
    stop = Stops()
    try:
        try:
            stop.begin()
            for sp in sps:
                sp.apply()
            cmds = {}
            for part in parts:
                if part.cmds is None:
                    part.cmds = part.from_make()
                if not part.cmds and len(parts) > 1:
                    log("note: the patches change no object of %s (%s)" %
                        (part.name, part.where))
                if own is not None and part is kpart:
                    with_compiler(part.cmds.values(), *own)
                cmds.update(part.cmds)
            if mpart is not None:
                for c in mpart.cmds.values():
                    c.external = True
            if only:
                for c in sorted(cmds.values(), key=lambda c: c.obj):
                    if c.target not in only:
                        log("note: %s of %s left out (--only)" %
                            (os.path.basename(c.obj), c.target))
                cmds = {k: v for k, v in cmds.items() if v.target in only}
                if not cmds:
                    raise BuildError("the patch changes nothing of %s "
                                     "(--only)" % ", ".join(sorted(only)))
            asm = sorted(c.src for c in cmds.values()
                         if not c.src.endswith(".c"))
            newer = newer_sources(cmds.values(), sps, objdir)
            if newer:
                log("note: %d source(s) that the patch does not touch are "
                    "newer than their objects (%s): the tree has changed "
                    "since the build" % (len(newer), listed(newer)))
            if asm and set(asm) <= set(newer):
                raise BuildError(
                    "assembly sources are newer than their objects: %s.  The "
                    "patch does not touch them, so the tree is not the one "
                    "that was built: take the sources of the build, or build "
                    "the kernel again" % listed(asm))
            mine = {os.path.realpath(f) for sp in sps for f in sp.files}
            asm = [f for f in asm if os.path.realpath(f) in mine]
            if asm:
                raise BuildError("assembly sources changed, not supported: "
                                 "%s" % listed(asm))
            if not cmds:
                said = []
                if len(asked) < len(parts):
                    said.append("no object depends on the patched files")
                if asked:
                    said.append("make -n reports nothing to rebuild when "
                                "%s changes" % listed([
                                    os.path.relpath(f, sp.srcdir)
                                    for sp in sps for f in sp.files], 2))
                if len(parts) > 1:
                    q = ("are %s and %s the build directories of this "
                         "tree and of the module's sources, and are the "
                         "arguments of the module's make the same "
                         "(--module-make-arg)" % (kpart.where, mpart.where))
                elif mpart is not None:
                    q = ("is %s the build directory of these sources, and "
                         "are the arguments of its make the same "
                         "(--module-make-arg)" % mpart.where)
                else:
                    q = ("is that part of this kernel (its architecture, "
                         "options and modules), and is %s the build "
                         "directory of this tree" % objdir)
                raise BuildError("%s; %s?" % (" and ".join(said), q))
            clist = sorted(cmds.values(), key=lambda c: c.obj)
            images = {}
            for c in clist:
                if c.module and c.module not in images:
                    check_targets(kimg, args.buildpatch)
                    try:
                        images[c.module] = ModuleImage(c.module,
                                                       kimg.by_data)
                    except (KernelError, elf.ElfError) as e:
                        raise BuildError("module %s: %s" % (c.module, e))
                    log("module %s: %d function(s), id %08x" % ((
                        c.module,) + images[c.module].func_id()))
            if not args.skip_compiler_check:
                check_compiler(kimg, next((c for c in clist
                                           if c.src.endswith(".c")),
                                          clist[0]), env,
                               os.path.join(workdir, "ident"))
            rw = include = None
            if keep:
                rw, include = keep_layouts(keep, sps, clist, workdir, objdir,
                                           env, args.jobs, stop)
            log("%d object(s) affected; compiling patched sources" %
                len(clist))
            patched = compile_all(clist, os.path.join(workdir, "patched"),
                                  objdir, env, args.jobs, stop=stop,
                                  include=include)
            new_values = macro_values(clist, given, os.path.join(
                workdir, "macros"), objdir, env, args.jobs, stop)
        finally:
            with held():
                for sp in reversed(sps):
                    sp.revert()
        log("compiling original sources")
        orig = compile_all(clist, os.path.join(workdir, "orig"), objdir,
                           env, args.jobs, stop=stop)
        old_values = macro_values([
            c for c in clist if new_values.get(c.obj) and
            same_code(orig[c.obj], patched[c.obj])], given, os.path.join(
                workdir, "macros"), objdir, env, args.jobs, stop)
    finally:
        try:
            with held():
                for sp in sps:
                    sp.restore_times()
        finally:
            stop.end()
    clist = settle_assembly(clist, orig, patched)
    kept = {} if rw is None else member_sizes(rw, [patched[c.obj]
                                                   for c in clist])
    if not getattr(args, "skip_build_check", False):
        # Only what the patch changes goes into its module.
        mine = [c for c in clist if c.external or
                same_code(orig[c.obj], patched[c.obj])]
        if mine:
            log("comparing what is built with what the original sources "
                "give now")
        check_same_build(mine, images, kimg, workdir, objdir, env,
                         args.jobs)

    pairs = [(os.path.basename(c.src), orig[c.obj], patched[c.obj],
              images.get(c.module)) for c in clist]
    made = {src: next((ctx for ctx in (sp.line_context(src) for sp in sps)
                       if ctx is not None), None)
            for src in {c.src for c in clist}}
    line_ctx = {patched[c.obj]: made[c.src] for c in clist}
    kmoddir = os.path.join(workdir, "kmod")
    diffs, extractions = analyze(pairs, kimg, kmoddir, line_ctx,
                                 getattr(args, "keep_line_only", False),
                                 patchmap.touched([p for sp in sps
                                                   for p in sp.patches]),
                                 other_modules(objdir, images,
                                               kimg.by_data), chosen,
                                 layouts)
    warn_of_macros(diffs, clist, old_values, new_values)
    log("results:")
    print_report(diffs, extractions)
    with open(os.path.join(workdir, "report.json"), "w") as fh:
        json.dump(report_json(diffs, extractions, kimg, kept), fh, indent=2)

    errors = [e for d in diffs for e in d.errors] + \
             [e for x in extractions for e in x.errors]
    if errors:
        fine = without_problems(diffs, extractions)
        raise BuildError("%d problem(s) found; see above%s%s" % (
            len(errors), "" if not fine else
            " (none in %s: %s makes a patch for that part alone, and leaves "
            "the rest as it is)" % (", ".join(fine), " ".join(
                "--only " + n for n in fine)),
            ".  A hook can set a value that the patch cannot: README.md, "
            "\"What cannot be live-patched\""
            if any(diff.DATA_CHANGED in e for e in errors) else ""))
    check_chosen(diffs, chosen)
    check_layouts([f for d in diffs for f in d.layouts], layouts)
    if extractions and not any(x.funcs or x.data for x in extractions):
        lines = sum(len(d.line_only) for d in diffs)
        raise BuildError(
            "the patch adds functions or data and changes no function, and "
            "a live patch has to change one%s" % (
                "" if not lines else " (--keep-line-only patches the %d "
                "that differ only in __LINE__ values)" % lines))
    if not extractions:
        raise BuildError(
            "no function changes found: the %d object(s) that the patch "
            "reaches have the same code with it.  What it changes may be "
            "for kernels with other options (INVARIANTS, for an assertion), "
            "or used by a module only that was not built with this kernel "
            "(MODULES_OVERRIDE, WITHOUT_MODULES)" % len(clist))

    hooks = {h: getattr(args, h) for h in meta.HOOK_NAMES}
    extra = []
    if args.hooks:
        extra.append(args.hooks)
        shutil.copy(args.hooks, kmoddir)
    if kept:
        hooks = write_members(kmoddir, kept, hooks, extractions)
        extra.append(os.path.join(kmoddir, MEMBERS_C))
    objs = [x.out_path for x in extractions]
    native = not args.buildpatch
    write_module_sources(kmoddir, args.name, extractions, kimg, hooks,
                         [p for sp in sps for p in sp.patches], srcdir,
                         objdir, kpath, extra,
                         None if native else args.buildpatch, replace,
                         replaces, obj_hooks, per_thread, states)
    if args.no_module:
        log("module sources left in %s (--no-module)" % kmoddir)
        return kmoddir
    if not native:
        bp = find_buildpatch(args, workdir, env)
        with open(os.path.join(kmoddir, "Makefile"), "w") as fh:
            fh.write(meta.render_makefile(args.name, objs, srcdir, objdir,
                                          kpath, bp, extra))
    log("building module (%s)" % ("kernel format, no buildpatch(8)"
                                  if native else "buildpatch(8)"))
    menv = dict(kenv, MAKEOBJDIR=kmoddir)
    run(make_argv(args) + ["-m", os.path.join(srcdir, "share", "mk"),
                           "-C", kmoddir], env=menv, capture=True)
    ko = os.path.join(kmoddir, args.name + ".ko")
    if not os.path.exists(ko):
        raise BuildError("module build did not produce %s" % ko)
    # The code of the patch has no GOT reference left (extract.py); what
    # the compiler made of a hooks file may have, and the kernel's
    # loader takes none.
    data, relaxed = extract.relax_file(ko)
    if relaxed:
        with open(ko, "wb") as fh:
            fh.write(data)
        log("note:   %d GOT reference(s) of the hooks file rewritten as "
            "direct ones" % relaxed)
    check_module(ko, args.name, extractions, kimg, per_thread, states)
    os.makedirs(args.output_dir, exist_ok=True)
    dest = os.path.join(args.output_dir, args.name + ".ko")
    shutil.copy(ko, dest)
    log("done: %s" % dest)
    log("load:   kldload %s" % os.path.abspath(dest))
    log("enable: sysctl kern.patch.%s.enable=1" % args.name)
    if kept:
        log("note:   an object that is there when the patch is enabled "
            "begins with zeros in %s: a callback can set it "
            "(--post-patch, %s)" % (listed(sorted(m.title for m in kept)),
                                    MEMBERS_H))
    for name in sorted(module.changed_modules(extractions)):
        log("note:   %s is patched while it is loaded, and each time it "
            "is loaded" % name)
    for name in kept_fail_points(diffs, kimg):
        log("note:   set the fail point %s to off before the patch is "
            "unloaded: this kernel would look it up later, in memory that "
            "is gone (docs/DESIGN.md, section 2)" % name)
    return dest
