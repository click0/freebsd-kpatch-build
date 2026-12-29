"""test_bmeta.py — compile commands from bmake meta files (kpatch-build)

The reader (kpb/bmeta.py) on hand-written meta and .depend files, the
choice of objects (build.discover_meta) on a hand-made build directory,
and the 'build' command on the fake tree of the pipeline test with meta
files: written by hand in both flavours (filemon data, or the compiler's
.depend files), by a real bmake in meta mode where one is installed, and
by a bmake with filemon(4) on FreeBSD (kept in tests/fixtures/filemon).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import contextlib
import io
import os
import re
import shutil
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import test_pipeline as tp  # noqa: E402
import test_units as tu  # noqa: E402
from kpb import bmeta, build  # noqa: E402

FILEMON_HEAD = ["-- filemon acquired metadata --", "# filemon version 5",
                "# Target pid 100", "# Start 1796578403.000001", "V 5"]
FILEMON_TAIL = ["X 100 0 0", "# Stop 1796578404.000001", "# Bye bye"]


def meta_text(objdir, target, cmds, oodate=None, filemon=None, output=""):
    """A meta file as bmake writes it."""
    lines = ["# Meta data file %s" % os.path.join(objdir, target + ".meta")]
    lines += ["CMD " + c for c in cmds]
    lines += ["CWD " + objdir, "TARGET " + target]
    if oodate:
        lines.append("OODATE " + oodate)
    lines += ["-- command output --", output]
    if filemon is not None:
        lines += FILEMON_HEAD + filemon + FILEMON_TAIL
    return "\n".join(lines) + "\n"


def write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    return path


class MetaFileTest(tu.TmpCase):

    def parse(self, text):
        return bmeta.MetaFile(write(self.path("x.o.meta"), text))

    def test_header(self):
        m = self.parse(meta_text(
            "/obj", "x.o", ["cc -c -O2 /src/x.c", "@:"], "/src/x.c x.h",
            output="x.c:1: warning: CMD not a command\nTARGET fooled"))
        self.assertEqual(m.cmds, ["cc -c -O2 /src/x.c", "@:"])
        self.assertEqual((m.cwd, m.target), ("/obj", "x.o"))
        self.assertEqual(m.oodate, ["/src/x.c", "x.h"])
        self.assertIsNone(m.reads)
        self.assertEqual(m.shell_commands(), ["cc -c -O2 /src/x.c", ":"])

    def test_commands(self):
        m = self.parse(
            "# Meta data file /obj/x.o.meta\n"
            "CMD @-+ cc -c \\\n"
            "    -DX='a b' /src/x.c\n"
            "CMD -@echo one\necho two\n"
            "CMD\n"
            "ENV PATH=/bin\n"
            "second line of a value\n"
            "CWD /obj\nTARGET x.o\n-- command output --\n")
        self.assertEqual(m.cmds, ["@-+ cc -c \\\n    -DX='a b' /src/x.c",
                                  "-@echo one\necho two", ""])
        self.assertEqual([c.split() for c in m.shell_commands()], [
            ["cc", "-c", "-DX='a", "b'", "/src/x.c"],
            ["echo", "one", ";", "echo", "two"], []])
        self.assertEqual(m.mentions(), {
            ("/obj", w) for w in ("cc", "/src/x.c", "echo", "one", "two")})
        m = self.parse(meta_text("/obj", "x", [
            "(cd /a; cat b/c.src) > x && sh /d/e.sh</f/g.in | tee 'h i'"],
            "j.h /k/l.h"))
        self.assertEqual(m.mentions(), {
            ("/obj", w) for w in ("cd", "/a", "cat", "b/c.src", "x", "sh",
                                  "/d/e.sh</f/g.in", "tee", "h i", "j.h",
                                  "/k/l.h")})
        # Not a line a shell would take: the words as they stand.
        m = self.parse(meta_text("/obj", "x", ["echo 'open /src/q.c"]))
        self.assertEqual(m.mentions(), {
            ("/obj", w) for w in ("echo", "'open", "/src/q.c")})

    def test_filemon(self):
        m = self.parse(meta_text("/obj", "x.o", ["cc -c /src/x.c"], filemon=[
            "E 100 /bin/sh",
            "F 100 101",
            "E 101 /usr/bin/cc",
            "R 101 /src/x.c",
            "R 101 machine/param.h",
            "W 101 x.o",
            "C 101 /src/sys",
            "R 101 sys/a.h",
            "F 101 102",
            "C 102 kern",
            "R 102 b.h",
            "R 100 c.h",
            "A 100 dir",
            "D 100 x.tmp",
            "M 100 'x.tmp' 'x.o'",
            "R 100",
            "R",
            "Rubbish",
            "",
        ]))
        self.assertEqual(m.reads, {
            ("/obj", "/bin/sh"), ("/obj", "/usr/bin/cc"),
            ("/obj", "/src/x.c"), ("/obj", "machine/param.h"),
            ("/src/sys", "sys/a.h"), ("/src/sys/kern", "b.h"),
            ("/obj", "c.h")})
        # An empty section is still filemon data: nothing was read.
        m = self.parse(meta_text("/obj", "x.o", ["true"], filemon=[]))
        self.assertEqual(m.reads, set())

    def test_not_a_meta_file(self):
        for text in ("", "\n", "CMD cc -c x.c\n", "TARGET x.o\n",
                     "CWD /obj\n", "CWD obj\nTARGET x.o\n",
                     "TARGET\nCWD /obj\n", "\0\xff\0",
                     # filemon records, but no directory to read them in
                     "TARGET x.o\n-- command output --\n"
                     "-- filemon acquired metadata --\nC 1 /a\nR 1 b\n"):
            with self.assertRaisesRegex(bmeta.MetaError, "not a meta file"):
                self.parse(text)
        with self.assertRaisesRegex(bmeta.MetaError, "x.o.meta: No such"):
            bmeta.MetaFile(self.path("missing/x.o.meta"))
        with self.assertRaisesRegex(bmeta.MetaError, "directory"):
            bmeta.MetaFile(self.tmp)
        with mock_size(1):
            with self.assertRaisesRegex(bmeta.MetaError, "too large"):
                self.parse("CWD /obj\nTARGET x.o\n")

    def test_depend_file(self):
        p = write(self.path(".depend.x.o"),
                  "x.o: /src/sys/kern/x.c opt_global.h \\\n"
                  "  /src/sys/sys/param.h machine/_types.h \\\n"
                  "  /src/with\\ space/a$$b.h\n"
                  "\n"
                  "/src/sys/sys/param.h:\n"
                  "y.o:\tz.h\n"
                  "no rule here\n")
        self.assertEqual(bmeta.read_depend(p, "/obj"), {
            ("/obj", w) for w in ("/src/sys/kern/x.c", "opt_global.h",
                                  "/src/sys/sys/param.h", "machine/_types.h",
                                  "/src/with space/a$b.h", "z.h")})
        self.assertIsNone(bmeta.read_depend(self.path("none"), "/obj"))
        with self.assertRaisesRegex(bmeta.MetaError, "directory"):
            bmeta.read_depend(self.tmp, "/obj")
        with mock_size(1):
            with self.assertRaisesRegex(bmeta.MetaError, "too large"):
                bmeta.read_depend(p, "/obj")

    def test_scan(self):
        with self.assertRaises(bmeta.NoMeta):
            bmeta.scan(self.tmp)
        write(self.path("vers.c.meta"), meta_text(self.tmp, "vers.c",
                                                  ["sh newvers.sh"]))
        write(self.path("x.o"))
        with self.assertRaisesRegex(bmeta.MetaError, "no meta files"):
            bmeta.scan(self.tmp)
        write(self.path("x.o.meta"), meta_text(self.tmp, "x.o",
                                               ["cc -c x.c"]))
        write(self.path("sub/y.o.meta"), "not read")
        self.assertEqual([m.target for m in bmeta.scan(self.tmp)],
                         ["vers.c", "x.o"])
        with self.assertRaisesRegex(bmeta.MetaError, "No such"):
            bmeta.scan(self.path("missing"))

    def test_resolver(self):
        os.makedirs(self.path("real/inc"))
        os.symlink("real/inc", self.path("machine"))
        real = bmeta.Resolver()
        want = os.path.realpath(self.path("real/inc/a.h"))
        self.assertEqual(real(self.tmp, "machine/a.h"), want)
        self.assertEqual(real("/elsewhere", self.path("machine/a.h")), want)
        self.assertEqual(real(self.tmp, "./machine//a.h"), want)
        self.assertEqual(real(self.tmp, "a\0b"),
                         os.path.join(self.tmp, "a\0b"))
        self.assertEqual(len(real.known), 4)


@contextlib.contextmanager
def mock_size(limit):
    old = bmeta.MAX_SIZE
    bmeta.MAX_SIZE = limit
    try:
        yield
    finally:
        bmeta.MAX_SIZE = old


class HandMadeTree:
    """A build directory made by hand in tmp: two objects, a header each
    (one behind the 'machine' link), a generated header and the link
    step.  tree() writes its meta files."""

    def __init__(self, tmp):
        self.src = os.path.join(tmp, "src/sys")
        self.obj = os.path.join(tmp, "obj")
        for f in ("kern/a.c", "kern/b.c", "kern/gen.src", "tools/gen.awk",
                  "sys/h.h", "amd64/include/m.h", "conf/ldscript",
                  "conf/newvers.sh", "kern/unused.c"):
            write(os.path.join(self.src, f))
        os.makedirs(self.obj)
        os.symlink(os.path.join(self.src, "amd64/include"),
                   os.path.join(self.obj, "machine"))
        for f in ("a.o", "b.o", "vers.o", "gen.h", "vers.c", "kernel.full"):
            write(os.path.join(self.obj, f))
        self.cc = {n: "cc -target x86_64-unknown-freebsd16.0 -c -O2 -I. "
                      "-I%s -MD -MF.depend.%s.o -MT%s.o %s/kern/%s.c" %
                      (self.src, n, n, self.src, n) for n in "ab"}
        self.deps = {"a": ["%s/kern/a.c" % self.src, "machine/m.h", "gen.h"],
                     "b": ["%s/kern/b.c" % self.src,
                           "%s/sys/h.h" % self.src]}

    def meta(self, target, cmds, **kw):
        return write(os.path.join(self.obj, target + ".meta"),
                     meta_text(self.obj, target, cmds, **kw))

    def tree(self, filemon=True, depend=False):
        for n in "ab":
            reads = ["E 101 /usr/bin/cc"] + \
                ["R 101 " + d for d in self.deps[n]] + ["W 101 %s.o" % n]
            self.meta(n + ".o", [self.cc[n], "@:"],
                      filemon=reads if filemon else None)
            if depend:
                write(os.path.join(self.obj, ".depend.%s.o" % n),
                      "%s.o: %s\n" % (n, " \\\n  ".join(self.deps[n])))
        self.meta("gen.h", ["awk -f %s/tools/gen.awk %s/kern/gen.src -h" %
                            (self.src, self.src)])
        self.meta("vers.c", ["MAKE=make sh %s/conf/newvers.sh GENERIC" %
                             self.src],
                  oodate="%s/conf/newvers.sh %s/sys/h.h a.o b.o" %
                  (self.src, self.src))
        self.meta("vers.o", ["cc -c -O2 vers.c"])
        self.meta("kernel.full", [
            "@rm -f kernel.full", "@echo linking kernel.full",
            "@ld -T %s/conf/ldscript -o kernel.full a.o b.o vers.o" %
            self.src])

    def module(self, filemon=True, depend=False, metas=True):
        """A module built with the kernel, in its directory under
        'modules' of the build directory: one object (its own source,
        which also reads sys/h.h), a generated header and the link
        steps.  Returns the directory."""
        d = os.path.join(self.obj, "modules" + self.src, "modules", "demo")
        write(os.path.join(self.src, "dev/demo/m.c"))
        for f in ("m.o", "vnode_if.h", "demo.ko.full", "demo.ko"):
            write(os.path.join(d, f))
        if not metas:
            return d
        cc = "cc -target x86_64-unknown-freebsd16.0 -c -O2 -DKLD_MODULE " \
             "-I. -I%s -MD -MF.depend.m.o -MTm.o %s/dev/demo/m.c" % (
                 self.src, self.src)
        deps = ["%s/dev/demo/m.c" % self.src, "%s/sys/h.h" % self.src,
                "vnode_if.h"]

        def meta(target, cmds, **kw):
            write(os.path.join(d, target + ".meta"),
                  meta_text(d, target, cmds, **kw))

        meta("m.o", [cc, ""], filemon=["E 301 /usr/bin/cc"] +
             ["R 301 " + x for x in deps] if filemon else None)
        if depend:
            write(os.path.join(d, ".depend.m.o"),
                  "m.o: %s\n" % " \\\n  ".join(deps))
        meta("vnode_if.h", ["awk -f %s/tools/gen.awk %s/kern/gen.src -h" %
                            (self.src, self.src)])
        meta("demo.ko.full", ["ld -r -o demo.ko.full m.o",
                              ":> export_syms"], oodate="m.o")
        meta("demo.ko", ["objcopy --strip-debug demo.ko.full demo.ko"],
             oodate="demo.ko.full")
        return d


# Meta files that bmake wrote with filemon(4) on a FreeBSD host for two
# trees that stood in GUEST there (tests/fixtures/filemon/README.md).
FILEMON_FIX = os.path.join(tp.FIX, "filemon")
GUEST = "/kpbtree"


def header_tree(t):
    """The second tree of those fixtures, in t/hdr: two sources and their
    headers (one behind the 'machine' link of the build directory), a
    header the build generates in another directory, and an object that
    is compiled after a 'cd'.  Returns (sources, build directory); the
    Makefile there builds it."""
    src = os.path.join(t, "hdr", "src", "sys")
    obj = os.path.join(t, "hdr", "obj")
    write(os.path.join(src, "kern/a.c"),
          '#include <sys/h.h>\n#include <machine/m.h>\n#include "gen.h"\n'
          "int a(void) { return H + M + GEN; }\n")
    write(os.path.join(src, "kern/b.c"),
          "#include <sys/h.h>\nint b(void) { return H; }\n")
    write(os.path.join(src, "sys/h.h"), "#define H 1\n")
    write(os.path.join(src, "amd64/include/m.h"), "#define M 2\n")
    write(os.path.join(src, "kern/gen.src"), "3\n")
    write(os.path.join(obj, "Makefile"), "\n".join([
        "S=\t%s" % src,
        "CC=\tclang",
        "CFLAGS=\t-O2 -ffreestanding -nostdinc -I. -I$(S)",
        "",
        "all: a.o b.o",
        "",
        "machine:",
        "\tln -sf $(S)/amd64/include machine",
        "",
        "gen.h: $(S)/kern/gen.src",
        '\t(cd $(S)/kern && echo "#define GEN `cat gen.src`") > gen.h',
        "",
        "a.o: $(S)/kern/a.c gen.h machine",
        "\t$(CC) -c $(CFLAGS) $(S)/kern/a.c",
        "",
        "b.o: $(S)/kern/b.c machine",
        "\tcd $(S)/kern && $(CC) -c $(CFLAGS) -I%s -o %s/b.o b.c" %
        (obj, obj),
        ""]))
    return src, obj


def place_metas(which, objdir, root):
    """Put the fixture meta files of a tree ('kernel': tp.fake_tree(),
    'hdr': header_tree()) into its build directory; root is where the
    tree stands here."""
    d = os.path.join(FILEMON_FIX, which)
    for n in sorted(os.listdir(d)):
        if n.endswith(bmeta.SUFFIX):
            with open(os.path.join(d, n)) as fh:
                write(os.path.join(objdir, n), fh.read().replace(GUEST, root))


class RealFilemonTest(tu.TmpCase):
    """What filemon(4) recorded on FreeBSD: reads by a path relative to
    the directory of the process, after a chdir (C) and in a child (F)."""

    def setUp(self):
        super().setUp()
        self.tmp = os.path.realpath(self.tmp)
        self.src, self.obj = header_tree(self.tmp)
        os.symlink(os.path.join(self.src, "amd64/include"),
                   os.path.join(self.obj, "machine"))
        place_metas("hdr", self.obj, self.tmp)

    def test_records(self):
        metas = {m.target: m for m in bmeta.scan(self.obj)}
        self.assertEqual(sorted(metas), ["a.o", "b.o", "gen.h", "machine"])
        kern = os.path.join(self.src, "kern")
        a, b, gen = metas["a.o"], metas["b.o"], metas["gen.h"]
        self.assertTrue({(self.obj, "/usr/bin/clang"),
                         (self.obj, os.path.join(kern, "a.c")),
                         (self.obj, "./machine/m.h"),
                         (self.obj, "./gen.h")} <= a.reads)
        # sh ran 'cd', then the compiler in the same process.
        self.assertIn((self.obj, "/bin/sh"), b.reads)
        self.assertIn((kern, "/usr/bin/clang"), b.reads)
        self.assertIn((kern, "b.c"), b.reads)
        # A subshell changed the directory; its child read the file.
        self.assertIn((kern, "/bin/cat"), gen.reads)
        self.assertIn((kern, "gen.src"), gen.reads)
        self.assertEqual(metas["machine"].oodate, [])
        self.assertEqual(a.oodate, [os.path.join(kern, "a.c"), "gen.h",
                                    "machine"])

    def discover(self, *files):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cmds = build.discover_meta(
                self.obj, [os.path.join(self.src, f) for f in files])
        self.assertEqual(err.getvalue(), "")
        return cmds

    def test_objects(self):
        for files, want in ((["kern/a.c"], ["a.o"]),
                            (["kern/b.c"], ["b.o"]),
                            (["sys/h.h"], ["a.o", "b.o"]),
                            (["amd64/include/m.h"], ["a.o"])):
            self.assertEqual(sorted(self.discover(*files)), want, files)
        with self.assertRaisesRegex(
                build.BuildError, r"generates other files from, not "
                r"supported: gen\.h \(from .*/kern/gen\.src\)"):
            self.discover("kern/gen.src")

    @unittest.skipUnless(tp.have("clang"), "needs clang")
    def test_command_after_cd(self):
        # b.o was compiled as 'cd DIR && clang -c ... -o OBJDIR/b.o b.c':
        # the command runs where make ran it.
        cmd = self.discover("kern/b.c")["b.o"]
        kern = os.path.join(self.src, "kern")
        self.assertEqual((cmd.src, cmd.obj, cmd.cwd),
                         (os.path.join(kern, "b.c"), "b.o", kern))
        out = os.path.join(self.tmp, "out")
        built = build.compile_all([cmd], out, self.obj, None, 1)
        self.assertEqual(built, {"b.o": os.path.join(out, "b.o")})
        self.assertTrue(os.path.getsize(built["b.o"]) > 0)
        self.assertFalse(os.path.exists(os.path.join(self.obj, "b.o")))


class DiscoverTest(tu.TmpCase):
    """build.discover_meta() on the build directory made by hand."""

    def setUp(self):
        super().setUp()
        self.tmp = os.path.realpath(self.tmp)
        t = self.t = HandMadeTree(self.tmp)
        self.src, self.obj, self.cc = t.src, t.obj, t.cc
        self.meta, self.tree = t.meta, t.tree

    def discover(self, *files):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cmds = build.discover_meta(
                self.obj, [os.path.join(self.src, f) for f in files])
        return cmds, err.getvalue()

    def check_objects(self):
        for files, want in ((["kern/a.c"], ["a.o"]),
                            (["amd64/include/m.h"], ["a.o"]),
                            (["sys/h.h"], ["b.o"]),
                            (["kern/b.c", "amd64/include/m.h"],
                             ["a.o", "b.o"])):
            cmds, err = self.discover(*files)
            self.assertEqual(sorted(cmds), want, files)
            self.assertEqual(err, "")
        cmd = self.discover("kern/a.c")[0]["a.o"]
        self.assertEqual(cmd.src, os.path.join(self.src, "kern/a.c"))
        self.assertEqual(cmd.argv, self.cc["a"].split())
        self.assertEqual(cmd.variant("/w/a.o"), [
            "cc", "-target", "x86_64-unknown-freebsd16.0", "-c", "-O2",
            "-I.", "-I" + self.src, os.path.join(self.src, "kern/a.c"),
            "-g", "-ffunction-sections", "-fdata-sections", "-Wno-error", "-o",
            "/w/a.o"])

    def test_filemon(self):
        self.tree(filemon=True)
        self.check_objects()

    def test_depend_files(self):
        self.tree(filemon=False, depend=True)
        self.check_objects()

    def test_filemon_wins_over_depend_files(self):
        self.tree(filemon=True, depend=True)
        write(os.path.join(self.obj, ".depend.b.o"), "b.o: /nothing\n")
        self.check_objects()

    def test_other_ways_to_write_a_compile_command(self):
        self.tree()
        self.cc["a"] = "cd %s && ccache clang-18 -c %s/kern/a.c -o a.o" % (
            self.obj, self.src)
        self.cc["b"] = "-@cc -c \\\n\t-O2 %s/kern/b.c" % self.src
        self.tree()
        cmds, _err = self.discover("kern/a.c", "kern/b.c")
        self.assertEqual(sorted(cmds), ["a.o", "b.o"])
        self.assertEqual(cmds["a.o"].argv[:3], ["ccache", "clang-18", "-c"])
        self.assertEqual(cmds["b.o"].argv,
                         ["cc", "-c", "-O2", self.src + "/kern/b.c"])

    def test_a_file_nothing_reads(self):
        self.tree()
        cmds, err = self.discover("kern/unused.c", "kern/a.c",
                                  "kern/not-there.c")
        self.assertEqual(sorted(cmds), ["a.o"])
        self.assertEqual(err, "kpatch-build: note: no object of the kernel "
                         "reads %s/kern/unused.c\n" % self.src)
        cmds, err = self.discover("kern/unused.c")
        self.assertEqual(cmds, {})

    def test_generated_files(self):
        self.tree()
        for f, target in (("kern/gen.src", "gen.h"),
                          ("tools/gen.awk", "gen.h"),
                          ("conf/ldscript", "kernel.full")):
            with self.assertRaisesRegex(
                    build.BuildError, "generates other files from, not "
                    "supported: %s \\(from %s/%s\\)" % (target, self.src, f)):
                self.discover(f, "kern/a.c")
        # vers.c is made anew by every build, from what it likes.
        self.assertEqual(sorted(self.discover("conf/newvers.sh",
                                              "kern/a.c")[0]), ["a.o"])
        # With filemon data, what the generator read counts as well.
        self.meta("gen.h", ["sh gen.sh"], filemon=[
            "R 300 %s/sys/h.h" % self.src])
        with self.assertRaisesRegex(build.BuildError, r"gen\.h \(from"):
            self.discover("sys/h.h")

    def test_without_dependency_data(self):
        self.tree(filemon=False, depend=False)
        # The sources themselves are in the commands...
        self.assertEqual(sorted(self.discover("kern/a.c")[0]), ["a.o"])
        self.assertEqual(sorted(self.discover("kern/a.c", "kern/b.c")[0]),
                         ["a.o", "b.o"])
        # ... but who includes a header is not known.
        with self.assertRaisesRegex(
                bmeta.MetaError, r"no dependency data for a\.o \(neither "
                "filemon data nor a .depend file\\)"):
            self.discover("sys/h.h")
        with self.assertRaisesRegex(bmeta.MetaError, "no dependency data"):
            self.discover("kern/a.c", "amd64/include/m.h")

    def test_stale_meta_file(self):
        self.tree()
        obj = os.path.join(self.obj, "a.o")
        st = os.stat(obj + ".meta")
        os.utime(obj, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 9))
        with self.assertRaisesRegex(
                bmeta.MetaError, r"a\.o is newer than its meta file; was "
                "the kernel rebuilt without meta mode"):
            self.discover("kern/a.c")
        self.assertEqual(sorted(self.discover("sys/h.h")[0]), ["b.o"])
        # Without filemon bmake writes the meta file before the command
        # runs: the object is always the newer one.
        self.tree(filemon=False, depend=True)
        os.utime(obj, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 10))
        self.assertEqual(sorted(self.discover("kern/a.c")[0]), ["a.o"])
        # An object that is gone is none of this check's business.
        self.tree()
        os.unlink(obj)
        self.assertEqual(sorted(self.discover("kern/a.c")[0]), ["a.o"])

    def test_another_build_directory(self):
        self.tree()
        moved = self.path("moved")
        shutil.copytree(self.obj, moved, symlinks=True)
        with self.assertRaisesRegex(bmeta.MetaError,
                                    "a.o.meta was written in %s" % self.obj):
            build.discover_meta(moved, [self.src + "/kern/a.c"])
        # The same directory by another name is fine.
        link = self.path("link")
        os.symlink(self.obj, link)
        self.assertEqual(sorted(build.discover_meta(
            link, [self.src + "/kern/a.c"])), ["a.o"])

    def check_module(self, **kw):
        self.tree(**kw)
        d = self.t.module(**kw)
        key = os.path.relpath(os.path.join(d, "m.o"), self.obj)
        cmds, err = self.discover("dev/demo/m.c")
        self.assertEqual((list(cmds), err), ([key], ""))
        c = cmds[key]
        self.assertEqual((c.src, c.cwd, c.module, c.target, c.obj),
                         (os.path.join(self.src, "dev/demo/m.c"), d,
                          os.path.join(d, "demo.ko"), "demo.ko", key))
        self.assertIn("-DKLD_MODULE", c.argv)
        # A header of the kernel and of the module; the kernel's objects
        # belong to no module.
        cmds, err = self.discover("sys/h.h")
        self.assertEqual(sorted(cmds), ["b.o", key])
        self.assertIsNone(cmds["b.o"].module)
        self.assertEqual(cmds["b.o"].target, "kernel")
        return d, key

    def test_module(self):
        d, key = self.check_module()
        # Without the modules their directories are not read at all.
        with mock.patch.object(build, "module_dirs") as dirs:
            cmds = build.discover_meta(self.obj, [self.src + "/sys/h.h"],
                                       False)
            dirs.assert_not_called()
        self.assertEqual(list(cmds), ["b.o"])
        _cmds, err = self.discover("kern/unused.c", "kern/a.c")
        self.assertEqual(err, "kpatch-build: note: no object of the kernel "
                         "or its modules reads %s/kern/unused.c\n" % self.src)
        # What the build generates in the module's directory.
        with self.assertRaisesRegex(
                build.BuildError, r"generates other files from, not "
                r"supported: gen.h \(from .*gen.src\), %s \(from" %
                re.escape(os.path.join(os.path.dirname(key), "vnode_if.h"))):
            self.discover("kern/gen.src")
        # The module itself has to be there, as when make is asked.
        os.unlink(os.path.join(d, "demo.ko"))
        self.assertEqual(list(self.discover("kern/a.c")[0]), ["a.o"])
        with self.assertRaisesRegex(build.BuildError, "no module in %s; "
                                    "build the modules" % re.escape(d)):
            self.discover("dev/demo/m.c")

    def test_module_with_depend_files(self):
        self.check_module(filemon=False, depend=True)

    def test_module_that_cannot_tell(self):
        self.tree()
        d = self.t.module(metas=False)
        with self.assertRaisesRegex(bmeta.MetaError, "the module in %s was "
                                    "not built in meta mode" % re.escape(d)):
            self.discover("kern/a.c")
        self.assertEqual(list(build.discover_meta(
            self.obj, [self.src + "/kern/a.c"], False)), ["a.o"])
        # Written for another directory.
        shutil.rmtree(d)
        d = self.t.module()
        moved = d + "2"
        shutil.copytree(d, moved)
        with self.assertRaisesRegex(bmeta.MetaError,
                                    "demo.ko.full.meta was written in"):
            self.discover("kern/a.c")
        shutil.rmtree(moved)
        # No dependency data for the module's object.
        shutil.rmtree(d)
        self.t.module(filemon=False)
        with self.assertRaisesRegex(bmeta.MetaError,
                                    "no dependency data for .*demo/m.o "):
            self.discover("sys/h.h")

    def test_not_built_in_meta_mode(self):
        with self.assertRaises(bmeta.NoMeta):
            self.discover("kern/a.c")
        self.tree()
        write(os.path.join(self.obj, "b.o.meta"), "damaged")
        with self.assertRaisesRegex(bmeta.MetaError, "b.o.meta: not a meta"):
            self.discover("kern/a.c")


def write_metas(objdir, filemon):
    """Meta files for the build directory of tp.fake_tree(), as bmake
    writes them: with filemon data (and then no .depend files, as in such
    a kernel build), or without."""
    lines = tp.sh(["make", "-n", "-B", "kernel.full"],
                  cwd=objdir).splitlines()
    for line in lines:
        if " -c " in line:
            src = line.split()[-1]
            target = os.path.basename(src)[:-2] + ".o"
            dep = os.path.join(objdir, ".depend." + target)
            reads = None
            if filemon:
                reads = ["E 200 /usr/bin/" + tp.CC] + [
                    "R 200 " + d for _cwd, d in sorted(
                        bmeta.read_depend(dep, objdir) or [(0, src)])]
                if os.path.exists(dep):
                    os.unlink(dep)
            write(os.path.join(objdir, target + ".meta"),
                  meta_text(objdir, target, [line, "@:"], oodate=src,
                            filemon=reads))
        else:
            write(os.path.join(objdir, "kernel.full.meta"),
                  meta_text(objdir, "kernel.full", ["@" + line],
                            filemon=[] if filemon else None))


# Stands in for make where make must not be asked about the sources.
NO_ASKING = """#!/bin/sh
for a; do [ "$a" != -n ] || { echo "make -n was run" >&2; exit 9; }; done
exec %s "$@"
"""


class MetaBuildTests:
    """The tests of every flavour of meta files below."""
    filemon = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.make_metas()
        cls.no_asking = os.path.join(cls.tmp, "make-no-n")
        with open(cls.no_asking, "w") as fh:
            fh.write(NO_ASKING % tu.FAKEMAKE)
        os.chmod(cls.no_asking, 0o755)

    @classmethod
    def make_metas(cls):
        write_metas(cls.objdir, cls.filemon)

    def args(self, **kw):
        kw.setdefault("commands", "auto")
        kw.setdefault("make", self.no_asking)
        return super().args(**kw)

    def read(self, path):
        with open(path, "rb") as fh:
            return fh.read()

    def test_build(self):
        ko, err = self.build()
        self.assertIn("compile commands from the meta files of %s\n" %
                      self.objdir, err)
        self.assertIn("1 object(s) affected", err)
        # The same module as with make -n on the patched tree.
        asked, err = self.build(commands="make", make=tu.FAKEMAKE)
        self.assertNotIn("meta files", err)
        self.assertEqual(self.read(ko), self.read(asked))
        forced, err = self.build(commands="meta")
        self.assertEqual(self.read(ko), self.read(forced))

    def test_command_line(self):
        w = self.work()
        argv = ["build", "-s", self.srcdir, "-d", self.objdir, "-n", "fix",
                "-w", os.path.join(w, "work"), "-O", os.path.join(w, "out"),
                "--make", self.no_asking, self.patch]
        for more in ([], ["--commands", "meta"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(tu.cli.main(argv + more), 0)
            self.assertIn("compile commands from the meta files",
                          err.getvalue())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(tu.cli.main(argv + ["--commands", "make"]), 1)
        self.assertIn("make -n was run", err.getvalue())

    def test_nothing_depends_on_the_patch(self):
        other = os.path.join(self.srcdir, "sys", "kern", "unused.c")
        write(other, "int unused;\n")
        self.addCleanup(os.unlink, other)
        p = self.write_patch("unused.patch", "sys/kern/unused.c",
                             "int unused;\n", "int unused = 1;\n")
        with self.assertRaisesRegex(
                build.BuildError, "no object depends on the patched files; "
                "is that part of this kernel .*, and is %s the build "
                "directory of this tree" % self.objdir):
            self.build(patches=[p])

    def test_generated_file(self):
        p = self.write_patch("ld.patch", "sys/conf/ldscript", "", "x\n")
        write(os.path.join(self.srcdir, "sys", "conf", "ldscript"))
        self.addCleanup(shutil.rmtree,
                        os.path.join(self.srcdir, "sys", "conf"))
        meta = os.path.join(self.objdir, "kernel.full.meta")
        with open(meta) as fh:
            old = fh.read()
        self.addCleanup(write, meta, old)
        write(meta, old.replace("CMD ", "CMD @: -T %s/sys/conf/ldscript; " %
                                self.srcdir, 1))
        with self.assertRaisesRegex(build.BuildError,
                                    r"kernel\.full \(from .*/ldscript\)"):
            self.build(patches=[p, self.patch])

    def test_meta_files_that_cannot_tell(self):
        meta = os.path.join(self.objdir, "kern_other.o.meta")
        old = self.read(meta)
        st = os.stat(meta)

        def restore():
            with open(meta, "wb") as fh:
                fh.write(old)
            os.utime(meta, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.addCleanup(restore)
        write(meta, "damaged\n")
        # Asked for: an error.  By default: make is asked instead.
        with self.assertRaisesRegex(
                build.BuildError, "--commands meta: .*kern_other.o.meta: "
                "not a meta file of bmake"):
            self.build(commands="meta")
        ko, err = self.build(make=tu.FAKEMAKE)
        self.assertIn("kpatch-build: meta files not used (%s: not a meta "
                      "file of bmake); asking make\n" % meta, err)
        self.assertTrue(os.path.exists(ko))


class MetaBuildTest(MetaBuildTests, tu.BuildCase):
    """Meta files without filemon data: the headers come from the
    compiler's .depend files."""


