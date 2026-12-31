"""test_fuzz_publish.py — damaged snapshot manifests and patch lists (kpatch-build)

The manifest of a snapshot (kpb/snapshot.py) is read from a directory
somebody unpacked, and the index of patches (kpb/index.py) from
wherever it was published: random changes to good ones must end in
SnapshotError or IndexFileError, and what is accepted must be usable
(check(), select(), verify()) without another kind of failure.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import copy
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
from kpb import index, snapshot, toolchain  # noqa: E402

JUNK = (None, True, False, 0, -1, 1 << 70, 1.5, "", "x", "../x", "/x",
        "a b", "\0", "0" * 64, "zz", [], {}, [[]], {"a": {}}, ["x"],
        "\ud800", "a/../b", "format")


def damage(doc, rng):
    """A copy of a JSON document with a few values, keys or pieces
    changed."""
    doc = copy.deepcopy(doc)
    for _ in range(rng.randrange(1, 4)):
        # A random container of the document.
        node, steps = doc, 0
        while isinstance(node, (dict, list)) and node and \
                rng.randrange(3) and steps < 6:
            key = rng.choice(sorted(node) if isinstance(node, dict)
                             else range(len(node)))
            if not isinstance(node[key], (dict, list)):
                break
            node, steps = node[key], steps + 1
        how = rng.randrange(4)
        if isinstance(node, dict):
            keys = sorted(node)
            if how == 0 and keys:
                del node[rng.choice(keys)]
            elif how == 1:
                junk = rng.choice([j for j in JUNK if isinstance(j, str)])
                node[junk] = rng.choice(JUNK)
            elif keys:
                node[rng.choice(keys)] = rng.choice(JUNK)
        elif isinstance(node, list):
            if how == 0 and node:
                del node[rng.randrange(len(node))]
            elif how == 1 and node:
                node.append(copy.deepcopy(rng.choice(node)))
            elif node:
                node[rng.randrange(len(node))] = rng.choice(JUNK)
            else:
                node.append(rng.choice(JUNK))
    return doc


def text_of(doc, rng):
    """The document as bytes, sometimes cut or with bytes changed."""
    try:
        data = json.dumps(doc).encode("utf-8", "surrogatepass")
    except (TypeError, ValueError):
        data = b"{"
    how = rng.randrange(8)
    if how == 0 and data:
        data = data[:rng.randrange(len(data))]
    elif how == 1 and data:
        data = bytearray(data)
        for _ in range(rng.randrange(1, 4)):
            data[rng.randrange(len(data))] = rng.randrange(256)
        data = bytes(data)
    return data


class PublishFuzzTest(fuzzlib.FuzzCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_snapshot_manifest(self):
        src = os.path.join(self.tmp, "src")
        obj = os.path.join(self.tmp, "obj")
        os.makedirs(os.path.join(src, "sys"))
        os.mkdir(obj)
        with open(os.path.join(src, "sys", "a.c"), "w") as fh:
            fh.write("int a;\n")
        good = {"format": 1, "tool": "kpatch-build", "objdir": obj,
                "srcdir": src, "build_id": "ab" * 20, "revision": None,
                "modules": True,
                "links": {"machine": os.path.join(src, "sys")},
                "sources": {"sys/a.c": snapshot.sha256(
                    os.path.join(src, "sys", "a.c")),
                            "sys/b.c": "0" * 64}}
        os.symlink(os.path.join(src, "sys"), os.path.join(obj, "machine"))
        path = os.path.join(obj, snapshot.MANIFEST)

        # The manifest of a kernel built without meta mode, too.
        made = dict(good, format=2, commands="make")
        # One with the compiler of the build.
        cc = os.path.join(obj, toolchain.DIR, "bin", "cc")
        os.makedirs(os.path.dirname(cc))
        with open(cc, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(cc, 0o755)
        with_cc = dict(good, compiler={
            "command": "cc", "run": "bin/cc",
            "files": {"bin/cc": snapshot.sha256(cc)}})

        def generate(rng):
            return text_of(damage(rng.choice((good, made, with_cc)), rng),
                           rng)

        def run(data):
            with open(path, "wb") as fh:
                fh.write(data)
            man = snapshot.load(obj)
            self.assertIsInstance(man["sources"], dict)
            self.assertEqual(man["commands"],
                             snapshot.COMMANDS[man["format"]])
            own = snapshot.own_compiler(man, obj)
            if own is not None:
                self.assertEqual(own[1], cc)
            snapshot.check(man, src, obj, "ab" * 20)
        self.campaign("snapshot manifest", generate, run,
                      (snapshot.SnapshotError,))

    def test_index(self):
        entry = {"file": "fix.ko", "size": 3, "sha256": "0" * 64,
                 "build_id": "ab" * 20, "url": "https://example.org/fix.ko",
                 "sets": [{"name": "fix", "functions": 1,
                           "cumulative": True, "replaces": ["old"],
                           "per_thread": False}],
                 "modules": [{"name": "m.ko", "functions": 2,
                              "id": "0000beef"}]}
        good = {"format": 1, "issued": 1797768000, "patches": [
            entry, dict(entry, file="other.ko", build_id="cd" * 20)]}
        path = os.path.join(self.tmp, "index.json")
        with open(os.path.join(self.tmp, "fix.ko"), "w") as fh:
            fh.write("abc")

        def generate(rng):
            return text_of(damage(good, rng), rng)

        def run(data):
            with open(path, "wb") as fh:
                fh.write(data)
            entries = index.read(path)
            for bid in ("ab" * 20, "00"):
                for e in index.select(entries, bid):
                    self.assertEqual(e["build_id"], bid)
            for line in index.verify(entries, self.tmp):
                self.assertIsInstance(line, str)
            # What was read can be written and read again.
            again = index.write(path + ".2", entries)
            self.assertEqual(index.read(path + ".2"), again)
        ok = self.campaign("index of patches", generate, run,
                           (index.IndexFileError,))
        self.assertGreater(ok, 0)
