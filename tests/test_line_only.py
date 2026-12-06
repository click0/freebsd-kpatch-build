"""test_line_only.py — functions that differ only in __LINE__ (kpatch-build)

Kernels with WITNESS or INVARIANTS pass __LINE__ to lock and assertion
functions, so a patch that adds a line changes the code of every function
below it.  kpb/patchmap.py maps old to new lines and finds function
extents; kpb/diff.py reports such functions as line_only.  Checked on the
map itself and on objects compiled with clang from a source written here.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import difflib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from kpb import build, diff, patchmap, x86  # noqa: E402

CC = os.environ.get("CC", "clang")
CFLAGS = ["--target=x86_64-unknown-freebsd14.0", "-O2", "-ffreestanding",
          "-fno-builtin", "-nostdinc", "-mcmodel=kernel", "-mno-red-zone",
          "-fno-pic", "-ffunction-sections", "-fdata-sections"]

ORIG = """\
struct mtx { int v; };
void	lockfn(struct mtx *, const char *, int);
void	unlockfn(struct mtx *, const char *, int);
int	work(int);

#define	LOCK(m)		lockfn((m), __FILE__, __LINE__)
#define	UNLOCK(m)	unlockfn((m), __FILE__, __LINE__)

static struct mtx m;

int
edited(int x)
{
	return (work(x));
}

int
locked(int v)
{
	int r;

	LOCK(&m);
	r = work(v);
	UNLOCK(&m);
	return (r);
}

int
looped(int n)
{
	int i, r;

	r = 0;
	for (i = 0; i < n; i++) {
		LOCK(&m);
		r += work(i);
		UNLOCK(&m);
	}
	return (r);
}

