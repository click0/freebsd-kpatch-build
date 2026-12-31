"""test_publish.py — snapshots of build directories, lists of patches (kpatch-build)

'kpatch-build snapshot' keeps of a kernel build directory what a later
build reads; a build in the directory unpacked from it gives the module
that the whole directory gave, and refuses a source tree that is not the
one of the build.  'kpatch-build index' describes patch modules for
whoever publishes them and picks those of one kernel; a list signed by
openssl(1) is read only when its signature is one of the publisher's.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import contextlib
import glob
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import test_bmeta as tb  # noqa: E402
import test_modules as tm  # noqa: E402
import test_pipeline as tp  # noqa: E402
import test_units as tu  # noqa: E402
from kpb import (build, cli, index, module, snapshot,  # noqa: E402
                 toolchain)


def run(*argv):
    """cli.main(): (status, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def unpacked(archive, objdir):
    """objdir as tar gives it back from the archive; the directory of
    the build comes back afterwards."""
    aside = objdir + ".whole"
    os.rename(objdir, aside)
    try:
        os.mkdir(objdir)
        extract(archive, objdir)
        yield
    finally:
        shutil.rmtree(objdir, ignore_errors=True)
        os.rename(aside, objdir)


def extract(archive, where):
    """As tar(1) does it: links to absolute paths included."""
    with tarfile.open(archive) as tar:
        if hasattr(tarfile, "tar_filter"):
            tar.extractall(where, filter="tar")
        else:
            tar.extractall(where)


def read(path):
    with open(path, "rb") as fh:
        return fh.read()


def keypair(where, name, algorithm="EC", option="ec_paramgen_curve:P-256"):
    """A private key and its public key, made by openssl: two paths."""
    key = os.path.join(where, name + ".pem")
    pub = os.path.join(where, name + ".pub")
    for argv in (["genpkey", "-algorithm", algorithm, "-pkeyopt", option,
                  "-out", key], ["pkey", "-in", key, "-pubout", "-out", pub]):
        subprocess.run(["openssl"] + argv, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return key, pub


NOT_IT = """#!/bin/sh
# Another compiler: what a host has some years later.
case " $* " in
*" --version "*) echo "clang version 99.0.0"; exit 0;;
esac
echo "this is not the compiler of the kernel" >&2
exit 1
"""


class CompilerSnapshotMixin:
    """A snapshot with the compiler of the build (snapshot --compiler),
    used on a host that has another one."""

    snap_args = ()

    def setUp(self):
        super().setUp()
        self.host = tempfile.mkdtemp(prefix="kpb-host.")
        self.addCleanup(shutil.rmtree, self.host, True)
        self.cc = os.path.join(self.host, os.path.basename(tp.CC))
        tb.write(self.cc, NOT_IT)
        os.chmod(self.cc, 0o755)

    def later(self):
        """The environment of that host."""
        return mock.patch.dict(os.environ, {
            "PATH": os.pathsep.join([self.host, os.environ["PATH"]]),
            "CC": self.cc + " -DHOST=1"})

    def test_a_host_with_another_compiler(self):
        whole, _log = self.build()
        tar = os.path.join(self.host, "GENERIC.tar")
        rc, out, err = run("snapshot", "-s", self.srcdir, "-d", self.objdir,
                           "-o", tar, "--compiler", *self.snap_args)
        self.assertEqual((rc, err), (0, ""))
        self.assertRegex(out, r"\nwith the compiler of the build \(\S*%s\): "
                              r"\d+ file\(s\) in kpb-compiler\nunpack: " %
                         os.path.basename(tp.CC))
        # Nothing of it is left beside the archive or in the build.
        self.assertEqual(sorted(os.listdir(self.host)),
                         sorted([os.path.basename(tar),
                                 os.path.basename(tp.CC)]))
        self.assertFalse(os.path.exists(os.path.join(
            self.objdir, toolchain.DIR)))
        with unpacked(tar, self.objdir):
            man = snapshot.load(self.objdir)
            cc = man["compiler"]
            self.assertEqual(cc["command"], tp.CC)
            self.assertEqual(cc["run"], "bin/" + os.path.basename(tp.CC))
            self.assertTrue([n for n in cc["files"]
                             if n.endswith("/include/stddef.h")])
            top = os.path.join(self.objdir, toolchain.DIR)
            wrapper = os.path.join(top, cc["run"])
            with self.later():
                ko, log = self.plain()
                self.assertIn("compiler of the snapshot: %s\n" % wrapper,
                              log)
                self.assertEqual(read(ko), read(whole))
                # Left out when the archive was unpacked: the host's own
                # is taken, and is not the one of the kernel.
                aside = top + ".aside"
                os.rename(top, aside)
                try:
                    with self.assertRaisesRegex(build.BuildError,
                                                "compiler mismatch"):
                        self.plain()
                finally:
                    os.rename(aside, top)
                # Damaged, or without its modes.
                os.chmod(wrapper, 0o644)
                with self.assertRaisesRegex(snapshot.SnapshotError,
                                            "a tar that keeps the modes"):
                    self.plain()
                os.chmod(wrapper, 0o755)
                with open(wrapper, "a") as fh:
                    fh.write("# more\n")
                with self.assertRaisesRegex(
                        snapshot.SnapshotError, "bin/%s is not the file of "
                        "the snapshot" % re.escape(os.path.basename(tp.CC))):
                    self.plain()
        # Not the compiler of the kernel: nothing is written.
        with self.later():
            rc, _out, err = run("snapshot", "-s", self.srcdir, "-d",
                                self.objdir, "-o", tar + ".gz", "--compiler",
                                *self.snap_args)
        self.assertEqual(rc, 1)
        self.assertIn("is no program that can be taken along", err)
        self.assertEqual(len(os.listdir(self.host)), 2)


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class SnapshotTest(CompilerSnapshotMixin, tu.BuildCase):
    """A kernel built in meta mode, its snapshot, a build from that."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tb.write_metas(cls.objdir, False)
        cls.no_asking = os.path.join(cls.tmp, "make-no-n")
        with open(cls.no_asking, "w") as fh:
            fh.write(tb.NO_ASKING % tu.FAKEMAKE)
        os.chmod(cls.no_asking, 0o755)
        # What a build leaves and no later build reads.
        tb.write(os.path.join(cls.objdir, "kernel.debug"), "debug data\n")
        os.symlink(os.path.join(cls.srcdir, "sys"),
                   os.path.join(cls.objdir, "machine"))
        cls.tar = os.path.join(cls.tmp, "GENERIC.tar.gz")
        cls.saved = snapshot.save(cls.srcdir, cls.objdir, cls.tar)
        cls.left = sum(os.path.getsize(os.path.join(cls.objdir, n))
                       for n in os.listdir(cls.objdir)
                       if n.endswith(".o") and not n.startswith(".")
                       or n == "kernel.debug")
        os.unlink(os.path.join(cls.objdir, "machine"))
        os.unlink(os.path.join(cls.objdir, "kernel.debug"))

    def args(self, **kw):
        kw.setdefault("commands", "auto")
        kw.setdefault("make", self.no_asking)
        return super().args(**kw)

    def plain(self, **kw):
        """A build without the look at the objects afterwards: a
        directory from a snapshot has none."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            return build.build(self.args(**kw)), err.getvalue()

    def test_what_is_kept(self):
        man, count, size, left = self.saved
        with tarfile.open(self.tar) as tar:
            names = tar.getnames()
            first = json.loads(tar.extractfile(names[0]).read().decode())
            link = tar.getmember("machine")
        self.assertEqual(names[0], snapshot.MANIFEST)
        self.assertEqual(first, man)
        self.assertEqual(count, len(names) - 1)
        self.assertEqual(sorted(names[1:]), names[1:])
        self.assertIn("kernel.full", names)
        self.assertIn("kern_demo.o.meta", names)
        self.assertIn(".depend.kern_demo.o", names)
        self.assertIn("Makefile", names)
        self.assertTrue(link.issym())
        self.assertEqual(link.linkname, os.path.join(self.srcdir, "sys"))
        # The kernel's objects and the debug file stay behind.
        self.assertFalse([n for n in names if n.endswith(".debug") or
                          n.endswith(".o") and not n.startswith(".depend.")])
        self.assertEqual(left, self.left)
        self.assertGreater(size, os.path.getsize(self.kernel))

    def test_manifest(self):
        man = self.saved[0]
        self.assertEqual(man["format"], 1)
        self.assertEqual(man["objdir"], self.objdir)
        self.assertEqual(man["srcdir"], self.srcdir)
        self.assertEqual(man["build_id"], self.kimg.build_id_hex)
        self.assertIs(man["modules"], True)
        self.assertIsNone(man["revision"])      # not a git checkout
        self.assertEqual(man["links"],
                         {"machine": os.path.join(self.srcdir, "sys")})
        self.assertEqual(sorted(man["sources"]), [
            "sys/kern/" + n for n in sorted(
                os.listdir(os.path.join(self.srcdir, "sys", "kern")))])
        self.assertEqual(man["sources"]["sys/kern/kern_demo.c"],
                         snapshot.sha256(self.src))

    def test_revision(self):
        res = mock.Mock(returncode=0, stdout="0123abcd\n")
        dirty = mock.Mock(returncode=0, stdout=" M sys/kern/x.c\n")
        with mock.patch("subprocess.run", side_effect=[res, dirty]) as r:
            self.assertEqual(snapshot.revision("/s"), "0123abcd+")
        self.assertEqual(r.call_args_list[0][0][0][:3], ["git", "-C", "/s"])
        clean = mock.Mock(returncode=0, stdout="")
        with mock.patch("subprocess.run", side_effect=[res, clean]):
            self.assertEqual(snapshot.revision("/s"), "0123abcd")
        with mock.patch("subprocess.run", side_effect=OSError("no git")):
            self.assertIsNone(snapshot.revision("/s"))
        with mock.patch("subprocess.run",
                        return_value=mock.Mock(returncode=128, stdout="")):
            self.assertIsNone(snapshot.revision("/s"))

    def test_build_from_a_snapshot(self):
        whole, _log = self.build()
        with unpacked(self.tar, self.objdir):
            self.assertFalse(os.path.exists(
                os.path.join(self.objdir, "kern_demo.o")))
            ko, log = self.plain()
            self.assertIn("build directory from a snapshot: 5 source "
                          "file(s) are as the build read them\n", log)
            self.assertIn("compile commands from the meta files", log)
            self.assertEqual(read(ko), read(whole))
            # Make has nothing to compare there.
            with self.assertRaisesRegex(
                    build.BuildError, "--commands make: a snapshot has no "
                    "objects for make to compare"):
                self.plain(commands="make", make=tu.FAKEMAKE)
            # Meta files that cannot tell are an error there, where
            # make cannot be asked instead.
            meta = os.path.join(self.objdir, "kern_other.o.meta")
            tb.write(meta, "damaged\n")
            with self.assertRaisesRegex(build.BuildError,
                                        "--commands meta: .*not a meta file"):
                self.plain(make=tu.FAKEMAKE)

    def test_other_sources(self):
        other = os.path.join(self.srcdir, "sys", "kern", "kern_other.c")
        old, st = read(other), os.stat(other)

        def restore():
            with open(other, "wb") as fh:
                fh.write(old)
            os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.addCleanup(restore)
        with unpacked(self.tar, self.objdir):
            with open(other, "ab") as fh:
                fh.write(b"/* another revision */\n")
            with self.assertRaisesRegex(
                    snapshot.SnapshotError, "%s is not the source tree "
                    r"this kernel was built from: sys/kern/kern_other\.c "
                    r"differs from what the build read$" % self.srcdir):
                self.plain()
            os.unlink(other)
            with self.assertRaisesRegex(snapshot.SnapshotError,
                                        r"kern_other\.c differs"):
                self.plain()
            restore()
            # The revision of the build, when the manifest has it.
            path = os.path.join(self.objdir, snapshot.MANIFEST)
            man = json.loads(read(path).decode())
            man["revision"] = "0123abcd+"
            for rel in man["sources"]:
                man["sources"][rel] = "0" * 64
            tb.write(path, json.dumps(man))
            with self.assertRaisesRegex(
                    snapshot.SnapshotError, r"kern_demo\.c and 2 more differ "
                    "from what the build read; check out revision "
                    "0123abcd$"):
                self.plain()

    def test_links_left_out(self):
        link = os.path.join(self.objdir, "machine")
        target = os.path.join(self.srcdir, "sys")
        what = ("%s: machine is not the symbolic link of the build "
                r"\(machine -> %s\): unpack the snapshot with a tar that "
                "keeps them$" % (self.objdir, target))
        with unpacked(self.tar, self.objdir):
            self.assertEqual(os.readlink(link), target)
            # An unpacker that writes the target into a file instead.
            os.unlink(link)
            tb.write(link, target)
            with self.assertRaisesRegex(snapshot.SnapshotError, what):
                self.plain()
            os.unlink(link)
            with self.assertRaisesRegex(snapshot.SnapshotError, what):
                self.plain()
            os.symlink(self.srcdir, link)
            with self.assertRaisesRegex(snapshot.SnapshotError, what):
                self.plain()
            # Two of them.
            path = os.path.join(self.objdir, snapshot.MANIFEST)
            man = json.loads(read(path).decode())
            man["links"]["x86"] = target
            tb.write(path, json.dumps(man))
            with self.assertRaisesRegex(
                    snapshot.SnapshotError, "machine and 1 more are not "
                    r"the symbolic links of the build \(machine -> "):
                self.plain()

    def test_another_place(self):
        there = os.path.join(self.tmp, "elsewhere")
        os.mkdir(there)
        self.addCleanup(shutil.rmtree, there)
        extract(self.tar, there)
        with self.assertRaisesRegex(
                snapshot.SnapshotError, "%s holds a snapshot of a build "
                "with its build directory in %s: the commands of that "
                "build name the directory, put it there" %
                (there, self.objdir)):
            self.plain(objdir=there)
        with unpacked(self.tar, self.objdir):
            tree = os.path.join(self.tmp, "othertree")
            os.makedirs(os.path.join(tree, "sys"))
            self.addCleanup(shutil.rmtree, tree)
            with self.assertRaisesRegex(
                    snapshot.SnapshotError, "with its sources in %s" %
                    self.srcdir):
                self.plain(srcdir=tree)
            # Another kernel in the place of the snapshot's.
            path = os.path.join(self.objdir, snapshot.MANIFEST)
            man = json.loads(read(path).decode())
            man["build_id"] = "ab" * 20
            tb.write(path, json.dumps(man))
            with self.assertRaisesRegex(
                    snapshot.SnapshotError, "the snapshot is of the kernel "
                    "(ab){20}, kernel.full there is %s" %
                    self.kimg.build_id_hex):
                self.plain()

    def test_without_modules(self):
        tar = os.path.join(self.tmp, "kernel-only.tar")
        man = snapshot.save(self.srcdir, self.objdir, tar, modules=False)[0]
        self.assertIs(man["modules"], False)
        with unpacked(tar, self.objdir):
            ko, log = self.plain()
            self.assertIn("as the build read them; the modules are not "
                          "in it\n", log)
            with self.assertRaisesRegex(
                    build.BuildError, r"--only demo\.ko: the snapshot was "
                    "made without the modules"):
                self.plain(only=["demo.ko", "kernel"])

    def test_refusals(self):
        with self.assertRaisesRegex(snapshot.SnapshotError,
                                    "name the archive .tar, .tar.gz"):
            snapshot.save(self.srcdir, self.objdir,
                          os.path.join(self.tmp, "x.zip"))
        # Another tree than the build's.
        tree = os.path.join(self.tmp, "empty")
        os.mkdir(tree)
        self.addCleanup(shutil.rmtree, tree)
        with self.assertRaisesRegex(
                snapshot.SnapshotError, "name no file of %s: is it the "
                "tree this kernel was built from" % tree):
            snapshot.save(tree, self.objdir, os.path.join(self.tmp, "x.tar"))
        # A source that was changed after the build.
        other = os.path.join(self.srcdir, "sys", "kern", "kern_other.c")
        st = os.stat(other)
        self.addCleanup(os.utime, other, ns=(st.st_atime_ns, st.st_mtime_ns))
        late = os.stat(self.kernel).st_mtime_ns + 10 ** 9
        os.utime(other, ns=(late, late))
        with self.assertRaisesRegex(
                snapshot.SnapshotError, r"^sys/kern/kern_other\.c changed "
                "after the kernel was built: .* take it right after the "
                "build$"):
            snapshot.save(self.srcdir, self.objdir,
                          os.path.join(self.tmp, "x.tar"))
        os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
        # Nowhere to write: nothing is left behind.
        out = os.path.join(self.tmp, "nodir", "x.tar")
        with self.assertRaisesRegex(snapshot.SnapshotError, "nodir/x.tar"):
            snapshot.save(self.srcdir, self.objdir, out)
        self.assertFalse(os.path.exists(os.path.dirname(out)))
        # A damaged meta file.
        meta = os.path.join(self.objdir, "kern_aaa.o.meta")
        old, st = read(meta), os.stat(meta)

        def restore():
            with open(meta, "wb") as fh:
                fh.write(old)
            os.utime(meta, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.addCleanup(restore)
        tb.write(meta, "damaged\n")
        with self.assertRaisesRegex(snapshot.SnapshotError,
                                    "kern_aaa.o.meta: not a meta file"):
            snapshot.save(self.srcdir, self.objdir,
                          os.path.join(self.tmp, "x.tar"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "x.tar")))

    def test_command_line(self):
        out = os.path.join(self.tmp, "cli.tar.xz")
        rc, text, err = run("snapshot", "-s", self.srcdir, "-d", self.objdir,
                            "-o", out)
        self.assertEqual((rc, err), (0, ""))
        self.assertRegex(text, r"cli\.tar\.xz: kernel %s, \d+ file\(s\), "
                         r"\d+\.\d MB \(\d+\.\d MB left out\), 5 source "
                         r"file\(s\) listed\nunpack: mkdir -p %s && tar -xf "
                         r"cli\.tar\.xz -C %s\n$" % (
                             self.kimg.build_id_hex, self.objdir,
                             self.objdir))
        with tarfile.open(out) as tar, tarfile.open(self.tar) as first:
            # (The class's archive also has what setUpClass took away.)
            self.assertEqual(tar.getnames(), [
                n for n in first.getnames() if n != "machine"])
        rc, text, err = run("snapshot", "-s", self.srcdir, "-d", self.objdir,
                            "-o", os.path.join(self.tmp, "x.rar"))
        self.assertEqual((rc, text), (1, ""))
        self.assertIn("kpatch-build: error: ", err)
        self.assertEqual(err.count("\n"), 1)


class ToolchainTest(tu.TmpCase):
    """What can be taken along as a compiler (kpb/toolchain.py)."""

    def program(self, name, text):
        p = self.path(name)
        with open(p, "w") as fh:
            fh.write("#!/bin/sh\n" + text)
        os.chmod(p, 0o755)
        return p

    def refused(self, argv, why):
        where = tempfile.mkdtemp(dir=self.tmp)
        with self.assertRaisesRegex(toolchain.ToolchainError, why):
            toolchain.take(argv, dict(os.environ), where)

    def test_refused(self):
        self.refused(["kpb-no-such-cc"], "compiler kpb-no-such-cc is not "
                                         "there")
        gcc = self.program("gcc", "echo 'gcc (FreeBSD Ports) 13.3.0'\n")
        self.refused([gcc, "-c"], "gcc is not clang: only clang can be "
                                  "taken along")
        bad = self.program("cc", "echo no such luck >&2; exit 3\n")
        self.refused(["ccache", bad], "cannot tell its version: no such luck")
        script = self.program("clang", "echo clang version 1\n")
        self.refused([script], "clang is no program that can be taken along")

    def test_word(self):
        self.assertEqual(toolchain.word_at(["cc", "-c"]), 0)
        self.assertEqual(toolchain.word_at(["/usr/local/bin/ccache", "cc"]),
                         1)
        self.assertEqual(toolchain.word_at(["ccache"]), 0)
        cmds = [build.CompileCmd("a.c", "a.o", argv) for argv in (
            ["cc", "-c", "a.c"], ["ccache", "cc", "-c", "a.c"],
            ["/usr/bin/cc", "-c", "a.c"])]
        build.with_compiler(cmds, "cc", "/o/bin/cc")
        self.assertEqual([c.argv for c in cmds], [
            ["/o/bin/cc", "-c", "a.c"], ["/o/bin/cc", "-c", "a.c"],
            ["/usr/bin/cc", "-c", "a.c"]])

    def test_environment(self):
        def env(**kw):
            return build.compiler_env(dict(kw, PATH="/bin"), "/o/bin/cc")
        self.assertEqual(env(), {"PATH": "/o/bin:/bin",
                                 "CCACHE_DISABLE": "1"})
        self.assertEqual(env(CC="/usr/bin/cc -target a --sysroot='/x y'"
                             )["CC"], "/o/bin/cc -target a '--sysroot=/x y'")
        self.assertEqual(env(CC="ccache cc -m64")["CC"], "/o/bin/cc -m64")
        with self.assertRaisesRegex(build.BuildError,
                                    "CC in the environment: "):
            env(CC="cc 'x")

    def libraries(self, text):
        """libraries() of a program for which ldd says text."""
        with mock.patch.object(toolchain, "_ask", return_value=text):
            return toolchain.libraries(sys.executable, {})

    def test_libraries(self):
        a, b = self.path("libLLVM.so.18.1"), self.path("libprivateclang.so.19")
        for p in (a, b):
            tb.write(p, "")
        # As FreeBSD's ldd says it, and as glibc's.
        self.assertEqual(self.libraries(
            "/usr/bin/cc:\n\tlibprivateclang.so.19 => %s (0x82d1c1000)\n"
            "\tlibc.so.7 => /lib/libc.so.7 (0x1)\n\tlibsys.so.7 => "
            "/lib/libsys.so.7 (0x2)\n\t[vdso] (0x82c9e4000)\n" % b),
            {"libprivateclang.so.19": b})
        self.assertEqual(self.libraries(
            "\tlinux-vdso.so.1 (0x00007ffd)\n\tlibLLVM.so.18.1 => %s "
            "(0x7f)\n\tlibm.so.6 => /lib/x86_64-linux-gnu/libm.so.6 (0x7e)\n"
            "\t/lib64/ld-linux-x86-64.so.2 (0x7d)\n" % a),
            {"libLLVM.so.18.1": a})
        for text in ("\tlibz.so.6 => not found\n",
                     "\tlibz.so.6 => not found (0x0)\n",
                     "\tlibz.so.6 => /no/such/libz.so.6 (0x1)\n"):
            with self.assertRaisesRegex(toolchain.ToolchainError,
                                        "needs libz.so.6, which is not "
                                        "there"):
                self.libraries(text)


class SelectDependTest(unittest.TestCase):
    """build.select_depend() on its own: what no build of the test tree
    gets to."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-select-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.src = os.path.join(self.tmp, "src")
        self.obj = os.path.join(self.tmp, "obj")
        for f in ("a.c", "b.c", "a.h", "unread.h"):
            tb.write(os.path.join(self.src, f), "/* %s */\n" % f)
        tb.write(os.path.join(self.obj, ".depend.a.o"), "a.o: %s %s\n" % (
            os.path.join(self.src, "a.c"), os.path.join(self.src, "a.h")))
        tb.write(os.path.join(self.obj, ".depend.b.o"), "b.o: %s\n" %
                 os.path.join(self.src, "b.c"))
        self.cmds = {n: build.CompileCmd(os.path.join(self.src, s), n,
                                         ["cc", "-c", s])
                     for n, s in (("a.o", "a.c"), ("b.o", "b.c"))}

    def select(self, *files):
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            found = build.select_depend(self.cmds, self.obj, [
                os.path.join(self.src, f) for f in files])
        return sorted(found), out.getvalue()

    def test_selected(self):
        self.assertEqual(self.select("a.h")[0], ["a.o"])
        self.assertEqual(self.select("b.c", "a.h")[0], ["a.o", "b.o"])
        # A header that no object reads: a note, and nothing to compile.
        found, log = self.select("unread.h")
        self.assertEqual(found, [])
        self.assertIn("no object of the kernel or its modules reads %s" %
                      os.path.join(self.src, "unread.h"), log)

    def test_unreadable_depend_file(self):
        dep = os.path.join(self.obj, ".depend.b.o")
        os.unlink(dep)
        os.mkdir(dep)
        with self.assertRaisesRegex(build.BuildError, re.escape(dep)):
            self.select("a.h")


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class DependSnapshotTest(CompilerSnapshotMixin, tu.BuildCase):
    """A kernel built without meta mode: the sources its .depend files
    and its makefiles name, and a build from the snapshot that takes the
    commands from make."""

    snap_args = ("--make", tu.FAKEMAKE)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A makefile of the tree that make reads (the commands come
        # from the makefiles then), older than the kernel.
        cls.kernmk = tb.write(os.path.join(cls.srcdir, "sys", "conf",
                                           "kern.mk"), "# flags\n")
        old = os.stat(cls.kernel).st_mtime_ns - 10 ** 9
        os.utime(cls.kernmk, ns=(old, old))
        cls.mkenv = mock.patch.dict(os.environ,
                                    {"KPB_FAKE_MAKEFILES": cls.kernmk})
        cls.mkenv.start()
        cls.make = shlex.split(tu.FAKEMAKE)
        cls.tar = os.path.join(cls.tmp, "GENERIC.tar.xz")
        cls.saved = snapshot.save(cls.srcdir, cls.objdir, cls.tar,
                                  make=cls.make)

    @classmethod
    def tearDownClass(cls):
        cls.mkenv.stop()
        super().tearDownClass()

    def plain(self, **kw):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            return build.build(self.args(**kw)), err.getvalue()

    def test_manifest(self):
        man, count, size, left = self.saved
        self.assertEqual((man["format"], man["commands"]), (2, "make"))
        kern = os.path.join(self.srcdir, "sys", "kern")
        self.assertEqual(sorted(man["sources"]), ["sys/conf/kern.mk"] + [
            "sys/kern/" + n for n in sorted(os.listdir(kern))])
        self.assertEqual(man["sources"]["sys/conf/kern.mk"],
                         snapshot.sha256(self.kernmk))
        with tarfile.open(self.tar) as tar:
            names = tar.getnames()
        self.assertIn(".depend.kern_demo.o", names)
        self.assertIn("Makefile", names)
        self.assertFalse([n for n in names if n.endswith(".o") and
                          not n.startswith(".depend.")])
        self.assertEqual(count, len(names) - 1)

    def test_build_from_a_snapshot(self):
        # The whole directory: no manifest, nothing to check.
        self.assertIsNone(snapshot.load(self.objdir))
        whole, log = self.build()
        self.assertNotIn("snapshot", log)
        mkpatch = self.write_patch("kern-mk.patch", "sys/conf/kern.mk",
                                   "# flags\n", "# other flags\n")
        with unpacked(self.tar, self.objdir):
            self.assertFalse(os.path.exists(
                os.path.join(self.objdir, "kern_demo.o")))
            ko, log = self.plain()
            self.assertIn("build directory from a snapshot: 6 source "
                          "file(s) are as the build read them\n", log)
            self.assertIn("compile commands from make, of the objects "
                          "whose .depend files name a patched file\n", log)
            self.assertEqual(read(ko), read(whole))
            with self.assertRaisesRegex(
                    build.BuildError, "--commands meta: the snapshot is of "
                    "a kernel built without meta mode"):
                self.plain(commands="meta")
            # A file that no object reads, and not a C file: what the
            # build makes from it, nothing here can tell.
            with self.assertRaisesRegex(
                    build.BuildError, r"no object reads .*/sys/conf/kern\.mk"
                    r", as their \.depend files tell: .* not supported"):
                self.plain(patches=[mkpatch])
            self.assertEqual(read(self.kernmk), b"# flags\n")
            # An object without its .depend file: a source it compiles
            # itself is still known, another file is not.
            os.unlink(os.path.join(self.objdir, ".depend.kern_aaa.o"))
            ko, log = self.plain()
            self.assertEqual(read(ko), read(whole))
            with self.assertRaisesRegex(
                    build.BuildError, r"no \.depend file for kern_aaa\.o: "
                    r"without meta files nothing tells whether it reads "
                    r".*/sys/conf/kern\.mk"):
                self.plain(patches=[mkpatch])

    def test_refusals(self):
        out = os.path.join(self.tmp, "x.tar")
        # A makefile changed after the kernel was built: make would not
        # tell the build's commands.
        st = os.stat(self.kernmk)
        late = os.stat(self.kernel).st_mtime_ns + 10 ** 9
        os.utime(self.kernmk, ns=(late, late))
        try:
            with self.assertRaisesRegex(
                    snapshot.SnapshotError, r"^sys/conf/kern\.mk changed "
                    "after the kernel was built"):
                snapshot.save(self.srcdir, self.objdir, out, make=self.make)
        finally:
            os.utime(self.kernmk, ns=(st.st_atime_ns, st.st_mtime_ns))
        # A make that does not say which makefiles it reads.
        with self.assertRaisesRegex(
                snapshot.SnapshotError, "'false -V .MAKE.MAKEFILES -V "
                ".OBJDIR' does not say which makefiles it reads"):
            snapshot.save(self.srcdir, self.objdir, out, make=["false"])
        # Neither meta files nor .depend files.
        bare = os.path.join(self.tmp, "bare")
        shutil.copytree(self.objdir, bare, ignore=shutil.ignore_patterns(
            ".depend.*"))
        self.addCleanup(shutil.rmtree, bare)
        with self.assertRaisesRegex(
                snapshot.SnapshotError, "%s has neither meta files "
                r"\(WITH_META_MODE\) nor \.depend files" % bare):
            snapshot.save(self.srcdir, bare, out, make=self.make)
        self.assertFalse(os.path.exists(out))

    def test_command_line(self):
        out = os.path.join(self.tmp, "cli.tar")
        rc, text, err = run("snapshot", "-s", self.srcdir, "-d", self.objdir,
                            "--make", tu.FAKEMAKE, "-o", out)
        self.assertEqual((rc, err), (0, ""))
        self.assertIn(", 6 source file(s) listed (no meta files: the "
                      "commands will come from make, the objects that "
                      "read a patch from the .depend files)\n", text)


@unittest.skipUnless(tm.NEEDS, "needs clang, ld.lld, objcopy, make, patch")
class DependModuleSnapshotTest(tm.ModuleBuildTest):
    """The modules of a kernel built without meta mode: their .depend
    files, and the makefiles their make reads where their sources are."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The module's compiler wrote no .depend files in this tree: as
        # it would have.
        for f in tm.UNITS:
            obj = os.path.join(cls.moddir, f[:-2] + ".o")
            st = os.stat(obj)
            dep = tb.write(os.path.join(cls.moddir, ".depend." + f[:-2] +
                                        ".o"), "%s.o: %s\n" % (
                f[:-2], os.path.join(cls.srcdir, "sys", "dev", "demo", f)))
            os.utime(dep, ns=(st.st_atime_ns, st.st_mtime_ns))

    def test_build_from_a_snapshot(self):
        tar = os.path.join(self.tmp, "with-modules.tar")
        both = [os.path.join(self.tree, "fix-demo.patch"), self.patch]
        whole, _log = self.build(patches=both)
        make = shlex.split(tm.FAKEMAKE)
        man = snapshot.save(self.srcdir, self.objdir, tar,
                            build.module_dirs(self.objdir), make=make)[0]
        self.assertEqual(man["commands"], "make")
        self.assertIn("sys/dev/demo/mod_main.c", man["sources"])
        self.assertIn("sys/kern/kern_demo.c", man["sources"])
        # The makefile of the module, which make reads where the
        # module's sources are.
        self.assertIn("sys/modules/demo/Makefile", man["sources"])
        with unpacked(tar, self.objdir):
            ko, log = self.build(patches=both)
            self.assertIn("compile commands from make, of the objects "
                          "whose .depend files name a patched file", log)
            self.assertEqual(read(ko), read(whole))
        # A module whose make puts its objects elsewhere.
        with mock.patch.dict(os.environ, {"KPB_FAKE_OBJDIR": "/elsewhere"}):
            with self.assertRaisesRegex(
                    snapshot.SnapshotError, "make puts the objects of the "
                    "module in /elsewhere there, not in its build "
                    "directory"):
                snapshot.save(self.srcdir, self.objdir, tar,
                              build.module_dirs(self.objdir), make=make)

    def test_snapshot_refusals(self):
        tar = os.path.join(self.tmp, "refused.tar")
        make = shlex.split(tm.FAKEMAKE)
        mods = build.module_dirs(self.objdir)

        def refused(pattern, make=make):
            with self.assertRaisesRegex(snapshot.SnapshotError, pattern):
                snapshot.save(self.srcdir, self.objdir, tar, mods,
                              make=make)
            self.assertFalse(os.path.exists(tar))

        # No make to ask.
        refused("/nonexistent/kpb-make: No such file or directory",
                ["/nonexistent/kpb-make"])
        # The module's source directory has no Makefile any more.
        mk = os.path.join(self.srcdir, "sys", "modules", "demo", "Makefile")
        os.rename(mk, mk + ".away")
        try:
            refused("no Makefile of the module where its build directory "
                    "says")
        finally:
            os.rename(mk + ".away", mk)
        # The module's compiler wrote no .depend files.
        deps = glob.glob(os.path.join(self.moddir, ".depend.*"))
        for d in deps:
            os.rename(d, d + ".away")
        try:
            refused("the module in .* has no .depend files of the compiler")
        finally:
            for d in deps:
                os.rename(d + ".away", d)
        # A .depend file that cannot be read.
        d = deps[0]
        os.rename(d, d + ".away")
        os.mkdir(d)
        try:
            refused(re.escape(d) + ": ")
        finally:
            os.rmdir(d)
            os.rename(d + ".away", d)


@unittest.skipUnless(tm.NEEDS, "needs clang, ld.lld, objcopy, make, patch")
class ModuleSnapshotTest(tm.ModuleBuildTest):
    """The modules built with the kernel are in the snapshot: a patch
    for the kernel and a module from it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tb.write_metas(cls.objdir, True)
        tm.write_module_metas(cls.moddir, os.path.join(
            cls.srcdir, "sys", "modules", "demo", "Makefile"))

    def test_build_from_a_snapshot(self):
        tar = os.path.join(self.tmp, "with-modules.tar")
        both = [os.path.join(self.tree, "fix-demo.patch"), self.patch]
        whole, _log = self.build(patches=both, commands="meta")
        man, count, size, left = snapshot.save(
            self.srcdir, self.objdir, tar, build.module_dirs(self.objdir))
        self.assertIn("sys/dev/demo/mod_main.c", man["sources"])
        self.assertIn("sys/kern/kern_demo.c", man["sources"])
        with tarfile.open(tar) as tar_:
            names = tar_.getnames()
        rel = os.path.relpath(self.moddir, self.objdir)
        for n in ("demo.ko", "demo.ko.full", "mod_main.o",
                  "mod_main.o.meta"):
            self.assertIn(os.path.join(rel, n), names)
        self.assertNotIn("kern_demo.o", names)
        with unpacked(tar, self.objdir):
            w = self.work()
            a = dict(srcdir=self.srcdir, objdir=self.objdir,
                     workdir=os.path.join(w, "work"), patches=both,
                     strip=1, jobs=2, name="fix_module", make_target=None,
                     make="false", skip_compiler_check=False,
                     check_running=False, no_module=False, hooks=None,
                     buildpatch=None, output_dir=os.path.join(w, "out"),
                     keep_line_only=False, pre_patch=None, post_patch=None,
                     pre_unpatch=None, post_unpatch=None, only=None)
            # The make of the patch module is the only one that runs.
            a["make"] = tm.FAKEMAKE
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                ko = build.build(tu.argparse.Namespace(**a))
            self.assertIn("build directory from a snapshot", err.getvalue())
            self.assertEqual(read(ko), read(whole))

    def test_with_a_module_built_outside(self):
        """A snapshot does not reach a module built outside the kernel
        build; with --kernel-patch the kernel's half comes from the
        snapshot and the module's from its own directory."""
        ext = os.path.join(self.tmp, "port", "extdemo-1.0")
        tm.external_module(ext, "extdemo")
        kw = dict(patches=[tm.external_patch(os.path.join(self.tmp,
                                                          "ext.patch"))],
                  module_dir=[ext], module_make_arg=["SYSDIR=/kpb/sys"],
                  module_src=None, name="fix_both", make=tm.FAKEMAKE,
                  kernel_patch=[os.path.join(self.tree, "fix-demo.patch"),
                                self.patch])
        whole, _log = self.build(**kw)
        tar = os.path.join(self.tmp, "kernel-only.tar")
        snapshot.save(self.srcdir, self.objdir, tar, modules=False)
        full = os.path.join(self.tmp, "all.tar")
        snapshot.save(self.srcdir, self.objdir, full,
                      build.module_dirs(self.objdir))

        def again(**more):
            w = self.work()
            a = dict(srcdir=self.srcdir, objdir=self.objdir,
                     workdir=os.path.join(w, "work"), strip=1, jobs=2,
                     make_target=None, skip_compiler_check=False,
                     check_running=False, no_module=False, hooks=None,
                     buildpatch=None, output_dir=os.path.join(w, "out"),
                     keep_line_only=False, pre_patch=None, post_patch=None,
                     pre_unpatch=None, post_unpatch=None, only=None)
            a.update(kw)
            a.update(more)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                ko = build.build(tu.argparse.Namespace(**a))
            with open(os.path.join(w, "work", "report.json")) as fh:
                rep = json.load(fh)
            return ko, err.getvalue(), {f["object"] for f in
                                        rep["patched_functions"]}
        with unpacked(full, self.objdir):
            ko, log, objs = again()
            self.assertIn("build directory from a snapshot", log)
            self.assertIn("compile commands from the meta files of %s\n" %
                          self.objdir, log)
            self.assertEqual(objs, {"kernel", "demo.ko", "extdemo.ko"})
            self.assertEqual(read(ko), read(whole))
            # Make cannot be asked about a snapshot.
            with self.assertRaisesRegex(build.BuildError, "--commands make: "
                                        "a snapshot has no objects"):
                again(commands="make")
        with unpacked(tar, self.objdir):
            # Without the modules of the kernel build: demo.ko is not
            # looked at, the module built outside still is.
            ko, log, objs = again()
            self.assertIn("the modules are not in it\n", log)
            self.assertEqual(objs, {"kernel", "extdemo.ko"})
            ko, log, objs = again(only=["extdemo.ko"])
            self.assertEqual(objs, {"extdemo.ko"})
            with self.assertRaisesRegex(
                    build.BuildError, r"--only demo\.ko: the snapshot was "
                    "made without the modules"):
                again(only=["demo.ko", "extdemo.ko"])

    def test_kept_without_modules(self):
        with_, _s, _l = snapshot.kept(self.objdir)
        without, _s, _l = snapshot.kept(self.objdir, modules=False)
        self.assertTrue([n for n in with_ if n.startswith("modules/")])
        self.assertEqual(without,
                         [n for n in with_ if not n.startswith("modules/")])


class ManifestTest(tu.TmpCase):
    """The manifest is read from a directory somebody unpacked."""

    GOOD = {"format": 1, "objdir": "/usr/obj/sys/GENERIC",
            "srcdir": "/usr/src", "build_id": "ab12", "modules": True,
            "revision": None,
            "links": {"machine": "/usr/src/sys/amd64/include"},
            "sources": {"sys/kern/kern_mib.c": "0" * 64}}

    def load(self, doc, raw=None):
        d = os.path.join(self.tmp, "obj")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, snapshot.MANIFEST), "wb") as fh:
            fh.write(json.dumps(doc).encode() if raw is None else raw)
        return snapshot.load(d)

    def test_good(self):
        self.assertEqual(self.load(self.GOOD),
                         dict(self.GOOD, commands="meta", compiler=None))
        cc = {"command": "cc", "run": "bin/cc", "files": {"bin/cc": "1" * 64}}
        self.assertEqual(self.load(dict(self.GOOD, compiler=cc))["compiler"],
                         cc)
        # A kernel built without meta mode: make tells the commands.
        self.assertEqual(self.load(dict(self.GOOD, format=2,
                                        commands="make"))["commands"],
                         "make")
        self.assertEqual(self.load(dict(self.GOOD, revision="12ab+")
                                   )["revision"], "12ab+")
        # A manifest without the word on the revision has none.
        self.assertIsNone(self.load(
            {k: v for k, v in self.GOOD.items() if k != "revision"}
        )["revision"])
        # One without links (a kernel without modules has two).
        self.assertEqual(self.load(
            {k: v for k, v in self.GOOD.items() if k != "links"}
        )["links"], {})
        self.assertIsNone(snapshot.load(self.tmp))

    def test_bad(self):
        def without(key):
            return {k: v for k, v in self.GOOD.items() if k != key}
        for doc, what in (
                ([], "not a snapshot manifest"),
                (dict(self.GOOD, format=3), "format 3, this tool reads 1 "
                 "and 2"),
                (dict(self.GOOD, format=2, commands="meta"), "commands "
                 "'meta' in a manifest of format 2"),
                (dict(self.GOOD, format=2, commands=["make"]), "commands "
                 r"\['make'\] in a manifest of format 2"),
                (dict(self.GOOD, commands="make"), "commands 'make' in a "
                 "manifest of format 1"),
                (dict(self.GOOD, format=True), "format True"),
                (without("format"), "format None"),
                (dict(self.GOOD, objdir="obj"), "no objdir"),
                (dict(self.GOOD, srcdir=5), "no srcdir"),
                (dict(self.GOOD, build_id="xyz"), "no build-id"),
                (without("build_id"), "no build-id"),
                (dict(self.GOOD, modules="yes"), "no word on modules"),
                (dict(self.GOOD, revision="HEAD"), "bad revision"),
                (dict(self.GOOD, links=[]), "bad list of links"),
                (dict(self.GOOD, links={"../machine": "/usr/src"}),
                 "bad path of a link '../machine'"),
                (dict(self.GOOD, links={"/machine": "/usr/src"}),
                 "bad path of a link"),
                (dict(self.GOOD, links={"machine": ""}),
                 "bad target of the link machine"),
                (dict(self.GOOD, links={"machine": 5}),
                 "bad target of the link machine"),
                (dict(self.GOOD, sources={}), "no list of sources"),
                (dict(self.GOOD, sources=[]), "no list of sources"),
                (dict(self.GOOD, sources={"../x": "0" * 64}),
                 "bad source path '../x'"),
                (dict(self.GOOD, sources={"/etc/passwd": "0" * 64}),
                 "bad source path"),
                (dict(self.GOOD, sources={"a//b": "0" * 64}),
                 "bad source path"),
                (dict(self.GOOD, sources={"a.c": "0" * 63}),
                 "bad digest of a.c"),
                (dict(self.GOOD, sources={"a.c": None}),
                 "bad digest of a.c"),
                (dict(self.GOOD, compiler="cc"), "bad record of the compiler"),
                (dict(self.GOOD, compiler={"command": "cc"}),
                 "bad record of the compiler"),
                (dict(self.GOOD, compiler={
                    "command": "", "run": "a", "files": {"a": "0" * 64}}),
                 "bad record of the compiler"),
                (dict(self.GOOD, compiler={
                    "command": "cc", "run": "b", "files": {"a": "0" * 64}}),
                 "bad record of the compiler"),
                (dict(self.GOOD, compiler={
                    "command": "cc", "run": "../a",
                    "files": {"../a": "0" * 64}}),
                 "bad compiler path '../a'"),
                (dict(self.GOOD, compiler={
                    "command": "cc", "run": "a", "files": {"a": "0"}}),
                 "bad digest of a")):
            with self.assertRaisesRegex(snapshot.SnapshotError, what):
                self.load(doc)
        for raw in (b"", b"{", b"\xff\xfe", b"[" * 100000):
            with self.assertRaisesRegex(snapshot.SnapshotError,
                                        "not a snapshot manifest"):
                self.load(None, raw)
        with mock.patch.object(snapshot, "MAX_MANIFEST", 10):
            with self.assertRaisesRegex(snapshot.SnapshotError,
                                        "too large for a manifest"):
                self.load(self.GOOD)

    def test_kept(self):
        d = os.path.join(self.tmp, "o")
        os.makedirs(os.path.join(d, "modules", "m"))
        os.makedirs(os.path.join(d, "empty"))
        for n in ("kernel.full", "a.o", "a.o.meta", "kernel.debug",
                  snapshot.MANIFEST, "modules/m/m.ko", "modules/m/m.o",
                  "modules/m/m.ko.debug"):
            tb.write(os.path.join(d, n), "x" * 10)
        os.symlink("/nowhere", os.path.join(d, "machine"))
        os.symlink(d, os.path.join(d, "modules", "m", "x86"))
        os.mkfifo(os.path.join(d, "pipe"))
        keep, size, left = snapshot.kept(d)
        self.assertEqual(keep, ["a.o.meta", "kernel.full", "machine",
                                "modules/m/m.ko", "modules/m/m.o",
                                "modules/m/x86"])
        self.assertEqual((size, left), (40, 40))


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class IndexTest(tu.BuildCase):
    """'kpatch-build index': the list of published patches."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.out = os.path.join(cls.tmp, "published")
        os.mkdir(cls.out)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), \
                mock.patch.object(tu.KernelImage, "live_patch_side",
                                  new_callable=mock.PropertyMock,
                                  return_value="livepatch"):
            me = cls("test_entry")
            cls.ko = build.build(me.args(name="fix_demo",
                                         output_dir=cls.out))
            cls.all = build.build(me.args(
                name="fix_all", output_dir=cls.out, replace=True,
                replace_set=["fix_demo", "older"]))
        cls.bid = cls.kimg.build_id_hex

    def test_entry(self):
        e = index.entry(self.ko, "https://example.org/patches/")
        self.assertEqual(e, {
            "file": "fix_demo.ko", "size": os.path.getsize(self.ko),
            "sha256": snapshot.sha256(self.ko), "build_id": self.bid,
            "url": "https://example.org/patches/fix_demo.ko",
            "sets": [{"name": "fix_demo",
                      "functions": len(module.PatchModule(
                          self.ko).sets[0]["funcs"]),
                      "cumulative": False, "replaces": [],
                      "per_thread": False}],
            "modules": []})
        e = index.entry(self.all)
        self.assertNotIn("url", e)
        self.assertEqual((e["sets"][0]["cumulative"],
                          e["sets"][0]["replaces"]),
                         (True, ["fix_demo", "older"]))
        odd = os.path.join(self.tmp, "odd name.ko")
        shutil.copy(self.ko, odd)
        with self.assertRaisesRegex(index.IndexFileError, "a file name of"):
            index.entry(odd)
        with self.assertRaisesRegex(module.ModuleError, "no 'kpatch_info'"):
            index.entry(self.kernel)

    def test_write_read_select(self):
        path = os.path.join(self.tmp, "index.json")
        index.write(path, [index.entry(self.all), index.entry(self.ko)])
        entries = index.read(path)
        self.assertEqual([e["file"] for e in entries],
                         ["fix_all.ko", "fix_demo.ko"])
        self.assertEqual(index.select(entries, self.bid.upper() + "\n"),
                         entries)
        self.assertEqual(index.select(entries, "00"), [])
        with self.assertRaisesRegex(index.IndexFileError,
                                    "is not a build-id"):
            index.select(entries, "running?")
        # A second kernel's patch joins the list; the same file again
        # takes the place of its entry.
        other = dict(index.entry(self.ko), file="other.ko", build_id="00ff")
        index.write(path, [other], update=True)
        self.assertEqual([e["file"] for e in index.read(path)],
                         ["other.ko", "fix_all.ko", "fix_demo.ko"])
        index.write(path, [dict(other, size=1)], update=True)
        got = index.read(path)
        self.assertEqual(len(got), 3)
        self.assertEqual(got[0]["size"], 1)
        index.write(path, [other])
        self.assertEqual(len(index.read(path)), 1)
        with self.assertRaisesRegex(index.IndexFileError,
                                    "other.ko: two modules of one file name"):
            index.write(path, [other, other])
        with self.assertRaisesRegex(index.IndexFileError, "nodir/i.json"):
            index.write(os.path.join(self.tmp, "nodir", "i.json"), [other])

    def test_time_of_issue(self):
        path = os.path.join(self.tmp, "issued.json")
        self.addCleanup(os.unlink, path)
        e = index.entry(self.ko)

        def write_at(t, **kw):
            with mock.patch.object(index.time, "time", return_value=t):
                index.write(path, [e], **kw)
            return index.read_doc(path)["issued"]
        self.assertEqual(write_at(1000.7), 1000)
        # Always later than the list it is written over, even when the
        # clock went back, with --update or not.
        self.assertEqual(write_at(1000), 1001)
        self.assertEqual(write_at(500, update=True), 1002)
        self.assertEqual(write_at(2000), 2000)
        # A file there that is not a list is written over (but not
        # with update, which keeps its entries).
        tb.write(path, "{")
        self.assertEqual(write_at(1500), 1500)
        tb.write(path, "{")
        with self.assertRaisesRegex(index.IndexFileError,
                                    "not an index of patches"):
            write_at(1500, update=True)
        # A list of before the time of issue reads; it has none.
        tb.write(path, json.dumps({"format": 1, "patches": [e]}))
        self.assertEqual(index.read_doc(path), {"issued": None,
                                                "patches": [e]})
        self.assertEqual(write_at(7), 7)
        self.assertIn('"issued": 7,', read(path).decode())

    def test_fresh(self):
        d = os.path.join(self.tmp, "fresh")
        os.mkdir(d)
        self.addCleanup(shutil.rmtree, d)
        seen = os.path.join(d, "patches.seen")
        day = 86400
        index.fresh(10 * day, "l.json", max_age=3 * day, now=12 * day)
        with self.assertRaisesRegex(
                index.IndexFileError, r"l.json: issued 1970-01-11 00:00:00 "
                r"UTC, more than 1.5 day\(s\) ago"):
            index.fresh(10 * day, "l.json", max_age=1.5 * day, now=12 * day)
        with self.assertRaisesRegex(index.IndexFileError,
                                    "l.json: the list does not say when"):
            index.fresh(None, "l.json", seen)
        # The first list taken is recorded; a later one moves the
        # record on; the same one again is taken; an older one is not.
        index.fresh(200, "l.json", seen)
        self.assertEqual(read(seen), b"200\n")
        index.fresh(300, "l.json", seen)
        index.fresh(300, "l.json", seen)
        self.assertEqual(read(seen), b"300\n")
        with self.assertRaisesRegex(
                index.IndexFileError, r"l.json: issued 1970-01-01 00:03:20 "
                r"UTC, before the list taken last \(1970-01-01 00:05:00 "
                r"UTC, .*patches.seen\): an old list served again\?"):
            index.fresh(200, "l.json", seen)
        self.assertEqual(read(seen), b"300\n")
        for bad in ("", "x", "-1", "1.5", "9" * 70, "\xff"):
            tb.write(seen, bad)
            with self.assertRaisesRegex(index.IndexFileError,
                                        "not a time of issue that"):
                index.fresh(400, "l.json", seen)
        with self.assertRaisesRegex(index.IndexFileError, "nodir/s"):
            index.fresh(400, "l.json", os.path.join(d, "nodir", "s"))
        self.assertEqual(index.when(10 ** 30), "at %d" % 10 ** 30)

    def test_verify(self):
        entries = [index.entry(self.ko), index.entry(self.all)]
        self.assertEqual(index.verify(entries, self.out), [])
        d = os.path.join(self.tmp, "fetched")
        os.mkdir(d)
        self.addCleanup(shutil.rmtree, d)
        data = bytearray(read(self.ko))
        data[-1] ^= 1
        tb.write(os.path.join(d, "fix_all.ko"), "short")
        with open(os.path.join(d, "fix_demo.ko"), "wb") as fh:
            fh.write(data)
        self.assertEqual(index.verify(entries, d), [
            "fix_demo.ko: another file than the index describes (SHA-256)",
            "fix_all.ko: 5 bytes, the index says %d" %
            os.path.getsize(self.all)])
        os.unlink(os.path.join(d, "fix_all.ko"))
        self.assertEqual(index.verify(entries[1:], d),
                         ["fix_all.ko: not there"])

    def test_bad_index(self):
        good = index.entry(self.ko)
        path = os.path.join(self.tmp, "bad.json")

        def load(doc, raw=None):
            with open(path, "wb") as fh:
                fh.write(json.dumps(doc).encode() if raw is None else raw)
            return index.read(path)
        self.assertEqual(load({"format": 1, "patches": [good]}), [good])
        for doc, what in (
                ([], "not an index of patches"),
                ({"format": "1"}, "not an index of patches"),
                ({"format": True}, "not an index of patches"),
                ({"format": 2, "patches": []}, "format 2, this tool reads"),
                ({"format": 1}, "no list of patches"),
                ({"format": 1, "issued": "1", "patches": []},
                 "bad time of issue"),
                ({"format": 1, "issued": True, "patches": []},
                 "bad time of issue"),
                ({"format": 1, "issued": -1, "patches": []},
                 "bad time of issue"),
                ({"format": 1, "issued": 1.5, "patches": []},
                 "bad time of issue"),
                ({"format": 1, "patches": [5]}, "an entry is not an object"),
                ({"format": 1, "patches": [good, good]},
                 "fix_demo.ko is listed twice"),
                ({"format": 1, "patches": [dict(good, file="../x.ko")]},
                 "bad file name"),
                ({"format": 1, "patches": [dict(good, file=None)]},
                 "bad file name"),
                ({"format": 1, "patches": [dict(good, size=-1)]},
                 "bad size"),
                ({"format": 1, "patches": [dict(good, size=True)]},
                 "bad size"),
                ({"format": 1, "patches": [dict(good, sha256="00")]},
                 "bad sha256"),
                ({"format": 1, "patches": [dict(good, build_id="zz")]},
                 "bad build_id"),
                ({"format": 1, "patches": [dict(good, url="a b")]},
                 "bad url"),
                ({"format": 1, "patches": [dict(good, sets=None)]},
                 "no sets"),
                ({"format": 1, "patches": [dict(good, sets=[{"name": "a b"}])
                                           ]}, "bad set"),
                ({"format": 1, "patches": [dict(good, sets=[
                    {"name": "a", "replaces": ["x y"]}])]},
                 "bad list of replaced sets")):
            with self.assertRaisesRegex(index.IndexFileError, what):
                load(doc)
        for raw in (b"", b"{", b"\xff", b"[" * 100000):
            with self.assertRaisesRegex(index.IndexFileError,
                                        "not an index of patches"):
                load(None, raw)
        with mock.patch.object(index, "MAX_INDEX", 10):
            with self.assertRaisesRegex(index.IndexFileError, "too large"):
                load({"format": 1, "patches": [good]})
        with self.assertRaisesRegex(index.IndexFileError,
                                    "not an index of patches"):
            index.read(os.path.join(self.tmp, "none.json"))

    def test_command_line(self):
        path = os.path.join(self.tmp, "cli-index.json")
        rc, out, err = run("index", "-o", path, "--base-url",
                           "https://example.org/p", self.ko)
        self.assertEqual((rc, out, err),
                         (0, "%s: 1 patch(es) for 1 kernel(s)\n" % path, ""))
        rc, out, err = run("index", "-o", path, "--update", self.all)
        self.assertEqual((rc, out), (0, "%s: 2 patch(es) for 1 kernel(s)\n"
                                     % path))
        rc, out, err = run("index", "--select", self.bid, path)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, "".join("%s\t%s\t%s\t%s\n" % row for row in (
            ("fix_all.ko", snapshot.sha256(self.all), "fix_all", "-"),
            ("fix_demo.ko", snapshot.sha256(self.ko), "fix_demo",
             "https://example.org/p/fix_demo.ko"))))
        rc, out, err = run("index", "--select", "00", path)
        self.assertEqual((rc, out), (0, ""))
        self.assertEqual(err, "kpatch-build: no patch for the kernel 00 in "
                         "%s\n" % path)
        with mock.patch.object(build, "running_build_id",
                               return_value=self.bid):
            rc, out, err = run("index", "--select", "running", "--verify",
                               self.out, path)
        self.assertEqual((rc, out.count("\n"), err), (0, 2, ""))
        with mock.patch.object(build, "running_build_id", return_value=None):
            rc, out, err = run("index", "--select", "running", path)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("no kern.build_id here", err)
        rc, out, err = run("index", "--verify", self.tmp, path)
        self.assertEqual((rc, err), (1, ""))
        self.assertEqual(out, "problem: fix_all.ko: not there\n"
                         "problem: fix_demo.ko: not there\n")
        for argv, what in (
                (["index", self.ko], "-o INDEX.json, or --select"),
                (["index", "--select", "00", path, path],
                 "take one index file"),
                (["index", "--select", "00"], "take one index file"),
                (["index", "-o", path], "no patch module to list"),
                (["index", "--verify", self.out, "-o", path, path],
                 "read an index; -o, --update, --base-url and --sign-key "
                 "write one"),
                (["index", "--select", "00", "--sign-key", "k.pem", path],
                 "read an index; -o, --update, --base-url and --sign-key "
                 "write one"),
                (["index", "-o", path, "--signature", path + ".s", self.ko],
                 "--signature without --sign-key"),
                (["index", "-o", path, self.kernel], "no 'kpatch_info'")):
            rc, out, err = run(*argv)
            self.assertEqual((rc, out), (1, ""), argv)
            self.assertIn(what, err)
            self.assertEqual(err.count("\n"), 1)

    @unittest.skipUnless(shutil.which("openssl"), "needs openssl")
    def test_signed(self):
        d = os.path.join(self.tmp, "signed")
        os.mkdir(d)
        self.addCleanup(shutil.rmtree, d)
        key, pub = keypair(d, "publisher")
        rsa, rsa_pub = keypair(d, "rsa", "RSA", "rsa_keygen_bits:2048")
        other_pub = keypair(d, "other")[1]
        path = os.path.join(d, "index.json")
        entries = [index.entry(self.ko), index.entry(self.all)]
        index.write(path, entries, key=key)
        self.assertEqual(index.read(path, pub), index.read(path))
        # A machine without the tool checks it so.
        p = subprocess.run(["openssl", "dgst", "-sha256", "-verify", pub,
                            "-signature", path + ".sig", path],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((p.returncode, p.stdout.strip()),
                         (0, b"Verified OK"))
        with self.assertRaisesRegex(
                index.IndexFileError, r"index.json: .*index.json.sig is not "
                r"a signature of this list by the key .*other.pub \(another "
                r"key, or the list was changed\)"):
            index.read(path, other_pub)
        # An RSA key, and a signature with a name of its own.
        sig = os.path.join(d, "elsewhere")
        index.write(path, entries, key=rsa, signature=sig)
        self.assertEqual(len(index.read(path, rsa_pub, sig)), 2)
        # One byte of the list changed (the name of a set): refused
        # before the list is read.
        data = read(path)
        with open(path, "wb") as fh:
            fh.write(data.replace(b'"fix_all"', b'"fix_alm"', 1))
        self.assertEqual(index.read(path)[0]["sets"][0]["name"], "fix_alm")
        with self.assertRaisesRegex(index.IndexFileError,
                                    "is not a signature of this list"):
            index.read(path, rsa_pub, sig)
        with open(path, "wb") as fh:
            fh.write(data)
        index.read(path, rsa_pub, sig)
        os.unlink(sig)
        with self.assertRaisesRegex(index.IndexFileError,
                                    "index.json: not signed: no .*elsewhere"):
            index.read(path, rsa_pub, sig)
        # A private key where the public one belongs, a key that is not
        # there: openssl's own word.
        index.write(path, entries, key=key)
        with self.assertRaisesRegex(
                index.IndexFileError, r"cannot check .*index.json.sig with "
                r".*publisher.pem \(openssl: [^\n]*\)\Z"):
            index.read(path, key)
        with self.assertRaisesRegex(
                index.IndexFileError,
                r"none.pem: cannot sign with it \(openssl: [^\n]*\)\Z"):
            index.write(path, entries[:1], key=os.path.join(d, "none.pem"))
        self.assertEqual(len(index.read(path, pub)), 2,
                         "a list that could not be signed is not written")
        with mock.patch.object(index.shutil, "which", return_value=None):
            for call in (lambda: index.read(path, pub),
                         lambda: index.write(path, entries, key=key)):
                with self.assertRaisesRegex(index.IndexFileError,
                                            r"openssl\(1\) is not here"):
                    call()
        self.assertEqual(len(index.read(path, pub)), 2)

    @unittest.skipUnless(shutil.which("openssl"), "needs openssl")
    def test_signed_command_line(self):
        d = os.path.join(self.tmp, "signed-cli")
        os.mkdir(d)
        self.addCleanup(shutil.rmtree, d)
        key, pub = keypair(d, "publisher")
        other_pub = keypair(d, "other")[1]
        path = os.path.join(d, "patches.json")
        rc, out, err = run("index", "-o", path, "--sign-key", key, self.ko)
        self.assertEqual((rc, out, err), (0, "%s: 1 patch(es) for 1 "
                                          "kernel(s), signed: %s.sig\n" %
                                          (path, path), ""))
        rc, out, err = run("index", "--pubkey", pub, path)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, "fix_demo.ko\t%s\tfix_demo\t-\n" %
                         snapshot.sha256(self.ko))
        with mock.patch.object(build, "running_build_id",
                               return_value=self.bid):
            rc, out, err = run("index", "--select", "running", "--pubkey",
                               pub, "--verify", self.out, path)
        self.assertEqual((rc, out.count("\n"), err), (0, 1, ""))
        rc, out, err = run("index", "--select", self.bid, path)
        self.assertEqual((rc, out.count("\n")), (0, 1))
        self.assertEqual(err, "kpatch-build: %s.sig is not checked: give "
                         "the publisher's public key with --pubkey\n" % path)
        rc, out, err = run("index", "--select", self.bid, "--pubkey",
                           other_pub, path)
        self.assertEqual((rc, out, err.count("\n")), (1, "", 1))
        self.assertIn("is not a signature of this list", err)
        # A list written again without the key: the signature there is
        # not one of it, and is not taken for one.
        rc, out, err = run("index", "-o", path, "--update", self.all)
        self.assertEqual((rc, out), (0, "%s: 2 patch(es) for 1 kernel(s)\n"
                                     % path))
        self.assertEqual(err, "kpatch-build: %s.sig was not made for this "
                         "list: sign the list (--sign-key) or remove it\n"
                         % path)
        rc, out, err = run("index", "--pubkey", pub, path)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("is not a signature of this list", err)
        sig = os.path.join(d, "patches.sig")
        rc, out, err = run("index", "-o", path, "--sign-key", key,
                           "--signature", sig, "--update", self.ko)
        self.assertEqual((rc, err), (0, ""))
        rc, out, err = run("index", "--pubkey", pub, "--signature", sig,
                           path)
        self.assertEqual((rc, out.count("\n"), err), (0, 2, ""))
        # The time of issue: the list taken last is recorded, and an
        # older one, signed as well, is refused.
        older = os.path.join(d, "older.json")
        shutil.copy(path, older)
        shutil.copy(sig, older + ".sig")
        rc, out, err = run("index", "-o", path, "--sign-key", key,
                           "--update", self.ko)
        self.assertEqual((rc, err), (0, ""))
        seen = os.path.join(d, "seen")
        for p in (older, path, path):
            rc, out, err = run("index", "--pubkey", pub, "--seen", seen,
                               "--max-age", "1", p)
            self.assertEqual((rc, out.count("\n"), err), (0, 2, ""))
        self.assertEqual(int(read(seen)), index.read_doc(path)["issued"])
        rc, out, err = run("index", "--pubkey", pub, "--seen", seen, older)
        self.assertEqual((rc, out, err.count("\n")), (1, "", 1))
        self.assertIn("an old list served again?", err)
        # Signed again with no module: the same entries, a new time.
        before = index.read_doc(path)
        rc, out, err = run("index", "-o", path, "--update", "--sign-key",
                           key)
        self.assertEqual((rc, err), (0, ""))
        after = index.read_doc(path, pub)
        self.assertEqual(after["patches"], before["patches"])
        self.assertGreater(after["issued"], before["issued"])
        with mock.patch.object(index.time, "time",
                               return_value=time.time() + 3 * 86400):
            rc, out, err = run("index", "--pubkey", pub, "--max-age", "2",
                               path)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("more than 2 day(s) ago", err)
        for argv, what in (
                (["index", "--seen", seen, path], "need --pubkey"),
                (["index", "--select", "00", "--max-age", "1", path],
                 "need --pubkey"),
                (["index", "--pubkey", pub, "--max-age", "0", path],
                 "a number of days above 0"),
                (["index", "--pubkey", pub, "--max-age", "nan", path],
                 "a number of days above 0")):
            rc, out, err = run(*argv)
            self.assertEqual((rc, out, err.count("\n")), (1, "", 1), argv)
            self.assertIn(what, err)


if __name__ == "__main__":
    unittest.main()
