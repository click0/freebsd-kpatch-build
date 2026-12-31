"""test_fuzz_layout.py — structures as the debug information says (kpatch-build)

Two targets for kpb/dwarf.py and kpb/layout.py.  Random structures, whose
layout the compiler also writes as plain numbers (offsetof, sizeof): what
is read of the debug information is the same.  And objects with damaged
debug information, which must end in an error of the tool, soon.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
from kpb import dwarf, elf, layout  # noqa: E402

COMPILERS = [cc for cc in (os.environ.get("CC", "clang"), "gcc")
             if shutil.which(cc)]
SCALARS = ("char", "short", "int", "unsigned long", "void *", "_Bool",
           "enum colour", "word_t", "int (*%s)(struct s0 *, long)",
           "volatile int", "const char *")
FLAGS = (["-gdwarf-2"], ["-gdwarf-3"], ["-gdwarf-4"], ["-gdwarf-5"],
         ["-gdwarf-5", "-gz"])
HEAD = """
typedef unsigned int word_t;
enum colour { RED, GREEN };
"""


class Maker:
    """The text of random structures: s0, s1, ..., and the paths of the
    members that have an address."""

    def __init__(self, rng):
        self.rng = rng
        self.n = 0

    def member(self, known, depth, prefix, paths, indent, last):
        """The lines of one member; its path goes to paths."""
        rng = self.rng
        self.n += 1
        name = "m%d" % self.n
        how = rng.randrange(12)
        if how < 2 and depth < 3:           # a structure without a tag
            kind = rng.choice(("struct", "union"))
            named = rng.random() < 0.5
            inner = prefix + (name + "." if named else "")
            body = []
            for _ in range(rng.randrange(1, 4)):
                body += self.member(known, depth + 1, inner, paths,
                                    indent + "\t", False)
            return ["%s%s {" % (indent, kind)] + body + [
                "%s}%s;" % (indent, " " + name if named else "")]
        if how == 2:
            return ["%sunsigned int %s:%d;" % (indent, name,
                                               rng.randrange(1, 32))]
        if how == 3 and known:
            text = "struct %s %s" % (rng.choice(known), name)
        else:
            t = rng.choice(SCALARS)
            text = t % name if "%s" in t else "%s %s" % (t, name)
        if how == 4 and "(" not in text:
            text += "".join("[%d]" % rng.randrange(1, 5)
                            for _ in range(rng.randrange(1, 3)))
        elif last and rng.random() < 0.3 and "(" not in text:
            text += "[]"
            paths.append((prefix + name, False))
            return ["%s%s;" % (indent, text)]
        paths.append((prefix + name, True))
        return ["%s%s;" % (indent, text)]

    def source(self, count):
        """(text, [(structure, [(path, has a size)])])."""
        known, all_paths, text = [], [], [HEAD]
        for i in range(count):
            paths = []
            body = []
            many = self.rng.randrange(1, 9)
            for k in range(many):
                body += self.member(known, 0, "", paths, "\t",
                                    k == many - 1 and k > 0)
            name = "s%d" % i
            text += ["struct %s {" % name] + body + [
                "}%s;" % self.rng.choice(("", "", " __attribute__((packed))",
                                          " __attribute__((aligned(32)))"))]
            text.append("struct %s *use_%s(struct %s *p) { return (p + 1); }"
                        % (name, name, name))
            if not body[-1].endswith("[];"):
                known.append(name)
            all_paths.append((name, paths))
        for name, paths in all_paths:
            nums = ["sizeof(struct %s)" % name]
            for path, sized in paths:
                nums.append("__builtin_offsetof(struct %s, %s)" %
                            (name, path))
                nums.append("sizeof(((struct %s *)0)->%s)" % (name, path)
                            if sized else "0")
            text.append("const unsigned long n_%s[] = { %s };" %
                        (name, ", ".join(nums)))
        return "\n".join(text) + "\n", all_paths


@unittest.skipUnless(COMPILERS, "needs a compiler")
class LayoutFuzzTest(fuzzlib.FuzzCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def compile(self, cc, flags, text):
        src = os.path.join(self.tmp, "a.c")
        with open(src, "w") as fh:
            fh.write(text)
        subprocess.check_call([cc, "-O1", "-w", "-ffreestanding",
                               "-fdata-sections", "-c", "-o",
                               src[:-2] + ".o"] + flags + [src])
        return src[:-2] + ".o"

    def test_random_structures(self):
        def generate(rng):
            text, paths = Maker(rng).source(12)
            return rng.choice(COMPILERS), rng.sample(FLAGS, 2), text, paths

        def run(item):
            cc, (flags, other), text, paths = item
            path = self.compile(cc, flags, text)
            types = layout.Types(path)
            obj = elf.ElfFile(path)
            nums = {s.name: s for s in obj.symbols if s.name[:2] == "n_"}
            for name, members in paths:
                entry = types.dw.entries[types.by_name["struct " + name][0]]
                sym = nums["n_" + name]
                sec = obj.sec(sym.shndx)
                want = list(struct.unpack_from("<%dQ" % (sym.size // 8),
                                               sec.data, sym.value))
                got = types.layouts("struct " + name)
                self.assertEqual(len(got), 1)
                got = got[0]
                self.assertEqual(got.size, want.pop(0), name)
                have = {m.name: m for m in got.members}
                for p, sized in members:
                    off, size = want.pop(0), want.pop(0)
                    self.assertEqual(have[p].off, off * 8, (name, p))
                    if sized:
                        self.assertEqual(have[p].size, size * 8, (name, p))
                        # The innermost one there: itself, one of a union
                        # with it, or one of the structure it is.
                        at = types.member_at(entry, off + size - 1)
                        self.assertIsNotNone(at, (name, p))
                        if at[0] == "struct " + name:
                            self.assertIn(at[1], [
                                m.name.split(".")[-1] for m in got.members
                                if m.size is not None and m.off <=
                                (off + size) * 8 - 8 < m.off + m.size + 7])
            # Bit-fields have no address to compare with, and every version
            # of DWARF says where they are in its own way.
            again = layout.Types(self.compile(cc, other, text))
            for name, _members in paths:
                a, b = (t.layouts("struct " + name)[0]
                        for t in (types, again))
                self.assertEqual([(m.name, m.off, m.size) for m in a.members],
                                 [(m.name, m.off, m.size) for m in b.members])
            self.assertEqual(layout.compare(types, again), {})
        self.campaign("random structures", generate, run, (),
                      n=max(10, fuzzlib.N // 15))

    def test_random_enumerations(self):
        """The number of every constant is what the compiler puts into a
        table of them."""
        def generate(rng):
            text, want = [], []
            for e in range(6):
                items = []
                # With a number below nothing none is above INT64_MAX.
                low = rng.choice((0, 0, -5, -(1 << 31), -(1 << 40)))
                high = rng.choice((9, 300, 70000, 1 << 32,
                                   (1 << 63) + 5 if low == 0 else 1 << 50))
                n, given = -1, set()
                for i in range(rng.randrange(1, 12)):
                    n += 1
                    init = ""
                    if n in given or rng.random() < 0.3:
                        n = rng.randrange(low, high)
                        init = " = %d%s" % (n, "ULL" if n >= 1 << 63 else "")
                    given.add(n)
                    items.append(("E%d_%d" % (e, i), init, n))
                # A variable of each: neither compiler writes of what
                # nothing uses.
                tag, tail = rng.choice((
                    ("tag%d " % e, " v%d" % e), ("", " v%d" % e),
                    ("", " type%d; type%d v%d" % (e, e, e))))
                text.append("%senum %s{ %s }%s;" % (
                    "typedef " if "type" in tail else "", tag, ", ".join(
                        c + init for c, init, _n in items), tail))
                text.append("const unsigned long long t%d[] = { %s };" % (
                    e, ", ".join("(unsigned long long)%s" % c
                                 for c, _i, _n in items)))
                want.append(("enum " + tag.strip() if tag else
                             "type%d" % e if "type" in tail else None,
                             {c: n for c, _i, n in items}))
            return rng.choice(COMPILERS), rng.choice(FLAGS), \
                "\n".join(text) + "\n", want

        def run(item):
            cc, flags, text, want = item
            types = layout.Types(self.compile(cc, flags, text))
            got = [(name, {c: n % (1 << 64) for c, n in constants.items()})
                   for name, constants in types.enums()]
            for name, constants in want:
                self.assertIn((name, {c: n % (1 << 64)
                                      for c, n in constants.items()}), got)
        self.campaign("random enumerations", generate, run, (),
                      n=max(10, fuzzlib.N // 15))

    def test_damaged_debug_information(self):
        """Every reader ends in one of the tool's errors, and none runs
        on: types can name each other in a circle."""
        text = Maker(random.Random(fuzzlib.SEED)).source(8)[0]
        seeds = []
        for cc in COMPILERS:
            for flags in FLAGS:
                path = self.compile(cc, flags, text)
                with open(path, "rb") as fh:
                    data = fh.read()
                spans, forms = [], []
                for s in elf.ElfFile(path).sections:
                    if s.name in (".debug_info", ".debug_abbrev",
                                  ".debug_str_offsets"):
                        # Seldom elsewhere, most often in the entries.
                        spans += [(s.offset, s.size, 4)] * (
                            4 if s.name == ".debug_info" else 2)
                    elif s.name.startswith((".debug_str", ".rela.debug_")):
                        spans.append((s.offset, s.size, 8))
                    if s.name == ".debug_abbrev":
                        forms = [(s.offset, s.size, 4)]
                good = os.path.join(self.tmp, "good%d.o" % len(seeds))
                shutil.copy(path, good)
                seeds.append((data, spans + forms, layout.Types(good)))
        path = os.path.join(self.tmp, "bad.o")

        def generate(rng):
            data, spans, good = rng.choice(seeds)
            bad = bytearray(data)
            if rng.random() < 0.2:
                # An attribute in another form of the same length: a size
                # that is a string, a name that is a number.
                off, size, _ent = spans[-1]             # .debug_abbrev
                same = rng.choice((b"\x0e\x06\x13\x17\x1f", b"\x0b\x0c\x25"))
                at = [i for i in range(off, off + size) if bad[i] in same]
                for i in rng.sample(at, min(len(at), 3)):
                    bad[i] = rng.choice(same)
                return bytes(bad), good
            for _ in range(rng.choice((1, 1, 2, 4, 12))):
                off, size, _ent = rng.choice(spans)
                pos = off + rng.randrange(size)
                width = rng.choice((1, 1, 2, 4))
                v = rng.choice(fuzzlib.BOUNDARY) if rng.random() < 0.4 \
                    else rng.getrandbits(32)
                if rng.random() < 0.4:      # another entry, unit, string
                    v = int.from_bytes(bad[pos:pos + width], "little") + \
                        rng.randrange(-64, 64)
                v &= (1 << 8 * width) - 1
                bad[pos:pos + width] = v.to_bytes(width, "little")
            if rng.random() < 0.2:
                bad = fuzzlib.mutate(bytes(bad), spans, rng)
            return bytes(bad), good

        def run(item):
            data, good = item
            with open(path, "wb") as fh:
                fh.write(data)
            types = layout.Types(path, True)
            for name in types.by_name:
                types.layouts(name)
            for entries in types.variables().values():
                for entry in entries:
                    types.linked(entry)
            for entry in list(types.dw.entries.values()):
                if entry.tag in dwarf.KINDS or entry.tag == dwarf.TAG_ARRAY:
                    for off in (0, 8, 100):
                        types.member_at(entry, off)
            for a, b in (good, types), (types, good):
                for _name, moved in layout.renumbered(a, b).items():
                    self.assertTrue(moved)
            for found in (layout.compare(good, types),
                          layout.compare(types, good)):
                for _name, (_o, _n, what) in found.items():
                    self.assertTrue(what)
        self.campaign("damaged debug information", generate, run,
                      (dwarf.DwarfError, elf.ElfError))


if __name__ == "__main__":
    unittest.main()
