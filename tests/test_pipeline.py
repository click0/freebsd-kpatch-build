"""test_pipeline.py — end-to-end tests on a fake kernel (kpatch-build)

Runs on any x86-64 host with clang and ld.lld (FreeBSD or Linux):

  1. builds a small "kernel.full" from kernel-like C files, with homonymous
     static symbols spread over several files;
  2. compiles the original and patched versions of a file with
     -ffunction-sections -fdata-sections;
  3. runs diff + extract and checks what was detected;
  4. if the upstream branch is reachable (tests/fetch_upstream.sh) and libelf
     is installed, builds the real buildpatch(8), post-processes the patch
     module with it and emulates the kernel's symbol resolution on the
     result.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from kpb import build, diff, elf, extract, meta, module, x86  # noqa: E402
from kpb.kernel import KernelImage  # noqa: E402

FIX = os.path.join(HERE, "fixtures")
CC = os.environ.get("CC", "clang")
LD = os.environ.get("LD", "ld.lld")
TARGET = ["--target=x86_64-unknown-freebsd14.0"]
KFLAGS = TARGET + ["-O2", "-ffreestanding", "-fno-builtin", "-nostdinc",
                   "-mcmodel=kernel", "-mno-red-zone", "-fno-pic",
                   "-fno-omit-frame-pointer", "-mno-omit-leaf-frame-pointer",
                   # FreeBSD amd64 kernel flags plus what a kernel meant for
                   # live patching needs: no shrink-wrapping, so every
                   # function starts with 'push %rbp' (see docs/ANALYSIS.md)
                   "-mllvm", "-enable-shrink-wrap=false",
                   "-fno-asynchronous-unwind-tables",
                   "-mno-mmx", "-mno-sse", "-msoft-float", "-fno-common",
                   "-fno-stack-protector", "-Wall", "-Wno-unused-function"]
SPLIT = ["-ffunction-sections", "-fdata-sections"]
SHN_FREEBSD_KPATCH = 0xFF20 + 1      # SHN_LOOS + 1, see sys/elf_common.h


def sh(argv, cwd=None, env=None):
    p = subprocess.run(argv, cwd=cwd, env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, universal_newlines=True)
    if p.returncode != 0:
        raise AssertionError("failed: %s\n%s" % (" ".join(argv), p.stdout))
    return p.stdout


def have(tool):
    return shutil.which(tool) is not None


def fake_tree(t, patched=("patched", "kern_demo.c")):
    """A source tree and a kernel build directory in t, built with make,
    and a patch that turns kern_demo.c into the file 'patched' of the
    fixtures.  Returns (source file, build directory, patch, old text)."""
    import difflib
    kern = os.path.join(t, "src", "sys", "kern")
    objdir = os.path.join(t, "obj", "sys", "GENERIC")
    os.makedirs(kern)
    os.makedirs(objdir)
    units = [("kernel", "start.c"), ("kernel", "kern_aaa.c"),
             ("orig", "kern_demo.c"), ("kernel", "kern_other.c"),
             ("bad_orig", "kern_bad.c")]
    for d, f in units:
        shutil.copy(os.path.join(FIX, d, f), kern)
    objs = " ".join(f[:-2] + ".o" for _d, f in units)
    mk = ["S=\t%s" % os.path.join(t, "src", "sys"),
          "CC=\t%s" % CC,
          "CFLAGS=\t%s" % " ".join(KFLAGS),
          "",
          "kernel.full: %s" % objs,
          "\t%s -o kernel.full --build-id=sha1 -e _start "
          "-Ttext=0xffffffff80300000 -z norelro %s" % (LD, objs)]
    for _d, f in units:
        mk += ["", "%s.o: $(S)/kern/%s" % (f[:-2], f),
               "\t$(CC) -c $(CFLAGS) -MD -MF.depend.%s.o -Werror "
               "$(S)/kern/%s" % (f[:-2], f)]
    with open(os.path.join(objdir, "Makefile"), "w") as fh:
        fh.write("\n".join(mk) + "\n")
    sh(["make", "kernel.full"], cwd=objdir)

    src = os.path.join(kern, patched[1])
    with open(src) as fh:
        before = fh.read()
    with open(os.path.join(FIX, *patched)) as fh:
        after = fh.read()
    patch = os.path.join(t, "fix-demo.patch")
    with open(patch, "w") as fh:
        fh.writelines(difflib.unified_diff(
            before.splitlines(True), after.splitlines(True),
            "a/sys/kern/" + patched[1], "b/sys/kern/" + patched[1]))
    return src, objdir, patch, before


# A probe site as sys/sdt.h compiles it: a nop, and a record of it in
# the tracepoint set.
SDT_SRC = """
extern int sdt_demo_probe;
int demo_sink(int);
#define DEMO_PROBE() do {						\\
	__asm__ goto("0: nopw 0(%%%%rax,%%%%rax,1)\\n"			\\
	    ".pushsection set_sdt_tracepoint_set, \\"aw\\"\\n"		\\
	    ".quad sdt_demo_probe\\n.quad 0b\\n.quad %%l0\\n.quad 0\\n"	\\
	    ".popsection" : : : : out);					\\
	break;								\\
