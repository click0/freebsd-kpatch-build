"""test_fuzz.py — fuzz and property tests for what the tool reads (kpatch-build)

Everything the tool parses comes from outside: object files, kernel images,
patch modules, unified diffs, VM scripts.  A damaged input must end in one
of the tool's own errors (which the command line prints as one line), never
in a Python traceback, a hang or a wrong answer.

  * ELF inputs: the objects, the kernel image and the patch module of the
    pipeline test are mutated (bit flips, boundary values, truncation,
    fields of the section headers, symbols and relocations) and fed to
    every reader: ElfFile, KernelImage, PatchModule, finalize, diff,
    extract and the command line itself.
  * ElfWriter: random objects survive a write/read round trip.
  * x86 decoder: on random bytes it returns contiguous instructions of
    1..15 bytes or raises DecodeError.
  * patchmap: line maps of random edits agree with difflib; damaged diffs
    and sources raise nothing but ValueError.
  * vm.py scripts and tools/b10-workaround.sh on random input.
  * tools/vmtest/fuzzmod.py, which damages patch modules for the fuzz run
    of the kernel side in a VM (tests/realkernel/fuzz.vm): its mutants
    are repeatable and stay inside what that run may change.

The inputs are pseudo-random but repeatable: KPB_FUZZ_SEED (default 1) and
KPB_FUZZ_N (inputs per target, default 300).  A failure names the seed and
the input number, and the input is kept in the directory it prints.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import difflib
import io
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import traceback
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools", "vmtest"))

import fuzzmod  # noqa: E402
import test_pipeline as tp  # noqa: E402
import vm  # noqa: E402
from kpb import cli, diff, elf, extract, module, patchmap, x86  # noqa: E402
from kpb.kernel import KernelError, KernelImage  # noqa: E402

SEED = int(os.environ.get("KPB_FUZZ_SEED", "1"))
N = int(os.environ.get("KPB_FUZZ_N", "300"))
TIMEOUT = 30            # seconds for one input

BOUNDARY = (0, 1, 0x7F, 0x80, 0xFF, 0xFF00, 0xFFF1, 0xFFFF, 0x7FFFFFFF,
            0x80000000, 0xFFFFFFFF, 0x7FFFFFFFFFFFFFFF, 0xFFFFFFFFFFFFFFFF)


def structure(path):
    """[(offset, size, entry size)] of the tables of an ELF file: section
    headers, symbols, relocations.  Mutations aimed there reach more code
    than uniform ones."""
    e = elf.ElfFile(path)
    shoff = int.from_bytes(e._raw[0x28:0x30], "little")
    spans = [(0, 64, 1), (shoff, 64 * len(e.sections), 64)]
    for s in e.sections:
        if s.type in (elf.SHT_SYMTAB, elf.SHT_RELA) and s.size:
            spans.append((s.offset, s.size, s.entsize or 8))
        elif s.name.startswith(".kpatch") or s.name == ".data":
            if s.size and s.type != elf.SHT_NOBITS:
                spans.append((s.offset, s.size, 8))
    e.close()
    return spans


def mutate(data, spans, rng):
    b = bytearray(data)
    for _ in range(rng.choice((1, 1, 1, 2, 3, 6))):
        if not b:
            b = bytearray(b"\x7f")
        how = rng.randrange(8)
        if how < 3 and spans:           # a field of a table entry
            off, size, ent = rng.choice(spans)
            width = rng.choice((1, 2, 4, 8))
            pos = off + rng.randrange(max(1, size // width)) * width
            if pos + width > len(b):
                continue
            if how == 0:
                v = rng.choice(BOUNDARY)
            elif how == 1:
                v = int.from_bytes(b[pos:pos + width], "little") + \
                    rng.choice((-1, 1, -ent, ent, 0x100))
            else:
                v = rng.getrandbits(8 * width)
            b[pos:pos + width] = (v & ((1 << 8 * width) - 1)).to_bytes(
                width, "little")
        elif how == 3:                  # one bit
            b[rng.randrange(len(b))] ^= 1 << rng.randrange(8)
        elif how == 4:                  # one byte
            b[rng.randrange(len(b))] = rng.choice((0, 0xFF, rng.randrange(256)))
        elif how == 5:                  # truncate
            b = b[:rng.randrange(1, len(b) + 1)]
        elif how == 6:                  # a run of random bytes
            pos = rng.randrange(len(b))
            n = rng.randrange(1, 33)
            b[pos:pos + n] = bytes(rng.randrange(256) for _ in range(n))
        else:                           # swap two table entries
            if not spans:
                continue
            off, size, ent = rng.choice(spans)
            if size < 2 * ent:
                continue
            i, j = (off + rng.randrange(size // ent) * ent for _ in "ab")
            if max(i, j) + ent <= len(b):
                b[i:i + ent], b[j:j + ent] = b[j:j + ent], b[i:i + ent]
    return bytes(b)


class _Alarm(Exception):
    pass


def _on_alarm(signum, frame):
    raise _Alarm()


class FuzzCase(unittest.TestCase):
    """Runs a function over generated inputs and reports the first that
    escapes with something else than the allowed exceptions."""

    def campaign(self, name, generate, run, allowed, n=None):
        rng = random.Random("%d/%s" % (SEED, name))
        n = N if n is None else n
        have_alarm = hasattr(signal, "SIGALRM")
        if have_alarm:
            old = signal.signal(signal.SIGALRM, _on_alarm)
        passed = 0
        try:
            for i in range(n):
                item = generate(rng)
                if have_alarm:
                    signal.alarm(TIMEOUT)
                try:
                    run(item)
                    passed += 1
                except allowed:
                    pass
                except _Alarm:
                    self.fail("%s: input %d (seed %d) took more than %d s%s"
                              % (name, i, SEED, TIMEOUT,
                                 self.keep(name, i, item)))
                except Exception:               # noqa: B902
                    self.fail("%s: input %d (seed %d)%s\n%s" % (
                        name, i, SEED, self.keep(name, i, item),
                        traceback.format_exc()))
                finally:
                    if have_alarm:
                        signal.alarm(0)
        finally:
            if have_alarm:
                signal.signal(signal.SIGALRM, old)
        return passed

    def keep(self, name, i, item):
        if not isinstance(item, (bytes, bytearray, str)):
            return ""
        d = tempfile.mkdtemp(prefix="kpb-fuzz-fail.")
        path = os.path.join(d, "%s-%d.bin" % (name.replace(" ", "_"), i))
        with open(path, "wb") as fh:
            fh.write(item.encode() if isinstance(item, str) else item)
        return ", kept as %s" % path


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class ElfFuzzTest(FuzzCase):
    """Damaged objects, kernel images and patch modules."""

    @classmethod
    def setUpClass(cls):
        # The fake kernel, the objects and a finished module of the
        # pipeline test are the seeds.
        tp.PipelineTest.setUpClass()
        cls.tmp = tp.PipelineTest.tmp
        helper = tp.PipelineTest("test_native_module")
        ex, ko = helper.build_native_module("fuzz")
        cls.names = [r.local_name for r in module.reloc_order([ex])]
        module.finalize(ko, cls.names)
        cls.kernel = tp.PipelineTest.kernel
        cls.orig = os.path.join(cls.tmp, "orig", "kern_demo.o")
        cls.patched = os.path.join(cls.tmp, "patched", "kern_demo.o")
        cls.ko = ko
        cls.raw_ko = os.path.join(cls.tmp, "fuzz", "raw.ko")
        helper2 = tp.PipelineTest("test_native_module")
        _ex, raw = helper2.build_native_module("fuzz_raw")   # not finalized
        shutil.copy(raw, cls.raw_ko)
        cls.work = os.path.join(cls.tmp, "fuzz-work")
        os.makedirs(cls.work)
        cls.kimg = KernelImage(cls.kernel)

    @classmethod
    def tearDownClass(cls):
        tp.PipelineTest.tearDownClass()

    def mutants(self, path):
        with open(path, "rb") as fh:
            data = fh.read()
        spans = structure(path)
        out = os.path.join(self.work, "m-" + os.path.basename(path))

        def generate(rng):
            m = mutate(data, spans, rng)
            with open(out, "wb") as fh:
                fh.write(m)
            return m
        return out, generate

    def test_seeds_are_accepted(self):
        # The targets below must do real work on the unmodified files.
        self.walk_elf(self.orig)
        self.walk_elf(self.kernel)
        self.walk_elf(self.ko)
        self.assertEqual(len(module.PatchModule(self.ko).sets), 1)
        self.walk_kernel(self.kernel)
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

    def test_patch_module_reader(self):
        path, gen = self.mutants(self.ko)

        def run(_m):
            pm = module.PatchModule(path)
            repr((pm.version, pm.build_id, pm.sets, pm.relocs, pm.marked))
        self.campaign("patch module", gen, run,
                      (elf.ElfError, module.ModuleError))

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
                          n=max(1, N // 2))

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


class ModuleMutantTest(unittest.TestCase):
    """fuzzmod.py: the damaged modules for the VM run."""

    @classmethod
    def setUpClass(cls):
        tp.PipelineTest.setUpClass()
        cls.tmp = tp.PipelineTest.tmp
        helper = tp.PipelineTest("test_native_module")
        ex, cls.ko = helper.build_native_module("mutants")
        module.finalize(cls.ko, [r.local_name
                                 for r in module.reloc_order([ex])])
        cls.out = os.path.join(cls.tmp, "mutants-out")
        cls.lines = fuzzmod.write_mutants(cls.ko, cls.out, max(N, 300), SEED)
        with open(cls.ko, "rb") as fh:
            cls.data = fh.read()

    @classmethod
    def tearDownClass(cls):
        tp.PipelineTest.tearDownClass()

    def entries(self):
        for line in self.lines:
            name, kind, what = line.split(" ", 2)
            with open(os.path.join(self.out, name), "rb") as fh:
                yield name, kind, what, fh.read()

    def test_index(self):
        with open(os.path.join(self.out, "index")) as fh:
            self.assertEqual(fh.read().splitlines(), self.lines)
        self.assertEqual(len(self.lines), max(N, 300))
        names = [line.split()[0] for line in self.lines]
        self.assertEqual(len(set(names)), len(names))
        for name, kind, what, data in self.entries():
            self.assertRegex(name, r"^[elr]\d{4}\.ko$")  # 8.3 for msdosfs
            self.assertEqual(name[0], kind)
            self.assertTrue(what)
            self.assertNotEqual(data, self.data, name)
        self.assertEqual(len({d for _n, _k, _w, d in self.entries()}),
                         len(names))

    def test_repeatable(self):
        again = os.path.join(self.tmp, "mutants-again")
        self.assertEqual(fuzzmod.write_mutants(self.ko, again, 40, SEED),
                         self.lines[:40])
        for line in self.lines[:40]:
            name = line.split()[0]
            with open(os.path.join(again, name), "rb") as a, \
                    open(os.path.join(self.out, name), "rb") as b:
                self.assertEqual(a.read(), b.read(), name)
        other = os.path.join(self.tmp, "mutants-other")
        self.assertNotEqual(
            fuzzmod.write_mutants(self.ko, other, 40, SEED + 1),
            self.lines[:40])

    def test_every_kind_of_change(self):
        text = "\n".join(self.lines)
        for mark in ("bits)", "_count ", "ignored field", "build-id",
                     ": addend ", ": symbol ", ": offset ", ": type ",
                     "reloc index", "mark removed", ": marked,",
                     "kpatch_info: value", "kpatch_info: size",
                     "kpatch_info: section", "kpatch_info: st_info",
                     "string at"):
            self.assertIn(mark, text)
        kinds = [line.split()[1] for line in self.lines]
        self.assertGreater(kinds.count("e"), len(kinds) // 20)
        self.assertGreater(kinds.count("l"), len(kinds) // 2)
        self.assertGreater(kinds.count("r"), 0)

    def test_mutants_stay_loadable_objects(self):
        # The stock module linker trusts the file's structure, so the
        # run must not hand it a broken one: same headers, same code,
        # relocations inside their sections, nothing that runs code.
        ref = elf.ElfFile(self.ko)
        self.addCleanup(ref.close)
        shoff, = struct.unpack_from("<Q", self.data, 0x28)
        fixed = [(0, 64), (shoff, len(ref.sections) * 64)]
        fixed += [(s.offset, s.size) for s in ref.sections
                  if s.name in (".text", ".shstrtab", ".strtab") or
                  s.type == elf.SHT_RELA and
                  ref.sec(s.info).name not in fuzzmod.RECORD_SECTIONS]
        for name, kind, what, data in self.entries():
            self.assertEqual(len(data), len(self.data), name)
            for off, size in fixed:
                self.assertEqual(data[off:off + size],
                                 self.data[off:off + size], (name, what))
            ef = elf.ElfFile(os.path.join(self.out, name))
            try:
                for sym in ef.symbols:
                    self.assertNotEqual(sym.type, 10, name)   # IFUNC
                for sec in ef.sections:
                    if sec.type != elf.SHT_RELA:
                        continue
                    target = ef.sec(sec.info)
                    for r in ef.relas_for(target.index):
                        self.assertIn(r.type, fuzzmod.RELA_TYPES,
                                      (name, what))
                        if target.name in fuzzmod.RECORD_SECTIONS:
                            self.assertLessEqual(r.offset + 8, target.size,
                                                 (name, what))
                            self.assertEqual(r.offset % 8, 0, (name, what))
            finally:
                ef.close()

    def test_mutants_to_enable_are_the_same_patch(self):
        def view(pm):
            return ([(s["name"], s["hooks"],
                      [(f["old_sym"], f["old_obj"], f["sympos"],
                        f["new_sym"]) for f in s["funcs"]])
                     for s in pm.sets],
                    [(r["sym"], r["obj"], r["sympos"]) for r in pm.relocs],
                    pm.marked, pm.version, pm.build_id)
        ref = module.PatchModule(self.ko)
        self.addCleanup(ref.elf.close)
        seed = fuzzmod.Seed(self.ko)
        ignored = set()
        for off, size in seed.ignored:
            ignored.update(range(off, off + size))
        decoded = 0
        for name, kind, what, data in self.entries():
            diff_at = {i for i in range(len(data))
                       if data[i] != self.data[i]}
            self.assertEqual(kind == "e", diff_at <= ignored, (name, what))
            if kind == "r":
                self.assertLessEqual(diff_at, seed.rela_bytes, (name, what))
            try:
                pm = module.PatchModule(os.path.join(self.out, name))
            except (elf.ElfError, module.ModuleError):
                self.assertNotEqual(kind, "e", (name, what))
                continue
            decoded += 1
            if kind == "e":
                self.assertEqual(view(pm), view(ref), (name, what))
            pm.elf.close()
        self.assertGreater(decoded, len(self.lines) // 3)

    def test_mutants_to_refuse(self):
        # 'r': a replacement or a hook that is certainly not the start
        # of a function of the module, by a change of relocations alone.
        seed = fuzzmod.Seed(self.ko)
        ref = elf.ElfFile(self.ko)
        self.addCleanup(ref.close)
        place = [p for p, hook in seed.code if not hook][0]
        hook = [p for p, hook in seed.code if hook][0]
        by_place = {}                   # place -> entry, section, symbol
        for off, (toff, _size) in seed.relas:
            r_off, info, addend = struct.unpack_from("<QQq", seed.data, off)
            by_place[toff + r_off] = (off, toff, info >> 32, addend)
        rela, funcs, new_sym, addend = by_place[place]
        self.assertEqual(ref.symbols[new_sym].type, elf.STT_FUNC)
        self.assertEqual(addend, 0)
        self.assertNotIn(hook, by_place)
        old_sym = by_place[seed.fields[("func", "old_sym")][0]][0]
        name, sets = by_place[seed.fields[("set", "name")][0]][:2]
        undefined = seed.undefined[0]
        text = [s.index for s in ref.symbols
                if s.type == elf.STT_SECTION and
                s.shndx == ref.symbols[new_sym].shndx][0]

        def kind(*changes):
            buf = bytearray(seed.data)
            for off, fmt, value in changes:
                struct.pack_into(fmt, buf, off, value)
            return fuzzmod.classify(seed, bytes(buf))

        def info(sym, rtype=1):
            return sym << 32 | rtype

        self.assertEqual(kind(), "e")
        # Into the function, at an undefined symbol, at a section.
        self.assertEqual(kind((rela + 16, "<q", 4)), "r")
        self.assertEqual(kind((rela + 16, "<q", -8)), "l")   # not certain
        self.assertEqual(kind((rela + 8, "<Q", info(undefined))), "r")
        self.assertEqual(kind((rela + 8, "<Q", info(seed.info_sym))), "r")
        # The same place by other means stays loadable.
        self.assertEqual(kind((rela + 8, "<Q", info(new_sym, 6))), "l")
        self.assertEqual(kind((rela + 8, "<Q", info(new_sym, 7)),
                              (rela + 16, "<q", 4)), "l")
        self.assertEqual(kind((rela + 8, "<Q", info(text)),
                              (rela + 16, "<q",
                               ref.symbols[new_sym].value)), "l")
        self.assertEqual(kind((rela + 8, "<Q", info(text)),
                              (rela + 16, "<q",
                               ref.symbols[new_sym].value + 1)), "r")
        # Types that store something else: not judged.
        self.assertEqual(kind((rela + 8, "<Q", info(new_sym, 2)),
                              (rela + 16, "<q", 4)), "l")
        # No relocation left for the replacement; one put on a hook; two
        # on the replacement.
        self.assertEqual(kind((rela, "<Q", place - funcs + 8)), "r")
        self.assertEqual(kind((name, "<Q", hook - sets)), "r")
        self.assertEqual(kind((old_sym, "<Q", place - funcs)), "l")
        # Something else changed as well: the records may no longer hold
        # that function.
        count = seed.fields[("set", "funcs_count")][0]
        self.assertEqual(kind((rela + 16, "<q", 4), (count, "<Q", 0)), "l")
        self.assertEqual(kind((rela + 16, "<q", 4),
                              (seed.ignored[0][0], "<B", 0x55)), "l")
        self.assertEqual(kind((seed.ignored[0][0], "<B", 0x55)), "e")

    def test_command_line(self):
        out = os.path.join(self.tmp, "mutants-cli")
        script = os.path.join(ROOT, "tools", "vmtest", "fuzzmod.py")
        res = subprocess.run([sys.executable, script, "--count", "5",
                              "--seed", "3", self.ko, out],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertRegex(res.stdout, r"5 mutants in .* \(seed 3\), \d+ of "
                         r"them to enable, \d+ to be refused")
        self.assertEqual(len(os.listdir(out)), 6)
        res = subprocess.run([sys.executable, script, script, out],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True)
        self.assertEqual(res.returncode, 1)
        self.assertRegex(res.stderr, r"^fuzzmod\.py: .*\n$")


class ElfWriterFuzzTest(FuzzCase):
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


class X86FuzzTest(FuzzCase):

    def test_random_bytes(self):
        common = bytes((0x48, 0x89, 0x8B, 0xE8, 0xE9, 0x0F, 0x66, 0xC7,
                        0x55, 0xC3, 0x41, 0xB8, 0x83, 0xFF, 0xEB, 0x00))

        def generate(rng):
            n = rng.randrange(1, 80)
            if rng.random() < 0.5:
                return bytes(rng.randrange(256) for _ in range(n))
            return bytes(rng.choice(common) if rng.random() < 0.6 else
                         rng.randrange(256) for _ in range(n))

        def run(code):
            # Decoding from any offset: instruction by instruction first.
            pos = 0
            while pos < len(code):
                try:
                    n = x86.insn_length(code, pos)
                except x86.DecodeError:
                    pos += 1
                    continue
                self.assertTrue(1 <= n <= 15, (pos, n))
                self.assertLessEqual(pos + n, len(code))
                ins = x86.Insn(pos, n)
                for helper in (x86.mov_imm32, x86.mov_reg, x86.branch):
                    r = helper(code, ins)
                    self.assertTrue(r is None or len(r) == 2)
                imm = x86.mov_imm32(code, ins)
                if imm is not None:
                    self.assertTrue(pos < imm[0] <= pos + n - 4, (pos, imm))
                pos += n
            insns = x86.decode(code)        # the whole run, or DecodeError
            self.assertEqual(insns[0].start, 0)
            self.assertEqual(insns[-1].end, len(code))
            for a, b in zip(insns, insns[1:]):
                self.assertEqual(a.end, b.start)
            for off in range(len(code)):
                ins = x86.containing(insns, off)
                self.assertTrue(ins.start <= off < ins.end)
            self.assertIsNone(x86.containing(insns, len(code)))
        self.campaign("x86", generate, run, (x86.DecodeError,), n=N * 10)


    @unittest.skipUnless(shutil.which("llvm-objdump"), "needs llvm-objdump")
    def test_lengths_agree_with_objdump(self):
        """Where both decode an instruction, the lengths are equal.

        Random prefixes, opcodes and operands, each at the start of a
        32-byte slot padded with nops (a symbol makes llvm-objdump start
        there).  Left out: encodings no compiler emits and on which the
        two disagree by design or llvm-objdump departs from the SDM: a
        REX byte that is not the last prefix, 0x66 with a rel32 branch
        (16-bit on AMD, ignored on Intel), SSE4a extrq/insertq, APX.
        """
        slot, count = 32, max(200, N * 40)
        rng = random.Random("%d/x86-objdump" % SEED)
        legacy = (0x66, 0xF2, 0xF3, 0x67, 0x2E, 0x65, 0x66, 0xF3)
        cands = []
        data = bytearray()
        for _ in range(count):
            b = bytearray()
            if rng.random() < 0.25:
                b += bytes(rng.choice(legacy)
                           for _ in range(rng.randrange(1, 3)))
            if rng.random() < 0.4:
                b.append(rng.randrange(0x40, 0x50))
            r = rng.random()
            if r < 0.35:
                b.append(0x0F)
                if rng.random() < 0.2:
                    b.append(rng.choice((0x38, 0x3A)))
            elif r < 0.45:
                b.append(rng.choice((0xC4, 0xC5, 0x62)))
            b += bytes(rng.randrange(256)
                       for _ in range(rng.randrange(1, 16)))
            c = bytes(b[:15])
            cands.append(c)
            data += c + b"\x90" * (slot - len(c))
        tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, tmp, True)
        obj = os.path.join(tmp, "x.o")
        w = elf.ElfWriter()
        sec = w.add_section(".text", elf.SHT_PROGBITS,
                            elf.SHF_ALLOC | elf.SHF_EXECINSTR, bytes(data),
                            16)
        for i in range(count):
            w.add_symbol("f%d" % i, i * slot, slot, elf.STB_GLOBAL,
                         elf.STT_FUNC, section=sec)
        w.write(obj)
        out = subprocess.run(["llvm-objdump", "-d", "--no-show-raw-insn",
                              obj], stdout=subprocess.PIPE,
                             universal_newlines=True).stdout
        prefixes = {"lock", "xacquire", "xrelease", "rep", "repne", "repe",
                    "data16", "data32", "addr32", "cs", "ds", "es", "ss",
                    "fs", "gs", "notrack"}

        def only_prefixes(text):
            return all(x in prefixes or x.startswith("rex")
                       for x in text.split())
        lines = []              # (address, text): prefix lines joined
        pending = False
        for line in out.splitlines():
            m = re.match(r"^\s*([0-9a-f]+):\s+(.*)$", line)
            if not m:
                continue
            addr, text = int(m.group(1), 16), m.group(2).strip()
            if pending:
                lines[-1] = (lines[-1][0], lines[-1][1] + " " + text)
            else:
                lines.append((addr, text))
            pending = only_prefixes(text)
        self.assertGreater(len(lines), count)
        ends = [a for a, _t in lines[1:]] + [count * slot]
        ref = {}
        for (addr, text), end in zip(lines, ends):
            if addr % slot == 0:
                ref[addr // slot] = (end - addr, text)
        apx = re.compile(r"%[re]?(1[6-9]|2[0-9]|3[01])[dwb]?\b|\{nf\}|"
                         r"\{evex\}")
        code = bytes(data)
        agree = 0
        for i, c in enumerate(cands):
            want, text = ref[i]
            if "<unknown>" in text or "(bad)" in text or \
                    "xacquire" in text or "xrelease" in text or \
                    apx.search(text):
                continue
            j = 0
            while j < len(c) and (c[j] in x86.PREFIXES or
                                  0x40 <= c[j] <= 0x4F):
                j += 1
            run, op = c[:j], c[j:j + 2]
            if any(0x40 <= x <= 0x4F for x in run[:-1]):
                continue        # a REX that is not the last prefix
            if 0x66 in run and (op[:1] in (b"\xe8", b"\xe9") or (
                    op[:1] == b"\x0f" and len(op) > 1 and
                    0x80 <= op[1] <= 0x8F)):
                continue
            if op == b"\x0f\x78" and (0x66 in run or 0xF2 in run):
                continue
            try:
                got = x86.insn_length(code, i * slot, (i + 1) * slot)
            except x86.DecodeError:
                continue        # not supported: reported, never guessed
            self.assertEqual(got, want, "%s: llvm-objdump reads '%s'" % (
                c[:max(got, want)].hex(), text))
            agree += 1
        self.assertGreater(agree, count // 2)

    def test_rex_must_be_the_last_prefix(self):
        # 66 b8 imm16; a REX.W before the 0x66 is ignored by the CPU.
        self.assertEqual(x86.insn_length(b"\x48\x66\xb8\x01\x02\x90", 0), 5)
        self.assertEqual(x86.insn_length(b"\x66\x48\xb8" + b"\x01" * 8, 0),
                         11)                # movabs: REX.W wins over 0x66
        self.assertEqual(x86.insn_length(b"\x45\x48\xbc" + b"\x01" * 8, 0),
                         11)                # the last REX counts


WORDS = ("int", "x", "=", "lock(&m);", "unlock(&m);", "return", "(0);",
         "{", "}", "if", "(x)", "foo(void)", "static", "/* c */", "",
         "\t", "bar(int a)", ";", "KASSERT(x, (\"x\"));")


def random_lines(rng, n):
    return [" ".join(rng.choice(WORDS) for _ in range(rng.randrange(0, 4)))
            for _ in range(n)]


def random_edit(rng, a):
    b = list(a)
    for _ in range(rng.randrange(0, 6)):
        pos = rng.randrange(len(b) + 1)
        how = rng.randrange(4)
        if how == 0:
            b[pos:pos] = random_lines(rng, rng.randrange(1, 4))
        elif how == 1:
            del b[pos:pos + rng.randrange(1, 4)]
        elif how == 2 and pos < len(b):
            b[pos] = b[pos] + " /* changed */"
        else:
            b[pos:pos + rng.randrange(0, 3)] = random_lines(
                rng, rng.randrange(0, 3))
    return b


class PatchMapFuzzTest(FuzzCase):

    def test_line_map_agrees_with_difflib(self):
        def generate(rng):
            a = random_lines(rng, rng.randrange(0, 40))
            return a, random_edit(rng, a), rng.randrange(0, 4)

        def run(item):
            a, b, context = item
            text = "\n".join(difflib.unified_diff(
                a, b, "a/sys/kern/f.c", "b/sys/kern/f.c", n=context,
                lineterm=""))
            maps = patchmap.parse(text)
            if a == b:
                self.assertEqual(maps, {})
                return
            m = maps["sys/kern/f.c"]
            want = {}
            ops = difflib.SequenceMatcher(None, a, b).get_opcodes()
            for tag, i1, i2, j1, j2 in ops:
                for k in range(i2 - i1):
                    want[i1 + k + 1] = j1 + k + 1 if tag == "equal" else None
            for old in range(1, len(a) + 1):
                new = m(old)
                self.assertEqual(new, want[old], (old, text))
                if new is not None:
                    self.assertEqual(a[old - 1], b[new - 1])
                else:
                    self.assertIn(old, m.touched)
            # Lines next to an insertion count as touched; others do not.
            for tag, i1, i2, j1, j2 in ops:
                if tag == "insert":
                    for old in (i1, i1 + 1):
                        if 1 <= old <= len(a):
                            self.assertIn(old, m.touched)
            far = set(range(1, len(a) + 1))
            for tag, i1, i2, j1, j2 in ops:
                if tag != "equal":
                    far -= set(range(i1, i2 + 2))
            self.assertFalse(far & m.touched, text)
            # The reverse diff maps back onto equal lines.
            rtext = "\n".join(difflib.unified_diff(
                b, a, "a/sys/kern/f.c", "b/sys/kern/f.c", n=context,
                lineterm=""))
            r = patchmap.parse(rtext)["sys/kern/f.c"]
            for new in range(1, len(b) + 1):
                if r(new) is not None:
                    self.assertEqual(b[new - 1], a[r(new) - 1])
        self.campaign("line map", generate, run, ())

    def test_damaged_diffs_and_sources(self):
        a = random_lines(random.Random(SEED), 30)
        b = random_edit(random.Random(SEED + 1), a) + ["end"]
        good = "\n".join(difflib.unified_diff(a, b, "a/f.c", "b/f.c",
                                              lineterm=""))

        def generate(rng):
            t = list(good)
            for _ in range(rng.randrange(1, 8)):
                pos = rng.randrange(len(t) + 1)
                how = rng.randrange(4)
                if how == 0:
                    t[pos:pos + rng.randrange(1, 20)] = []
                elif how == 1:
                    t[pos:pos] = rng.choice(("@@ -", "\n", "+", "-", " ",
                                             "999999999", ",0 ", "+++ ",
                                             "--- ", "\\ No newline", "\0",
                                             "@@ -1,2 +1,2 @@\n"))
                elif how == 2 and pos < len(t):
                    t[pos] = chr(rng.randrange(1, 0x250))
                else:
                    t[pos:pos] = t[pos:pos + rng.randrange(1, 60)]
            return "".join(t)

        def run(text):
            for strip in (0, 1, 3):
                for path, m in patchmap.parse(text, strip).items():
                    for line in (0, 1, 2, 17, 10 ** 9):
                        m(line)
                    patchmap.LineContext(m, text).in_untouched_function(3)
            for name, (first, last) in patchmap.function_extents(
                    text).items():
                self.assertTrue(1 <= first <= last <=
                                len(text.splitlines()), (name, first, last))
        self.campaign("damaged diff", generate, run, (ValueError,))


class ScriptFuzzTest(FuzzCase):

    def test_vm_scripts(self):
        tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, tmp, True)
        parts = ("@include", "@module", "@expect", "@expect-rc", "@reboot",
                 "@fuzz", "@timeout", "7", "-1",
                 "a.vm", "b.vm", "c.vm", "x.patch", "name", "echo hi", "#",
                 " ", "\t", "0", "../a.vm", "@", "\\")

        def generate(rng):
            files = {}
            for name in ("a.vm", "b.vm", "c.vm"):
                files[name] = "\n".join(
                    " ".join(rng.choice(parts)
                             for _ in range(rng.randrange(0, 4)))
                    for _ in range(rng.randrange(0, 8))) + "\n"
            return files

        def run(files):
            for name, text in files.items():
                with open(os.path.join(tmp, name), "w") as fh:
                    fh.write(text)
            fuzz = []
            items, mods = vm.parse_script(os.path.join(tmp, "a.vm"),
                                          fuzz=fuzz)
            for label, line in items:
                self.assertRegex(label, r"^[abc]\.vm:\d+$")
                self.assertFalse(line.strip().startswith(("@include",
                                                          "@module",
                                                          "@fuzz")))
                if line.strip().startswith("@timeout"):
                    self.assertRegex(line.strip(), r"^@timeout\s+\d+$")
            for name, patch in mods:
                self.assertTrue(name and os.path.isabs(patch))
            for name, count, seed in fuzz:
                self.assertTrue(name and count >= 0 and seed >= 0)
        # A missing include or a malformed @module ends the run with a
        # message (OSError, SystemExit); recursion must not.
        self.campaign("vm script", generate, run, (OSError, SystemExit))

    def test_b10_workaround(self):
        script = os.path.join(ROOT, "tools", "b10-workaround.sh")
        import test_b10_workaround as tb
        base = tb.SYNTH
        tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, tmp, True)

        def generate(rng):
            lines = base.splitlines()
            for _ in range(rng.randrange(1, 5)):
                pos = rng.randrange(len(lines))
                how = rng.randrange(4)
                if how == 0:
                    del lines[pos]
                elif how == 1:
                    lines.insert(pos, rng.choice(lines))
                elif how == 2:
                    lines[pos] = lines[pos][:rng.randrange(
                        len(lines[pos]) + 1)]
                else:
                    lines[pos] = lines[pos].replace(
                        rng.choice(("kthread_add", "SI_SUB_KLD", "(", ";",
                                    "kpatch_init")), rng.choice(("", "x")))
                if not lines:
                    lines = [""]
            return "\n".join(lines) + "\n"

        def run(text):
            src = os.path.join(tmp, "src")
            path = os.path.join(src, "sys", "kern", "kern_kpatch.c")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)

            def call(*args):
                p = subprocess.run(["sh", script] + list(args),
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT)
                return p.returncode
            present = call("check", path)
            self.assertIn(present, (0, 1))
            rc = call("apply", src)
            self.assertIn(rc, (0, 2))
            with open(path) as fh:
                after = fh.read()
            if rc == 2 or present == 1:
                self.assertEqual(after, text)       # left alone
            else:
                self.assertEqual(call("check", path), 1)    # worked around
                self.assertEqual(after.count("\tkthread_add("),
                                 text.count("\tkthread_add("))
                self.assertEqual(call("apply", src), 0)     # idempotent
                with open(path) as fh:
                    self.assertEqual(fh.read(), after)
        self.campaign("b10", generate, run, (), n=max(1, N // 10))


if __name__ == "__main__":
    unittest.main()
