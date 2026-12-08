"""test_fuzz_bmeta.py — damaged meta and dependency files (kpatch-build)

The meta files of a small build directory (with filemon data, and
without it next to .depend files), those of a module built with the
kernel among them, are damaged, one file at a time, and given to the
reader (kpb/bmeta.py) and to build.discover_meta().  The answer is a set
of compile commands or one of the tool's own errors.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
import test_bmeta as tb  # noqa: E402
from kpb import bmeta, build  # noqa: E402

PIECES = (b"CMD ", b"CWD ", b"TARGET ", b"OODATE ", b"ENV ", b"\n",
          b"-- command output --\n", b"-- filemon acquired metadata --\n",
          b"R 101 ", b"E 101 ", b"C 101 ", b"F 101 102\n", b"C 101 /\n",
          b"C 101 ..\n", b"\\\n", b"'", b'"', b" ; ", b" && ", b": ", b":\n",
          b"\0", b"\xff", b"cc -c ", b" -o ", b"../", b"/", b"$$", b"\\ ",
          b"@-+", b"x.o", b".c ")


class RealTree:
    """The header tree of the unit test with the meta files that bmake
    wrote for it with filemon(4) on FreeBSD (tests/fixtures/filemon)."""

    def __init__(self, tmp):
        self.src, self.obj = tb.header_tree(tmp)
        os.symlink(os.path.join(self.src, "amd64/include"),
                   os.path.join(self.obj, "machine"))
        tb.place_metas("hdr", self.obj, tmp)


class MetaFuzzTest(fuzzlib.FuzzCase):

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="kpb-fuzz."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # The build directory of the unit test, in both flavours.
        self.trees = []
        for name, kw in (("filemon", dict(filemon=True)),
                         ("depend", dict(filemon=False, depend=True))):
            t = tb.HandMadeTree(os.path.join(self.tmp, name))
            t.tree(**kw)
            t.moddir = t.module(**kw)
            self.trees.append(t)
        self.trees.append(RealTree(os.path.join(self.tmp, "real")))

    def files(self, t):
        return sorted(os.path.join(d, n)
                      for d in (t.obj, getattr(t, "moddir", None)) if d
                      for n in os.listdir(d)
                      if n.endswith(".meta") or n.startswith(".depend."))

    def test_seeds_are_accepted(self):
        for t in self.trees:
            cmds = build.discover_meta(t.obj, [t.src + "/sys/h.h",
                                               t.src + "/kern/a.c"])
            mod = [os.path.relpath(os.path.join(t.moddir, "m.o"), t.obj)] \
                if hasattr(t, "moddir") else []
            self.assertEqual(sorted(cmds), ["a.o", "b.o"] + mod)
            self.assertEqual([cmds[m].target for m in mod],
                             ["demo.ko"] * len(mod))
            self.assertGreaterEqual(len(self.files(t)), 4)

    def test_damaged_files(self):
        targets = [(t, f) for t in self.trees for f in self.files(t)]
        good = {}
        for _t, f in targets:
            with open(f, "rb") as fh:
                good[f] = fh.read()
        asked = [["kern/a.c"], ["sys/h.h"], ["amd64/include/m.h", "kern/b.c"],
                 ["kern/gen.src"], ["kern/unused.c", "kern/a.c"],
                 ["dev/demo/m.c"], ["dev/demo/m.c", "sys/h.h"]]

        def generate(rng):
            t, f = rng.choice(targets)
            data = bytearray(fuzzlib.mutate(good[f], [], rng))
            for _ in range(rng.randrange(0, 4)):
                pos = rng.randrange(len(data) + 1)
                data[pos:pos] = rng.choice(PIECES)
            return t, f, bytes(data), rng.choice(asked)

        def run(item):
            t, f, data, files = item
            with open(f, "wb") as fh:
                fh.write(data)
            try:
                if f.endswith(".meta"):
                    try:
                        m = bmeta.MetaFile(f)
                    except bmeta.MetaError:
                        m = None
                    if m is not None:
                        self.assertTrue(m.target and os.path.isabs(m.cwd))
                        self.assertEqual(len(m.shell_commands()),
                                         len(m.cmds))
                        for cwd, w in m.mentions() | (m.reads or set()):
                            self.assertTrue(os.path.isabs(cwd) and w)
                else:
                    here = os.path.dirname(f)
                    for cwd, w in bmeta.read_depend(f, here):
                        self.assertTrue(w and cwd == here)
                with contextlib.redirect_stderr(io.StringIO()):
                    cmds = build.discover_meta(
                        t.obj, [os.path.join(t.src, x) for x in files])
                for obj, cmd in cmds.items():
                    self.assertIn("-c", cmd.argv)
                    self.assertTrue(os.path.isabs(cmd.src), cmd.src)
                    self.assertEqual(cmd.obj, obj)
            finally:
                with open(f, "wb") as fh:
                    fh.write(good[f])

        passed = self.campaign("meta files", generate, run,
                               (bmeta.MetaError, build.BuildError))
        # Many damaged files still give an answer; not all may be errors.
        self.assertGreater(passed, fuzzlib.N // 10)


if __name__ == "__main__":
    unittest.main()
