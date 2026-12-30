"""test_units.py — error paths and corners of the tool, one at a time (kpatch-build)

The pipeline test follows the good path and the fuzz test throws damaged
input at the readers; this file names the remaining branches one by one:

  * kernel.py on small hand-made images: which kernel side an image
    carries, how a symbol is picked or refused, what each side's rules say;
  * module.py and meta.py: what finalize and the record writers refuse;
  * diff.py and extract.py: objects they cannot work with, symbols the
    kernel does not have;
  * build.py: commands that fail, the compiler check, buildpatch(8)
    lookup, and the whole 'build' command on a fake tree, the module
    stage included (tests/stubs/fakemake.py stands in for bsd.kmod.mk);
  * the command line: defaults, exit statuses, 'inspect' problems.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import argparse
import contextlib
import copy
import difflib
import fcntl
import io
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import test_pipeline as tp  # noqa: E402
from kpb import (build, cli, diff, elf, extract, hooks, meta,  # noqa: E402
                 module,
                 patchmap, x86)
from kpb import kernel  # noqa: E402
from kpb.kernel import KernelError, KernelImage  # noqa: E402

FAKEMAKE = "%s %s" % (sys.executable, os.path.join(HERE, "stubs",
                                                   "fakemake.py"))
FUNC, OBJECT = elf.STT_FUNC, elf.STT_OBJECT
LOCAL, GLOBAL = elf.STB_LOCAL, elf.STB_GLOBAL


def image(path, syms, etype=elf.ET_EXEC, comment=None,
          machine=elf.EM_X86_64, code=None):
    """A small ELF file: one .text and the symbols (name, value, size,
    type, binding[, 'undef']); e_type as asked."""
    w = elf.ElfWriter(machine)
    text = w.add_section(".text", elf.SHT_PROGBITS,
                         elf.SHF_ALLOC | elf.SHF_EXECINSTR,
                         code if code is not None else b"\x55" + bytes(63),
                         16)
    if comment is not None:
        w.add_section(".comment", elf.SHT_PROGBITS, 0, comment)
    for s in syms:
        name, value, size, stype, bind = s[:5]
        if len(s) > 5:
            w.add_symbol(name, value, size, bind, stype)
        else:
            w.add_symbol(name, value, size, bind, stype, section=text)
    w.write(path)
    with open(path, "r+b") as fh:
        fh.seek(16)
        fh.write(struct.pack("<H", etype))
    return path


def main(*argv):
    """(exit status, stdout, stderr) of the command line."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-unit.")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def path(self, name):
        return os.path.join(self.tmp, name)


class KernelImageTest(TmpCase):

    def test_not_a_kernel(self):
        with self.assertRaisesRegex(KernelError, "not a linked kernel"):
            KernelImage(image(self.path("rel"), [], etype=elf.ET_REL))

    def test_stripped_kernel(self):
        p = image(self.path("k"), [("f", 16, 8, FUNC, GLOBAL)])
        ef = elf.ElfFile(p)
        index = ef.symtab.index
        ef.close()
        with open(p, "r+b") as fh:
            data = bytearray(fh.read())
            shoff, = struct.unpack_from("<Q", data, 0x28)
            struct.pack_into("<I", data, shoff + index * 64 + 4,
                             elf.SHT_NULL)
            fh.seek(0)
            fh.write(data)
        with self.assertRaisesRegex(KernelError, "no .symtab"):
            KernelImage(p)

    def test_identity_without_notes(self):
        k = KernelImage(image(self.path("k"), [("f", 16, 8, FUNC, GLOBAL)]))
        self.assertIsNone(k.build_id)
        self.assertIsNone(k.build_id_hex)
        self.assertEqual(k.compiler_ids, [])
        self.assertEqual(k.compiler_versions(), set())

    def test_compiler_strings(self):
        k = KernelImage(image(
            self.path("k"), [("f", 16, 8, FUNC, GLOBAL)],
            comment=b"GCC: (FreeBSD Ports Collection) 13.2.0\0"
                    b"FreeBSD clang version 19.1.7 (x)\0"
                    b"GCC: (FreeBSD Ports Collection) 13.2.0\0"))
        self.assertEqual(len(k.compiler_ids), 2)
        self.assertEqual(k.compiler_versions(),
                         {("gcc", "13.2.0"), ("clang", "19.1.7")})

    def test_find(self):
        w = elf.ElfWriter()
        text = w.add_section(".text", elf.SHT_PROGBITS,
                             elf.SHF_ALLOC | elf.SHF_EXECINSTR, bytes(64))
        w.add_symbol("a.c", stype=elf.STT_FILE, shndx=elf.SHN_ABS)
        w.add_symbol("twin", 8, 8, LOCAL, FUNC, section=text)
        w.add_symbol("twin", 16, 8, LOCAL, FUNC, section=text)
        w.add_symbol("solo", 24, 8, LOCAL, FUNC, section=text)
        w.add_symbol("pub", 32, 8, GLOBAL, FUNC, section=text)
        w.add_symbol("zero", 0, 8, GLOBAL, FUNC, section=text)
        p = self.path("k")
        w.write(p)
        with open(p, "r+b") as fh:
            fh.seek(16)
            fh.write(struct.pack("<H", elf.ET_EXEC))
        k = KernelImage(p)
        self.assertEqual(k.find("solo", "a.c")[0], 0)
        self.assertEqual(k.find("pub")[1].value, 32)
        self.assertTrue(k.is_ambiguous("twin"))
        self.assertFalse(k.is_ambiguous("solo"))
        # A symbol at address 0 does not count, as in the kernel.
        with self.assertRaisesRegex(KernelError, "'zero' not found"):
            k.find("zero")
        with self.assertRaisesRegex(KernelError, "ambiguous: #0 a.c, #1"):
            k.find("twin", "a.c")
        with self.assertRaisesRegex(KernelError,
                                    r"\(file b.c\) not found; candidates: "
                                    "a.c:local"):
            k.find("solo", "b.c")
        with self.assertRaisesRegex(KernelError, "candidates: a.c:local"):
            k.find("solo", want_local=False)
        # The file of a global symbol is not known (nor needed).
        with self.assertRaisesRegex(KernelError, r"candidates: \?:global"):
            k.find("pub", want_local=True)
        self.assertEqual(k.find("pub", "b.c")[0], 0)

    def test_sides(self):
        f = ("f", 16, 8, FUNC, GLOBAL)
        cases = (([], None),
                 ([("livepatch_link_lookup", 32, 8, FUNC, GLOBAL)],
                  "livepatch"),
                 ([("kpatch_register", 32, 8, FUNC, GLOBAL),
                   ("kpatch_trap_handler", 40, 8, FUNC, GLOBAL)], "kpatch"),
                 ([("kpatch_register", 32, 8, FUNC, GLOBAL)], "kpatch-jmp"))
        for n, (syms, side) in enumerate(cases):
            k = KernelImage(image(self.path("k%d" % n), [f] + syms))
            self.assertEqual(k.live_patch_side, side)

    def test_rules_per_side(self):
        code = b"\x90" * 16 + b"\x55\xfb" + bytes(46)
        k = KernelImage(image(self.path("k"), [
            ("data", 16, 8, OBJECT, GLOBAL),
            ("good", 16, 8, FUNC, GLOBAL),
            ("five", 16, 5, FUNC, GLOBAL),
            ("four", 16, 4, FUNC, GLOBAL),
            ("nopush", 8, 8, FUNC, GLOBAL),
            ("far", 0x1000, 8, FUNC, GLOBAL),
            ("kpatch_enable", 16, 8, FUNC, GLOBAL),
            ("livepatch_enable", 16, 8, FUNC, GLOBAL)], code=code))

        def codes(name, side):
            return [c for c, _m in k.problems(k.find(name)[1], side)]
        for side in ("kpatch", "kpatch-jmp", "livepatch"):
            self.assertEqual(codes("data", side), ["type"])
            self.assertEqual(codes("good", side), [])
            self.assertEqual(codes("four", side), ["small"])
        self.assertEqual(codes("five", "kpatch"), ["small"])
        self.assertEqual(codes("five", "kpatch-jmp"), ["small"])
        self.assertEqual(codes("five", "livepatch"), [])
        self.assertEqual(codes("nopush", "kpatch"), ["push-rbp"])
        self.assertEqual(codes("nopush", "kpatch-jmp"), [])
        self.assertEqual(codes("far", "kpatch"), ["no-code"])
        self.assertEqual(codes("far", "livepatch"), [])
        self.assertEqual(codes("kpatch_enable", "kpatch"), ["protected"])
        self.assertEqual(codes("kpatch_enable", "kpatch-jmp"), ["protected"])
        self.assertEqual(codes("kpatch_enable", "livepatch"), [])
        self.assertEqual(codes("livepatch_enable", "livepatch"),
                         ["protected"])
        self.assertEqual(codes("livepatch_enable", "kpatch"), [])
        # What an NMI runs before kernel/ can hold it back.
        n = KernelImage(image(self.path("kn"), [
            (name, 16, 8, FUNC, GLOBAL)
            for name in kernel.NMI_PATH + ("trap_pfault",)], code=code))
        for name in kernel.NMI_PATH:
            sym = n.find(name)[1]
            self.assertEqual([c for c, _m in n.problems(sym, "livepatch")],
                             ["protected"], name)
            self.assertEqual(n.problems(sym, "kpatch-jmp"), [], name)
        self.assertEqual(n.problems(n.find("trap_pfault")[1], "livepatch"),
                         [])
        # No side in the image: the strictest rules.
        self.assertIsNone(k.live_patch_side)
        self.assertEqual(codes("nopush", None), ["push-rbp"])
        self.assertTrue(k.check_patchable(k.find("data")[1])[0]
                        .startswith("not a function"))
        with self.assertRaises(ValueError):
            k.problems(k.find("good")[1], "ksplice")
        stats = k.function_stats("kpatch")
        self.assertEqual(stats["functions"], 7)
        self.assertEqual(stats["first_bytes"], {0x90: 1})
        self.assertNotIn("per_thread", stats)
        # Thread by thread: only the one made of nops starts with
        # instructions that a stub can run ('good' is a push and sti).
        stats = k.function_stats("livepatch")
        self.assertEqual((stats["per_thread"], stats["entry_single"]),
                         (1, 0))
        self.assertRegex(k.per_thread_problem(k.find("good")[1]),
                         "does not start with instructions that can run in "
                         "a stub")
        code = b"\x90" * 16 + bytes.fromhex("554889e5535b5dc3") + bytes(40)
        k = KernelImage(image(self.path("k2"), [
            ("good", 16, 8, FUNC, GLOBAL),
            ("short", 16, 5, FUNC, GLOBAL),
            ("nops", 8, 8, FUNC, GLOBAL)], code=code))
        self.assertIsNone(k.per_thread_problem(k.find("good")[1]))
        stats = k.function_stats("livepatch")
        self.assertEqual((stats["patchable"], stats["per_thread"],
                          stats["entry_single"]), (3, 2, 0))
        # A nop of five bytes first, as -fpatchable-function-entry=5
        # writes it: one instruction makes room for the jump.
        code = bytes(16) + bytes.fromhex(
            "0f1f440008" "65488b042500000000" "c3") + bytes(33)
        k = KernelImage(image(self.path("k3"), [
            ("entry", 16, 15, FUNC, GLOBAL),
            ("bare", 16, 5, FUNC, GLOBAL)], code=code))
        self.assertTrue(k.entry_single(k.find("entry")[1]))
        stats = k.function_stats("livepatch")
        self.assertEqual((stats["patchable"], stats["per_thread"],
                          stats["entry_single"]), (2, 1, 1))


def fake_extraction(funcs=(("f", 0),), relocs=(), target=None):
    """An Extraction as the writers read it; target: what stands for a
    kernel.ModuleImage (name, func_id())."""
    obj = target.name if target is not None else extract.KERNEL
    return types.SimpleNamespace(
        srcfile="x.c", out_path="/w/kpb_tu0.o", target=target,
        funcs=[extract.PatchedFunc(n, "__kpb_new_0_" + n, p, "x.c", False,
                                   obj) for n, p in funcs],
        relocs=[extract.LocalReloc("__kpb_0_" + n, n, p, "x.c", obj)
                for n, p in relocs],
        variables=[])


class ModuleWriterTest(TmpCase):

    def test_render_refuses(self):
        ex = fake_extraction()
        for bid in (b"", None, bytes(33)):
            with self.assertRaisesRegex(module.ModuleError, "build-id"):
                module.render_meta_c("p", [ex], bid)
        with self.assertRaisesRegex(module.ModuleError, "no functions"):
            module.render_meta_c("p", [fake_extraction(funcs=())],
                                 bytes(20))

    def test_limits_of_the_kernel_side(self):
        def many(n, m):
            return [fake_extraction([("f%d" % i, 0) for i in range(n)]),
                    fake_extraction(relocs=[("r%d" % i, 0)
                                            for i in range(m)])]
        ours = types.SimpleNamespace(live_patch_side="livepatch")
        build.check_limits(ours, many(module.MAX_FUNCS - 1,
                                      module.MAX_RELOCS))
        for n, m, why in (
                (module.MAX_FUNCS, 0, "changes 1025 functions; the kernel "
                 "side takes 1024 in one module"),
                (1, module.MAX_RELOCS + 1, "refers to 4097 symbols by "
                 "position; the kernel side takes 4096")):
            with self.assertRaisesRegex(build.BuildError, why):
                build.check_limits(ours, many(n, m))
            # The upstream code has no such limits.
            build.check_limits(types.SimpleNamespace(
                live_patch_side="kpatch"), many(n, m))

    def test_the_request_s_own_path(self):
        # What the thread that enables a patch is in, no switch of all
        # threads at once ever finds empty.
        ours = types.SimpleNamespace(live_patch_side="livepatch")
        theirs = types.SimpleNamespace(live_patch_side="kpatch")
        build.check_request_path(ours, [fake_extraction([("f", 0)])])
        bad = [fake_extraction([("f", 0), ("sysctl_root", 0)]),
               fake_extraction([("amd64_syscall", 0)])]
        with self.assertRaisesRegex(
                build.BuildError, r"is in amd64_syscall\(\) and "
                r"sysctl_root\(\) itself: only .*\(--per-thread\)$"):
            build.check_request_path(ours, bad)
        with self.assertRaisesRegex(
                build.BuildError, r"itself: this kernel, .* never enable"):
            build.check_request_path(theirs, bad)
        # A function of a module may have such a name.
        for f in bad[0].funcs + bad[1].funcs:
            f.obj = "foo.ko"
        build.check_request_path(ours, bad)

    def test_render_hooks_and_sources(self):
        text = module.render_meta_c(
            "p", [fake_extraction(relocs=(("st", 2),))], bytes(range(20)),
            {"pre_patch": "my_pre", "post_unpatch": "my_post"},
            ["/x/y/fix.patch"])
        self.assertIn("int my_pre(void);", text)
        self.assertIn("void my_post(int);", text)
        self.assertIn("Source patch: fix.patch", text)
        self.assertIn('{ "p", kpb_funcs, 1, 0, my_pre, 0, 0, my_post },',
                      text)
        self.assertIn('{ "st", "kernel", 2, 1 },', text)
        self.assertIn('{ "p", kpb_funcs, 1, 1, 0, 0, 0, 0 },',
                      module.render_meta_c("p", [fake_extraction()],
                                           bytes(20), replace=True))
        self.assertNotIn(module.REPLACES_SYMBOL, text)
        # A cumulative patch that names the sets it replaces.
        named = module.render_meta_c("p", [fake_extraction()], bytes(20),
                                     replace=True, replaces=["a", "b_2"])
        self.assertIn('{ "p", kpb_funcs, 1, 1, 0, 0, 0, 0 },', named)
        self.assertRegex(named, r'struct kpb_replace livepatch_replaces\[\] '
                                r'.*"\.kpatch\.replaces".* = \{\n'
                                r'\t\{ "p", "a" \},\n\t\{ "p", "b_2" \},\n'
                                r'\t\{ 0, 0 \},\n\};\n')
        for replaces, kw, why in (
                (["a"], {}, "only a cumulative patch names sets"),
                (["p"], {"replace": True}, "the set p cannot replace itself"),
                (["a", "b", "a"], {"replace": True},
                 "the set a is named twice"),
                (["a-b"], {"replace": True},
                 "invalid name of a set to replace: 'a-b'"),
                (["s%d" % i for i in range(module.MAX_REPLACES + 1)],
                 {"replace": True}, "replaces 65 sets by name; the kernel "
                 "side takes 64")):
            with self.assertRaisesRegex(module.ModuleError, why):
                module.render_meta_c("p", [fake_extraction()], bytes(20),
                                     replaces=replaces, **kw)
        self.assertIn("kpb_relocs, 1,", text)
        self.assertIn("0x00, 0x01, 0x02", text)
        self.assertEqual(module.render_relocs_list(
            [fake_extraction(relocs=(("a", 0), ("b", 1)))]),
            "__kpb_0_a\n__kpb_0_b\n")
        mk = module.render_makefile("p", ["/w/kpb_tu0.o"], "/usr/src",
                                    "py tool finalize", ["/h/hooks.c"])
        self.assertIn("SRCS=\tkpb_meta.c hooks.c\n", mk)
        self.assertIn("OBJS+=\tkpb_tu0.o\n", mk)
        self.assertIn("SYSDIR=\t/usr/src/sys\n", mk)
        self.assertIn("\t${KPB_FINALIZE} ${KMOD}.ko kpb_relocs.txt\n", mk)
        self.assertIn("EXPORT_SYMS=\tkpatch_info\n", mk)
        self.assertIn("EXPORT_SYMS=\tkpatch_info livepatch_replaces\n",
                      module.render_makefile("p", ["/w/kpb_tu0.o"],
                                             "/usr/src", "py tool finalize",
                                             replaces=True))

    def test_render_states(self):
        text = module.render_meta_c("p", [fake_extraction()], bytes(20),
                                    states=[("limit", 1), ("form_2", 7)])
        self.assertRegex(text, r'struct kpb_state livepatch_states\[\] '
                               r'.*"\.kpatch\.states".* = \{\n'
                               r'\t\{ "p", "limit", 1, 0 \},\n'
                               r'\t\{ "p", "form_2", 7, 0 \},\n'
                               r'\t\{ 0, 0, 0, 0 \},\n\};\n')
        self.assertNotIn(module.STATES_SYMBOL,
                         module.render_meta_c("p", [fake_extraction()],
                                              bytes(20)))
        for states, why in (
                ([("a-b", 1)], "invalid name of a state: 'a-b'"),
                ([("a", 0)], "the version of the state a is not from 1 to "
                             "2147483647: 0"),
                ([("a", 1 << 31)], "is not from 1 to 2147483647"),
                ([("a", 1), ("b", 1), ("a", 2)],
                 "the state a is named twice"),
                ([("s%d" % i, 1) for i in range(module.MAX_STATES + 1)],
                 "the patch has 65 states; the kernel side takes 64")):
            with self.assertRaisesRegex(module.ModuleError, why):
                module.render_meta_c("p", [fake_extraction()], bytes(20),
                                     states=states)
        self.assertIn("EXPORT_SYMS=\tkpatch_info livepatch_states\n",
                      module.render_makefile("p", ["/w/kpb_tu0.o"],
                                             "/usr/src", "py tool finalize",
                                             states=True))

    def test_states_of_the_command_line(self):
        args = types.SimpleNamespace(state=["limit", "form=12"])
        self.assertEqual(build.states_of(args), [("limit", 1), ("form", 12)])
        self.assertEqual(build.states_of(types.SimpleNamespace(state=None)),
                         [])
        for given, why in (
                (["a="], "--state a=: not NAME=VERSION"),
                (["a=x"], "--state a=x: not NAME=VERSION"),
                (["a=-1"], "--state a=-1: not NAME=VERSION"),
                (["a=0"], "--state: the version of the state a is not"),
                (["=1"], "--state: invalid name of a state: ''"),
                (["a", "a=2"], "--state: the state a is named twice")):
            with self.assertRaisesRegex(build.BuildError, why):
                build.states_of(types.SimpleNamespace(state=given))

    def test_render_per_thread(self):
        # The set flag, and room for one stub for each function; on arm64
        # with that for two veneers of 24 bytes.
        ex = fake_extraction(funcs=(("f", 0), ("g", 1), ("h", 0)))
        text = module.render_meta_c("p", [ex], bytes(20), per_thread=True)
        self.assertIn('{ "p", kpb_funcs, 3, 2, 0, 0, 0, 0 },', text)
        self.assertIn('.pushsection .text.livepatch_stubs,\\"ax\\",'
                      '@progbits\\n"', text)
        self.assertIn('"\t.globl\tlivepatch_stubs\\n"', text)
        self.assertIn('#ifdef __aarch64__\n'
                      '"\t.fill\t72, 4, 0xd4200000\\n"\n#else\n'
                      '"\t.fill\t144, 1, 0xcc\\n"\n#endif\n', text)
        self.assertIn('"\t.size\tlivepatch_stubs, . - livepatch_stubs\\n"',
                      text)
        both = module.render_meta_c("p", [ex], bytes(20), replace=True,
                                    per_thread=True)
        self.assertIn('{ "p", kpb_funcs, 3, 3, 0, 0, 0, 0 },', both)
        self.assertNotIn(module.STUBS_SYMBOL,
                         module.render_meta_c("p", [ex], bytes(20)))
        self.assertIn("EXPORT_SYMS=\tkpatch_info livepatch_stubs\n",
                      module.render_makefile("p", ["/w/kpb_tu0.o"],
                                             "/usr/src", "py tool finalize",
                                             stubs=True))

    def ko(self, name, syms, etype=elf.ET_REL):
        return image(self.path(name), syms, etype=etype)

    def test_finalize_refuses(self):
        info = ("kpatch_info", 0, 80, OBJECT, GLOBAL)
        undef = ("__kpb_0_a", 0, 0, elf.STT_NOTYPE, GLOBAL, "undef")
        cases = (
            (self.ko("exec", [info, undef], elf.ET_EXEC), ["__kpb_0_a"],
             "not a kernel module"),
            (self.ko("noinfo", [undef]), ["__kpb_0_a"],
             "no global 'kpatch_info'"),
            (self.ko("localinfo", [("kpatch_info", 0, 80, OBJECT, LOCAL),
                                   undef]), ["__kpb_0_a"],
             "no global 'kpatch_info'"),
            (self.ko("twice", [info, undef]), ["__kpb_0_a", "__kpb_0_a"],
             "listed twice"),
            (self.ko("dup", [info, undef, undef]), ["__kpb_0_a"],
             "is not unique"),
            (self.ko("defined", [info, ("__kpb_0_a", 8, 8, OBJECT, GLOBAL)]),
             ["__kpb_0_a"], "should be undefined"),
            (self.ko("local", [info, ("__kpb_0_a", 0, 0, elf.STT_NOTYPE,
                                      LOCAL, "undef")]),
             ["__kpb_0_a"], "is not global"),
            (self.ko("missing", [info]), ["__kpb_0_a"],
             "symbols not found: __kpb_0_a"),
        )
        for path, names, why in cases:
            with open(path, "rb") as fh:
                before = fh.read()
            with self.assertRaisesRegex(module.ModuleError, why):
                module.finalize(path, names)
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), before, why)
        ok = self.ko("ok", [info, undef,
                            ("__kpb_0_b", 0, 0, elf.STT_NOTYPE, GLOBAL,
                             "undef")])
        self.assertEqual(module.finalize(ok, ["__kpb_0_b", "__kpb_0_a"]), 2)
        marked = {s.name: s.value for s in elf.ElfFile(ok).symbols
                  if s.shndx == module.SHN_FREEBSD_KPATCH}
        self.assertEqual(marked, {"__kpb_0_b": 0, "__kpb_0_a": 1})
        # A marked symbol with another index is no longer undefined.
        with self.assertRaisesRegex(module.ModuleError,
                                    "should be undefined"):
            module.finalize(ok, ["__kpb_0_a", "__kpb_0_b"])

    def test_read_list(self):
        p = self.path("list")
        with open(p, "w") as fh:
            fh.write("a\n\n  b  \n\n")
        self.assertEqual(module.read_list(p), ["a", "b"])

    def test_reader_refuses(self):
        with self.assertRaisesRegex(module.ModuleError, "no 'kpatch_info'"):
            module.PatchModule(self.ko("none", [("f", 0, 8, FUNC, GLOBAL)]))
        with self.assertRaisesRegex(module.ModuleError, "no 'kpatch_info'"):
            module.PatchModule(self.ko("undef", [
                ("kpatch_info", 0, 0, OBJECT, GLOBAL, "undef")]))
        with self.assertRaisesRegex(module.ModuleError, "does not fit"):
            module.PatchModule(self.ko("short", [
                ("kpatch_info", 0, 80, OBJECT, GLOBAL)]))
        w = elf.ElfWriter()
        rec = bytearray(80)
        struct.pack_into("<Q", rec, 8, 33)
        sec = w.add_section(".kpatch.info", elf.SHT_PROGBITS, elf.SHF_ALLOC,
                            rec, 8)
        w.add_symbol("kpatch_info", 0, 80, GLOBAL, OBJECT, section=sec)
        w.write(self.path("longid"))
        with self.assertRaisesRegex(module.ModuleError,
                                    "bad build-id length 33"):
            module.PatchModule(self.path("longid"))
        # Counts without pointers.
        struct.pack_into("<Q", rec, 8, 20)
        struct.pack_into("<Q", rec, 56, 1)
        sec.data = bytes(rec)
        w.write(self.path("noptr"))
        with self.assertRaisesRegex(module.ModuleError, "no pointer at"):
            module.PatchModule(self.path("noptr"))


