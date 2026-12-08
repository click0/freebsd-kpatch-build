#!/usr/bin/env python3
"""release-notes.py — check a version and print the text of its release (kpatch-build)

    release-notes.py VERSION [--root DIR]

For .github/workflows/release.yml.  VERSION (x.y.z) must be the version
in kpb/__init__.py and have a dated section in CHANGELOG.md
("## x.y.z (YYYY-MM-DD)"); a section still marked unreleased is refused.
Prints docs/releases/VERSION.md when the release has a text of its own,
else that section of the changelog.

Exit status: 0 and the text on stdout, or 1 and one line on stderr.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import argparse
import os
import re
import sys

HEADING = re.compile(r"(?m)^## +(\d+\.\d+\.\d+)\b([^\n]*)\n")


class ReleaseError(Exception):
    pass


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise ReleaseError("%s: %s" % (path, e))


def code_version(root):
    """The version in kpb/__init__.py."""
    path = os.path.join(root, "kpb", "__init__.py")
    m = re.search(r'(?m)^__version__ = "([^"\n]+)"', read(path))
    if not m:
        raise ReleaseError("%s: no __version__" % path)
    return m.group(1)


def changelog_section(root, version):
    """The body of the section of VERSION in CHANGELOG.md."""
    path = os.path.join(root, "CHANGELOG.md")
    text = read(path)
    heads = list(HEADING.finditer(text))
    for i, m in enumerate(heads):
        if m.group(1) != version:
            continue
        rest = m.group(2)
        if "unreleased" in rest.lower():
            raise ReleaseError("%s: %s is still marked unreleased"
                               % (path, version))
        if not re.search(r"\d{4}-\d{2}-\d{2}", rest):
            raise ReleaseError("%s: the section of %s has no date"
                               % (path, version))
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        body = text[m.end():end].strip()
        if not body:
            raise ReleaseError("%s: the section of %s is empty"
                               % (path, version))
        return body + "\n"
    raise ReleaseError("%s: no section for %s" % (path, version))


def notes(root, version):
    if not re.match(r"\d+\.\d+\.\d+\Z", version):
        raise ReleaseError("version %r is not x.y.z" % version)
    have = code_version(root)
    if have != version:
        raise ReleaseError("kpb/__init__.py has version %s, not %s"
                           % (have, version))
    section = changelog_section(root, version)
    own = os.path.join(root, "docs", "releases", version + ".md")
    if os.path.exists(own):
        text = read(own).strip()
        if not text:
            raise ReleaseError("%s is empty" % own)
        return text + "\n"
    return section


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="check a version and print the text of its release")
    ap.add_argument("version", metavar="VERSION")
    ap.add_argument("--root", metavar="DIR",
                    default=os.path.dirname(os.path.dirname(
                        os.path.abspath(__file__))),
                    help="the repository (default: the one of this script)")
    args = ap.parse_args(argv)
    try:
        text = notes(args.root, args.version)
    except ReleaseError as e:
        sys.stderr.write("release-notes: %s\n" % e)
        return 1
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
