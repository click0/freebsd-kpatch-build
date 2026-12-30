"""snapshot.py — what later patches need of a kernel build directory (kpatch-build)

A live patch is built against the build directory of the kernel it is
for.  Whoever publishes kernels and wants to patch them later has to keep
that directory for every kernel that was published, and it is large: most
of it is the kernel's objects, which a later build does not need again.
A kernel built in meta mode (WITH_META_MODE) has the commands and what
they read in its meta files.  One built without has what each object
read in the .depend files the compiler wrote (-MD); its commands are
make's to tell, and make, which finds no object, tells all of them.  A
snapshot is a tar archive of the rest:

    kernel.full, kernel          the image the patches are checked against
    *.meta, .depend.*            the commands and the files they read
    generated sources, headers   opt_*.h, vnode_if.h, assym.inc, ...
    modules/                     the modules built with the kernel: their
                                 files, objects and meta files
    kpb-compiler/                the compiler, when asked for (toolchain.py)

and a manifest, kpb-snapshot.json, first in the archive:

    format      1 for a kernel built in meta mode, 2 for one built
                without
    commands    "make" (format 2 only): where the commands come from
    objdir      the build directory, where the archive has to be
                unpacked again (the commands name it)
    srcdir      the source tree
    build_id    of the kernel
    revision    of the sources, when the tree is a git checkout
    modules     whether the modules are in it
    links       {path in objdir: target} of the symbolic links in it
                (machine, x86: into the source tree; the opt_*.h of
                a module: to the kernel's)
    sources     {path in srcdir: SHA-256} of every source file the build
                read, as its meta files tell; without them, of every
                file the .depend files name and every makefile that
                make reads in the build directory and in those of the
                modules (make -V .MAKE.MAKEFILES), since the commands
                come from those makefiles then
    compiler    only when the compiler of the build was taken along
                (toolchain.py): {"command": its word in the compile
                commands, "run": what to start instead, "files": {path:
                SHA-256}}, the paths in objdir/kpb-compiler

Left out: the kernel's own objects (*.o in the build directory itself)
and the split debug files (*.debug).  'build' finds the manifest in a
build directory that was unpacked from a snapshot, takes the commands
from the meta files, or from make and the .depend files (format 2), and
first compares the source tree with the list: a tree of another
revision would give a patch for other code.  It also looks for the
links: what unpacked the archive may have left them out.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import glob
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile

from . import __version__, bmeta, toolchain
from .kernel import KernelImage

FORMAT = 1              # a kernel built in meta mode
FORMAT_MAKE = 2         # one built without: make tells the commands
COMMANDS = {FORMAT: "meta", FORMAT_MAKE: "make"}
DEPEND = ".depend."
MANIFEST = "kpb-snapshot.json"
MODULES_DIR = "modules"
MAX_MANIFEST = 64 << 20
MODES = ((".tar", "w"), (".tar.gz", "w:gz"), (".tgz", "w:gz"),
         (".tar.xz", "w:xz"), (".txz", "w:xz"), (".tar.bz2", "w:bz2"))
_HEX = re.compile(r"[0-9a-f]+\Z")


class SnapshotError(ValueError):
    pass


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def kept(objdir, modules=True):
    """(paths to keep, bytes kept, bytes left out), the paths relative
    to objdir and sorted; links are kept as links."""
    keep, size, left = [], 0, 0
    for d, subdirs, names in os.walk(objdir):
        subdirs.sort()
        top = d == objdir
        if top and not modules and MODULES_DIR in subdirs:
            subdirs.remove(MODULES_DIR)
        if top and toolchain.DIR in subdirs:
            subdirs.remove(toolchain.DIR)       # of another snapshot
        for n in list(subdirs):
            if os.path.islink(os.path.join(d, n)):
                subdirs.remove(n)
                names.append(n)
        for n in sorted(names):
            p = os.path.join(d, n)
            link = os.path.islink(p)
            if not link and not os.path.isfile(p):
                continue            # a socket, a device: not of a build
            n_bytes = 0 if link else os.path.getsize(p)
            if n == MANIFEST and top or not link and (
                    n.endswith(".debug") or top and n.endswith(".o") and
                    not n.startswith(".depend.")):
                left += n_bytes
                continue
            keep.append(os.path.relpath(p, objdir))
            size += n_bytes
    return keep, size, left


def depends(where):
    """[(prerequisites, the time the object was made)] of the objects of
    where that a .depend file of the compiler describes, as
    bmeta.read_depend() gives them; a .depend file whose object is not
    there any more is of no object of this build."""
    found = []
    try:
        names = sorted(os.listdir(where))
    except OSError as e:
        raise SnapshotError("%s: %s" % (where, e.strerror or e))
    for n in names:
        if not n.startswith(DEPEND) or len(n) == len(DEPEND):
            continue
        try:
            made = os.stat(os.path.join(where, n[len(DEPEND):])).st_mtime_ns
        except FileNotFoundError:
            continue
        except OSError as e:
            raise SnapshotError("%s: %s" % (where, e.strerror or e))
        try:
            deps = bmeta.read_depend(os.path.join(where, n), where)
        except bmeta.MetaError as e:
            raise SnapshotError(str(e))
        found.append((deps or set(), made))
    return found


def commands_of(objdir):
    """'meta' when objdir was built in meta mode, 'make' when it was not
    and the compiler wrote .depend files; SnapshotError otherwise."""
    try:
        bmeta.scan(objdir)
        return "meta"
    except bmeta.NoMeta:
        pass
    except bmeta.MetaError as e:
        raise SnapshotError(str(e))
    if not depends(objdir):
        raise SnapshotError(
            "%s has neither meta files (WITH_META_MODE) nor .depend files "
            "of the compiler: nothing tells what the build read; keep the "
            "whole directory and the source tree with their timestamps "
            "instead" % objdir)
    return "make"


def module_source(objdir, moddir):
    """The directory of the Makefile of a module built with the kernel:
    the kernel's build makes the modules with MAKEOBJDIRPREFIX set to
    its 'modules', so their build directories repeat the paths of their
    sources there."""
    top = os.path.join(objdir, MODULES_DIR)
    rel = os.path.relpath(moddir, top)
    if rel.startswith(os.pardir):
        return None, top
    d = os.sep + rel
    return (d if os.path.isfile(os.path.join(d, "Makefile")) else None), top


def makefiles(where, make, env, made):
    """[(path, the time it must not be newer than)] of the makefiles that
    make reads in where (bmake's .MAKE.MAKEFILES); with the directory
    make puts the objects in (.OBJDIR), to check the place."""
    argv = list(make) + ["-V", ".MAKE.MAKEFILES", "-V", ".OBJDIR"]
    try:
        p = subprocess.run(argv, cwd=where, env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as e:
        raise SnapshotError("%s: %s" % (argv[0], e.strerror or e))
    lines = p.stdout.splitlines()
    if p.returncode != 0 or len(lines) != 2:
        raise SnapshotError(
            "%s: '%s' does not say which makefiles it reads (a kernel "
            "built without meta mode: the commands come from them; run "
            "snapshot where build runs, with its --make)%s" % (
                where, " ".join(argv),
                ": " + p.stderr.strip().splitlines()[-1]
                if p.stderr.strip() else ""))
    return [((where, f), made) for f in lines[0].split()], \
        os.path.normpath(os.path.join(where, lines[1].strip()))


def sources(objdir, srcdir, moddirs=(), make=("make",), env=None,
            how=None):
    """{path in srcdir: SHA-256} of the source files the build read: what
    the meta files of objdir, and of the modules' directories, name.
    Without meta files (commands_of()), what the .depend files there
    name, and the makefiles make reads in objdir and in the directory of
    each module's Makefile."""
    real = bmeta.Resolver()
    root = os.path.realpath(srcdir) + os.sep
    found, times, newer = set(), {}, set()
    if (how or commands_of(objdir)) == "make":
        return depend_sources(objdir, moddirs, make, env, real, root)

    def mtime(path):
        if path not in times:
            try:
                times[path] = os.stat(path).st_mtime_ns \
                    if os.path.isfile(path) else None
            except OSError:
                times[path] = None
        return times[path]

    for where in [objdir] + list(moddirs):
        try:
            metas = bmeta.scan(where)
        except bmeta.NoMeta:
            raise SnapshotError(
                "%s was not built in meta mode (WITH_META_MODE): without "
                "meta files a later build has to ask make, which needs "
                "the whole directory and the source tree with their "
                "timestamps; keep those instead" % where)
        except bmeta.MetaError as e:
            raise SnapshotError(str(e))
        for m in metas:
            try:
                deps = m.reads
                if deps is None:
                    deps = bmeta.read_depend(
                        os.path.join(where, ".depend." + m.target), m.cwd)
                made = os.stat(m.path).st_mtime_ns
            except bmeta.MetaError as e:
                raise SnapshotError(str(e))
            except OSError as e:
                raise SnapshotError("%s: %s" % (m.path, e.strerror or e))
            for d in set(m.mentions()) | (deps or set()):
                r = real(*d)
                if not r.startswith(root) or mtime(r) is None:
                    continue
                found.add(r)
                # The list is of the files as they are now.  One that
                # was changed after its target was made is not what
                # the build read.
                if mtime(r) > made:
                    newer.add(r)
    return listed(found, newer, root)


def listed(found, newer, root):
    if newer:
        newer = sorted(os.path.relpath(r, root) for r in newer)
        raise SnapshotError(
            "%s%s changed after the kernel was built: the snapshot would "
            "list sources the build did not read; take it right after "
            "the build" % (", ".join(newer[:3]), " and %d more" %
                           (len(newer) - 3) if len(newer) > 3 else ""))
    return {os.path.relpath(r, root): sha256(r) for r in sorted(found)}


def depend_sources(objdir, moddirs, make, env, real, root):
    """sources() of a kernel built without meta mode."""
    found, newer = set(), set()

    def note(pairs):
        for d, made in pairs:
            r = real(*d)
            try:
                if not r.startswith(root) or not os.path.isfile(r):
                    continue
                t = os.stat(r).st_mtime_ns
            except OSError:
                continue
            found.add(r)
            if t > made:
                newer.add(r)

    def kernel_made():
        try:
            return os.stat(os.path.join(objdir, "kernel.full")).st_mtime_ns
        except OSError as e:
            raise SnapshotError("%s: %s" % (objdir, e.strerror or e))

    for where in [objdir] + list(moddirs):
        dep = depends(where)
        if not dep:
            raise SnapshotError("the module in %s has no .depend files of "
                                "the compiler: nothing tells what its "
                                "build read" % where)
        note((d, made) for deps, made in dep for d in deps)
    # The makefiles: what make reads, and in a module's directory where
    # it puts the objects, which has to be the module's directory here.
    mine, _objdir = makefiles(objdir, make, env, kernel_made())
    note(mine)
    for moddir in moddirs:
        src, top = module_source(objdir, moddir)
        if src is None:
            raise SnapshotError(
                "%s: no Makefile of the module where its build directory "
                "says (under %s, as the kernel's build makes them); leave "
                "the modules out (--no-modules)" % (moddir, top))
        ko = glob.glob(os.path.join(glob.escape(moddir), "*.ko"))
        made = max([os.stat(k).st_mtime_ns for k in ko] or [kernel_made()])
        mine, where = makefiles(src, make, dict(
            env if env is not None else os.environ,
            MAKEOBJDIRPREFIX=top), made)
        if os.path.realpath(where) != os.path.realpath(moddir):
            raise SnapshotError(
                "%s: make puts the objects of the module in %s there, not "
                "in its build directory %s; leave the modules out "
                "(--no-modules)" % (src, where, moddir))
        note(mine)
    return listed(found, newer, root)


def revision(srcdir):
    """The commit of a git checkout, with '+' when files differ from it;
    None for another tree, or without git."""
    try:
        rev = subprocess.run(
            ["git", "-C", srcdir, "rev-parse", "--verify", "HEAD"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            universal_newlines=True)
        if rev.returncode != 0 or not _HEX.match(rev.stdout.strip()):
            return None
        dirty = subprocess.run(
            ["git", "-C", srcdir, "status", "--porcelain",
             "--untracked-files=no"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            universal_newlines=True)
    except OSError:
        return None
    return rev.stdout.strip() + ("+" if dirty.stdout.strip() else "")


def save(srcdir, objdir, out, moddirs=(), modules=True, make=("make",),
         env=None, compiler=None):
    """Write the snapshot of objdir to the archive out; returns the
    manifest and the numbers of kept().  make and env: for a kernel built
    without meta mode, how to ask make which makefiles it reads.
    compiler: (the directory, what toolchain.take() has said of it) to
    take that along."""
    mode = [m for suffix, m in MODES if out.endswith(suffix)]
    if not mode:
        raise SnapshotError("%s: name the archive .tar, .tar.gz or .tar.xz"
                            % out)
    srcdir, objdir = os.path.abspath(srcdir), os.path.abspath(objdir)
    kimg = KernelImage(os.path.join(objdir, "kernel.full"))
    how = commands_of(objdir)
    man = {
        "format": FORMAT if how == "meta" else FORMAT_MAKE,
        "tool": "kpatch-build " + __version__,
        "objdir": objdir,
        "srcdir": srcdir,
        "build_id": kimg.build_id_hex,
        "revision": revision(srcdir),
        "modules": bool(modules),
        "sources": sources(objdir, srcdir, moddirs if modules else (),
                           make, env, how),
    }
    if how != "meta":
        man["commands"] = how
    if not man["sources"]:
        raise SnapshotError("the %s files of %s name no file of %s: is "
                            "it the tree this kernel was built from?" %
                            ("meta" if how == "meta" else ".depend",
                             objdir, srcdir))
    names, size, left = kept(objdir, modules)
    try:
        man["links"] = {n: os.readlink(os.path.join(objdir, n))
                        for n in names
                        if os.path.islink(os.path.join(objdir, n))}
    except OSError as e:
        raise SnapshotError("%s: %s" % (e.filename, e.strerror or e))
    own = []
    if compiler is not None:
        where, (word, script, files) = compiler
        own = [(os.path.join(where, n), os.path.join(toolchain.DIR, n))
               for n in files]
        try:
            man["compiler"] = {
                "command": word, "run": script,
                "files": {n: sha256(os.path.join(where, n)) for n in files}}
            size += sum(os.path.getsize(p) for p, _n in own)
        except OSError as e:
            raise SnapshotError("%s: %s" % (e.filename, e.strerror or e))
    text = json.dumps(man, indent=1, sort_keys=True).encode() + b"\n"
    tmp = out + ".part"
    try:
        with tarfile.open(tmp, mode[-1], format=tarfile.PAX_FORMAT) as tar:
            info = tarfile.TarInfo(MANIFEST)
            info.size = len(text)
            info.mode = 0o644
            info.mtime = int(os.stat(kimg.path).st_mtime)
            tar.addfile(info, io.BytesIO(text))
            for n in names:
                tar.add(os.path.join(objdir, n), arcname=n, recursive=False)
            for p, n in own:
                tar.add(p, arcname=n, recursive=False)
        os.replace(tmp, out)
    except (OSError, tarfile.TarError) as e:
        raise SnapshotError("%s: %s" % (out, e))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return man, len(names) + len(own), size, left


def load(objdir):
    """The manifest of a build directory that was unpacked from a
    snapshot; None for any other."""
    path = os.path.join(objdir, MANIFEST)
    if not os.path.isfile(path):
        return None
    try:
        if os.path.getsize(path) > MAX_MANIFEST:
            raise SnapshotError("%s: too large for a manifest" % path)
        with open(path, "rb") as fh:
            man = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError, RecursionError) as e:
        if isinstance(e, SnapshotError):
            raise
        raise SnapshotError("%s: not a snapshot manifest (%s)" % (path, e))

    def bad(what):
        return SnapshotError("%s: %s" % (path, what))
    if not isinstance(man, dict):
        raise bad("not a snapshot manifest")
    fmt = man.get("format")
    if isinstance(fmt, bool) or not isinstance(fmt, int) or \
            fmt not in COMMANDS:
        raise bad("format %r, this tool reads %s" % (
            fmt, " and ".join(str(f) for f in sorted(COMMANDS))))
    if man.setdefault("commands", COMMANDS[fmt]) != COMMANDS[fmt]:
        raise bad("commands %r in a manifest of format %d" %
                  (man["commands"], fmt))
    for key in ("objdir", "srcdir"):
        v = man.get(key)
        if not isinstance(v, str) or not os.path.isabs(v) or "\0" in v:
            raise bad("no %s" % key)
    bid = man.get("build_id")
    if not isinstance(bid, str) or not _HEX.match(bid):
        raise bad("no build-id")
    if not isinstance(man.get("modules"), bool):
        raise bad("no word on modules")
    rev = man.setdefault("revision", None)
    if rev is not None and not (isinstance(rev, str) and
                                re.match(r"[0-9a-f]+\+?\Z", rev)):
        raise bad("bad revision")
    def inside(rel):
        return isinstance(rel, str) and not os.path.isabs(rel) and \
            "\0" not in rel and \
            not any(p in ("", ".", "..") for p in rel.split("/"))
    links = man.setdefault("links", {})
    if not isinstance(links, dict):
        raise bad("bad list of links")
    for rel, target in links.items():
        if not inside(rel):
            raise bad("bad path of a link %r" % (rel,))
        if not isinstance(target, str) or not target or "\0" in target:
            raise bad("bad target of the link %s" % rel)

    def digests(files, what):
        for rel, digest in files.items():
            if not inside(rel):
                raise bad("bad %s path %r" % (what, rel))
            if not isinstance(digest, str) or len(digest) != 64 or \
                    not _HEX.match(digest):
                raise bad("bad digest of %s" % rel)
    srcs = man.get("sources")
    if not isinstance(srcs, dict) or not srcs:
        raise bad("no list of sources")
    digests(srcs, "source")
    cc = man.setdefault("compiler", None)
    if cc is not None:
        if not isinstance(cc, dict) or \
                not isinstance(cc.get("command"), str) or \
                not cc["command"] or "\0" in cc["command"] or \
                not isinstance(cc.get("files"), dict) or \
                not isinstance(cc.get("run"), str) or \
                cc["run"] not in cc["files"]:
            raise bad("bad record of the compiler")
        digests(cc["files"], "compiler")
    return man


def own_compiler(man, objdir):
    """(the word of the compile commands that names the compiler, what to
    start instead) when the snapshot has the compiler of the build, as it
    was put there; None when it has none, or when the directory was left
    out as the snapshot was unpacked."""
    cc = man["compiler"]
    where = os.path.join(objdir, toolchain.DIR)
    if cc is None or not os.path.isdir(where):
        return None
    for rel in sorted(cc["files"]):
        p = os.path.join(where, rel)
        try:
            same = os.path.isfile(p) and sha256(p) == cc["files"][rel]
        except OSError:
            same = False
        if not same:
            raise SnapshotError("%s is not the file of the snapshot: unpack "
                                "the compiler again" % p)
    run = os.path.join(where, cc["run"])
    if not os.access(run, os.X_OK):
        raise SnapshotError("%s cannot be started: unpack the snapshot with "
                            "a tar that keeps the modes" % run)
    return cc["command"], run


def check(man, srcdir, objdir, build_id):
    """Is this the snapshot's kernel, where the snapshot was made, with
    the sources it was built from?  Raises SnapshotError when not."""
    for key, here in (("objdir", objdir), ("srcdir", srcdir)):
        if os.path.realpath(here) != os.path.realpath(man[key]):
            raise SnapshotError(
                "%s holds a snapshot of a build with its %s in %s: the "
                "commands of that build name the directory, put it there"
                % (objdir, "sources" if key == "srcdir" else
                   "build directory", man[key]))
    if build_id != man["build_id"]:
        raise SnapshotError("%s: the snapshot is of the kernel %s, "
                            "kernel.full there is %s" %
                            (objdir, man["build_id"], build_id))
    gone = []
    for rel in sorted(man["links"]):
        try:
            same = os.readlink(os.path.join(objdir, rel)) == \
                man["links"][rel]
        except (OSError, ValueError):
            same = False            # not there, not a link, no name
        if not same:
            gone.append(rel)
    if gone:
        raise SnapshotError(
            "%s: %s%s not the symbolic link%s of the build (%s -> %s): "
            "unpack the snapshot with a tar that keeps them" % (
                objdir, gone[0], " and %d more are" % (len(gone) - 1)
                if len(gone) > 1 else " is", "s" if len(gone) > 1 else "",
                gone[0], man["links"][gone[0]]))
    other = []
    for rel in sorted(man["sources"]):
        p = os.path.join(srcdir, rel)
        try:
            same = os.path.isfile(p) and sha256(p) == man["sources"][rel]
        except OSError:
            same = False
        if not same:
            other.append(rel)
    if other:
        raise SnapshotError(
            "%s is not the source tree this kernel was built from: %s%s "
            "differ%s from what the build read%s" % (
                srcdir, ", ".join(other[:3]),
                " and %d more" % (len(other) - 3) if len(other) > 3 else "",
                "s" if len(other) == 1 else "",
                "; check out revision %s" % man["revision"].rstrip("+")
                if man["revision"] else ""))
    return len(man["sources"])
