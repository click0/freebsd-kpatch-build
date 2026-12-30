"""test_line_only.py — functions that differ only in __LINE__ (kpatch-build)

Kernels with WITNESS or INVARIANTS pass __LINE__ to lock and assertion
functions, so a patch that adds a line changes the code of every function
below it.  kpb/patchmap.py maps old to new lines and finds function
extents; kpb/diff.py reports such functions as line_only.  Checked on the
map itself and on objects compiled with clang from a source written here.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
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

    def test_map_and_inserted_lines(self):
        old = "".join("l%d\n" % i for i in range(1, 21))
        new = old.replace("l3\n", "l3\nnew1\nnew2\n") \
                 .replace("l10\n", "") \
                 .replace("l15\n", "L15\n")
        m = patchmap.LineMap(old, new)
        self.assertEqual(m(1), 1)
        self.assertEqual(m(3), 3)
        self.assertEqual(m(4), 6)               # after two inserted lines
        self.assertEqual(m(9), 11)
        self.assertIsNone(m(10))                # deleted
        self.assertEqual(m(11), 12)
        self.assertIsNone(m(15))                # changed
        self.assertEqual(m(16), 17)             # +2 -1
        self.assertEqual(m(20), 21)
        self.assertIsNone(m(0))
        self.assertIsNone(m(21))
        self.assertEqual(m.inserted, {4, 16})
        self.assertTrue(m.leaves(1, 3) and m.leaves(4, 9) and
                        m.leaves(11, 14) and m.leaves(16, 20))
        for a, b in ((3, 4), (9, 10), (10, 11), (14, 15), (15, 16)):
            self.assertFalse(m.leaves(a, b))

    def test_where_the_text_begins_or_ends(self):
        m = patchmap.LineMap("a\nb\n", "0\na\nb\n1\n")
        self.assertEqual((m(1), m(2), m.inserted), (2, 3, {1, 3}))
        self.assertTrue(m.leaves(1, 2))
        m = patchmap.LineMap("", "a\n")
        self.assertEqual((m(1), m.inserted), (None, {1}))
        self.assertIsNone(patchmap.LineMap("a\n", "")(1))

    # A function as it stands three times in a file.
    FN = "int\n%s(void)\n{\n\tlock(__LINE__);\n\treturn (0);\n}\n"

    def test_a_function_next_to_an_added_or_removed_one(self):
        # The "}" and the lines before it are the same in both: a diff may
        # say that the old function's end is new.
        f, g, h = [self.FN % n for n in "fgh"]
        for a, b, names in (
                ((f, h), (f, g, h), "fh"), ((f, g, h), (f, h), "fh"),
                ((f,), (f, g), "f"), ((f, g), (f,), "f"),
                ((h,), (g, h), "h"), ((g, h), (h,), "h")):
            for sep in ("", "\n"):
                ctx = patchmap.LineContext(sep.join(a), sep.join(b))
                self.assertEqual("".join(sorted(ctx.untouched)), names,
                                 (a, b))
                old, new = (patchmap.function_extents(sep.join(t))
                            for t in (a, b))
                for n in names:
                    self.assertTrue(ctx.moved(old[n][0] + 2, new[n][0] + 2))
                    self.assertFalse(ctx.moved(old[n][0], new[n][0] + 1))
        # But not one with something put into it.
        for a, b in (("{\n", "{\n\tint i;\n"), ("}\n", "\n}\n"),
                     ("(void)\n", "(void)\n    /* */\n")):
            ctx = patchmap.LineContext(f + h, f + h.replace(a, b))
            self.assertEqual(sorted(ctx.untouched), ["f"])

    def test_a_number_that_the_patch_changes(self):
        old = "#define N 0xc\n" + self.FN % "f" + "\n" + self.FN % "g"
        new = "#define N 13\n" + self.FN % "f" + "\n\n" + self.FN % "g"
        ctx = patchmap.LineContext(old, new)
        self.assertEqual(sorted(ctx.untouched), ["f", "g"])
        self.assertEqual(ctx.map(12), 13)
        self.assertFalse(ctx.moved(12, 13))
        self.assertTrue(ctx.moved(11, 12))
        old = old.replace("0xc", "0xb")
        self.assertTrue(patchmap.LineContext(old, new).moved(12, 13))

    def test_what_patch_makes_of_the_file(self):
        # The numbers of a hunk may be off, and a second patch counts the
        # lines that the first one leaves.
        f, g, h = [self.FN % n for n in "fgh"]
        old = "/* */\n" * 30 + "\n".join((f, g, h))
        one = old.replace(g, g.replace("return (0)", "return (1)"))
        two = one.replace("/* */\n" + f, "/* */\nint x;\n\n" + f)
        three = two.replace(g[:9], "/* g */\n" + g[:9])
        moved = udiff("\n" * 4 + old, "\n" * 4 + one)
        self.assertIn("@@ -%d," % (old.count("\n", 0, old.index(g)) + 6),
                      moved)
        tmp = tempfile.mkdtemp(prefix="kpb-lines.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "sys", "kern", "t.c")
        os.makedirs(os.path.dirname(src))
        with open(src, "w") as fh:
            fh.write(old)
        patches = []
        for text in (moved, udiff(one, two), udiff(two, three)):
            patches.append(os.path.join(tmp, "%d.patch" % len(patches)))
            with open(patches[-1], "w") as fh:
                fh.write(text)
        for n, new in ((1, one), (2, two), (3, three)):
            sp = build.SourcePatch(tmp, patches[:n], 1)
            sp.check()
            self.assertEqual(sp.texts, {os.path.realpath(src): (old, new)})
            ctx = sp.line_context(src)
            self.assertEqual(sorted(ctx.untouched), ["f", "h"])
            a, b = [patchmap.function_extents(t)["h"][0] for t in (old, new)]
            self.assertEqual(ctx.moved(a + 2, b + 2), True)
        self.assertIsNone(sp.line_context(os.path.join(tmp, "other.c")))
        with open(src) as fh:
            self.assertEqual(fh.read(), old)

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
        self.assertEqual([b for _o, _n, h in patchmap.walk(text)[:1]
                          for *_c, b in h],
                         [[" a", "--- old", "+++ new", " b"], [" x", "+y"]])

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
            sp = build.SourcePatch(tmp, [p], 1)
            sp.check()
            ctx = sp.line_context(c)
            self.assertEqual([n for n in range(1, 14)
                              if ctx.map(n) is None], [12])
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
        # A macro of the file gives a function the name it has in the
        # object, from there on and only when it passes its argument on.
        two = ("void\ntrap(int a)\n{\n\ttrap1(a);\n}\n"
               "#define\ttrap(frame)\ttrap1(frame)\n"
               "#define\tf(a)\tg(a, 1)\n\n"
               "void\ntrap(int a)\n{\n}\n\nvoid\nf(void)\n{\n}\n")
        self.assertEqual(patchmap.function_extents(two),
                         {"trap": (2, 5), "trap1": (10, 12), "f": (15, 17)})

    def test_context(self):
        ctx = patchmap.LineContext(ORIG, PATCHED)
        self.assertFalse(ctx.function_untouched("edited"))
        self.assertFalse(ctx.function_untouched("constant"))
        self.assertTrue(ctx.function_untouched("locked"))
        self.assertTrue(ctx.moved(24, 25))
        self.assertFalse(ctx.moved(24, 24))
        # A line of locked(), but the patch writes 24 for a 23.
        self.assertEqual(ctx.map(23), 24)
        self.assertFalse(ctx.moved(23, 24))
        self.assertFalse(ctx.moved(14, ctx.map(14)))


class X86HelpersTest(unittest.TestCase):

    def test_helpers(self):
        code = bytes.fromhex("ba7b000000" "41bdc4010000" "c74424087b000000"
                             "4489e1" "418bcd" "48b87b00000000000000"
                             "e800000000" "ebfe" "68c4010000" "6a7b"
                             "ff9028010000" "41ffd3" "ffe0" "ff30")
        ins = x86.decode(code)
        self.assertEqual(x86.load_imm32(code, ins[0]), (1, 2))      # edx
        self.assertEqual(x86.load_imm32(code, ins[1]), (7, 13))     # r13d
        self.assertEqual(x86.load_imm32(code, ins[2]), (15, None))  # stack
        self.assertEqual(x86.mov_reg(code, ins[3]), (12, 1))       # r12d->ecx
        self.assertEqual(x86.mov_reg(code, ins[4]), (13, 1))       # r13d->ecx
        self.assertIsNone(x86.load_imm32(code, ins[5]))             # movabs
        self.assertEqual(x86.branch(code, ins[6])[0], "call")
        self.assertEqual(x86.branch(code, ins[7]), ("jmp", ins[7].start))
        self.assertEqual(x86.load_imm32(code, ins[8]),
                         (ins[8].start + 1, None))                  # push
        self.assertIsNone(x86.load_imm32(code, ins[9]))             # push imm8
        # call *0x128(%rax), call *%r11; not jmp *%rax and push (%rax)
        self.assertEqual([x86.branch(code, i) for i in ins[10:]],
                         [("call", None), ("call", None), None, None])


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
            moved=lambda old, new: 100 <= old < 200 and new == old + 1)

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
        # pushed, as the seventh argument
        self.assertTrue(self.line_only(self.body(120, b"\x68"),
                                       self.body(121, b"\x68")))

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
        # a call through a pointer, as vn_lock() ends in one; a jump
        # through one may be a switch
        for op, want in (("ff9028010000", True), ("41ffd3", True),
                         ("ffe0", False)):
            a = self.PUSH + b"\xba" + le32(120) + bytes.fromhex(op) + \
                self.TAIL
            self.assertIs(self.line_only(a, self.relined(a)), want, op)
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
            ctx = patchmap.LineContext(ORIG, PATCHED)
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
        ctx = patchmap.LineContext(ORIG, PATCHED)
        pairs = [("t.c", self.objs["orig"], self.objs["patched"])]
        line_ctx = {self.objs["patched"]: ctx}
        kmod = os.path.join(self.tmp, "kmod")
        seen = []

        made = build.extract.Extraction(0, "t.c", "kpb_tu0.o")

        def fake_extract(d, _obj, _kimg, _tu, _out, *_modules):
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


TUNABLES = """\
#define	CONCAT1(a, b)	a ## b
#define	CONCAT(a, b)	CONCAT1(a, b)
struct sysinit { int sub; void (*func)(const void *); const void *arg; };
struct tunable_int { const char *path; int *var; };
void	tunable_int_init(const void *);
#define	SET(set, sym)	static void const * const \\
	CONCAT(__set_sysinit_set_sym_, sym) \\
	__attribute__((__section__("set_sysinit_set"), __used__)) = &sym
