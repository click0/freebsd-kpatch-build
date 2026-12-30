"""test_arm64.py — patches for an arm64 kernel, on a fake one (kpatch-build)

Runs on any host with a clang that has the AArch64 target and ld.lld.
The kernel of the fixtures is built for arm64 with the flags of FreeBSD's
(landing pads and signed return addresses, no position-independent
code), and the patch module the way sys/conf/kmod.mk links one there: a
shared object.  The module is then loaded as sys/kern/link_elf.c and
sys/arm64/arm64/elf_machdep.c do it, gigabytes from the kernel, and what
its code reaches is compared with where the kernel has it.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from kpb import (a64, build, diff, elf, extract, module,  # noqa: E402
                 patchmap)
from kpb import kernel  # noqa: E402
from kpb.kernel import KernelImage  # noqa: E402

FIX = os.path.join(HERE, "fixtures")
CC = os.environ.get("CC", "clang")
LD = os.environ.get("LD", "ld.lld")
KFLAGS = ["--target=aarch64-unknown-freebsd15.0", "-O2", "-ffreestanding",
          "-fno-builtin", "-nostdinc", "-fno-pic", "-mgeneral-regs-only",
          "-ffixed-x18", "-mbranch-protection=standard",
          "-mno-outline-atomics", "-fno-omit-frame-pointer",
          "-mno-omit-leaf-frame-pointer", "-fno-asynchronous-unwind-tables",
          "-fno-common", "-fno-stack-protector", "-Wall",
          "-Wno-unused-function"]
MFLAGS = [f for f in KFLAGS if f != "-fno-pic"] + ["-fPIC"]
SPLIT = ["-ffunction-sections", "-fdata-sections"]
KERNBASE = 0xFFFF000000000000
MODBASE = 0xFFFF0000C3200000
LINKER_FILE = 0xFFFF00010B1C4A80        # of a module, in the kernel's heap

# Data of each size, of the file and of the kernel, read and written.
REFS = """
int printf(const char *, ...);
extern int shared_word;
int shared_word = 5;
static volatile unsigned char ref_byte[3] = { 1, 2, 3 };
static volatile unsigned short ref_half[5] = { 1 };
static volatile unsigned long ref_long[600] = { 7 };
static int (*volatile ref_hook)(const char *, ...) = printf;
int other_file(void);
__attribute__((weak)) int not_there(void);

static __attribute__((noinline)) int
ref_static(int x) { return (x ^ 0x55); }

int
ref_all(int x)
{
	ref_byte[2] += x;
	ref_half[3] += x;
	ref_long[520] += x;
	shared_word += x;
	ref_hook = printf;
	if (not_there)
		x += not_there();
	printf("text %%d\\n", x);
	return (ref_static(x) + other_file() %s);
}

int (*ref_taken(void))(int) { return (%s); }
void ref_start(void) { ref_all(1); ref_taken(); }
"""
# A probe as <sys/sdt.h> has it: the probe, the site, where its code is.
PROBE = """
int sdt_other = 1, sdt_demo_probe = 7;
int demo_sink(int);
int demo_sink(int x) { return (x); }
#define DEMO_PROBE() do {						\\
	__asm__ goto("0: nop\\n"						\\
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
OTHER = """
static int ref_static(int x) { return (x + 1); }
int (*volatile keep)(int) = ref_static;
int other_file(void) { return (3); }
"""


def sh(argv, cwd=None):
    p = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, universal_newlines=True)
    if p.returncode != 0:
        raise AssertionError("failed: %s\n%s" % (" ".join(argv), p.stdout))
    return p.stdout


