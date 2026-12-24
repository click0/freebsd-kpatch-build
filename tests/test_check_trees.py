"""test_check_trees.py — tools/check-trees.sh against a server made up here (kpatch-build)

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.3.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import http.server
import os
import re
import shutil
import subprocess
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import test_kernel_side as tk  # noqa: E402

SCRIPT = os.path.join(ROOT, "tools", "check-trees.sh")


@unittest.skipUnless(shutil.which("patch") and shutil.which("curl"),
                     "needs patch and curl")
class CheckTreesTest(unittest.TestCase):
    def setUp(self):
        # The tree that the tests of apply.sh make, as the branch 'good'.
        tree = tk.ApplyTest("test_other_writers_of_text")
        tree.setUp()
        self.addCleanup(tree.doCleanups)
        self.tree = tree
        self.asked = asked = []
        self.status = status = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                branch, rel = self.path[1:].split("/sys/", 1)
                asked.append((branch, "sys/" + rel))
                path = os.path.join(tree.tmp, "sys", rel)
                code = status.get((branch, "sys/" + rel), 200)
                body = b"no\n"
                if code == 200 and not os.path.exists(path):
                    code = 404
                if code == 200:
                    with open(path, "rb") as f:
                        body = f.read()
                    if branch == "stable/other":
                        body = body.replace(b"mca_intr(void)",
                                            b"mca_intr(int n)")
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = "http://127.0.0.1:%d" % server.server_port

    def check(self, *branches):
        env = dict(os.environ, KPB_FREEBSD_URL=self.url, no_proxy="*",
                   NO_PROXY="*")
        p = subprocess.run(["sh", SCRIPT] + list(branches), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=60)
        return p.returncode, p.stdout

    def test_good_and_changed(self):
        rc, out = self.check("good", "stable/other")
        self.assertEqual(rc, 10, out)
        self.assertIn("\n- `good`: applies\n", out)
        self.assertRegex(out, r"\n- `stable/other`: .*mca\.c\.diff does not "
                              r"apply to the tree\n")
        rc, out = self.check("good")
        self.assertEqual(rc, 0, out)
        self.assertIn("\n- `good`: applies\n", out)

    def test_it_asks_for_every_file_of_apply(self):
        # Whatever apply.sh changes or needs in the tree is fetched: a
        # tree of these files only takes the changes.
        rc, out = self.check("good")
        self.assertEqual(rc, 0, out)
        asked = [rel for _, rel in self.asked]
        self.assertEqual(sorted(set(asked)), sorted(asked))
        have = []
        for top, _, names in os.walk(self.tree.tmp):
            have += [os.path.relpath(os.path.join(top, n), self.tree.tmp)
                     for n in names]
        self.assertEqual(sorted(asked), sorted(have))

    def test_a_file_that_is_missing_or_not_to_be_had(self):
        # A branch without kinst: fine.  A server that fails is not taken
        # for that.
        rel = "sys/cddl/dev/kinst/amd64/kinst_isa.c"
        self.status["old", rel] = 404
        rc, out = self.check("old")
        self.assertEqual(rc, 0, out)
        self.status["old", rel] = 503
        rc, out = self.check("old")
        self.assertEqual(rc, 2, out)
        self.assertIn("cannot fetch the files of old", out)
        os.rename(os.path.join(self.tree.tmp, "sys"),
                  os.path.join(self.tree.tmp, "sys.gone"))
        rc, out = self.check("none")
        self.assertEqual(rc, 2, out)

    def test_the_default_branches(self):
        rc, out = self.check()
        self.assertEqual(rc, 0, out)
        with open(SCRIPT) as f:
            want = re.search(r'(?m)^BRANCHES="(.*)"$', f.read()).group(1)
        self.assertEqual(re.findall("- `(.*)`: applies", out), want.split())
        self.assertIn("main", want.split())


if __name__ == "__main__":
    unittest.main()
