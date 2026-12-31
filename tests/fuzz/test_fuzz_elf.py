"""test_fuzz_elf.py — damaged objects, kernel images and patch modules (kpatch-build)

The objects, the kernel image and the patch module of the pipeline test
are mutated (bit flips, boundary values, truncation, fields of the
section headers, symbols and relocations) and fed to every reader:
ElfFile, KernelImage, ModuleImage (a module a patch is for, with its
unstripped file and its objects), PatchModule, finalize, diff, extract
and the command line itself.  Each must end in one of the tool's own
errors.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import io
import os
import shutil
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
import test_pipeline as tp  # noqa: E402
from kpb import build, cli, diff, elf, extract, module  # noqa: E402
from kpb.kernel import KernelError, KernelImage, ModuleImage  # noqa: E402


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class ElfFuzzTest(fuzzlib.FuzzCase):
    """Damaged objects, kernel images and patch modules."""

    @classmethod
    def setUpClass(cls):
        # The fake kernel, the objects and a finished module of the
        # pipeline test are the seeds.
        tp.PipelineTest.setUpClass()
        cls.tmp = tp.PipelineTest.tmp
        helper = tp.PipelineTest("test_native_module")
        # A cumulative patch that names two sets: one more list to read.
        ex, ko = helper.build_native_module("fuzz", ["fix_a", "fix_b"])
        cls.names = [r.local_name for r in module.reloc_order([ex])]
        module.finalize(ko, cls.names)
        cls.kernel = tp.PipelineTest.kernel
        cls.orig = os.path.join(cls.tmp, "orig", "kern_demo.o")
        cls.patched = os.path.join(cls.tmp, "patched", "kern_demo.o")
        # As the build of the kernel made it, a section for all functions.
        cls.built = os.path.join(cls.tmp, "k_kern_demo.o")
        cls.ko = ko
        cls.raw_ko = os.path.join(cls.tmp, "fuzz", "raw.ko")
        helper2 = tp.PipelineTest("test_native_module")
        _ex, raw = helper2.build_native_module("fuzz_raw")   # not finalized
        shutil.copy(raw, cls.raw_ko)
        helper3 = tp.PipelineTest("test_native_module")
        ex3, cls.hooked_ko = helper3.build_native_module(
            "fuzz_hooked", obj_hooks={
                "demo.ko": {"coming": "demo_up", "going": "demo_down"}})
        module.finalize(cls.hooked_ko,
                        [r.local_name for r in module.reloc_order([ex3])])
        # One whose set is switched thread by thread: room for stubs.
        helper4 = tp.PipelineTest("test_native_module")
        ex4, cls.stubs_ko = helper4.build_native_module("fuzz_stubs",
                                                        per_thread=True)
        module.finalize(cls.stubs_ko,
                        [r.local_name for r in module.reloc_order([ex4])])
        # Objects with a DTrace SDT probe site in the changed function:
        # the patch carries its record.
        cls.sdt = []
        text = tp.SDT_SRC.replace("demo_first", "demo_handler").replace(
            "demo_sink", "demo_switch").replace("sdt_demo_probe",
                                                "demo_unchanged")
        for tag, n in (("orig", 1), ("patched", 2)):
            d = os.path.join(cls.tmp, "fuzz-sdt-" + tag)
            os.makedirs(d)
            src = os.path.join(d, "sdt.c")
            with open(src, "w") as fh:
                fh.write(text % (n, "DEMO_PROBE();"))
            tp.sh([tp.CC, "-c"] + tp.KFLAGS + tp.SPLIT +
                  [src, "-o", src[:-2] + ".o"])
            cls.sdt.append(src[:-2] + ".o")
        cls.work = os.path.join(cls.tmp, "fuzz-work")
        os.makedirs(cls.work)
        cls.kimg = KernelImage(cls.kernel)
        # A module as the target of a patch: demo.ko, the file with its
        # file symbols, the objects next to it.
        cls.moddir = os.path.join(cls.tmp, "fuzz-module")
        os.makedirs(cls.moddir)
        objs = []
        for f in ("mod_main.c", "mod_util.c", "mod_third.c"):
            objs.append(os.path.join(cls.moddir, f[:-2] + ".o"))
            tp.sh([tp.CC, "-c"] + tp.KFLAGS +
                  [os.path.join(tp.FIX, "module", f), "-o", objs[-1]])
        cls.module = os.path.join(cls.moddir, "demo.ko")
        tp.sh([tp.LD, "-r", "-o", cls.module + ".full"] + objs)
        shutil.copy(cls.module + ".full", cls.module)

    @classmethod
    def tearDownClass(cls):
        tp.PipelineTest.tearDownClass()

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

    def test_seeds_are_accepted(self):
        # The targets below must do real work on the unmodified files.
        o, p = diff.ObjInfo(self.sdt[0]), diff.ObjInfo(self.sdt[1])
        ex = extract.extract(diff.diff_objects(o, p), p, self.kimg, 0,
                             os.path.join(self.work, "sdt.o"))
        self.assertEqual((ex.errors, ex.probe_sites), ([], 1))
        self.walk_elf(self.orig)
        self.walk_elf(self.kernel)
        self.walk_elf(self.ko)
        self.assertEqual(len(module.PatchModule(self.ko).sets), 1)
        pm = module.PatchModule(self.stubs_ko)
        self.assertEqual(pm.stubs["size"],
                         len(pm.sets[0]["funcs"]) *
                         module.stub_room(pm.elf.e_machine))
        self.assertEqual(module.stub_problems(pm), [])
        self.walk_kernel(self.kernel)
        self.assertEqual(self.walk_module(self.module), 4)
        self.assertEqual(self.run_diff(self.orig, self.patched), 2)
        self.assertEqual(self.run_extract(self.orig, self.patched), [])
        self.assertEqual(self.quiet(["inspect", "--kernel", self.kernel,
                                     self.ko]), 0)

    # -- targets ------------------------------------------------------------

    @staticmethod
    def walk_elf(path):
        e = elf.ElfFile(path)
        try:
            for s in e.sections:
                len(s.data)
                repr(s)
            for s in e.symbols:
                repr(s)
            for lst in e.relas.values():
                for r in lst:
                    repr(r)
            list(e.notes())
            e.read_vaddr(0xFFFFFFFF80300000, 8)
            e.section(".text")
        finally:
            e.close()

    @staticmethod
    def walk_kernel(path):
        k = KernelImage(path)
        k.build_id_hex
        k.compiler_ids
        k.compiler_versions()
        k.live_patch_side
        for side in ("kpatch", "kpatch-jmp", "livepatch"):
            k.function_stats(side)
        for name in ("demo_helper", "demo_handler", "bad_leaf", "nothing"):
            try:
                _pos, sym = k.find(name, "kern_demo.c")
                k.check_patchable(sym)
            except KernelError:
                pass

    @staticmethod
    def walk_module(path):
        m = ModuleImage(path)
        m.func_id()
        found = 0
        for name, src, local in (("mod_helper", "mod_main.c", True),
                                 ("mod_state", "mod_util.c", True),
                                 ("mod_scale", None, False),
                                 ("mod_entry", None, False),
                                 ("nothing", None, False)):
            try:
                _pos, sym = m.find(name, src, want_local=local)
                m.check_patchable(sym)
                m.file_of(sym)
                found += 1
            except KernelError:
                pass
        return found

    @staticmethod
    def run_diff(a, b):
        d = diff.diff_objects(diff.ObjInfo(a), diff.ObjInfo(b))
        d.as_dict()
        return len(d.changed)

    def run_extract(self, a, b):
        o, p = diff.ObjInfo(a), diff.ObjInfo(b)
        d = diff.diff_objects(o, p)
        if d.errors:
            return d.errors
        ex = extract.extract(d, p, self.kimg, 0,
                             os.path.join(self.work, "ex.o"))
        if not ex.errors:
            self.walk_elf(ex.out_path)
        return ex.errors

    @staticmethod
    def quiet(argv):
        """cli.main() without its output; argparse may not be reached."""
        out, err = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = io.StringIO()
        try:
            return cli.main(argv)
        finally:
            sys.stdout, sys.stderr = out, err

    # -- campaigns ----------------------------------------------------------

    def test_elf_reader(self):
        for seed in (self.orig, self.kernel, self.ko):
            path, gen = self.mutants(seed)
            ok = self.campaign("elf " + os.path.basename(seed), gen,
                               lambda _m: self.walk_elf(path),
                               (elf.ElfError,))
            self.assertGreater(ok, 0)       # some mutants are still valid

    def test_kernel_image(self):
        path, gen = self.mutants(self.kernel)
        self.campaign("kernel image", gen, lambda _m: self.walk_kernel(path),
                      (elf.ElfError, KernelError))

    def test_module_image(self):
        # The module itself, then each file read with it, damaged in
        # its place and put back.
        path, gen = self.mutants(self.module)
        ok = self.campaign("module image", gen,
                           lambda _m: self.walk_module(path),
                           (elf.ElfError, KernelError))
        self.assertGreater(ok, 0)
        for name in ("demo.ko.full", "mod_util.o"):
            seed = os.path.join(self.moddir, name)
            with open(seed, "rb") as fh:
                data = fh.read()
            spans = fuzzlib.structure(seed)

            def gen(rng, seed=seed, data=data, spans=spans):
                m = fuzzlib.mutate(data, spans, rng)
                with open(seed, "wb") as fh:
                    fh.write(m)
                return m
            try:
                self.campaign("module image, " + name, gen,
                              lambda _m: self.walk_module(self.module),
                              (elf.ElfError, KernelError),
                              n=max(1, fuzzlib.N // 2))
            finally:
                with open(seed, "wb") as fh:
                    fh.write(data)

    def test_module_image_without_the_unstripped_one(self):
        """A module as a port builds it: no demo.ko.full, and no file
        symbols in demo.ko.  The objects next to it tell the files of
        its static symbols; each is damaged in its place."""
        d = os.path.join(self.tmp, "fuzz-port")
        shutil.rmtree(d, True)
        shutil.copytree(self.moddir, d)
        os.unlink(os.path.join(d, "demo.ko.full"))
        ko = os.path.join(d, "demo.ko")
        tp.sh([shutil.which("llvm-objcopy") or "objcopy", "--strip-debug",
               ko])
        m = ModuleImage(ko)
        self.assertFalse([s for s in m.elf.symbols
                          if s.type == elf.STT_FILE])
        self.assertGreater(self.walk_module(ko), 0)
        for name in sorted(n for n in os.listdir(d) if n.endswith(".o")):
            seed = os.path.join(d, name)
            with open(seed, "rb") as fh:
                data = fh.read()
            spans = fuzzlib.structure(seed)

            def gen(rng, seed=seed, data=data, spans=spans):
                m = fuzzlib.mutate(data, spans, rng)
                with open(seed, "wb") as fh:
                    fh.write(m)
                return m
            try:
                self.campaign("module image by its objects, " + name, gen,
                              lambda _m: self.walk_module(ko),
                              (elf.ElfError, KernelError),
                              n=max(1, fuzzlib.N // 2))
            finally:
                with open(seed, "wb") as fh:
                    fh.write(data)

    def test_patch_module_reader(self):
        path, gen = self.mutants(self.ko)

        def run(_m):
            pm = module.PatchModule(path)
            repr((pm.version, pm.build_id, pm.sets, pm.relocs, pm.marked,
                  pm.objs, pm.replaces, pm.states, pm.objhooks, pm.stubs,
                  module.stub_problems(pm)))
        self.campaign("patch module", gen, run,
                      (elf.ElfError, module.ModuleError))
        # One with hooks for a module: two more lists to read.
        path, gen = self.mutants(self.hooked_ko)
        self.campaign("patch module with module hooks", gen, run,
                      (elf.ElfError, module.ModuleError),
                      n=max(1, fuzzlib.N // 2))
        # And one with room for stubs behind a symbol.
        path, gen = self.mutants(self.stubs_ko)
        self.campaign("patch module with stubs", gen, run,
                      (elf.ElfError, module.ModuleError),
                      n=max(1, fuzzlib.N // 2))

    def test_finalize(self):
        path, gen = self.mutants(self.raw_ko)
        self.campaign("finalize", gen,
                      lambda _m: module.finalize(path, self.names),
                      (elf.ElfError, module.ModuleError))

    def test_diff(self):
        path, gen = self.mutants(self.orig)
        self.campaign("diff orig", gen,
                      lambda _m: self.run_diff(path, self.patched),
                      (elf.ElfError, diff.DiffError))
        path, gen = self.mutants(self.patched)
        self.campaign("diff patched", gen,
                      lambda _m: self.run_diff(self.orig, path),
                      (elf.ElfError, diff.DiffError))

    def test_extract(self):
        path, gen = self.mutants(self.patched)
        self.campaign("extract", gen,
                      lambda _m: self.run_extract(self.orig, path),
                      (elf.ElfError, diff.DiffError, extract.ExtractError,
                       KernelError))
        path, gen = self.mutants(self.sdt[1])
        self.campaign("extract with probe sites", gen,
                      lambda _m: self.run_extract(self.sdt[0], path),
                      (elf.ElfError, diff.DiffError, extract.ExtractError,
                       KernelError))

    def test_tree_check(self):
        # What 'build' compares before it trusts the tree: the object of
        # the build, the one it compiles, and the kernel.
        def check(built, again, kimg):
            try:
                build.check_in_tree("kern_demo.c", built, again, kimg,
                                    "the kernel")
            except build.BuildError as e:
                return str(e)
            return None
        errors = (elf.ElfError, KernelError)
        self.assertIsNone(check(self.built, self.built, self.kimg))
        path, gen = self.mutants(self.built)
        self.campaign("the object of the build", gen,
                      lambda _m: check(path, self.built, self.kimg), errors)
        path, gen = self.mutants(self.built)
        self.campaign("the object compiled again", gen,
                      lambda _m: check(self.built, path, self.kimg), errors)
        path, gen = self.mutants(self.kernel)
        self.campaign("the kernel to compare with", gen,
                      lambda _m: check(self.built, self.built,
                                       KernelImage(path)), errors,
                      n=max(1, fuzzlib.N // 2))

    def test_command_line(self):
        # Whatever the file holds, a subcommand returns a status and prints
        # its own message: no exception leaves cli.main().
        outdir = os.path.join(self.work, "cli-out")
        cases = (
            (self.ko, lambda p: ["inspect", "--kernel", self.kernel, p]),
            (self.ko, lambda p: ["inspect", "--json", p]),
            (self.kernel, lambda p: ["inspect", "--kernel", p, self.ko]),
            (self.kernel, lambda p: ["kernel-info", p, "--functions",
                                     "--symbol", "demo_helper"]),
            (self.patched, lambda p: ["diff", "--json",
                                      "%s:%s" % (self.orig, p)]),
            (self.patched, lambda p: ["extract", "--kernel", self.kernel,
                                      "-n", "fz", "-o", outdir,
                                      "%s:%s" % (self.orig, p)]),
        )
        for seed, argv in cases:
            path, gen = self.mutants(seed)
            args = argv(path)

            def run(_m, args=args):
                rc = self.quiet(args)
                self.assertIn(rc, (0, 1), args)
            self.campaign("cli " + args[0] + " " +
                          os.path.basename(seed), gen, run, (),
                          n=max(1, fuzzlib.N // 2))

    def test_not_elf_at_all(self):
        junk = os.path.join(self.work, "junk")
        for body in (b"", b"\x7fELF", b"\x7fELF\x02\x01", b"#!/bin/sh\n",
                     b"\x7fELF" + b"\0" * 60, b"\x7fELF\x02\x01" + b"\xff" * 58):
            with open(junk, "wb") as fh:
                fh.write(body)
            with self.assertRaises(elf.ElfError):
                elf.ElfFile(junk)
            self.assertEqual(self.quiet(["inspect", junk]), 1)
            self.assertEqual(self.quiet(["kernel-info", junk]), 1)
        self.assertEqual(self.quiet(["inspect", os.devnull]), 1)
        self.assertEqual(self.quiet(["inspect", self.work]), 1)


if __name__ == "__main__":
    unittest.main()
