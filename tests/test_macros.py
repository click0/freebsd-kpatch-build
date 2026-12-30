"""test_macros.py — macros to which a patch gives another value (kpatch-build)

What kpb/macros.py finds in the sources before and after a patch, the
numbers it makes of constant expressions, and the warning of build, for a
macro of one source file and for one of several.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import test_pipeline as tp  # noqa: E402
import test_units as tu  # noqa: E402
from kpb import build, macros  # noqa: E402


class ChangedTest(unittest.TestCase):
    """The names that are worth a question to the preprocessor."""

    def changed(self, old, new):
        return macros.changed([(old, new)])

    def test_another_value(self):
        self.assertEqual(self.changed("#define A 1\n#define B 2\n",
                                      "#define A 1\n#define B 3\n"), ["B"])
        self.assertEqual(self.changed(" # define A (1 << \\\n\t3)\n",
                                      "#define A (1 << \\\r\n 4)\n"), ["A"])

    def test_the_same_in_other_words(self):
        for new in ("#define\tA\t1\n", "#define A 1 /* one */\n",
                    "#  define A /* a\n comment */ 1 // more\n",
                    "int new; /* #define A 2\n*/\n#define A 1\n"):
            self.assertEqual(self.changed("#define A 1\n", new), [], new)

    def test_what_is_in_quotes_is_no_comment(self):
        self.assertEqual(self.changed('#define A "/*"\n#define B 1\n',
                                      '#define A "/*"\n#define B 2\n'), ["B"])

    def test_new_gone_and_with_arguments(self):
        self.assertEqual(self.changed("#define OLD 1\n#define F(x) (x)\n",
                                      "#define NEW 1\n#define F(x) (-x)\n"),
                         [])

    def test_another_choice(self):
        """One that another definition is taken for."""
        text = "#if %s\n#define A 1\n#else\n#define A 2\n#endif\n" \
            "#define B 7\n"
        self.assertEqual(self.changed(text % "X > 3", text % "X > 4"),
                         ["A", "B"])
        self.assertEqual(self.changed(text % "X", text % "X"), [])


class ConstantTest(unittest.TestCase):
    """More of them, compared with the compiler: test_fuzz_macros.py."""

    def test_numbers(self):
        for text, n in (("0x10", 16), ("(1<<3)", 8), ("0b101", 5),
                        ("017", 15), ("0", 0), ("~0u", 0xffffffff),
                        ("~0", -1), ("1 << 31", -1 << 31), ("1u << 31",
                                                            1 << 31),
                        ("(uint8_t)0x1ff + 1", 256), ("(u_long)1 << 40",
                                                      1 << 40),
                        ("(const unsigned char)-1", 255),
                        ("(unsigned long long)-1", (1 << 64) - 1),
                        ("0xffffffff", 0xffffffff), ("-7 / 2", -3),
                        ("-7 % 2", -1), ("-1 > 0u", 1), ("'a'", 97),
                        ("'\\n'", 10), ("'\\x1b'", 27), ("'\\033'", 27),
                        ("1 ? 5 : 1 / 1", 5), ("0 && 1 / 0", 0),
                        ("1 ? -1 : 0ul", (1 << 64) - 1), ("(bool)5", 1),
                        ("1 | 2 ^ 3 & 4 == 4", 3), ("- - 1", 1)):
            self.assertEqual(macros.constant(text), n, text)

    def test_no_numbers(self):
        for text in ("", "5 * hz", "sizeof(int)", "08", "1.5", "1 / 0",
                     "(1", "1)", "1 2", "1 ? 5 : 1 / 0", "1 << 40",
                     "1 << -1", '"text"',
                     "'\\xff'", "'ab'", "L'a'", "(struct s *)0", "(char)1",
                     "(int *)0", "0x7fffffff + 1", "99999999999999999999999",
                     "1ulul", "{ 1, 2 }", "do { } while (0)", "@", "?",
                     "(" * 5000 + "1" + ")" * 5000, "-" * 5000 + "1"):
            self.assertIsNone(macros.constant(text), text[:40])

    def test_moved(self):
        old = {"A": "1", "B": "(1+1)", "C": "f(1)", "D": "4", "E": "5"}
        new = {"A": "2", "B": "2", "C": "f(2)", "D": "4", "F": "5"}
        self.assertEqual(macros.moved(old, new), [("A", 1, 2)])

    def test_the_warning(self):
        said = macros.other_values({"A": (8, 0x80000000), "B": (5, 11),
                                    "C": (0, 4), "D": (1, 2), "E": (-1, 1)},
                                   ["a.c", "b.c", "c.c", "d.c", "e.c"])
        self.assertIn("in the new code of a.c, b.c, c.c and 2 more: A "
                      "0x80000000 (was 0x8), B 11 (was 5), C 4 (was 0), D 2 "
                      "(was 1) and 1 more.  ", said)

    def test_the_output_is_read(self):
        """What a source has of its own that looks so is no harm."""
        text = 'x = 1;\n%s "A" (1 << 3) \n %s "B"\n%s C 3\n"%s "D" 3;\n' % (
            (macros.MARK,) * 4)
        self.assertEqual(macros.values(text), {"A": "(1 << 3)", "B": ""})


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class BuildMacrosTest(tu.BuildCase):
    """build with patches for flags of the fake tree."""

    FLAGS = """