def can_build():
    if not shutil.which(CC) or not shutil.which(LD):
        return False
    p = subprocess.run([CC, KFLAGS[0], "-c", "-x", "c", "-", "-o",
                        os.devnull], input=b"int x;",
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return p.returncode == 0


class Loaded:
    """A patch module in memory, as the kernel's linker leaves it; with
    target, the module it changes (at address 0).  moved: where the kernel
    puts the variables of a set, {name of the set: address}."""

    def __init__(self, path, kimg, target=None, moved=None):
        self.elf = elf.ElfFile(path)
        self.sets = [(MODBASE + s.addr, s.size, moved[s.name])
                     for s in self.elf.sections if s.name in (moved or {})]
        self.mem = {}               # address -> 8-byte value written
        self.kimg = kimg
        self.target = target
        pm = module.PatchModule(path)
        self.relocs = pm.relocs
        for r in self.elf.dyn_relas():
            if r.type == a64.R_RELATIVE:
                value = MODBASE + r.addend
            else:
                if r.type not in (a64.R_ABS64, a64.R_GLOB_DAT,
                                  a64.R_JUMP_SLOT):
                    raise AssertionError("relocation type %d" % r.type)
                value = self.lookup(self.elf.dynsymbols[r.sym])
                if value is not None:
                    value = self.relocaddr(value) + r.addend
            if r.type == a64.R_RELATIVE:
                value = self.relocaddr(value)
            self.mem[MODBASE + r.offset] = value

    def relocaddr(self, addr):
        """elf_relocaddr() of link_elf.c."""
        for start, size, base in self.sets:
            if start <= addr < start + size:
                return addr - start + base
        return addr

    def lookup(self, sym):
        """elf_lookup() of link_elf.c; for a symbol of the patch's
        records, livepatch_link_lookup() of kernel/."""
        if sym.shndx == module.SHN_FREEBSD_KPATCH:
            rec = self.relocs[sym.value]
            image = self.kimg
            if rec["obj"] != "kernel":
                image = self.target
                assert rec["obj"] == image.name, rec
                if rec["sym"] == kernel.THIS_FILE:
                    return LINKER_FILE
            return image.matches(rec["sym"])[rec["sympos"]].value
        if sym.shndx != elf.SHN_UNDEF:
            return MODBASE + sym.value
        found = [s for s in self.kimg.matches(sym.name) if not s.local]
        if not found:
            if sym.bind != elf.STB_WEAK:
                raise AssertionError("no symbol %s" % sym.name)
            return 0
        return found[0].value

    def word(self, addr):
        return struct.unpack("<I", self.elf.read_vaddr(addr - MODBASE, 4))[0]

    def code(self, name):
        sym, = [s for s in self.elf.symbols if s.name == name]
        return MODBASE + sym.value, sym.size

    def plt(self, addr):
        """Where the entry of the linker's table at addr leads: adrp x16,
        ldr x17 from that page, add, br x17."""
        w = self.word(addr)
        if w == a64.BTI_C:
            addr += 4
            w = self.word(addr)
        assert w & 0x9F00001F == 0x90000010, hex(w)
        page = (addr & ~0xFFF) + adr_distance(w) * 4096
        w = self.word(addr + 4)
        assert w & 0xFFC003FF == 0xF9400211, hex(w)
        return self.mem[page + (w >> 10 & 0xFFF) * 8]

    def reached(self, name):
        """(data, calls): the addresses that the instructions of a
        function make out of an address of a page, and those that its
        branches lead to."""
        start, size = self.code(name)
        page, data, calls = {}, [], []
        for addr in range(start, start + size, 4):
            w = self.word(addr)
            if w & 0xFF000000 == 0x58000000:            # ldr x, literal
                at = addr + sign(w >> 5 & 0x7FFFF, 19) * 4
                value = self.mem[at]
                assert value % 4096 == 0 or any(
                    base <= value < base + size
                    for _start, size, base in self.sets), hex(value)
                page[w & 31] = value
                continue
            if w & 0x9F000000 == 0x90000000:            # adrp
                page[w & 31] = (addr & ~0xFFF) + adr_distance(w) * 4096
                continue
            rn = w >> 5 & 31
            if w & 0xFFC00000 == 0x91000000 and rn in page:
                data.append(page[rn] + (w >> 10 & 0xFFF))
            elif w & 0x3B000000 == 0x39000000 and rn in page:
                there = page[rn] + ((w >> 10 & 0xFFF) << (w >> 30))
                if there in self.mem:       # the linker's table
                    data.append(self.mem[there])
                else:
                    data.append(there)
            elif w & 0x7C000000 == 0x14000000:
                there = addr + sign(w & 0x3FFFFFF, 26) * 4
                if not start <= there < start + size:
                    calls.append(there)
        return data, calls


def sign(v, bits):
    return v - (1 << bits) if v >> bits - 1 else v


def adr_distance(w):
    return sign((w >> 5 & 0x7FFFF) << 2 | w >> 29 & 3, 21)


@unittest.skipUnless(can_build(), "needs clang for aarch64 and ld.lld")
class Arm64Test(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-arm64.")
        t = cls.tmp
        cls.sources = {}
        for d, f in (("kernel", "start.c"), ("kernel", "kern_aaa.c"),
                     ("orig", "kern_demo.c"), ("kernel", "kern_other.c"),
                     ("bad_orig", "kern_bad.c")):
            with open(os.path.join(FIX, d, f)) as fh:
                cls.sources[f] = fh.read()
        cls.sources["refs.c"] = REFS % ("", "ref_all")
        cls.sources["other.c"] = OTHER
        objs = []
        for f, text in cls.sources.items():
            objs.append(cls.compile("k", f, text, KFLAGS))
        cls.kernel = os.path.join(t, "kernel.full")
        sh([LD, "-o", cls.kernel, "--build-id=sha1", "-e", "_start",
            "--image-base=%#x" % KERNBASE, "-z", "norelro"] + objs)
        cls.kimg = KernelImage(cls.kernel)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def compile(cls, d, name, text, flags):
        d = os.path.join(cls.tmp, d)
        os.makedirs(d, exist_ok=True)
        src = os.path.join(d, name)
        with open(src, "w") as fh:
            fh.write(text)
        out = src[:-2] + ".o"
        sh([CC, "-c"] + flags + [src, "-o", out])
        return out

    def pair(self, d, name, new):
        """(diff, original and patched object) of a changed source."""
        o = diff.ObjInfo(self.compile(d + "_o", name, self.sources[name],
                                      KFLAGS + SPLIT))
        p = diff.ObjInfo(self.compile(d + "_p", name, new, KFLAGS + SPLIT))
        return diff.diff_objects(o, p), o, p

    def link(self, d, exs, obj_hooks=None, more=(), per_thread=False,
             stubs=False):
        """The module of extractions (and the objects more), linked as
        kmod.mk does it."""
        mo = self.compile(d, "kpb_meta.c", module.render_meta_c(
            "arm_demo", exs, self.kimg.build_id, obj_hooks=obj_hooks,
            per_thread=per_thread, stubs=stubs), MFLAGS)
        kld = os.path.join(self.tmp, d, "arm_demo.kld")
        ko = os.path.join(self.tmp, d, "arm_demo.ko")
        sh([LD, "-m", "aarch64elf", "--no-relax", "-z", "bti-report=error",
            "-r", "-o", kld, mo] + [ex.out_path for ex in exs] + list(more))
        # kmod_syms.awk makes everything local but what is exported.
        cut = [s.name for s in elf.ElfFile(kld).symbols
               if s.defined and not s.local and
               s.name not in (module.METADATA_SYMBOL, module.STUBS_SYMBOL)]
        objcopy = shutil.which("llvm-objcopy")
        if objcopy is None:
            self.skipTest("needs llvm-objcopy")
        sh([objcopy] + ["--localize-symbol=" + n for n in cut] + [kld])
        sh([LD, "-m", "aarch64elf", "-shared", "-z", "notext", "-z",
            "norelro", "--no-relax", "--build-id=sha1", "-z",
            "bti-report=error", "--hash-style=sysv", "-o", ko, kld])
        names = [r.local_name for r in module.reloc_order(exs)]
        for _i in range(2):             # the second time: no change
            self.assertEqual(module.finalize(ko, names), len(names))
        # What the boot loader of 14.5 and 15.1 wants to find
        # (stand/common/load_elf.c): a set of metadata, which is empty.
        ends = [s for s in elf.ElfFile(ko).dynsymbols
                if s.name in ("__start_set_modmetadata_set",
                              "__stop_set_modmetadata_set")]
        self.assertEqual([(s.type, s.defined) for s in ends],
                         [(elf.STT_NOTYPE, True)] * 2)
        self.assertEqual(ends[0].value, ends[1].value)
        self.assertNotEqual(ends[0].value, 0)
        return ko

    def build_patch(self, d, name, new):
        dd, _o, p = self.pair(d, name, new)
        self.assertEqual(dd.errors, [])
        ex = extract.extract(dd, p, self.kimg, 0,
                             os.path.join(self.tmp, d + "_tu0.o"))
        self.assertEqual(ex.errors, [])
        return dd, ex, self.link(d, [ex])

    def addr(self, name, srcfile=None):
        return self.kimg.find(name, srcfile, want_local=srcfile is not
                              None)[1].value

    # -- the instructions -----------------------------------------------------

    def test_instructions(self):
        self.assertEqual(a64.page_to_literal(0x90000008), 0x58000008)
        with self.assertRaises(a64.DecodeError):
            a64.page_to_literal(0x10000008)             # adr
        put = a64.put_lo12
        for insn, rtype, addr, want in (
                (0x91000108, a64.R_ADD_ABS_LO12_NC, 0x12345, 0x910D1508),
                (0x39400108, a64.R_LDST8_ABS_LO12_NC, 0x1FFF, 0x397FFD08),
                (0x79400108, a64.R_LDST16_ABS_LO12_NC, 0x1002, 0x79400508),
                (0xB9400108, a64.R_LDST32_ABS_LO12_NC, 0x1004, 0xB9400508),
                (0xF9000108, a64.R_LDST64_ABS_LO12_NC, 0x1FF8, 0xF907FD08),
                (0x3DC00100, a64.R_LDST128_ABS_LO12_NC, 0x20, 0x3DC00900)):
            self.assertEqual(put(insn, rtype, addr), want, hex(insn))
        for insn, rtype, addr in (
                (0xF9000108, a64.R_LDST32_ABS_LO12_NC, 0),  # another size
                (0x3DC00100, a64.R_LDST8_ABS_LO12_NC, 0),   # a q register
                (0xD5000000, a64.R_ADD_ABS_LO12_NC, 0),
                (0xF9000108, a64.R_LDST64_ABS_LO12_NC, 4)):  # not aligned
            with self.assertRaises(a64.DecodeError):
                put(insn, rtype, addr)
        with self.assertRaises(a64.DecodeError):
            a64.decode(b"123456")

    # -- the kernel ---------------------------------------------------------

    def test_kernel_rules(self):
        self.assertIsNone(self.kimg.live_patch_side)
        self.assertEqual(self.kimg.sides, ("livepatch",))
        stats = self.kimg.function_stats("livepatch")
        self.assertEqual(stats["patchable"], stats["functions"])
        self.assertEqual(
            (stats["per_thread"], stats["entry_single"]),
            (sum(self.kimg.per_thread_problem(s) is None
                 for s in self.kimg.functions()),) * 2)
        self.assertGreater(stats["per_thread"], stats["functions"] // 2)
        sym = self.kimg.find("demo_handler")[1]
        self.assertTrue(a64.landing_pad(self.kimg.code(sym)))
        self.assertEqual(self.kimg.check_patchable(sym), [])
        # The branch goes after the landing pad.
        size, sym.size = sym.size, 4
        try:
            self.assertEqual(self.kimg.problems(sym)[0][0], "small")
        finally:
            sym.size = size
        # Not a function that branches back to what is replaced, nor one
        # the switch itself calls.
        code = struct.pack("<3I", a64.BTI_C, 0xF9400000, 0xB5FFFFE0)
        self.assertEqual(kernel.problems_arm64(sym, code), [
            ("entry", "branches back to its entry")])
        name, sym.name = sym.name, "pmap_klookup"
        try:
            self.assertEqual([c for c, _ in self.kimg.problems(sym)],
                             ["protected"])
        finally:
            sym.name = name

    def test_branches(self):
        def at(word, off=8):
            return a64.branch_target(bytes(off) + struct.pack("<I", word),
                                     off)
        for word, want in (
                (0x14000001, 12), (0x17FFFFFE, 0),      # b
                (0x54000041, 16), (0x54FFFFC0, 0),      # b.cond
                (0x34000020, 12), (0xB5FFFFE3, 4),      # cbz, cbnz
                (0x36000020, 12), (0xB7FFFFE1, 4),      # tbz, tbnz
                (0x94000001, None), (0xD503201F, None),     # bl, nop
                (0xD61F0200, None), (0xD65F03C0, None)):    # br, ret
            self.assertEqual(at(word), want, hex(word))

    def test_functions_of_an_object_are_the_kernel_s(self):
        for name in ("kern_demo.c", "refs.c"):
            obj = self.compile("again", name, self.sources[name], KFLAGS)
            self.assertEqual(build.other_functions(obj, self.kimg), [])
        obj = self.compile("again2", "refs.c", REFS % ("+ 1", "ref_all"),
                           KFLAGS)
        self.assertEqual(build.other_functions(obj, self.kimg), ["ref_all"])

    # -- the comparison -----------------------------------------------------

    def test_diff(self):
        with open(os.path.join(FIX, "patched", "kern_demo.c")) as fh:
            d, o, _p = self.pair("diff", "kern_demo.c", fh.read())
        self.assertEqual(sorted(d.changed), ["demo_handler", "demo_helper"])
        self.assertEqual(d.new_funcs, ["demo_validate"])
        self.assertEqual(d.errors, [])
        self.assertFalse(diff.diff_objects(o, o).has_changes)

    def test_only_line_numbers(self):
        # A lock's line in a function the patch does not touch is in the
        # same instruction as before, with another value; the same change
        # of a value that no call takes is a change.
        old = ("struct mtx;\nvoid lockfn(struct mtx *, const char *, int);\n"
               "int work(int);\nextern struct mtx m;\n\nint\nedited(int x)\n"
               "{\n\treturn (work(x));\n}\n\nint\nlocked(int n)\n{\n"
               "\tint i, r;\n\n\tr = 0;\n\tfor (i = 0; i < n; i++) {\n"
               "\t\tlockfn(&m, __FILE__, __LINE__); r += work(i);\n"
               "\t\tlockfn(&m, __FILE__, __LINE__);\n\t}\n\treturn (r);\n"
               "}\n\nstruct args {\n\tvoid *vp;\n\tint flags;\n"
               "\tconst char *file;\n\tint line;\n};\n"
               "struct ops { int (*lock)(struct args *); };\n"
               "int\nthrough(struct ops *o, void *vp)\n{\n"
               "\tstruct args a;\n\n\ta.vp = vp;\n\ta.flags = 1;\n"
               "\ta.file = __FILE__;\n\ta.line = __LINE__;\n"
               "\treturn (o->lock(&a) + 1);\n}\n\n"
               "int\nconstant(void)\n{\n\treturn (__LINE__);\n}\n")
        new = old.replace("{\n\treturn (work(x));",
                          "{\n\tx = x * 3;\n\treturn (work(x));")
        self.sources["l.c"] = old
        flags = KFLAGS + SPLIT + ["-ffile-prefix-map=%s=x" % os.path.join(
            self.tmp, "lines_p"), "-ffile-prefix-map=%s=x" % os.path.join(
                self.tmp, "lines_o")]
        o = diff.ObjInfo(self.compile("lines_o", "l.c", old, flags))
        p = diff.ObjInfo(self.compile("lines_p", "l.c", new, flags))
        d = diff.diff_objects(o, p, patchmap.LineContext(old, new))
        self.assertEqual(sorted(d.line_only), ["locked", "through"])
        self.assertEqual(sorted(d.changed), ["constant", "edited"])
        d = diff.diff_objects(o, p)
        self.assertEqual(sorted(d.changed),
                         ["constant", "edited", "locked", "through"])

    # -- the module ---------------------------------------------------------

    def test_module(self):
        with open(os.path.join(FIX, "patched", "kern_demo.c")) as fh:
            _d, ex, ko = self.build_patch("mod", "kern_demo.c", fh.read())
        pm = module.PatchModule(ko)
        self.assertEqual(pm.build_id, self.kimg.build_id)
        self.assertEqual([st["name"] for st in pm.sets], ["arm_demo"])
        self.assertEqual(
            sorted((f["old_sym"], f["new_sym"])
                   for f in pm.sets[0]["funcs"]),
            [("demo_handler", "__kpb_new_0_demo_handler"),
             ("demo_helper", "__kpb_new_0_demo_helper")])
        self.assertEqual(pm.marked, {
            r.local_name: i for i, r in enumerate(ex.relocs)})
        build.check_module(ko, "arm_demo", [ex], self.kimg)
        lo = Loaded(ko, self.kimg)
        data, calls = lo.reached("__kpb_new_0_demo_helper")
        self.assertEqual(data, [self.addr("demo_counter", "kern_demo.c")])
        self.assertEqual(calls, [])
        data, calls = lo.reached("__kpb_new_0_demo_handler")
        counter = self.addr("demo_counter", "kern_demo.c")
        names = self.addr("demo_names", "kern_demo.c")
        self.assertEqual({counter, names} - set(data), set())
        self.assertIn(lo.code("demo_validate")[0], calls)
        self.assertIn(lo.code("__kpb_new_0_demo_helper")[0], calls)
        self.assertIn(self.addr("demo_log", "kern_demo.c"),
                      [lo.plt(c) for c in calls
                       if c not in (lo.code("demo_validate")[0],
                                    lo.code("__kpb_new_0_demo_helper")[0])])

    def test_per_thread(self):
        # Room for the stubs, where the kernel finds it and may write code.
        with open(os.path.join(FIX, "patched", "kern_demo.c")) as fh:
            _d, ex, _ko = self.build_patch("pt", "kern_demo.c", fh.read())
        # The one makes a frame first, the other the address of a page.
        self.assertEqual({f.name: f.per_thread_problem for f in ex.funcs},
                         {"demo_helper": None, "demo_handler": None})
        ko = self.link("pt2", [ex], per_thread=True)
        build.check_module(ko, "arm_demo", [ex], self.kimg, True)
        lo = Loaded(ko, self.kimg)
        at, size = lo.code(module.STUBS_SYMBOL)
        self.assertEqual(size, 2 * (module.STUB_SIZE +
                                    2 * module.VENEER_SIZE_ARM64))
        self.assertEqual({lo.word(a) for a in range(at, at + size, 4)},
                         {0xD4200000})
        self.assertIn(module.STUBS_SYMBOL,
                      [s.name for s in lo.elf.dynsymbols if s.defined])
        # Why a function is not switched so.
        for code, why in (
                ((a64.BTI_C, 0xA9BF7BFD), "ends with the instruction"),
                ((0xD5384100, 0xD65F03C0), "cannot run elsewhere"),
                ((a64.BTI_C, 0xB4008020, 0xD65F03C0), "cannot run elsew")):
            self.assertIn(why, a64.per_thread_problem(
                struct.pack("<%dI" % len(code), *code)))

    def test_a_function_without_a_way_out(self):
        def endless(*words):
            return a64.endless(struct.pack("<%dI" % len(words), *words))

        # bti c; stp x29, x30, [sp, #-16]!; bl; b back to the bl.
        loop = (a64.BTI_C, 0xA9BF7BFD, 0x94000100, 0x17FFFFFF)
        self.assertTrue(endless(*loop))
        # cbnz w0 back to the bl, then a call that does not return.
        self.assertTrue(endless(*loop[:3], 0x35FFFFE0, 0x94000100))
        self.assertFalse(endless(*loop[:3], 0xD4200000))        # no loop
        for word, what in (
                (0xD65F03C0, "ret"), (0xD65F0BFF, "retaa"),
                (0xD65F0FFF, "retab"), (0xD69F03E0, "eret"),
                (0xD69F0BFF, "eretaa"), (0xD61F0200, "br x16"),
                (0xD71F0A11, "braa x16, x17"),
                (0x14000100, "b to another function"),
                (0x54000800, "b.eq to another function"),
                (0x17FFFF00, "b before the start")):
            self.assertFalse(endless(*loop, word), what)
        for word, what in ((0xD63F0200, "blr x16"),
                           (0xD73F0A11, "blraa x16, x17"),
                           (0xD503201F, "nop"), (0xD5033FDF, "isb"),
                           (0xD4000001, "svc")):
            self.assertTrue(endless(*loop, word), what)
        self.assertFalse(endless())

    def test_references(self):
        _d, ex, ko = self.build_patch("refs", "refs.c",
                                      REFS % ("+ 1", "ref_all"))
        self.assertEqual([f.name for f in ex.funcs], ["ref_all"])
        lo = Loaded(ko, self.kimg)
        data, calls = lo.reached("__kpb_new_0_ref_all")
        want = {self.addr("ref_byte", "refs.c") + 2,
                self.addr("ref_half", "refs.c") + 6,
                self.addr("ref_long", "refs.c") + 520 * 8,
                self.addr("shared_word"), self.addr("ref_hook", "refs.c"),
                self.addr("printf"), 0}
        self.assertEqual(want - set(data), set(),
                         [hex(x) for x in data])
        # What is left is the string of the patch.
        strings = [x for x in set(data) - want]
        self.assertTrue(all(MODBASE <= x < MODBASE + (1 << 20)
                            for x in strings), [hex(x) for x in strings])
        got = {lo.plt(c) for c in calls}
        self.assertEqual(got, {0, self.addr("printf"),
                               self.addr("ref_static", "refs.c"),
                               self.addr("other_file")})

    def test_address_of_a_changed_function(self):
        # The new code that hands out the address of a changed function
        # gives the original's, as on amd64.
        new = (REFS % ("+ 1", "ref_all")).replace(
            "void ref_start(void) { ref_all(1);",
            "void ref_start(void) { ref_all(2);").replace(
            "return (ref_all); }", "shared_word++; return (ref_all); }")
        _d, _ex, ko = self.build_patch("taken", "refs.c", new)
        lo = Loaded(ko, self.kimg)
        data, _calls = lo.reached("__kpb_new_0_ref_taken")
        self.assertIn(self.addr("ref_all"), data)

    def test_refused(self):
        # Data that no symbol of the kernel stands for, by one address.
        new = (REFS % ("+ gone", "ref_all")).replace(
            "extern int shared_word;", "extern int shared_word, gone;")
        d, _o, p = self.pair("gone", "refs.c", new)
        ex = extract.extract(d, p, self.kimg, 0,
                             os.path.join(self.tmp, "gone.o"))
        self.assertTrue(any("'gone', which is not one symbol" in e
                            for e in ex.errors), ex.errors)
        # A relocation there is no rule for.
        d, _o, p = self.pair("odd", "refs.c", REFS % ("+ 1", "ref_all"))
        sym = p.funcs["ref_all"]
        p.relas_in(sym.shndx, sym.value, sym.value + sym.size)[0].type = 999
        ex = extract.extract(d, p, self.kimg, 0,
                             os.path.join(self.tmp, "odd.o"))
        self.assertTrue(any("unsupported relocation type 999" in e
                            for e in ex.errors), ex.errors)


@unittest.skipUnless(can_build() and shutil.which("llvm-objcopy"),
                     "needs clang for aarch64, ld.lld and llvm-objcopy")
class Arm64ModuleTest(unittest.TestCase):
    """A module as the target of a patch: a shared object on arm64."""

    UNITS = ("mod_main.c", "mod_util.c", "mod_third.c", "mod_probe.c")
    # All that the module does not export, as kmod_syms.awk leaves it.
    EXPORTED = "mod_entry"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-arm64mod.")
        cls.sources = {}
        for f in cls.UNITS[:3]:
            with open(os.path.join(FIX, "module", f)) as fh:
                cls.sources[f] = fh.read()
        cls.sources["mod_probe.c"] = PROBE % (1, "DEMO_PROBE();")
        cls.dir = os.path.join(cls.tmp, "mod")
        objs = [cls.compile("mod", f, cls.sources[f], MFLAGS)
                for f in cls.UNITS]
        cls.ko = cls.module(cls.dir, "demo.ko", objs)
        cls.kernel = os.path.join(cls.tmp, "kernel.full")
        obj = cls.compile("k", "start.c", "int printf(const char *, ...);\n"
                          "int printf(const char *f, ...) { return (*f); }\n"
                          "void _start(void) { printf(0); }\n", KFLAGS)
        sh([LD, "-o", cls.kernel, "--build-id=sha1", "-e", "_start",
            "--image-base=%#x" % KERNBASE, "-z", "norelro", obj])
        cls.kimg = KernelImage(cls.kernel)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def compile(cls, d, name, text, flags):
        return Arm64Test.compile.__func__(cls, d, name, text, flags)

    @classmethod
    def module(cls, d, name, objs):
        """objs linked as kmod.mk does it for arm64: name.full and name."""
        ko = os.path.join(d, name)
        kld = ko[:-3] + ".kld"
        sh([LD, "-m", "aarch64elf", "-r", "-o", kld] + objs)
        cut = [s.name for s in elf.ElfFile(kld).symbols if s.defined and
               not s.local and s.name != cls.EXPORTED]
        sh(["llvm-objcopy"] + ["--localize-symbol=" + n for n in cut] +
           [kld])
        sh([LD, "-m", "aarch64elf", "-shared", "-z", "notext", "-z",
            "norelro", "--hash-style=sysv", "-o", ko + ".full", kld])
        sh(["llvm-objcopy", "--strip-debug", ko + ".full", ko])
        return ko

    def copy(self, d, *names):
        d = os.path.join(self.tmp, d)
        os.makedirs(d)
        for n in names:
            shutil.copy(os.path.join(self.dir, n), d)
        return os.path.join(d, "demo.ko")

    def test_the_symbols_of_a_module(self):
        e = elf.ElfFile(self.ko)
        self.assertEqual(e.e_type, elf.ET_DYN)
        self.assertTrue([s for s in e.symbols if s.name.startswith("$x")])
        # With the unstripped module, and as a port leaves one: only the
        # objects are there, and the linker's own symbols come last.
        objs = [f[:-2] + ".o" for f in self.UNITS]
        for ko in (self.ko, self.copy("port", "demo.ko", *objs)):
            m = kernel.ModuleImage(ko)
            self.assertFalse([s for s in m._defined(m.elf)
                              if s.name[0] == "$"])
            for name in ("mod_helper", "mod_state"):
                pos, sym = m.find(name, "mod_main.c", want_local=True)
                self.assertEqual((pos, m.file_of(sym)), (0, "mod_main.c"))
                pos, sym = m.find(name, "mod_util.c", want_local=True)
                self.assertEqual((pos, m.file_of(sym)), (1, "mod_util.c"))
            self.assertEqual(m.find("mod_scale", want_local=False)[0], 1)
            self.assertEqual(m.find("mod_run", want_local=False)[0], 0)
            # The build is told by the code, too, which is the same file's
            # (tests/fuzz/test_fuzz_modid.py).
            self.assertEqual(m.func_id()[0], len(
                [s for s in e.symbols if s.type == elf.STT_FUNC and
                 s.defined]))
            self.assertEqual(m.func_id(),
                             kernel.ModuleImage(self.ko).func_id())
        self.assertIsNone(kernel.ModuleImage(
            self.copy("few", "demo.ko", *objs[1:]))._files)

    def test_a_module_of_the_other_kind(self):
        # A relocatable object is a module on amd64, not here.
        with self.assertRaisesRegex(kernel.KernelError,
                                    r"not a kernel module \(a shared "):
            kernel.ModuleImage(os.path.join(self.dir, "mod_main.o"))
        with self.assertRaisesRegex(kernel.KernelError, "not a kernel mod"):
            kernel.ModuleImage(self.kernel)

    def test_which_functions_can_be_patched(self):
        m = kernel.ModuleImage(self.ko)
        _pos, sym = m.find("mod_run", want_local=False)
        code = m.code(sym)
        self.assertEqual(len(code), sym.size)
        self.assertEqual(a64.word(code, 0), a64.PACIASP)
        # paciasp, what undoes it, a load, a branch, the address.
        self.assertEqual(a64.entry_len(code, far=True), 24)
        self.assertEqual(m.check_patchable(sym), [])
        self.assertIsNone(a64.per_thread_problem(code))
        self.assertIsNone(m.per_thread_problem(sym))
        self.assertFalse(m.endless(sym))
        need = "%d" % 24
        text = kernel.problems_arm64(types.SimpleNamespace(
            name="f", size=20, type=elf.STT_FUNC), code[:20], far=True)
        self.assertEqual([c for c, _t in text], ["small"])
        self.assertIn(need, text[0][1])
        # The kernel's functions need one instruction.
        self.assertEqual(kernel.problems_arm64(types.SimpleNamespace(
            name="f", size=20, type=elf.STT_FUNC), code[:20]), [])
        # What the switch calls is the kernel's: a name is not enough.
        own = types.SimpleNamespace(name=kernel.SWITCH_PATH_ARM64[0],
                                    size=len(code), type=elf.STT_FUNC)
        self.assertEqual(kernel.problems_arm64(own, code, far=True), [])
        self.assertNotEqual(kernel.problems_arm64(own, code), [])

    def extract(self, name, new, m, tag, others=None):
        old = diff.ObjInfo(self.compile(tag + "_o", name,
                                        self.sources[name], MFLAGS + SPLIT))
        pat = diff.ObjInfo(self.compile(tag + "_p", name, new,
                                        MFLAGS + SPLIT))
        td = diff.diff_objects(old, pat)
        self.assertEqual(td.errors, [])
        ex = extract.extract(td, pat, self.kimg, 0, os.path.join(
            self.tmp, tag + ".o"), target=m, others=others)
        self.assertEqual(ex.errors, [])
        return ex

    def test_a_patch_for_it(self):
        with open(os.path.join(FIX, "module_patched", "mod_main.c")) as fh:
            new = fh.read()
        m = kernel.ModuleImage(self.ko)
        ex = self.extract("mod_main.c", new, m, "main")
        ko = Arm64Test.link(self, "main", [ex])
        pm = module.PatchModule(ko)
        self.assertEqual(sorted((f["old_sym"], f["old_obj"], f["sympos"])
                                for f in pm.sets[0]["funcs"]),
                         [("mod_helper", "demo.ko", 0),
                          ("mod_run", "demo.ko", 0)])
        # What is static in its file, first of that name in the module,
        # and the globals of the objects, which the build made local.
        self.assertEqual(sorted((r["sym"], r["sympos"], r["obj"])
                                for r in pm.relocs),
                         [("mod_entry", 0, "demo.ko"),
                          ("mod_scale", 0, "demo.ko"),
                          ("mod_state", 0, "demo.ko"),
                          ("mod_util_sum", 0, "demo.ko")])
        there = Loaded(ko, self.kimg, m)
        state = m.find("mod_state", "mod_main.c", True)[1].value
        data, calls = there.reached("__kpb_new_0_mod_helper")
        self.assertEqual(data, [state])
        self.assertEqual([there.plt(c) for c in calls],
                         [m.find("mod_scale", "mod_main.c", True)[1].value])

    def test_room_for_veneers_without_the_option(self):
        # Every patch of a module has it, so that a later one can replace
        # it thread by thread; one of the kernel has only with the option.
        with open(os.path.join(FIX, "module_patched", "mod_main.c")) as fh:
            ex = self.extract("mod_main.c", fh.read(),
                              kernel.ModuleImage(self.ko), "room")
        d = os.path.join(self.tmp, "room")
        os.makedirs(d, exist_ok=True)
        with mock.patch.object(KernelImage, "live_patch_side", "livepatch"):
            build.write_module_sources(d, "arm_demo", [ex], self.kimg, {},
                                       None, "/usr/src", "/obj", None, ())
        with open(os.path.join(d, "Makefile")) as fh:
            self.assertRegex(fh.read(), r"(?m)^EXPORT_SYMS=.*\b%s$" %
                             module.STUBS_SYMBOL)
        with open(os.path.join(d, "kpb_meta.c")) as fh:
            self.assertIn(".pushsection .text.livepatch_stubs", fh.read())
        ko = Arm64Test.link(self, "room", [ex], stubs=True)
        build.check_module(ko, "arm_demo", [ex], self.kimg)
        pm = module.PatchModule(ko)
        self.assertEqual(pm.sets[0]["flags"], 0)
        self.assertEqual(pm.stubs, {
            "size": 2 * module.stub_room(elf.EM_AARCH64), "exec": True})
        with self.assertRaisesRegex(build.BuildError, "no room for stubs$"):
            build.check_module(Arm64Test.link(self, "room0", [ex]),
                               "arm_demo", [ex], self.kimg)
        self.assertFalse(module.brings_stubs([ex], elf.EM_X86_64, False))
        for f in ex.funcs:
            f.obj = module.KERNEL
        self.assertFalse(module.brings_stubs([ex], elf.EM_AARCH64, False))
        self.assertTrue(module.brings_stubs([ex], elf.EM_AARCH64, True))

    def test_data_of_the_module_and_of_another(self):
        # A page and an offset in it: where the data are says whether
        # both fit the instructions, also when the data are global in
        # the module, or another module's.
        d = os.path.join(self.tmp, "base")
        base = self.module(d, "base.ko", [self.compile(
            "base", "base.c", "int base_state = 5;\n"
            "int base_get(int x) { return x + base_state; }\n", MFLAGS)])
        text = ("int base_get(int);\nextern int base_state, user_state;\n"
                "int __attribute__((noinline)) mod_entry(int x)\n"
                "{ return %s; }\n")
        self.sources["user.c"] = text % "base_get(x)"
        user = kernel.ModuleImage(self.module(d, "user.ko", [
            self.compile("base", "user.c", self.sources["user.c"], MFLAGS),
            self.compile("base", "data.c", "int user_state = 7;\n",
                         MFLAGS)]))
        ex = self.extract("user.c", text % "base_get(x) + base_state + "
                          "user_state", user, "user",
                          kernel.OtherModules([d]))
        self.assertEqual(ex.warnings, [])
        self.assertEqual(
            sorted((r.real_name, r.sympos, r.obj) for r in ex.relocs),
            [("base_get", 0, "base.ko"), ("base_state", 0, "base.ko"),
             ("user_state", 0, "user.ko")])
        pm = module.PatchModule(Arm64Test.link(self, "user", [ex]))
        self.assertEqual([o["name"] for o in pm.objs],
                         ["base.ko", "user.ko"])
        m = kernel.ModuleImage(base)
        self.assertEqual(pm.objs[0]["id"], m.func_id()[1])

    def test_probe_sites_of_its_own_probe(self):
        # The probe is told by the relocations of the linked module's set
        # of sites.
        m = kernel.ModuleImage(self.ko)
        self.assertTrue(m.has_probe_site("sdt_demo_probe"))
        self.assertFalse(m.has_probe_site("sdt_other"))
        ex = self.extract("mod_probe.c", PROBE % (2, "DEMO_PROBE();"), m,
                          "probe")
        self.assertEqual(ex.probe_sites, 1)
        new = elf.ElfFile(ex.out_path)
        self.addCleanup(new.close)
        names = [x.name for x in new.sections]
        sec = new.sections[names.index(extract.LIVEPATCH_SITES_SET)]
        self.assertEqual(len(bytes(sec.data)), diff.SDT_TRACEPOINT_SIZE)
        relas = sorted(new.relas_for(sec.index), key=lambda x: x.offset)
        self.assertEqual([(x.offset, x.type) for x in relas],
                         [(n, a64.R_ABS64) for n in (0, 8, 16)])
        # The kernel finds the set in the linked module by its ends.
        pm = module.PatchModule(Arm64Test.link(self, "probe", [ex]))
        ends = {s.name: s.value for s in pm.elf.dynsymbols if s.defined}
        there = pm.elf.section(extract.LIVEPATCH_SITES_SET)
        self.assertEqual([ends[e + there.name] - there.addr
                          for e in module.SET_ENDS],
                         [0, diff.SDT_TRACEPOINT_SIZE])
        self.assertEqual(module.set_problems(pm), [])
        there.name = "set_of_an_object"
        self.assertEqual(module.set_problems(pm), [
            "the kernel does not find the set 'set_of_an_object': no "
            "symbol '%sset_of_an_object'" % e for e in module.SET_ENDS])

    def test_names_that_mean_the_module(self):
        # Its linker file, which is nowhere yet, so the code needs the
        # whole address; the ends of its set are places in the module.
        text = ("extern char __this_linker_file;\n"
                "extern int *__attribute__((weak)) __start_set_own;\n"
                "extern int *__attribute__((weak)) __stop_set_own;\n"
                "static int one = 1;\nstatic int *const in_set[3]\n"
                "__attribute__((used, section(\"set_own\"))) = "
                "{ &one, &one, &one };\n"
                "int __attribute__((noinline)) own_count(int x)\n"
                "{ return &__stop_set_own - &__start_set_own + x; }\n"
                "void *mod_entry(int x)\n"
                "{ return own_count(x + %d) ? &__this_linker_file : 0; }\n")
        self.sources["own.c"] = text % 0
        m = kernel.ModuleImage(self.module(
            os.path.join(self.tmp, "own"), "own.ko",
            [self.compile("own", "own.c", text % 0, MFLAGS)]))
        with mock.patch.object(extract, "_HAS_FILES", "_start"):
            ex = self.extract("own.c", (text % 1).replace(
                "+ x;", "+ x + 2;"), m, "own")
        self.assertEqual(ex.warnings, [])
        self.assertEqual(
            sorted((r.real_name, r.sympos, r.obj) for r in ex.relocs),
            [(n, 0, "own.ko") for n in (
                "__start_set_own", "__stop_set_own", "__this_linker_file")])
        ends = [m.set_end(e + "set_own")[1].value for e in module.SET_ENDS]
        self.assertEqual(ends[0], m.elf.section("set_own").addr)
        self.assertEqual(ends[1] - ends[0], 24)
        there = Loaded(Arm64Test.link(self, "own", [ex]), self.kimg, m)
        fns = {f.name: f.new_name for f in ex.funcs}
        self.assertEqual(sorted(there.reached(fns["own_count"])[0]), ends)
        data, calls = there.reached(fns["mod_entry"])
        self.assertEqual((data, len(calls)), ([LINKER_FILE], 1))

if __name__ == "__main__":
    unittest.main()
