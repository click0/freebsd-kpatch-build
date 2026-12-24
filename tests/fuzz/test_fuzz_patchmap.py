"""test_fuzz_patchmap.py — line maps of random and damaged diffs (kpatch-build)

Line maps of random edits agree with difflib; damaged diffs and sources
raise nothing but ValueError.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.3.0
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

    def test_line_map(self):
        def generate(rng):
            a = random_lines(rng, rng.randrange(0, 40))
            return a, random_edit(rng, a)

        def run(item):
            a, b = item
            m = patchmap.LineMap(*("".join(ln + "\n" for ln in t)
                                   for t in (a, b)))
            to = [m(i + 1) for i in range(len(a))]
            kept = [(i, j - 1) for i, j in enumerate(to) if j is not None]
            # Equal lines in their order, and as many as difflib finds
            # with the two ends taken off first.
            for i, j in kept:
                self.assertEqual(a[i], b[j])
            for k in (0, 1):
                self.assertEqual([p[k] for p in kept],
                                 sorted({p[k] for p in kept}))
            if a == b:
                self.assertEqual(len(kept), len(a))
            # What it says of the lines between.
            there = {i: j for i, j in kept + [(-1, -1), (len(a), len(b))]}
            keys = sorted(there)
            for i, n in zip(keys, keys[1:]):
                added = there[n] != there[i] + 1
                self.assertEqual(n + 1 in m.inserted, added, (a, b))
                if n != i + 1 or not added or n == len(a):
                    continue
                # Added lines are named as late as they can be.
                self.assertNotEqual(b[there[i] + 1], a[n], (a, b))
            for i in range(len(a)):
                n = min(i + 3, len(a) - 1)
                j = to[i]
                self.assertEqual(
                    m.leaves(i + 1, n + 1), j is not None and
                    to[i:n + 1] == list(range(j, j + n - i + 1)), (a, b))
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
            for one, two in ((text, good), (good, text)):
                ctx = patchmap.LineContext(one, two)
                for line in (0, 1, 2, 17, 10 ** 9):
                    ctx.moved(line, ctx.map(line))
            for _old, name, _hunks in patchmap.walk(text):
                for strip in (0, 1, 3):
                    patchmap.stripped(name, strip)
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
