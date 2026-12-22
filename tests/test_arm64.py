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
Version: 0.3.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import difflib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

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
    """A patch module in memory, as the kernel's linker leaves it."""

    def __init__(self, path, kimg):
        self.elf = elf.ElfFile(path)
        self.mem = {}               # address -> 8-byte value written
        self.kimg = kimg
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
                    value += r.addend
            self.mem[MODBASE + r.offset] = value

    def lookup(self, sym):
        """elf_lookup() of link_elf.c; for a symbol of the patch's
        records, livepatch_link_lookup() of kernel/."""
        if sym.shndx == module.SHN_FREEBSD_KPATCH:
            rec = self.relocs[sym.value]
            return self.kimg.matches(rec["sym"])[rec["sympos"]].value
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
                assert value % 4096 == 0, hex(value)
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

    def link(self, d, exs):
        """The module of extractions, linked as kmod.mk does it."""
        mo = self.compile(d, "kpb_meta.c", module.render_meta_c(
            "arm_demo", exs, self.kimg.build_id), MFLAGS)
        kld = os.path.join(self.tmp, d, "arm_demo.kld")
        ko = os.path.join(self.tmp, d, "arm_demo.ko")
        sh([LD, "-m", "aarch64elf", "--no-relax", "-z", "bti-report=error",
            "-r", "-o", kld, mo] + [ex.out_path for ex in exs])
        # kmod_syms.awk makes everything local but what is exported.
        cut = [s.name for s in elf.ElfFile(kld).symbols
               if s.defined and not s.local and
               s.name != module.METADATA_SYMBOL]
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
        self.assertEqual(stats["per_thread"], 0)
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
               "}\n\nint\nconstant(void)\n{\n\treturn (__LINE__);\n}\n")
        new = old.replace("{\n\treturn (work(x));",
                          "{\n\tx = x * 3;\n\treturn (work(x));")
        linemap, = patchmap.parse("".join(difflib.unified_diff(
            old.splitlines(True), new.splitlines(True), "a/l.c",
            "b/l.c"))).values()
        self.sources["l.c"] = old
        flags = KFLAGS + SPLIT + ["-ffile-prefix-map=%s=x" % os.path.join(
            self.tmp, "lines_p"), "-ffile-prefix-map=%s=x" % os.path.join(
                self.tmp, "lines_o")]
        o = diff.ObjInfo(self.compile("lines_o", "l.c", old, flags))
        p = diff.ObjInfo(self.compile("lines_p", "l.c", new, flags))
        d = diff.diff_objects(o, p, patchmap.LineContext(linemap, old))
        self.assertEqual(d.line_only, ["locked"])
        self.assertEqual(sorted(d.changed), ["constant", "edited"])
        d = diff.diff_objects(o, p)
        self.assertEqual(sorted(d.changed), ["constant", "edited", "locked"])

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


if __name__ == "__main__":
    unittest.main()