int
constant(void)
{
	return (work(23));
}
"""

# One line more in edited(): every __LINE__ below moves by one.  The
# constant of constant() changes from 23 to 24, which is also what the map
# makes of line 23 (the LOCK in locked()); it must stay a real change.
PATCHED = ORIG.replace("{\n\treturn (work(x));",
                       "{\n\tx = x * 3;\n\treturn (work(x));") \
              .replace("work(23)", "work(24)")


def udiff(a, b, path="sys/kern/t.c"):
    return "".join(difflib.unified_diff(
        a.splitlines(True), b.splitlines(True), "a/" + path, "b/" + path))


class LineMapTest(unittest.TestCase):

    def test_map_and_touched_lines(self):
        old = "".join("l%d\n" % i for i in range(1, 21))
        new = old.replace("l3\n", "l3\nnew1\nnew2\n") \
                 .replace("l10\n", "") \
                 .replace("l15\n", "L15\n")
        m = patchmap.parse(udiff(old, new))["sys/kern/t.c"]
        self.assertEqual(m(1), 1)
        self.assertEqual(m(3), 3)
        self.assertEqual(m(4), 6)               # after two inserted lines
        self.assertEqual(m(9), 11)
        self.assertIsNone(m(10))                # deleted
        self.assertEqual(m(11), 12)
        self.assertIsNone(m(15))                # changed
        self.assertEqual(m(16), 17)             # +2 -1
        self.assertEqual(m(20), 21)
        self.assertEqual(m.touched, {3, 4, 10, 15})

    def test_zero_context(self):
        # Two lines inserted after line 10, line 20 deleted (diff -U0).
        text = ("--- a/f.c\n+++ b/f.c\n@@ -10,0 +11,2 @@\n+a\n+b\n"
                "@@ -20 +21,0 @@\n-x\n")
        m = patchmap.parse(text)["f.c"]
        self.assertEqual(m(10), 10)
        self.assertEqual(m(11), 13)
        self.assertEqual(m(19), 21)
        self.assertIsNone(m(20))
        self.assertEqual(m(21), 22)
        self.assertEqual(m.touched, {10, 11, 20})

    def test_bad_counts(self):
        with self.assertRaises(ValueError):
            patchmap.parse("--- a/f.c\n+++ b/f.c\n@@ -1,3 +1,3 @@\n x\n")

    def test_function_extents(self):
        ext = patchmap.function_extents(ORIG)
        self.assertEqual(ext["edited"], (12, 15))
        self.assertEqual(ext["locked"], (18, 26))
        self.assertEqual(ext["constant"], (43, 46))
        self.assertNotIn("lockfn", ext)          # a prototype
        one = "static int f(int a) {\n\treturn (a);\n}\nint g(void);\n"
        self.assertEqual(patchmap.function_extents(one), {"f": (1, 3)})

    def test_context(self):
        pm = patchmap.parse(udiff(ORIG, PATCHED))
        tmp = tempfile.mkdtemp(prefix="kpb-line.")
        try:
            src = os.path.join(tmp, "t.c")
            with open(src, "w") as f:
                f.write(ORIG)
            ctx = patchmap.context_for(pm, "sys/kern/t.c", src)
        finally:
            shutil.rmtree(tmp)
        self.assertFalse(ctx.function_untouched("edited"))
        self.assertFalse(ctx.function_untouched("constant"))
        self.assertTrue(ctx.function_untouched("locked"))
        self.assertTrue(ctx.in_untouched_function(23))
        self.assertFalse(ctx.in_untouched_function(14))
        self.assertEqual(ctx.map(23), 24)
        self.assertIsNone(patchmap.context_for(pm, "other.c", src))


class X86HelpersTest(unittest.TestCase):

    def test_helpers(self):
        code = bytes.fromhex("ba7b000000" "41bdc4010000" "c74424087b000000"
                             "4489e1" "418bcd" "48b87b00000000000000"
                             "e800000000" "ebfe")
        ins = x86.decode(code)
        self.assertEqual(x86.mov_imm32(code, ins[0]), (1, 2))      # edx
        self.assertEqual(x86.mov_imm32(code, ins[1]), (7, 13))     # r13d
        self.assertEqual(x86.mov_imm32(code, ins[2]), (15, None))  # stack
        self.assertEqual(x86.mov_reg(code, ins[3]), (12, 1))       # r12d->ecx
        self.assertEqual(x86.mov_reg(code, ins[4]), (13, 1))       # r13d->ecx
        self.assertIsNone(x86.mov_imm32(code, ins[5]))             # movabs
        self.assertEqual(x86.branch(code, ins[6])[0], "call")
        self.assertEqual(x86.branch(code, ins[7]), ("jmp", ins[7].start))


@unittest.skipUnless(shutil.which(CC), "needs clang")
class LineOnlyDiffTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-line.")
        self.srcdir = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(self.srcdir, "sys", "kern"))
        self.src = os.path.join(self.srcdir, "sys", "kern", "t.c")
        self.objs = {}
        for name, text in (("orig", ORIG), ("patched", PATCHED)):
            with open(self.src, "w") as f:
                f.write(text)
            obj = os.path.join(self.tmp, name + ".o")
            p = subprocess.run([CC] + CFLAGS + ["-c", self.src, "-o", obj],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            self.assertEqual(p.returncode, 0, p.stdout)
            self.objs[name] = obj
        with open(self.src, "w") as f:           # the tree before the patch
            f.write(ORIG)
        self.patch = os.path.join(self.tmp, "t.patch")
        with open(self.patch, "w") as f:
            f.write(udiff(ORIG, PATCHED))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_diff(self, with_context):
        ctx = None
        if with_context:
            ctx = patchmap.context_for(patchmap.parse_files([self.patch]),
                                       "sys/kern/t.c", self.src)
        return diff.diff_objects(diff.ObjInfo(self.objs["orig"], "t.c"),
                                 diff.ObjInfo(self.objs["patched"], "t.c"),
                                 ctx)

    def test_without_the_patch_every_difference_is_a_change(self):
        d = self.run_diff(False)
        self.assertEqual(d.changed, ["constant", "edited", "locked",
                                     "looped"])
        self.assertEqual(d.line_only, [])

    def test_line_only(self):
        d = self.run_diff(True)
        self.assertEqual(d.changed, ["constant", "edited"])
        self.assertEqual(d.line_only, ["locked", "looped"])
        self.assertEqual(d.as_dict()["line_only"], ["locked", "looped"])

    def test_cli_and_keep(self):
        from kpb import cli
        out = os.path.join(self.tmp, "out.txt")
        pair = "t.c:%s:%s" % (self.objs["orig"], self.objs["patched"])
        with open(out, "w") as fh:
            old, sys.stdout = sys.stdout, fh
            try:
                rc = cli.main(["diff", "--patch", self.patch, "--srcdir",
                               self.srcdir, pair])
            finally:
                sys.stdout = old
        self.assertEqual(rc, 0)
        with open(out) as fh:
            text = fh.read()
        self.assertIn("changed  edited", text)
        self.assertIn("line     locked (only __LINE__ values differ; left "
                      "out)", text)
        d = self.run_diff(True)
        d.changed = sorted(d.changed + d.line_only)
        d.kept_line_only = True
        with open(out, "w") as fh:
            build.print_report([d], [], fh=fh)
        with open(out) as fh:
            text = fh.read()
        self.assertNotIn("changed  locked", text)
        self.assertIn("locked (only __LINE__ values differ; patched "
                      "anyway", text)


if __name__ == "__main__":
    unittest.main()
