"""test_fuzz_data.py — random switches of static data against the C code
of kernel/ (kpatch-build)

The functions of kern_livepatch.c that write the static data of a set
(docs/DESIGN.md 4.14) run on the host in data-harness.c, under the address
and undefined-behaviour sanitizers where the compiler has them: random
data, tables of vnode operations and classes of drivers, patches that
change them, and random sequences of sets that are enabled, replaced, tried
and disabled while a sysctl writes to the same places, the classes are asked
for their methods and a module comes and goes.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402

CODE = os.path.join(fuzzlib.ROOT, "kernel", "sys", "kern",
                    "kern_livepatch.c")
HARNESS = os.path.join(HERE, "data-harness.c")
CASES = 2000            # a run
FUNCTIONS = ("static uintptr_t\nlivepatch_vop_taken(",
             "static void __noinline\nlivepatch_kobj_forget(",
             "static bool\nlivepatch_kobj_heir(",
             "static const uint8_t *\nlivepatch_data_value(",
             "static bool\nlivepatch_data_is(",
             "static void\nlivepatch_data_write(",
             "static bool\nlivepatch_data_mine(",
             "static const char *\nlivepatch_data_blocked(",
             "static void\nlivepatch_data_on(",
             "static void\nlivepatch_data_off(",
             "static int\nlivepatch_data_swap(",
             "static int\nlivepatch_rv_data(")

# Mistakes the harness must find: the code as it is, and with the mistake.
KNOWN = (
    ("a place forgotten when another set is refused",
     "\t\t\td->on = d->on || d->left;\n", ""),
    ("a value of something else written over",
     "if (d->on && !livepatch_data_is(d, d->md->new_val)) {", "if (false) {"),
    ("the old values not looked for",
     "\t\t    !livepatch_data_is(&f->data[i], f->data[i].md->old_val))",
     "\t\t    false)"),
    ("a vop_bypass of its own taken for that of the defaults",
     "if (!bypass && v->vop_default != NULL)",
     "if (v->vop_default != NULL)"),
    ("a table that is not registered yet",
     "\tif (!v->registered)\n\t\treturn (0);\n", ""),
    ("what is only to be tried",
     "if (rv->busy.what == NULL && !rv->dry) {",
     "if (rv->busy.what == NULL) {"),
    ("a class that is not told to look again",
     "\t}\n\tlivepatch_kobj_forget(d);\n", "\t}\n"),
    ("a class that inherits left without its methods",
     "i < d->md->size && !livepatch_kobj_heir(d);", "i < d->md->size;"),
    ("a class that inherits taken for one of something else",
     "return (livepatch_kobj_heir(d) || ", "return ("),
)


def body(mistake=None):
    with open(CODE) as f:
        code = f.read()
    out = []
    for start in FUNCTIONS:
        i = code.index(start)
        out.append(code[i:code.index("\n}\n", i) + 3])
    text = "\n".join(out)
    if mistake is not None:
        if text.count(mistake[0]) != 1:
            raise AssertionError("not once: %r" % mistake[0])
        text = text.replace(*mistake)
    return text


@unittest.skipUnless(fuzzlib.c_compilers(), "needs a C compiler")
class DataFuzzTest(fuzzlib.FuzzCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-fuzz-data.")
        cls.cc = fuzzlib.c_choose(cls.tmp)
        cls.exe = cls.build("data")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    @classmethod
    def build(cls, name, mistake=None):
        return fuzzlib.c_build(cls.cc, HARNESS, os.path.join(cls.tmp, name),
                               {"data-body.c": body(mistake)})

    def test_random_switches(self):
        for seed in range(fuzzlib.SEED, fuzzlib.SEED + 4):
            n = CASES * max(fuzzlib.N, 300) // 300
            rc, out = fuzzlib.c_run(self.exe, seed, n)
            self.assertEqual(rc, 0, "seed %d, with %s:\n%s" % (
                seed, fuzzlib.c_describe(self.cc), out))

    def test_known_mistakes_are_found(self):
        for i, (what, old, new) in enumerate(KNOWN):
            with self.subTest(what):
                exe = self.build("mistake%d" % i, (old, new))
                rc, out = fuzzlib.c_run(exe, 1, CASES)
                self.assertNotEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()
