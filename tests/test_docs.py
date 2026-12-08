"""test_docs.py — the illustrated overview in its three forms (kpatch-build)

docs/HOW-IT-WORKS.md, docs/HOW-IT-WORKS.uk.md and docs/how-it-works.html
tell the same thing: English and Ukrainian with Mermaid diagrams, and a
web page with both languages.  Checks that they keep the same shape
(sections, diagrams, a translation for every piece of the page), that
their local links lead to files, and that the page is one file that
loads nothing from the network.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import re
import unittest
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(os.path.dirname(HERE), "docs")
EN = os.path.join(DOCS, "HOW-IT-WORKS.md")
UK = os.path.join(DOCS, "HOW-IT-WORKS.uk.md")
PAGE = os.path.join(DOCS, "how-it-works.html")

VOID = {"meta", "br", "input", "rect", "path", "link", "img", "hr"}


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def sections(text):
    """The numbers of the "## N. title" headings."""
    return re.findall(r"(?m)^## (\d+)\. ", text)


def diagrams(text):
    """The kind of each Mermaid block, in order."""
    return re.findall(r"(?m)^```mermaid\n\s*(\S+)", text)


def local_links(text):
    """Targets of Markdown links that are files of the repository."""
    out = []
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if not re.match(r"[a-z]+://|#", target):
            out.append(target.split("#")[0])
    return out


class Page(HTMLParser):
    """Collects what the checks need; fails on tags that do not nest."""

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.stack = []
        self.errors = []
        self.langs = []         # (tag, lang, the parent's place)
        self.h2 = []
        self.attrs = []         # (tag, name, value)
        self.hrefs = []
        self.ids = set()
        self.kids = [0]

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        for k, v in attrs:
            self.attrs.append((tag, k, v))
        if "id" in d:
            self.ids.add(d["id"])
        if tag == "a" and d.get("href"):
            self.hrefs.append(d["href"])
        if tag == "h2":
            self.h2.append(d.get("id"))
        if d.get("lang") in ("en", "uk") and tag != "html":
            self.langs.append((tag, d["lang"], tuple(self.kids[:-1])))
        self.kids[-1] += 1
        if tag not in VOID:
            self.stack.append(tag)
            self.kids.append(0)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append("</%s> at line %d closes %s" % (
                tag, self.getpos()[0], self.stack[-1:] or "nothing"))
            return
        self.stack.pop()
        self.kids.pop()


class MarkdownTest(unittest.TestCase):
    def test_same_sections(self):
        en, uk = sections(read(EN)), sections(read(UK))
        self.assertEqual(en, uk)
        self.assertEqual(en, [str(i) for i in range(1, len(en) + 1)])
        self.assertGreater(len(en), 5)

    def test_same_diagrams(self):
        en, uk = diagrams(read(EN)), diagrams(read(UK))
        self.assertEqual(en, uk)
        self.assertGreater(len(en), 5)

    def test_blocks_are_closed(self):
        for path in (EN, UK):
            fences = re.findall(r"(?m)^```", read(path))
            self.assertEqual(len(fences) % 2, 0, path)

    def test_links(self):
        for path in (EN, UK):
            links = local_links(read(path))
            for target in links:
                self.assertTrue(
                    os.path.exists(os.path.join(DOCS, target)),
                    "%s: %s" % (os.path.basename(path), target))
            self.assertIn("how-it-works.html", links)
        self.assertIn("HOW-IT-WORKS.uk.md", local_links(read(EN)))
        self.assertIn("HOW-IT-WORKS.md", local_links(read(UK)))

    def test_credit(self):
        for path in (EN, UK):
            self.assertIn("Federico Angelilli", read(path), path)


class PageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = read(PAGE)
        cls.page = Page()
        cls.page.feed(cls.text)
        cls.page.close()

    def test_well_formed(self):
        self.assertTrue(self.text.startswith("<!DOCTYPE html>"))
        self.assertEqual(self.page.errors, [])
        self.assertEqual(self.page.stack, [])

    def test_header(self):
        head = self.text[:self.text.index("<html")]
        for field in ("how-it-works.html", "(kpatch-build)",
                      "Author: Vladyslav V. Prodan",
                      "Contact: github.com/click0", "Version: ",
                      "Idea: Federico Angelilli"):
            self.assertIn(field, head)

    def test_same_sections_as_the_text(self):
        n = len(sections(read(EN)))
        self.assertEqual(self.page.h2,
                         ["s%d" % i for i in range(1, n + 1)])

    def test_every_piece_in_both_languages(self):
        """Under one parent, the English pieces and the Ukrainian ones
        come in pairs of the same element."""
        by_parent = {}
        for tag, lang, parent in self.page.langs:
            by_parent.setdefault(parent, {"en": [], "uk": []})[lang].append(tag)
        self.assertGreater(len(by_parent), 50)
        for parent, d in by_parent.items():
            self.assertEqual(d["en"], d["uk"], parent)

    def test_loads_nothing(self):
        """One file: no stylesheet, script, image or font from elsewhere."""
        for tag, name, value in self.page.attrs:
            self.assertNotIn(tag, ("link", "img", "iframe", "object",
                                   "embed", "audio", "video", "source"))
            self.assertNotEqual(name, "src", tag)
            if name == "href" and tag != "a":
                self.fail("<%s href=%s>" % (tag, value))
        self.assertNotIn("@import", self.text)
        self.assertNotIn("@font-face", self.text)
        for url in re.findall(r"url\(([^)]*)\)", self.text):
            self.assertTrue(url.startswith("#"), url)
        for word in ("fetch(", "XMLHttpRequest", "WebSocket", "import("):
            self.assertNotIn(word, self.text)

    def test_links(self):
        for href in self.page.hrefs:
            if href.startswith("#"):
                self.assertIn(href[1:], self.page.ids, href)
            elif not re.match(r"https://", href):
                self.assertTrue(os.path.exists(os.path.join(DOCS, href)),
                                href)
        for name in ("HOW-IT-WORKS.md", "HOW-IT-WORKS.uk.md", "DESIGN.md"):
            self.assertIn(name, self.page.hrefs)

    def test_no_contact_details(self):
        """The repository is public: no e-mail address, no phone number."""
        self.assertIsNone(re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", self.text))
        self.assertIsNone(re.search(r"\+\d[\d ()-]{8,}", self.text))


if __name__ == "__main__":
    unittest.main()