class MetaWriterTest(unittest.TestCase):

    def test_render(self):
        with self.assertRaisesRegex(ValueError, "C identifier"):
            meta.render_meta_c("bad-name", [fake_extraction()])
        text = meta.render_meta_c(
            "p", [fake_extraction()], {"pre_patch": "my_pre"},
            ["/x/fix.patch", "/x/more.patch"])
        self.assertIn("Source patch: fix.patch", text)
        self.assertIn("Source patch: more.patch", text)
        self.assertIn("my_pre", text)
        self.assertIn("PATCH_DECLARE_FULL(p, 0, my_pre, NULL, NULL, NULL);",
                      text)

    def test_makefile(self):
        mk = meta.render_makefile("p", ["/w/kpb_tu0.o"], "/usr/src",
                                  "/usr/obj/k", "/usr/obj/k/kernel.full",
                                  "/bin/buildpatch", ["/h/hooks.c"])
        for line in ("KMOD=\tp", "SRCS=\tkpb_meta.c hooks.c",
                     "OBJS+=\tkpb_tu0.o", "SYSDIR=\t/usr/src/sys",
                     "KERNBUILDDIR=\t/usr/obj/k",
                     "KERNFILE=\t/usr/obj/k/kernel.full",
                     "BUILDPATCH=\t/bin/buildpatch",
                     ".include <buildpatch.mk>"):
            self.assertIn(line + "\n", mk)
        self.assertIn("SRCS=\tkpb_meta.c\n",
                      meta.render_makefile("p", [], "/s", "/o", "/k", "bp"))


