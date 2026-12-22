"""test_fuzz_stale.py — livepatch_stale() of kernel/ on random stacks (kpatch-build)

livepatch_stale() of kernel/sys/kern/kern_livepatch.c, with
livepatch_md_frame_up() and livepatch_md_trappc() of the amd64 file and,
in a second program, of the arm64 file, is compiled on the host into stale-harness.c (with AddressSanitizer and
UndefinedBehaviorSanitizer when a compiler has them) and asked about
words on random stacks: chains of frames that loop, leave the stack or
end in any value, return addresses, contexts saved by interrupts, noise.
It must read nothing outside the stack, end, and answer as the three ways
of docs/DESIGN.md 4.12 do, worked out by the harness on its own.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.3.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import collections
import os
import random
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402

MI = os.path.join(fuzzlib.ROOT, "kernel", "sys", "kern", "kern_livepatch.c")
MD = os.path.join(fuzzlib.ROOT, "kernel", "sys", "amd64", "amd64",
                  "livepatch_machdep.c")
MD64 = os.path.join(fuzzlib.ROOT, "kernel", "sys", "arm64", "arm64",
                    "livepatch_machdep.c")
HARNESS = os.path.join(HERE, "stale-harness.c")
CASES = 2000            # stacks a run

# Mistakes the harness must find: the code as it is, and with the mistake.
KNOWN = (
    ("the return address of a frame taken for one left over",
     (MI, "if (up == 0 || w == up + sizeof(uintptr_t))",
      "if (up == 0)")),
    ("a saved context between the two frames not looked for",
     (MI, "if (livepatch_md_trappc((const uintptr_t *)a, hi)) {",
      "if (a == 0 && livepatch_md_trappc((const uintptr_t *)a, hi)) {")),
    ("the second way with kern.patch.unwind=1",
     (MI, "\tif (livepatch_unwind < 2)\n\t\treturn (false);\n"
      "\tt = livepatch_func_of(",
      "\tt = livepatch_func_of(")),
    ("a frame pointer read past the end of the stack",
     (MD, "top - up < 2 * sizeof(uintptr_t)",
      "top - up < sizeof(uintptr_t)")),
    ("the end of a frame worked out with a sum that wraps",
     (MD, " up >= top ||\n\t    top - up < 2 * sizeof(uintptr_t))",
      "\n\t    up + 2 * sizeof(uintptr_t) > top)")),
)
KNOWN64 = (
    ("the context an interrupt saved taken for a frame",
     (MD64, "if (up - fp > sizeof(struct trapframe) && ",
      "if (up - fp > top && ")),
    ("a signed return address compared as it is",
     (MD64, "if (LIVEPATCH_ADDR(((const uintptr_t *)up)[1]) < ",
      "if (((const uintptr_t *)up)[1] < ")),
    ("the end of a frame worked out with a sum that wraps",
     (MD64, " up >= top ||\n\t    top - up < 2 * sizeof(uintptr_t))",
      "\n\t    up + 2 * sizeof(uintptr_t) > top)")),
)


def function(path, start):
    """The text of a function, from start to its closing brace."""
    with open(path) as f:
        code = f.read()
    i = code.index(start)
    return code[i:code.index("\n}\n", i) + 3]


def body(mutate=None, md=MD):
    parts = [(md, "uintptr_t\nlivepatch_md_frame_up("),
             (md, "bool\nlivepatch_md_trappc("),
             (MI, "static bool\nlivepatch_stale(")]
    texts = []
    if md == MD64:
        with open(md) as f:
            code = f.read()
        i = code.index("#define\tLIVEPATCH_SPSR_RES0")
        texts.append(code[i:code.index("\n\n", i)])
    for path, start in parts:
        text = function(path, start)
        if mutate is not None and mutate[0] == path and mutate[1] in text:
            if text.count(mutate[1]) != 1:
                raise AssertionError("not once: %r" % mutate[1])
            text = text.replace(mutate[1], mutate[2])
            mutate = None
        texts.append(text)
    if mutate is not None:
        raise AssertionError("not in the code: %r" % mutate[1])
    return "\n".join(texts)


def build(tmp, how, mutate=None, name="stale", md=MD):
    if md == MD64:
        how = (how[0], how[1] + ["-DKPB_ARM64"])
    return fuzzlib.c_build(how, HARNESS, os.path.join(tmp, name),
                           {"stale-body.c": body(mutate, md)})


@unittest.skipUnless(fuzzlib.c_compilers(), "needs a C compiler")
class StaleFuzzTest(fuzzlib.FuzzCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-fuzz-stale.")
        cls.cc = fuzzlib.c_choose(cls.tmp)
        cls.how = fuzzlib.c_describe(cls.cc)
        cls.exe = build(cls.tmp, cls.cc)
        cls.exe64 = build(cls.tmp, cls.cc, name="stale64", md=MD64)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def test_random_stacks(self):
        self.random_stacks("stale", self.exe)

    def test_random_stacks_arm64(self):
        self.random_stacks("stale64", self.exe64)

    def random_stacks(self, name, exe):
        total = collections.Counter()

        def generate(rng):
            return rng.getrandbits(62)

        def one(seed):
            status, out = fuzzlib.c_run(exe, seed, CASES)
            if status != 0 or not out.startswith("ok "):
                raise AssertionError("%s, seed %d: exit status %d\n%s" % (
                    self.how, seed, status, out))
            words = out.split()
            for key, value in zip(words[1::2], words[2::2]):
                total[key] += int(value)

        self.campaign(name, generate, one, ())
        if fuzzlib.N < 100:
            return
        # Each of the three ways, the return address of a frame, a
        # context saved between two frames.
        for key in ("first", "second", "third", "slots", "traps"):
            self.assertGreater(total[key], 0, (key, total))

    def test_known_mistakes(self):
        # Copies of the code with a mistake: each must fail.
        for i, (what, mutate) in enumerate(KNOWN + KNOWN64):
            exe = build(self.tmp, self.cc, mutate, "known%d" % i,
                        MD64 if i >= len(KNOWN) else MD)
            rng = random.Random("%d/known/%s" % (fuzzlib.SEED, what))
            for _ in range(50):
                status, out = fuzzlib.c_run(exe, rng.getrandbits(62),
                                            CASES)
                if status != 0:
                    break
            else:
                self.fail("%s: not found in 50 runs (%s)" % (what,
                                                             self.how))


if __name__ == "__main__":
    unittest.main()
