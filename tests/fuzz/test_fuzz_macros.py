"""test_fuzz_macros.py — constant expressions and the text of macros (kpatch-build)

Two targets for kpb/macros.py.  Random expressions, whose numbers the
compiler also makes: where macros.constant() gives a number, it is the
compiler's.  And damaged sources, for which macros.changed() has to come back
soon, with names only.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
from kpb import elf, macros  # noqa: E402

COMPILERS = [cc for cc in (os.environ.get("CC", "clang"), "gcc")
             if shutil.which(cc)]
CASTS = ("int", "unsigned", "unsigned long", "long long", "short", "u_int",
         "unsigned char", "signed char", "uint8_t", "int16_t", "u_int32_t",
         "uint64_t", "const long", "_Bool", "size_t")
TYPEDEFS = """
typedef unsigned int u_int; typedef unsigned char uint8_t;
typedef short int16_t; typedef unsigned int u_int32_t;
typedef unsigned long uint64_t; typedef unsigned long size_t;
"""
OPERATORS = ("+", "-", "*", "/", "%", "&", "|", "^", "<<", ">>", "==", "!=",
             "<", ">", "<=", ">=", "&&", "||")


def expression(rng, depth=0):
    how = rng.randrange(12)
    if depth > 4 or how < 4:
        n = rng.choice((rng.randrange(10), rng.randrange(70),
                        rng.getrandbits(16), rng.getrandbits(32),
                        rng.getrandbits(63), 0x7fffffff, 0x80000000))
        text = rng.choice(("%d", "%d", "0x%x", "0X%X", "0%o")) % n
        return rng.choice((text, text + rng.choice(("u", "UL", "l", "ULL")),
                           "'%s'" % rng.choice(("a", "\\n", "\\\\", "\\x41",
                                                "\\101", "\\'"))))
    a = expression(rng, depth + 1)
    if how < 6:
        return rng.choice(("-%s", "~%s", "!%s", "+ %s", "- %s")) % (
            "(%s)" % a if rng.random() < 0.7 or a[0] in "+-" else a)
    if how < 7:
        return "(%s)(%s)" % (rng.choice(CASTS), a)
    b = expression(rng, depth + 1)
    if how < 8:
        return "(%s ? %s : %s)" % (a, b, expression(rng, depth + 1))
    text = "%s %s %s" % (a, rng.choice(OPERATORS), b)
    return "(%s)" % text if rng.random() < 0.6 else text


@unittest.skipUnless(COMPILERS, "needs a C compiler")
class ExpressionTest(unittest.TestCase):

    def test_as_the_compiler(self):
        rng = random.Random(fuzzlib.SEED)
        texts = [expression(rng) for _ in range(max(fuzzlib.N, 50) * 4)]
        mine = [macros.constant(t) for t in texts]
        self.assertGreater(sum(m is not None for m in mine), len(texts) // 3)
        for cc in COMPILERS:
            self.compare(cc, texts, mine)

    def compare(self, cc, texts, mine):
        """Lines that the compiler refuses are left out, and must have no
        number here."""
        left = {i for i, m in enumerate(mine) if m is not None}
        with tempfile.TemporaryDirectory() as tmp:
            src, obj = os.path.join(tmp, "e.c"), os.path.join(tmp, "e.o")
            with open(src, "w") as fh:
                fh.write(TYPEDEFS.replace("\n", " ") + "\n")
                for i, t in enumerate(texts):
                    fh.write("unsigned long long v%d = (%s);\n" % (i, t)
                             if i in left else "\n")
            p = subprocess.run([cc, "-w", "-c", src, "-o", obj] + (
                ["-ferror-limit=0", "--target=x86_64-unknown-freebsd15.0"]
                if "clang" in cc else []), stderr=subprocess.PIPE,
                universal_newlines=True)
            bad = {int(n) - 2 for n in re.findall(r"e\.c:(\d+):\d+: error",
                                                  p.stderr)}
            self.assertEqual([texts[i] for i in sorted(bad)], [], cc)
            self.assertEqual(p.returncode, 0, p.stderr)
            e = elf.ElfFile(obj)
            got = {}
            for y in e.symbols:
                if re.match(r"v\d+$", y.name):
                    sec = e.sections[y.shndx]
                    got[int(y.name[1:])] = 0 if sec.type == elf.SHT_NOBITS \
                        else int.from_bytes(sec.data[y.value:y.value + 8],
                                            "little")
            e.close()
        self.assertEqual(set(got), left)
        for i in sorted(left):
            self.assertEqual(got[i], mine[i] & ((1 << 64) - 1),
                             "%s: %s" % (cc, texts[i]))


class SourceTest(fuzzlib.FuzzCase):

    PIECES = ("#define A 1\n", "# define B (A + \\\n 2)\n", "#", "\\\n",
              "/*", "*/", "//", '"', "'", "#if A\n", "#endif\n", "\n", " ",
              "#define F(x) x\n", "#undef A\n", "\\", "\0", "\r\n", "\u0456",
              "#define", "A", "(", ")", "'\\''", '"\\"" ')

    def test_damaged_sources(self):
        def text(rng):
            return "".join(rng.choice(self.PIECES)
                           for _ in range(rng.randrange(60)))

        def run(item):
            old, new = item.decode("utf-8").split("\1")
            for n in macros.changed([(old, new)]):
                self.assertRegex(n, r"\A[A-Za-z_]\w*\Z")
            for v in macros.values(new).values():
                macros.constant(v)
            macros.constant(old)

        self.campaign("macros", lambda rng: ("%s\1%s" % (
            text(rng), text(rng))).encode("utf-8"), run, ())


if __name__ == "__main__":
    unittest.main()
