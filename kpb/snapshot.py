"""snapshot.py — what later patches need of a kernel build directory (kpatch-build)

A live patch is built against the build directory of the kernel it is
for.  Whoever publishes kernels and wants to patch them later has to keep
that directory for every kernel that was published, and it is large: most
of it is the kernel's objects, which a kernel built in meta mode
(WITH_META_MODE) does not need again, because the meta files hold the
commands and what they read.  A snapshot is a tar archive of the rest:

    kernel.full, kernel          the image the patches are checked against
    *.meta, .depend.*            the commands and the files they read
    generated sources, headers   opt_*.h, vnode_if.h, assym.inc, ...
    modules/                     the modules built with the kernel: their
                                 files, objects and meta files

and a manifest, kpb-snapshot.json, first in the archive:

    format      1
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
                read, as its meta files tell

Left out: the kernel's own objects (*.o in the build directory itself)
and the split debug files (*.debug).  'build' finds the manifest in a
build directory that was unpacked from a snapshot, takes the commands
from the meta files, and first compares the source tree with the list:
a tree of another revision would give a patch for other code.  It also
looks for the links: what unpacked the archive may have left them out.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile

from . import __version__, bmeta
from .kernel import KernelImage

FORMAT = 1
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


def sources(objdir, srcdir, moddirs=()):
    """{path in srcdir: SHA-256} of the source files the build read: what
    the meta files of objdir, and of the modules' directories, name."""
    real = bmeta.Resolver()
    root = os.path.realpath(srcdir) + os.sep
    found, times, newer = set(), {}, set()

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
    if newer:
        newer = sorted(os.path.relpath(r, root) for r in newer)
        raise SnapshotError(
            "%s%s changed after the kernel was built: the snapshot would "
            "list sources the build did not read; take it right after "
            "the build" % (", ".join(newer[:3]), " and %d more" %
                           (len(newer) - 3) if len(newer) > 3 else ""))
    return {os.path.relpath(r, root): sha256(r) for r in sorted(found)}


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


def save(srcdir, objdir, out, moddirs=(), modules=True):
    """Write the snapshot of objdir to the archive out; returns the
    manifest and the numbers of kept()."""
    mode = [m for suffix, m in MODES if out.endswith(suffix)]
    if not mode:
        raise SnapshotError("%s: name the archive .tar, .tar.gz or .tar.xz"
                            % out)
    srcdir, objdir = os.path.abspath(srcdir), os.path.abspath(objdir)
    kimg = KernelImage(os.path.join(objdir, "kernel.full"))
    man = {
        "format": FORMAT,
        "tool": "kpatch-build " + __version__,
        "objdir": objdir,
        "srcdir": srcdir,
        "build_id": kimg.build_id_hex,
        "revision": revision(srcdir),
        "modules": bool(modules),
        "sources": sources(objdir, srcdir, moddirs if modules else ()),
    }
    if not man["sources"]:
        raise SnapshotError("the meta files of %s name no file of %s: is "
                            "it the tree this kernel was built from?" %
                            (objdir, srcdir))
    names, size, left = kept(objdir, modules)
    try:
        man["links"] = {n: os.readlink(os.path.join(objdir, n))
                        for n in names
                        if os.path.islink(os.path.join(objdir, n))}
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
        os.replace(tmp, out)
    except (OSError, tarfile.TarError) as e:
        raise SnapshotError("%s: %s" % (out, e))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return man, len(names), size, left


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
    if man.get("format") != FORMAT or isinstance(man.get("format"), bool):
        raise bad("format %r, this tool reads %d" %
                  (man.get("format"), FORMAT))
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
    srcs = man.get("sources")
    if not isinstance(srcs, dict) or not srcs:
        raise bad("no list of sources")
    for rel, digest in srcs.items():
        if not inside(rel):
            raise bad("bad source path %r" % (rel,))
        if not isinstance(digest, str) or len(digest) != 64 or \
                not _HEX.match(digest):
            raise bad("bad digest of %s" % rel)
    return man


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
