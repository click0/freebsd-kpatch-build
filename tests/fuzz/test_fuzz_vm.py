"""test_fuzz_vm.py — the fuzz run of the kernel side, checked on the host (kpatch-build)

fuzzmod.py damages patch modules for the run in a VM (fuzz.vm,
fuzz-guest.sh): its mutants are repeatable, stay inside what that run
may change, and are sorted into the right kinds.  fuzz-guest.sh is run
with stand-ins for the guest's tools, and fuzz.vm is checked for what it
asks of the VM driver.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
import fuzzmod  # noqa: E402
import test_arm64  # noqa: E402
import test_pipeline as tp  # noqa: E402
import vm  # noqa: E402
from kpb import diff, elf, extract, kernel, module  # noqa: E402

RK = os.path.join(fuzzlib.TESTS, "realkernel")


class ModuleMutantTest(unittest.TestCase):
    """fuzzmod.py: the damaged modules for the VM run."""

    @classmethod
    def setUpClass(cls):
        tp.PipelineTest.setUpClass()
        cls.tmp = tp.PipelineTest.tmp
        helper = tp.PipelineTest("test_native_module")
        ex, cls.ko = helper.build_native_module("mutants",
                                                ["fix_a", "fix_b"])
        module.finalize(cls.ko, [r.local_name
                                 for r in module.reloc_order([ex])])
        # A second seed, with hooks for a module.
        helper2 = tp.PipelineTest("test_native_module")
        ex2, cls.hooked_ko = helper2.build_native_module(
            "mutants_hooked", obj_hooks={
                "demo.ko": {"coming": "demo_up", "going": "demo_down",
                            "check": "demo_check"},
                "more.ko": {"going": "demo_down"}})
        module.finalize(cls.hooked_ko, [r.local_name
                                        for r in module.reloc_order([ex2])])
        # A third, whose set is switched thread by thread.
        helper3 = tp.PipelineTest("test_native_module")
        ex3, cls.stubs_ko = helper3.build_native_module("mutants_stubs",
                                                        per_thread=True)
        module.finalize(cls.stubs_ko, [r.local_name
                                       for r in module.reloc_order([ex3])])
        # A fourth, which carries the record of a DTrace SDT probe site
        # of its new code.
        text = tp.SDT_SRC.replace("demo_first", "demo_handler").replace(
            "demo_sink", "demo_switch").replace("sdt_demo_probe",
                                                "demo_unchanged")
        objs = []
        for tag, n in (("orig", 1), ("patched", 2)):
            d = os.path.join(cls.tmp, "mutants-sdt-" + tag)
            os.makedirs(d)
            src = os.path.join(d, "sdt.c")
            with open(src, "w") as fh:
                fh.write(text % (n, "DEMO_PROBE();"))
            tp.sh([tp.CC, "-c"] + tp.KFLAGS + tp.SPLIT +
                  [src, "-o", src[:-2] + ".o"])
            objs.append(diff.ObjInfo(src[:-2] + ".o"))
        helper4 = tp.PipelineTest("test_native_module")
        ex4 = extract.extract(diff.diff_objects(*objs), objs[1],
                              helper4.kimg, 0,
                              os.path.join(cls.tmp, "mutants-sdt.o"))
        assert (ex4.errors, ex4.probe_sites) == ([], 1), ex4.errors
        helper4.run_extract = lambda: ex4
        _ex, cls.sites_ko = helper4.build_native_module("mutants_sites")
        module.finalize(cls.sites_ko, [r.local_name
                                       for r in module.reloc_order([ex4])])
        cls.out = os.path.join(cls.tmp, "mutants-out")
        cls.lines = fuzzmod.write_mutants(cls.ko, cls.out, max(fuzzlib.N, 300), fuzzlib.SEED)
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
        self.assertEqual(len(self.lines), max(fuzzlib.N, 300))
        names = [line.split()[0] for line in self.lines]
        self.assertEqual(len(set(names)), len(names))
        for name, kind, what, data in self.entries():
            self.assertRegex(name, r"^[eklr]\d{4}\.ko$")  # 8.3 for msdosfs
            self.assertEqual(name[0], kind)
            self.assertTrue(what)
            self.assertNotEqual(data, self.data, name)
        self.assertEqual(len({d for _n, _k, _w, d in self.entries()}),
                         len(names))

    def test_repeatable(self):
        again = os.path.join(self.tmp, "mutants-again")
        self.assertEqual(fuzzmod.write_mutants(self.ko, again, 40, fuzzlib.SEED),
                         self.lines[:40])
        for line in self.lines[:40]:
            name = line.split()[0]
            with open(os.path.join(again, name), "rb") as a, \
                    open(os.path.join(self.out, name), "rb") as b:
                self.assertEqual(a.read(), b.read(), name)
        other = os.path.join(self.tmp, "mutants-other")
        self.assertNotEqual(
            fuzzmod.write_mutants(self.ko, other, 40, fuzzlib.SEED + 1),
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
                    pm.marked, pm.version, pm.build_id, pm.replaces)
        ref = module.PatchModule(self.ko)
        self.addCleanup(ref.elf.close)
        seed = fuzzmod.Seed(self.ko)
        ignored = seed.unread()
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
        # At a marked symbol, which gives an address outside the module
        # or 0; at symbols that keep the value the file gives them.
        self.assertEqual(kind((rela + 8, "<Q", info(seed.marked[0]))), "r")
        for sym in self.kept_values(seed, ref):
            self.assertEqual(kind((rela + 8, "<Q", info(sym))), "r")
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

    def kept_values(self, seed, ref):
        """Symbols whose value the kernel's linker leaves as it is, 0
        here: a file's, and the one of a section it does not load."""
        file_sym = [s.index for s in ref.symbols
                    if s.type == elf.STT_FILE][0]
        self.assertEqual(seed.symbols[file_sym], (elf.SHN_ABS, 0, False))
        sec_sym = [s.index for s in ref.symbols
                   if s.type == elf.STT_SECTION and
                   ref.sec(s.shndx).name == ".llvm_addrsig"][0]
        self.assertFalse(ref.sec(ref.symbols[sec_sym].shndx).is_alloc)
        self.assertEqual(ref.symbols[sec_sym].value, 0)
        self.assertIsNone(seed.sizes[ref.symbols[sec_sym].shndx])
        return file_sym, sec_sym

    def test_hooks_for_a_module(self):
        # The same for the hooks of a set for a module, which are read
        # only when the list of them is read as far as their record.
        seed = fuzzmod.Seed(self.hooked_ko)
        pm = module.PatchModule(self.hooked_ko)
        self.addCleanup(pm.elf.close)
        self.assertEqual([(r["obj"], r["coming"], r["going"])
                          for r in pm.objhooks],
                         [("demo.ko", "demo_up", "demo_down"),
                          ("more.ko", None, "demo_down")])
        size, f = module.LAYOUT["objhook"]
        base = [sec.offset + off for k, sec, off in pm.spans
                if k == "objhook"]
        self.assertEqual(base[1] - base[0], size)
        places = [b + f[h] for b in base for h in module.OBJHOOK_NAMES]
        self.assertEqual([p for p, hook in seed.code if hook][-6:-2], places)
        # The one that can refuse is in a list of its own.
        (check, cancel), = [
            [sec.offset + off + module.LAYOUT["objcheck"][1][h]
             for h in module.OBJCHECK_NAMES]
            for k, sec, off in pm.spans if k == "objcheck"]
        self.assertEqual([p for p, hook in seed.code if hook][-2:],
                         [check, cancel])
        entry = {}
        for off, (toff, _size) in seed.relas:
            entry[toff + struct.unpack_from("<Q", seed.data, off)[0]] = off
        self.assertNotIn(places[2], entry)      # more.ko has no coming()
        self.assertNotIn(cancel, entry)
        self.assertEqual(seed.reached[check],
                         [entry[check - module.LAYOUT["objcheck"][1]
                                ["check"]]])
        self.assertEqual(seed.reached[places[0]], [entry[base[0]]])
        self.assertEqual(seed.reached[places[3]],
                         [entry[base[0]], entry[base[1]]])

        def kind(*changes):
            buf = bytearray(seed.data)
            for off, fmt, value in changes:
                struct.pack_into(fmt, buf, off, value)
            return fuzzmod.classify(seed, bytes(buf))

        self.assertEqual(kind(), "e")
        # The end of the one list says nothing about the other.
        self.assertEqual(kind((entry[check] + 16, "<q", 1),
                              (entry[base[0]] + 16, "<q", 1)), "r")
        for place in (places[0], places[1], places[3]):
            self.assertEqual(kind((entry[place] + 16, "<q", 1)), "r")
            # Without its relocation the hook is none: allowed.
            self.assertEqual(kind((entry[place], "<Q", 2 * size + 8)), "l")
        # A relocation put on the hook that is none.
        self.assertEqual(kind((entry[base[0] + f["obj"]], "<Q",
                               size + f["coming"])), "r")
        # The list may end before the record: nothing is certain then.
        going = entry[places[3]]
        self.assertEqual(kind((going + 16, "<q", 1),
                              (entry[base[1]], "<Q", 2 * size + 8)), "l")
        self.assertEqual(kind((going + 16, "<q", 1),
                              (entry[base[0]] + 16, "<q", 1)), "l")
        self.assertEqual(kind((entry[places[0]] + 16, "<q", 1),
                              (entry[base[1]] + 16, "<q", 1)), "r")
        # A hook at a symbol that keeps the value 0 of the file is no
        # hook, which is allowed; with an addend it is not a function.
        ref = elf.ElfFile(self.hooked_ko)
        self.addCleanup(ref.close)

        def info(sym):
            return sym << 32 | 1

        for sym in self.kept_values(seed, ref):
            self.assertEqual(kind((going + 8, "<Q", info(sym))), "l")
            self.assertEqual(kind((going + 8, "<Q", info(sym)),
                                  (going + 16, "<q", 8)), "r")
        # 'k': a hook at a marked symbol, 0 until the module with that
        # symbol is loaded, and that alone.
        marked = info(seed.marked[0])
        self.assertEqual(sorted(seed.hook_relas),
                         sorted(entry[p] for p in places + [check]
                                if p in entry))
        for place in (places[0], places[1], places[3]):
            self.assertEqual(kind((entry[place] + 8, "<Q", marked)), "k")
        self.assertEqual(kind((going + 8, "<Q", marked),
                              (going + 16, "<q", 1)), "r")
        self.assertEqual(kind((going + 8, "<Q", marked),
                              (entry[places[0]] + 8, "<Q", marked)), "l")
        self.assertEqual(kind((going + 8, "<Q", marked),
                              (entry[base[0]] + 16, "<q", 1)), "l")
        self.assertEqual(kind((going + 8, "<Q", marked),
                              (seed.ignored[0][0], "<B", 0x55)), "l")
        # The mutants of such a module: every kind, the hooks included.
        out = os.path.join(self.tmp, "mutants-hooked-out")
        lines = fuzzmod.write_mutants(self.hooked_ko, out,
                                      max(fuzzlib.N, 300), fuzzlib.SEED)
        kinds = [line.split(" ", 2)[1] for line in lines]
        for k in "eklr":
            self.assertGreater(kinds.count(k), 0, k)
        self.assertIn("(a hook, marked)", "\n".join(lines))
        # One change alone is a 'k' when it is a hook's symbol, now a marked
        # one, whether m_hook() or m_symbol() made it.
        for line in lines:
            name, k, what = line.split(" ", 2)
            if ";" in what:
                continue
            m = re.match(r"relocation at (0x[0-9a-f]+): symbol \d+ -> (\d+)"
                         r"( \(a hook, marked\))?$", what)
            self.assertEqual(k == "k", m is not None and
                             int(m.group(1), 16) in seed.hook_relas and
                             int(m.group(2)) in seed.marked, line)

    def test_room_for_stubs(self):
        # The symbol of the room is damaged in a module that has one;
        # such a mutant is loaded or refused, never enabled.
        self.assertIsNone(fuzzmod.Seed(self.ko).stubs_sym)
        self.assertNotIn(module.STUBS_SYMBOL, "\n".join(self.lines))
        seed = fuzzmod.Seed(self.stubs_ko)
        ef = elf.ElfFile(self.stubs_ko)
        self.addCleanup(ef.close)
        self.assertEqual(ef.symbols[seed.stubs_sym].name,
                         module.STUBS_SYMBOL)
        out = os.path.join(self.tmp, "mutants-stubs-out")
        lines = fuzzmod.write_mutants(self.stubs_ko, out,
                                      max(fuzzlib.N, 300), fuzzlib.SEED)
        text = "\n".join(lines)
        for field in ("size", "value", "section", "st_info"):
            self.assertIn("%s: %s " % (module.STUBS_SYMBOL, field), text)
        flags = stubs = 0
        for line in lines:
            name, kind, what = line.split(" ", 2)
            if module.STUBS_SYMBOL in what:
                self.assertEqual(kind, "l", line)
                stubs += 1
            if kind != "e":
                continue
            # Enabled thread by thread, or all at once: the flag of the
            # set is among the fields that may change.
            pm = module.PatchModule(os.path.join(out, name))
            flags += not pm.sets[0]["flags"] & module.SET_PERTHREAD
            self.assertIsNotNone(pm.stubs, name)
            pm.elf.close()
        self.assertGreater(stubs, 5)
        self.assertGreater(flags, 0)

    def test_what_data_of_the_patch_point_to(self):
        # Such a symbol never becomes another one that there is: nothing
        # is damaged then, and the kernel follows the pointer.
        helper = tp.PipelineTest("test_native_module")
        ex, ko = helper.build_native_module("mutants_data")
        names = [r.local_name for r in module.reloc_order([ex])]
        src = ko[:-3] + "_own.c"
        with open(src, "w") as fh:
            fh.write("extern int parent, %s;\nint *own[2] = { &parent, "
                     "&%s };\n" % (names[0], names[0]))
        tp.sh([tp.CC, "-c"] + tp.KFLAGS + [src, "-o", src[:-2] + ".o"])
        tp.sh([tp.LD, "-r", "-o", ko[:-3] + "_own.ko", ko, src[:-2] + ".o"])
        module.finalize(ko[:-3] + "_own.ko", names)
        seed = fuzzmod.Seed(ko[:-3] + "_own.ko")
        self.assertEqual(fuzzmod.Seed(ko).in_data, set())
        ef = elf.ElfFile(ko[:-3] + "_own.ko")
        self.addCleanup(ef.close)
        self.assertEqual({ef.symbols[i].name for i in seed.in_data},
                         {"parent", names[0]})
        self.assertGreater(seed.nrelocs, 1)
        there = {True: set(), False: set()}
        rng = random.Random(1)
        for change in (fuzzmod.m_mark, fuzzmod.m_marked) * 300:
            m = re.match(r"symbol (\d+): .*reloc index (?:\d+ -> )?(\d+)$",
                         change(seed, bytearray(seed.data), rng))
            if m:
                there[int(m.group(1)) in seed.in_data].add(
                    int(m.group(2)) < seed.nrelocs)
        self.assertEqual(there, {True: {False}, False: {True, False}})

    def test_probe_sites(self):
        # The records of probe sites are damaged in a module that carries
        # them.  The kernel side reads them in every stop, so such a
        # mutant is one to enable; the probe of a record stays what it
        # was, for whatever else reads the set.
        self.assertEqual(fuzzmod.Seed(self.ko).sites, [])
        self.assertNotIn("probe site", "\n".join(self.lines))
        seed = fuzzmod.Seed(self.sites_ko)
        ref = elf.ElfFile(self.sites_ko)
        self.addCleanup(ref.close)
        sec = [s for s in ref.sections if s.name == fuzzmod.SITE_SECTION][0]
        self.assertEqual(seed.sites, [(sec.offset, fuzzmod.SITE_SIZE)])
        probe = [(r.offset, r.type, r.sym, r.addend)
                 for r in ref.relas_for(sec.index) if r.offset == 0]
        self.assertEqual(len(probe), 1)
        self.assertEqual(ref.symbols[probe[0][2]].name, "demo_unchanged")
        self.assertEqual(sorted(
            struct.unpack_from("<Q", seed.data, off)[0]
            for off, _target in seed.site_relas), [8, 16])
        own = set(range(sec.offset, sec.offset + sec.size))
        for off, _target in seed.site_relas:
            own.update(range(off, off + fuzzmod.RELA_SIZE))
        self.assertLessEqual(own, seed.unread())
        view = module.PatchModule(self.sites_ko)
        self.addCleanup(view.elf.close)
        out = os.path.join(self.tmp, "mutants-sites-out")
        lines = fuzzmod.write_mutants(self.sites_ko, out,
                                      max(fuzzlib.N, 300), fuzzlib.SEED)
        text = "\n".join(lines)
        for mark in ("list entry at", ": addend ", ": symbol ", ": offset ",
                     ": type "):
            self.assertRegex(text, "probe site: [^;\n]*" + mark)
        alone = 0
        for line in lines:
            name, kind, what = line.split(" ", 2)
            parts = what.split("; ")
            if not any(p.startswith("probe site: ") for p in parts):
                continue
            with open(os.path.join(out, name), "rb") as fh:
                data = fh.read()
            ef = elf.ElfFile(os.path.join(out, name))
            try:
                relas = [(r.offset, r.type, r.sym, r.addend)
                         for r in ef.relas_for(sec.index)]
            finally:
                ef.close()
            self.assertEqual([r for r in relas
                              if r[0] % fuzzmod.SITE_SIZE == 0], probe, line)
            for r in relas:
                self.assertEqual(r[0] % 8, 0, line)
                self.assertLessEqual(r[0] + 8, sec.size, line)
                self.assertIn(r[1], fuzzmod.RELA_TYPES, line)
            if all(p.startswith("probe site: ") for p in parts):
                alone += 1
                self.assertEqual(kind, "e", line)
                self.assertLessEqual({i for i in range(len(data))
                                      if data[i] != seed.data[i]}, own, line)
                pm = module.PatchModule(os.path.join(out, name))
                self.assertEqual((pm.sets, pm.relocs), (view.sets,
                                                        view.relocs), line)
                pm.elf.close()
        self.assertGreater(alone, 20)

    def test_probe_sites_of_a_module(self):
        # The same records in the set that only the kernel side reads:
        # there the probe of a record is damaged like the rest.
        with open(self.sites_ko, "rb") as fh:
            data = fh.read()
        old = fuzzmod.SITE_SECTION.encode() + b"\0"
        name = fuzzmod.OWN_SITE_SECTION.encode()
        self.assertEqual(name.decode(), extract.LIVEPATCH_SITES_SET)
        self.assertIn(old, data)
        ko = os.path.join(self.tmp, "mutants-own-sites.ko")
        with open(ko, "wb") as fh:
            fh.write(data.replace(old, name.ljust(len(old), b"\0")))
        seed = fuzzmod.Seed(ko)
        self.assertEqual(seed.sites, fuzzmod.Seed(self.sites_ko).sites)
        self.assertEqual(sorted(
            struct.unpack_from("<Q", seed.data, off)[0]
            for off, _target in seed.site_relas), [0, 8, 16])
        off = [o for o, _t in seed.site_relas
               if struct.unpack_from("<Q", seed.data, o)[0] == 0][0]
        out = os.path.join(self.tmp, "mutants-own-sites-out")
        lines = fuzzmod.write_mutants(ko, out, max(fuzzlib.N, 300),
                                      fuzzlib.SEED)
        changed = moved = 0
        for line in lines:
            name, kind, what = line.split(" ", 2)
            if not all(p.startswith("probe site: ")
                       for p in what.split("; ")):
                continue
            self.assertEqual(kind, "e", line)
            with open(os.path.join(out, name), "rb") as fh:
                got = fh.read()
            changed += got[off:off + fuzzmod.RELA_SIZE] != \
                seed.data[off:off + fuzzmod.RELA_SIZE]
            moved += any(
                struct.unpack_from("<Q", got, o)[0] == 0
                for o, _t in seed.site_relas if o != off)
        self.assertGreater(changed, 0)
        self.assertGreater(moved, 0)

    def test_command_line(self):
        out = os.path.join(self.tmp, "mutants-cli")
        script = os.path.join(HERE, "fuzzmod.py")
        res = subprocess.run([sys.executable, script, "--count", "5",
                              "--seed", "3", self.ko, out],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertRegex(res.stdout, r"5 mutants in .* \(seed 3\), \d+ of "
                         r"them to enable, \d+ to be refused, "
                         r"\d+ once their module is loaded")
        self.assertEqual(len(os.listdir(out)), 6)
        res = subprocess.run([sys.executable, script, script, out],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True)
        self.assertEqual(res.returncode, 1)
        self.assertRegex(res.stderr, r"^fuzzmod\.py: .*\n$")



@unittest.skipUnless(test_arm64.can_build(), "needs clang and ld.lld for "
                     "aarch64")
class Arm64MutantTest(unittest.TestCase):
    """The mutants of a patch module that is a shared object: one for a
    module, with hooks and with a site of a probe that module defines."""

    BASE = 1 << 40                          # where it is loaded
    EXTERNAL, MARKED = 1 << 60, 1 << 61     # what other files give

    @classmethod
    def setUpClass(cls):
        cls.built = test_arm64.Arm64ModuleTest
        cls.built.setUpClass()
        try:
            helper = cls.built("test_a_patch_for_it")
            m = kernel.ModuleImage(helper.ko)
            with open(os.path.join(test_arm64.FIX, "module_patched",
                                   "mod_main.c")) as fh:
                new = fh.read()
            exs = [helper.extract("mod_main.c", new, m, "mut1"),
                   helper.extract("mod_probe.c", test_arm64.PROBE %
                                  (2, "DEMO_PROBE();"), m, "mut2")]
            hooks = helper.compile(
                "mut", "hooks.c", "void demo_up(void);\nvoid demo_up(void)"
                " { }\nvoid demo_down(void);\nvoid demo_down(void) { }\n",
                test_arm64.MFLAGS)
            cls.ko = test_arm64.Arm64Test.link(
                helper, "mut", exs, more=[hooks], obj_hooks={
                    "demo.ko": {"coming": "demo_up", "going": "demo_down"}})
            cls.seed = fuzzmod.Seed(cls.ko)
            cls.out = os.path.join(helper.tmp, "mutants")
            cls.lines = fuzzmod.write_mutants(
                cls.ko, cls.out, max(fuzzlib.N, 300), fuzzlib.SEED)
        except BaseException:
            cls.built.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.built.tearDownClass()

    def entries(self):
        for line in self.lines:
            name, kind, what = line.split(" ", 2)
            with open(os.path.join(self.out, name), "rb") as fh:
                yield kind, what, fh.read()

    def loaded(self, ef, data):
        """Address -> what the kernel's linker writes there."""
        res = {}
        off, size = ef.dynsym.offset, ef.dynsym.size
        syms = [struct.unpack_from("<IBBHQQ", data, o)
                for o in range(off, off + size, 24)]
        for sec in ef.sections:
            if sec.type != elf.SHT_RELA:
                continue
            for o in range(sec.offset, sec.offset + sec.size, 24):
                at, info, addend = struct.unpack_from("<QQq", data, o)
                rtype = info & 0xFFFFFFFF
                self.assertIn(rtype, fuzzmod.RELA_TYPES_ARM64)
                if rtype == fuzzmod.R_RELATIVE:
                    res[at] = self.BASE + addend
                elif rtype:
                    _n, _i, _o, shndx, value, _s = syms[info >> 32]
                    if shndx == module.SHN_FREEBSD_KPATCH:
                        value = self.MARKED
                    elif shndx == elf.SHN_UNDEF:
                        value = self.EXTERNAL
                    else:
                        value += self.BASE
                    res[at] = value + addend
        return res

    def test_the_seed(self):
        seed = self.seed
        self.assertTrue(seed.linked)
        ef = elf.ElfFile(self.ko)
        self.addCleanup(ef.close)
        # Every record section is found, with its relocations.
        self.assertEqual({n for n, _o, _s in seed.records},
                         {s.name for s in ef.sections
                          if s.name in fuzzmod.RECORD_SECTIONS})
        self.assertTrue(seed.sites and seed.site_relas)
        self.assertEqual(len(seed.hook_relas), 2)
        self.assertEqual(ef.dynsymbols[seed.info_sym].name,
                         module.METADATA_SYMBOL)
        self.assertEqual({ef.dynsymbols[i].name for i in seed.marked},
                         set(module.PatchModule(self.ko).marked))

    def test_mutants(self):
        ef = elf.ElfFile(self.ko)
        self.addCleanup(ef.close)
        seed = self.seed
        orig = self.loaded(ef, seed.data)
        starts = {self.BASE + s.value for s in ef.symbols
                  if s.type == elf.STT_FUNC and s.defined}
        # Where a mutant may differ, and where a relocation may write.
        spans = [(s.offset, s.size) for s in ef.sections if s.name in
                 fuzzmod.RECORD_SECTIONS + fuzzmod.SITE_SECTIONS]
        spans += [(ef.dynsym.offset, ef.dynsym.size)]
        spans += [(off, 24) for off, _t in seed.relas + seed.site_relas]
        spans += [(off, size + 1) for off, size in seed.strings]
        may = set()
        for off, size in spans:
            may.update(range(off, off + size))
        records = [(s.addr, s.addr + s.size) for s in ef.sections if s.name in
                   fuzzmod.RECORD_SECTIONS + fuzzmod.SITE_SECTIONS]
        where = {}                      # file offset of a record -> address
        for s in ef.sections:
            if s.name in fuzzmod.RECORD_SECTIONS:
                where.update((s.offset + i, s.addr + i)
                             for i in range(0, s.size, 8))
        kinds = []
        for kind, what, data in self.entries():
            kinds.append(kind)
            self.assertEqual(len(data), len(seed.data))
            self.assertLessEqual({i for i in range(len(data))
                                  if data[i] != seed.data[i]}, may, what)
            now = self.loaded(ef, data)
            for at in set(now) - set(orig):
                self.assertEqual(at % 8, 0, what)
                self.assertTrue(any(lo <= at <= hi - 8
                                    for lo, hi in records), what)
            code = [(now.get(where[p], 0), hook) for p, hook in seed.code]
            bad = [v for v, hook in code
                   if v not in starts and (v or not hook)]
            if kind == "e":
                self.assertEqual(code, [(orig.get(where[p], 0), hook)
                                        for p, hook in seed.code], what)
            elif kind in "rk":
                self.assertTrue(bad, what)
                self.assertEqual(kind == "k", bad == [self.MARKED] and
                                 "a hook, marked" in what, what)
        self.assertGreater(kinds.count("e"), len(kinds) // 20)
        self.assertGreater(kinds.count("l"), len(kinds) // 2)
        self.assertIn("r", kinds)

    def test_what_must_be_refused(self):
        seed = self.seed
        by_place = {seed.place(seed.data, off, toff): off
                    for off, (toff, _s) in seed.relas}
        rela = by_place[[p for p, hook in seed.code if not hook][0]]
        hook = seed.hook_relas[0]
        info, addend = struct.unpack_from("<Qq", seed.data, rela + 8)
        self.assertEqual(info, fuzzmod.R_RELATIVE)

        def kind(off, info, addend):
            buf = bytearray(seed.data)
            struct.pack_into("<Qq", buf, off + 8, info, addend)
            return fuzzmod.classify(seed, bytes(buf))

        def by_symbol(sym):
            return sym << 32 | fuzzmod.R_ABS64
        marked, undefined = seed.marked[0], seed.undefined[0]
        self.assertEqual(kind(rela, info, addend), "e")
        self.assertEqual(kind(rela, info, addend + 4), "r")
        self.assertEqual(kind(rela, info, 0), "r")
        self.assertEqual(kind(rela, info, -8), "l")
        self.assertEqual(kind(rela, 0, addend), "l")    # not judged
        self.assertEqual(kind(rela, by_symbol(marked), 0), "r")
        self.assertEqual(kind(rela, by_symbol(undefined), 0), "r")
        self.assertEqual(kind(rela, by_symbol(seed.info_sym), 0), "r")
        self.assertEqual(kind(hook, by_symbol(marked), 0), "k")
        self.assertEqual(kind(hook, by_symbol(marked), 8), "r")
        self.assertEqual(kind(hook, info, addend), "l")     # another function


class FuzzScriptTest(unittest.TestCase):
    """fuzz.vm: what it asks of vm.py and run-cycle.sh."""

    def test_fuzz_script(self):
        fuzz = []
        items, mods = vm.parse_script(os.path.join(HERE, "fuzz.vm"), fuzz=fuzz)
        declared = [m[0] for m in mods]
        self.assertEqual(declared, ["hostname_tag", "nanosleep_edom",
                                    "dctcp_shift", "host_pt", "priv_note",
                                    "own_probes", "pt_hold", "mod_data",
                                    "mod_methods"])
        # Two are switched thread by thread: they have room for stubs,
        # behind a symbol that is damaged too, and their sets go through
        # stubs.
        self.assertEqual([m[0] for m in mods if "--per-thread" in m],
                         ["host_pt", "pt_hold"])
        # One of them names the sets it replaces: that list is read by
        # the kernel side too, and damaged with the rest.
        # So does the list of its states.
        self.assertEqual([m[2:] for m in mods if "--replace-set" in m],
                         [("--replace-set", "hostname_tag", "--replace-set",
                           "no_such_set", "--state", "limit=2", "--state",
                           "form")])
        # The last two change static data: another list, with the values,
        # or with a class of drivers and its new table of methods.
        self.assertEqual([m[0] for m in mods if "--change-data" in m],
                         ["mod_data", "mod_methods"])
        # The patch for a module has hooks for it: one more list.
        self.assertEqual([m[0] for m in mods if "--obj-coming" in m and
                          "--obj-going" in m and "--hooks" in m],
                         ["dctcp_shift"])
        self.assertEqual([f[0] for f in fuzz], declared)
        lines = [line for _label, line in items]
        for name, _count, _seed in fuzz:
            # the mutants of each module are run, with room to finish
            run = [i for i, line in enumerate(lines)
                   if "fuzz-guest.sh /mnt/fuzz/%s %s " % (name, name) in line]
            # (those of a patch for a module twice: the module loaded
            # before them, and after each of them)
            target = {"dctcp_shift": "cc_dctcp",
                      "own_probes": "kpbmod",
                      "pt_hold": "kpbmod",
                      "mod_data": "kpbmod",
                      "mod_methods": "kpbmod"}.get(name)
            self.assertEqual(len(run), 2 if target else 1, name)
            for i in run:
                self.assertRegex(lines[i - 1], r"^@timeout \d{4}$")
                self.assertEqual(lines[i + 1], "@expect-rc 0")
                self.assertRegex(lines[i + 2],
                                 r"^@expect FUZZ: %s: .* 0 bad$" % name)
            if target:
                self.assertEqual([lines[i].endswith(" " + target)
                                  for i in run], [False, True])
        # The module patch has mutants whose hook takes its address from
        # the module; the script looks for them, and for the message of
        # the check that keeps the module out.
        look = [i for i, line in enumerate(lines)
                if line.startswith("grep -c ") and
                line.endswith(" /mnt/fuzz/dctcp_shift/index")]
        self.assertEqual(len(look), 1)
        pattern = lines[look[0]].split("'")[1]
        self.assertTrue(re.search(pattern, "k0083.ko k relocation at "
                                  "0x2540: symbol 26 -> 29 (a hook, marked)"))
        self.assertFalse(re.search(pattern, "l0084.ko l relocation at "
                                   "0x2540: symbol 26 -> 29 (a hook, marked);"
                                   " relocation at 0x2528: addend 0 -> 1"))
        self.assertEqual(lines[look[0] + 1], r"@expect (?m)^[1-9]\d*\s*$")
        said = [i for i, line in enumerate(lines)
                if "is not a function of the module'" in line]
        self.assertEqual(len(said), 1)
        self.assertGreater(said[0], [i for i, line in enumerate(lines)
                                     if line.endswith(" cc_dctcp")][0])
        with open(os.path.join(fuzzlib.ROOT, "kernel", "sys", "kern",
                               "kern_livepatch.c")) as fh:
            source = " ".join(fh.read().replace('"', " ").split())
        self.assertIn("set %s: hook for %s is not a function of the module",
                      source)
        # No other script asks for mutants: the suites stay short.
        for name in sorted(os.listdir(RK)):
            if name.endswith(".vm"):
                fuzz = []
                vm.parse_script(os.path.join(RK, name), fuzz=fuzz)
                self.assertEqual(fuzz, [], name)


STUBS = {
    "kldload": """#!/bin/sh
echo "kldload $(basename "$1")" >> "$STATE/log"
if [ "$1" = target ]; then	# the module a patch is for
	grep -q keepout "$STATE/current" && exit 1
	touch "$STATE/target"
	exit 0
fi
grep -q refuse "$1" && { echo "kldload: cannot load $1" >&2; exit 1; }
cp "$1" "$STATE/current"
""",
    "kldunload": """#!/bin/sh
echo "kldunload $1" >> "$STATE/log"
if [ "$1" = target ]; then
	grep -q holds "$STATE/current" && exit 1
	rm -f "$STATE/target"
	exit 0
fi
grep -q stuck "$STATE/current" && exit 1
rm -f "$STATE/current"
""",
    "sysctl": """#!/bin/sh
echo "sysctl $*" >> "$STATE/log"
case "$1" in
*.enable=1) ! grep -q busy "$STATE/current" || exit 1
	touch "$STATE/enabled" ;;
*.enable=0) ! grep -q nodisable "$STATE/current" || exit 1
	rm -f "$STATE/enabled" ;;
-n)	# a switch thread by thread: 'slow' takes two looks to complete,
	# 'open' never does
	if grep -q open "$STATE/current"; then
		echo "demo: enabling, scan 9, 1 thread(s) to go"
	elif grep -q slow "$STATE/current" && [ ! -e "$STATE/looked2" ]; then
		echo "demo: enabling, scan 1, 1 thread(s) to go"
		[ ! -e "$STATE/looked" ] || touch "$STATE/looked2"
		touch "$STATE/looked"
	fi ;;
esac
exit 0
""",
}


TRANSITION = "sysctl -n kern.patch.transition"


class FuzzGuestTest(unittest.TestCase):
    """fuzz-guest.sh, with stand-ins for the guest's tools:
    a 'module' is a text file whose words say how it behaves."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-guest.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        self.state = os.path.join(self.tmp, "state")
        self.dir = os.path.join(self.tmp, "mutants")
        for d in (self.bin, self.state, self.dir):
            os.makedirs(d)
        for name, text in STUBS.items():
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write(text)
            os.chmod(p, 0o755)

    def run_guest(self, mutants, check=None, module=None):
        """mutants: (file, kind, behaviour words).  Returns (exit status,
        output lines, what the stand-ins were asked to do)."""
        with open(os.path.join(self.dir, "index"), "w") as index:
            for name, kind, words in mutants:
                with open(os.path.join(self.dir, name), "w") as f:
                    f.write(words + "\n")
                index.write("%s %s changed %s; and more\n" % (name, kind,
                                                             words))
        log = os.path.join(self.state, "log")
        if os.path.exists(log):
            os.unlink(log)
        argv = ["sh", os.path.join(HERE, "fuzz-guest.sh"),
                self.dir, "demo"] + ([check] if check else []) + (
                    [module] if module else [])
        env = dict(os.environ, STATE=self.state,
                   PATH=self.bin + os.pathsep + os.environ["PATH"])
        res = subprocess.run(argv, env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(res.stderr, "")
        with open(log) as f:
            return res.returncode, res.stdout.splitlines(), f.read()

    def test_counts(self):
        rc, out, log = self.run_guest([
            ("e0001.ko", "e", "fine"),
            ("l0002.ko", "l", "refuse"),
            ("l0003.ko", "l", "fine"),
            ("e0004.ko", "e", "busy"),
            ("e0005.ko", "e", "refuse"),
            ("r0006.ko", "r", "refuse"),
        ], 'test -f "$STATE/enabled"')
        self.assertEqual(out, ["FUZZ: demo: 6 mutants, 3 loaded, 3 refused, "
                               "1 enabled, 1 busy, 0 bad"])
        self.assertEqual(rc, 0)
        self.assertEqual(log.splitlines(), [
            "kldload e0001.ko", "sysctl kern.patch",
            "sysctl kern.patch.demo.enable=1", TRANSITION,
            "sysctl kern.patch.demo.enable=0", TRANSITION,
            "kldunload e0001.ko",
            "kldload l0002.ko",
            # loaded, read, unloaded: never enabled
            "kldload l0003.ko", "sysctl kern.patch", "kldunload l0003.ko",
            "kldload e0004.ko", "sysctl kern.patch",
            "sysctl kern.patch.demo.enable=1", "kldunload e0004.ko",
            "kldload e0005.ko", "kldload r0006.ko"])
        self.assertFalse(os.path.exists(os.path.join(self.state,
                                                     "current")))

    def test_without_a_check(self):
        rc, out, _log = self.run_guest([("e0001.ko", "e", "fine")])
        self.assertEqual((rc, out), (0, [
            "FUZZ: demo: 1 mutants, 1 loaded, 0 refused, 1 enabled, 0 busy, "
            "0 bad"]))

    def test_switch_thread_by_thread(self):
        # The guest waits for a switch that goes on after the write, and
        # reports one that never completes.
        rc, out, log = self.run_guest([("e0001.ko", "e", "slow")],
                                      'test -f "$STATE/enabled"')
        self.assertEqual((rc, out), (0, [
            "FUZZ: demo: 1 mutants, 1 loaded, 0 refused, 1 enabled, 0 busy, "
            "0 bad"]))
        self.assertEqual(log.splitlines(), [
            "kldload e0001.ko", "sysctl kern.patch",
            "sysctl kern.patch.demo.enable=1"] + [TRANSITION] * 3 + [
            "sysctl kern.patch.demo.enable=0", TRANSITION,
            "kldunload e0001.ko"])
        os.environ["FUZZ_SETTLE"] = "2"
        self.addCleanup(os.environ.pop, "FUZZ_SETTLE")
        rc, out, log = self.run_guest([("e0001.ko", "e", "open")])
        self.assertEqual((rc, out), (1, [
            "FUZZ: e0001.ko: the switch stays open (changed open; and more)",
            "FUZZ: demo: 1 mutants, 1 loaded, 0 refused, 1 enabled, 0 busy, "
            "1 bad"]))
        self.assertEqual(log.splitlines().count(TRANSITION), 6)

    def test_misbehaving_mutants(self):
        rc, out, _log = self.run_guest([
            ("e0001.ko", "e", "fine"),
            ("e0002.ko", "e", "nodisable"),
            ("l0003.ko", "l", "stuck"),
            ("r0004.ko", "r", "fine"),
        ], "false")
        self.assertEqual(rc, 1)
        self.assertEqual(out, [
            "FUZZ: e0001.ko: check failed (changed fine; and more)",
            "FUZZ: e0002.ko: check failed (changed nodisable; and more)",
            "FUZZ: e0002.ko: cannot disable (changed nodisable; and more)",
            "FUZZ: l0003.ko: cannot unload (changed stuck; and more)",
            "FUZZ: r0004.ko: loaded, should be refused (changed fine; and "
            "more)",
            "FUZZ: demo: 4 mutants, 4 loaded, 0 refused, 2 enabled, 0 busy, "
            "5 bad"])
        # 'k' with everything loaded already: as 'r'.
        rc, out, log = self.run_guest([("k0001.ko", "k", "refuse"),
                                       ("k0002.ko", "k", "fine")])
        self.assertEqual((rc, out), (1, [
            "FUZZ: k0002.ko: loaded, should be refused (changed fine; and "
            "more)",
            "FUZZ: demo: 2 mutants, 1 loaded, 1 refused, 0 enabled, 0 busy, "
            "1 bad"]))
        self.assertNotIn("enable", log)

    def test_module_after_the_patch(self):
        rc, out, log = self.run_guest([
            ("e0001.ko", "e", "fine"),
            ("l0002.ko", "l", "keepout"),
            ("l0003.ko", "l", "fine"),
            ("e0004.ko", "e", "refuse"),
            ("k0005.ko", "k", "keepout"),
            ("k0006.ko", "k", "refuse"),
        ], 'test -f "$STATE/enabled" && test -f "$STATE/target"', "target")
        self.assertEqual(out, ["FUZZ: demo: 6 mutants, 4 loaded, 2 refused, "
                               "1 enabled, 0 busy, 2 times target kept out, "
                               "0 bad"])
        self.assertEqual(rc, 0)
        self.assertEqual(log.splitlines(), [
            # enabled before the module comes, disabled after it has gone
            "kldload e0001.ko", "sysctl kern.patch",
            "sysctl kern.patch.demo.enable=1", TRANSITION, "kldload target",
            "kldunload target", "sysctl kern.patch.demo.enable=0",
            TRANSITION, "kldunload e0001.ko",
            "kldload l0002.ko", "sysctl kern.patch", "kldload target",
            "kldunload l0002.ko",
            "kldload l0003.ko", "sysctl kern.patch", "kldload target",
            "kldunload target", "kldunload l0003.ko",
            "kldload e0004.ko",
            # loaded while its hook is none, and never enabled
            "kldload k0005.ko", "sysctl kern.patch", "kldload target",
            "kldunload k0005.ko",
            "kldload k0006.ko"])
        self.assertFalse(os.path.exists(os.path.join(self.state, "target")))

    def test_module_and_misbehaving_mutants(self):
        rc, out, _log = self.run_guest([
            ("e0001.ko", "e", "keepout"),
            ("e0002.ko", "e", "holds"),
            ("k0003.ko", "k", "fine"),
        ], 'test -f "$STATE/target"', "target")
        self.assertEqual(rc, 1)
        self.assertEqual(out, [
            "FUZZ: e0001.ko: target kept out (changed keepout; and more)",
            "FUZZ: e0002.ko: cannot unload target (changed holds; and more)",
            "FUZZ: k0003.ko: target let in (changed fine; and more)",
            "FUZZ: demo: 3 mutants, 3 loaded, 0 refused, 2 enabled, 0 busy, "
            "1 times target kept out, 3 bad"])


if __name__ == "__main__":
    unittest.main()