#define JOB_BUSY 0x%x
#define JOB_DONE (1 << JOB_LAST)
#define JOB_LAST %d
#ifdef JOB_NOWHERE
#define JOB_OLD %d
#endif
#define JOB_WAIT (%d * job_hz)
struct job { int j_flags; };
"""
    CODE = """
int job_hz;
int job_busy(struct job *j) { return (j->j_flags & JOB_BUSY); }
int job_done(struct job *j) { return ((j->j_flags & JOB_DONE) ? JOB_WAIT :
	0); }
"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.files = {}
        for name, code in (("kern_other.c", cls.CODE),
                           ("kern_demo.c", cls.CODE.replace("job_", "job2_")
                            .replace("int job2_hz;", "extern int job_hz;"))):
            rel = "sys/kern/" + name
            with open(os.path.join(cls.srcdir, rel)) as fh:
                cls.files[rel] = fh.read(), code

    def with_flags(self, both):
        """The flags in kern_other.c, or in two files."""
        flags = self.FLAGS % (2, 3, 1, 5)
        now = {rel: text + flags + code
               for rel, (text, code) in self.files.items()
               if both or rel.endswith("kern_other.c")}
        for rel, text in now.items():
            with open(os.path.join(self.srcdir, rel), "w") as fh:
                fh.write(text)

        def back():
            for rel, (text, _code) in self.files.items():
                with open(os.path.join(self.srcdir, rel), "w") as fh:
                    fh.write(text)
            tp.sh(["make", "kernel.full"], cwd=self.objdir)
        self.addCleanup(back)
        tp.sh(["make", "kernel.full"], cwd=self.objdir)
        return now, flags

    def warnings(self):
        with open(os.path.join(self.tmp, "w%d" % self.count, "work",
                               "report.json")) as fh:
            return [w for u in json.load(fh)["units"]
                    for w in u["warnings"] if "macros" in w]

    def said(self, now, flags, *values):
        self.build(patches=[self.write_patch(
            os.path.basename(rel) + ".patch", rel, text,
            text.replace(flags, self.FLAGS % values))
                            for rel, text in now.items()])
        return self.warnings()

    def test_in_a_source(self):
        now, flags = self.with_flags(False)
        got = self.said(now, flags, 4, 5, 2, 6)
        self.assertEqual(len(got), 1)
        # One that is taken from the changed one has not changed itself,
        # one of a variable is no number, and one that is not defined
        # there has none.
        self.assertIn("macros have other values in the new code of "
                      "kern_other.c: JOB_BUSY 4 (was 2), JOB_LAST 5 (was 3)."
                      "  Where an object that is there holds the old one",
                      got[0])
        self.assertEqual(self.said(now, flags, 2, 3, 2, 6), [])

    def test_in_two(self):
        """Said once for all that have it."""
        now, flags = self.with_flags(True)
        got = self.said(now, flags, 4, 3, 1, 5)
        self.assertEqual(len(got), 1)
        self.assertRegex(got[0], "in the new code of kern_(demo|other).c, "
                         "kern_(demo|other).c: JOB_BUSY 4 \\(was 2\\)\\.  ")


class MacroValuesTest(unittest.TestCase):

    def test_a_source_that_cannot_be_asked(self):
        """It has no values, and the build goes on."""
        c = build.CompileCmd("/nowhere/a.c", "a.o",
                             [tp.CC, "-c", "/nowhere/a.c", "-o", "a.o"])
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(build.macro_values([c], ["A"], d, d,
                                                dict(os.environ), 1), {})
            self.assertEqual(build.macro_values([c], [], d, d, None, 1), {})


if __name__ == "__main__":
    unittest.main()
