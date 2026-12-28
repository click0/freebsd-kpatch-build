"""test_data.py — static data that a patch changes (kpatch-build)

A small kernel and a module with tables of functions, tables of vnode
operations and plain variables, for amd64 and arm64.  The tests change
their first values and look at what the tool makes of that: the records of
build --change-data, the constants that come with the patch, and what it
refuses (kpb/data.py).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import contextlib
import io
import os
import shutil
import struct
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

sys.path.insert(0, os.path.join(HERE, "fuzz"))

import fuzzlib  # noqa: E402
import fuzzmod  # noqa: E402
import test_arm64 as ta  # noqa: E402
import test_pipeline as tp  # noqa: E402
from kpb import build, cli, data, diff, elf, module  # noqa: E402
from kpb.kernel import KernelImage, ModuleImage, OtherModules  # noqa: E402

HEAD = """
struct vop_vector {
	struct vop_vector *vop_default;
	int (*vop_bypass)(void *);
	int (*vop_a)(void *);
	int (*vop_b)(void *);
	int (*vop_c)(void *);
	char registered;
};
struct sysinit { void (*func)(void *); void *arg; };
void vfs_vector_op_register(void *);
#define VECTOR(v)							\\
	static struct sysinit vfs_vector_##v##_f_sys_init =		\\
	    { vfs_vector_op_register, &v };				\\
	static struct sysinit *const v##_ptr				\\
	    __attribute__((__section__("set_sysinit_set"), __used__)) =	\\
	    &vfs_vector_##v##_f_sys_init
extern struct vop_vector default_ops, base_ops, mod_ops;
int vop_none(void *), std_a(void *), std_b(void *), base_a(void *);
#define NOINL __attribute__((__noinline__))
"""

START = HEAD + """
int vop_none(void *v) { return (45); }
int std_a(void *v) { return (1); }
int std_b(void *v) { return (2); }
void vfs_vector_op_register(void *v) { ((struct vop_vector *)v)->registered = 1; }
void _start(void) { }
struct vop_vector default_ops = {
	.vop_bypass = vop_none,
	.vop_b = std_b,
};
VECTOR(default_ops);
"""

# base_ops is the one that the patches change; what follows it leaves
# operations out, or has its own, or its own bypass.
VFS = HEAD + """
int base_a(void *v) { return (3); }
static NOINL int base_b(void *v) { return (4); }
struct vop_vector base_ops = {
	.vop_default = &default_ops,
	.vop_a = base_a,
	.vop_b = base_b,
};
VECTOR(base_ops);
"""
USERS = HEAD + """
static int own_a(void *v) { return (5); }
static struct vop_vector sub_ops = { .vop_default = &base_ops };
VECTOR(sub_ops);
static struct vop_vector own_ops = {
	.vop_default = &base_ops, .vop_a = own_a, .vop_c = own_a };
VECTOR(own_ops);
static struct vop_vector shut_ops = {
	.vop_default = &base_ops, .vop_bypass = vop_none };
VECTOR(shut_ops);
static struct vop_vector other_ops = { .vop_default = &default_ops };
VECTOR(other_ops);
"""

TABLE = """
struct op { const char *name; int (*get)(int); int max; };
int plain(int), shared_get(int);
static __attribute__((__noinline__)) int twice(int v) { return (2 * v); }
int plain(int v) { return (v + 1); }
extern struct op table[];
struct op table[] = {
	{ "plain", plain, 10 },
	{ "twice", twice, 20 },
	{ "shared", shared_get, 30 },
};
int limit = 7;
int zero;
extern unsigned char bytes[];
unsigned char bytes[5] = { 1, 2, 3, 4, 5 };
static const char *const states[] = { "idle", "busy" };
struct method { const void *desc; int (*func)(int); };
extern const int dev_probe_desc, dev_attach_desc, dev_detach_desc;
const int dev_probe_desc = 1, dev_attach_desc = 2, dev_detach_desc = 3;
extern struct method methods[];
struct method methods[] = {
	{ &dev_probe_desc, plain }, { &dev_attach_desc, plain }, { 0, 0 } };