#define	SYSINIT1(sym, func, arg)	static struct sysinit sym = { \\
	7, func, arg }; SET(sysinit_set, sym)
#define	TUNABLE_INT(path, var)						\\
	static struct tunable_int CONCAT(__tunable_int_, __LINE__) = { path, var }; \\
	SYSINIT1(CONCAT(CONCAT(__Tunable_init_, __LINE__), _sys_init),	\\
	    tunable_int_init, &CONCAT(__tunable_int_, __LINE__))
#define	COUNT(by)	do { static int CONCAT(count_, __LINE__);	\\
	CONCAT(count_, __LINE__) += (by); use(&CONCAT(count_, __LINE__)); \\
} while (0)
void	use(int *);
int	a, b, c;

int
edited(int x)
{
	return (x);
}

TUNABLE_INT("kern.a", &a);
TUNABLE_INT("kern.b", &b);
TUNABLE_INT("kern.c",
    &c);

void
counted(void)
{
	COUNT(1);
}
"""


@unittest.skipUnless(shutil.which(CC), "needs clang")
class LineNamesTest(unittest.TestCase):
    """What a macro names after the line it stands on (sys/kernel.h)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-lines-")
        self.addCleanup(shutil.rmtree, self.tmp)

    def compare(self, *edits, ctx=True):
        objs = []
        text = TUNABLES
        for old, new in edits:
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        for tag, t in (("o", TUNABLES), ("p", text)):
            d = os.path.join(self.tmp, tag)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "t.c"), "w") as f:
                f.write(t)
            objs.append(os.path.join(d, "t.o"))
            subprocess.run([CC, "-c"] + CFLAGS + [
                os.path.join(d, "t.c"), "-o", objs[-1]], check=True)
        first = 1 + text[:text.index('TUNABLE_INT("kern.a"')].count("\n")
        return first, diff.diff_objects(
            diff.ObjInfo(objs[0], "t.c"), diff.ObjInfo(objs[1], "t.c"),
            patchmap.LineContext(TUNABLES, text) if ctx else None)

    EDIT = ("	return (x);\n", "	x++;\n	return (x);\n")

    def test_the_lines_move(self):
        # By one, so that two of three names are there before and after,
        # each for the tunable of the line before.
        n, d = self.compare(self.EDIT)
        self.assertEqual((d.errors, d.warnings), ([], []))
        self.assertEqual(d.changed, ["counted", "edited"])
        want = {}
        for k in (n, n + 1, n + 3):
            for name in ("__tunable_int_%d", "__Tunable_init_%d_sys_init",
                         "__set_sysinit_set_sym___Tunable_init_%d_sys_init"):
                want[name % k] = name % (k - 1)
        self.assertEqual(d.line_names, want)
        self.assertEqual(d.as_dict()["line_names"], want)
        # What code uses is not taken for the same: the static of
        # counted() may be, and the patch says that it is a new one.
        self.assertEqual([x.rsplit("_", 1)[0] for x in d.new_objects],
                         ["counted.count"])
        self.assertEqual(d.renamed, {})
        # Without the patch nothing says that these are lines.
        _n, d = self.compare(self.EDIT, ctx=False)
        self.assertEqual(d.line_names, {})
        self.assertTrue(any("'set_sysinit_set' changed" in e
                            for e in d.errors), d.errors)

    def test_nothing_moves(self):
        _n, d = self.compare(("	return (x);", "	return (x + 1);"))
        self.assertEqual((d.errors, d.changed, d.line_names, d.new_objects),
                         ([], ["edited"], {}, []))

    def test_one_more(self):
        # A new one takes the line, and so the name, of the first.
        n, d = self.compare(('TUNABLE_INT("kern.a"',
                             'TUNABLE_INT("kern.a0", &a);\n'
                             'TUNABLE_INT("kern.a"'))
        self.assertEqual(len(d.errors), 1, d.errors)
        self.assertIn("linker set 'set_sysinit_set' changed", d.errors[0])
        self.assertEqual([x for x in d.new_objects if "count" not in x], [
            "__Tunable_init_%d_sys_init" % (n - 1),
            "__set_sysinit_set_sym___Tunable_init_%d_sys_init" % (n - 1),
            "__tunable_int_%d" % (n - 1)])

    def test_one_is_another(self):
        # The line that it is named after has moved, and is the same; what
        # it stands for is not.
        n, d = self.compare(self.EDIT, ('"kern.c"', '"kern.d"'))
        self.assertIn("static data '__tunable_int_%d' changed" % (n + 2),
                      "\n".join(d.errors))
        # One less: no other takes its place.
        _n, d = self.compare(self.EDIT, ('TUNABLE_INT("kern.b", &b);\n', ""))
        self.assertEqual(len(d.errors), 1, d.errors)
        self.assertIn("linker set 'set_sysinit_set' changed", d.errors[0])
        self.assertEqual([x for x in d.new_objects if "count" not in x], [])


if __name__ == "__main__":
    unittest.main()
