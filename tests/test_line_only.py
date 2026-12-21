"""test_line_only.py — functions that differ only in __LINE__ (kpatch-build)

Kernels with WITNESS or INVARIANTS pass __LINE__ to lock and assertion
functions, so a patch that adds a line changes the code of every function
below it.  kpb/patchmap.py maps old to new lines and finds function
extents; kpb/diff.py reports such functions as line_only.  Checked on the
map itself and on objects compiled with clang from a source written here.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import difflib
import os
import shutil
import subprocess
import sys
import tempfile
import types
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

    def test_lines_that_look_like_headers(self):
        # "-- old" removed and "++ new" added are "--- old", "+++ new".
        text = ("--- a/f.c\n+++ b/f.c\n@@ -1,3 +1,3 @@\n a\n--- old\n"
                "+++ new\n b\n@@ -9 +9,2 @@\n x\n+y\n"
                "--- a/gone.c\n+++ /dev/null\n@@ -1,2 +0,0 @@\n--- p\n"
                "-+++ q\n--- a/g.c\n+++ b/g.c\n@@ -1 +1 @@\n-1\n+2\n")
        self.assertEqual([(o, n, len(h)) for o, n, h in patchmap.walk(text)],
                         [("a/f.c", "b/f.c", 2),
                          ("a/gone.c", "/dev/null", 1),
                          ("a/g.c", "b/g.c", 1)])
        maps = patchmap.parse(text)
        self.assertEqual(sorted(maps), ["f.c", "g.c"])
        self.assertEqual(maps["f.c"].touched, {2, 9, 10})

    def test_lines_end_with_a_newline_only(self):
        # A form feed between functions is part of a line, as patch(1)
        # and the compiler count them.
        src = ("int a;\n\f\nint\nf(int x)\n{\n\treturn (x); /* \v \x85 */"
               "\n}\n\nint\ng(void)\n{\n\treturn (1);\n}\n")
        self.assertEqual(patchmap.function_extents(src),
                         {"f": (4, 7), "g": (10, 13)})
        tmp = tempfile.mkdtemp(prefix="kpb-lines.")
        self.addCleanup(shutil.rmtree, tmp, True)
        for eol in ("\n", "\r\n"):
            c, p = os.path.join(tmp, "f.c"), os.path.join(tmp, "f.patch")
            old = src.replace("\n", eol)
            new = old.replace("return (1)", "return (2)")
            with open(c, "w", newline="") as fh:
                fh.write(old)
            a, b = [t.split("\n")[:-1] for t in (old, new)]
            with open(p, "w", newline="") as fh:
                fh.write("\n".join(difflib.unified_diff(
                    a, b, "a/f.c", "b/f.c", lineterm="", n=1)) + "\n")
            ctx = patchmap.context_for(patchmap.parse_files([p]), "f.c", c)
            self.assertEqual(ctx.map.touched, {12})
            self.assertEqual(ctx.untouched, {"f": (4, 7)})
            self.assertEqual(build.patched_files(p, 1), ["f.c"])

    def test_static_declarations(self):
        # Which statics a patch declares otherwise: names of any kind, but
        # only from declarations that a changed line belongs to.
        found = patchmap.static_declarations(
            "/* static int no; */ static int a = b, *c;\n"
            "static struct s {\n\tint in;\n} st = {\n\t.in = 1,\n};\n"
            "static int\nfn(int arg)\n{\n\tint body;\n"
            "\tstatic char late[2];\n}\nstatic int\nopen")
        self.assertEqual([(a, b) for a, b, _n in found],
                         [(0, 0), (1, 5), (6, 8), (10, 10), (12, 13)])
        self.assertEqual([sorted(n - {"int", "struct", "char"})
                          for _a, _b, n in found],
                         [["a", "b", "c"], ["in", "s", "st"], ["arg", "fn"],
                          ["late"], ["open"]])
        old = ("static int kept;\nint\nf(void)\n{\n\tstatic struct x\n"
               "\t    moved;\n\tstatic int same;\n\n\tsame++;\n"
               "\treturn (1);\n}\n")
        for a, b, names in (
                ("return (1)", "return (same)", set()),
                ("\t    moved", "\t    other", {"struct", "x", "moved",
                                               "other"}),
                ("\tstatic int same;\n", "", {"int", "same"}),
                ("\tsame++;", "\tstatic int same;", {"int", "same"})):
            new = old.replace(a, b)
            self.assertNotEqual(new, old)
            patch = "".join(difflib.unified_diff(
                old.splitlines(True), new.splitlines(True), "a/f.c",
                "b/f.c"))
            found = patchmap.Touched([patch])
            self.assertEqual(found.declared, names, a)
            self.assertIn(patchmap.WORD.findall(b or a)[0], found.words)
        self.assertIsNone(patchmap.touched([]))
        self.assertIsNone(patchmap.touched(None))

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


def le32(v):
    return v.to_bytes(4, "little")


class LineOnlyRulesTest(unittest.TestCase):
    """line_only_change() on hand-written code: what it must not take
    for a line number.  Leaving a function out is only safe when every
    difference is an immediate that goes to a call as an argument."""

    PUSH = bytes.fromhex("55" "4889e5")              # push %rbp; mov
    CALL = bytes.fromhex("e800000000")               # call rel32 (reloc)
    TAIL = bytes.fromhex("5dc3")                     # pop %rbp; ret

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-line.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.n = 0
        self.ctx = types.SimpleNamespace(
            function_untouched=lambda name: name == "f",
            in_untouched_function=lambda line: 100 <= line < 200,
            map=lambda line: line + 1)

    def obj(self, code, callee="callee"):
        """An object with the function f; every e8/e9 followed by four
        zero bytes gets a relocation to callee."""
        from kpb import elf
        self.n += 1
        w = elf.ElfWriter()
        text = w.add_section(".text.f", elf.SHT_PROGBITS,
                             elf.SHF_ALLOC | elf.SHF_EXECINSTR, code, 16)
        w.add_symbol("f", 0, len(code), elf.STB_GLOBAL, elf.STT_FUNC,
                     section=text)
        sym = w.add_symbol(callee, bind=elf.STB_GLOBAL)
        try:
            insns = x86.decode(code)
        except x86.DecodeError:
            insns = []
        for ins in insns:
            if ins.length == 5 and code[ins.start] in (0xE8, 0xE9) and \
                    code[ins.start + 1:ins.end] == bytes(4):
                w.add_rela(text, ins.start + 1, sym, elf.R_X86_64_PLT32, -4)
        path = os.path.join(self.tmp, "o%d.o" % self.n)
        w.write(path)
        return diff.ObjInfo(path)

    def line_only(self, a, b, ctx="default", callee_b="callee"):
        o, p = self.obj(a), self.obj(b, callee_b)
        return diff.line_only_change(
            o, o.funcs["f"], p, p.funcs["f"],
            self.ctx if ctx == "default" else ctx)

    def relined(self, code):
        """code with 121 as the immediate of the load after PUSH."""
        n = len(self.PUSH) + 1
        return code[:n] + le32(121) + code[n + 4:]

    def body(self, line, load=b"\xba"):                 # mov $line,%edx
        return self.PUSH + load + le32(line) + self.CALL + self.TAIL

    def test_a_line_number(self):
        self.assertTrue(self.line_only(self.body(120), self.body(121)))
        # into a stack slot
        store = bytes.fromhex("c7442408")
        self.assertTrue(self.line_only(self.body(120, store),
                                       self.body(121, store)))

    def test_not_without_the_patch_or_in_a_touched_function(self):
        a, b = self.body(120), self.body(121)
        self.assertFalse(self.line_only(a, b, ctx=None))
        self.ctx.function_untouched = lambda name: False
        self.assertFalse(self.line_only(a, b))

    def test_not_when_something_else_differs(self):
        a = self.body(120)
        self.assertFalse(self.line_only(a, a))               # no difference
        self.assertFalse(self.line_only(a, self.body(121) + b"\x90"))
        self.assertFalse(self.line_only(a, self.body(121),
                                        callee_b="another"))  # other callee
        # another instruction changed as well
        add1 = self.PUSH + bytes.fromhex("83c001") + self.body(120)[3:]
        add2 = self.PUSH + bytes.fromhex("83c002") + self.body(121)[3:]
        self.assertFalse(self.line_only(add1, add2))
        # the same bytes read as other instructions
        five = self.PUSH + bytes.fromhex("9090909090") + self.CALL + \
            self.TAIL
        self.assertFalse(self.line_only(self.body(0x90909090), five))
        # the opcode of the load changed, not its value
        self.assertFalse(self.line_only(self.body(120, b"\xba"),
                                        self.body(120, b"\xbe")))
        # code that cannot be decoded
        cut = self.PUSH + b"\xba" + le32(120) + b"\xe8\x00"
        self.assertFalse(self.line_only(cut, self.relined(cut)))

    def test_not_when_the_value_is_not_the_mapped_line(self):
        self.assertFalse(self.line_only(self.body(120), self.body(125)))
        # a number outside every untouched function is not a line of one
        self.assertFalse(self.line_only(self.body(20), self.body(21)))
        self.assertFalse(self.line_only(self.body(300), self.body(301)))

    def test_not_when_the_value_does_not_go_to_a_call(self):
        # loaded and returned
        def ret(line):
            return self.PUSH + b"\xb8" + le32(line) + self.TAIL
        self.assertFalse(self.line_only(ret(120), ret(121)))
        # loaded into a scratch register that no call takes
        def far(line, nops):
            return self.PUSH + b"\xba" + le32(line) + b"\x90" * nops + \
                self.CALL + self.TAIL
        self.assertTrue(self.line_only(far(120, diff.LINE_ARG_WINDOW - 1),
                                       far(121, diff.LINE_ARG_WINDOW - 1)))
        self.assertFalse(self.line_only(far(120, diff.LINE_ARG_WINDOW),
                                        far(121, diff.LINE_ARG_WINDOW)))

    def test_hoisted_line_number(self):
        # mov $line,%ebx ... mov %ebx,%edx; call: kept in a saved register
        def hoisted(line, load=b"\xbb", move="89da"):
            return self.PUSH + load + le32(line) + b"\x90" * 20 + \
                bytes.fromhex(move) + self.CALL + self.TAIL
        self.assertTrue(self.line_only(hoisted(120), hoisted(121)))
        # copied to a register that is not an argument
        self.assertFalse(self.line_only(hoisted(120, move="89d8"),
                                        hoisted(121, move="89d8")))
        # the same from a scratch register: its value does not survive
        self.assertFalse(self.line_only(hoisted(120, b"\xb8", "89c2"),
                                        hoisted(121, b"\xb8", "89c2")))

    def test_call_reached_through_jumps(self):
        def code_of(line, jump):
            return self.PUSH + b"\xba" + le32(line) + jump + \
                b"\x90" * 16 + self.CALL + self.TAIL
        # jmp over the padding to the call; then the tail call form
        self.assertTrue(self.line_only(code_of(120, b"\xeb\x10"),
                                       code_of(121, b"\xeb\x10")))
        tail = self.PUSH + b"\xba" + le32(120) + b"\xe9" + bytes(4)
        self.assertTrue(self.line_only(tail, self.relined(tail)))
        # a jump into the middle of an instruction, or out of the function
        self.assertFalse(self.line_only(code_of(120, b"\xeb\x12"),
                                        code_of(121, b"\xeb\x12")))
        self.assertFalse(self.line_only(code_of(120, b"\xeb\x7f"),
                                        code_of(121, b"\xeb\x7f")))
        # a loop without a call
        loop = self.PUSH + b"\xba" + le32(120) + b"\xeb\xfe"
        self.assertFalse(self.line_only(loop, self.relined(loop)))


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

    def test_analyze_keeps_them_when_asked(self):
        from unittest import mock
        ctx = patchmap.context_for(patchmap.parse_files([self.patch]),
                                   "sys/kern/t.c", self.src)
        pairs = [("t.c", self.objs["orig"], self.objs["patched"])]
        line_ctx = {self.objs["patched"]: ctx}
        kmod = os.path.join(self.tmp, "kmod")
        seen = []

        made = build.extract.Extraction(0, "t.c", "kpb_tu0.o")

        def fake_extract(d, _obj, _kimg, _tu, _out, _target=None):
            seen.append(list(d.changed))
            return made
        with mock.patch.object(build.extract, "extract", fake_extract):
            diffs, exs = build.analyze(pairs, None, kmod, line_ctx)
            self.assertEqual(exs, [made])
            self.assertEqual(diffs[0].changed, ["constant", "edited"])
            self.assertFalse(getattr(diffs[0], "kept_line_only", False))
            diffs, _exs = build.analyze(pairs, None, kmod, line_ctx,
                                        keep_line_only=True)
            self.assertEqual(diffs[0].changed, ["constant", "edited",
                                                "locked", "looped"])
            self.assertTrue(diffs[0].kept_line_only)
            # Without the patch nothing is known to be a line number.
            diffs, _exs = build.analyze(pairs, None, kmod,
                                        keep_line_only=True)
            self.assertEqual(diffs[0].line_only, [])
        self.assertEqual(seen, [["constant", "edited"],
                                ["constant", "edited", "locked", "looped"],
                                ["constant", "edited", "locked", "looped"]])


if __name__ == "__main__":
    unittest.main()
