"""test_fuzz_patchmap.py — line maps of random and damaged diffs (kpatch-build)

Line maps of random edits agree with difflib; damaged diffs and sources
raise nothing but ValueError.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import difflib
import os
import random
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
from kpb import patchmap  # noqa: E402


WORDS = ("int", "x", "=", "lock(&m);", "unlock(&m);", "return", "(0);",
         "{", "}", "if", "(x)", "foo(void)", "static", "/* c */", "",
         "\t", "bar(int a)", ";", "KASSERT(x, (\"x\"));")


def random_lines(rng, n):
    return [" ".join(rng.choice(WORDS) for _ in range(rng.randrange(0, 4)))
            for _ in range(n)]


def random_edit(rng, a):
    b = list(a)
    for _ in range(rng.randrange(0, 6)):
        pos = rng.randrange(len(b) + 1)
        how = rng.randrange(4)
        if how == 0:
            b[pos:pos] = random_lines(rng, rng.randrange(1, 4))
        elif how == 1:
            del b[pos:pos + rng.randrange(1, 4)]
        elif how == 2 and pos < len(b):
            b[pos] = b[pos] + " /* changed */"
        else:
            b[pos:pos + rng.randrange(0, 3)] = random_lines(
                rng, rng.randrange(0, 3))
    return b


class PatchMapFuzzTest(fuzzlib.FuzzCase):

    def test_line_map_agrees_with_difflib(self):
        def generate(rng):
            a = random_lines(rng, rng.randrange(0, 40))
            return a, random_edit(rng, a), rng.randrange(0, 4)

        def run(item):
            a, b, context = item
            text = "\n".join(difflib.unified_diff(
                a, b, "a/sys/kern/f.c", "b/sys/kern/f.c", n=context,
                lineterm=""))
            maps = patchmap.parse(text)
            if a == b:
                self.assertEqual(maps, {})
                return
            m = maps["sys/kern/f.c"]
            want = {}
            ops = difflib.SequenceMatcher(None, a, b).get_opcodes()
            for tag, i1, i2, j1, j2 in ops:
                for k in range(i2 - i1):
                    want[i1 + k + 1] = j1 + k + 1 if tag == "equal" else None
            for old in range(1, len(a) + 1):
                new = m(old)
                self.assertEqual(new, want[old], (old, text))
                if new is not None:
                    self.assertEqual(a[old - 1], b[new - 1])
                else:
                    self.assertIn(old, m.touched)
            # Lines next to an insertion count as touched; others do not.
            for tag, i1, i2, j1, j2 in ops:
                if tag == "insert":
                    for old in (i1, i1 + 1):
                        if 1 <= old <= len(a):
                            self.assertIn(old, m.touched)
            far = set(range(1, len(a) + 1))
            for tag, i1, i2, j1, j2 in ops:
                if tag != "equal":
                    far -= set(range(i1, i2 + 2))
            self.assertFalse(far & m.touched, text)
            # The reverse diff maps back onto equal lines.
            rtext = "\n".join(difflib.unified_diff(
                b, a, "a/sys/kern/f.c", "b/sys/kern/f.c", n=context,
                lineterm=""))
            r = patchmap.parse(rtext)["sys/kern/f.c"]
            for new in range(1, len(b) + 1):
                if r(new) is not None:
                    self.assertEqual(b[new - 1], a[r(new) - 1])
        self.campaign("line map", generate, run, ())

    def test_damaged_diffs_and_sources(self):
        a = random_lines(random.Random(fuzzlib.SEED), 30)
        b = random_edit(random.Random(fuzzlib.SEED + 1), a) + ["end"]
        good = "\n".join(difflib.unified_diff(a, b, "a/f.c", "b/f.c",
                                              lineterm=""))

        def generate(rng):
            t = list(good)
            for _ in range(rng.randrange(1, 8)):
                pos = rng.randrange(len(t) + 1)
                how = rng.randrange(4)
                if how == 0:
                    t[pos:pos + rng.randrange(1, 20)] = []
                elif how == 1:
                    t[pos:pos] = rng.choice(("@@ -", "\n", "+", "-", " ",
                                             "999999999", ",0 ", "+++ ",
                                             "--- ", "\\ No newline", "\0",
                                             "@@ -1,2 +1,2 @@\n"))
                elif how == 2 and pos < len(t):
                    t[pos] = chr(rng.randrange(1, 0x250))
                else:
                    t[pos:pos] = t[pos:pos + rng.randrange(1, 60)]
            return "".join(t)

        def run(text):
            for strip in (0, 1, 3):
                for path, m in patchmap.parse(text, strip).items():
                    for line in (0, 1, 2, 17, 10 ** 9):
                        m(line)
                    patchmap.LineContext(m, text).in_untouched_function(3)
            names = patchmap.Touched([text])
            self.assertLessEqual(names.declared, names.words | set(
                patchmap.WORD.findall(text)))
            for first, last, _names in patchmap.static_declarations(text):
                self.assertTrue(0 <= first <= last <= text.count("\n"))
            for name, (first, last) in patchmap.function_extents(
                    text).items():
                self.assertTrue(1 <= first <= last <=
                                len(patchmap.split_lines(text)),
                                (name, first, last))
        self.campaign("damaged diff", generate, run, (ValueError,))


if __name__ == "__main__":
    unittest.main()
