"""test_b10_workaround.py — tools/b10-workaround.sh (kpatch-build)

The workaround for the boot panic B10 of the upstream branch
(docs/ANALYSIS.md) moves the kthread_add() call of kpatch_init() into a
SYSINIT of its own.  Checked on a synthetic file written here, and on the
upstream kern_kpatch.c at the pinned commit when the branch is reachable
(tests/fetch_upstream.sh).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOOL = os.path.join(ROOT, "tools", "b10-workaround.sh")

# Same shape as the problem, written for this test.
SYNTH = """\
static int counter;

static void
kpatch_init(void *arg __unused)
{
	counter = 1;
	kthread_add(walker, NULL, NULL, &td, 0, 0, "[w]");
}

SYSINIT(kpatch, SI_SUB_KLD, SI_ORDER_ANY, kpatch_init, NULL);
"""


def run(*args, **kw):
    return subprocess.run(["sh", TOOL] + list(args),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True, **kw)


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk"),
                     "needs sh and awk")
class B10WorkaroundTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-b10.")
        self.kern = os.path.join(self.tmp, "sys", "kern")
        os.makedirs(self.kern)
        self.file = os.path.join(self.kern, "kern_kpatch.c")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, text):
        with open(self.file, "w") as f:
            f.write(text)

    def read(self):
        with open(self.file) as f:
            return f.read()

    def test_apply_moves_the_call(self):
        self.write(SYNTH)
        self.assertEqual(run("check", self.file).returncode, 0)
        p = run("apply", self.tmp)
        self.assertEqual(p.returncode, 0, p.stdout)
        out = self.read()
        init = out[out.index("kpatch_init(void"):out.index("\n}\n")]
        self.assertNotIn("kthread_add", init)
        tail = out[out.index("SYSINIT(kpatch,"):]
        self.assertIn('{\n\tkthread_add(walker, NULL, NULL, &td, 0, 0, '
                      '"[w]");\n}\n', tail)
        self.assertIn("SYSINIT(kpatch_b10_td, SI_SUB_KTHREAD_INIT, "
                      "SI_ORDER_ANY, kpatch_b10_td, NULL);", tail)
        self.assertEqual(out.count("\tkthread_add("), 1)
        # Done: check says absent, a second apply changes nothing.
        self.assertEqual(run("check", self.file).returncode, 1)
        p = run("apply", self.tmp)
        self.assertEqual(p.returncode, 0)
        self.assertIn("already applied", p.stdout)
        self.assertEqual(self.read(), out)

    def test_fixed_upstream_is_left_alone(self):
        fixed = SYNTH.replace("SI_SUB_KLD", "SI_SUB_KTHREAD_INIT")
        self.write(fixed)
        self.assertEqual(run("check", self.file).returncode, 1)
        p = run("apply", self.tmp)
        self.assertEqual(p.returncode, 0)
        self.assertIn("not present", p.stdout)
        self.assertEqual(self.read(), fixed)

    def test_unexpected_shape_is_refused(self):
        odd = SYNTH.replace('0, 0, "[w]");', '0, 0,\n\t    "[w]");')
        self.write(odd)
        self.assertEqual(run("check", self.file).returncode, 0)
        p = run("apply", self.tmp)
        self.assertEqual(p.returncode, 2)
        self.assertIn("expected shape", p.stdout)
        self.assertEqual(self.read(), odd)

    def test_header(self):
        with open(TOOL) as f:
            head = f.read(1500)
        for field in ("b10-workaround.sh — ", "(kpatch-build)",
                      "Author: Vladyslav V. Prodan",
                      "Contact: github.com/click0", "Version: ",
                      "Idea: Federico Angelilli"):
            self.assertIn(field, head)

    def test_check_reads_stdin(self):
        p = run("check", "-", input=SYNTH)
        self.assertEqual(p.returncode, 0)

    def test_upstream_file_at_pinned_commit(self):
        p = subprocess.run(["sh", os.path.join(HERE, "fetch_upstream.sh")],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        if p.returncode != 0:
            self.skipTest("upstream not reachable: %s" % p.stdout)
        up = os.path.join(HERE, ".upstream", "repo", "sys", "kern",
                          "kern_kpatch.c")
        # B10 is present at the pinned commit (docs/upstream.lock).
        self.assertEqual(run("check", up).returncode, 0)
        shutil.copy(up, self.file)
        p = run("apply", self.tmp)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(run("check", self.file).returncode, 1)
        self.assertIn("\nkpatch_b10_td(void *dummy __unused)\n", self.read())


if __name__ == "__main__":
    unittest.main()