class FilemonBuildTest(MetaBuildTests, tu.BuildCase):
    """Meta files with filemon data and no .depend files."""
    filemon = True

    def test_no_depend_files(self):
        self.assertEqual([n for n in os.listdir(self.objdir)
                          if n.startswith(".depend")], [])

    def test_object_newer_than_its_meta_file(self):
        # The meta file is made older, not the object newer: an object
        # newer than kernel.full, or one from the future, would give
        # make something to do or to say.
        obj = os.path.join(self.objdir, "kern_demo.o")
        meta = obj + ".meta"
        st = os.stat(meta)
        self.addCleanup(os.utime, meta, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.utime(meta, ns=(st.st_atime_ns,
                           os.stat(obj).st_mtime_ns - 10 ** 9))
        with self.assertRaisesRegex(build.BuildError,
                                    "--commands meta: .*kern_demo.o is "
                                    "newer than its meta file"):
            self.build(commands="meta")


@unittest.skipUnless((tp.CC, tp.LD) == ("clang", "ld.lld"),
                     "the fixtures were made with CC=clang, LD=ld.lld")
class RealFilemonBuildTest(MetaBuildTests, tu.BuildCase):
    """The meta files that bmake wrote for this tree with filemon(4) on
    FreeBSD."""

    @classmethod
    def make_metas(cls):
        for n in os.listdir(cls.objdir):
            if n.startswith(".depend"):
                os.unlink(os.path.join(cls.objdir, n))
        # The tree: objdir is obj/sys/GENERIC in it.
        place_metas("kernel", cls.objdir,
                    os.path.normpath(os.path.join(cls.objdir, "../../..")))

    def test_fixtures_are_current(self):
        # The commands of the fixtures are those of the tree's Makefile.
        lines = tp.sh(["make", "-n", "-B", "kernel.full"],
                      cwd=self.objdir).splitlines()
        metas = bmeta.scan(self.objdir)
        self.assertEqual(
            sorted(c for m in metas for c in m.cmds), sorted(lines),
            "tests/fixtures/filemon is out of date: see its README.md")
        for m in metas:
            self.assertIsNotNone(m.reads, m.path)
        demo = [m for m in metas if m.target == "kern_demo.o"][0]
        self.assertIn((self.objdir, self.src), demo.reads)


BMAKE = shutil.which("bmake")


@unittest.skipUnless(BMAKE, "needs bmake")
class BmakeBuildTest(MetaBuildTests, tu.BuildCase):
    """The meta files of a real bmake in meta mode (without filemon, which
    only FreeBSD has)."""

    @classmethod
    def make_metas(cls):
        for n in os.listdir(cls.objdir):
            if n != "Makefile":
                os.unlink(os.path.join(cls.objdir, n))
        tp.sh([BMAKE, "-r", ".MAKE.MODE=meta nofilemon curdirOk=yes "
               "silent=yes", "kernel.full"], cwd=cls.objdir)

    def test_what_bmake_wrote(self):
        metas = {m.target: m for m in bmeta.scan(self.objdir)}
        self.assertEqual(sorted(metas), [
            "kern_aaa.o", "kern_bad.o", "kern_demo.o", "kern_other.o",
            "kernel.full", "start.o"])
        m = metas["kern_demo.o"]
        self.assertEqual(os.path.realpath(m.cwd),
                         os.path.realpath(self.objdir))
        self.assertIsNone(m.reads)
        self.assertEqual(m.oodate, [self.src])
        self.assertEqual(len(m.cmds), 1)
        argv = m.cmds[0].split()
        self.assertEqual((argv[0], argv[1], argv[-1]),
                         (tp.CC, "-c", self.src))
        cmds = build.discover_meta(self.objdir, [self.src])
        self.assertEqual(sorted(cmds), ["kern_demo.o"])
        self.assertEqual(cmds["kern_demo.o"].argv, argv)


if __name__ == "__main__":
    unittest.main()
