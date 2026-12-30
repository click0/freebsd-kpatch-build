"""test_fuzz_shadow.py — the shadow variables of kernel/ under random operations (kpatch-build)

The code of the shadow variables in kernel/sys/kern/kern_livepatch.c,
with smaller tables, is compiled on the host into shadow-harness.c (with
AddressSanitizer and UndefinedBehaviorSanitizer when a compiler has
them) and run once per seed.  Each run makes random operations against a
model: variables made, looked up and freed, objects freed, ids followed
and no longer followed, allocations that fail when they may not wait,
and at every unlock, now and then, what another CPU does meanwhile.  No
variable may be lost, kept or freed twice, no destructor called wrongly,
no table read after it was freed, and no free that reads without the
mutex may miss a variable.  The members that patches add to structures
are held to the same, with objects anywhere in the memory that is freed.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import collections
import os
import random
import re
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402

MI = os.path.join(fuzzlib.ROOT, "kernel", "sys", "kern", "kern_livepatch.c")
HARNESS = os.path.join(HERE, "shadow-harness.c")

# Smaller tables: more of them in a run, more pieces to every walk and
# more calls while one is being filled.
SMALL = (("LIVEPATCH_SHADOW_HASH", "16"),
         ("LIVEPATCH_SHADOW_HASH_MAX", "(1UL << 10)"),
         ("LIVEPATCH_SHADOW_STEP", "2"),
         ("LIVEPATCH_SHADOW_PIECE", "8"),
         ("LIVEPATCH_MEMBER_BATCH", "3"),
         ("LIVEPATCH_MEMBER_SPARES", "4"))

# Mistakes the harness must find: the code as it is, and with the mistake.
KNOWN = (
    ("a table freed before every CPU was seen outside its critical "
     "section",
     ("\tcpus_fence_seq_cst();\n\tquiesce_all_critical();\n"
      "\tfor (; t != NULL; t = older) {\n\t\tolder = t->older;\n"
      "\t\tfree(t, M_LIVEPATCH_SHTAB);\n\t}",
      "\tfor (; t != NULL; t = older) {\n\t\tolder = t->older;\n"
      "\t\tfree(t, M_LIVEPATCH_SHTAB);\n\t}\n"
      "\tcpus_fence_seq_cst();\n\tquiesce_all_critical();")),
    ("the head of a chain empty while the chain is moved",
     ("\t\tatomic_store_ptr(&LIST_FIRST(head), LIVEPATCH_SHADOW_MOVED);\n"
      "\t\tfor (; sh != NULL; sh = next) {\n"
      "\t\t\tnext = LIST_NEXT(sh, link);\n"
      "\t\t\tLIST_INSERT_HEAD(&nt->heads[livepatch_shadow_hash(\n"
      "\t\t\t    livepatch_shadow_place(sh)) & nt->mask], sh, link);\n"
      "\t\t}",
      "\t\tLIST_FIRST(head) = NULL;\n"
      "\t\tfor (; sh != NULL; sh = next) {\n"
      "\t\t\tnext = LIST_NEXT(sh, link);\n"
      "\t\t\tLIST_INSERT_HEAD(&nt->heads[livepatch_shadow_hash(\n"
      "\t\t\t    livepatch_shadow_place(sh)) & nt->mask], sh, link);\n"
      "\t\t}\n"
      "\t\tatomic_store_ptr(&LIST_FIRST(head), LIVEPATCH_SHADOW_MOVED);")),
    ("a new variable in the next table while its chain in the old one "
     "is not moved",
     ("LIST_INSERT_HEAD(livepatch_shadow_chain(obj), new, link);",
      "LIST_INSERT_HEAD(livepatch_shadow_next != NULL ?\n"
      "\t\t    &livepatch_shadow_next->heads[livepatch_shadow_hash(obj) &\n"
      "\t\t    livepatch_shadow_next->mask] : livepatch_shadow_chain(obj),\n"
      "\t\t    new, link);")),
    ("a walk of free_all that goes on after a table was begun",
     ("for (i = 0; i < chains && livepatch_shadow_gen == gen;) {",
      "for (i = 0; i < chains && (gen != 0 || 1);) {")),
    ("the link of a variable left in its chain when the variable goes",
     ("\tif (sh->other != NULL) {\n\t\tLIST_REMOVE(sh->other, link);\n"
      "\t\tlivepatch_shadow_links--;\n\t}",
      "\tif (sh->other != NULL)\n\t\tlivepatch_shadow_links--;")),
    ("a walk of a chain that goes on from the partner that went too",
     ("\tif (next != NULL && next == sh->other)\n"
      "\t\tnext = LIST_NEXT(next, link);\n",
      "")),
    ("a link taken for a variable of the object it is in",
     ("if (sh->obj == obj && sh->id == id && !sh->islink &&\n"
      "\t\t    !sh->member)",
      "if (sh->obj == obj && sh->id == id && !sh->member)")),
    ("the record of a variable that went with a page given back at once",
     ("\tlivepatch_shadow_gone(m, true);",
      "\tlivepatch_shadow_gone(m, false);")),
    ("a member moved to the chain of its object, not of the place",
     ("\t\t\t    livepatch_shadow_place(sh)) & nt->mask], sh, link);",
      "\t\t\t    sh->obj) & nt->mask], sh, link);")),
    ("a free that looks for members in the first place only",
     ("\tfor (; left != 0; left -= n, p += n * LIVEPATCH_MEMBER_GRAIN) {",
      "\tfor (left = 1; left != 0; left -= n) {")),
    ("a spare handed out with what the last object left in it",
     ("\t\t\tmemset(sh->data, 0, size);\n", "")),
    ("a member taken for a variable of its object",
     ("if (sh->obj == obj && sh->id == id && !sh->islink &&\n"
      "\t\t    !sh->member)",
      "if (sh->obj == obj && sh->id == id && !sh->islink)")),
    ("a variable of an object freed as if it were a member",
     ("if (!sh->member || (uintptr_t)sh->obj < start ||",
      "if (sh->islink || (uintptr_t)sh->obj < start ||")),
    ("memory for a member asked for where none may be",
     ("\tmay = curthread->td_critnest == 0 && !SCHEDULER_STOPPED();",
      "\tmay = !SCHEDULER_STOPPED();")),
    ("the values of a member that another patch still wants",
     ("\t\tif (LIST_EMPTY(&k->owners))\n", "")),
)

def body(mutate=None):
    """The code of the shadow variables, as the harness includes it."""
    with open(MI) as f:
        code = f.read()
    text = (code[code.index("static MALLOC_DEFINE(M_LIVEPATCH_SHADOW,"):
                 code.index("/*\n * A file is unloaded: the destructors")]
            + code[code.index("/*\n * The memory at obj is being given back."):])
    for name, value in SMALL:
        text, n = re.subn(r"^#define\s+%s(?=\s).*$" % name,
                          "#define\t%s\t%s" % (name, value), text,
                          flags=re.M)
        if n != 1:
            raise AssertionError("no #define of %s in %s" % (name, MI))
    if mutate is not None:
        old, new = mutate
        if text.count(old) != 1:
            raise AssertionError("not once in the code: %r" % old)
        text = text.replace(old, new)
    return text


def build(tmp, how, mutate=None, name="shadow"):
    """The harness around the code (changed by mutate)."""
    return fuzzlib.c_build(how, HARNESS, os.path.join(tmp, name),
                           {"shadow-body.c": body(mutate)})


@unittest.skipUnless(fuzzlib.c_compilers(), "needs a C compiler")
class ShadowFuzzTest(fuzzlib.FuzzCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-fuzz-shadow.")
        cls.cc = fuzzlib.c_choose(cls.tmp)
        cls.how = fuzzlib.c_describe(cls.cc)
        cls.exe = build(cls.tmp, cls.cc)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def test_random_operations(self):
        total = collections.Counter()
        most = collections.Counter()

        def generate(rng):
            return rng.getrandbits(62)

        def one(seed):
            status, out = fuzzlib.c_run(self.exe, seed)
            if status != 0 or not out.startswith("ok "):
                raise AssertionError("%s, seed %d: exit status %d\n%s" % (
                    self.how, seed, status, out))
            words = out.split()
            for key, value in zip(words[1::2], words[2::2]):
                total[key] += int(value)
                most[key] = max(most[key], int(value))

        self.campaign("shadow", generate, one, ())
        if fuzzlib.N < 100:
            return
        # What the runs reached: the largest table, tables made smaller
        # and freed, another CPU in the middle of a walk that begins a
        # table, frees on other CPUs that found their variables,
        # allocations that failed, variables put inside other objects
        # and freed with them, records that waited because their
        # variables went with a page, and members: made, freed with a
        # part of the memory, made of a spare, and lost, which is told,
        # and asked for when no patch has them any more.
        self.assertEqual(most["chains"], 1 << 10, total)
        for key in ("nested", "dtors", "readers", "kept", "grew", "shrank",
                    "gone", "walks", "fails", "within", "inside", "late",
                    "made", "went", "part", "lost", "spare", "peek",
                    "told", "nobody"):
            self.assertGreater(total[key], 0, (key, total))

    def test_known_mistakes(self):
        # Copies of the code with one of the mistakes its rules are there
        # for: each must fail within a few hundred runs (they need a
        # hundred at most).
        for i, (what, mutate) in enumerate(KNOWN):
            exe = build(self.tmp, self.cc, mutate, "known%d" % i)
            rng = random.Random("%d/known/%s" % (fuzzlib.SEED, what))
            for _ in range(400):
                status, out = fuzzlib.c_run(exe, rng.getrandbits(62))
                if status != 0:
                    break
            else:
                self.fail("%s: not found in 400 runs (%s)" % (what,
                                                              self.how))


if __name__ == "__main__":
    unittest.main()