static const int sizes[] = { 1, 2, 3, 4, 5, 6, 7, 8 };
static int (*const calls[])(int) = { plain, twice };
static const int *const held = sizes;
extern const int *const *holder;
const int *const *holder = &held;
const char *state_name(int);
int size_of(int), size_twice(int), call(int, int), unrelated(int);
const char *state_name(int i) { return (states[i & 1]); }
int size_of(int i) { return (sizes[i & 7]); }
int call(int i, int v) { return (calls[i & 1](v)); }
int unrelated(int v) { return (v ^ limit ^ zero); }
"""
SHARED = "int shared_get(int);\nint shared_get(int v) { return (v - 1); }\n"
MODULE = HEAD + """
struct vop_vector mod_ops = { .vop_default = &base_ops };
VECTOR(mod_ops);
static struct vop_vector mod_sub = { .vop_default = &mod_ops };
VECTOR(mod_sub);
"""


class DataTest(unittest.TestCase):
    ARM64 = False

    @classmethod
    def setUpClass(cls):
        if not (ta.can_build() if cls.ARM64 else
                tp.have(tp.CC) and tp.have(tp.LD)):
            raise unittest.SkipTest("needs clang and ld.lld")
        if shutil.which("llvm-objcopy") is None:
            raise unittest.SkipTest("needs llvm-objcopy")
        cls.flags = ta.KFLAGS if cls.ARM64 else tp.KFLAGS
        cls.mflags = ta.MFLAGS if cls.ARM64 else tp.KFLAGS
        cls.tmp = tempfile.mkdtemp(prefix="kpb-data.")
        cls.sources = {"start.c": START, "kern_vfs.c": VFS,
                       "kern_users.c": USERS, "kern_table.c": TABLE,
                       "kern_shared.c": SHARED}
        objs = [cls.compile("k", f, t, cls.flags)
                for f, t in cls.sources.items()]
        cls.kernel = os.path.join(cls.tmp, "kernel.full")
        place = ["--image-base=%#x" % ta.KERNBASE] if cls.ARM64 else \
            ["-Ttext=0xffffffff80300000"]
        tp.sh([tp.LD, "-o", cls.kernel, "--build-id=sha1", "-e", "_start",
               "-z", "norelro"] + place + objs)
        cls.kimg = KernelImage(cls.kernel)
        cls.sources["mod_vfs.c"] = MODULE
        cls.sources["mod_table.c"] = TABLE
        cls.mods = os.path.join(cls.tmp, "modules")
        cls.fs = cls.link("fs.ko", "mod_vfs.c")
        cls.tab = cls.link("tab.ko", "mod_table.c")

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
        tp.sh([tp.CC, "-c"] + flags + [src, "-o", src[:-2] + ".o"])
        return src[:-2] + ".o"

    @classmethod
    def link(cls, name, src):
        """A module as the kernel's build makes one, of one file."""
        obj = cls.compile(os.path.join("modules", name[:-3]), src,
                          cls.sources[src], cls.mflags)
        d = os.path.dirname(obj)
        if cls.ARM64:
            return ta.Arm64ModuleTest.module.__func__(
                ta.Arm64ModuleTest, d, name, [obj])
        ko = os.path.join(d, name)
        tp.sh([tp.LD, "-r", "-o", ko + ".full", obj])
        tp.sh(["llvm-objcopy", "--strip-debug", ko + ".full", ko])
        return ko

    def analyze(self, name, new, chosen=(), target=None, kimg=None,
                others=True):
        """(diff, Extraction or None) of a changed source file."""
        d = "t%d" % len(os.listdir(self.tmp))
        flags = (self.mflags if target else self.flags) + tp.SPLIT
        o = self.compile(d + "_o", name, self.sources[name], flags)
        p = self.compile(d + "_p", name, new, flags)
        self.kmod = os.path.join(self.tmp, d + "_kmod")
        diffs, exs = build.analyze(
            [(name, o, p, target)], kimg or self.kimg, self.kmod,
            others=OtherModules([self.mods]) if others else None,
            chosen=chosen)
        return diffs[0], (exs or [None])[0]

    def finish(self, ex, **kw):
        """The patch module of an Extraction, linked and read back."""
        mo = self.compile(os.path.basename(self.kmod), "kpb_meta.c",
                          module.render_meta_c("demo", [ex],
                                               self.kimg.build_id, **kw),
                          self.mflags)
        ko = os.path.join(self.kmod, "demo.ko")
        kld = ko[:-3] + ".kld"
        tp.sh([tp.LD, "-r", "-o", kld if self.ARM64 else ko, mo, ex.out_path])
        if self.ARM64:
            tp.sh([tp.LD, "-m", "aarch64elf", "-shared", "-z", "notext", "-z",
                   "norelro", "--build-id=sha1", "--hash-style=sysv", "-o",
                   ko, kld])
        module.finalize(ko, [r.local_name for r in ex.relocs])
        build.check_module(ko, "demo", [ex], self.kimg)
        return module.PatchModule(ko)

    def value(self, ex, name, target=None):
        """What one of the values of the records holds: a number, or the
        name of the function or object that it points to."""
        obj = elf.ElfFile(ex.out_path)
        sym = [s for s in obj.symbols if s.name == name][0]
        sec = obj.sec(sym.shndx)
        image = target or self.kimg
        relas = [r for r in obj.relas_for(sym.shndx)
                 if sym.value <= r.offset < sym.value + sym.size]
        if not relas:
            return int.from_bytes(sec.data[sym.value:sym.value + sym.size],
                                  "little")
        self.assertEqual(len(relas), 1)
        to = obj.symbols[relas[0].sym]
        if to.defined:
            return "new " + (to.name or "?")
        real = {r.local_name: (r.real_name, r.sympos) for r in ex.relocs}
        rname, pos = real.get(to.name, (to.name, 0))
        if not image.matches(rname):
            return rname
        base = image.matches(rname)[pos]
        there = [s.name for s in image.elf.symbols if s.type in (
            elf.STT_FUNC, elf.STT_OBJECT) and
            s.value == base.value + relas[0].addend and
            (image.elf.e_type != elf.ET_REL or s.shndx == base.shndx)]
        return there[0]

    # -- tables of vnode operations -------------------------------------------

    NEW_A = ("static int new_a(void *v) { return (13); }\n"
             "struct vop_vector base_ops = {")

    def vfs(self, *subs):
        text = VFS
        for a, b in (("struct vop_vector base_ops = {", self.NEW_A),) + subs:
            self.assertEqual(text.count(a), 1, a)
            text = text.replace(a, b)
        return text

    def test_a_vnode_operation(self):
        new = self.vfs((".vop_a = base_a", ".vop_a = new_a"))
        d, ex = self.analyze("kern_vfs.c", new)
        self.assertEqual(len(d.errors), 1)
        self.assertIn(diff.DATA_CHANGED + ", unless the kernel shall write "
                      "the new values into it (--change-data base_ops)",
                      d.errors[0])
        self.assertIsNone(ex)
        d, ex = self.analyze("kern_vfs.c", new, ["base_ops"])
        self.assertEqual((d.errors, ex.errors, d.changed, d.new_funcs),
                         ([], [], [], ["new_a"]))
        self.assertTrue(d.data[0].vop)
        self.assertEqual([(p.off, p.size) for p in d.data[0].places],
                         [(16, 8)])
        # The tables of the kernel that leave it out, those of modules, and
        # the table that has it from one of these; not one with its own.
        self.assertEqual([(r.name, r.obj, r.off, r.size, r.heir_of)
                          for r in ex.data], [
            ("base_ops", "kernel", 16, 8, None),
            ("sub_ops", "kernel", 16, 8, "base_ops"),
            ("mod_ops", "fs.ko", 16, 8, "base_ops"),
            ("mod_sub", "fs.ko", 16, 8, "base_ops")])
        self.assertEqual([(self.value(ex, r.old_sym), self.value(
            ex, r.new_sym)) for r in ex.data], [
                ("base_a", "new new_a"), (0, 0), (0, 0), (0, 0)])
        pm = self.finish(ex)
        self.assertEqual(pm.sets[0]["funcs"], [])
        self.assertEqual({r["flags"] for r in pm.data}, {3})
        self.assertEqual([o["name"] for o in pm.objs], ["fs.ko"])
        # No warning that the address of new_a() gets out: that is meant.
        self.assertEqual(ex.warnings, [])

    def test_an_operation_that_was_left_out(self):
        d, ex = self.analyze("kern_vfs.c", self.vfs(
            (".vop_b = base_b,", ".vop_b = base_b, .vop_c = new_a,")),
            ["base_ops"])
        self.assertEqual((d.errors, ex.errors), ([], []))
        self.assertEqual([(r.name, r.off) for r in ex.data], [
            ("base_ops", 32), ("sub_ops", 32), ("mod_ops", 32),
            ("mod_sub", 32)])
        self.assertEqual(self.value(ex, ex.data[0].old_sym), 0)
        # And one that the patch takes away.
        d, ex = self.analyze("kern_vfs.c", self.vfs(
            (".vop_b = base_b,", ""), ("static NOINL int base_b", "int base_b"),
            ("{ return (13); }", "{ return (base_b(v)); }")), ["base_ops"])
        self.assertEqual((d.errors, ex.errors), ([], []))
        self.assertEqual([self.value(ex, n) for n in (
            ex.data[0].old_sym, ex.data[0].new_sym)], ["base_b", 0])

    def test_a_table_with_a_bypass_of_its_own(self):
        # What it leaves out is its vop_bypass, not what default_ops has.
        d, ex = self.analyze("kern_users.c", USERS.replace(
            ".vop_bypass = vop_none }", ".vop_bypass = vop_none, "
            ".vop_c = own_a }"), ["shut_ops"])
        self.assertEqual((d.errors, ex.errors), ([], []))
        pm = self.finish(ex)
        self.assertEqual([(r["sym"], r["off"], r["flags"]) for r in pm.data],
                         [("shut_ops", 32, 7)])

    def test_methods_of_a_driver(self):
        # Another function in an entry: kobj(9) keeps the entry's address.
        d, ex = self.analyze("kern_table.c", TABLE.replace(
            "&dev_attach_desc, plain", "&dev_attach_desc, twice"),
            ["methods"])
        self.assertEqual((d.errors, ex.errors, ex.warnings), ([], [], []))
        self.assertEqual([(r.name, r.off) for r in ex.data],
                         [("methods", 24)])
        # An entry for another method: a class may remember it had none.
        d, ex = self.analyze("kern_table.c", TABLE.replace(
            "&dev_attach_desc, plain", "&dev_detach_desc, plain"),
            ["methods"])
        self.assertEqual((d.errors, ex.errors), ([], []))
        self.assertEqual([w.split(":")[0] for w in ex.warnings], [
            "'methods' gets an entry for the method dev_detach"])
        self.finish(ex)

    def test_two_operations(self):
        d, ex = self.analyze("kern_vfs.c", self.vfs(
            (".vop_a = base_a,\n\t.vop_b = base_b",
             ".vop_a = new_a,\n\t.vop_b = new_a")), ["base_ops"])
        self.assertEqual((d.errors, ex.errors), ([], []))
        # Each is a record of its own; own_ops takes the second only.
        self.assertEqual([(r.name, r.off) for r in ex.data], [
            ("base_ops", 16), ("base_ops", 24), ("sub_ops", 16),
            ("sub_ops", 24), ("own_ops", 24), ("mod_ops", 16),
            ("mod_ops", 24), ("mod_sub", 16), ("mod_sub", 24)])
        self.finish(ex)

    def test_more_than_operations(self):
        for subs in (((".vop_default = &default_ops,", ""),),
                     ((".vop_a = base_a", ".vop_bypass = new_a"),)):
            d, ex = self.analyze("kern_vfs.c", self.vfs(*subs), ["base_ops"])
            self.assertIsNone(ex)
            self.assertIn("nor does --change-data: it is a table of vnode "
                          "operations, and the patch changes more of it than "
                          "operations", d.errors[0])

    def test_a_table_of_a_module(self):
        target = ModuleImage(self.fs)
        new = MODULE.replace(
            "struct vop_vector mod_ops = {",
            "static int new_a(void *v) { return (13); }\n"
            "struct vop_vector mod_ops = { .vop_a = new_a,")
        d, ex = self.analyze("mod_vfs.c", new, ["mod_ops"], target)
        self.assertEqual((d.errors, ex.errors), ([], []))
        self.assertEqual([(r.name, r.obj, r.off, r.heir_of)
                          for r in ex.data], [
            ("mod_ops", "fs.ko", 16, None),
            ("mod_sub", "fs.ko", 16, "mod_ops")])
        self.finish(ex)

    # -- other data ------------------------------------------------------------

    def test_a_table_of_functions(self):
        new = TABLE.replace('{ "twice", twice, 20 }', '{ "twice", plain, 21 }')
        for name, target in (("kern_table.c", None),
                             ("mod_table.c", ModuleImage(self.tab))):
            d, ex = self.analyze(name, new + "int more(int);\n"
                                 "int more(int v) { return (v); }\n",
                                 ["table"], target)
            self.assertEqual((d.errors, ex.errors), ([], []))
            # The function and the number behind it, in one record.
            self.assertEqual([(r.name, r.off, r.size, r.vop)
                              for r in ex.data], [("table", 32, 16, False)])
            pm = self.finish(ex)
            self.assertEqual([(r["sym"], r["off"], r["size"], r["flags"])
                              for r in pm.data], [("table", 32, 16, 1)])

    def test_pointers_before_and_after(self):
        target = ModuleImage(self.tab)
        for name, where in (("kern_table.c", None), ("mod_table.c", target)):
            for old, new, a, b in (
                    ("twice", "plain", "twice", "plain"),
                    # What another file has, before and after.
                    ("shared_get", "plain", "shared_get", "plain"),
                    ("twice", "shared_get", "twice", "shared_get")):
                d, ex = self.analyze(name, TABLE.replace(
                    '", %s,' % old, '", %s,' % new), ["table"], where)
                self.assertEqual((d.errors, ex.errors), ([], []))
                self.assertEqual([self.value(ex, n, where) for n in (
                    ex.data[0].old_sym, ex.data[0].new_sym)], [a, b])

    def test_a_changed_function_in_a_table(self):
        # The kernel's function leads to the new code itself.
        d, ex = self.analyze("kern_table.c", TABLE.replace(
            "return (v + 1)", "return (v + 9)").replace(
            '", twice,', '", plain,'), ["table"])
        self.assertEqual((d.errors, ex.errors), ([], []))
        self.assertEqual(d.changed, ["plain"])
        self.assertEqual(self.value(ex, ex.data[0].new_sym), "plain")
        # An unchanged entry with it is no change of the table.
        d, ex = self.analyze("kern_table.c", TABLE.replace(
            "return (v + 1)", "return (v + 9)"))
        self.assertEqual((d.errors, d.data), ([], []))

    def test_names_in_a_table(self):
        new = TABLE.replace('{ "twice"', '{ "doubled"')
        d, ex = self.analyze("kern_table.c", new, ["table"])
        self.assertEqual((d.errors, ex.errors), ([], []))
        obj = elf.ElfFile(ex.out_path)
        sym = [s for s in obj.symbols if s.name == ex.data[0].old_sym][0]
        rel = [r for r in obj.relas_for(sym.shndx)
               if r.offset == sym.value][0]
        self.assertEqual(obj.symbols[rel.sym].name, "table")
        at = self.kimg.matches("table")[0].value + rel.addend
        sec = self.kimg.elf.section_at(at)
        self.assertEqual(elf.cstring_at(sec.data, at - sec.addr), b"twice")
        self.finish(ex)
        # Where a string of an amd64 module will be nothing says.
        d, ex = self.analyze("mod_table.c", new, ["table"],
                             ModuleImage(self.tab))
        self.assertEqual(d.errors, [])
        if self.ARM64:
            self.assertEqual(ex.errors, [])
        else:
            self.assertEqual(ex.errors, [
                "the static data 'table' cannot be changed: the pointer at "
                "24 leads to something without a name in tab.ko"])

    def test_variables(self):
        for a, b, name, old, new in (
                ("limit = 7", "limit = 70000", "limit", 7, 70000),
                ("int zero;", "int zero = 5;", "zero", 0, 5),
                ("limit = 7", "limit", "limit", 7, 0),
                ("{ 1, 2, 3, 4, 5 }", "{ 1, 2, 9, 4, 5 }", "bytes",
                 None, None)):
            d, ex = self.analyze("kern_table.c", TABLE.replace(a, b), [name])
            self.assertEqual((d.errors, ex.errors), ([], []), b)
            self.assertEqual(len(ex.data), 1)
            r = ex.data[0]
            if old is not None:
                self.assertEqual((r.off, r.size), (0, 4))
                self.assertEqual((self.value(ex, r.old_sym),
                                  self.value(ex, r.new_sym)), (old, new))
            self.finish(ex)

    def test_what_the_kernel_has(self):
        # The image was not built from these sources.
        sym = self.kimg.matches("limit")[0]
        sec = self.kimg.elf.sec(sym.shndx)
        with open(self.kernel, "rb") as fh:
            raw = bytearray(fh.read())
        raw[sec.offset + sym.value - sec.addr] ^= 0x10
        other = os.path.join(self.tmp, "kernel.other")
        with open(other, "wb") as fh:
            fh.write(raw)
        d, ex = self.analyze("kern_table.c", TABLE.replace(
            "limit = 7", "limit = 8"), ["limit"], kimg=KernelImage(other))
        self.assertEqual(ex.errors, [
            "the static data 'limit' cannot be changed: at 0 it has not what "
            "the original sources put there"])

    def test_another_size(self):
        for more, says in ((', { "x", 0, 0 },\n};', "from 72 to 96"),):
            d, ex = self.analyze("kern_table.c", TABLE.replace(
                "shared_get, 30 },\n};", "shared_get, 30 }" + more),
                ["table"])
            self.assertIn("nor does --change-data: its size changes " + says,
                          d.errors[0])
            self.assertIsNone(ex)

    # -- constants -------------------------------------------------------------

    def test_a_constant_comes_along(self):
        for a, b, name, reader in (
                ('{ "idle", "busy" }', '{ "idle", "at work" }', "states",
                 "state_name"),
                ('{ "idle", "busy" }', '{ "idle", "busy", "gone" }',
                 "states", "state_name")):
            d, ex = self.analyze("kern_table.c", TABLE.replace(a, b))
            self.assertEqual((d.errors, ex.errors, ex.data), ([], [], []))
            self.assertEqual(d.changed, [reader])
            self.assertEqual(d.constants, {name: [reader]})
            obj = elf.ElfFile(ex.out_path)
            self.assertTrue([s for s in obj.symbols
                             if s.name == name and s.defined])
            self.finish(ex)
            said = io.StringIO()
            build.print_report([d], [ex], said)
            self.assertIn("constant %s (the patch brings the new one, for "
                          "%s)" % (name, reader), said.getvalue())
            self.assertNotIn("new data", said.getvalue())

    def test_a_constant_that_stays(self):
        # One that other data leads to, and a table of functions.
        for a, b in (("{ 1, 2, 3,", "{ 1, 2, 4,"),
                     ("{ plain, twice }", "{ twice, plain }")):
            d, ex = self.analyze("kern_table.c", TABLE.replace(a, b))
            self.assertIsNone(ex)
            self.assertIn("(--change-data ", d.errors[0])
        d, ex = self.analyze("kern_table.c", TABLE.replace(a, b), ["calls"])
        self.assertEqual((d.errors, ex.errors), ([], []))
        self.assertEqual([(r.name, r.off, r.size) for r in ex.data],
                         [("calls", 0, 16)])

    # -- the rest --------------------------------------------------------------

    def test_data_read_once(self):
        self.sources["once.c"] = VFS + (
            "static struct sysinit once = { 0, &base_ops };\nstatic struct "
            "sysinit *const once_ptr __attribute__((__section__("
            "\"set_sysinit_set\"), __used__)) = &once;\n")
        self.addCleanup(self.sources.pop, "once.c")
        d, ex = self.analyze("once.c", self.sources["once.c"].replace(
            "{ 0, &base_ops }", "{ 0, &default_ops }"), ["once"])
        self.assertIn("it is read once, when the kernel starts", d.errors[0])

    def test_data_with_copies(self):
        # DPCPU_DEFINE(), VNET_DEFINE(): the object has the first values.
        for sec, said in (("set_pcpu", "every CPU has its own copy"),
                          ("set_vnet", "every network stack has its own")):
            src = VFS + ('int entry_a __attribute__((__section__("%s"), '
                         "__used__)) = 5;\n" % sec)
            self.sources["copies.c"] = src
            self.addCleanup(self.sources.pop, "copies.c", None)
            d, _ex = self.analyze("copies.c", src.replace("= 5", "= 6"),
                                  ["entry_a"])
            self.assertIn("nor does --change-data: " + said, d.errors[0])

    def test_names_that_change_nothing(self):
        d, _ex = self.analyze("kern_table.c", TABLE.replace(
            "limit = 7", "limit = 8"), ["limit", "zero"])
        build.check_chosen([d], ["limit"])
        with self.assertRaisesRegex(
                build.BuildError, r"--change-data zero: the patch does not "
                r"change .* \(it does that of limit\)"):
            build.check_chosen([d], ["limit", "zero"])

    def test_which_kernels(self):
        with self.assertRaisesRegex(build.BuildError,
                                    "no live-patching code"):
            build.check_data(self.kimg, None)
        with mock.patch.object(KernelImage, "live_patch_side", "kpatch"), \
                self.assertRaisesRegex(build.BuildError, "the upstream code"):
            build.check_data(self.kimg, None)
        with mock.patch.object(KernelImage, "live_patch_side", "livepatch"):
            with self.assertRaisesRegex(build.BuildError, "older version"):
                build.check_data(self.kimg, None)
            with self.assertRaisesRegex(build.BuildError, "--buildpatch"):
                build.check_data(self.kimg, "auto")
            with mock.patch.object(build, "_HAS_DATA", "_start"):
                build.check_data(self.kimg, None)
                _d, ex = self.analyze("kern_table.c", TABLE.replace(
                    "limit = 7", "limit = 8"), ["limit"])
                with self.assertRaisesRegex(build.BuildError,
                                            "changes data and no function"):
                    build.check_data(self.kimg, None, True, [ex])
        # The name is that of the function in kernel/.
        with open(os.path.join(os.path.dirname(HERE), "kernel", "sys", "kern",
                               "kern_livepatch.c")) as fh:
            self.assertIn("\nstatic int __noinline\n%s(" % build._HAS_DATA,
                          fh.read())

    def test_damaged_records(self):
        # What tests/fuzz/fuzz.vm gives the kernel; here the tool reads it.
        _d, ex = self.analyze("mod_table.c", TABLE.replace(
            '", twice,', '", plain,').replace("limit = 7", "limit = 8"),
            ["table", "limit"], ModuleImage(self.tab))
        pm = self.finish(ex)
        self.assertEqual([r["sym"] for r in pm.data], ["limit", "table"])
        out = os.path.join(self.kmod, "mutants")
        lines = fuzzmod.write_mutants(pm.path, out, max(fuzzlib.N // 2, 100),
                                      fuzzlib.SEED)
        self.assertTrue([x for x in lines if ".kpatch.data+" in x])
        read = 0
        for line in lines:
            try:
                module.PatchModule(os.path.join(out, line.split()[0]))
                read += 1
            except (elf.ElfError, module.ModuleError):
                pass
        self.assertGreater(read, 0)
        self.assertLess(read, len(lines))

    def test_command_line(self):
        d = os.path.join(self.tmp, "cli")
        flags = self.flags + tp.SPLIT
        o = self.compile("cli_o", "kern_table.c", TABLE, flags)
        p = self.compile("cli_p", "kern_table.c", TABLE.replace(
            "limit = 7", "limit = 8"), flags)
        pair = "kern_table.c:%s:%s" % (o, p)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["diff", pair]), 1)
            self.assertEqual(cli.main(["diff", "--change-data", "limit",
                                       pair]), 0)
        self.assertIn("data     limit (static data; the kernel writes 1 "
                      "place(s)", out.getvalue())
        with mock.patch.object(KernelImage, "live_patch_side", "livepatch"), \
                mock.patch.object(build, "_HAS_DATA", "_start"), \
                contextlib.redirect_stdout(out):
            self.assertEqual(cli.main([
                "extract", "--kernel", self.kernel, "-o", d, "-n", "demo",
                "--change-data", "limit", pair]), 0)
        with open(os.path.join(d, "Makefile")) as fh:
            self.assertIn("kpatch_info livepatch_data", fh.read())


class DataArm64Test(DataTest):
    ARM64 = True


class LayoutTest(unittest.TestCase):

    def test_bad_lists(self):
        size, f = module.LAYOUT["data"]
        self.assertEqual(size, struct.calcsize("<3Q2i4Q"))
        self.assertEqual(max(f.values()) + 8, size)
        self.assertEqual(data.VOP_FIRST, 16)


if __name__ == "__main__":
    unittest.main()
