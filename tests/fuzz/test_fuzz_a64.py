"""test_fuzz_a64.py — damaged objects and patch modules of arm64 (kpatch-build)

The object, the kernel and the patch module of tests/test_arm64.py are
mutated like those of test_fuzz_elf.py: an arm64 module is a linked file
(.dynsym, relocations by address), which PatchModule and finalize read
in another way, and extract rewrites instructions there.  Each must end
in one of the tool's own errors.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import shutil
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
import test_arm64 as ta  # noqa: E402
from kpb import a64, build, diff, elf, extract, module  # noqa: E402
from kpb.kernel import KernelError, KernelImage  # noqa: E402


@unittest.skipUnless(ta.can_build(), "needs clang for aarch64 and ld.lld")
class Arm64FuzzTest(fuzzlib.FuzzCase):

    @classmethod
    def setUpClass(cls):
        ta.Arm64Test.setUpClass()
        cls.tmp = ta.Arm64Test.tmp
        cls.kimg = ta.Arm64Test.kimg
        helper = ta.Arm64Test("test_references")
        new = ta.REFS % ("+ 1", "ref_all")
        _d, ex, cls.ko = helper.build_patch("fuzz", "refs.c", new)
        cls.names = [r.local_name for r in ex.relocs]
        cls.orig = os.path.join(cls.tmp, "fuzz_o", "refs.o")
        cls.patched = os.path.join(cls.tmp, "fuzz_p", "refs.o")
        cls.built = os.path.join(cls.tmp, "k", "refs.o")
        # As the linker left it: the marks taken away again.
        cls.raw_ko = os.path.join(cls.tmp, "fuzz", "raw.ko")
        shutil.copy(cls.ko, cls.raw_ko)
        ef = elf.ElfFile(cls.ko)
        with open(cls.raw_ko, "r+b") as fh:
            for table, syms in ((ef.symtab, ef.symbols),
                                (ef.dynsym, ef.dynsymbols)):
                for s in syms:
                    if s.shndx == module.SHN_FREEBSD_KPATCH:
                        fh.seek(table.offset + 24 * s.index + 6)
                        fh.write(bytes(10))
        cls.work = os.path.join(cls.tmp, "fuzz-work")
        os.makedirs(cls.work)

    @classmethod
    def tearDownClass(cls):
        ta.Arm64Test.tearDownClass()

    def mutants(self, path):
        with open(path, "rb") as fh:
            data = fh.read()
        spans = fuzzlib.structure(path)
        out = os.path.join(self.work, "m-" + os.path.basename(path))

        def generate(rng):
            m = fuzzlib.mutate(data, spans, rng)
            with open(out, "wb") as fh:
                fh.write(m)
            return m
        return out, generate

    @staticmethod
    def read(path):
        pm = module.PatchModule(path)
        repr((pm.version, pm.build_id, pm.sets, pm.relocs, pm.marked,
              pm.objs, pm.replaces, pm.states, pm.objhooks, pm.stubs,
              module.stub_problems(pm)))
        return pm

    def run_extract(self, a, b):
        o, p = diff.ObjInfo(a), diff.ObjInfo(b)
        d = diff.diff_objects(o, p)
        if d.errors:
            return d.errors
        ex = extract.extract(d, p, self.kimg, 0,
                             os.path.join(self.work, "ex.o"))
        if not ex.errors:
            elf.ElfFile(ex.out_path).relas
        return ex.errors

    def test_seeds_are_accepted(self):
        self.assertEqual(len(self.read(self.ko).sets), 1)
        self.assertEqual(self.run_extract(self.orig, self.patched), [])
        raw = os.path.join(self.work, "again.ko")
        shutil.copy(self.raw_ko, raw)
        self.assertEqual(self.read(raw).marked, {})
        self.assertEqual(module.finalize(raw, self.names), len(self.names))
        self.assertEqual(len(self.read(raw).marked), len(self.names))

    def test_patch_module_reader(self):
        path, gen = self.mutants(self.ko)
        ok = self.campaign("arm64 patch module", gen,
                           lambda _m: self.read(path),
                           (elf.ElfError, module.ModuleError))
        self.assertGreater(ok, 0)

    def test_finalize(self):
        path, gen = self.mutants(self.raw_ko)
        self.campaign("arm64 finalize", gen,
                      lambda _m: module.finalize(path, self.names),
                      (elf.ElfError, module.ModuleError))

    def test_extract(self):
        path, gen = self.mutants(self.patched)
        self.campaign("arm64 extract", gen,
                      lambda _m: self.run_extract(self.orig, path),
                      (elf.ElfError, diff.DiffError))

    def test_kernel_and_its_functions(self):
        path, gen = self.mutants(self.kimg.path)

        def run(_m):
            k = KernelImage(path)
            k.function_stats("livepatch")
            build.other_functions(self.built, k)
        self.campaign("arm64 kernel", gen, run, (elf.ElfError, KernelError))

    def test_instructions(self):
        """put_lo12() and page_to_literal() on any word: the instruction
        with nothing but its immediate changed, or DecodeError."""
        def gen(rng):
            insn = rng.getrandbits(32)
            if rng.random() < 0.7:          # one of the right family
                insn = rng.choice((0x91000000, 0x39000000, 0x79400000,
                                   0xB9000000, 0xF9400000, 0x3DC00000,
                                   0x90000000)) | insn & 0x3FFFFF
            return insn.to_bytes(4, "little")

        def run(data):
            insn = int.from_bytes(data, "little")
            done = 0
            for rtype, scale in sorted(a64.LO12_RELOCS.items()):
                addr = 0xFFFF000000ABC000 + (insn & 0xFF) * (1 << scale)
                try:
                    out = a64.put_lo12(insn, rtype, addr)
                except a64.DecodeError:
                    continue
                done += 1
                self.assertEqual((out ^ insn) & ~(0xFFF << 10), 0)
                self.assertEqual((out >> 10 & 0xFFF) << scale, addr & 0xFFF)
            try:
                out = a64.page_to_literal(insn)
                self.assertEqual(out, 0x58000000 | insn & 31)
                done += 1
            except a64.DecodeError:
                pass
            if not done:
                raise a64.DecodeError("neither")
        ok = self.campaign("arm64 instructions", gen, run,
                           (a64.DecodeError,), n=fuzzlib.N * 10)
        self.assertGreater(ok, fuzzlib.N)


if __name__ == "__main__":
    unittest.main()
