"""test_fuzz_elfwriter.py — random objects through ElfWriter and back (kpatch-build)

Random relocatable objects survive a write/read round trip.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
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
from kpb import elf  # noqa: E402


class ElfWriterFuzzTest(fuzzlib.FuzzCase):
    """Random objects written by ElfWriter read back the same."""

    def test_round_trip(self):
        tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "w.o")

        def generate(rng):
            secs = []
            for i in range(rng.randrange(1, 6)):
                nobits = rng.random() < 0.2
                size = rng.randrange(0, 200)
                secs.append({
                    "name": ".s%d%s" % (i, rng.choice(("", ".text", ".x"))),
                    "type": elf.SHT_NOBITS if nobits else elf.SHT_PROGBITS,
                    "flags": rng.choice((elf.SHF_ALLOC,
                                         elf.SHF_ALLOC | elf.SHF_EXECINSTR,
                                         elf.SHF_ALLOC | elf.SHF_WRITE)),
                    "data": b"" if nobits else bytes(
                        rng.randrange(256) for _ in range(size)),
                    "size": size, "align": rng.choice((1, 4, 8, 16, 64)),
                })
            syms = []
            for i in range(rng.randrange(0, 12)):
                syms.append({
                    "name": "sym%d" % i,
                    "value": rng.randrange(0, 200),
                    "size": rng.randrange(0, 64),
                    "bind": rng.choice((elf.STB_LOCAL, elf.STB_GLOBAL,
                                        elf.STB_WEAK)),
                    "type": rng.choice((elf.STT_NOTYPE, elf.STT_OBJECT,
                                        elf.STT_FUNC)),
                    "sec": rng.choice([None] + list(range(len(secs)))),
                })
            relas = []
            if syms:
                for _ in range(rng.randrange(0, 16)):
                    relas.append((rng.randrange(len(secs)),
                                  rng.randrange(0, 200),
                                  rng.randrange(len(syms)),
                                  rng.choice((elf.R_X86_64_64,
                                              elf.R_X86_64_PC32,
                                              elf.R_X86_64_32S)),
                                  rng.randrange(-2 ** 40, 2 ** 40)))
            return secs, syms, relas

        def run(item):
            secs, syms, relas = item
            w = elf.ElfWriter()
            wsecs = [w.add_section(s["name"], s["type"], s["flags"],
                                   s["data"], s["align"],
                                   size=s["size"]) for s in secs]
            wsyms = [w.add_symbol(s["name"], s["value"], s["size"],
                                  s["bind"], s["type"],
                                  section=None if s["sec"] is None
                                  else wsecs[s["sec"]]) for s in syms]
            for sec, off, sym, rtype, addend in relas:
                w.add_rela(wsecs[sec], off, wsyms[sym], rtype, addend)
            w.write(path)
            e = elf.ElfFile(path)
            try:
                self.assertEqual(e.e_type, elf.ET_REL)
                for s in secs:
                    r = e.section(s["name"])
                    self.assertEqual((r.type, r.flags, r.size,
                                      r.addralign),
                                     (s["type"], s["flags"], s["size"],
                                      s["align"]))
                    self.assertEqual(bytes(r.data), s["data"])
                    if r.type != elf.SHT_NOBITS:
                        self.assertEqual(r.offset % s["align"], 0)
                got = {s.name: s for s in e.symbols if s.name}
                for s in syms:
                    g = got[s["name"]]
                    want_sec = (elf.SHN_UNDEF if s["sec"] is None else
                                e.section(secs[s["sec"]]["name"]).index)
                    self.assertEqual((g.value, g.size, g.bind, g.type,
                                      g.shndx),
                                     (s["value"], s["size"], s["bind"],
                                      s["type"], want_sec))
                # Locals come first, as the symbol table's sh_info says.
                binds = [s.bind == elf.STB_LOCAL for s in e.symbols]
                self.assertEqual(binds, sorted(binds, reverse=True))
                self.assertEqual(e.symtab.info, sum(binds))
                want = sorted((e.section(secs[sec]["name"]).index, off,
                               syms[sym]["name"], rtype, addend)
                              for sec, off, sym, rtype, addend in relas)
                have = sorted((idx, r.offset, e.symbols[r.sym].name, r.type,
                               r.addend)
                              for idx, lst in e.relas.items() for r in lst)
                self.assertEqual(have, want)
            finally:
                e.close()
        self.campaign("writer", generate, run, ())


if __name__ == "__main__":
    unittest.main()