out:									\\
	demo_sink(1);							\\
} while (0)
int demo_first(int x) { DEMO_PROBE(); return (x + %d); }
int demo_second(int x) { %s return (x * 3); }
"""


@unittest.skipUnless(have(CC) and have(LD), "needs clang and ld.lld")
class PipelineTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-test.")
        t = cls.tmp
        objs = []
        for rel, extra in (("kernel/start.c", []),
                           ("kernel/kern_aaa.c", []),
                           ("orig/kern_demo.c", []),
                           ("kernel/kern_other.c", []),
                           ("bad_orig/kern_bad.c", ["-fomit-frame-pointer"])):
            out = os.path.join(t, "k_" + os.path.basename(rel)[:-2] + ".o")
            sh([CC, "-c"] + KFLAGS + extra + [os.path.join(FIX, rel),
                                              "-o", out])
            objs.append(out)
        cls.kernel = os.path.join(t, "kernel.full")
        sh([LD, "-o", cls.kernel, "--build-id=sha1", "-e", "_start",
            "-Ttext=0xffffffff80300000", "-z", "norelro"] + objs)
        for d in ("orig", "patched", "bad_orig", "bad_patched"):
            os.makedirs(os.path.join(t, d))
        for d, f in (("orig", "kern_demo.c"), ("patched", "kern_demo.c"),
                     ("bad_orig", "kern_bad.c"), ("bad_patched",
                                                  "kern_bad.c")):
            sh([CC, "-c"] + KFLAGS + SPLIT +
               [os.path.join(FIX, d, f), "-o",
                os.path.join(t, d, f[:-2] + ".o")])
        cls.kimg = KernelImage(cls.kernel)

    @classmethod
    def tearDownClass(cls):
        if not os.environ.get("KPB_KEEP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def pair(self, a, b, name):
        return (diff.ObjInfo(os.path.join(self.tmp, a, name)),
                diff.ObjInfo(os.path.join(self.tmp, b, name)))

    # -- kernel image -------------------------------------------------------

    def test_kernel_identity(self):
        self.assertEqual(len(self.kimg.build_id), 20)
        self.assertTrue(any(v[0] == "clang"
                            for v in self.kimg.compiler_versions()))

    def test_sympos_counts_like_the_kernel(self):
        # kern_aaa.c (object), kern_demo.c (func), kern_other.c (func)
        m = self.kimg.matches("demo_helper")
        self.assertEqual([s.file for s in m],
                         ["kern_aaa.c", "kern_demo.c", "kern_other.c"])
        pos, sym = self.kimg.find("demo_helper", "kern_demo.c")
        self.assertEqual(pos, 1)
        self.assertEqual(sym.type, elf.STT_FUNC)
        # A FUNC-only count (what upstream buildpatch does) gives 0 here,
        # which the kernel would resolve to the *object* in kern_aaa.c.
        funcs_only = [s for s in m if s.type == elf.STT_FUNC]
        self.assertEqual(funcs_only.index(sym), 0)

    def test_patchable_checks(self):
        _pos, good = self.kimg.find("demo_handler", want_local=False)
        self.assertEqual(self.kimg.check_patchable(good), [])
        _pos, leaf = self.kimg.find("bad_leaf", want_local=False)
        self.assertTrue(any("push %rbp" in p
                            for p in self.kimg.check_patchable(leaf)))
        # D59491 and kernel/ (options LIVEPATCH) only need room for the jmp.
        self.assertEqual(self.kimg.check_patchable(leaf, "kpatch-jmp"), [])
        self.assertEqual(self.kimg.check_patchable(leaf, "livepatch"), [])
        self.assertIsNone(self.kimg.live_patch_side)    # strictest rule

    def test_function_stats(self):
        funcs = self.kimg.functions()
        names = [s.name for s in funcs]
        self.assertIn("bad_leaf", names)
        self.assertNotIn("bad_limit", names)            # an object
        up = self.kimg.function_stats("kpatch")
        jmp = self.kimg.function_stats("kpatch-jmp")
        lp = self.kimg.function_stats("livepatch")
        for st in (up, jmp, lp):
            self.assertEqual(st["functions"], len(funcs))
            self.assertEqual(st["patchable"] +
                             len([s for s in funcs
                                  if self.kimg.problems(s, st["side"])]),
                             len(funcs))
        # bad_leaf has no frame: refused by the upstream rule only, and
        # counted with its first byte.
        self.assertGreaterEqual(up["problems"]["push-rbp"], 1)
        self.assertNotIn("push-rbp", lp["problems"])
        self.assertNotIn("push-rbp", jmp["problems"])
        self.assertGreater(jmp["patchable"], up["patchable"])
        self.assertGreaterEqual(lp["patchable"], jmp["patchable"])
        _pos, leaf = self.kimg.find("bad_leaf", want_local=False)
        first = self.kimg.elf.read_vaddr(leaf.value, 1)[0]
        self.assertGreaterEqual(up["first_bytes"][first], 1)
        with self.assertRaises(ValueError):
            self.kimg.problems(leaf, "other")
        from kpb import cli
        out = os.path.join(self.tmp, "kernel-info.txt")
        with open(out, "w") as fh:
            old, sys.stdout = sys.stdout, fh
            try:
                rc = cli.main(["kernel-info", self.kernel, "--functions"])
            finally:
                sys.stdout = old
        self.assertEqual(rc, 0)
        with open(out) as fh:
            text = fh.read()
        for side in ("kpatch", "kpatch-jmp", "livepatch"):
            self.assertIn("\n%s rules (" % side, text)
        self.assertIn("no 'push %rbp' first", text)
        self.assertIn("first byte instead: %#04x" % first, text)
        # Only the rules of kernel/ have a count of the functions that
        # can be switched thread by thread.
        self.assertEqual(len(re.findall(r"(?m)^  thread by thread +\d+ "
                                        r"\(\d+\.\d%\)$", text)), 1)
        self.assertRegex(text, r"(?s)\nlivepatch rules \(.*"
                               r"\n  thread by thread +\d+ \(\d+\.\d%\)"
                               r"\n  of them, one instruction +\d+ ")

    # -- diff ---------------------------------------------------------------

    def test_diff_detects_only_real_changes(self):
        o, p = self.pair("orig", "patched", "kern_demo.o")
        d = diff.diff_objects(o, p)
        self.assertEqual(sorted(d.changed), ["demo_handler", "demo_helper"])
        self.assertEqual(d.new_funcs, ["demo_validate"])
        # demo_log/demo_unchanged reference strings that moved in .rodata;
        # demo_switch has a jump table: none of them may show up as changed.
        for name in ("demo_log", "demo_unchanged", "demo_switch"):
            self.assertNotIn(name, d.changed)
        self.assertEqual(d.errors, [])

    def test_diff_refuses_data_and_linker_set_changes(self):
        o, p = self.pair("bad_orig", "bad_patched", "kern_bad.o")
        d = diff.diff_objects(o, p)
        joined = "\n".join(d.errors)
        self.assertIn("static data 'bad_limit' changed", joined)
        self.assertIn("static data 'bad_sysinit' changed", joined)
        self.assertIn("linker set 'set_sysinit_set' changed", joined)
        self.assertTrue(any("SYSINIT" in w for w in d.warnings))

    def test_extract_refuses_function_without_frame_pointer(self):
        o, p = self.pair("bad_orig", "bad_patched", "kern_bad.o")
        d = diff.diff_objects(o, p)
        d.errors = []          # look past the data errors
        d.changed = ["bad_leaf"]
        ex = extract.extract(d, p, self.kimg, 9,
                             os.path.join(self.tmp, "bad.o"))
        self.assertTrue(any("push %rbp" in e for e in ex.errors))

    def test_extract_reports_what_it_cannot_hold(self):
        # A construct the patch object cannot express is an error of the
        # report, not an exception, and no object is written.
        o, p = self.pair("orig", "patched", "kern_demo.o")
        d = diff.diff_objects(o, p)
        sym = p.funcs["demo_handler"]
        relas = p.relas_in(sym.shndx, sym.value, sym.value + sym.size)
        relas[0].type = 0x63
        out = os.path.join(self.tmp, "cannot.o")
        ex = extract.extract(d, p, self.kimg, 3, out)
        self.assertTrue(any("unsupported relocation type 99" in e
                            for e in ex.errors), ex.errors)
        self.assertFalse(os.path.exists(out))

    def test_reader_errors_are_one_line(self):
        from kpb import cli
        notelf = os.path.join(self.tmp, "notelf")
        with open(notelf, "w") as fh:
            fh.write("#!/bin/sh\n")
        short = os.path.join(self.tmp, "short.o")
        with open(os.path.join(self.tmp, "orig", "kern_demo.o"), "rb") as fh:
            data = fh.read()
        with open(short, "wb") as fh:
            fh.write(data[:len(data) // 2])
        log = os.path.join(self.tmp, "err.txt")
        for argv, text in (
                (["inspect", notelf], "not an ELF file"),
                (["kernel-info", short], "truncated?"),
                (["diff", "%s:%s" % (short, short)], "truncated?")):
            with open(log, "w") as fh:
                old, sys.stderr = sys.stderr, fh
                try:
                    rc = cli.main(argv)
                finally:
                    sys.stderr = old
            with open(log) as fh:
                err = fh.read()
            self.assertEqual(rc, 1, argv)
            self.assertTrue(err.startswith("kpatch-build: error: "), err)
            self.assertIn(text, err)
            self.assertEqual(err.count("\n"), 1, err)
        with self.assertRaises(elf.ElfError):
            elf.ElfFile(short)

    # -- extract ------------------------------------------------------------

    def run_extract(self):
        o, p = self.pair("orig", "patched", "kern_demo.o")
        d = diff.diff_objects(o, p)
        out = os.path.join(self.tmp, "kpb_tu0.o")
        return extract.extract(d, p, self.kimg, 0, out)

    def test_extract_object(self):
        ex = self.run_extract()
        self.assertEqual(ex.errors, [])
        funcs = {f.name: f for f in ex.funcs}
        self.assertEqual(funcs["demo_helper"].sympos, 1)
        self.assertTrue(funcs["demo_helper"].local)
        self.assertEqual(funcs["demo_handler"].sympos, 0)
        relocs = {r.real_name: r for r in ex.relocs}
        # demo_counter: kern_aaa.c object (#0), kern_demo.c (#1), other (#2)
        self.assertEqual(relocs["demo_counter"].sympos, 1)
        self.assertIn("demo_log", relocs)
        self.assertIn("demo_names", relocs)
        self.assertNotIn("demo_helper", relocs)   # replaced, called directly

        o = elf.ElfFile(ex.out_path)
        syms = {s.name: s for s in o.symbols if s.name}
        self.assertEqual(syms["__kpb_new_0_demo_handler"].bind,
                         elf.STB_GLOBAL)
        self.assertTrue(syms["__kpb_new_0_demo_handler"].defined)
        self.assertTrue(syms["demo_validate"].defined)
        self.assertFalse(syms["__kpb_0_demo_counter"].defined)
        self.assertFalse(syms["printf"].defined)
        self.assertNotIn("demo_switch", syms)
        self.assertNotIn("demo_unchanged", syms)
        # strings used by the new code travel with it
        strs = b"".join(bytes(s.data) for s in o.sections
                        if s.flags & elf.SHF_STRINGS)
        self.assertIn(b"demo: rejected %d\n", strs)
        # the object links on its own (relocatable link)
        sh([LD, "-r", "-o", os.path.join(self.tmp, "relink.o"),
            ex.out_path])

    def test_relax_gotpcrel_instructions(self):
        rex = elf.R_X86_64_REX_GOTPCRELX
        # movq foo@GOTPCREL(%rip), %rbx -> leaq foo(%rip), %rbx
        d = bytearray(b"\x48\x8b\x1d\0\0\0\0")
        self.assertEqual(extract.relax_gotpcrel(d, 3, rex),
                         (elf.R_X86_64_PC32, 3))
        self.assertEqual(bytes(d[:3]), b"\x48\x8d\x1d")
        # call *foo@GOTPCREL(%rip) -> addr32 call foo
        d = bytearray(b"\xff\x15\0\0\0\0")
        self.assertEqual(
            extract.relax_gotpcrel(d, 2, elf.R_X86_64_GOTPCRELX),
            (elf.R_X86_64_PC32, 2))
        self.assertEqual(bytes(d[:2]), b"\x67\xe8")
        # jmp *foo@GOTPCREL(%rip) -> jmp foo; nop (field moves back a byte)
        d = bytearray(b"\xff\x25\0\0\0\0")
        self.assertEqual(
            extract.relax_gotpcrel(d, 2, elf.R_X86_64_GOTPCRELX),
            (elf.R_X86_64_PC32, 1))
        self.assertEqual(bytes(d), b"\xe9\0\0\0\0\x90")
        # anything else is refused: addq foo@GOTPCREL(%rip), %rax;
        # a 32-bit mov would truncate a kernel address
        for code, rtype in ((b"\x48\x03\x05\0\0\0\0", rex),
                            (b"\x8b\x05\0\0\0\0", elf.R_X86_64_GOTPCRELX),
                            (b"\x48\x8b\x05\0\0\0\0", elf.R_X86_64_GOTPCREL)):
            with self.assertRaises(extract.ExtractError):
                extract.relax_gotpcrel(bytearray(code), len(code) - 4, rtype)

    def test_extract_rewrites_got_loads(self):
        # clang <= 18 loads __stack_chk_guard through the GOT on FreeBSD
        # targets; the module linker has no GOT.  Inline assembly makes the
        # test independent of the compiler version.
        d = os.path.join(self.tmp, "got")
        os.makedirs(d, exist_ok=True)
        src = os.path.join(d, "kern_got.c")
        with open(src, "w") as fh:
            fh.write("int printf(const char *, ...);\n"
                     "void *got_user(void) {\n"
                     "\tvoid *p;\n"
                     "\t__asm__ volatile(\"movq printf@GOTPCREL(%%rip), %0\"\n"
                     "\t    : \"=r\"(p));\n"
                     "\treturn p;\n"
                     "}\n")
        obj = os.path.join(d, "kern_got.o")
        sh([CC, "-c"] + KFLAGS + SPLIT + [src, "-o", obj])
        pi = diff.ObjInfo(obj)
        self.assertIn(elf.R_X86_64_REX_GOTPCRELX,
                      [r.type for r in pi.elf.relas_for(
                          pi.funcs["got_user"].shndx)])
        td = diff.TUDiff("kern_got.c", obj, obj)
        td.new_funcs = ["got_user"]
        out = os.path.join(d, "kpb_tu0.o")
        ex = extract.extract(td, pi, self.kimg, 0, out)
        self.assertEqual(ex.errors, [])
        self.assertEqual(ex.relaxed, 1)
        o = elf.ElfFile(out)
        sec = [s for s in o.sections if s.name == ".text.got_user"][0]
        relas = o.relas_for(sec.index)
        self.assertEqual([r.type for r in relas], [elf.R_X86_64_PC32])
        self.assertEqual(o.symbols[relas[0].sym].name, "printf")
        self.assertEqual(sec.data[relas[0].offset - 2], 0x8D)   # lea
        sh([LD, "-r", "-o", os.path.join(d, "relink.o"), out])

    # -- instruction ends of PC-relative references ------------------------

    def test_x86_lengths(self):
        cases = [
            ("c6 05 00 00 00 00 01", 7),              # movb $1, x(%rip)
            ("66 c7 05 00 00 00 00 02 00", 9),        # movw $2, x(%rip)
            ("c7 05 00 00 00 00 03 00 00 00", 10),    # movl $3, x(%rip)
            ("48 c7 05 00 00 00 00 03 00 00 00", 11),  # movq $3, x(%rip)
            ("80 3d 00 00 00 00 03", 7),              # cmpb $3, x(%rip)
            ("f7 05 00 00 00 00 00 01 00 00", 10),    # testl $256, x(%rip)
            ("f6 05 00 00 00 00 01", 7),              # testb $1, x(%rip)
            ("f7 1d 00 00 00 00", 6),                 # negl x(%rip)
            ("48 b8 11 22 33 44 55 66 77 88", 10),    # movabs $imm64, %rax
            ("66 b8 34 12", 4),                       # movw $0x1234, %ax
            ("0f 84 00 00 00 00", 6),                 # je rel32
            ("f3 0f 1e fa", 4),                       # endbr64
            ("f0 48 0f b1 0d 00 00 00 00", 9),        # lock cmpxchg
            ("0f 01 f8", 3),                          # swapgs
            ("0f a2", 2),                             # cpuid
            ("c4 e2 79 18 05 00 00 00 00", 9),        # vbroadcastss
            ("c4 e3 79 0f c1 04", 6),                 # vpalignr $4
            ("62 f1 7c 48 28 05 00 00 00 00", 10),    # vmovaps (EVEX)
            ("c8 10 00 01", 4),                       # enter $16, $1
            ("a1 00 00 00 00 00 00 00 80", 9),        # movabs moffs, %eax
        ]
        for hexcode, n in cases:
            code = bytes.fromhex(hexcode.replace(" ", ""))
            self.assertEqual(x86.insn_length(code, 0), n, hexcode)
        with self.assertRaises(x86.DecodeError):
            x86.insn_length(b"\x06", 0)               # push %es: invalid

    @unittest.skipUnless(have("llvm-objdump"), "needs llvm-objdump")
    def test_x86_decoder_matches_objdump(self):
        import re
        obj = os.path.join(self.tmp, "k_kern_demo.o")
        out = sh(["llvm-objdump", "-d", "--no-show-raw-insn", obj])
        o = elf.ElfFile(obj)
        text = [s for s in o.sections if s.flags & elf.SHF_EXECINSTR]
        want, got = set(), set()
        for line in out.splitlines():
            m = re.match(r"^\s*([0-9a-f]+):\s", line)
            if m:
                want.add(int(m.group(1), 16))
        for sec in text:
            for ins in x86.decode(sec.data):
                got.add(ins.start)
        self.assertEqual(got, want)

    def test_reference_with_trailing_immediate(self):
        # Statics that share one section (like __read_mostly variables):
        # 'movb $1, imm_flag(%rip)' is encoded as section+4-5, which a
        # fixed 4-byte bias would map to imm_count, the variable before it.
        d = os.path.join(self.tmp, "imm")
        os.makedirs(d, exist_ok=True)
        decl = ("#define RM __attribute__((section(\".data.read_mostly\")))\n"
                "static int imm_count RM = 1;\n"
                "static char imm_flag RM;\n"
                "static short imm_word RM;\n"
                "static int imm_mode RM;\n"
                "int imm_get(void) { return imm_flag + imm_word + imm_mode; }"
                "\nvoid imm_reset(int v) { imm_flag = v; imm_word = v; "
                "imm_mode = v; }\n")
        body = {"orig": "int imm_set(int x) { imm_count += x; "
                        "return imm_count; }\n",
                "patched": "int imm_set(int x) { imm_flag = 1; "
                           "imm_word = 2; imm_mode = 3; imm_count += x; "
                           "return imm_count; }\n"}
        objs = {}
        for v in ("orig", "patched"):
            os.makedirs(os.path.join(d, v), exist_ok=True)
            src = os.path.join(d, v, "kern_imm.c")
            with open(src, "w") as fh:
                fh.write(decl + body[v])
            objs[v] = os.path.join(d, v, "kern_imm.o")
            sh([CC, "-c"] + KFLAGS + SPLIT + [src, "-o", objs[v]])
        kobj = os.path.join(d, "k_kern_imm.o")
        sh([CC, "-c"] + KFLAGS + [os.path.join(d, "orig", "kern_imm.c"),
                                  "-o", kobj])
        kernel = os.path.join(d, "kernel.full")
        sh([LD, "-o", kernel, "--build-id=sha1", "-e", "imm_set",
            "-Ttext=0xffffffff80300000", "-z", "norelro", kobj])
        oi, pi = diff.ObjInfo(objs["orig"]), diff.ObjInfo(objs["patched"])
        td = diff.diff_objects(oi, pi)
        self.assertEqual(td.changed, ["imm_set"])
        self.assertEqual(td.errors, [])
        ex = extract.extract(td, pi, KernelImage(kernel), 0,
                             os.path.join(d, "kpb_tu0.o"))
        self.assertEqual(ex.errors, [])
        by_local = {r.local_name: r.real_name for r in ex.relocs}
        o = elf.ElfFile(ex.out_path)
        sec = [s for s in o.sections if s.name == ".text.__kpb_new_0_imm_set"
               or s.name == ".text.imm_set"][0]
        addends = {}
        for r in o.relas_for(sec.index):
            name = by_local.get(o.symbols[r.sym].name)
            if name:
                addends.setdefault(name, set()).add(r.addend)
        self.assertEqual(addends["imm_flag"], {-5})
        self.assertEqual(addends["imm_word"], {-6})
        self.assertEqual(addends["imm_mode"], {-8})
        self.assertEqual(addends["imm_count"], {-4})
        # Without the decoded instruction ends the reference is ambiguous
        # and must be refused, not guessed.
        r = [r for r in pi.elf.relas_for(pi.funcs["imm_set"].shndx)
             if r.addend == -5][0]
        r.bias = None
        with self.assertRaises(diff.DiffError):
            pi.section_target(r)

    # -- module in the kernel's record format (no buildpatch) ---------------

    def build_native_module(self, tag="native", replaces=(), obj_hooks=None,
                            per_thread=False, states=()):
        ex = self.run_extract()
        d = os.path.join(self.tmp, tag)
        os.makedirs(d, exist_ok=True)
        objs = [ex.out_path]
        exs = [ex]
        if obj_hooks:
            # Hooks belong to a module the patch lists.  The records
            # stay those of the kernel: this is for what reads the lists
            # (tests/test_modules.py builds a real patch for a module).
            for name in sorted(obj_hooks):
                target = types.SimpleNamespace(
                    name=name, func_id=lambda: (8, 0x1234abcd))
                if name == min(obj_hooks):
                    ex.target = target
                else:
                    exs.append(types.SimpleNamespace(
                        target=target, funcs=[], relocs=[], srcfile=None,
                        out_path=None))
            hc = os.path.join(d, "hooks.c")
            with open(hc, "w") as fh:
                for fn in sorted({f for fns in obj_hooks.values()
                                  for f in fns.values() if f}):
                    fh.write("void %s(void);\nvoid %s(void) { }\n" %
                             (fn, fn))
            objs.append(os.path.join(d, "hooks.o"))
            sh([CC, "-c"] + KFLAGS + [hc, "-o", objs[-1]])
        mc = os.path.join(d, "kpb_meta.c")
        with open(mc, "w") as fh:
            fh.write(module.render_meta_c("kpb_demo", exs,
                                          self.kimg.build_id,
                                          replace=bool(replaces),
                                          replaces=replaces,
                                          obj_hooks=obj_hooks,
                                          per_thread=per_thread,
                                          states=states))
        mo = os.path.join(d, "kpb_meta.o")
        sh([CC, "-c"] + KFLAGS + ["-I", os.path.join(HERE, "stubs"), mc,
                                  "-o", mo])
        ko = os.path.join(d, "kpb_demo.ko")
        sh([LD, "-r", "-o", ko] + objs + [mo])
        return ex, ko

    def test_native_module(self):
        ex, ko = self.build_native_module()
        names = [r.local_name for r in module.reloc_order([ex])]
        self.assertEqual(module.finalize(ko, names), len(names))
        # idempotent
        self.assertEqual(module.finalize(ko, names), len(names))
        self.check_final_module(ko, ex)
        pm = module.PatchModule(ko)
        self.assertEqual(pm.version, 0)
        self.assertEqual([s["name"] for s in pm.sets], ["kpb_demo"])
        self.assertEqual(sorted(f["old_sym"] for f in pm.sets[0]["funcs"]),
                         ["demo_handler", "demo_helper"])
        self.assertEqual({f["flags"] for f in pm.sets[0]["funcs"]},
                         {module.PATCH_USING_SYMPOS})
        self.assertEqual(pm.marked, {n: i for i, n in enumerate(names)})
        self.assertEqual(pm.replaces, [])
        self.assertEqual(pm.states, [])
        with self.assertRaises(module.ModuleError):
            module.finalize(ko, names + ["no_such_symbol"])

    def test_native_module_names_the_sets_it_replaces(self):
        _ex, ko = self.build_native_module("native_replaces",
                                           ["fix_a", "fix_b"])
        pm = module.PatchModule(ko)
        self.assertEqual(pm.sets[0]["flags"], module.SET_REPLACE)
        self.assertEqual(pm.replaces, [{"set": "kpb_demo", "old": "fix_a"},
                                       {"set": "kpb_demo", "old": "fix_b"}])
        self.assertEqual([k for k, _s, _o in pm.spans].count("replace"), 2)
        syms = {s.name: s for s in pm.elf.symbols}
        self.assertEqual(syms[module.REPLACES_SYMBOL].bind, elf.STB_GLOBAL)
        self.assertEqual(pm.elf.sec(syms[module.REPLACES_SYMBOL].shndx).name,
                         ".kpatch.replaces")

    def test_native_module_with_states(self):
        _ex, ko = self.build_native_module(
            "native_states", states=[("limit", 2), ("form", 0x7fffffff)])
        pm = module.PatchModule(ko)
        self.assertEqual(pm.states, [
            {"set": "kpb_demo", "name": "limit", "version": 2, "flags": 0},
            {"set": "kpb_demo", "name": "form", "version": 0x7fffffff,
             "flags": 0}])
        self.assertEqual([k for k, _s, _o in pm.spans].count("state"), 2)
        syms = {s.name: s for s in pm.elf.symbols}
        self.assertEqual(syms[module.STATES_SYMBOL].bind, elf.STB_GLOBAL)
        self.assertEqual(pm.elf.sec(syms[module.STATES_SYMBOL].shndx).name,
                         ".kpatch.states")

    def test_native_module_with_hooks_for_a_module(self):
        _ex, ko = self.build_native_module(
            "native_objhooks", obj_hooks={
                "demo.ko": {"coming": "demo_up", "going": "demo_down"}})
        pm = module.PatchModule(ko)
        self.assertEqual(pm.objs, [{"name": "demo.ko", "funcs": 8,
                                    "id": 0x1234abcd}])
        self.assertEqual(pm.objhooks, [{
            "set": "kpb_demo", "obj": "demo.ko", "coming": "demo_up",
            "going": "demo_down"}])
        self.assertEqual([k for k, _s, _o in pm.spans].count("objhook"), 1)
        syms = {s.name: s for s in pm.elf.symbols}
        self.assertEqual(syms[module.OBJHOOKS_SYMBOL].bind, elf.STB_GLOBAL)
        self.assertEqual(pm.elf.sec(syms[module.OBJHOOKS_SYMBOL].shndx).name,
                         ".kpatch.objhooks")
        # A list without its end.
        sec = pm.elf.sec(syms[module.OBJHOOKS_SYMBOL].shndx)
        size = module.LAYOUT["objhook"][0]
        self.assertEqual(sec.size, 2 * size)
        pm.elf.close()
        with open(ko, "rb") as fh:
            data = bytearray(fh.read())
        rela = [s for s in pm.elf.sections if s.type == elf.SHT_RELA and
                s.info == sec.index][0]
        self.assertEqual(rela.size, 4 * 24)
        # The relocation of the module's name (the second of the four,
        # at offset 8) gives the last record a set instead.
        self.assertEqual(struct.unpack_from("<Q", data, rela.offset + 24),
                         (8,))
        struct.pack_into("<Q", data, rela.offset + 24, size)
        bad = os.path.join(self.tmp, "native_objhooks", "noend.ko")
        with open(bad, "wb") as fh:
            fh.write(data)
        with self.assertRaisesRegex(module.ModuleError,
                                    "'livepatch_objhooks' has no end"):
            module.PatchModule(bad)

    def test_finalize_refuses_local_symbols(self):
        ex, ko = self.build_native_module("native_local")
        names = [r.local_name for r in module.reloc_order([ex])]
        loc = os.path.join(self.tmp, "native_local", "local.ko")
        objcopy = shutil.which("llvm-objcopy") or shutil.which("objcopy")
        if objcopy is None:
            self.skipTest("needs objcopy")
        sh([objcopy, "-L", names[0], ko, loc])
        if elf.ElfFile(loc).symbols and [
                s for s in elf.ElfFile(loc).symbols
                if s.name == names[0] and s.local]:
            with self.assertRaises(module.ModuleError):
                module.finalize(loc, names)

    # -- metadata + upstream buildpatch -------------------------------------

    def test_meta_and_upstream_buildpatch(self):
        ex = self.run_extract()
        up = os.path.join(HERE, ".upstream", "repo")
        try:
            sh(["sh", os.path.join(HERE, "fetch_upstream.sh")])
        except AssertionError as e:
            self.skipTest("upstream not reachable: %s" % e)
        bph = os.path.join(up, "tools", "tools", "buildpatch")
        src = meta.render_meta_c("kpb_demo", [ex])
        mc = os.path.join(self.tmp, "kpb_meta.c")
        with open(mc, "w") as fh:
            fh.write(src)
        mo = os.path.join(self.tmp, "kpb_meta.o")
        sh([CC, "-c"] + KFLAGS + ["-I", os.path.join(HERE, "stubs"),
                                  "-I", bph, mc, "-o", mo])
        raw = os.path.join(self.tmp, "raw.ko")
        sh([LD, "-r", "-o", raw, ex.out_path, mo])

        if not os.path.exists("/usr/include/gelf.h") and \
                not os.path.exists("/usr/local/include/gelf.h") and \
                not sys.platform.startswith("freebsd"):
            self.skipTest("libelf headers not installed")
        shim = os.path.join(self.tmp, "shim", "sys")
        os.makedirs(shim)
        for h in ("kpatch.h", "elf_common.h"):
            shutil.copy(os.path.join(up, "sys", "sys", h), shim)
        tool = os.path.join(self.tmp, "buildpatch")
        sh(["cc", "-O1", "-w", "-include", "stdint.h",
            "-I", os.path.dirname(shim),
            os.path.join(bph, "buildpatch.c")] +
           ([] if sys.platform.startswith("freebsd") else
            [os.path.join(HERE, "stubs", "libelf_compat.c")]) +
           ["-o", tool, "-lelf"])
        final = os.path.join(self.tmp, "final.ko")
        log = sh([tool, raw, final, self.kernel])
        self.assertIn("Created .kpatch.info", log)
        self.check_final_module(final, ex)
        # The module written without buildpatch(8) carries the same records.
        _ex, nko = self.build_native_module("native_cmp")
        module.finalize(nko, [r.local_name for r in ex.relocs])
        up_m, nat_m = module.PatchModule(final), module.PatchModule(nko)
        self.assertEqual(up_m.build_id, nat_m.build_id)
        self.assertEqual(up_m.relocs, nat_m.relocs)
        self.assertEqual(up_m.marked, nat_m.marked)
        strip = [dict(st, funcs=[dict(f, new_sym=None) for f in st["funcs"]])
                 for st in up_m.sets]
        self.assertEqual(strip, [dict(st, funcs=[dict(f, new_sym=None)
                                                 for f in st["funcs"]])
                                 for st in nat_m.sets])

    def check_final_module(self, path, ex):
        """Emulate kpatch_detect()/kpatch_resolve() on the final module."""
        ko = elf.ElfFile(path)
        info = ko.section(".kpatch.info")
        self.assertIsNotNone(info)
        data = bytes(info.data)
        version, = struct.unpack_from("<i", data, 0)
        bid_len, = struct.unpack_from("<Q", data, 8)
        self.assertEqual(version, 0)
        self.assertEqual(data[16:16 + bid_len], self.kimg.build_id)

        def ptr(sec, off):
            for r in ko.relas_for(sec.index):
                if r.offset == off:
                    sym = ko.symbols[r.sym]
                    tsec = ko.sections[sym.shndx]
                    return tsec, sym.value + r.addend, sym
            return None

        def string(sec, off):
            tsec, toff, _sym = ptr(sec, off)
            return elf.cstring_at(tsec.data, toff).decode()

        funcs = ko.section(".kpatch.funcs")
        want = {f.name: f for f in ex.funcs}
        seen = set()
        for i in range(funcs.size // 32):
            base = i * 32
            name = string(funcs, base + 8)
            sympos, _flags = struct.unpack_from("<ii", bytes(funcs.data),
                                                base + 24)
            _t, _o, newsym = ptr(funcs, base)
            self.assertEqual(newsym.name, want[name].new_name)
            target = self.kimg.matches(name)[sympos]
            self.assertEqual(target.type, elf.STT_FUNC, name)
            if target.local:    # STT_FILE scoping only applies to locals
                self.assertEqual(target.file, "kern_demo.c", name)
            seen.add(name)
        self.assertEqual(seen, set(want))

        relocs = ko.section(".kpatch.relocs")
        rmeta = []
        for i in range(relocs.size // 24):
            base = i * 24
            name = string(relocs, base)
            sympos, = struct.unpack_from("<i", bytes(relocs.data), base + 16)
            target = self.kimg.matches(name)[sympos]
            self.assertTrue(target.local, name)
            self.assertEqual(target.file, "kern_demo.c", name)
            rmeta.append(name)
        marked = {s.name: s.value for s in ko.symbols
                  if s.shndx == SHN_FREEBSD_KPATCH}
        by_local = {r.local_name: r.real_name for r in ex.relocs}
        self.assertEqual(set(marked), set(by_local))
        for local, idx in marked.items():
            self.assertEqual(rmeta[idx], by_local[local])

    # -- full build pipeline on a fake tree -----------------------------------

    @unittest.skipUnless(have("make") and have("patch"), "needs make, patch")
    def test_build_pipeline_on_fake_tree(self):
        import argparse
        t = os.path.join(self.tmp, "tree")
        src, objdir, patch, before = fake_tree(t)
        os.utime(src, ns=(10 ** 18, 10 ** 18))   # recognisable timestamp
        obj_mtime = os.stat(os.path.join(objdir, "kern_demo.o")).st_mtime_ns
        dep = os.path.join(objdir, ".depend.kern_demo.o")
        dep_mtime = os.stat(dep).st_mtime_ns

        args = argparse.Namespace(
            srcdir=os.path.join(t, "src"), objdir=objdir,
            workdir=os.path.join(t, "work"), patches=[patch], strip=1,
            jobs=2, name="fix_demo", make_target=None, make="make",
            skip_compiler_check=False, check_running=False, no_module=True,
            hooks=None, buildpatch=None, output_dir=t,
            pre_patch=None, post_patch=None, pre_unpatch=None,
            post_unpatch=None)
        kmoddir = build.build(args)

        import json
        with open(os.path.join(args.workdir, "report.json")) as fh:
            rep = json.load(fh)
        self.assertEqual(sorted(f["name"] for f in rep["patched_functions"]),
                         ["demo_handler", "demo_helper"])
        for f in ("kpb_tu0.o", "kpb_meta.c", "Makefile"):
            self.assertTrue(os.path.exists(os.path.join(kmoddir, f)), f)
        # the tree is back to its original state, timestamps included
        with open(src) as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(os.stat(src).st_mtime_ns, 10 ** 18)
        self.assertEqual(os.stat(os.path.join(objdir,
                                              "kern_demo.o")).st_mtime_ns,
                         obj_mtime)
        # dependency files of the real build are not rewritten
        self.assertEqual(os.stat(dep).st_mtime_ns, dep_mtime)

    # -- make -n parsing ----------------------------------------------------

    def test_parse_make_n(self):
        out = "\n".join([
            "cc -target x86_64-unknown-freebsd15.0 --sysroot=/x -c -O2 "
            "-MD -MF.depend.kern_mib.o -MTkern_mib.o -Werror "
            "../../../kern/kern_mib.c",
            "ctfconvert -L VERSION -g kern_mib.o",
            "MAKE=make sh ../../../conf/newvers.sh GENERIC",
            "cc -c -O2 vers.c",
            "/usr/local/bin/ccache cc -c -O2 -I. /usr/src/sys/x/y.c "
            "-o y_alt.o",
        ])
        cmds = build.parse_make_n(out, "/usr/obj/sys/GENERIC")
        self.assertEqual(sorted(cmds), ["kern_mib.o", "vers.o", "y_alt.o"])
        c = cmds["kern_mib.o"]
        self.assertEqual(c.src, "/usr/kern/kern_mib.c")
        v = c.variant("/w/kern_mib.o")
        for bad in ("-MD", "-MF.depend.kern_mib.o", "-MTkern_mib.o",
                    "-Werror"):
            self.assertNotIn(bad, v)
        self.assertEqual(v[-2:], ["-o", "/w/kern_mib.o"])
        self.assertIn("-ffunction-sections", v)
        self.assertNotIn("y_alt.o", cmds["y_alt.o"].variant("/w/y.o")[:-1])


@unittest.skipUnless(have(CC) and have(LD), "needs clang and ld.lld")
class LinkageTest(unittest.TestCase):
    """A patch that makes a global function or variable static, or a
    static one global: the running kernel has them as they were."""

    NOINL = "int __attribute__((noinline)) "
    ONE = (NOINL + "shown(int x)\n{ return x + 1; }\n"
           "int shown_state = 3;\n"
           "static " + NOINL + "hidden(int x)\n{ return x * 5; }\n"
           "static int hidden_state = 4;\n"
           "int one(int x)\n{ hidden_state += x; shown_state += x;\n"
           "return shown(x) + hidden(x) + hidden_state; }\n")
    # Another static of each of the names, earlier in the kernel.
    TWIN = ("static " + NOINL + "hidden(int x)\n{ return x * 7; }\n"
            "static int hidden_state = 9;\n"
            "int twin(int x)\n{ hidden_state += x;\n"
            "return hidden(x) + hidden_state; }\n")
    TWO = "int two(int x)\n{ return x; }\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kpb-linkage.")
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.old = {n: self.compile("old", n, t) for n, t in (
            ("twin", self.TWIN), ("one", self.ONE), ("two", self.TWO))}
        start = self.compile("old", "start", "void _start(void) { }\n")
        path = os.path.join(self.tmp, "kernel.full")
        sh([LD, "-o", path, "--build-id=sha1", "-e", "_start",
            "-Ttext=0xffffffff80300000", "-z", "norelro", start] +
           [self.old[n] for n in ("twin", "one", "two")])
        self.k = KernelImage(path)

    def compile(self, d, name, text):
        os.makedirs(os.path.join(self.tmp, d), exist_ok=True)
        src = os.path.join(self.tmp, d, name + ".c")
        with open(src, "w") as fh:
            fh.write(text)
        sh([CC, "-c"] + KFLAGS + SPLIT + [src, "-o", src[:-2] + ".o"])
        return src[:-2] + ".o"

    def analyze(self, **new):
        """What the patch that turns the files into these does:
        (functions, relocations, errors)."""
        pairs = [(n + ".c", self.old[n], self.compile("new", n, t))
                 for n, t in sorted(new.items())]
        diffs, exs = build.analyze(pairs, self.k,
                                   os.path.join(self.tmp, "kmod"))
        return ({(f.name, f.sympos, f.srcfile if f.local else None)
                 for ex in exs for f in ex.funcs},
                {(r.real_name, r.sympos, r.srcfile)
                 for ex in exs for r in ex.relocs},
                [e for r in diffs + exs for e in r.errors])

    def test_static_now(self):
        # As a fix of 15.1 does with tcp_pulloutofband(): changed too.
        one = self.ONE.replace("shown(int x)\n{ return x + 1",
                               "shown(int x)\n{ return x + 2") \
            .replace(self.NOINL + "shown", "static " + self.NOINL + "shown") \
            .replace("int shown_state", "static int shown_state") \
            .replace("shown_state += x", "shown_state += 2 * x")
        funcs, _relocs, errors = self.analyze(one=one)
        self.assertEqual(errors, [])
        self.assertEqual(funcs, {("shown", 0, None), ("one", 0, None)})
        # The kernel's variable, by its global name, and no copy of it.
        obj = elf.ElfFile(os.path.join(self.tmp, "kmod", "kpb_tu0.o"))
        self.assertEqual([s.defined for s in obj.symbols
                          if s.name == "shown_state"], [False])

    def test_static_no_longer(self):
        one = self.ONE.replace("static ", "")
        two = ("int hidden(int);\nextern int hidden_state;\n"
               "int two(int x)\n{ return hidden(x) + hidden_state; }\n")
        # Nothing changes in one.c but the linkage; two.c takes that
        # file's hidden() and hidden_state, not the first of the name.
        funcs, relocs, errors = self.analyze(one=one, two=two)
        self.assertEqual(errors, [])
        self.assertEqual(funcs, {("two", 0, None)})
        self.assertEqual(relocs, {("hidden", 1, "one.c"),
                                  ("hidden_state", 1, "one.c")})
        # Changed as well.
        funcs, relocs, errors = self.analyze(
            one=one.replace("x * 5", "x * 6"), two=two)
        self.assertEqual(errors, [])
        self.assertEqual(funcs, {("two", 0, None), ("hidden", 1, "one.c")})
        self.assertIn(("hidden_state", 1, "one.c"), relocs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
