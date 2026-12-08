"""test_release.py — the release script and what a release needs (kpatch-build)

tools/release-notes.py gives .github/workflows/release.yml the text of a
release and refuses a version that is not ready.  Checks its answers on
small trees, and that this tree is consistent: the version of the code
has a section in CHANGELOG.md, and the workflow uses the script.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "tools", "release-notes.py")
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "release.yml")

sys.path.insert(0, ROOT)
import kpb  # noqa: E402

CHANGELOG = """# Changelog

## 0.3.0 (unreleased)

- Not done yet.

## 0.2.0 (2026-12-08)

- Second thing.
- Third thing.

## 0.1.0 — 2026-12-04

- First thing.
"""


def run(*args):
    p = subprocess.Popen([sys.executable, SCRIPT] + list(args),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         universal_newlines=True)
    out, err = p.communicate()
    return p.returncode, out, err


class ScriptTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="kpb-test.")
        self.addCleanup(shutil.rmtree, self.root, True)
        os.mkdir(os.path.join(self.root, "kpb"))
        self.write("CHANGELOG.md", CHANGELOG)
        self.version("0.2.0")

    def write(self, name, text):
        path = os.path.join(self.root, name)
        if not os.path.isdir(os.path.dirname(path)):
            os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def version(self, v):
        self.write("kpb/__init__.py", '"""x"""\n\n__version__ = "%s"\n' % v)

    def notes(self, version):
        return run(version, "--root", self.root)

    def refused(self, version, word):
        status, out, err = self.notes(version)
        self.assertEqual(status, 1)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertTrue(err.startswith("release-notes: "), err)
        self.assertIn(word, err)

    def test_section_of_the_changelog(self):
        self.assertEqual(self.notes("0.2.0"),
                         (0, "- Second thing.\n- Third thing.\n", ""))

    def test_last_section_and_dash_date(self):
        self.version("0.1.0")
        self.assertEqual(self.notes("0.1.0"), (0, "- First thing.\n", ""))

    def test_text_of_its_own(self):
        self.write("docs/releases/0.2.0.md", "Hello.\n\n- A\n\n")
        self.assertEqual(self.notes("0.2.0"), (0, "Hello.\n\n- A\n", ""))

    def test_text_of_its_own_still_needs_the_changelog(self):
        self.write("docs/releases/0.4.0.md", "Hello.\n")
        self.version("0.4.0")
        self.refused("0.4.0", "no section")

    def test_another_version_than_the_code(self):
        self.refused("0.1.0", "has version 0.2.0")

    def test_unreleased(self):
        self.version("0.3.0")
        self.refused("0.3.0", "unreleased")

    def test_no_date(self):
        self.write("CHANGELOG.md", "## 0.2.0\n\n- Thing.\n")
        self.refused("0.2.0", "no date")

    def test_empty_section(self):
        self.write("CHANGELOG.md",
                   "## 0.2.0 (2026-12-08)\n\n## 0.1.0 (2026-12-04)\n\n- A\n")
        self.refused("0.2.0", "empty")

    def test_empty_text(self):
        self.write("docs/releases/0.2.0.md", "\n")
        self.refused("0.2.0", "empty")

    def test_not_a_version(self):
        for bad in ("v0.2.0", "0.2", "0.2.0; rm -rf /", "", "0.2.0\n"):
            self.refused(bad, "not x.y.z")

    def test_no_changelog(self):
        os.unlink(os.path.join(self.root, "CHANGELOG.md"))
        self.refused("0.2.0", "CHANGELOG.md")

    def test_no_version_in_the_code(self):
        self.write("kpb/__init__.py", "")
        self.refused("0.2.0", "no __version__")

    def test_not_text(self):
        with open(os.path.join(self.root, "CHANGELOG.md"), "wb") as f:
            f.write(b"## 0.2.0 (2026-12-08)\n\n\xff\xfe\n")
        self.refused("0.2.0", "CHANGELOG.md")


class TreeTest(unittest.TestCase):
    def test_this_version_has_a_section(self):
        """Dated, or still open: either way the code's version is the
        newest one of the changelog."""
        with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
            first = re.search(r"(?m)^## +(\d+\.\d+\.\d+)\b", f.read())
        self.assertEqual(first.group(1), kpb.__version__)

    def test_text_of_this_release(self):
        """A release with a text of its own: the script prints that text,
        which names the author of the kernel work and labels kernel/."""
        own = os.path.join(ROOT, "docs", "releases",
                           kpb.__version__ + ".md")
        if not os.path.exists(own):
            self.skipTest("no docs/releases/%s.md" % kpb.__version__)
        status, out, err = run(kpb.__version__)
        if status:
            self.assertIn("unreleased", err)
            return
        with open(own, encoding="utf-8") as f:
            self.assertEqual(out.strip(), f.read().strip())
        self.assertIn("Federico Angelilli", out)
        self.assertIn("experimental reference implementation", out)
        self.assertNotRegex(out, r"\]\((?!https://)")    # no relative link

    def test_workflow(self):
        with open(WORKFLOW, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("tools/release-notes.py", text)
        self.assertIn("unittest discover -s tests", text)
        self.assertIn("contents: write", text)
        # What the person typed reaches the shell as a variable only.
        for line in text.splitlines():
            if "${{ inputs." in line:
                self.assertRegex(line, r"^\s+[A-Z]+: \$\{\{ inputs\.\w+ \}\}$")
        for field in ("Author: Vladyslav V. Prodan",
                      "Contact: github.com/click0", "Version: ",
                      "Idea: Federico Angelilli"):
            self.assertIn(field, text)


if __name__ == "__main__":
    unittest.main()