class ReaderCornersTest(TmpCase):

    def test_elf_kinds_not_supported(self):
        p = image(self.path("o"), [("f", 0, 8, FUNC, GLOBAL)],
                  etype=elf.ET_REL)
        ef = elf.ElfFile(p)
        index = ef.section(".comment") or ef.section(".text")
        ef.close()
        with open(p, "rb") as fh:
            data = bytearray(fh.read())
        shoff, = struct.unpack_from("<Q", data, 0x28)
        for stype, why in ((elf.SHT_SYMTAB_SHNDX, "SHT_SYMTAB_SHNDX"),
                           (elf.SHT_REL, "SHT_REL sections")):
            bad = bytearray(data)
            struct.pack_into("<I", bad, shoff + index.index * 64 + 4, stype)
            q = self.path("bad")
            with open(q, "wb") as fh:
                fh.write(bad)
            with self.assertRaisesRegex(elf.ElfError, why):
                elf.ElfFile(q).relas

    def test_objects_diff_cannot_use(self):
        with self.assertRaisesRegex(diff.DiffError, "not a relocatable"):
            diff.ObjInfo(image(self.path("exec"), []))
        with self.assertRaisesRegex(diff.DiffError, "only x86-64"):
            diff.ObjInfo(image(self.path("riscv"), [], etype=elf.ET_REL,
                               machine=243))
        with self.assertRaisesRegex(diff.DiffError,
                                    "function (a|b) shares section .text "
                                    "with (a|b); compile with "
                                    "-ffunction-sections"):
            diff.ObjInfo(image(self.path("shared"),
                               [("a", 0, 8, FUNC, GLOBAL),
                                ("b", 8, 8, FUNC, GLOBAL)],
                               etype=elf.ET_REL))

    def test_x86_truncated(self):
        for code in (b"\xc5", b"\xc4\x01", b"\x0f\x38", b"\x0f\x3a",
                     b"\x66" * 15 + b"\x90", b"\xe8\x00"):
            with self.assertRaises(x86.DecodeError, msg=code.hex()):
                x86.decode(code)
        ins = x86.decode(b"\x90\xc3")
        self.assertEqual(len(ins), 2)
        self.assertRegex(repr(ins[1]), r"^<Insn 0x1\+1>$")

    def test_x86_entry(self):
        # The start of a function that a stub of kernel/ can run in its
        # place (tests/test_kernel_side.py holds the rule to the kernel's).
        h = bytes.fromhex
        self.assertEqual(x86.entry_len(h("554889e5415741564154")), 6)
        self.assertEqual(x86.entry_len(h("f30f1efa554889e5")), 5)
        self.assertEqual(x86.entry_len(h("4883ec184889f8c3")), 7)
        # A global variable, addressed by %rip: the stub corrects it.
        self.assertEqual(x86.entry_len(h("488b0500000000c3")), 7)
        for code in ("", "55", "554889e5", "554889e5c3", "e800000000",
                     "b801000000", "f737909090c3", "ff17909090c3",
                     "f0ffc0909090c3", "66488b07909090"):
            self.assertEqual(x86.entry_len(h(code)), 0, code)
        # A call by name, always the last of them: the stub pushes the
        # address behind it and jumps.  Not through a pointer.
        for code, n in (("e800000000c3", 5), ("554889e5e8000000005dc3", 9),
                        ("50e80000000058c3", 6), ("554889e5e80000", 0),
                        ("554889e5ffd05dc3", 0), ("66e800000000c3", 0)):
            self.assertEqual(x86.entry_len(h(code)), n, code)
        self.assertIsNone(x86.per_thread_problem(
            h("554889e5e80000000085c075fc5dc3")))
        self.assertRegex(x86.per_thread_problem(
            h("554889e5e80000000085c075f75dc3")),
            r"a jump at \+0xb aims at \+0x4, one of its first 9 bytes")
        # A test of a byte, 16 bits, a lock, a shift.
        for code, n in (("f6050000000001c3", 7), ("f6470401905d", 5),
                        ("66c7070100c3", 5), ("6689c8909090", 5),
                        ("f0ff079090c3", 5), ("c1e8029090c3", 5),
                        ("48b8000000000000000090", 10)):
            self.assertEqual(x86.entry_len(h(code)), n, code)
        # A jump on a condition: the stub's copy aims at the same place,
        # which must not be one of the instructions the stub runs, and
        # takes 32 bits of distance, which the stub must have room for.
        for code, n in (("85ff7405b8110000005dc3", 9), ("85ff740155c3", 5),
                        ("85ff740055c3", 0), ("85ff74fc55c3", 5),
                        ("85ff74fd55c3", 0), ("0f8400010000c3", 6),
                        ("7410741055c3", 5), ("741074107410c3", 0),
                        ("741048c7470800000000c3", 10),
                        ("741048c7050000000001000000c3", 0)):
            self.assertEqual(x86.entry_len(h(code)), n, code)
        self.assertRegex(x86.per_thread_problem(h("85ff740055c3")),
                         r"does not start with instructions that can run")
        # Inside a larger buffer, and never past 16 bytes of it.
        buf = h("9090") + h("554889e553") + h("c3")
        self.assertEqual(x86.entry_len(buf, 2), 5)
        self.assertEqual(x86.entry_len(buf, 2, 7), 0)
        self.assertEqual(x86.movable(h("41b801000000"), 0, 5), 0)
        # nop: -fpatchable-function-entry=5 starts a function with one of
        # five bytes, which makes room for the jump alone.
        for code, n in (("90", 1), ("6690", 2), ("0f1f00", 3),
                        ("0f1f4000", 4), ("0f1f440000", 5),
                        ("0f1f440008", 5), ("660f1f440000", 6),
                        ("0f1f8000000000", 7), ("0f1f840000000000", 8),
                        ("660f1f840000000000", 9),
                        ("66660f1f840000000000", 10), ("0f1fc0", 3),
                        ("0f1f0500000000", 7), ("4190", 0), ("6689c8", 3),
                        ("0f1f08", 0), ("0f1f44", 0), ("6666", 0),
                        ("66666690", 4), ("2e90", 0),
                        # the long ones that align the head of a loop:
                        # any number of 66 and a 2e, fifteen bytes at most
                        ("2e0f1f840000000000", 9),
                        ("662e0f1f840000000000", 10),
                        ("6666662e0f1f840000000000", 12),
                        ("6666666666662e0f1f840000000000", 15),
                        ("666666666666662e0f1f840000000000", 0),
                        ("66" * 14 + "90", 15), ("66" * 15 + "90", 0),
                        ("6666662e0f1f8400000000", 0),
                        # pause, a push of an immediate, the time and
                        # what orders its reading, bswap
                        ("f390", 2), ("6a00", 2), ("6800000000", 5),
                        ("68000000", 0), ("416a00", 0), ("666a00", 0),
                        ("0f31", 2), ("0f01f9", 3), ("0f01f8", 0),
                        ("0f01", 0), ("0faee8", 3), ("0faef0", 3),
                        ("0faef8", 3), ("0fae07", 0), ("0faee9", 0),
                        ("400f31", 0), ("0fce", 2), ("480fce", 3),
                        ("410fc8", 3), ("660fc8", 0), ("f00fc8", 0)):
            self.assertEqual(x86.movable(h(code), 0, len(code) // 2), n,
                             code)
        # First instructions of sixteen bytes, all the stub has room
        # for: a frame and the nop before a loop.  The function must go
        # on behind them, and its loop may start right there.
        long = h("554889e5" + "6666662e0f1f840000000000")
        self.assertEqual(x86.entry_len(long), 0)
        self.assertEqual(x86.entry_len(long + h("c3")), 16)
        self.assertEqual(x86.entry_len(h("9090") + long + h("c3"), 2), 16)
        self.assertEqual(x86.entry_len(h("9090") + long + h("c3"), 2, 18), 0)
        self.assertIsNone(x86.per_thread_problem(
            long + h("ffc0") + h("ebfc") + h("5dc3")))
        self.assertRegex(x86.per_thread_problem(
            long + h("ffc0") + h("ebf0") + h("5dc3")),
            r"a jump at \+0x12 aims at \+0x4, one of its first 16 bytes")
        # With a jump on a condition among them the stub is too small.
        self.assertEqual(x86.entry_len(
            h("7410") + h("662e0f1f840000000000") + h("c3")), 12)
        self.assertEqual(x86.entry_len(
            h("7410") + h("666666662e0f1f840000000000") + h("c3")), 0)
        # rdtsc(), as the compiler makes it.
        self.assertEqual(x86.entry_len(
            h("554889e50f3189c048c1e2204809d05dc3")), 6)
        nop = h("0f1f440008")
        self.assertEqual(x86.entry_len(nop + h("e800000000c3")), 5)
        self.assertEqual(x86.entry_len(nop), 0)        # nothing follows
        self.assertTrue(x86.entry_single(nop + h("c3")))
        self.assertFalse(x86.entry_single(h("554889e553c3")))
        self.assertFalse(x86.entry_single(h("9090909090c3")))
        self.assertTrue(x86.entry_single(h("4881ec00010000c3")))
        self.assertFalse(x86.entry_single(b""))
        # Whatever follows the nop: a load through %gs, a call.
        self.assertIsNone(x86.per_thread_problem(
            nop + h("65488b042500000000") + h("c3")))

        def target(code):
            return x86.jump_target(code, x86.decode(code)[0])
        self.assertEqual(target(h("eb10")), 0x12)
        self.assertEqual(target(h("74fe")), 0)
        self.assertEqual(target(h("e9fbffffff")), 0)
        self.assertEqual(target(h("0f8500010000")), 0x106)
        self.assertEqual(target(h("e2fc")), -2)
        self.assertEqual(target(h("2e7402")), 5)
        for code in ("e800000000", "c3", "ffe0", "4889e5", "0f1f00"):
            self.assertIsNone(target(h(code)), code)

        ok = h("554889e553") + h("31c0") + h("ebfc") + h("5b5dc3")
        self.assertIsNone(x86.per_thread_problem(ok))
        # A loop that starts over at the function's entry is as good.
        self.assertIsNone(x86.per_thread_problem(
            h("554889e553") + h("5b5d") + h("ebf7")))
        self.assertRegex(x86.per_thread_problem(h("31c0c3")),
                         r"does not start with instructions that can run "
                         r"in a stub \(31c0c3\)")
        # The loop head is the third instruction: it would run in the
        # stub the first time and be jumped at, in place, the next.
        loop = h("554889e531c0") + h("ffc0") + h("ebfa") + h("5dc3")
        self.assertEqual(x86.entry_len(loop), 6)
        self.assertRegex(x86.per_thread_problem(loop),
                         r"a jump at \+0x8 aims at \+0x4, one of its first "
                         r"6 bytes")
        self.assertRegex(x86.per_thread_problem(h("554889e553") + h("0f38")),
                         r"its code cannot be decoded \(truncated")

    def test_a_function_without_a_way_out(self):
        h = bytes.fromhex
        # push %rbp; mov %rsp, %rbp; call; jmp back to the call.
        loop = "554889e5" "e800000000" "ebf9"
        self.assertTrue(x86.endless(h(loop)))
        self.assertTrue(x86.endless(h("554889e5" "e800000000" "e9f6ffffff")))
        # The loop ends in a call that does not return, with a trap behind
        # it: a thread that is told to go away.
        self.assertTrue(x86.endless(h(
            "554889e5" "e800000000" "85c0" "75f7" "e800000000" "0f0b")))
        # No loop: a panic().
        self.assertFalse(x86.endless(h("554889e5" "e800000000" "0f0b")))
        for out, what in (("c3", "ret"), ("f3c3", "rep ret"),
                          ("c20800", "ret $8"), ("cb", "lret"),
                          ("48cf", "iretq"), ("480f07", "sysretq"),
                          ("480f35", "sysexitq"), ("ffe0", "jmp *%rax"),
                          ("41ffe3", "jmp *%r11"),
                          ("ff24c500000000", "jmp *table(,%rax,8)"),
                          ("eb10", "jmp behind the end"),
                          ("e900010000", "jmp to another function"),
                          ("0f8400010000", "je to another function"),
                          ("ebe0", "jmp before the start")):
            self.assertFalse(x86.endless(h(loop + out)), what)
        # A call through a pointer and a byte of an operand are none.
        for on in ("ffd0", "ff5008", "b8c3c3c3c3", "0f05"):
            self.assertTrue(x86.endless(h(loop + on)), on)
        # A module: the linker fills in the jump to another function.
        tail = h(loop + "e900000000" "0f0b")
        self.assertTrue(x86.endless(tail))
        self.assertTrue(x86.endless(tail, (5,)))
        self.assertFalse(x86.endless(tail, (5, 12)))
        self.assertFalse(x86.endless(h(loop + "0f38")))
        self.assertFalse(x86.endless(b""))


class BuildPiecesTest(TmpCase):
    """build.py without a compiler."""

    def test_patched_files(self):
        p = self.path("x.patch")
        with open(p, "w") as fh:
            fh.write("--- a/sys/kern/a.c\n+++ b/sys/kern/a.c\t2026-01-01\n"
                     "@@ -1 +1 @@\n-a\n+b\n"
                     "--- a/sys/kern/gone.c\n+++ /dev/null\n"
                     "@@ -1 +0,0 @@\n-a\n"
                     "--- /dev/null\n+++ b/sys/kern/new.c\n"
                     "@@ -0,0 +1 @@\n+a\n")
        self.assertEqual(build.patched_files(p, 1),
                         ["sys/kern/a.c", "sys/kern/new.c"])
        self.assertEqual(build.patched_files(p, 2),
                         ["kern/a.c", "kern/new.c"])
        self.assertEqual(build.patched_files(p, 0),
                         ["b/sys/kern/a.c", "b/sys/kern/new.c"])
        # Every file the patch touches, for what must be put back.
        self.assertEqual(build.patched_files(p, 1, removed=True),
                         ["sys/kern/a.c", "sys/kern/gone.c",
                          "sys/kern/new.c"])
        with open(p, "a") as fh:
            fh.write("--- a/sys/kern/a.c\n+++ b/sys/kern/a.c\n"
                     "@@ -9 +9 @@\n-a\n+b\n"
                     "+++ /dev/null\n")
        self.assertEqual(build.patched_files(p, 1, removed=True),
                         ["sys/kern/a.c", "sys/kern/gone.c",
                          "sys/kern/new.c"])
        # Lines of a hunk that look like the names of files.
        with open(p, "w") as fh:
            fh.write("--- a/sys/x.sql\n+++ b/sys/x.sql\n@@ -1,2 +1,2 @@\n"
                     "--- old/remark\n+++ new/remark\n x\n")
        self.assertEqual(build.patched_files(p, 1, removed=True),
                         ["sys/x.sql"])

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_patched_in_the_second_of_the_object(self):
        """bmake compares whole seconds: a file patched in the second in
        which its object was made has to be dated after it, and gets its
        time back afterwards."""
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        c, o = os.path.join(src, "a.c"), os.path.join(src, "a.o")
        with open(c, "w") as fh:
            fh.write("a\n")
        with open(o, "w") as fh:
            fh.write("object\n")
        old = 1700000000 * 10 ** 9 + 123
        os.utime(c, ns=(old, old))
        p = self.path("x.patch")
        with open(p, "w") as fh:
            fh.write("--- a/a.c\n+++ b/a.c\n@@ -1 +1 @@\n-a\n+b\n")
        sp = build.SourcePatch(src, [p], 1)
        # The object is made, and the patch applied, in one second.
        while time.time() % 1 > 0.5:
            time.sleep(0.05)
        os.utime(o, None)
        sp.apply()
        try:
            self.assertGreater(int(os.stat(c).st_mtime),
                               int(os.stat(o).st_mtime))
            with open(c) as fh:
                self.assertEqual(fh.read(), "b\n")
        finally:
            sp.revert()
            sp.restore_times()
        self.assertEqual(os.stat(c).st_mtime_ns, old)
        with open(c) as fh:
            self.assertEqual(fh.read(), "a\n")

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_tree_without_backups(self):
        """A patch whose hunk has moved: patch(1) would leave FILE.orig
        in the tree, and write over the user's own."""
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        text = "new\n" + "".join("%d\n" % i for i in range(1, 31))
        for name, to in (("a.c", text), ("b.c", text),
                         ("b.c.orig", "of the user\n")):
            with open(os.path.join(src, name), "w") as fh:
                fh.write(to)
        p = self.path("x.patch")
        with open(p, "w") as fh:
            for name in ("a.c", "b.c"):
                fh.write("--- a/%s\n+++ b/%s\n@@ -9,5 +9,5 @@\n 9\n 10\n"
                         "-11\n+eleven\n 12\n 13\n" % (name, name))

        def tree():
            res = {}
            for name in os.listdir(src):
                with open(os.path.join(src, name)) as fh:
                    res[name] = fh.read()
            return res

        before = tree()
        sp = build.SourcePatch(src, [p], 1)
        sp.check()
        self.assertEqual(tree(), before)
        sp.apply()
        there = text.replace("\n11\n", "\neleven\n")
        self.assertEqual(tree(), dict(before, **{"a.c": there,
                                                 "b.c": there}))
        sp.revert()
        self.assertEqual(tree(), before)

    def test_backups_of_both_patches(self):
        """GNU patch(1) and FreeBSD's do not know each other's option."""
        for said, option in (
                ("GNU patch 2.7.6\nCopyright (C) 2003",
                 ["--no-backup-if-mismatch"]),
                ("patch 2.0-12u11 FreeBSD", ["-V", "none"])):
            with mock.patch.object(
                    build.subprocess, "run",
                    return_value=types.SimpleNamespace(stdout=said + "\n")):
                self.assertEqual(build.no_backups(), option)
        with mock.patch.object(build.subprocess, "run", side_effect=OSError):
            build.no_backups()

    def test_make_n_lines(self):
        out = "\n".join([
            "cc -c -O2 'unbalanced.c",                  # not a shell line
            "echo building ; cc -c -O2 one.c && cc -c two.c || true",
            "cc -O2 -o prog link.c",                    # no -c: a link
            "cc -c a.c b.c",                            # two sources
            "ld -r -o x.o y.o",
            "ccache",                                   # nothing after it
            "x86_64-unknown-freebsd15.0-clang -c /abs/four.S -o four.o",
            "clang-18 -c five.c -o",                    # -o, no name: default
            "",
        ])
        cmds = build.parse_make_n(out, "/obj")
        self.assertEqual(sorted(cmds), ["five.o", "four.o", "one.o",
                                        "two.o"])
        self.assertEqual(cmds["one.o"].src, "/obj/one.c")
        self.assertEqual(cmds["four.o"].src, "/abs/four.S")
        # A line is one shell: after 'cd' the compiler runs elsewhere.
        cmds = build.parse_make_n("\n".join([
            "cd /src/kern && cc -c -I. -o /obj/six.o six.c",
            "cd sub; cc -c ../seven.c; cd /else && cc -c eight.c",
            "cd /src && cc -c nine.c -o /other/nine.o",
            "cc -c ten.c",                              # a new line
            "cd a b && cc -c eleven.c",                 # not a plain cd
            "(cd /src && cc -c twelve.c) && cc -c thirteen.c",
            "(cd /src; (cd x; cc -c 14.c); cc -c 15.c); cc -DX=f(1) -c 16.c",
        ]), "/obj/")
        self.assertEqual({k: (c.src, c.cwd) for k, c in cmds.items()}, {
            "six.o": ("/src/kern/six.c", "/src/kern"),
            "sub/seven.o": ("/obj/seven.c", "/obj/sub"),
            "/else/eight.o": ("/else/eight.c", "/else"),
            "/other/nine.o": ("/src/nine.c", "/src"),
            "ten.o": ("/obj/ten.c", "/obj"),
            "eleven.o": ("/obj/eleven.c", "/obj"),
            "/src/twelve.o": ("/src/twelve.c", "/src"),
            "thirteen.o": ("/obj/thirteen.c", "/obj"),
            "/src/x/14.o": ("/src/x/14.c", "/src/x"),
            "/src/15.o": ("/src/15.c", "/src"),
            "16.o": ("/obj/16.c", "/obj")})
        self.assertIn("-DX=f(1)", cmds["16.o"].argv)
        self.assertEqual(build.split_commands("(a; b) | c;d ; )e"),
                         [["a"], ["b"], ["c;d"], [")e"]])
        self.assertEqual(build.split_commands("a ; ; b && c"),
                         [["a"], ["b"], ["c"]])
        self.assertEqual(build.split_commands("a 'b"), [])
        self.assertEqual(build.make_argv(types.SimpleNamespace(
            make="bmake -m /usr/src/share/mk")),
            ["bmake", "-m", "/usr/src/share/mk"])
        self.assertEqual(build.make_argv(types.SimpleNamespace()), ["make"])

    def test_report(self):
        d = diff.TUDiff("x.c", "o.o", "p.o")
        d.changed = ["f", "g"]
        d.line_only = ["g", "h"]
        d.new_funcs = ["n"]
        d.new_objects = ["data"]
        d.warnings = ["careful"]
        d.errors = ["broken"]
        quiet = diff.TUDiff("quiet.c", "o.o", "p.o")
        ex = extract.Extraction(0, "x.c", "/w/kpb_tu0.o")
        ex.relaxed = 2
        ex.relocs = fake_extraction(relocs=(("st", 1),)).relocs
        ex.warnings = ["a copy"]
        ex.errors = ["no room"]
        fh = io.StringIO()
        build.print_report([d, quiet], [ex], fh=fh)
        self.assertEqual(fh.getvalue().splitlines(), [
            "  x.c:",
            "    changed  f",
            "    changed  g",
            "    line     g (only __LINE__ values differ; left out)",
            "    line     h (only __LINE__ values differ; left out)",
            "    new      n",
            "    new data data",
            "    warning: careful",
            "    ERROR: broken",
            "    note: 2 GOT reference(s) rewritten as direct ones",
            "    static ref st (x.c, sympos 1)",
            "    warning: a copy",
            "    ERROR: no room"])
        d.kept_line_only = True
        fh = io.StringIO()
        build.print_report([d], [], fh=fh)
        self.assertIn("    changed  f\n    line     g (only __LINE__ values "
                      "differ; patched anyway, --keep-line-only)\n",
                      fh.getvalue())
        self.assertNotIn("changed  g", fh.getvalue())
        self.assertEqual(d.as_dict()["line_only"], ["g", "h"])


GHOST_ORIG = """
int printf(const char *, ...);
extern int ghost_extern(int);
static int ghost_state;
static const int ghost_table[] = { 3, 5, 7, 11 };
static int __attribute__((noinline)) ghost_helper(int v)
{ printf("ghost %d\\n", v); return v * 7; }
int __attribute__((noinline)) ghost_public(int v) { return v * 9; }
int __attribute__((noinline)) demo_unchanged(int v) { return v * 11; }
int __attribute__((noinline)) demo_handler(int v) { return v + 1; }
int __attribute__((noinline)) ghost_entry(int v)
{ return ghost_helper(v) + ghost_table[v & 3] + ghost_state++ + 2; }
int __attribute__((noinline)) kpatch_fake(int v) { return v + 3; }
"""
# demo_handler() and demo_unchanged() are in the kernel; the statics that
# demo_handler() now uses are not (the kernel was built from another
# file), nor are the other functions.  fresh_counter is new.
GHOST_PATCHED = GHOST_ORIG.replace(
    "{ return v + 1; }",
    "{ return ghost_helper(v) + ghost_table[v & 3] + ghost_extern(v) + "
    "ghost_state++ + ghost_public(v) + demo_unchanged(v) + "
    "fresh_counter++; }").replace(
    "+ 2;", "+ 20;").replace("v + 3", "v + 30").replace(
    "static int ghost_state;", "static int ghost_state, fresh_counter;")


RK = os.path.join(HERE, "realkernel")


SDT_SRC = tp.SDT_SRC

# Two statics of one name in first() and two switch tables in second(),
# which clang numbers through the file: a string added before them
# renumbers both ("first.seen.1" becomes "first.seen.2").  %s: what
# first() does before them.
ADDRESS_SRC = """
struct callout { void (*func)(void *); void *arg; };
struct ops { void (*run)(void *); int kind; };
void callout_reset(struct callout *, int, void (*)(void *), void *);
void take(const struct ops *);
void demo_put(int);
static struct callout tick_co;
void again(void *);
#ifdef PATCHED
static __attribute__((noinline)) void
fresh(void *arg)
{

	demo_put(77);
}
static __attribute__((noinline)) void
called(int v)
{

	demo_put(v + 78);
}
#endif

/* Stores its own address, and compares one with it. */
static __attribute__((used, noinline)) void
tick(void *arg)
{

	demo_put(%d);
	if (tick_co.func == tick)
		demo_put(5);
	callout_reset(&tick_co, 1, tick, arg);
#ifdef PATCHED
	callout_reset(&tick_co, 2, fresh, arg);
	called(3);
#endif
}

/* The same for a global function; the calls are direct ones, the last
 * of them a jump. */
void
again(void *arg)
{
#ifdef PATCHED
	static const struct ops tbl[2] = { { again, 1 }, { tick, 2 } };

	take(tbl);
#endif
	demo_put(%d);
	callout_reset(&tick_co, 3, again, arg);
	tick(arg);
	demo_put(6);
	tick(0);
}

/* Changed, with a table of addresses inside itself. */
int
table(int v)
{

	switch (v) {
	case 0: demo_put(%d); break;
	case 1: demo_put(21); return (3);
	case 2: demo_put(32); demo_put(1); break;
	case 3: demo_put(43); return (9);
	case 4: demo_put(54); demo_put(2); break;
	case 5: demo_put(65); return (11);
	}
	return (v);
}
"""

OUTSIDE_SRC = """
struct ent { const char *n; int v; volatile int w; };
int range(const void *, const void *);
void demo_put(int);
static const struct ent names[] = {
	{ "a", 1, 2 }, { "b", 3, 4 }, { "c", 5, 6 }, { "d", 7, 8 },
};
static struct ent state[4];
static struct ent filled[4] = { { "e", 1, 1 }, };
static __attribute__((section(".data.shared"))) int first[4] = { 1 };
static __attribute__((section(".data.shared"))) int last[4] = { 2 };

int
walk(long k)
{

	demo_put(%d);
	/* The ends of the arrays. */
	k += range(names, names + 4) + range(state, state + 4) +
	    range(filled, &filled[4]) + range(first, 0) +
	    range(last, last + 4);
	/* A base past one: the index counts from -5. */
	state[k + 5].w = 3;
	first[k & 3]++;
	return (last[k & 3]++);
}
"""

NUMBERED_SRC = """
int sink(const char *);

int
zero(void)
{

	return (sink("zero"));
}

int
first(int v)
{
%s
	if (v > 0) {
		static int seen;
		return (++seen);
	}
	{
		static int seen;
		return (seen += v);
	}
}

int
second(int v, int w)
{
	int a = 0, b = 0;

	switch (v) {
	case 0: a = 11; break;
	case 1: a = 22; break;
	case 2: a = 33; break;
	case 3: a = 47; break;
	case 4: a = 59; break;
	}
	switch (w) {
	case 0: b = 13; break;
	case 1: b = 27; break;
	case 2: b = 38; break;
	case 3: b = 41; break;
	case 4: b = 56; break;
	}
	return (a + b);
}
"""


class HooksTemplateTest(TmpCase):
    """kpatch-build hooks-template (kpb/hooks.py)."""

    def stubs(self):
        """Headers the template includes: the test stubs, and the shadow
        part of the kernel's <sys/livepatch.h>."""
        inc = self.path("inc")
        os.makedirs(os.path.join(inc, "sys"))
        for n, text in (
                ("kernel.h", "#define EINVAL 22\n"), ("linker.h", "struct linker_file;\n"),
                ("malloc.h", "#define M_NOWAIT 1\n#define M_WAITOK 2\n")):
            with open(os.path.join(inc, "sys", n), "w") as fh:
                fh.write(text)
        with open(os.path.join(ROOT, "kernel", "sys", "sys",
                               "livepatch.h")) as fh:
            text = fh.read()
        a = text.index("typedef void livepatch_shadow_dtor_t")
        b = text.index("/*", a)
        self.assertIn("livepatch_shadow_free_all(uintptr_t id", text[a:b])
        with open(os.path.join(inc, "sys", "livepatch.h"), "w") as fh:
            fh.write("typedef unsigned long uintptr_t, size_t;\n" +
                     text[a:b] + "int\tlivepatch_state_prev(const char *);\n")
        return ["-I", inc, "-I", os.path.join(HERE, "stubs")]

    @unittest.skipUnless(tp.have(tp.CC), "needs clang")
    def test_template_compiles(self):
        inc = self.stubs()
        for name, shadow, mods in (("livepatch", False, ()),
                                   ("fix_42", True, ()),
                                   ("fix_m", False, ("cc_dctcp.ko",
                                                     "if-x.ko"))):
            text = hooks.render(name, shadow, mods)
            for h in meta.HOOK_NAMES:
                self.assertRegex(text, r"(?m)^%s_%s\((void|int error)\)$" %
                                 (name, h))
            # The hooks for a module, under the names the text tells
            # build to use.
            self.assertEqual(text.count("--obj-coming"), len(mods))
            for obj, stem in zip(mods, ("cc_dctcp", "if_x")):
                for h in module.OBJHOOK_NAMES + module.OBJCHECK_NAMES:
                    fn = "%s_%s_%s" % (name, stem, h)
                    self.assertIn("--obj-%s %s=%s" % (h, obj, fn), text)
                    self.assertIn("\n%s\n%s(struct linker_file *lf)\n{\n%s}"
                                  "\n" % (("int", fn, "\n\treturn (0);\n")
                                         if h == "check" else
                                         ("void", fn, "")), text)
            self.assertEqual("#include <sys/linker.h>\n" in text, bool(mods))
            self.assertEqual("livepatch_shadow_free_all(" in text, shadow)
            # The variables go with their objects, from before the
            # switch; a switch that failed takes the request back.
            self.assertEqual(
                "\tlivepatch_shadow_follow(%s_SHADOW_ID, NULL);\n"
                "\treturn (0);\n" % name.upper() in text, shadow)
            self.assertEqual(
                "\t\tlivepatch_shadow_unfollow(%s_SHADOW_ID);\n\t}\n" %
                name.upper() in text, shadow)
            self.assertEqual("<sys/livepatch.h>" in text, shadow)
            for line in text.splitlines():
                self.assertEqual(line, line.rstrip(), "trailing space")
                self.assertLessEqual(len(line.expandtabs(8)), 79, line)
            src = self.path(name + ".c")
            with open(src, "w") as fh:
                fh.write(text)
            tp.sh([tp.CC] + tp.TARGET + [
                "-fsyntax-only", "-ffreestanding", "-nostdinc", "-Wall",
                "-Wextra", "-Wno-unused-parameter", "-Werror"] + inc + [src])

    @unittest.skipUnless(tp.have(tp.CC), "needs clang")
    def test_template_with_a_state(self):
        inc = self.stubs()
        for shadow, mods in ((False, ()), (True, ()), (True, ("a.ko",))):
            text = hooks.render("fix", shadow, mods, "limit")
            self.assertEqual(text.count("#include <sys/livepatch.h>\n"), 1)
            # Asked before the switch, and only there and after it.
            pre = text[text.index("\nfix_pre_patch("):
                       text.index("\nfix_post_patch(")]
            self.assertIn('switch (livepatch_state_prev("limit")) {', pre)
            self.assertIn("--state limit=1;", pre)
            post = text[text.index("\nfix_post_patch("):
                        text.index("\nfix_pre_unpatch(")]
            self.assertIn('Make the state "limit", or take it over', post)
            self.assertIn("\t\treturn;\n\t}\n", post)
            undo = text[text.index("\nfix_post_unpatch("):]
            self.assertIn('Undo the state "limit"', undo)
            self.assertNotIn("livepatch_state_prev", undo)
            for line in text.splitlines():
                self.assertEqual(line, line.rstrip(), "trailing space")
                self.assertLessEqual(len(line.expandtabs(8)), 79, line)
            src = self.path("state.c")
            with open(src, "w") as fh:
                fh.write(text)
            tp.sh([tp.CC] + tp.TARGET + [
                "-fsyntax-only", "-ffreestanding", "-nostdinc", "-Wall",
                "-Wextra", "-Wno-unused-parameter", "-Werror"] + inc + [src])
        for bad in ("", "a-b", "1st", 'x"'):
            with self.assertRaisesRegex(ValueError, "cannot be the name of "
                                        "a state"):
                hooks.render("fix", state=bad)
        rc, out, _err = main("hooks-template", "-n", "fix", "--state",
                             "limit")
        self.assertEqual((rc, out), (0, hooks.render("fix", state="limit")))

    def test_names_and_ids(self):
        self.assertEqual(hooks.shadow_id("kpbtest"), "0x05364f9d")
        self.assertNotEqual(hooks.shadow_id("a"), hooks.shadow_id("b"))
        self.assertIn("#define\tFIX_SHADOW_ID\t" + hooks.shadow_id("fix"),
                      hooks.render("fix", True))
        for bad in ("", "9lives", "a-b", "a b", "x" * 49):
            with self.assertRaisesRegex(ValueError, "cannot start the name"):
                hooks.render(bad)
        for bad in (["foo"], ["kernel"], [".ko"], ["a.ko", "a.ko"],
                    ["a-b.ko", "a_b.ko"]):
            with self.assertRaisesRegex(ValueError, "a module by its file "
                                        r"name \(foo\.ko\), once"):
                hooks.render("fix", False, bad)

    def test_command(self):
        rc, out, _err = main("hooks-template")
        self.assertEqual((rc, out), (0, hooks.render("livepatch")))
        f = self.path("h.c")
        rc, out, _err = main("hooks-template", "--shadow", "-n", "fix",
                             "-o", f)
        self.assertEqual((rc, out), (0, ""))
        with open(f) as fh:
            self.assertEqual(fh.read(), hooks.render("fix", True))
        # An existing file is not written over.
        rc, _out, err = main("hooks-template", "-o", f)
        self.assertEqual(rc, 1)
        self.assertIn("File exists", err)
        rc, _out, err = main("hooks-template", "-n", "a-b")
        self.assertEqual(rc, 1)
        self.assertIn("cannot start the name of a C function", err)
        rc, out, _err = main("hooks-template", "--module", "a.ko",
                             "--module", "b.ko")
        self.assertEqual((rc, out), (0, hooks.render(
            "livepatch", False, ["a.ko", "b.ko"])))
        rc, _out, err = main("hooks-template", "--module", "a")
        self.assertEqual(rc, 1)
        self.assertIn("'a': a module by its file name (foo.ko), once", err)

    def test_file_of_the_vm_tests(self):
        # shadow-hooks.c of the real-kernel tests is the template, so the
        # template is compiled and run there; the patches use its id.
        with open(os.path.join(RK, "shadow-hooks.c")) as fh:
            text = fh.read()
        want = hooks.render("kpbtest", True)
        self.assertTrue(text.endswith(" */\n\n" + want))
        sid = hooks.shadow_id("kpbtest")
        for patch in ("shadow.patch", "cumulative.patch"):
            with open(os.path.join(RK, patch)) as fh:
                self.assertIn("livepatch_shadow_get_or_alloc(pr, %s," % sid,
                              fh.read(), patch)


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class BuildCase(unittest.TestCase):
    """The fake tree of the pipeline test (needs the compiler), and a
    build() that checks the tree afterwards."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-unit.")
        cls.tree = os.path.join(cls.tmp, "tree")
        cls.src, cls.objdir, cls.patch, cls.before = tp.fake_tree(cls.tree)
        cls.srcdir = os.path.join(cls.tree, "src")
        cls.kernel = os.path.join(cls.objdir, "kernel.full")
        cls.kimg = KernelImage(cls.kernel)
        cls.env = mock.patch.dict(os.environ, {
            "KPB_TEST_CFLAGS": " ".join(
                tp.KFLAGS + ["-I", os.path.join(HERE, "stubs")])})
        cls.env.start()
        cls.count = 0

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        if not os.environ.get("KPB_KEEP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def work(self):
        type(self).count += 1
        return os.path.join(self.tmp, "w%d" % self.count)

    def args(self, **kw):
        w = self.work()
        a = dict(srcdir=self.srcdir, objdir=self.objdir,
                 workdir=os.path.join(w, "work"), patches=[self.patch],
                 strip=1, jobs=2, name="fix_demo", make_target=None,
                 make=FAKEMAKE, skip_compiler_check=False,
                 check_running=False, no_module=False, hooks=None,
                 buildpatch=None, output_dir=os.path.join(w, "out"),
                 keep_line_only=False, pre_patch=None, post_patch=None,
                 pre_unpatch=None, post_unpatch=None)
        a.update(kw)
        return argparse.Namespace(**a)

    def tree_state(self):
        kern = os.path.join(self.srcdir, "sys", "kern")
        state = {}
        for d in (kern, self.objdir):
            for name in sorted(os.listdir(d)):
                p = os.path.join(d, name)
                with open(p, "rb") as fh:
                    state[p] = (os.stat(p).st_mtime_ns, fh.read())
        return state

    def build(self, **kw):
        # However the build ends, the tree is as it was: sources, objects
        # and their timestamps, so make(1) has nothing to redo there.
        before = self.tree_state()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                return build.build(self.args(**kw)), err.getvalue()
            finally:
                self.assertEqual(self.tree_state(), before)
                out = tp.sh(["make", "-n", "kernel.full"], cwd=self.objdir,
                            env=dict(os.environ, LC_ALL="C"))
                self.assertEqual(out.count("\n"), 1, out)
                self.assertIn("is up to date", out)

    def write_patch(self, name, rel, old, new):
        import difflib
        p = os.path.join(self.tmp, name)
        with open(p, "w") as fh:
            fh.writelines(difflib.unified_diff(
                old.splitlines(True), new.splitlines(True),
                "a/" + rel, "b/" + rel))
        return p


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class BuildTest(BuildCase):

    # -- the whole command ---------------------------------------------------

    def test_build_module(self):
        ko, log = self.build()
        self.assertTrue(ko.endswith("/out/fix_demo.ko"))
        self.assertIn("building module (kernel format, no buildpatch(8))",
                      log)
        self.assertIn("enable: sysctl kern.patch.fix_demo.enable=1", log)
        pm = module.PatchModule(ko)
        self.assertEqual(pm.build_id, self.kimg.build_id)
        self.assertEqual([s["name"] for s in pm.sets], ["fix_demo"])
        self.assertEqual(sorted(pm.marked.values()),
                         list(range(len(pm.relocs))))
        rc, out, _err = main("inspect", "--kernel", self.kernel, ko)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("problem:", out)

    def test_build_with_hooks(self):
        hooks = os.path.join(self.tmp, "hooks.c")
        with open(hooks, "w") as fh:
            fh.write("int my_pre(void) { return 0; }\n"
                     "void my_post(int e) { (void)e; }\n")
        ko, _log = self.build(hooks=hooks, pre_patch="my_pre",
                              post_unpatch="my_post", name="hooked")
        pm = module.PatchModule(ko)
        self.assertEqual(pm.sets[0]["hooks"], {"pre_patch": "my_pre",
                                               "post_unpatch": "my_post"})
        rc, out, _err = main("inspect", ko)
        self.assertEqual(rc, 0)
        self.assertIn("set hooked: post_unpatch=my_post pre_patch=my_pre",
                      out)
        self.assertEqual(pm.objhooks, [])
        self.assertNotIn("GOT reference", _log)
        # What a compiler reads through the GOT in a hooks file (clang up
        # to 18: the stack protector's guard) is rewritten, as in the
        # code of the patch: the kernel's loader takes no such
        # relocation.
        with open(hooks, "a") as fh:
            fh.write('__asm__(".text\\n.globl my_guard\\nmy_guard:\\n"\n'
                     '    "\\tmovq\\tkpb_guard@GOTPCREL(%rip), %rax\\n"\n'
                     '    "\\tretq\\n");\n')
        ko, log = self.build(hooks=hooks, pre_patch="my_pre", name="relaxed")
        self.assertIn("note:   1 GOT reference(s) of the hooks file "
                      "rewritten as direct ones\n", log)
        ef = elf.ElfFile(ko)
        types = {r.type for sec in ef.sections if sec.type == elf.SHT_RELA
                 for r in ef.relas_for(sec.info)}
        self.assertFalse(types & set(elf.RELAXABLE_GOT_RELOCS))
        self.assertEqual(module.PatchModule(ko).sets[0]["hooks"],
                         {"pre_patch": "my_pre"})
        # Hooks for a module belong to a patch that changes it.
        with self.assertRaisesRegex(
                build.BuildError, "hooks for a.ko, b.ko, but the patch "
                "changes no module"):
            self.build(hooks=hooks, obj_coming=["b.ko=my_pre"],
                       obj_going=["a.ko=my_pre"])

    def test_cumulative_patch(self):
        # --replace is a set flag of kernel/: not for a kernel without
        # it, not through buildpatch(8).
        with self.assertRaisesRegex(
                build.BuildError, "--replace needs a kernel with 'options "
                "LIVEPATCH'.*this one has no live-patching code"):
            self.build(replace=True)
        side = mock.patch.object(KernelImage, "live_patch_side",
                                 new_callable=mock.PropertyMock)
        with side as prop:
            prop.return_value = "kpatch"
            with self.assertRaisesRegex(build.BuildError,
                                        "has the upstream code"):
                self.build(replace=True)
            prop.return_value = "livepatch"
            with self.assertRaisesRegex(
                    build.BuildError, "--replace cannot be used with "
                    "--buildpatch"):
                self.build(replace=True, buildpatch="auto")
            ko, _log = self.build(replace=True, name="all_fixes")
        pm = module.PatchModule(ko)
        self.assertEqual(pm.sets[0]["flags"], module.SET_REPLACE)
        rc, out, _err = main("inspect", ko)
        self.assertEqual(rc, 0)
        self.assertIn("set all_fixes: replace\n", out)
        self.assertEqual(pm.replaces, [])
        # Without it the flags stay 0, as the upstream side expects.
        ko, _log = self.build()
        self.assertEqual(module.PatchModule(ko).sets[0]["flags"], 0)

    def test_per_thread(self):
        # --per-thread is a set flag of kernel/, like --replace.
        with self.assertRaisesRegex(
                build.BuildError, "--per-thread needs a kernel with "
                "'options LIVEPATCH'.*this one has no live-patching code"):
            self.build(per_thread=True)
        side = mock.patch.object(KernelImage, "live_patch_side",
                                 new_callable=mock.PropertyMock)
        with side as prop:
            prop.return_value = "kpatch-jmp"
            with self.assertRaisesRegex(
                    build.BuildError, "has the upstream code, which "
                    "switches all threads at once"):
                self.build(per_thread=True)
            prop.return_value = "livepatch"
            with self.assertRaisesRegex(
                    build.BuildError, "--per-thread cannot be used with "
                    "--buildpatch"):
                self.build(per_thread=True, buildpatch="auto")
            # A function that does not start as a stub needs it to.
            why = mock.patch.object(
                KernelImage, "per_thread_problem",
                side_effect=lambda sym: "starts badly"
                if sym.name == "demo_helper" else None)
            with why, self.assertRaisesRegex(
                    build.BuildError, "--per-thread: the kernel cannot "
                    "switch these thread by thread: 'demo_helper' starts "
                    "badly$"):
                self.build(per_thread=True)
            free = mock.patch.object(KernelImage, "per_thread_problem",
                                     return_value=None)
            with free:
                ko, _log = self.build(per_thread=True, name="by_thread")
                both, _log = self.build(per_thread=True, replace=True,
                                        name="by_both")
            plain, _log = self.build()
        pm = module.PatchModule(ko)
        n = len(pm.sets[0]["funcs"])
        self.assertGreater(n, 1)
        self.assertEqual(pm.sets[0]["flags"], module.SET_PERTHREAD)
        self.assertEqual(pm.stubs, {"size": n * module.STUB_SIZE,
                                    "exec": True})
        self.assertEqual(module.stub_problems(pm), [])
        rc, out, _err = main("inspect", ko)
        self.assertEqual(rc, 0, out)
        self.assertIn("set by_thread: per-thread\n", out)
        rc, out, _err = main("inspect", "--json", ko)
        self.assertEqual(json.loads(out)["stubs"]["size"],
                         n * module.STUB_SIZE)
        self.assertEqual(module.PatchModule(both).sets[0]["flags"],
                         module.SET_REPLACE | module.SET_PERTHREAD)
        rc, out, _err = main("inspect", both)
        self.assertIn("set by_both: replace per-thread\n", out)
        # The room is the kernel's to fill: breakpoints until then, in a
        # section of its own that can be executed, behind a global symbol
        # the module keeps.
        ef = elf.ElfFile(ko)
        sym, = [s for s in ef.symbols if s.name == module.STUBS_SYMBOL]
        self.assertEqual((sym.bind, sym.type), (GLOBAL, OBJECT))
        sec = ef.sec(sym.shndx)
        self.assertEqual(sec.name, ".text.livepatch_stubs")
        self.assertEqual(bytes(sec.data[sym.value:sym.value + sym.size]),
                         b"\xcc" * (n * module.STUB_SIZE))
        # Without the option: no flag, no room, nothing to say.
        pm0 = module.PatchModule(plain)
        self.assertIsNone(pm0.stubs)
        self.assertEqual(module.stub_problems(pm0), [])
        self.assertFalse([s for s in elf.ElfFile(plain).symbols
                          if s.name == module.STUBS_SYMBOL])

        # What the kernel side refuses, inspect reports.
        def damaged(src, name, change):
            with open(src, "rb") as fh:
                data = bytearray(fh.read())
            change(data, module.PatchModule(src), elf.ElfFile(src))
            out = os.path.join(self.tmp, name)
            with open(out, "wb") as fh:
                fh.write(data)
            return out

        def set_flag(data, pm, ef):
            _kind, sec, off = [s for s in pm.spans if s[0] == "set"][0]
            struct.pack_into("<i", data, sec.offset + off +
                             module.LAYOUT["set"][1]["flags"],
                             module.SET_PERTHREAD)

        def shrink(data, pm, ef):
            s, = [s for s in ef.symbols if s.name == module.STUBS_SYMBOL]
            struct.pack_into("<Q", data, ef.symtab.offset + s.index * 24 +
                             16, module.STUB_SIZE)

        def no_exec(data, pm, ef):
            s, = [s for s in ef.symbols if s.name == module.STUBS_SYMBOL]
            shoff, = struct.unpack_from("<Q", data, 0x28)
            at = shoff + s.shndx * 64 + 8
            flags, = struct.unpack_from("<Q", data, at)
            struct.pack_into("<Q", data, at, flags & ~elf.SHF_EXECINSTR)

        def too_long(data, pm, ef):
            s, = [s for s in ef.symbols if s.name == module.STUBS_SYMBOL]
            struct.pack_into("<Q", data, ef.symtab.offset + s.index * 24 +
                             16, 1 << 20)

        rc, out, _err = main("inspect", damaged(plain, "flag.ko", set_flag))
        self.assertEqual(rc, 1)
        self.assertIn("problem: set fix_demo is switched thread by thread, "
                      "but the module has no room for stubs "
                      "('livepatch_stubs')\n", out)
        rc, out, _err = main("inspect", damaged(ko, "small.ko", shrink))
        self.assertEqual(rc, 1)
        self.assertIn("problem: room for 1 stub(s) (48 bytes), but %d "
                      "function(s)\n" % n, out)
        rc, out, _err = main("inspect", damaged(ko, "noexec.ko", no_exec))
        self.assertEqual(rc, 1)
        self.assertIn("problem: the room for stubs ('livepatch_stubs') is "
                      "not in a section that can be executed\n", out)
        rc, _out, err = main("inspect", damaged(ko, "long.ko", too_long))
        self.assertEqual(rc, 1)
        self.assertRegex(err, r"'livepatch_stubs' does not fit in section "
                              r"\.text\.livepatch_stubs")
        # And the build's own look at what it made.
        with open(os.path.join(os.path.dirname(os.path.dirname(ko)), "work",
                               "report.json")) as fh:
            rep = json.load(fh)
        ex = fake_extraction(
            funcs=[(f["name"], f["sympos"])
                   for f in rep["patched_functions"]],
            relocs=[(r["name"], r["sympos"])
                    for r in rep["static_references"]])
        for r, rr in zip(ex.relocs, rep["static_references"]):
            r.local_name = rr["symbol"]
        build.check_module(ko, "by_thread", [ex], self.kimg, True)
        with self.assertRaisesRegex(
                build.BuildError, "the set is marked as switched thread by "
                "thread$"):
            build.check_module(ko, "by_thread", [ex], self.kimg)
        with self.assertRaisesRegex(
                build.BuildError, "no room for stubs; the set is not marked "
                "as switched thread by thread$"):
            build.check_module(plain, "fix_demo", [ex], self.kimg, True)

    def test_cumulative_patch_for_chosen_sets(self):
        # --replace-set makes a cumulative patch too, and asks of the
        # kernel what --replace does.
        with self.assertRaisesRegex(build.BuildError,
                                    "--replace needs a kernel with"):
            self.build(replace_set=["fix_a"])
        side = mock.patch.object(KernelImage, "live_patch_side",
                                 new_callable=mock.PropertyMock)
        with side as prop:
            prop.return_value = "livepatch"
            with self.assertRaisesRegex(build.BuildError,
                                        "cannot be used with --buildpatch"):
                self.build(replace_set=["fix_a"], buildpatch="auto")
            for names, why in ((["all_fixes"], "cannot replace itself"),
                               (["fix_a", "fix_a"], "named twice"),
                               (["9lives"], "invalid name of a set")):
                with self.assertRaisesRegex(module.ModuleError, why):
                    self.build(replace_set=names, name="all_fixes")
            ko, _log = self.build(replace_set=["fix_a", "fix_b"],
                                  name="all_fixes")
        pm = module.PatchModule(ko)
        self.assertEqual(pm.sets[0]["flags"], module.SET_REPLACE)
        self.assertEqual(pm.replaces, [{"set": "all_fixes", "old": "fix_a"},
                                       {"set": "all_fixes", "old": "fix_b"}])
        rc, out, _err = main("inspect", ko)
        self.assertEqual(rc, 0)
        self.assertIn("set all_fixes: replace=fix_a,fix_b\n", out)
        rc, out, _err = main("inspect", "--json", ko)
        self.assertEqual(json.loads(out)["replaces"],
                         [{"set": "all_fixes", "old": "fix_a"},
                          {"set": "all_fixes", "old": "fix_b"}])
        # inspect names what the kernel side would refuse: here the set
        # is no longer a cumulative one.
        self.assertEqual(json.loads(out)["problems"], [])
        _kind, sec, off = [s for s in pm.spans if s[0] == "set"][0]
        at = sec.offset + off + module.LAYOUT["set"][1]["flags"]
        pm.elf.close()
        with open(ko, "r+b") as fh:
            fh.seek(at)
            fh.write(struct.pack("<i", 0))
        rc, out, _err = main("inspect", ko)
        self.assertEqual(rc, 1)
        for i in (0, 1):
            self.assertIn("problem: replace record %d: all_fixes is not a "
                          "cumulative set of the patch\n" % i, out)
        # On the command line: repeatable, with or without --replace.
        w = self.work()
        with side as prop, \
                mock.patch.object(tempfile, "tempdir", self.tmp):
            prop.return_value = "livepatch"
            rc, _out, err = main("build", "-s", self.srcdir, "-d",
                                 self.objdir, "-O", w, "--make", FAKEMAKE,
                                 "--replace-set", "fix_a", "--replace-set",
                                 "fix_b", self.patch)
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            [r["old"] for r in module.PatchModule(
                os.path.join(w, "fix_demo.ko")).replaces],
            ["fix_a", "fix_b"])

    def test_states_of_a_patch(self):
        # --state: only a kernel whose sets hand their state over.
        with self.assertRaisesRegex(build.BuildError, r"--state needs a "
                                    r"kernel .*; this one has none$"):
            self.build(state=["limit=2"])
        side = mock.patch.object(KernelImage, "live_patch_side",
                                 new_callable=mock.PropertyMock)
        has = mock.patch.object(build, "_HAS_STATES", "_start")
        with side as prop:
            prop.return_value = "livepatch"
            with self.assertRaisesRegex(build.BuildError, r"--state needs a "
                                        r"kernel .*an older version of it$"):
                self.build(state=["limit=2"])
            with has, self.assertRaisesRegex(
                    build.BuildError, "--state cannot be used with "
                    "--buildpatch"):
                self.build(state=["limit=2"], buildpatch="auto")
            with has:
                ko, _log = self.build(state=["limit=2", "form"])
        want = [{"set": "fix_demo", "name": "limit", "version": 2,
                 "flags": 0},
                {"set": "fix_demo", "name": "form", "version": 1,
                 "flags": 0}]
        pm = module.PatchModule(ko)
        self.assertEqual(pm.states, want)
        with self.assertRaisesRegex(build.BuildError, "failed: .*states "):
            build.check_module(ko, "fix_demo", [], self.kimg,
                               states=[("limit", 1), ("form", 1)])
        rc, out, _err = main("inspect", ko)
        self.assertEqual(rc, 0)
        self.assertIn("  state limit, version 2\n  state form, version 1\n",
                      out)
        rc, out, _err = main("inspect", "--json", ko)
        self.assertEqual(json.loads(out)["states"], want)
        # inspect names what the kernel side would refuse.
        spans = [s for s in pm.spans if s[0] == "state"]
        f = module.LAYOUT["state"][1]
        at = [sec.offset + off for _kind, sec, off in spans]
        pm.elf.close()
        with open(ko, "rb") as fh:
            good = fh.read()
        for i, name, value, why in (
                (0, "version", 0, "state record 0: the kernel does not take "
                                  "it ('limit', version 0, flags 0x0)"),
                (1, "flags", 4, "state record 1: the kernel does not take it "
                                "('form', version 1, flags 0x4)")):
            bad = bytearray(good)
            struct.pack_into("<i", bad, at[i] + f[name], value)
            with open(ko, "wb") as fh:
                fh.write(bad)
            rc, out, _err = main("inspect", ko)
            self.assertEqual(rc, 1)
            self.assertIn("problem: %s\n" % why, out)

    # -- a build that is ended ----------------------------------------------

    SLOWMAKE = r"""
import os, sys, time
if "-n" in sys.argv:
    # Asked about the patched tree: say so, and wait to be let on.
    open(%(ready)r, "w").close()
    for _ in range(1200):
        if os.path.exists(%(go)r):
            break
        time.sleep(0.05)
os.execv(sys.executable, [sys.executable, %(fakemake)r] + sys.argv[1:])
"""

    def stopped_build(self, send, ignore=None):
        """A build on the command line, kept at its 'make -n' with the
        tree patched; send(process) there.  Returns (exit code, what it
        wrote, the directory of its module)."""
        w = self.work()
        os.makedirs(w)
        ready, go = os.path.join(w, "ready"), os.path.join(w, "go")
        slow = os.path.join(w, "slowmake.py")
        with open(slow, "w") as fh:
            fh.write(self.SLOWMAKE % dict(
                ready=ready, go=go,
                fakemake=os.path.join(HERE, "stubs", "fakemake.py")))
        before = self.tree_state()

        def signals():
            # These tests may run under nohup(1) themselves.
            for s in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
                signal.signal(s, signal.SIG_IGN if s == ignore else
                              signal.SIG_DFL)
        p = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "kpatch-build"), "build",
             "-s", self.srcdir, "-d", self.objdir, "-O",
             os.path.join(w, "out"), "-w", os.path.join(w, "work"),
             "--make", "%s %s" % (sys.executable, slow), self.patch],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, start_new_session=True,
            preexec_fn=signals)
        try:
            for _ in range(1200):
                if os.path.exists(ready) or p.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertTrue(os.path.exists(ready), "the build never asked "
                            "make")
            # The test is about a tree that is patched at this moment.
            self.assertNotEqual(self.tree_state(), before)
            send(p)
            open(go, "w").close() if ignore is not None else None
            _out, err = p.communicate(timeout=120)
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
            if self.tree_state() != before:
                # Not to fail every test after this one.
                tp.sh(["patch", "-R", "-p1", "-s", "-f", "-d", self.srcdir,
                       "-i", self.patch])
                for path, (mtime, _data) in before.items():
                    os.utime(path, ns=(mtime, mtime))
                self.fail("the tree was left patched")
        self.assertEqual(self.tree_state(), before)
        out = tp.sh(["make", "-n", "kernel.full"], cwd=self.objdir,
                    env=dict(os.environ, LC_ALL="C"))
        self.assertIn("is up to date", out)
        return p.returncode, err, os.path.join(w, "out")

    def test_signal_puts_the_tree_back(self):
        # SIGTERM for the tool alone: its make is still running.
        rc, err, out = self.stopped_build(
            lambda p: p.send_signal(signal.SIGTERM))
        self.assertEqual(rc, 128 + signal.SIGTERM, err)
        self.assertIn("kpatch-build: stopped by signal %d; the source tree "
                      "is as it was" % signal.SIGTERM, err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(os.path.exists(os.path.join(out, "fix_demo.ko")))

    def test_signal_for_the_group_puts_the_tree_back(self):
        # A terminal that goes away: the tool and all it started get
        # SIGHUP.  Whether the tool sees the signal first or the end of
        # its make, the tree goes back.
        rc, err, _out = self.stopped_build(
            lambda p: os.killpg(p.pid, signal.SIGHUP))
        self.assertIn(rc, (128 + signal.SIGHUP, 1), err)
        self.assertNotIn("Traceback", err)

    def test_ignored_signal_stays_ignored(self):
        # Under nohup(1) the build goes on.
        rc, err, out = self.stopped_build(
            lambda p: p.send_signal(signal.SIGHUP), ignore=signal.SIGHUP)
        self.assertEqual(rc, 0, err)
        self.assertTrue(os.path.exists(os.path.join(out, "fix_demo.ko")))

    def test_patch_already_in_the_tree(self):
        # What a build ended by SIGKILL leaves: said in so many words,
        # and nothing is touched.
        before = self.tree_state()
        tp.sh(["patch", "-p1", "-s", "-f", "-d", self.srcdir, "-i",
               self.patch])
        try:
            left = self.tree_state()
            with self.assertRaises(build.BuildError) as cm, \
                    contextlib.redirect_stderr(io.StringIO()):
                build.build(self.args())
            self.assertRegex(str(cm.exception),
                             r"^%s is in the sources of %s already: take "
                             r"it out \(patch -R\)" % (self.patch,
                                                       self.srcdir))
            self.assertEqual(self.tree_state(), left)
        finally:
            tp.sh(["patch", "-R", "-p1", "-s", "-f", "-d", self.srcdir,
                   "-i", self.patch])
            for path, (mtime, _data) in before.items():
                os.utime(path, ns=(mtime, mtime))
        self.assertEqual(self.tree_state(), before)
        # A patch that fits neither way is refused as before.
        other = self.write_patch("nowhere.diff", "sys/kern/demo.c",
                                 "no such line\n", "another\n")
        with self.assertRaises(build.BuildError) as cm:
            self.build(patches=[other])
        self.assertIn("command failed", str(cm.exception))

    def test_held_signals_wait(self):
        if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
            self.skipTest("SIGINT is handled elsewhere")
        steps = []
        with self.assertRaises(KeyboardInterrupt):
            with build.held():
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.05)
                steps.append("end of what is held")
            time.sleep(0.05)
            steps.append("never")
        self.assertEqual(steps, ["end of what is held"])
        # And the handlers of a build are gone after it.
        stop = build.Stops()
        stop.begin()
        try:
            self.assertEqual(signal.getsignal(signal.SIGTERM), stop.handler)
            with self.assertRaises(build.Stopped) as cm:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.05)
            self.assertEqual(cm.exception.signum, signal.SIGTERM)
            # The second one ends nothing.
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
        finally:
            stop.end()
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_command_line_build_defaults(self):
        w = self.work()
        with mock.patch.dict(os.environ, {"KERNBUILDDIR": self.objdir}), \
                mock.patch.object(tempfile, "tempdir", self.tmp):
            rc, _out, err = main("build", "-s", self.srcdir, "-O", w,
                                 "--make", FAKEMAKE, self.patch)
        self.assertEqual(rc, 0, err)
        # Name from the patch file, work directory made on the spot.
        self.assertTrue(os.path.exists(os.path.join(w, "fix_demo.ko")))
        self.assertRegex(err, r"kernel image %s" % self.kernel)
        rc, _out, err = main("build", "-s", self.srcdir, "-d", self.objdir,
                             "-n", "bad-name", self.patch)
        self.assertEqual(rc, 1)
        self.assertIn("invalid --name 'bad-name'", err)

    def test_module_stage_failures(self):
        with mock.patch.dict(os.environ, {"KPB_FAKEMAKE": "no-ko"}):
            with self.assertRaisesRegex(build.BuildError,
                                        "did not produce .*fix_demo.ko"):
                self.build()
        with mock.patch.dict(os.environ, {"KPB_FAKEMAKE": "no-finalize"}):
            with self.assertRaisesRegex(build.BuildError,
                                        "module check of .* failed: marked "
                                        "symbols {}, expected"):
                self.build()
        # buildpatch(8) format: the stand-in for make has none.
        bp = os.path.join(self.tmp, "buildpatch")
        with self.assertRaisesRegex(build.BuildError,
                                    r"command failed \(1\)(.|\n)*no "
                                    r"buildpatch\(8\) here"):
            self.build(buildpatch=bp)
        _dir, log = self.build(buildpatch=bp, no_module=True)
        with open(os.path.join(_dir, "Makefile")) as fh:
            self.assertIn("BUILDPATCH=\t%s\n" % bp, fh.read())
        self.assertIn("--no-module", log)

    def test_check_module(self):
        ko, _log = self.build()
        w = os.path.dirname(os.path.dirname(ko))
        with open(os.path.join(w, "work", "report.json")) as fh:
            rep = json.load(fh)
        ex = fake_extraction(
            funcs=[(f["name"], f["sympos"])
                   for f in rep["patched_functions"]],
            relocs=[(r["name"], r["sympos"])
                    for r in rep["static_references"]])
        for r, rr in zip(ex.relocs, rep["static_references"]):
            r.local_name = rr["symbol"]
        build.check_module(ko, "fix_demo", [ex], self.kimg)
        with self.assertRaisesRegex(build.BuildError, "unexpected sets"):
            build.check_module(ko, "other", [ex], self.kimg)
        ex.funcs.reverse()
        ex.relocs.pop()
        with self.assertRaisesRegex(
                build.BuildError, "function records .*; relocation records "
                "differ; marked symbols"):
            build.check_module(ko, "fix_demo", [ex], self.kimg)
        other = types.SimpleNamespace(build_id=b"x" * 20)
        ex2 = fake_extraction(funcs=[(f["name"], f["sympos"])
                                     for f in rep["patched_functions"]])
        with self.assertRaisesRegex(build.BuildError,
                                    "build-id differs from the kernel's"):
            build.check_module(ko, "fix_demo", [ex2], other)
        with self.assertRaisesRegex(build.BuildError, "module check: "):
            build.check_module(self.kernel, "fix_demo", [ex], self.kimg)

    # -- what stops a build ---------------------------------------------------

    def test_nothing_to_patch(self):
        comment = self.write_patch(
            "comment.patch", "sys/kern/kern_demo.c", self.before,
            self.before.replace("the \"kernel\" version",
                                "a comment changed"))
        with self.assertRaisesRegex(build.BuildError,
                                    "no function changes found"):
            self.build(patches=[comment])

    def test_refused_changes(self):
        bad = os.path.join(self.srcdir, "sys", "kern", "kern_bad.c")
        with open(bad) as fh:
            old = fh.read()
        with open(os.path.join(tp.FIX, "bad_patched", "kern_bad.c")) as fh:
            new = fh.read()
        p = self.write_patch("bad.patch", "sys/kern/kern_bad.c", old, new)
        try:
            self.build(patches=[p])
        except build.BuildError as e:
            self.assertRegex(str(e), r"\d+ problem\(s\) found")
        else:
            self.fail("data changes accepted")
        with open(bad) as fh:
            self.assertEqual(fh.read(), old)

    def test_changed_data(self):
        bad = os.path.join(self.srcdir, "sys", "kern", "kern_bad.c")
        with open(bad) as fh:
            old = fh.read()
        p = self.write_patch("limit.patch", "sys/kern/kern_bad.c", old,
                             old.replace("bad_limit = 10", "bad_limit = 20"))
        with mock.patch.object(KernelImage, "live_patch_side", "livepatch"):
            with self.assertRaisesRegex(
                    build.BuildError, r"1 problem\(s\) found"):
                self.build(patches=[p])
            with self.assertRaisesRegex(build.BuildError, "older version"):
                self.build(patches=[p], change_data=["bad_limit"])
            with mock.patch.object(build, "_HAS_DATA", "demo_handler"):
                with self.assertRaisesRegex(build.BuildError,
                                            "--change-data nothing: "):
                    self.build(patches=[p],
                               change_data=["bad_limit", "nothing"])
                with self.assertRaisesRegex(build.BuildError,
                                            "no function"):
                    self.build(patches=[p], change_data=["bad_limit"],
                               per_thread=True)
                ko, _err = self.build(patches=[p], change_data=["bad_limit"])
        pm = module.PatchModule(ko)
        self.assertEqual([s["funcs"] for s in pm.sets], [[]])
        self.assertEqual([(r["set"], r["sym"], r["obj"], r["off"], r["size"])
                          for r in pm.data],
                         [("fix_demo", "bad_limit", "kernel", 0, 4)])
        with open(os.path.join(self.tmp, "w%d" % self.count, "work",
                               "report.json")) as fh:
            report = json.load(fh)
        self.assertEqual([d["name"] for d in report["static_data"]],
                         ["bad_limit"])

    def test_file_outside_the_kernel(self):
        extra = os.path.join(self.srcdir, "sys", "kern", "kern_unused.c")
        with open(extra, "w") as fh:
            fh.write("int unused(void) { return 1; }\n")
        self.addCleanup(os.unlink, extra)
        p = self.write_patch("unused.patch", "sys/kern/kern_unused.c",
                             "int unused(void) { return 1; }\n",
                             "int unused(void) { return 2; }\n")
        with self.assertRaisesRegex(build.BuildError,
                                    "make -n reports nothing to rebuild"):
            self.build(patches=[p])
        with open(extra) as fh:
            self.assertIn("return 1", fh.read())

    def test_assembly_is_refused(self):
        old = os.path.join(self.srcdir, "sys", "kern", "swtch.S")
        with open(old, "w") as fh:
            fh.write("nop\n")
        self.addCleanup(os.unlink, old)
        p = self.write_patch("swtch.patch", "sys/kern/swtch.S", "nop\n",
                             "ret\n")
        asm = build.CompileCmd(old, "swtch.o", ["cc", "-c", "swtch.S"])
        with mock.patch.object(build, "discover",
                               return_value={"swtch.o": asm}):
            with self.assertRaisesRegex(build.BuildError,
                                        "assembly sources changed, not "
                                        "supported: .*swtch.S"):
                self.build(patches=[self.patch, p])

        # It is not the patch that changed it: the tree is a newer one.
        newer = os.path.join(self.srcdir, "sys", "kern", "locore.S")
        with open(newer, "w") as fh:
            fh.write("nop\n")
        self.addCleanup(os.unlink, newer)
        obj = os.path.join(self.objdir, "kern_demo.o")
        t = os.stat(obj).st_mtime + 10
        os.utime(newer, (t, t))
        asm = build.CompileCmd(newer, obj, ["cc", "-c", "locore.S"])
        with mock.patch.object(build, "discover",
                               return_value={"locore.o": asm}):
            with self.assertRaisesRegex(
                    build.BuildError, "assembly sources are newer than "
                    r"their objects: \S*/locore\.S\.  The patch does not "
                    "touch them, so the tree is not the one that was built"):
                self.build()

    # The structure's size goes to assembly by genassym.sh, from the size
    # of these symbols.
    GENASSYM = ("#include <sys/kpbdemo.h>\n"
                "char DEMO_SIZEsign[sizeof(struct kpbdemo) < 0];\n"
                "char DEMO_SIZEw0[sizeof(struct kpbdemo) & 0xffff];\n")
    HEADER = ("#define KPBDEMO 5\n#ifndef __ASSEMBLER__\n"
              "struct kpbdemo { int a; int b; };\n#endif\n")
    ENTRY = ("#include <sys/kpbdemo.h>\n\t.text\n\t.globl kpb_entry\n"
             "kpb_entry:\n\tmovl\t$KPBDEMO, %eax\n\tret\n")

    def with_assembly(self, header, asm=ENTRY):
        """Build the test patch together with one that changes this
        header, which assembly code and genassym.c read."""
        kern = os.path.join(self.srcdir, "sys", "kern")
        files = {
            os.path.join(self.srcdir, "sys", "sys", "kpbdemo.h"):
                self.HEADER,
            os.path.join(kern, "demo_genassym.c"): self.GENASSYM,
            os.path.join(kern, "demo_entry.S"): asm}
        cmds = {}
        for path, text in files.items():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)
            self.addCleanup(lambda p=path: os.path.exists(p) and
                            os.unlink(p))
            if path.endswith(".h"):
                continue
            obj = os.path.splitext(os.path.basename(path))[0] + ".o"
            cmds[obj] = build.CompileCmd(path, obj, [
                tp.CC, "-target", "x86_64-unknown-freebsd16.0", "-c",
                "-I", os.path.join(self.srcdir, "sys"), path])
        p = self.write_patch("header.patch", "sys/sys/kpbdemo.h",
                             self.HEADER, header)
        real = build.discover
        with mock.patch.object(build, "discover", side_effect=lambda *a:
                               dict(real(*a), **cmds)):
            return self.build(patches=[self.patch, p],
                              skip_build_check=True)

    def test_assembly_behind_a_header(self):
        # make builds every assembly source again when a header changes
        # that genassym.c reads, which is most of them.  They are the same
        # after it as a rule.
        _ko, log = self.with_assembly(self.HEADER + "/* a comment */\n")
        self.assertIn("1 assembly object(s) stay as they are\n", log)
        self.assertNotIn("demo_genassym", log)
        with self.assertRaisesRegex(
                build.BuildError, r"changes the layout of structures that "
                r"assembly code or inline functions know from "
                r"demo_genassym\.c \(DEMO_SIZE\): not supported"):
            self.with_assembly(self.HEADER.replace("int b", "long b"))
        with self.assertRaisesRegex(
                build.BuildError, r"changes the code of \S*/demo_entry\.S "
                "through a header: assembly is not supported"):
            self.with_assembly(self.HEADER.replace("KPBDEMO 5",
                                                   "KPBDEMO 6"))

    # -- more than one patch, more than one build -----------------------------

    def test_patches_that_build_on_one_another(self):
        with open(self.src) as fh:
            old = fh.read()
        rel = os.path.relpath(self.src, self.srcdir)
        with open(self.patch) as fh:
            first = fh.read()
        with open(os.path.join(tp.FIX, "patched", "kern_demo.c")) as fh:
            mid = fh.read()
        self.assertIn(rel, first)
        new = mid.replace("demo_validate", "demo_verify")
        self.assertNotEqual(new, mid)
        second = self.write_patch("second.patch", rel, mid, new)
        ko, log = self.build(patches=[self.patch, second])
        names = [s.name for s in elf.ElfFile(ko).symbols]
        self.assertIn("demo_verify", names)
        self.assertNotIn("demo_validate", names)
        self.assertEqual(len(module.PatchModule(ko).sets), 1)
        with open(self.src) as fh:
            self.assertEqual(fh.read(), old)
        # In the other order the first one has nothing to change yet.
        with self.assertRaisesRegex(
                build.BuildError, r"second\.patch does not apply to \S+: "):
            self.build(patches=[second, self.patch])
        with self.assertRaisesRegex(
                build.BuildError, r"second\.patch does not apply to \S+ with "
                "the patches before it: "):
            self.build(patches=[self.patch, second, second])

    def test_one_build_at_a_time(self):
        # A build in the same tree waits until the patch of another one is
        # out of it.
        fd = os.open(self.srcdir, os.O_RDONLY)
        self.addCleanup(lambda: fd is None or os.close(fd))
        fcntl.flock(fd, fcntl.LOCK_EX)
        said = threading.Event()
        real = build.log

        def log(msg):
            real(msg)
            if msg.startswith("waiting for another kpatch-build"):
                said.set()
        before = self.tree_state()

        def other():
            # What the other build does meanwhile must not be seen.
            nonlocal fd
            self.assertTrue(said.wait(60))
            self.assertEqual(self.tree_state(), before)
            os.close(fd)
            fd = None
        t = threading.Thread(target=other)
        t.start()
        with mock.patch.object(build, "log", log):
            ko, text = self.build()
        t.join()
        self.assertTrue(os.path.exists(ko))
        self.assertIn("waiting for another kpatch-build that works in " +
                      os.path.realpath(self.srcdir), text)
        self.assertLess(text.index("waiting for"),
                        text.index("compiling patched"))

    # -- a tree that is not the kernel's --------------------------------------

    @contextlib.contextmanager
    def tree_with(self, *changes):
        """The source of the test tree with other text in it, as an
        update of the tree would bring; its time stays, so make sees
        nothing."""
        path = os.path.join(self.srcdir, "sys", "kern", "kern_demo.c")
        st = os.stat(path)
        with open(path) as fh:
            text = fh.read()
        new = text
        for a, b in changes:
            self.assertEqual(new.count(a), 1, a)
            new = new.replace(a, b)

        def put(t):
            with open(path, "w") as fh:
                fh.write(t)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        put(new)
        try:
            yield new
        finally:
            put(text)

    def test_tree_newer_than_the_kernel(self):
        def patch(text):
            return self.write_patch(
                "sw.patch", "sys/kern/kern_demo.c", text,
                text.replace("default: return 0", "default: return 9"))
        # Another change of the function the patch is for, which its diff
        # does not show.
        with self.tree_with(("demo_helper(10)", "demo_helper(77)")) as text:
            p = patch(text)
            with self.assertRaisesRegex(
                    build.BuildError, r"/kern_demo\.c: demo_switch\(\) of the "
                    "kernel is not the code that this source gives now.  The "
                    "tree is not the one that was built, or the build had "
                    r"other options; .*\(--skip-build-check builds the patch "
                    r"anyway\)"):
                self.build(patches=[p])
            ko, log = self.build(patches=[p], skip_build_check=True)
            self.assertTrue(os.path.isfile(ko))
            self.assertNotIn("comparing what is built", log)
        # One in a function the patch does not touch: a header or a
        # structure may be behind it.
        with self.tree_with(("demo: %s=%d", "demo: %s=%x"),
                            ("return demo_helper(arg);",
                             "return demo_helper(arg) + 5;")) as text:
            p = patch(text)
            with self.assertRaisesRegex(build.BuildError,
                                        r"demo_handler\(\) of the kernel is"):
                self.build(patches=[p])
        # The same code with another string: the object tells.
        obj = os.path.join(self.objdir, "kern_demo.o")
        with self.tree_with(("demo: %s=%d", "demo: %s=%x")) as text:
            p = patch(text)
            with self.assertRaisesRegex(
                    build.BuildError, r"kern_demo\.c: \.rodata\.str\S* "
                    r"differs in \S*/kern_demo\.o and in what this source "
                    "gives now"):
                self.build(patches=[p])
            # Without it (a directory from a snapshot) nothing does; a
            # snapshot compares the sources.
            os.rename(obj, obj + ".kept")
            try:
                build.check_in_tree("kern_demo.c", obj, obj + ".kept",
                                    self.kimg, "the kernel")
            finally:
                os.rename(obj + ".kept", obj)
        # A change that no code shows, and the tree of the kernel.
        with self.tree_with(('/* Demo translation unit: the "kernel" '
                             "version. */", "/* Demo. */")) as text:
            _ko, log = self.build(patches=[patch(text)])
        self.assertIn("comparing what is built with what the original "
                      "sources give now", log)

    def test_sources_newer_than_their_objects(self):
        # The patch changes one file; make has another to build again.
        other = os.path.join(self.srcdir, "sys", "kern", "kern_other.c")
        st = os.stat(other)
        t = os.stat(os.path.join(self.objdir, "kern_other.o")).st_mtime + 10
        os.utime(other, (t, t))
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                build.build(self.args())
        finally:
            os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertIn("note: 1 source(s) that the patch does not touch are "
                      "newer than their objects (%s): the tree has changed "
                      "since the build" % other, err.getvalue())
        self.assertNotIn("that the patch does not touch", self.build()[1])

    @unittest.skipUnless(shutil.which("llvm-objcopy") or
                         shutil.which("objcopy"), "needs objcopy")
    def test_same_code(self):
        obj = os.path.join(self.objdir, "kern_demo.o")
        # What ctfconvert(1) does to an object: a section more, the
        # symbol table and the strings written again.
        ctf = os.path.join(self.tmp, "ctf.o")
        data = os.path.join(self.tmp, "ctf")
        with open(data, "wb") as fh:
            fh.write(b"ctf")
        tp.sh([shutil.which("llvm-objcopy") or shutil.which("objcopy"),
               "--add-section", ".SUNW_ctf=" + data,
               "--strip-debug", obj, ctf])
        with open(obj, "rb") as a, open(ctf, "rb") as b:
            self.assertNotEqual(a.read(), b.read())
        self.assertEqual(build.same_code(obj, ctf), [])
        self.assertEqual(build.other_functions(ctf, self.kimg), [])

        def compiled(name, text, *flags):
            src = os.path.join(self.tmp, name + ".c")
            with open(src, "w") as fh:
                fh.write(text)
            tp.sh([tp.CC, "-c"] + tp.KFLAGS + list(flags) +
                  [src, "-o", src[:-2] + ".o"])
            return src[:-2] + ".o"
        text = ("int x(int), y(int);\n%sint first(int v) "
                "{ return (%s(v) + 1); }\nint second(int v) "
                "{ return (y(v) + 2); }\n")
        one = compiled("one", text % ("", "x"))
        # Another function is called: only the relocation says so.
        self.assertEqual(build.same_code(one, compiled(
            "two", text % ("", "y"))), ["the relocations of .text"])
        # A symbol of another kind, and a section more.
        self.assertEqual(build.same_code(one, compiled(
            "three", (text % ("", "x")).replace(
                "int second", "__attribute__((weak)) int second"))),
            ["the symbols"])
        self.assertEqual(build.same_code(one, compiled(
            "four", text % ("int more = 3; ", "x"))),
            ["the list of sections"])
        # Of the kernel: functions it does not have, and one that has
        # another length there; a weak one is not looked at.
        self.assertEqual(build.other_functions(one, self.kimg),
                         ["first", "second"])
        self.assertEqual(build.other_functions(compiled(
            "five", "int demo_unchanged(int v) { return (v); }\n"
            "__attribute__((weak)) int demo_handler(int v) "
            "{ return (v); }\n"), self.kimg), ["demo_unchanged"])

    def test_patch_that_does_not_apply(self):
        p = self.write_patch("stale.patch", "sys/kern/kern_demo.c",
                             "int nothing_like_it;\n", "int at_all;\n")
        with self.assertRaisesRegex(build.BuildError, "command failed"):
            self.build(patches=[p])

    def test_patch_that_removes_a_file(self):
        # The file comes back with its old timestamp (build() checks).
        rel = "sys/kern/kern_other.c"
        with open(os.path.join(self.srcdir, rel)) as fh:
            lines = fh.read().splitlines(True)
        p = os.path.join(self.tmp, "remove.patch")
        with open(p, "w") as fh:
            fh.write("--- a/%s\n+++ /dev/null\n@@ -1,%d +0,0 @@\n" %
                     (rel, len(lines)))
            fh.writelines("-" + line for line in lines)
        with self.assertRaisesRegex(build.BuildError, "command failed"):
            self.build(patches=[p])

    def test_running_kernel_check(self):
        with mock.patch.object(build, "running_build_id",
                               return_value=None):
            with self.assertRaisesRegex(build.BuildError,
                                        "running kernel build-id None "
                                        "differs"):
                self.build(check_running=True)
        with mock.patch.object(build, "running_build_id",
                               return_value=self.kimg.build_id_hex):
            self.build(check_running=True, no_module=True)
        rid = build.running_build_id()      # no such sysctl on Linux
        self.assertTrue(rid is None or int(rid, 16) >= 0)
        with mock.patch.object(build.subprocess, "run",
                               return_value=types.SimpleNamespace(
                                   stdout="ABCDEF0123\n")):
            self.assertEqual(build.running_build_id(), "abcdef0123")
        with mock.patch.object(build.subprocess, "run",
                               return_value=types.SimpleNamespace(
                                   stdout="\n")):
            self.assertIsNone(build.running_build_id())
        with mock.patch.object(build.subprocess, "run",
                               side_effect=OSError("no sysctl")):
            self.assertIsNone(build.running_build_id())

    def test_no_kernel_in_build_directory(self):
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(empty, exist_ok=True)
        with self.assertRaisesRegex(build.BuildError,
                                    "no kernel.full or kernel in"):
            self.build(objdir=empty)

    # -- pieces ----------------------------------------------------------------

    def test_run(self):
        with self.assertRaisesRegex(build.BuildError, "no-such-tool-kpb: "):
            build.run(["no-such-tool-kpb"])
        with self.assertRaisesRegex(build.BuildError,
                                    r"command failed \(3\): sh -c "
                                    r"'echo oops >&2; exit 3'\noops"):
            build.run(["sh", "-c", "echo oops >&2; exit 3"], capture=True)
        with self.assertRaisesRegex(build.BuildError,
                                    r"command failed \(1\): false\n$"):
            build.run(["false"])
        self.assertEqual(build.run(["echo", "hi"], capture=True), "hi\n")
        self.assertIsNone(build.run(["true"]))

    def test_compiler_check(self):
        gcc = os.path.join(self.tmp, "fake-gcc")
        with open(gcc, "w") as fh:
            fh.write("#!/bin/sh\necho 'gcc (GCC) 13.2.0'\n")
        os.chmod(gcc, 0o755)
        odd = os.path.join(self.tmp, "fake-odd")
        with open(odd, "w") as fh:
            fh.write("#!/bin/sh\necho 'some compiler'\n")
        os.chmod(odd, 0o755)
        self.assertEqual(build.compiler_version([gcc], None),
                         (("gcc", "13.2.0"), "gcc (GCC) 13.2.0"))
        self.assertEqual(build.compiler_version([odd], None),
                         (None, "some compiler"))
        # The kernel's commands give the target as two arguments; its
        # value comes along (until 2026-12-20 it did not, and --version
        # was asked for the target '--sysroot=/x').
        cmd = build.CompileCmd("x.c", "x.o", [
            "/usr/bin/ccache", gcc, "-target", "x86_64-unknown-freebsd15.0",
            "--sysroot=/x", "-B/y", "-c", "-O2", "x.c"])
        self.assertEqual(build.compiler_argv(cmd), [
            gcc, "-target", "x86_64-unknown-freebsd15.0", "--sysroot=/x",
            "-B/y"])
        cmd = build.CompileCmd("x.c", "x.o", [
            gcc, "--target=x86_64-unknown-freebsd15.0", "-c", "--sysroot",
            "/x", "-B", "/y", "-Bz", "-O2", "x.c", "-target"])
        self.assertEqual(build.compiler_argv(cmd), [
            gcc, "--target=x86_64-unknown-freebsd15.0", "--sysroot", "/x",
            "-B", "/y", "-Bz", "-target"])
        ident = os.path.join(self.tmp, "ident")
        with self.assertRaisesRegex(
                build.BuildError, "compiler mismatch: kernel built with "
                r"clang \d+\.\d+\.\d+, current compiler is "
                r"'gcc \(GCC\) 13.2.0'"):
            build.check_compiler(self.kimg,
                                 build.CompileCmd("x.c", "x.o", [gcc]), None,
                                 ident)
        bare = KernelImage(image(os.path.join(self.tmp, "bare"),
                                 [("f", 16, 8, FUNC, GLOBAL)]))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            build.check_compiler(bare, build.CompileCmd("x.c", "x.o", [gcc]),
                                 None, ident)
        self.assertIn("compiler not verified", err.getvalue())

    def fake_clang(self, name, version, mark):
        """A compiler that says it is version and writes mark into the
        .comment of the object it makes (none for None; no object for
        False)."""
        path = os.path.join(self.tmp, name)
        with open(path, "w") as fh:
            fh.write(
                "#!%s\nimport sys\nsys.path.insert(0, %r)\n"
                "from kpb import elf\n"
                "a = sys.argv[1:]\n"
                "if '--version' in a:\n"
                "    print(%r)\n"
                "    sys.exit(0)\n"
                "mark = %r\n"
                "if mark is False:\n"
                "    sys.exit('cannot compile')\n"
                "w = elf.ElfWriter()\n"
                "if mark is not None:\n"
                "    w.add_section('.comment', elf.SHT_PROGBITS, 0,\n"
                "                  b'\\0' + mark.encode() + b'\\0')\n"
                "w.write(a[a.index('-o') + 1])\n" %
                (sys.executable, ROOT, version, mark))
        os.chmod(path, 0o755)
        return path

    def test_compiler_identity(self):
        # The same version is not enough: what the compiler writes into
        # an object's .comment must be what the kernel's has.
        line = [c for c in self.kimg.compiler_ids
                if KernelImage.ident_version(c)][0]
        ver = KernelImage.ident_version(line)
        ident = os.path.join(self.tmp, "ident2")
        same = self.fake_clang("cc-same", line, line)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            build.check_compiler(self.kimg, build.CompileCmd(
                "x.c", "x.o", [same, "-target", "x86_64-unknown-freebsd15.0",
                               "-c", "x.c"]), None, ident)
        self.assertEqual(err.getvalue(), "")
        with open(os.path.join(ident, "kpb-ident.c")) as fh:
            self.assertEqual(fh.read(), build.IDENT_SOURCE)
        other = self.fake_clang("cc-other", line,
                                "Vendor clang version %s (other)" % ver[1])
        with self.assertRaisesRegex(
                build.BuildError,
                r"compiler mismatch: the kernel was built by '%s', the "
                r"current compiler writes 'Vendor clang version %s "
                r"\(other\)': clang %s of another build" % (
                    re.escape(line), re.escape(ver[1]), re.escape(ver[1]))):
            build.check_compiler(self.kimg, build.CompileCmd(
                "x.c", "x.o", [other]), None, ident)
        broken = self.fake_clang("cc-broken", line, False)
        with self.assertRaisesRegex(
                build.BuildError, r"the compiler '%s' made no object that "
                r"tells what it writes into \.comment \(command failed "
                r"\(1\): [^\n]*\ncannot compile\); pass "
                r"--skip-compiler-check" %
                re.escape(line)):
            build.check_compiler(self.kimg, build.CompileCmd(
                "x.c", "x.o", [broken]), None, ident)
        silent = self.fake_clang("cc-silent", line, None)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            build.check_compiler(self.kimg, build.CompileCmd(
                "x.c", "x.o", [silent]), None, ident)
        self.assertIn("writes no .comment; only its version", err.getvalue())
        # The real one, which built the fake kernel.
        build.check_compiler(self.kimg, build.CompileCmd(
            "x.c", "x.o", [tp.CC, "-c", "x.c"]), None, ident)

    def test_find_buildpatch(self):
        w = self.work()
        os.makedirs(w)
        a = self.args(buildpatch="rel/buildpatch")
        self.assertEqual(build.find_buildpatch(a, w, {}),
                         os.path.abspath("rel/buildpatch"))
        a = self.args(buildpatch="auto")
        with mock.patch.object(shutil, "which", return_value="/x/buildpatch"):
            self.assertEqual(build.find_buildpatch(a, w, {}),
                             "/x/buildpatch")
        with mock.patch.object(shutil, "which", return_value=None):
            with self.assertRaisesRegex(build.BuildError,
                                        "buildpatch not found and .* does "
                                        "not exist"):
                build.find_buildpatch(a, w, {})
            # The tool's directory is there: it is built with make.
            tooldir = os.path.join(self.srcdir, "tools", "tools",
                                   "buildpatch")
            os.makedirs(tooldir)
            self.addCleanup(shutil.rmtree,
                            os.path.join(self.srcdir, "tools"))
            with open(os.path.join(tooldir, "Makefile"), "w") as fh:
                fh.write("all:\n\ttouch $(MAKEOBJDIR)/buildpatch\n")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                got = build.find_buildpatch(self.args(buildpatch="auto",
                                                      make="make"), w,
                                            dict(os.environ))
            self.assertEqual(got, os.path.join(w, "buildpatch-obj",
                                               "buildpatch"))
            with open(os.path.join(tooldir, "Makefile"), "w") as fh:
                fh.write("all:\n\ttrue\n")
            os.unlink(got)
            with contextlib.redirect_stderr(err):
                with self.assertRaisesRegex(build.BuildError,
                                            "did not produce"):
                    build.find_buildpatch(self.args(buildpatch="auto",
                                                    make="make"), w,
                                          dict(os.environ))

    # -- symbols the kernel does not have -------------------------------------

    def compile_pair(self, name, orig, patched):
        out = []
        for tag, text in (("orig", orig), ("patched", patched)):
            d = os.path.join(self.tmp, name + "-" + tag)
            os.makedirs(d, exist_ok=True)
            src = os.path.join(d, name + ".c")
            with open(src, "w") as fh:
                fh.write(text)
            obj = src[:-2] + ".o"
            tp.sh([tp.CC, "-c"] + tp.KFLAGS + tp.SPLIT + [src, "-o", obj])
            out.append(obj)
        return out

    def test_symbols_the_kernel_lacks(self):
        o, p = self.compile_pair("ghost", GHOST_ORIG, GHOST_PATCHED)
        oi, pi = diff.ObjInfo(o), diff.ObjInfo(p)
        d = diff.diff_objects(oi, pi)
        self.assertEqual(d.changed, ["demo_handler", "ghost_entry",
                                     "kpatch_fake"])
        self.assertTrue(any("kpatch_* functions cannot be patched" in e
                            for e in d.errors), d.errors)
        d.errors = []
        out = os.path.join(self.tmp, "ghost.o")
        ex = extract.extract(d, pi, self.kimg, 0, out)
        errors, warnings = "\n".join(ex.errors), "\n".join(ex.warnings)
        self.assertIn("changed function 'ghost_entry' not found in the "
                      "kernel", errors)
        self.assertIn("writable static 'ghost_state' is not in the kernel "
                      "symbol table", errors)
        self.assertIn("duplicating it would split its state", errors)
        self.assertIn("static 'ghost_helper' is not in the kernel symbol "
                      "table", warnings)
        self.assertIn("a copy is linked into the patch", warnings)
        self.assertIn("external 'ghost_extern' is not in the kernel symbol "
                      "table", warnings)
        self.assertEqual(ex.missing, ["ghost_extern"])
        # Another object of the same patch that defines it: one module
        # is linked from both, and nothing is missing.
        other = extract.Extraction(1, "other.c", "kpb_tu1.o")
        extract.settle_externals([ex, other])
        self.assertIn("ghost_extern", "\n".join(ex.warnings))
        other.provides.add("ghost_extern")
        extract.settle_externals([ex, other])
        self.assertEqual(ex.missing, [])
        self.assertNotIn("ghost_extern", "\n".join(ex.warnings))
        self.assertIn("ghost_helper", "\n".join(ex.warnings))
        self.assertIn("ghost_helper", ex.copied)
        self.assertIn("ghost_table", ex.copied)
        self.assertEqual([f.name for f in ex.funcs], ["demo_handler"])
        # A global of the object that the kernel has is the kernel's;
        # one it lacks cannot be reached.
        self.assertIn("reference to global 'ghost_public' cannot be "
                      "satisfied", errors)
        self.assertNotIn("demo_unchanged", errors + warnings)
        self.assertEqual(d.new_objects, ["fresh_counter"])
        new = elf.ElfFile(out)
        self.addCleanup(new.close)
        syms = {s.name: s for s in new.symbols if s.name}
        self.assertEqual(new.sec(syms["fresh_counter"].shndx).type,
                         elf.SHT_NOBITS)
        self.assertEqual(syms["demo_unchanged"].shndx, elf.SHN_UNDEF)
        self.assertEqual(syms["ghost_public"].shndx, elf.SHN_UNDEF)
        self.assertEqual(syms["ghost_helper"].bind, elf.STB_LOCAL)

    def test_names_numbered_by_the_compiler(self):
        o, p = self.compile_pair("num", NUMBERED_SRC % "",
                                 NUMBERED_SRC % '\tsink("first");')
        oi, pi = diff.ObjInfo(o), diff.ObjInfo(p)
        self.assertIn("first.seen.1", oi.objects)
        self.assertIn("first.seen.2", pi.objects)
        secs = sorted(s.name for s in pi.elf.sections
                      if "switch.table" in s.name)
        self.assertNotEqual(secs, sorted(s.name for s in oi.elf.sections
                                         if "switch.table" in s.name))
        d = diff.diff_objects(oi, pi)
        # second() refers to its tables by other names, and is the same.
        self.assertEqual(d.changed, ["first"])
        self.assertEqual((d.new_objects, d.errors, d.warnings), ([], [], []))
        self.assertEqual(d.renamed, {"first.seen.2": "first.seen.1"})
        self.assertEqual(d.as_dict()["renamed"], d.renamed)
        # The new code uses the static of the original by its name
        # there.
        names = []
        real = self.kimg.find

        def find(name, *a, **kw):
            names.append(name)
            if name.startswith("first.seen"):
                return 7, None
            if name == "first":
                return real("demo_handler", want_local=False)
            return real(name, *a, **kw)
        with mock.patch.object(self.kimg, "find", side_effect=find):
            ex = extract.extract(d, pi, self.kimg, 0,
                                 os.path.join(self.tmp, "num.o"))
        self.assertEqual(sorted((r.real_name, r.sympos) for r in ex.relocs
                                if r.real_name.startswith("first")),
                         [("first.seen", 7), ("first.seen.1", 7)])
        self.assertNotIn("first.seen.2", names)
        self.assertEqual(ex.errors, [])
        err = io.StringIO()
        build.print_report([d], [ex], err)
        self.assertIn("    renamed  first.seen.2, first.seen.1 in the "
                      "original (numbered by the compiler)", err.getvalue())
        # One more static of the name: which is which cannot be told,
        # and new code that uses one of them is refused.
        o, p = self.compile_pair(
            "num2", NUMBERED_SRC % "",
            NUMBERED_SRC % '\tif (v == -1) {\n\t\tstatic int seen;'
            '\n\t\treturn (seen++);\n\t}')
        pi = diff.ObjInfo(p)
        d = diff.diff_objects(diff.ObjInfo(o), pi)
        self.assertEqual(d.renamed, {})
        self.assertEqual(d.ambiguous,
                         ["first.seen", "first.seen.1", "first.seen.2"])
        self.assertEqual(d.changed, ["first"])
        with mock.patch.object(self.kimg, "find", side_effect=find):
            ex = extract.extract(d, pi, self.kimg, 0,
                                 os.path.join(self.tmp, "num2.o"))
        self.assertEqual(
            sorted(e for e in ex.errors if "first.seen" in e),
            ["static '%s' cannot be told from the others of its name: "
             "clang numbers them in the order of the file, and the patch "
             "adds, moves or takes away one (first.seen, first.seen.1, "
             "first.seen.2); give the new one another name" % n
             for n in d.ambiguous])

    @contextlib.contextmanager
    def everything_found(self, matches=lambda name: [
            elf.Symbol(1, name, 0x12, 0, 1, 64, 8, None)]):
        """The kernel has every symbol, and every function of it can be
        patched."""
        with mock.patch.object(self.kimg, "find",
                               return_value=(3, None)), \
                mock.patch.object(self.kimg, "matches", matches), \
                mock.patch.object(self.kimg, "check_patchable",
                                  return_value=[]), \
                mock.patch.object(self.kimg, "per_thread_problem",
                                  return_value=None), \
                mock.patch.object(self.kimg, "endless", return_value=False):
            yield

    def extract_pair(self, name, orig, patched, target=None, **kw):
        """(diff, extraction, {function: [(offset, type, symbol, addend)]}
        of the patch object) of two sources; every symbol of theirs is
        found in the kernel, or in the module target."""
        o, p = self.compile_pair(name, orig, patched)
        pi = diff.ObjInfo(p)
        d = diff.diff_objects(diff.ObjInfo(o), pi)
        out = os.path.join(self.tmp, name + ".o")
        with self.everything_found(**kw):
            ex = extract.extract(d, pi, self.kimg, 0, out, target)
        relas = {}
        if os.path.exists(out):
            new = elf.ElfFile(out)
            self.addCleanup(new.close)
            for sec in new.sections:
                for r in new.relas_for(sec.index):
                    sym = new.symbols[r.sym]
                    relas.setdefault(sec.name, []).append(
                        (r.offset, r.type, sym.name or
                         new.sec(sym.shndx).name, r.addend))
        return d, ex, relas

    def test_statics_that_a_patch_moves(self):
        # Two statics of one name are 'go.n' and 'go.n.1', by their order.
        up = """
                if (v > 0) {
                        static int n;
                        n += v;
                        seen(n);
                }"""
        down = """
                if (v < 0) {
                        static int n;
                        n -= v;
                        gone(n);
                }"""
        src = """
        #define ONCE(f) do { static int once; if (!once++) f(1); } while (0)
        void seen(int);
        void gone(int);
        void go(int v);
        void
        go(int v)
        {%s
        }
        """
        other = down.replace("v < 0", "v < -1")
        once = "\n\t\tif (v == 1)\n\t\t\tONCE(seen);\n\t\tif (v == 2)" \
               "\n\t\t\tONCE(gone);"

        def run(name, a, b, known=True):
            a, b = src % a, src % b
            patch = "".join(difflib.unified_diff(
                a.splitlines(True), b.splitlines(True), "a/x.c", "b/x.c"))
            touched = patchmap.Touched([patch]) if known else None
            real = diff.diff_objects
            with mock.patch.object(
                    diff, "diff_objects",
                    lambda o, p: real(o, p, None, touched)):
                d, ex, _relas = self.extract_pair(name, a, b)
            self.assertEqual((d.changed, d.errors), (["go"], []))
            return d, ex
        d, ex = run("swap", up + down, down + up)
        self.assertEqual(d.ambiguous, ["go.n", "go.n.1"])
        self.assertEqual(sorted(e[:42] for e in ex.errors),
                         ["static 'go.n' cannot be told from the othe",
                          "static 'go.n.1' cannot be told from the ot"])
        self.assertIn("adds, moves or takes away one", ex.errors[0])
        # A change elsewhere leaves them in their order; no more is known
        # of them, and the report says so once.
        for name, a, b, known in (
                ("stay", up + down, up + other, True),
                ("nopatch", up + down, down + up, False),
                ("macro", once, once.replace("seen", "tmp").replace(
                    "gone", "seen").replace("tmp", "gone"), True)):
            d, ex = run(name, a, b, known)
            self.assertEqual((d.ambiguous, ex.errors), ([], []), name)
            self.assertEqual(len(d.numbered), 2)
            warned = [w for w in ex.warnings if "by a number" in w]
            self.assertEqual(len(warned), 1, name)
            self.assertIn("is one of 2 that the compiler", warned[0])
            self.assertIn("through a macro", warned[0])
        # The parts of a structure: which there are depends on the lines
        # that name it.
        parts = """
                static struct { int a; int b; int c; int d; } st;
                st.a += v;
                st.c -= v;
                seen(st.a);
                gone(st.c);"""
        for name, a, b, known, warned in (
                ("parts", "", "\n\t\tseen(v);", True, 0),
                ("partsnp", "", "\n\t\tseen(v);", False, 1),
                ("field", "", "\n\t\tseen(st.a);", True, 1)):
            d, ex = run(name, parts + a, parts + b, known)
            self.assertEqual((d.ambiguous, ex.errors), ([], []))
            self.assertEqual({r.real_name for r in ex.relocs},
                             {"go.st.0", "go.st.1"})
            self.assertEqual(len([w for w in ex.warnings
                                  if "parts of a structure" in w]), warned,
                             name)
        # One static of a name: nothing to confuse, and nothing to say.
        d, ex = run("single", up, up.replace("v > 0", "v > 1"))
        self.assertEqual((d.numbered, d.ambiguous, ex.errors, ex.warnings),
                         ({}, [], [], []))

    def test_a_function_with_two_names(self):
        # __strong_reference() and #pragma weak (dbuf_add_ref() of ZFS):
        # one function with one place in the kernel.
        src = """
        void seen(int);
        void go(int v) __attribute__((noinline));
        void use(int v);
        #pragma weak also_go = go
        void also_go(int v);
        extern __typeof(go) strong_go __attribute__((alias("go")));
        void
        go(int v)
        {
                seen(v%s);
        }
        void
        use(int v)
        {
                also_go(v);
                strong_go(v%s);
                go(v);
        }
        """

        def calls(relas):
            return sorted(r[2] for rs in relas.values() for r in rs
                          if r[1] in (elf.R_X86_64_PLT32,
                                      elf.R_X86_64_PC32))
        syms = [elf.Symbol(1, n, 0x12, 0, 1, v, 8, None)
                for n, v in (("go", 64), ("also_go", 64), ("strong_go", 64),
                             ("use", 0), ("seen", 0))]
        there = {s.name: [s] for s in syms}

        def run(name, a, b):
            return self.extract_pair(name, a, b,
                                     matches=lambda n: there.get(n, []))
        d, ex, relas = run("alias", src % ("", ""), src % (" + 1", " + 1"))
        self.assertEqual((d.changed, d.errors, ex.errors),
                         (["go", "use"], [], []))
        self.assertEqual([f.name for f in ex.funcs], ["go", "use"])
        self.assertEqual(calls(relas), ["__kpb_new_0_go"] * 3 + ["seen"])
        # Another file has a function of the weak name, which the linker
        # took: that call goes there.
        there["also_go"] = [elf.Symbol(1, "also_go", 0x12, 0, 1, 128, 8,
                                       None)]
        d, ex, relas = run("weaker", src % ("", ""), src % (" + 1", " + 1"))
        self.assertEqual(calls(relas), ["__kpb_new_0_go"] * 2 +
                         ["also_go", "seen"])
        # Only the caller changes.
        d, ex, relas = run("caller", src % ("", ""), src % ("", " + 1"))
        self.assertEqual(d.changed, ["use"])
        # (clang itself writes go for strong_go.)
        self.assertEqual(calls(relas), ["also_go", "go", "go"])
        # A new function with two names has both in the patch.
        plain = "void old(int v);\nvoid old(int v) { }\n"
        there.clear()
        d, ex, relas = run("newer", plain, plain + src % ("", ""))
        self.assertEqual((d.new_funcs, d.errors), (["go", "use"], []))
        self.assertLessEqual({"go", "also_go", "strong_go"}, ex.provides)
        # One that becomes another name of a function, or stops being
        # one: its place in the kernel would go on as it was.
        apart = src.replace("extern __typeof(go) strong_go "
                            "__attribute__((alias(\"go\")));",
                            "void strong_go(int v);\n"
                            "void strong_go(int v) { seen(v + 9); }")
        self.assertNotEqual(apart, src)
        for name, a, b, why in (
                ("join", apart, src, "'strong_go' is another name of 'go' "
                 "now, and was a function of its own; not supported"),
                ("split", src, apart, "'strong_go' is a function of its own "
                 "now, and was another name of 'go'; not supported"),
                ("more", src.replace("#pragma weak also_go = go", ""), src,
                 "'also_go' is another name of 'go' now, and was none; not "
                 "supported")):
            o, p = self.compile_pair(name, a % ("", ""), b % ("", ""))
            d = diff.diff_objects(diff.ObjInfo(o), diff.ObjInfo(p))
            self.assertEqual(d.errors, [why])

    def test_strings_with_a_symbol(self):
        # clang gives a string a symbol when code refers to the middle of
        # it; its number is no part of a name.
        src = """
        void seen(const char *);
        void go(void);
        void other(int v);
        void
        other(int v)
        {%s
                seen(&"zvol/of a pool"[5]);
        }
        void
        go(void)
        {
                seen(&"zfs/of nobody"[4]);
                seen("whole");
        }
        """
        o, p = self.compile_pair("strs", src % "", src %
                                 "\n\t\tif (v)\n\t\t\tseen(&\"new one\"[4]);")
        names = [s.name for s in elf.ElfFile(p).symbols
                 if s.name.startswith(".L.str")]
        self.assertTrue(names)      # else this shows nothing
        pi = diff.ObjInfo(p)
        self.assertEqual([n for n in pi.objects if n.startswith(".L")], [])
        d = diff.diff_objects(diff.ObjInfo(o), pi)
        self.assertEqual((d.changed, d.ambiguous, d.new_objects, d.errors),
                         (["other"], [], [], []))
        _d, ex, relas = self.extract_pair("strs", src % "", src %
                                          "\n\t\tif (v)\n\t\t\tseen("
                                          "&\"new one\"[4]);")
        self.assertEqual((ex.errors, ex.warnings), ([], []))
        new = elf.ElfFile(os.path.join(self.tmp, "strs.o"))
        self.addCleanup(new.close)
        got = set()
        for sec in new.sections:
            for r in new.relas_for(sec.index):
                sym = new.symbols[r.sym]
                if sym.type == elf.STT_SECTION and new.sec(
                        sym.shndx).flags & elf.SHF_MERGE:
                    self.assertEqual(r.type, elf.R_X86_64_32S)
                    got.add(elf.cstring_at(new.sec(sym.shndx).data,
                                           sym.value + r.addend))
        self.assertEqual(got, {b"one", b"of a pool"})

    # What sys/sysctl.h makes of SYSCTL_INT(), as far as it matters.
    SYSCTL = """
        struct oid { struct oid *parent; void *arg1; const char *name;
            int (*handler)(void *); };
        #define OID(id, up, var, how) \\
            static struct oid id = { up, var, #id, how }; \\
            static void const * const __set_sysctl_set_sym_##id \\
                __attribute__((section("set_sysctl_set"), used)) = &id
        extern struct oid parent;
        extern int kernel_handler(void *);
        """

    def test_new_sysctls(self):
        # The kernel registers the sysctls of a module, so also those that
        # a patch adds.
        src = self.SYSCTL + """
        static volatile int limit = 5;
        OID(old_oid, &parent, &limit, kernel_handler);
        %s
        int check(int);
        int
        check(int v)
        {
                return (v < limit%s);
        }
        """
        plain = src % ("", "")
        d, ex, relas = self.extract_pair("oid", plain, src % ("""
        static int strict = 1;
        static struct oid node;
        static int show(void *p) { return (*(int *)p + limit); }
        OID(new_oid, &node, &strict, show);
        OID(node, &parent, 0, 0);
        """, " && strict"))
        self.assertEqual((d.changed, d.new_funcs, d.errors, ex.errors),
                         (["check"], ["show"], [], []))
        self.assertEqual(d.new_sysctls, ["new_oid", "node"])
        self.assertEqual(d.as_dict()["new_sysctls"], d.new_sysctls)
        self.assertEqual(d.new_objects, ["new_oid", "node", "strict"])
        abs64 = elf.R_X86_64_64
        self.assertEqual(relas["set_sysctl_set"],
                         [(0, abs64, "new_oid", 0), (8, abs64, "node", 0)])
        self.assertEqual([r[:3] for r in relas[".data.new_oid"]][:2] +
                         [r[:3] for r in relas[".data.new_oid"]][3:],
                         [(0, abs64, "node"), (8, abs64, "strict"),
                          (24, abs64, "show")])
        # The kernel lets go of the handler when the patch goes.
        self.assertEqual(ex.warnings, [])
        out = io.StringIO()
        build.print_report([d], [ex], out)
        self.assertIn("    new data strict\n    sysctl   new_oid (new; there "
                      "while the patch is loaded)\n", out.getvalue())
        self.assertNotIn("new data node", out.getvalue())
        self.assertNotIn("registers the first", out.getvalue())
        # A file that is part of the kernel and of a module, too: both
        # copies bring the sysctl, and the kernel takes one.
        other = copy.copy(d)
        other.target = "demo.ko"
        self.assertEqual(build.shared_sysctls([d]), [])
        self.assertEqual(build.shared_sysctls([d, other]),
                         [("new_oid", ["kernel", "demo.ko"]),
                          ("node", ["kernel", "demo.ko"])])
        out = io.StringIO()
        build.print_report([d, other], [ex], out)
        self.assertIn("  note: the sysctl node is new in the kernel and in "
                      "demo.ko: the kernel registers the first alone",
                      out.getvalue())
        # A fail point: a kernel that does not let go of one that is set
        # has to be told of.
        other.new_objects = [
            "node", "crypto_done._fail_point_crypto_bad",
            "crypto_done._fail_point_crypto_bad.12", "_fail_point_x",
            "crypto_done.sysctl___debug_fail_point_crypto_bad"]
        for known, want in (([], ["crypto_bad", "x"]), ([1], [])):
            kimg = types.SimpleNamespace(matches=lambda n, k=known: k)
            self.assertEqual(build.kept_fail_points([d, other], kimg), want)
        # The first ones of a file: it had no such set.
        plain = plain.replace("OID(old_oid", "#define NONE(a, b, c, d) "
                              "int a\n        NONE(old_oid")
        d, ex, relas = self.extract_pair("firstoid", plain, plain.replace(
            "int check(int);", "int check(int);\n        "
            "OID(new_oid, &parent, &limit, kernel_handler);").replace(
                "v < limit", "v < limit - 1"))
        self.assertEqual((d.errors, ex.errors, d.new_sysctls),
                         ([], [], ["new_oid"]))
        self.assertEqual([r.real_name for r in ex.relocs], ["limit"])
        # One that goes, or changes, stays as it is in the kernel.
        for name, a, b in (
                ("gone", src % ("", ""), plain),
                ("other", src % ("", ""), src.replace(
                    "OID(old_oid", "OID(new_oid") % ("", ""))):
            o, p = self.compile_pair("oid" + name, a, b)
            d = diff.diff_objects(diff.ObjInfo(o), diff.ObjInfo(p))
            self.assertIn("linker set 'set_sysctl_set' changed", d.errors[-1])
            self.assertEqual(d.new_sysctls, [])

    def test_data_of_a_file_without_changed_functions(self):
        # What a file adds for another one to use, and a sysctl, come with
        # the patch though none of the file's own functions leads there.
        # So the fix for AMD's erratum 1718 has a variable in pmap.c.
        same = "int same(int);\nint same(int v) { return (v + 1); }\n"
        pairs = []
        for name, orig, patched in (
                ("holds", same, same + "int more_state = 7;\n"
                 "int more_unused = 8;\nstatic int more_own "
                 "__attribute__((used)) = 9;\n"),
                ("uses", same.replace("same", "other"),
                 "extern int more_state;\n" + same.replace(
                     "same", "other").replace("+ 1", "+ more_state")),
                ("shows", self.SYSCTL + same.replace("same", "third"),
                 self.SYSCTL + same.replace("same", "third") +
                 "static int knob = 1;\n"
                 "OID(new_oid, &parent, &knob, kernel_handler);\n"),
                ("alone", same.replace("same", "fourth"),
                 same.replace("same", "fourth") + "int more_alone = 1;\n")):
            pairs.append((name + ".c",) +
                         tuple(self.compile_pair(name, orig, patched)))
        lacks = ("more_state", "more_unused", "more_alone")
        with self.everything_found():
            found = self.kimg.matches
            with mock.patch.object(self.kimg, "matches", lambda n: [] if
                                   n in lacks else found(n)):
                diffs, exs = build.analyze(pairs, self.kimg, os.path.join(
                    self.tmp, "nofuncs"))
        self.assertEqual([e for r in diffs + exs for e in r.errors], [])
        self.assertEqual([(ex.srcfile, ex.missing, ex.warnings,
                           [f.name for f in ex.funcs]) for ex in exs],
                         [("holds.c", [], [], []),
                          ("uses.c", [], [], ["other"]),
                          ("shows.c", [], [], [])])
        out = os.path.join(self.tmp, "nofuncs.o")
        tp.sh([tp.LD, "-r", "-o", out] + [ex.out_path for ex in exs])
        new = elf.ElfFile(out)
        self.addCleanup(new.close)
        syms = {s.name: s for s in new.symbols}
        self.assertTrue(syms["more_state"].defined)
        self.assertEqual(new.section("set_sysctl_set").size, 8)
        self.assertEqual({"more_unused", "more_own", "more_alone", "same"} &
                         set(syms), set())
        text = io.StringIO()
        build.print_report(diffs, exs, text)
        self.assertIn("  holds.c:\n    new data more_own\n", text.getvalue())
        self.assertIn("  shows.c:\n    new data knob\n    sysctl   new_oid",
                      text.getvalue())
        self.assertNotIn("alone.c", text.getvalue())

    def test_new_sysctls_of_a_module(self):
        # The patch can be loaded without the module: a sysctl that leads
        # to something in it would read what is not there.
        src = self.SYSCTL + """
        static volatile int limit = 5;
        static int deep(int *p) { return (*p + limit); }
        %s
        int check(int);
        int check(int v) { return (v < deep(&v)%s); }
        """

        class Module:
            """A module that has these symbols."""
            name = "demo.ko"
            check_patchable = staticmethod(lambda sym: [])
            per_thread_problem = staticmethod(lambda sym: None)
            endless = staticmethod(lambda sym: False)
            set_end = staticmethod(lambda name: None)
            has = ("limit", "check", "deep")

            def matches(self, name):
                return [elf.Symbol(1, name, 0x12, 0, 1, 64, 8, None)] \
                    if name in self.has else []

            def find(self, name, srcfile=None, want_local=None):
                if name not in self.has:
                    raise KernelError("no " + name)
                return 0, self.matches(name)[0]
        add = """
        static int strict = 1;
        %s
        OID(new_oid, &parent, &strict, %s);
        """
        for name, more, handler, why in (
                ("fine", "", "kernel_handler", None),
                ("fine2", "static int show(void *p) { return (*(int *)p); }",
                 "show", None),
                ("bad", "static int show(void *p) { return (limit); }",
                 "show", "limit"),
                ("bad2", "static __attribute__((noinline)) int two(void) "
                 "{ return (limit++); }\n"
                 "static int show(void *p) { return (two()); }",
                 "show", "limit")):
            d, ex, _relas = self.extract_pair(
                "modoid" + name, src % ("", ""),
                src % (add % (more, handler), " && strict"), Module())
            self.assertEqual(d.new_sysctls, ["new_oid"])
            self.assertEqual(ex.errors, [] if why is None else [
                "the new sysctl 'new_oid' needs '%s' of demo.ko, which can "
                "be absent while the patch is loaded; not supported" % why])

    def test_a_fail_point_that_moves(self):
        # KFAIL_POINT_CODE() has a static structure with the place in the
        # source in it: a patch above it does not change the structure in
        # any way that matters.
        src = """%s
        #define S(x) #x
        #define X(x) S(x)
        struct fp { const char *name; int n; const char *where; };
        void seen(struct fp *);
        void go(int);
        void below(void);
        void go(int v) {
                seen((void *)(long)(v%s));
        }
        void
        below(void)
        {
                static struct fp point = { %s, %s,
                    "(" __FILE__ ":" X(__LINE__) ")" };
                seen(&point);
        }
        """
        plain = src % ("", "", '"here"', "0")
        moved = src % ("\n\n", " + 1", '"here"', "0")
        d, ex, _relas = self.extract_pair("fp", plain, moved)
        # (The two are compiled in directories of their own: the names of
        # the files differ.)
        self.assertEqual(len(d.errors), 1)
        fixed = '# 1 "fp.c"'
        for name, new, changed in (
                ("fp1", moved, None),
                ("fp2", src % ("\n\n", " + 1", '"there"', "0"), "below."),
                ("fp3", src % ("\n\n", " + 1", '"here"', "7"), "below."),
                ("fp4", plain.replace("fp.c", "x.c"), "none")):
            d, ex, _relas = self.extract_pair(name, fixed + plain,
                                              fixed + new)
            if changed is None:
                self.assertEqual((d.changed, d.errors, d.line_data),
                                 (["go"], [], ["below.point"]))
                self.assertEqual(d.as_dict()["line_only_data"],
                                 ["below.point"])
            elif changed != "none":
                self.assertEqual(d.line_data, [])
                self.assertRegex(d.errors[0], "static data 'below.point' "
                                 "changed")

    def test_names_that_c_cannot_write(self):
        # 'go.count' and go_count are one name with '_' for the dot; so
        # are the two functions, named as gcc names a part of one.
        src = """
        int seen(int, int);
        static int go_count;
        static int part(int) __asm__("go.part");
        static int go_part(int);
        __attribute__((noinline)) static int
        part(int x)
        {
                return (seen(x, %d) * go_count++);
        }
        __attribute__((noinline)) static int
        go_part(int x)
        {
                return (seen(x, %d) - go_count++);
        }
        int go(int x);
        int
        go(int x)
        {
                static int count;
                count += x + %d;
                return (part(count) + go_part(x) + go_count);
        }
        """
        _d, ex, _relas = self.extract_pair("names", src % (1, 2, 3),
                                           src % (4, 5, 6))
        self.assertEqual(ex.errors, [])
        self.assertEqual({(f.name, f.new_name) for f in ex.funcs},
                         {("go", "__kpb_new_0_go"),
                          ("go.part", "__kpb_new_0_go_part"),
                          ("go_part", "__kpb_new_0_go_part__2")})
        self.assertEqual(sorted(r.real_name for r in ex.relocs),
                         ["go.count", "go_count"])
        self.assertEqual(sorted(r.local_name for r in ex.relocs),
                         ["__kpb_0_go_count", "__kpb_0_go_count__2"])
        text = module.render_meta_c("s", [ex], b"\x01" * 20)
        c = os.path.join(self.tmp, "names_meta.c")
        with open(c, "w") as f:
            f.write(text)
        subprocess.check_call(["clang", "-target", "x86_64-unknown-freebsd15",
                               "-c", "-o", c + ".o", c])

    def test_a_function_in_two_parts(self):
        """What gcc makes of a function with a path that seldom runs: a
        second function, foo.cold, which goes back into the middle of the
        first.  The new code of the one never goes on in the other's old
        code."""
        src = """
        __asm__(
        "   .section .text.unlikely.foo, \\"ax\\", @progbits\\n"
        "   .type   foo.cold, @function\\n"
        "foo.cold:\\n"
        "   movl    %%ebx, %%edi\\n"
        "%s"
        "   call    warnit\\n"
        "%s"
        "   .size   foo.cold, . - foo.cold\\n"
        "   .section .text.foo, \\"ax\\", @progbits\\n"
        "   .globl  foo\\n"
        "   .type   foo, @function\\n"
        "foo:\\n"
        "   pushq   %%rbx\\n"
        "   movl    %%edi, %%ebx\\n"
        "   cmpl    $100, %%ebx\\n"
        "   jg      .text.unlikely.foo\\n"
        ".Lback:\\n"
        "   leal    %d(%%rbx), %%edi\\n"
        "   call    other\\n"
        "   popq    %%rbx\\n"
        "   ret\\n"
        "   .size   foo, . - foo\\n");
        """
        jump = '   jmp     .text.foo+0xc\\n'
        base = src % ("", jump, 1)
        whole = {(f, "__kpb_new_0_" + f) for f in ("foo",)}
        warning = "a part of 'foo' is elsewhere in the kernel ('foo.cold'"
        for name, text, parts in (
                # Only the one, only the other, and both.
                ("split1", src % ("", jump, 2), {"foo.cold": "foo"}),
                ("split2", src % ("   incl %edi\\n", jump, 1),
                 {"foo.cold": "foo"}),
                ("split3", src % ("   incl %edi\\n", jump, 2),
                 {"foo.cold": "foo"})):
            d, ex, relas = self.extract_pair(name, base, text)
            self.assertEqual((d.changed, d.new_funcs, d.parts, d.errors),
                             (["foo"], [], parts, []), name)
            self.assertEqual((d.warnings, d.old_parts),
                             ([], {"foo.cold": "foo"}))
            self.assertEqual(ex.errors, [])
            # The function alone is redirected, and each way between the
            # two is one between the new ones.
            self.assertEqual({(f.name, f.new_name) for f in ex.funcs}, whole)
            self.assertEqual(ex.relocs, [])
            out = elf.ElfFile(os.path.join(self.tmp, name + ".o"))
            self.addCleanup(out.close)
            for a, b, to in ((".text.__kpb_new_0_foo", "foo.cold", 0),
                             (".text.foo.cold", "__kpb_new_0_foo", 0xc)):
                self.assertEqual([r[3] + 4 for r in relas[a] if r[2] == b],
                                 [to], (name, relas))
            for sym in out.symbols:
                if sym.name in ("foo.cold", "__kpb_new_0_foo"):
                    self.assertTrue(sym.defined)
            self.assertEqual(d.as_dict()["parts"], parts)
        fh = io.StringIO()
        build.print_report([d], [ex], fh=fh)
        self.assertIn("    changed  foo\n    part     foo.cold (of foo)\n",
                      fh.getvalue())
        # A kernel that looks for threads in the part needs no word of it.
        with mock.patch.object(build, "_HAS_PARTS", "_start"):
            build.check_parts([d], self.kimg)
        self.assertEqual(d.warnings, [])
        build.check_parts([d], self.kimg)
        self.assertEqual(len(d.warnings), 1)
        self.assertTrue(d.warnings[0].startswith(warning))
        # The kernel's only: gone from the new code, which is still in two
        # places in the kernel.  The patch's only: nothing to say.
        one = base.replace("jg      .text.unlikely.foo", "nop")
        one = one[:one.index('"   .section .text.unlikely')] + \
            one[one.index('"   .section .text.foo'):]
        d, ex, _relas = self.extract_pair("split4", base, one)
        self.assertEqual((d.changed, d.parts, d.removed_funcs, d.errors),
                         (["foo"], {}, ["foo.cold"], []))
        self.assertEqual(d.old_parts, {"foo.cold": "foo"})
        d, ex, _relas = self.extract_pair("split5", one, base)
        self.assertEqual((d.changed, d.new_funcs, d.parts, d.errors),
                         (["foo"], [], {"foo.cold": "foo"}, []))
        self.assertEqual((d.warnings, d.old_parts, ex.errors), ([], {}, []))
        # Both new, and neither changed.
        nothing = "int foo_is_not_here;\n"
        d, ex, _relas = self.extract_pair("split6", nothing, base)
        self.assertEqual((d.changed, d.new_funcs, d.parts, ex.errors),
                         ([], ["foo"], {"foo.cold": "foo"}, []))
        d, _ex, _relas = self.extract_pair(
            "split7", base, base + "int more(int);"
            "int more(int x) { return (x * 3); }\n")
        self.assertEqual((d.new_funcs, d.parts, d.old_parts, d.warnings),
                         (["more"], {}, {}, []))
        # Two that are not known to be one.
        d, _ex, _relas = self.extract_pair(
            "split8", base.replace("foo.cold", "bar"),
            (src % ("", jump, 2)).replace("foo.cold", "bar"))
        self.assertEqual((d.changed, d.parts, d.errors), (
            ["foo"], {}, ["'bar' goes on in the middle of 'foo': the two "
                          "cannot be patched apart"]))
        # One that takes the address of a place in the other is none of
        # them (kpbmod_back_jump() of the test module).
        for name, text in (
                ("split9", "extern int foo(int); void *place(void);"
                 "void *place(void) { return ((char *)foo + 12); }\n"),
                ("split10", "extern int foo(int); int place(void);"
                 "int place(void) { return (((volatile char *)foo)[12]); "
                 "}\n")):
            d, _ex, _relas = self.extract_pair(name, one + text,
                                               one.replace("leal    1(",
                                                           "leal    2(") +
                                               text)
            self.assertEqual((d.changed, d.errors), (["foo"], []), name)

    def test_only_line_numbers_in_a_part(self):
        d = diff.TUDiff("x.c", "o", "p")
        funcs = {n: types.SimpleNamespace(name=n, shndx=1, value=0, size=0)
                 for n in ("f", "f.cold", "g", "g.cold.7", "h.cold")}
        obj = types.SimpleNamespace(funcs=funcs, relas_in=lambda *a: [])
        d.changed, d.line_only = ["g"], ["f.cold", "g.cold.7", "h.cold"]
        diff.settle_parts(obj, obj, d)
        self.assertEqual((d.changed, d.line_only, d.parts),
                         (["g"], ["f.cold", "h.cold"], {"g.cold.7": "g"}))
        # As --keep-line-only has it: once more, with those as changes.
        kept, d.line_only = d.line_only, []
        d.changed = sorted(d.changed + kept)
        diff.settle_parts(obj, obj, d)
        self.assertEqual((d.changed, d.parts, d.old_parts),
                         (["f", "g", "h.cold"],
                          {"f.cold": "f", "g.cold.7": "g"},
                          {"f.cold": "f", "g.cold.7": "g"}))

    @unittest.skipUnless(shutil.which("gcc"), "needs gcc")
    def test_parts_as_gcc_makes_them(self):
        src = """
        void other(int);
        void __attribute__((cold)) warnit(int);
        int __attribute__((noinline)) foo(int x)
        {
                other(x);
                if (__builtin_expect(x > 100, 0)) {
                        warnit(x);
                        x -= 4;
                }
                other(x + %d);
                return (x);
        }
        """
        objs = []
        for n in (1, 2):
            c = os.path.join(self.tmp, "gcc%d.c" % n)
            with open(c, "w") as f:
                f.write(src % n)
            p = subprocess.run(["gcc", "-O2", "-ffunction-sections",
                                "-mcmodel=kernel", "-mno-red-zone",
                                "-fno-pic", "-fno-pie",
                                "-fcf-protection=none", "-c", "-o", c + ".o",
                                c], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT)
            if p.returncode != 0:
                self.skipTest("no gcc for amd64")
            objs.append(diff.ObjInfo(c + ".o", "x.c"))
        if "foo.cold" not in objs[0].funcs:
            self.skipTest("this gcc makes no part")
        d = diff.diff_objects(*objs)
        self.assertEqual((d.changed, d.parts, d.errors),
                         (["foo"], {"foo.cold": "foo"}, []))

    def test_address_of_a_changed_function(self):
        orig = ADDRESS_SRC % (1, 2, 10)
        patched = "#define PATCHED\n" + ADDRESS_SRC % (7, 8, 11)
        module = mock.Mock()
        module.name = "demo.ko"
        module.find.return_value = (4, None)
        module.check_patchable.return_value = []
        module.per_thread_problem.return_value = None
        module.endless.return_value = False
        module.set_end.return_value = None
        for name, target in (("addr", None), ("addrmod", module)):
            d, ex, relas = self.extract_pair(name, orig, patched, target)
            self.assertEqual(d.changed, ["again", "table", "tick"])
            self.assertEqual(ex.errors, [])
            self.assertEqual(d.new_objects, ["again.tbl"])
            tick = relas[".text.__kpb_new_0_tick"]
            # What the kernel is given, and what is compared with what it
            # holds, is the original: static, so reached by position.
            self.assertEqual([r[1:] for r in tick
                              if r[2].endswith("_tick")],
                             [(elf.R_X86_64_32S, "__kpb_0_tick", 0)] * 2)
            # A global one: by its name, a module's by position too.
            kagain = "again" if target is None else "__kpb_0_again"
            again = relas[".text.__kpb_new_0_again"]
            self.assertIn((elf.R_X86_64_32S, kagain, 0),
                          [r[1:] for r in again])
            self.assertEqual([r[1:] for r in relas[".rodata.again.tbl"]],
                             [(elf.R_X86_64_64, kagain, 0),
                              (elf.R_X86_64_64, "__kpb_0_tick", 0)])
            # Calls and jumps go to the new code at once.
            self.assertEqual([r[1:3] for r in again
                              if r[2] == "__kpb_new_0_tick"],
                             [(elf.R_X86_64_PLT32, "__kpb_new_0_tick")] * 2)
            # The table of a switch: places inside the new function.
            jumps = relas[".rodata.table"]
            self.assertEqual(({r[1:3] for r in jumps}, len(jumps)),
                             ({(elf.R_X86_64_64, "__kpb_new_0_table")}, 6))
            self.assertTrue(all(r[3] > 0 for r in jumps))
            where = "kernel" if target is None else "demo.ko"
            self.assertIn(("__kpb_0_tick", "tick", where),
                          [(r.local_name, r.real_name, r.obj)
                           for r in ex.relocs])
            # A function that only the patch has: nothing but a warning
            # can be done about its address; a call takes none.
            self.assertEqual(ex.addressed, ["fresh"])
            self.assertEqual(
                [w for w in ex.warnings if "address of" in w],
                ["the address of 'fresh' is taken, and only the patch has "
                 "that function: if the kernel keeps the address (a "
                 "callout, a handler), disabling the patch does not take it "
                 "back, and the patch must not be unloaded before it is "
                 "dropped"])

    def test_references_outside_an_object(self):
        orig, patched = OUTSIDE_SRC % 1, OUTSIDE_SRC % 2
        d, ex, relas = self.extract_pair("outside", orig, patched)
        self.assertEqual((d.changed, ex.errors), (["walk"], []))
        walk = relas[".text.__kpb_new_0_walk"]
        got = {(r[2], r[3]) for r in walk if r[1] == elf.R_X86_64_32S}
        # Start and end belong to one array, the kernel's: neither is a
        # place in a copy of it.
        for name, addend in (("names", 0), ("names", 64), ("state", 0),
                             ("state", 64), ("state", 92), ("filled", 64),
                             ("last", 0), ("last", 16)):
            self.assertIn(("__kpb_0_" + name, addend), got)
        self.assertEqual({r[2] for r in walk if r[2].startswith(".")}, set())
        self.assertEqual(list(relas), [".text.__kpb_new_0_walk"])

    def test_references_that_are_nobody_s(self):
        o, p = self.compile_pair("nobody", OUTSIDE_SRC % 1, OUTSIDE_SRC % 2)
        pi = diff.ObjInfo(p)

        def sec(name):
            return [s for s in pi.elf.sections if s.name == name][0].index

        def owner(name, off):
            sym = pi.owner_of(sec(name), off)
            return sym.name if sym is not None else None
        # A section with several objects: the end of the last is told,
        # what is before and after them is not.
        self.assertEqual([owner(".data.shared", o)
                          for o in (0, 15, 16, 31, 32, 33, -4)],
                         ["first", "first", "last", "last", "last", None,
                          None])
        self.assertEqual([owner(".bss.state", o) for o in (-8, 64, 99)],
                         ["state"] * 3)
        self.assertEqual([owner(".rodata.names", o) for o in (-8, 64, 99)],
                         ["names"] * 3)
        # In read-only data a constant without a name may lie beside the
        # object, and two objects may end at one place.
        ro = pi.elf.sec(sec(".rodata.names"))
        syms = pi.owner[ro.index]
        syms[0].size = 32
        self.assertEqual([owner(".rodata.names", o) for o in (32, 40, 64)],
                         ["names", None, None])
        half = mock.Mock(value=16, size=16)
        half.name = "half"
        syms.append(half)
        self.assertIsNone(owner(".rodata.names", 32))
        # Such a place stops the build where the kernel's object may be
        # meant.
        d = diff.diff_objects(diff.ObjInfo(o), diff.ObjInfo(p))
        real = diff.ObjInfo.owner_of
        for name, off, what in (
                (".data.shared", 48, r"\.data\.shared\+0x30"),
                (".rodata.names", 80, r"names\+0x50")):
            pi = diff.ObjInfo(p)
            idx = sec(name)
            for r in pi.elf.relas_for(pi.funcs["walk"].shndx):
                if pi.elf.symbols[r.sym].shndx == idx:
                    r.addend = off
            with self.everything_found(), mock.patch.object(
                    diff.ObjInfo, "owner_of", lambda self, i, at:
                    None if (i, at) == (idx, off) else real(self, i, at)):
                ex = extract.extract(d, pi, self.kimg, 0,
                                     os.path.join(self.tmp, "nobody.o"))
            self.assertRegex("\n".join(ex.errors),
                             "^cannot build the patch object: reference to "
                             ".*%s, which is in none of the objects of that "
                             "section$" % what)

    def test_damaged_patched_object(self):
        # What no compiler writes ends in an error of the report.
        o, p = self.compile_pair("damaged", OUTSIDE_SRC % 1, OUTSIDE_SRC % 2)
        d = diff.diff_objects(diff.ObjInfo(o), diff.ObjInfo(p))

        def errors(damage):
            pi = diff.ObjInfo(p)
            damage(pi, pi.elf.sec(pi.funcs["walk"].shndx))
            with self.everything_found():
                return extract.extract(d, pi, self.kimg, 0, os.path.join(
                    self.tmp, "damaged.o")).errors

        def far(pi, sec):
            pi.elf.relas_for(sec.index)[-1].offset = sec.size - 2
        self.assertRegex("\n".join(errors(far)), "relocation at 0x.* outside "
                         "the section")
        for align in (3, 1 << 40):
            def set_align(pi, sec, align=align):
                sec.addralign = align
            self.assertRegex("\n".join(errors(set_align)), "section "
                             r"\.text\.walk has an alignment of %#x" % align)
        with self.assertRaisesRegex(elf.ElfError, "addend out of range"):
            elf.ElfWriter.add_rela(mock.Mock(), 0, None, 1, 1 << 63)

    def test_address_or_branch(self):
        pc32, plt32 = elf.R_X86_64_PC32, elf.R_X86_64_PLT32
        for code, rtype, expected in (
                ("e8", plt32, False), ("e9", plt32, False),
                ("e8", pc32, False), ("0f84", pc32, False),
                ("0f85", plt32, False), ("67e8", pc32, False),
                ("488d05", pc32, True), ("4c8d3d", pc32, True),
                ("48c7c2", elf.R_X86_64_32S, True),
                ("48ba", elf.R_X86_64_64, True),
                ("", pc32, False)):
            data = bytes.fromhex(code) + bytes(8)
            self.assertIs(extract.takes_address(
                data, len(data) - 8, rtype, True), expected, code)
        # Data: a pointer, or a distance.
        self.assertTrue(extract.takes_address(bytes(8), 0,
                                              elf.R_X86_64_64, False))
        for rtype in (pc32, elf.R_X86_64_PC64):
            self.assertFalse(extract.takes_address(b"\x05" * 8, 4, rtype,
                                                   False))

    def test_address_read_through_the_got(self):
        # The same source as -fPIC makes it: mov again@GOTPCREL(%rip)
        # becomes a lea, and that is the address of the function too.
        with mock.patch.object(tp, "KFLAGS", [
                f for f in tp.KFLAGS if f != "-mcmodel=kernel"] + ["-fPIC"]):
            d, ex, relas = self.extract_pair(
                "addrpic", ADDRESS_SRC % (1, 2, 10), ADDRESS_SRC % (1, 8, 10))
        self.assertEqual((d.changed, ex.errors), (["again"], []))
        self.assertGreater(ex.relaxed, 0)
        self.assertEqual([r[1:] for r in relas[".text.__kpb_new_0_again"]
                          if r[2].endswith("again")],
                         [(elf.R_X86_64_PC32, "again", -4)])

    def test_sdt_probe_in_a_changed_function(self):
        # The record of a probe site moves with the code of its function:
        # no change of the set.
        o, p = self.compile_pair("sdt", SDT_SRC % (1, "DEMO_PROBE();"),
                                 SDT_SRC % (2, "DEMO_PROBE();"))
        oi, pi = diff.ObjInfo(o), diff.ObjInfo(p)
        d = diff.diff_objects(oi, pi)
        self.assertEqual(d.changed, ["demo_first"])
        self.assertEqual((d.errors, d.warnings), ([], []))
        self.assertEqual(d.probe_sites, {"demo_first": 1})
        self.assertEqual(d.as_dict()["probe_sites"], {"demo_first": 1})
        sets = [s for s in pi.elf.sections
                if s.name == diff.SDT_TRACEPOINT_SET]
        recs = diff.tracepoints(pi, sets[0])
        self.assertEqual(sorted(recs), ["demo_first", "demo_second"])
        # A function that loses its probe site has changed itself.
        o, p = self.compile_pair("sdt2", SDT_SRC % (1, "DEMO_PROBE();"),
                                 SDT_SRC % (2, ""))
        d = diff.diff_objects(diff.ObjInfo(o), diff.ObjInfo(p))
        self.assertEqual(d.changed, ["demo_first", "demo_second"])
        self.assertEqual(d.errors, [])
        # The set of an object without one changed function is compared
        # as a whole, and a record that names another probe is a change.
        o, p = self.compile_pair(
            "sdt3", SDT_SRC % (1, "DEMO_PROBE();"),
            (SDT_SRC % (1, "DEMO_PROBE();")).replace(
                ".quad sdt_demo_probe", ".quad sdt_demo_probe + 8"))
        d = diff.diff_objects(diff.ObjInfo(o), diff.ObjInfo(p))
        self.assertEqual(d.changed, [])
        self.assertIn("linker set 'set_sdt_tracepoint_set' changed",
                      "\n".join(d.errors))

    def sdt_extract(self, name, text):
        """The patch object of a change to demo_handler(), a function of
        the test kernel, with a probe site in it and one in another."""
        text = text.replace("demo_first", "demo_handler").replace(
            "demo_sink", "demo_switch")
        o, p = self.compile_pair(name, text % (1, "DEMO_PROBE();"),
                                 text % (2, "DEMO_PROBE();"))
        pi = diff.ObjInfo(p)
        d = diff.diff_objects(diff.ObjInfo(o), pi)
        self.assertEqual((d.changed, d.errors), (["demo_handler"], []))
        out = os.path.join(self.tmp, name + ".o")
        ex = extract.extract(d, pi, self.kimg, 0, out)
        self.assertEqual(ex.errors, [])
        new = elf.ElfFile(out)
        self.addCleanup(new.close)
        return ex, new, pi

    def test_sdt_probe_sites_go_into_the_patch(self):
        # A probe of the kernel (here a global of the test kernel stands
        # for one): the record of the changed function is carried, bound
        # to the new code; the one of the other function is not.
        ex, new, pi = self.sdt_extract(
            "sdtk", SDT_SRC.replace("sdt_demo_probe", "demo_unchanged"))
        self.assertEqual((ex.probe_sites, ex.warnings), (1, []))
        sec = [s for s in new.sections
               if s.name == diff.SDT_TRACEPOINT_SET]
        self.assertEqual(len(sec), 1)
        self.assertEqual(bytes(sec[0].data), bytes(32))
        self.assertTrue(sec[0].flags & elf.SHF_WRITE)
        relas = sorted(new.relas_for(sec[0].index), key=lambda r: r.offset)
        self.assertEqual([(r.offset, r.type) for r in relas],
                         [(0, elf.R_X86_64_64), (8, elf.R_X86_64_64),
                          (16, elf.R_X86_64_64)])
        syms = [new.symbols[r.sym] for r in relas]
        self.assertEqual([s.name for s in syms],
                         ["demo_unchanged", "__kpb_new_0_demo_handler",
                          "__kpb_new_0_demo_handler"])
        self.assertEqual(syms[0].shndx, elf.SHN_UNDEF)
        func = syms[1]
        code = bytes(new.sections[func.shndx].data)
        site = func.value + relas[1].addend
        # The site is the nop of the probe, and its target lies after it
        # in the same function.
        self.assertEqual(code[site:site + 5].hex(), "660f1f0400")
        self.assertTrue(relas[1].addend + 5 <= relas[2].addend < func.size)
        self.assertEqual(relas[0].addend, 0)
        log = io.StringIO()
        build.print_report([], [ex], log)
        self.assertIn("note: 1 DTrace SDT probe site(s) of the new code go "
                      "into the patch", log.getvalue())

    def test_sdt_probe_sites_left_out(self):
        # A probe that the linker of the kernel could not bind by its
        # name when the patch is loaded: the record stays out, and the
        # build says so.
        for name, text, why in (
                ("sdtn", SDT_SRC, "the probe 'sdt_demo_probe' is not a "
                 "symbol of the kernel"),
                ("sdts", SDT_SRC.replace(
                    "extern int", "__attribute__((used)) static int"),
                 "the probe 'sdt_demo_probe' is static"),
                ("sdtr", SDT_SRC.replace("sdt_demo_probe", "demo_unchanged")
                 .replace(".quad 0\\n", ".quad demo_unchanged\\n"),
                 "its record is not as sys/sdt.h writes it")):
            ex, new, _pi = self.sdt_extract(name, text)
            self.assertEqual(ex.probe_sites, 0, name)
            self.assertEqual(ex.warnings, [
                "1 DTrace SDT probe site(s) in 'demo_handler' left out of "
                "the patch (%s): no probe fires there in the patched code"
                % why], name)
            self.assertNotIn(diff.SDT_TRACEPOINT_SET,
                             [s.name for s in new.sections], name)

    def crafted_pair(self, name, add):
        """Two hand-made objects with demo_handler(): the patched one
        calls something; add(writer, text section) says what."""
        out = []
        for tag in ("orig", "patched"):
            w = elf.ElfWriter()
            code = bytes.fromhex("554889e5" + ("b801000000" if tag == "orig"
                                               else "e800000000") + "5dc3")
            text = w.add_section(".text.demo_handler", elf.SHT_PROGBITS,
                                 elf.SHF_ALLOC | elf.SHF_EXECINSTR, code, 16)
            w.add_symbol("demo_handler", 0, len(code), GLOBAL, FUNC,
                         section=text)
            if tag == "patched":
                add(w, text)
            path = os.path.join(self.tmp, "%s-%s.o" % (name, tag))
            w.write(path)
            out.append(diff.ObjInfo(path))
        return out

    def test_what_a_patch_object_cannot_hold(self):
        def absolute(w, text):
            sym = w.add_symbol("abs_thing", 0x1000, 0, GLOBAL, OBJECT,
                               shndx=elf.SHN_ABS)
            w.add_rela(text, 5, sym, elf.R_X86_64_PLT32, -4)

        def note(w, text):
            sec = w.add_section(".note.blob", elf.SHT_NOTE, elf.SHF_ALLOC,
                                bytes(16), 4)
            sym = w.add_symbol("blob", 0, 16, LOCAL, OBJECT, section=sec)
            w.add_rela(text, 5, sym, elf.R_X86_64_PC32, -4)

        def got(w, text):
            sym = w.add_symbol("printf", bind=GLOBAL)
            w.add_rela(text, 5, sym, elf.R_X86_64_GOTPCRELX, -4)

        for name, add, why in (
                ("abs", absolute,
                 "symbol abs_thing has special section index 0xfff1"),
                ("note", note, r"cannot include section \.note\.blob "
                 r"\(type 7\)"),
                ("got", got, r"\.text\.demo_handler: GOT relocation at "
                 "0x5 is not RIP-relative")):
            o, p = self.crafted_pair(name, add)
            d = diff.diff_objects(o, p)
            self.assertEqual((d.changed, d.errors), (["demo_handler"], []))
            out = os.path.join(self.tmp, name + "-out.o")
            ex = extract.extract(d, p, self.kimg, 0, out)
            self.assertEqual(len(ex.errors), 1, ex.errors)
            self.assertRegex(ex.errors[0],
                             "^cannot build the patch object: " + why)
            self.assertFalse(os.path.exists(out))

    def test_got_rewrites_refused(self):
        relax = extract.relax_gotpcrel
        x, rex = elf.R_X86_64_GOTPCRELX, elf.R_X86_64_REX_GOTPCRELX
        for data, off, rtype, why in (
                ("488b0500000000", 3, elf.R_X86_64_PC32,
                 "relocation type 2 cannot be rewritten"),
                ("0500000000", 1, x, "outside the code"),
                ("488b05000000", 3, rex, "outside the code"),
                ("488b0000000000", 3, rex, "is not RIP-relative"),
                ("8b0500000000", 2, x, "is not a 64-bit mov"),
                ("8b0500000000", 2, rex, "is not a 64-bit mov"),
                ("908b0500000000", 3, rex, "is not a 64-bit mov"),
                ("48030500000000", 3, rex, r"cannot be rewritten \(opcode "
                 "0x03")):
            with self.assertRaisesRegex(extract.ExtractError, why,
                                        msg=data):
                relax(bytearray.fromhex(data), off, rtype)
        data = bytearray.fromhex("4c8b3d00000000")       # mov foo@GOT,%r15
        self.assertEqual(relax(data, 3, rex), (elf.R_X86_64_PC32, 3))
        self.assertEqual(data.hex(), "4c8d3d00000000")   # lea foo(%rip)

    def test_command_line_on_objects(self):
        o, p = self.compile_pair("ghost", GHOST_ORIG, GHOST_PATCHED)
        rc, out, _err = main("diff", "--json", "ghost.c:%s:%s" % (o, p))
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)[0]["changed"],
                         ["demo_handler", "ghost_entry", "kpatch_fake"])
        rc, out, _err = main("diff", "%s:%s" % (o, o))
        self.assertEqual(rc, 0)
        rc, _out, err = main("diff", "a:b:c:d")
        self.assertEqual(rc, 2)
        self.assertIn("expected ORIG.o:PATCHED.o or SRCFILE:ORIG.o:"
                      "PATCHED.o", err)


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class CommandLineTest(unittest.TestCase):
    """The subcommands on the objects of the pipeline test."""

    @classmethod
    def setUpClass(cls):
        tp.PipelineTest.setUpClass()
        cls.tmp = tp.PipelineTest.tmp
        cls.kernel = tp.PipelineTest.kernel
        helper = tp.PipelineTest("test_native_module")
        cls.ex, cls.raw = helper.build_native_module("unit")
        cls.names = [r.local_name for r in module.reloc_order([cls.ex])]
        cls.ko = os.path.join(cls.tmp, "unit", "final.ko")
        shutil.copy(cls.raw, cls.ko)
        cls.list = os.path.join(cls.tmp, "unit", "relocs.txt")
        with open(cls.list, "w") as fh:
            fh.write("".join(n + "\n" for n in cls.names))

    @classmethod
    def tearDownClass(cls):
        tp.PipelineTest.tearDownClass()

    def test_no_command(self):
        rc, out, _err = main()
        self.assertEqual(rc, 2)
        self.assertIn("usage: kpatch-build", out)
        rc, out, _err = main("--version")
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"^kpatch-build \d+\.\d+\.\d+\n$")

    def test_defaults(self):
        self.assertEqual(cli.default_name(["/x/0001-fix-bug.patch"]),
                         "p_0001_fix_bug")
        self.assertEqual(cli.default_name(["hostname.diff", "b.patch"]),
                         "hostname")
        self.assertEqual(cli.default_name(["---.patch"]), "livepatch")
        self.assertEqual(len(cli.default_name(["a" * 100 + ".patch"])), 64)
        with mock.patch.dict(os.environ, {"KERNBUILDDIR": "/k/build"}):
            self.assertEqual(cli.default_objdir("/usr/src", "GENERIC"),
                             "/k/build")
        env = {k: v for k, v in os.environ.items() if k != "KERNBUILDDIR"}
        env["MAKEOBJDIRPREFIX"] = "/obj"
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(os, "uname", return_value=types.
                                  SimpleNamespace(machine="x86_64")):
            self.assertEqual(cli.default_objdir("/usr/src", "MINI"),
                             "/obj/usr/src/amd64.amd64/sys/MINI")
        del env["MAKEOBJDIRPREFIX"]
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(os, "uname", return_value=types.
                                  SimpleNamespace(machine="arm64")):
            self.assertEqual(cli.default_objdir("/usr/src", "GENERIC"),
                             "/usr/obj/usr/src/arm64.aarch64/sys/GENERIC")

    def test_finalize_and_inspect(self):
        # Not finalized yet: the reloc records have no users.
        rc, out, _err = main("inspect", self.ko)
        self.assertEqual(rc, 0)
        self.assertIn("<- unused", out)
        rc, out, _err = main("finalize", self.ko, self.list)
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"final.ko: %d static reference\(s\) marked"
                         % len(self.names))
        rc, out, _err = main("inspect", "--kernel", self.kernel, self.ko)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("unused", out)
        self.assertRegex(out, r"func  demo_helper #1 = 0xffffffff80\w+ "
                         r"\(kern_demo.c, \d+ bytes\)")
        rc, out, _err = main("inspect", "--json", "--kernel", self.kernel,
                             self.ko)
        self.assertEqual(rc, 0)
        res = json.loads(out)
        self.assertEqual(res["problems"], [])
        self.assertEqual(len(res["resolved"]),
                         len(self.names) + len(res["sets"][0]["funcs"]))
        rc, _out, err = main("finalize", self.ko, self.list + ".missing")
        self.assertEqual(rc, 1)
        self.assertRegex(err, r"^kpatch-build: error: .*No such file")

    def test_inspect_problems(self):
        other = image(os.path.join(self.tmp, "unit", "other-kernel"),
                      [("demo_handler", 16, 3, FUNC, GLOBAL)])
        rc, out, _err = main("inspect", "--kernel", other, self.raw)
        self.assertEqual(rc, 1)
        self.assertRegex(out, r"problem: build-id \w{40}, kernel has None")
        self.assertIn("problem: demo_handler: too small", out)
        self.assertRegex(out, r"problem: func demo_helper: sympos 1 out of "
                         r"range \(0 candidates\)")
        self.assertRegex(out, r"problem: reloc \w+: sympos \d+ out of range")
        rc, out, _err = main("inspect", "--json", "--kernel", other,
                             self.raw)
        self.assertEqual(rc, 1)
        self.assertGreater(len(json.loads(out)["problems"]), 3)
        # A position below zero is out of range as well.
        pm = module.PatchModule(self.raw)
        kind, sec, off = [s for s in pm.spans if s[0] == "func"][0]
        with open(self.raw, "rb") as fh:
            data = bytearray(fh.read())
        struct.pack_into("<i", data, sec.offset + off +
                         module.LAYOUT["func"][1]["sympos"], -1)
        neg = os.path.join(self.tmp, "unit", "neg.ko")
        with open(neg, "wb") as fh:
            fh.write(data)
        rc, out, _err = main("inspect", "--kernel", self.kernel, neg)
        self.assertEqual(rc, 1)
        self.assertRegex(out, r"sympos -1 out of range \(\d candidates\)")

    def test_kernel_info_symbol(self):
        rc, out, _err = main("kernel-info", self.kernel, "--symbol",
                             "demo_helper")
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"#0 local  object file=kern_aaa.c")
        self.assertRegex(out, r"#1 local  func file=kern_demo.c")
        self.assertNotIn("selected:", out)          # ambiguous without --file
        rc, out, _err = main("kernel-info", self.kernel, "--symbol",
                             "demo_helper", "--file", "kern_demo.c")
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"selected:  sympos 1\n")
        rc, out, _err = main("kernel-info", self.kernel, "--symbol",
                             "bad_leaf")
        self.assertRegex(out, r"selected:  sympos 0 \(does not start with "
                         "'push %rbp'")
        rc, out, _err = main("kernel-info", self.kernel, "--symbol",
                             "bad_leaf", "--side", "livepatch")
        self.assertRegex(out, r"selected:  sympos 0\n")
        rc, _out, err = main("kernel-info", self.kernel, "--symbol",
                             "demo_helper", "--file", "nowhere.c")
        self.assertEqual(rc, 1)
        self.assertIn("kpatch-build: error: symbol 'demo_helper' (file "
                      "nowhere.c) not found; candidates:", err)
        rc, _out, err = main("kernel-info", self.kernel, "--symbol", "nope")
        self.assertEqual(rc, 1)
        self.assertIn("symbol 'nope' not found", err)

    def test_extract_command(self):
        o = os.path.join(self.tmp, "orig", "kern_demo.o")
        p = os.path.join(self.tmp, "patched", "kern_demo.o")
        out_dir = os.path.join(self.tmp, "unit", "extract-out")
        os.makedirs(out_dir, exist_ok=True)
        hooks = os.path.join(self.tmp, "unit", "hooks.c")
        with open(hooks, "w") as fh:
            fh.write("int my_pre(void) { return 0; }\n")
        rc, out, _err = main("extract", "--kernel", self.kernel, "-n",
                             "demo", "-o", out_dir, "--hooks", hooks,
                             "--pre-patch", "my_pre",
                             "kern_demo.c:%s:%s" % (o, p))
        self.assertEqual(rc, 0, out)
        with open(os.path.join(out_dir, "Makefile")) as fh:
            self.assertIn("SRCS=\tkpb_meta.c hooks.c\n", fh.read())
        with open(os.path.join(out_dir, "kpb_meta.c")) as fh:
            self.assertIn("int my_pre(void);", fh.read())
        with open(os.path.join(out_dir, "report.json")) as fh:
            self.assertEqual(len(json.load(fh)["patched_functions"]), 2)
        # buildpatch.h records instead.
        rc, out, _err = main("extract", "--kernel", self.kernel, "-n",
                             "demo", "-o", out_dir, "--buildpatch", "auto",
                             "%s:%s" % (o, p))
        self.assertEqual(rc, 0, out)
        with open(os.path.join(out_dir, "Makefile")) as fh:
            self.assertIn("BUILDPATCH=\tbuildpatch\n", fh.read())
        # Refused changes: exit status 1, the report is still written.
        bo = os.path.join(self.tmp, "bad_orig", "kern_bad.o")
        bp = os.path.join(self.tmp, "bad_patched", "kern_bad.o")
        rc, out, _err = main("extract", "--kernel", self.kernel, "-n",
                             "bad", "-o", out_dir, "%s:%s" % (bo, bp))
        self.assertEqual(rc, 1)
        self.assertIn("static data 'bad_limit' changed", out)


if __name__ == "__main__":
    unittest.main()
