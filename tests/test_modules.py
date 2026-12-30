"""test_modules.py — patches for kernel modules: the tool's side (kpatch-build)

A module of the test tree (tests/fixtures/module) is built the way the
kernel's make builds one: objects in a directory of their own under
'modules' of the kernel build directory, linked into demo.ko.full, most
global symbols made local, demo.ko without the file symbols.  The tests
read it as the target of a patch (kernel.ModuleImage), find the commands
of its objects (build.discover_modules) and run the whole build.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import argparse
import contextlib
import difflib
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import test_bmeta as tb  # noqa: E402
import test_pipeline as tp  # noqa: E402
from kpb import build, cli, diff, elf, extract, kernel, module  # noqa: E402
from kpb.kernel import (KernelError, KernelImage, ModuleImage,  # noqa: E402
                        OtherModules)

FIX = os.path.join(HERE, "fixtures")
FAKEMAKE = "%s %s" % (sys.executable,
                       os.path.join(HERE, "stubs", "fakemake.py"))
OBJCOPY = shutil.which("llvm-objcopy") or shutil.which("objcopy")
UNITS = ("mod_main.c", "mod_util.c", "mod_third.c")
# Everything global but mod_entry: what kmod_syms.awk makes of a module
# that exports one symbol.
LOCALIZED = ("mod_run", "mod_scale", "mod_util_sum", "mod_third")
NEEDS = (tp.have(tp.CC) and tp.have(tp.LD) and OBJCOPY is not None and
         tp.have("make") and tp.have("patch"))


def module_tree(t):
    """tp.fake_tree(t) with a module: sources in sys/dev/demo, built by
    'make modules-all' of the kernel build directory as the kernel's
    make does it (a make of its own in sys/modules, objects under
    MAKEOBJDIRPREFIX).  Returns (kernel build directory, module, source
    file of the module, patch for it)."""
    _src, objdir, _patch, _before = tp.fake_tree(t)
    sysdir = os.path.join(t, "src", "sys")
    dev = os.path.join(sysdir, "dev", "demo")
    mdir = os.path.join(sysdir, "modules", "demo")
    os.makedirs(dev)
    os.makedirs(mdir)
    for f in UNITS:
        shutil.copy(os.path.join(FIX, "module", f), dev)
    prefix = os.path.join(objdir, "modules")
    mobj = prefix + mdir
    os.makedirs(mobj)
    objs = " ".join(f[:-2] + ".o" for f in UNITS)
    # bsd.subdir.mk: name the directory, run make there; both also when
    # make only prints ('+').
    with open(os.path.join(sysdir, "modules", "Makefile"), "w") as fh:
        fh.write("all:\n"
                 "\t+@echo \"===> demo (all)\"\n"
                 "\t+@$(MAKE) --no-print-directory "
                 "-C $(MAKEOBJDIRPREFIX)$(CURDIR)/demo "
                 "-f $(CURDIR)/demo/Makefile all\n")
    mk = ["S=\t%s" % sysdir,
          "CC=\t%s" % tp.CC,
          "CFLAGS=\t%s" % " ".join(tp.KFLAGS),
          "",
          "all: demo.ko",
          "demo.ko: %s" % objs,
          "\t%s -r -o demo.ko.full %s" % (tp.LD, objs),
          "\t%s %s demo.ko.full" % (OBJCOPY, " ".join(
              "-L " + n for n in LOCALIZED)),
          "\t%s --strip-debug demo.ko.full demo.ko" % OBJCOPY]
    for f in UNITS:
        mk += ["", "%s.o: $(S)/dev/demo/%s" % (f[:-2], f),
               "\t$(CC) -c $(CFLAGS) -Werror $(S)/dev/demo/%s" % f]
    with open(os.path.join(mdir, "Makefile"), "w") as fh:
        fh.write("\n".join(mk) + "\n")
    with open(os.path.join(objdir, "Makefile"), "a") as fh:
        fh.write("\nmodules-all:\n"
                 "\tcd $(S)/modules; MAKEOBJDIRPREFIX=%s KMODDIR=/boot/kernel "
                 "MODULES_OVERRIDE=\"demo\" make  all\n" % prefix)
    tp.sh(["sh", "-c", tp.sh(["make", "-n", "modules-all"], cwd=objdir)],
          cwd=objdir)

    src = os.path.join(dev, "mod_main.c")
    with open(src) as fh:
        before = fh.read()
    with open(os.path.join(FIX, "module_patched", "mod_main.c")) as fh:
        after = fh.read()
    patch = os.path.join(t, "fix-module.patch")
    with open(patch, "w") as fh:
        fh.writelines(difflib.unified_diff(
            before.splitlines(True), after.splitlines(True),
            "a/sys/dev/demo/mod_main.c", "b/sys/dev/demo/mod_main.c"))
    return objdir, os.path.join(mobj, "demo.ko"), src, patch


def main(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


# The test kernel has nothing of kernel/, which sums up a module's data.
SUMS = mock.patch.object(kernel, "_HAS_SUM", "_start")


def setUpModule():
    SUMS.start()


def tearDownModule():
    SUMS.stop()


class ModuleCase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-mod.")
        cls.tree = os.path.join(cls.tmp, "tree")
        cls.objdir, cls.ko, cls.src, cls.patch = module_tree(cls.tree)
        cls.moddir = os.path.dirname(cls.ko)
        cls.srcdir = os.path.join(cls.tree, "src")
        cls.kernel = os.path.join(cls.objdir, "kernel.full")
        cls.count = 0

    @classmethod
    def tearDownClass(cls):
        if not os.environ.get("KPB_KEEP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def work(self):
        type(self).count += 1
        return os.path.join(self.tmp, "w%d" % self.count)


@unittest.skipUnless(NEEDS, "needs clang, ld.lld, objcopy, make, patch")
class ModuleImageTest(ModuleCase):
    """The module as the kernel side sees it."""

    def test_is_built_like_a_module(self):
        e = elf.ElfFile(self.ko)
        self.assertEqual(e.e_type, elf.ET_REL)
        self.assertFalse([s for s in e.symbols if s.type == elf.STT_FILE])
        self.assertEqual([s.name for s in e.symbols
                          if s.name and not s.local and s.defined],
                         ["mod_entry"])
        full = elf.ElfFile(self.ko + ".full")
        self.assertEqual(len([s for s in full.symbols
                              if s.type == elf.STT_FILE]), 3)

    def test_sympos_counts_the_defined_symbols(self):
        m = ModuleImage(self.ko)
        self.assertEqual(m.name, "demo.ko")
        # Static symbols: by their file, which demo.ko.full tells.
        for name in ("mod_helper", "mod_state"):
            pos, sym = m.find(name, "mod_main.c", want_local=True)
            self.assertEqual((pos, m.file_of(sym)), (0, "mod_main.c"))
            pos, sym = m.find(name, "mod_util.c", want_local=True)
            self.assertEqual((pos, m.file_of(sym)), (1, "mod_util.c"))
        self.assertEqual(len(m.matches("mod_helper")), 2)
        # The module does not define what it only calls.
        self.assertEqual(m.matches("printf"), [])
        with self.assertRaisesRegex(KernelError, "'printf' not found"):
            m.find("printf", want_local=False)

    def test_globals_the_build_made_local(self):
        m = ModuleImage(self.ko)
        # mod_scale: static in mod_main.c, global in mod_util.c.  Both
        # are local symbols of the module; the one that was global is
        # the last.
        self.assertEqual([s.local for s in m.matches("mod_scale")],
                         [True, True])
        self.assertEqual(m.find("mod_scale", "mod_main.c", True)[0], 0)
        self.assertEqual(m.find("mod_scale", want_local=False)[0], 1)
        # Only the static one has a file; the other one stands after
        # the symbols of the last file and is not from it.
        self.assertEqual([m.file_of(s) for s in m.matches("mod_scale")],
                         ["mod_main.c", None])
        self.assertIsNone(m.file_of(m.matches("mod_run")[0]))
        # It is not a static symbol of any file.
        for f in ("mod_util.c", "mod_third.c"):
            with self.assertRaisesRegex(KernelError, r"file %s, static\) "
                                        "not found" % f):
                m.find("mod_scale", f, want_local=True)
        self.assertEqual(m.find("mod_run", want_local=False)[0], 0)
        with self.assertRaisesRegex(KernelError, "static"):
            m.find("mod_run", "mod_main.c", want_local=True)
        pos, sym = m.find("mod_entry", want_local=False)
        self.assertEqual((pos, sym.local), (0, False))
        # A static symbol is not a global one.
        with self.assertRaisesRegex(KernelError, r"\(file -, global\)"):
            m.find("mod_helper", want_local=False)

    def test_identity(self):
        # What it is made of: tests/fuzz/test_fuzz_modid.py, which has
        # the kernel's code for it.
        n, crc = ModuleImage(self.ko).func_id()
        self.assertEqual(n, 8)
        self.assertEqual(n, len([s for s in elf.ElfFile(self.ko).symbols
                                 if s.type == elf.STT_FUNC and s.defined]))
        with open(os.path.join(FIX, "module", "mod_util.c")) as fh:
            util = fh.read()
        self.assertEqual(util.count("x * 10"), 1)
        with open(os.path.join(FIX, "module_patched", "mod_main.c")) as fh:
            grown = fh.read()

        def rebuild(name, text):
            d = self.work()
            os.makedirs(d)
            objs = []
            for f in UNITS:
                src = os.path.join(FIX, "module", f)
                if f == name:
                    src = os.path.join(d, f)
                    with open(src, "w") as fh:
                        fh.write(text)
                objs.append(os.path.join(d, f[:-2] + ".o"))
                tp.sh([tp.CC, "-c"] + tp.KFLAGS + [src, "-o", objs[-1]])
            ko = os.path.join(d, "demo.ko")
            tp.sh([tp.LD, "-r", "-o", ko] + objs)
            tp.sh([OBJCOPY] + ["-L" + x for x in LOCALIZED] + [ko])
            return ModuleImage(ko).func_id()

        # The same source, built in another directory.
        self.assertEqual(rebuild("mod_util.c", util), (n, crc))
        # One function grew; one has another constant, and its old size;
        # a variable starts with another value.
        self.assertEqual(util.count("mod_state = 40;"), 1)
        other = [rebuild("mod_main.c", grown),
                 rebuild("mod_util.c", util.replace("x * 10", "x * 12")),
                 rebuild("mod_util.c", util.replace("mod_state = 40;",
                                                    "mod_state = 41;"))]
        self.assertEqual([o[0] for o in other], [n, n, n])
        self.assertEqual(len({crc} | {o[1] for o in other}), 4)

    def test_patchable(self):
        m = ModuleImage(self.ko)
        _pos, sym = m.find("mod_helper", "mod_main.c", True)
        self.assertEqual(m.check_patchable(sym), [])
        _pos, data = m.find("mod_state", "mod_main.c", True)
        self.assertRegex(m.check_patchable(data)[0], "not a function")
        small = types.SimpleNamespace(type=elf.STT_FUNC, size=4,
                                      name="livepatch_x")
        self.assertEqual([c for c, _m in m.problems(small)],
                         ["small", "protected"])

    def copy(self, *names):
        d = self.work()
        os.makedirs(d)
        for n in names:
            shutil.copy(os.path.join(self.moddir, n), d)
        return os.path.join(d, "demo.ko")

    def test_without_the_unstripped_module(self):
        # As a port leaves a module: no demo.ko.full, no file symbols.
        # The objects next to it tell the files: their local symbols
        # are runs of the module's.
        objs = [f[:-2] + ".o" for f in UNITS]
        m = ModuleImage(self.copy("demo.ko", *objs))
        full = ModuleImage(self.ko)
        self.assertTrue(full._files)
        self.assertEqual(m._files, {i: f for i, f in full._files.items()
                                    if f and not full._was_global(
                                        full.elf.symbols[i])})
        for name in ("mod_helper", "mod_state"):
            pos, sym = m.find(name, "mod_main.c", want_local=True)
            self.assertEqual((pos, m.file_of(sym)), (0, "mod_main.c"))
            pos, sym = m.find(name, "mod_util.c", want_local=True)
            self.assertEqual((pos, m.file_of(sym)), (1, "mod_util.c"))
        self.assertEqual([m.file_of(s) for s in m.matches("mod_scale")],
                         ["mod_main.c", None])
        self.assertEqual(m.find("mod_util_sum", want_local=False)[0], 0)
        # An object of something else in the directory changes nothing.
        ko = self.copy("demo.ko", *objs)
        shutil.copy(os.path.join(self.objdir, "kern_demo.o"),
                    os.path.dirname(ko))
        self.assertEqual(ModuleImage(ko)._files, m._files)

    def test_objects_that_do_not_tell(self):
        # One object is missing: the others no longer fit, and a static
        # symbol must be the only one of its name.
        m = ModuleImage(self.copy("demo.ko", "mod_main.o", "mod_third.o"))
        self.assertIsNone(m._files)
        self.assertIsNone(m.file_of(m.matches("mod_helper")[0]))
        with self.assertRaisesRegex(
                KernelError, "'mod_helper' is ambiguous .*2 static symbols; "
                r"neither demo\.ko\.full nor the objects next to the "
                "module tell their files"):
            m.find("mod_helper", "mod_main.c", True)
        # Two objects with the same static symbols (a file compiled
        # twice): either could be first, and only what both ways agree
        # on is known.
        d = self.work()
        os.makedirs(d)
        srcs = []
        for n, body in (("a.c", "static int same;\nint a(void) "
                         "{ return same++; }\n"),
                        ("b.c", "static int same;\nint b(void) "
                         "{ return same++; }\n"),
                        ("c.c", "static int other;\nint c(void) "
                         "{ return other++; }\n")):
            with open(os.path.join(d, n), "w") as fh:
                fh.write(body)
            tp.sh([tp.CC, "-c"] + tp.KFLAGS + [n], cwd=d)
            srcs.append(n[:-2] + ".o")
        ko = os.path.join(d, "twins.ko")
        tp.sh([tp.LD, "-r", "-o", ko] + srcs, cwd=d)
        tp.sh([OBJCOPY, "--strip-debug", ko])
        m = ModuleImage(ko)
        self.assertEqual([m.file_of(s) for s in m.matches("same")],
                         [None, None])
        self.assertEqual(m.file_of(m.matches("other")[0]), "c.c")
        self.assertEqual(m.find("other", "c.c", True)[0], 0)
        with self.assertRaisesRegex(KernelError, "'same' is ambiguous"):
            m.find("same", "a.c", True)

    def test_without_objects(self):
        m = ModuleImage(self.copy("demo.ko", "demo.ko.full"))
        with self.assertRaisesRegex(KernelError, "no objects of .*demo.ko "
                                    "next to it"):
            m.find("mod_helper", "mod_main.c", True)
        # Objects of something else do not count.
        ko = self.copy("demo.ko", "demo.ko.full")
        shutil.copy(os.path.join(self.objdir, "kern_demo.o"),
                    os.path.dirname(ko))
        with open(os.path.join(os.path.dirname(ko), "junk.o"), "w") as fh:
            fh.write("not an object\n")
        with self.assertRaisesRegex(KernelError, "no objects of"):
            ModuleImage(ko).find("mod_run", want_local=False)

    def test_refuses_what_is_not_the_module(self):
        with self.assertRaisesRegex(KernelError, "not a kernel module"):
            ModuleImage(self.kernel)
        ko = self.copy("demo.ko")
        # The unstripped file of another build.
        tp.sh([tp.LD, "-r", "-o", ko + ".full",
               os.path.join(self.moddir, "mod_util.o")])
        with self.assertRaisesRegex(KernelError, r"demo\.ko\.full does not "
                                    "have the symbols of .*rebuild"):
            ModuleImage(ko)

    def probe_patch(self, sites):
        """The Extraction of a patch for a module of one file with a DTrace
        SDT probe of its own, sdt_demo_probe, and the image of the module.
        demo_first() and demo_second() of the patched source have a site
        of it; without sites the build of the module has none."""
        d = self.work()
        text = tp.SDT_SRC.replace(
            "extern int sdt_demo_probe;",
            "int sdt_other = 1, sdt_demo_probe = 7;")
        for tag, n in (("orig", 1), ("patched", 2)):
            os.makedirs(os.path.join(d, tag))
            src = text % (n, "DEMO_PROBE();")
            if n == 1 and not sites:
                src = src.replace("{ DEMO_PROBE();", "{")
            with open(os.path.join(d, tag, "probe.c"), "w") as fh:
                fh.write(src)
            tp.sh([tp.CC, "-c"] + tp.KFLAGS + tp.SPLIT + ["probe.c"],
                  cwd=os.path.join(d, tag))
        shutil.copy(os.path.join(d, "orig", "probe.o"), d)
        ko = os.path.join(d, "probe.ko")
        tp.sh([tp.LD, "-r", "-o", ko, "probe.o"], cwd=d)
        tp.sh([OBJCOPY, "--strip-debug", "-L", "sdt_demo_probe", ko])
        m = ModuleImage(ko)
        self.assertTrue(m.find("sdt_demo_probe", want_local=False)[1].local)
        pi = diff.ObjInfo(os.path.join(d, "patched", "probe.o"))
        td = diff.diff_objects(
            diff.ObjInfo(os.path.join(d, "orig", "probe.o")), pi)
        self.assertEqual((td.changed, td.errors),
                         (["demo_first"] + ([] if sites else ["demo_second"]),
                          []))
        ex = extract.extract(td, pi, KernelImage(self.kernel), 0,
                             os.path.join(d, "patch.o"), target=m)
        self.assertEqual(ex.errors, [])
        return ex, m

    def test_probe_sites_of_the_module_s_own_probe(self):
        # The record goes into the set that kernel/ reads, not into
        # sdt's, and names the probe like any variable of the module.
        ex, m = self.probe_patch(True)
        self.assertTrue(m.has_probe_site("sdt_demo_probe"))
        self.assertFalse(m.has_probe_site("sdt_other"))
        self.assertEqual(ex.probe_sites, 1)
        self.assertNotIn("DTrace", "\n".join(ex.warnings))
        new = elf.ElfFile(ex.out_path)
        self.addCleanup(new.close)
        names = [s.name for s in new.sections]
        self.assertNotIn(diff.SDT_TRACEPOINT_SET, names)
        self.assertEqual(names.count(extract.LIVEPATCH_SITES_SET), 1)
        sec = new.sections[names.index(extract.LIVEPATCH_SITES_SET)]
        self.assertEqual(bytes(sec.data), bytes(diff.SDT_TRACEPOINT_SIZE))
        self.assertTrue(sec.flags & elf.SHF_WRITE)
        relas = sorted(new.relas_for(sec.index), key=lambda r: r.offset)
        self.assertEqual([(r.offset, r.type) for r in relas],
                         [(0, elf.R_X86_64_64), (8, elf.R_X86_64_64),
                          (16, elf.R_X86_64_64)])
        syms = [new.symbols[r.sym] for r in relas]
        self.assertEqual([s.name for s in syms[1:]],
                         ["__kpb_new_0_demo_first"] * 2)
        self.assertEqual((syms[0].shndx, relas[0].addend),
                         (elf.SHN_UNDEF, 0))
        self.assertEqual([(r.local_name, r.obj, r.sympos) for r in ex.relocs
                          if r.real_name == "sdt_demo_probe"],
                         [(syms[0].name, "probe.ko", 0)])
        # The kernel side has the same name for the set.
        with open(os.path.join(os.path.dirname(HERE), "kernel", "sys", "sys",
                               "livepatch.h")) as fh:
            self.assertIn('#define\tLIVEPATCH_SITES_SET\t"%s"\n' %
                          extract.LIVEPATCH_SITES_SET[len("set_"):],
                          fh.read())

    def test_probe_without_a_site_in_the_module(self):
        # sdt writes nothing in the module's code when it enables the
        # probe, and kernel/ would not know.
        ex, m = self.probe_patch(False)
        self.assertFalse(m.has_probe_site("sdt_demo_probe"))
        self.assertEqual(ex.probe_sites, 0)
        for fn in ("demo_first", "demo_second"):
            self.assertIn(
                "1 DTrace SDT probe site(s) in '%s' left out of the patch "
                "(the module that defines the probe 'sdt_demo_probe' has no "
                "site of it): no probe fires there in the patched code" % fn,
                ex.warnings)
        new = elf.ElfFile(ex.out_path)
        self.addCleanup(new.close)
        self.assertNotIn(extract.LIVEPATCH_SITES_SET,
                         [s.name for s in new.sections])


@unittest.skipUnless(NEEDS, "needs clang, ld.lld, objcopy, make, patch")
class ModuleBuildTest(ModuleCase):
    """'kpatch-build build' with a patch for a module."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = mock.patch.dict(os.environ, {
            "KPB_TEST_CFLAGS": " ".join(
                tp.KFLAGS + ["-I", os.path.join(HERE, "stubs")])})
        cls.env.start()
        # Only kernel/ patches modules; the test kernel has no kernel
        # side at all.
        cls.side = mock.patch.object(KernelImage, "live_patch_side",
                                     new_callable=mock.PropertyMock,
                                     return_value="livepatch")
        cls.side.start()

    @classmethod
    def tearDownClass(cls):
        cls.side.stop()
        cls.env.stop()
        super().tearDownClass()

    def tree_state(self):
        state = {}
        for d in (os.path.dirname(self.src), self.moddir, self.objdir,
                  os.path.join(self.srcdir, "sys", "kern")):
            for name in sorted(os.listdir(d)):
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    with open(p, "rb") as fh:
                        state[p] = (os.stat(p).st_mtime_ns, fh.read())
        return state

    def build(self, **kw):
        w = self.work()
        a = dict(srcdir=self.srcdir, objdir=self.objdir,
                 workdir=os.path.join(w, "work"), patches=[self.patch],
                 strip=1, jobs=2, name="fix_module", make_target=None,
                 make=FAKEMAKE, skip_compiler_check=False,
                 check_running=False, no_module=False, hooks=None,
                 buildpatch=None, output_dir=os.path.join(w, "out"),
                 keep_line_only=False, pre_patch=None, post_patch=None,
                 pre_unpatch=None, post_unpatch=None, only=None)
        a.update(kw)
        before = self.tree_state()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                return build.build(argparse.Namespace(**a)), err.getvalue()
            finally:
                # Sources, objects and the module are as they were.
                self.assertEqual(self.tree_state(), before)

    def report(self, ko):
        w = os.path.dirname(os.path.dirname(ko))
        with open(os.path.join(w, "work", "report.json")) as fh:
            return json.load(fh)

    def test_discover_modules(self):
        env = dict(os.environ)
        self.assertEqual(build.discover_modules(self.objdir, env), {})
        st = os.stat(self.src)
        os.utime(self.src)
        try:
            cmds = build.discover_modules(self.objdir, env)
        finally:
            os.utime(self.src, ns=(st.st_atime_ns, st.st_mtime_ns))
        key = os.path.relpath(os.path.join(self.moddir, "mod_main.o"),
                              self.objdir)
        self.assertEqual(list(cmds), [key])
        c = cmds[key]
        self.assertEqual((c.src, c.cwd, c.module, c.target),
                         (self.src, self.moddir, self.ko, "demo.ko"))
        # A kernel built without modules is not asked about them.
        with mock.patch.object(build, "run") as run:
            self.assertEqual(build.discover_modules(self.tmp, env), {})
            run.assert_not_called()

    def test_build(self):
        ko, log = self.build()
        m = ModuleImage(self.ko)
        ident = m.func_id()
        self.assertIn("module %s: 8 function(s), id %08x" %
                      (self.ko, ident[1]), log)
        self.assertIn("note:   demo.ko is patched while it is loaded, and "
                      "each time it is loaded", log)
        rep = self.report(ko)
        self.assertEqual(rep["modules"], [{
            "name": "demo.ko", "functions": 8, "id": "%08x" % ident[1]}])
        self.assertEqual(
            sorted((f["name"], f["sympos"], f["object"])
                   for f in rep["patched_functions"]),
            [("mod_helper", 0, "demo.ko"), ("mod_run", 0, "demo.ko")])
        # What the new code uses of its module is found by position,
        # whatever it was in the object: static data and code, a global
        # function the build made local, the exported one.  printf is
        # the kernel's and is left to the linker.
        self.assertEqual(
            sorted((r["name"], r["sympos"], r["object"])
                   for r in rep["static_references"]),
            [("mod_entry", 0, "demo.ko"), ("mod_scale", 0, "demo.ko"),
             ("mod_state", 0, "demo.ko"), ("mod_util_sum", 0, "demo.ko")])
        self.assertEqual({u["object"] for u in rep["units"]}, {"demo.ko"})

        pm = module.PatchModule(ko)
        self.assertEqual(pm.objs, [{"name": "demo.ko", "funcs": ident[0],
                                    "id": ident[1]}])
        self.assertEqual({f["old_obj"] for f in pm.sets[0]["funcs"]},
                         {"demo.ko"})
        self.assertEqual({r["obj"] for r in pm.relocs}, {"demo.ko"})
        undef = {s.name for s in pm.elf.symbols
                 if s.name and s.shndx == elf.SHN_UNDEF}
        self.assertEqual(undef, {"printf"})
        with open(os.path.join(os.path.dirname(os.path.dirname(ko)), "work",
                               "kmod", "Makefile")) as fh:
            self.assertIn("EXPORT_SYMS=\tkpatch_info livepatch_objs\n",
                          fh.read())

        # inspect finds the module in the kernel's build directory.
        rc, out, _err = main("inspect", "--kernel", self.kernel, ko)
        self.assertEqual(rc, 0, out)
        self.assertIn("changes:   demo.ko (8 functions, id %08x)" % ident[1],
                      out)
        self.assertRegex(out, r"func  mod_helper #0 = demo\.ko\+0x[0-9a-f]+ "
                         r"\(mod_main\.c, \d+ bytes\)")
        self.assertRegex(out, r"reloc mod_util_sum #0 = demo\.ko\+0x")
        # Without an image the records are shown, not checked.
        rc, out, _err = main("inspect", ko)
        self.assertEqual(rc, 0)
        self.assertNotIn("demo.ko+", out)
        self.assertIn("func  mod_run #0 (demo.ko) ->", out)

    def test_a_kernel_that_sums_the_code_alone(self):
        # What kernel/ had before livepatch_md_module_sum().
        both = [ModuleImage(self.ko).func_id(d) for d in (True, False)]
        self.assertNotEqual(both[0], both[1])
        self.assertEqual(ModuleImage(self.ko, False).func_id(), both[1])
        with mock.patch.object(kernel, "_HAS_SUM", "no_such_function"):
            ko, log = self.build()
            self.assertIn("id %08x" % both[1][1], log)
            self.assertEqual(module.PatchModule(ko).objs[0]["id"],
                             both[1][1])
            rc, out, _err = main("inspect", "--kernel", self.kernel, ko)
            self.assertEqual(rc, 0, out)
        # The other kernel refuses it, and without one nobody can tell.
        rc, out, _err = main("inspect", "--kernel", self.kernel, ko)
        self.assertEqual(rc, 1)
        self.assertIn("id %08x; %s has 8, %08x)" % (
            both[1][1], self.ko, both[0][1]), out)
        rc, out, _err = main("inspect", "--target", self.ko, ko)
        self.assertEqual(rc, 0, out)

    def test_inspect_with_another_build_of_the_module(self):
        ko, _log = self.build()
        other = os.path.join(self.work(), "demo.ko")
        os.makedirs(os.path.dirname(other))
        tp.sh([tp.LD, "-r", "-o", other,
               os.path.join(self.moddir, "mod_util.o")])
        rc, out, _err = main("inspect", "--target", other, ko)
        self.assertEqual(rc, 1)
        self.assertRegex(out, r"problem: built for another demo\.ko \(8 "
                         r"functions, id [0-9a-f]{8}; .* has 3, ")
        self.assertIn("problem: func mod_run: sympos 0 out of range (0 "
                      "candidates in demo.ko)", out)
        # A module the patch does not change, and a record without a
        # module image.
        third = os.path.join(os.path.dirname(other), "third.ko")
        shutil.copy(other, third)
        rc, out, _err = main("inspect", "--target", third, ko)
        self.assertEqual(rc, 1)
        self.assertIn("problem: third.ko is not a module the patch changes",
                      out)
        self.assertIn("note: records for demo.ko not checked (no --target "
                      "demo.ko)", out)
        rc, out, _err = main("inspect", "--json", "--target", self.ko, ko)
        self.assertEqual(rc, 0)
        res = json.loads(out)
        self.assertEqual(res["problems"], [])
        self.assertEqual({r["object"] for r in res["resolved"]}, {"demo.ko"})

    def test_only(self):
        with self.assertRaisesRegex(build.BuildError, "the patch changes "
                                    r"nothing of kernel \(--only\)"):
            self.build(only=["kernel"])
        ko, log = self.build(only=["demo.ko"])
        self.assertEqual(len(module.PatchModule(ko).objs), 1)
        self.assertNotIn("left out", log)

    def test_kernel_and_module_in_one_patch(self):
        both = os.path.join(self.tree, "fix-demo.patch")
        ko, log = self.build(patches=[both, self.patch], name="both")
        rep = self.report(ko)
        self.assertEqual(
            sorted((f["object"], f["name"])
                   for f in rep["patched_functions"]),
            [("demo.ko", "mod_helper"), ("demo.ko", "mod_run"),
             ("kernel", "demo_handler"), ("kernel", "demo_helper")])
        pm = module.PatchModule(ko)
        self.assertEqual([o["name"] for o in pm.objs], ["demo.ko"])
        self.assertEqual(sorted({r["obj"] for r in pm.relocs}),
                         ["demo.ko", "kernel"])
        rc, out, _err = main("inspect", "--kernel", self.kernel, ko)
        self.assertEqual(rc, 0, out)
        # The kernel alone: the modules are not even asked about.
        with mock.patch.object(build, "discover_modules") as asked:
            ko, log = self.build(patches=[both, self.patch],
                                 only=["kernel"])
            asked.assert_not_called()
        pm = module.PatchModule(ko)
        self.assertEqual(pm.objs, [])
        self.assertEqual({f["old_obj"] for f in pm.sets[0]["funcs"]},
                         {"kernel"})
        # The module alone: the kernel's object is named and left out.
        ko, log = self.build(patches=[both, self.patch], only=["demo.ko"])
        self.assertIn("note: kern_demo.o of kernel left out (--only)", log)
        self.assertEqual({f["old_obj"] for f in
                          module.PatchModule(ko).sets[0]["funcs"]},
                         {"demo.ko"})

    def test_problems_in_one_part(self):
        # The error names the part that can be patched without the other.
        both = os.path.join(self.tree, "fix-demo.patch")
        with open(self.src) as fh:
            before = fh.read()
        after = before.replace("static int mod_state = 3;",
                               "static int mod_state = 4;")
        self.assertNotEqual(before, after)
        w = self.work()
        os.makedirs(w)
        data = os.path.join(w, "data.patch")
        with open(data, "w") as fh:
            fh.writelines(difflib.unified_diff(
                before.splitlines(True), after.splitlines(True),
                "a/sys/dev/demo/mod_main.c", "b/sys/dev/demo/mod_main.c"))
        with self.assertRaisesRegex(
                build.BuildError, r"^1 problem\(s\) found; see above \(none "
                r"in kernel: --only kernel makes a patch for that part"):
            self.build(patches=[both, data])
        ko, _log = self.build(patches=[both, data], only=["kernel"])
        self.assertEqual(module.PatchModule(ko).objs, [])
        with self.assertRaisesRegex(
                build.BuildError, r"see above\.  A hook can set a value that "
                r"the patch cannot: README\.md, \"What cannot be live-patch"):
            self.build(patches=[data])

    def test_a_value_set_by_a_hook_in_the_source(self):
        # What README.md says of a fix that changes data.
        both = os.path.join(self.tree, "fix-demo.patch")
        with open(self.src) as fh:
            before = fh.read()
        w = self.work()
        os.makedirs(w)
        value = os.path.join(w, "value.patch")
        with open(value, "w") as fh:
            fh.writelines(difflib.unified_diff(
                before.splitlines(True), (before + (
                    "void fix_coming(void);\nvoid fix_going(void);\n"
                    "void fix_coming(void) { mod_state = 4; }\n"
                    "void fix_going(void) { mod_state = 3; }\n"
                )).splitlines(True),
                "a/sys/dev/demo/mod_main.c", "b/sys/dev/demo/mod_main.c"))
        hooks = {"obj_coming": ["demo.ko=fix_coming"],
                 "obj_going": ["demo.ko=fix_going"]}
        with self.assertRaisesRegex(
                build.BuildError, r"^the patch adds functions or data and "
                r"changes no function, and a live patch has to change one$"):
            self.build(patches=[value], **hooks)
        ko, _log = self.build(patches=[value, both], name="with_value",
                              **hooks)
        pm = module.PatchModule(ko)
        self.assertEqual(pm.objhooks, [{
            "set": "with_value", "obj": "demo.ko",
            "coming": "fix_coming", "going": "fix_going"}])
        self.assertIn(("mod_state", "demo.ko"),
                      [(r["sym"], r["obj"]) for r in pm.relocs])

    def test_module_hooks(self):
        """--obj-coming and --obj-going: functions of the hooks file to
        run when the module's part of the patch comes into effect and
        when it goes."""
        w = self.work()
        os.makedirs(w)
        hooks = os.path.join(w, "hooks.c")
        with open(hooks, "w") as fh:
            fh.write("struct linker_file;\nstatic int n;\n"
                     "void demo_coming(struct linker_file *lf) { n++; }\n"
                     "void demo_going(struct linker_file *lf) { n--; }\n"
                     "int demo_check(struct linker_file *lf) "
                     "{ return (n); }\n"
                     "void demo_cancel(struct linker_file *lf) { n = 0; }\n")
        ko, _log = self.build(hooks=hooks, name="hooked_module",
                              obj_coming=["demo.ko=demo_coming"],
                              obj_going=["demo.ko=demo_going"])
        pm = module.PatchModule(ko)
        self.assertEqual(pm.objhooks, [{
            "set": "hooked_module", "obj": "demo.ko",
            "coming": "demo_coming", "going": "demo_going"}])
        self.assertIn("objhook", {k for k, _s, _o in pm.spans})
        with open(os.path.join(os.path.dirname(os.path.dirname(ko)), "work",
                               "kmod", "Makefile")) as fh:
            self.assertIn("EXPORT_SYMS=\tkpatch_info livepatch_objs "
                          "livepatch_objhooks\n", fh.read())
        rc, out, _err = main("inspect", "--kernel", self.kernel, ko)
        self.assertEqual(rc, 0, out)
        self.assertIn("  hooks demo.ko: coming=demo_coming "
                      "going=demo_going\n", out)
        self.assertNotIn("problem:", out)
        rc, out, _err = main("inspect", "--json", ko)
        self.assertEqual(json.loads(out)["objhooks"], pm.objhooks)
        self.assertEqual(json.loads(out)["problems"], [])

        # One of the two is enough.
        ko, _log = self.build(hooks=hooks, name="hooked_module",
                              obj_going=["demo.ko=demo_going"])
        self.assertEqual(module.PatchModule(ko).objhooks, [{
            "set": "hooked_module", "obj": "demo.ko",
            "coming": None, "going": "demo_going"}])
        rc, out, _err = main("inspect", ko)
        self.assertIn("  hooks demo.ko: going=demo_going\n", out)
        # Those that can refuse are a list of their own, which the kernel
        # has to know.
        given = {"obj_check": ["demo.ko=demo_check"],
                 "obj_cancel": ["demo.ko=demo_cancel"]}
        with mock.patch.object(build, "_HAS_CHECKS", "_start"):
            ko, _log = self.build(hooks=hooks, name="hooked_module", **given)
            pm = module.PatchModule(ko)
            self.assertEqual(pm.objhooks, [])
            self.assertEqual(pm.objchecks, [{
                "set": "hooked_module", "obj": "demo.ko",
                "check": "demo_check", "cancel": "demo_cancel"}])
            self.assertIn("objcheck", {k for k, _s, _o in pm.spans})
            with open(os.path.join(os.path.dirname(os.path.dirname(ko)), "work",
                                   "kmod", "Makefile")) as fh:
                self.assertIn("EXPORT_SYMS=\tkpatch_info livepatch_objs "
                              "livepatch_objchecks\n", fh.read())
            rc, out, _err = main("inspect", "--json", ko)
            self.assertEqual(json.loads(out)["objchecks"], pm.objchecks)
            self.assertEqual(json.loads(out)["problems"], [])
            ko, _log = self.build(hooks=hooks, name="hooked_module",
                                  obj_going=["demo.ko=demo_going"], **given)
            rc, out, _err = main("inspect", ko)
            self.assertEqual(rc, 0, out)
            self.assertIn("  hooks demo.ko: check=demo_check "
                          "cancel=demo_cancel\n"
                          "  hooks demo.ko: going=demo_going\n", out)
        with self.assertRaisesRegex(
                build.BuildError, r"^--obj-check for demo\.ko: the kernel "
                r"has an older version of kernel/ .*cannot refuse$"):
            self.build(hooks=hooks, **given)
        _ko, log = self.build(hooks=hooks, name="hooked_module",
                              obj_going=["demo.ko=demo_going"])
        self.assertIn("warning: the kernel has an older version", log)
        # The tool goes by the name of a function that asks the hooks.
        with open(os.path.join(os.path.dirname(HERE), "kernel", "sys", "kern",
                               "kern_livepatch.c")) as fh:
            self.assertIn("\nstatic int __noinline\n%s(" %
                          build._HAS_CHECKS, fh.read())
        # inspect names the records the kernel side would refuse.
        bad = [{"set": "other", "obj": "demo.ko", "coming": "f",
                "going": None, "check": None, "cancel": None},
               {"set": "hooked_module", "obj": "gone.ko", "coming": None,
                "going": None, "check": None, "cancel": None}]
        with mock.patch.object(module.PatchModule, "_objhooks",
                               return_value=bad):
            rc, out, _err = main("inspect", ko)
        self.assertEqual(rc, 1)
        for line in ("module hook record 0: other is not a set of the patch",
                     "module hook record 1: gone.ko is not in the patch's "
                     "list of modules",
                     "module hook record 1: no function",
                     "module check record 0: other is not a set of the "
                     "patch",
                     "module check record 1: no function"):
            self.assertIn("problem: %s\n" % line, out)

        for kw, exc, why in (
                ({"obj_coming": ["other.ko=demo_coming"]}, module.ModuleError,
                 "hooks for other.ko, which is not a module the patch "
                 "changes"),
                ({"obj_coming": ["demo.ko=demo-coming"]}, module.ModuleError,
                 "invalid name of a hook function for demo.ko: "
                 "'demo-coming'"),
                ({"obj_going": ["demo.ko"]}, build.BuildError,
                 "--obj-going 'demo.ko': MODULE.ko=FUNC expected"),
                ({"obj_going": ["=demo_going"]}, build.BuildError,
                 "MODULE.ko=FUNC expected"),
                ({"obj_coming": ["demo.ko="]}, build.BuildError,
                 "MODULE.ko=FUNC expected"),
                ({"obj_coming": ["demo.ko=demo_coming",
                                 "demo.ko=demo_going"]}, build.BuildError,
                 "--obj-coming given twice for demo.ko")):
            with self.assertRaisesRegex(exc, why):
                self.build(hooks=hooks, **kw)

    def test_refusals(self):
        with self.assertRaisesRegex(build.BuildError, "a patch for a module "
                                    "cannot be built with --buildpatch"):
            self.build(buildpatch="auto")
        self.side.stop()
        try:
            with self.assertRaisesRegex(
                    build.BuildError, "needs a kernel with 'options "
                    "LIVEPATCH'.*no live-patching code.*--only kernel"):
                self.build()
        finally:
            self.side.start()
        # A module that was not built.
        os.rename(self.ko, self.ko + ".away")
        try:
            with self.assertRaisesRegex(build.BuildError, "no module in "
                                        ".*build the modules"):
                self.build()
        finally:
            os.rename(self.ko + ".away", self.ko)

    def test_extract_command(self):
        w = self.work()
        os.makedirs(w)
        objs = {}
        for d in ("module", "module_patched"):
            objs[d] = os.path.join(w, d + ".o")
            tp.sh([tp.CC, "-c"] + tp.KFLAGS + tp.SPLIT +
                  [os.path.join(FIX, d, "mod_main.c"), "-o", objs[d]])
        out = os.path.join(w, "out")
        rc, text, err = main(
            "extract", "--kernel", self.kernel, "--target", self.ko,
            "-n", "fix_module", "-o", out,
            "mod_main.c:%s:%s" % (objs["module"], objs["module_patched"]))
        self.assertEqual(rc, 0, text + err)
        self.assertIn("static ref mod_util_sum (mod_main.c, sympos 0, "
                      "demo.ko)", text)
        with open(os.path.join(out, "kpb_meta.c")) as fh:
            meta_c = fh.read()
        self.assertRegex(meta_c, r'struct kpb_obj livepatch_objs\[\] .*\n'
                         r'\t\{ "demo\.ko", 8, 0x[0-9a-f]{8} \},\n'
                         r'\t\{ 0, 0, 0 \},')
        self.assertIn('"mod_run", "demo.ko", 0, 1 }', meta_c)
        self.assertNotIn(module.OBJHOOKS_SYMBOL, meta_c)
        # Hooks for the module, on the command line.
        rc, text, err = main(
            "extract", "--kernel", self.kernel, "--target", self.ko,
            "-n", "fix_module", "-o", out, "--hooks", "hooks.c",
            "--obj-coming", "demo.ko=demo_up", "--obj-going",
            "demo.ko=demo_down",
            "mod_main.c:%s:%s" % (objs["module"], objs["module_patched"]))
        self.assertEqual(rc, 0, text + err)
        with open(os.path.join(out, "kpb_meta.c")) as fh:
            meta_c = fh.read()
        self.assertIn('\t{ "fix_module", "demo.ko", demo_up, demo_down },\n'
                      '\t{ 0, 0, 0, 0 },\n', meta_c)
        with open(os.path.join(out, "Makefile")) as fh:
            self.assertIn(" livepatch_objs livepatch_objhooks\n", fh.read())
        rc, _text, err = main(
            "extract", "--kernel", self.kernel, "--target", self.ko,
            "-n", "fix_module", "-o", out, "--obj-coming", "demo.ko",
            "mod_main.c:%s:%s" % (objs["module"], objs["module_patched"]))
        self.assertEqual(rc, 1)
        self.assertIn("--obj-coming 'demo.ko': MODULE.ko=FUNC expected", err)
        rc, _text, err = main(
            "extract", "--kernel", self.kernel, "--target", self.ko,
            "--buildpatch", "auto", "-n", "x", "-o", out,
            "%s:%s" % (objs["module"], objs["module_patched"]))
        self.assertEqual(rc, 1)
        self.assertIn("cannot be built with --buildpatch", err)


@unittest.skipUnless(NEEDS, "needs clang, ld.lld, objcopy, make, patch")
class OtherModulesTest(ModuleCase):
    """A module that takes symbols from another one, as alias_smedia.ko
    does from libalias.ko."""

    BASE = ("int base_state = 5;\n"
            "int __attribute__((noinline)) base_a(int x)\n"
            "{ return x + base_state; }\n"
            "int __attribute__((noinline)) base_b(int x)\n"
            "{ return x * base_state; }\n"
            # The table of names has base_b as the end of this one.
            "int longer_base_b, longer_base_state;\n")
    USER = ("int base_a(int);\nint base_b(int);\nint base_c(int);\n"
            "int printf(const char *, ...);\nextern int base_state;\n"
            "int __attribute__((noinline)) user_run(int x)\n"
            "{ return %s; }\n")

    def setUp(self):
        side = mock.patch.object(KernelImage, "live_patch_side",
                                 new_callable=mock.PropertyMock,
                                 return_value="livepatch")
        side.start()
        self.addCleanup(side.stop)

    def compile(self, d, name, text):
        os.makedirs(d, exist_ok=True)
        src, out = os.path.join(d, name + ".c"), os.path.join(d, name + ".o")
        with open(src, "w") as fh:
            fh.write(text)
        tp.sh([tp.CC, "-c"] + tp.KFLAGS + tp.SPLIT + [src, "-o", out])
        return out

    def kld(self, d, name, text, local=()):
        out = os.path.join(d, name + ".ko")
        obj = self.compile(d, name, text)
        tp.sh([tp.LD, "-r", "-o", out, obj])
        if local:
            tp.sh([OBJCOPY] + ["--localize-symbol=" + n for n in local] +
                  [out])
        return out

    def extract(self, w, new="base_a(x) + base_b(x) + base_state"):
        """The patch that makes user_run() of w/user.ko do that."""
        old = self.compile(os.path.join(w, "o"), "user", self.USER % "base_a(x)")
        pat = self.compile(os.path.join(w, "p"), "user", self.USER % new)
        out = os.path.join(w, "out")
        rc, text, err = main(
            "extract", "--kernel", self.kernel, "--target",
            os.path.join(w, "user.ko"), "-n", "fix_user", "-o", out,
            "user.c:%s:%s" % (old, pat))
        self.assertEqual(rc, 0, text + err)
        with open(os.path.join(out, "kpb_meta.c")) as fh:
            return out, text, fh.read()

    def test_what_a_neighbour_gives(self):
        # base_a is what user.ko takes from base.ko already; base_b and
        # base_state are new.  A build that exports no symbol makes them
        # local; the kernel's linker gives them to others all the same.
        for local in ((), ("base_a", "base_b", "base_state")):
            w = self.work()
            base = self.kld(w, "base", self.BASE, local)
            self.kld(w, "user", self.USER % "base_a(x)")
            # Not a module that user.ko has to do with, and no module.
            self.kld(w, "alone", self.BASE.replace("base_a", "alone_a"))
            with open(os.path.join(w, "bad.ko"), "wb") as fh:
                fh.write(b"\0base_b\0base_state\0")
            out, text, meta_c = self.extract(w)
            self.assertNotIn("warning", text)
            m = ModuleImage(os.path.join(w, "user.ko"))
            for name in ("base_a", "base_b", "base_state"):
                self.assertIn("static ref %s (user.c, sympos 0, base.ko)" %
                              name, text)
                # Also as the first name that is asked for.
                self.assertEqual(OtherModules([w]).provider(
                    m, name, KernelImage(self.kernel)).name, "base.ko")
            n, crc = ModuleImage(base).func_id()
            self.assertIn('\t{ "base.ko", %d, 0x%08x },\n' % (n, crc),
                          meta_c)
            self.assertIn('"user_run", "user.ko", 0, 1 }', meta_c)
            undef = {s.name for s in elf.ElfFile(
                os.path.join(out, "kpb_tu0.o")).symbols
                if s.name and not s.defined}
            self.assertFalse([s for s in undef if s in (
                "base_a", "base_b", "base_state")])

    def test_where_they_are_looked_for(self):
        # The modules built with the kernel, and those next to a target
        # that was built elsewhere; each once.
        w = self.work()
        base = self.kld(w, "base", self.BASE)
        user = self.kld(w, "user", self.USER % "base_a(x)")
        others = build.other_modules(self.objdir, [self.ko, user, base])
        self.assertEqual(others.paths(), sorted(
            os.path.realpath(p) for p in (self.ko, user, base)))
        self.assertEqual(build.other_modules(self.objdir, []).paths(),
                         [os.path.realpath(self.ko)])

    def test_only_when_there_is_one_answer(self):
        # Two of its neighbours have the name: the kernel takes the one
        # that was loaded first, which nobody knows here.
        w = self.work()
        self.kld(w, "base", self.BASE)
        self.kld(w, "more", self.BASE)
        self.kld(w, "user", self.USER % "base_a(x)")
        _out, text, meta_c = self.extract(w)
        self.assertIn("warning: external 'base_b' is not in the kernel "
                      "symbol table, nor in one module that the patched one "
                      "depends on", text)
        self.assertNotIn("base.ko", meta_c)
        # None has it.
        w = self.work()
        self.kld(w, "base", self.BASE)
        self.kld(w, "user", self.USER % "base_a(x)")
        _out, text, _meta = self.extract(w, "base_a(x) + base_c(x)")
        self.assertIn("warning: external 'base_c' is not", text)
        self.assertNotIn("'base_a'", text)
        # A static of that name is not for others, and a name of the
        # kernel is the kernel's.
        w = self.work()
        self.kld(w, "base", self.BASE.replace(
            "int __attribute__((noinline)) base_b",
            "static int __attribute__((noinline, used)) base_b") +
            "int printf(const char *f, ...) { return f[0]; }\n")
        user = self.kld(w, "user", self.USER % "base_a(x)")
        others = OtherModules([w])
        kimg = KernelImage(self.kernel)
        m = ModuleImage(user)
        self.assertEqual(others.provider(m, "base_a", kimg).name, "base.ko")
        self.assertIsNone(others.provider(m, "user_run", kimg))
        out, text, meta_c = self.extract(w, 'printf("%d", base_a(x))')
        self.assertNotIn("warning", text)
        self.assertNotIn("printf", meta_c)
        self.assertIn("printf", {
            s.name for s in elf.ElfFile(os.path.join(out, "kpb_tu0.o")).symbols
            if not s.defined})
        _out, text, _meta = self.extract(w)
        self.assertIn("warning: external 'base_b' is not", text)

    def test_a_loop_without_an_end(self):
        # The main loop of a kernel thread: told, because the patch cannot
        # be enabled while the thread runs.  A function whose last call is
        # a jump, which only a relocation leads out, returns.
        user = ("int base_a(int);\n"
                "int __attribute__((noinline)) user_run(int x)\n"
                "{ while (x-- > 0) base_a(x); return base_a(%s); }\n"
                "void user_thread(void *arg)\n"
                "{ for (;;) base_a(*(int *)arg + %s); }\n")
        w = self.work()
        self.kld(w, "base", self.BASE)
        m = ModuleImage(self.kld(w, "user", user % (1, 1)))
        self.assertEqual({n: m.endless(m.find(n, "user.c")[1])
                          for n in ("user_run", "user_thread")},
                         {"user_run": False, "user_thread": True})
        old = diff.ObjInfo(self.compile(os.path.join(w, "o"), "user",
                                        user % (1, 1)))
        new = diff.ObjInfo(self.compile(os.path.join(w, "p"), "user",
                                        user % (2, 2)))
        ex = extract.extract(diff.diff_objects(old, new), new,
                             KernelImage(self.kernel), 0,
                             os.path.join(w, "tu.o"), m, OtherModules([w]))
        self.assertEqual(sorted(f.name for f in ex.funcs),
                         ["user_run", "user_thread"])
        self.assertEqual(ex.errors, [])
        self.assertEqual(len(ex.warnings), 1)
        self.assertRegex(ex.warnings[0], "^'user_thread' never returns: ")

    def test_the_records(self):
        # inspect tells what is changed from what is only used, and
        # checks both; a hook is for a module that is changed.
        w = self.work()
        base = self.kld(w, "base", self.BASE)
        user = self.kld(w, "user", self.USER % "base_a(x)")
        kimg, m = KernelImage(self.kernel), ModuleImage(user)
        old = diff.ObjInfo(self.compile(os.path.join(w, "o"), "user",
                                    self.USER % "base_a(x)"))
        new = diff.ObjInfo(self.compile(os.path.join(w, "p"), "user",
                                    self.USER % "base_b(x)"))
        ex = extract.extract(diff.diff_objects(old, new), new, kimg, 0,
                             os.path.join(w, "tu.o"), m, OtherModules([w]))
        self.assertEqual((ex.errors, ex.warnings), ([], []))
        self.assertEqual([o.name for o in ex.others], ["base.ko"])
        self.assertEqual([t[0] for t in module.targets_of([ex])],
                         ["base.ko", "user.ko"])
        self.assertEqual(module.changed_modules([ex]), {"user.ko"})
        with self.assertRaisesRegex(module.ModuleError, "base.ko"):
            module.render_meta_c("fix_user", [ex], kimg.build_id, obj_hooks={
                "base.ko": {"coming": "up"}})
        cfile = os.path.join(w, "meta.c")
        with open(cfile, "w") as fh:
            fh.write(module.render_meta_c("fix_user", [ex], kimg.build_id))
        tp.sh([tp.CC, "-c"] + tp.KFLAGS + [cfile, "-o", cfile[:-2] + ".o"])
        ko = os.path.join(w, "fix_user.ko")
        tp.sh([tp.LD, "-r", "-o", ko, cfile[:-2] + ".o", ex.out_path])
        rc, out, err = main("inspect", "--kernel", self.kernel,
                            "--target", base, "--target", user, ko)
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(out, r"changes:   user\.ko \(1 functions, ")
        self.assertRegex(out, r"refers to: base\.ko \(2 functions, ")
        self.assertRegex(out, r"reloc base_b #0 = base\.ko\+0x")
        # Another base.ko than the one the patch was made for.
        d = os.path.join(w, "other")
        base = self.kld(d, "base", self.BASE.replace("base_a", "base_longer"))
        rc, out, _err = main("inspect", "--kernel", self.kernel,
                             "--target", base, "--target", user, ko)
        self.assertEqual(rc, 1)
        self.assertIn("problem: built for another base.ko", out)

    def test_a_new_function_of_two_modules(self):
        # linux.ko and linux64.ko are made of the same files.
        w = self.work()
        old = "int __attribute__((noinline)) twin_run(int x)\n{ return x; }\n"
        new = ("int added_state = 1;\nint added(int);\n"
               "int added(int x)\n{ return x + added_state++; }\n"
               "void up(void);\nvoid up(void) { added(1); }\n" +
               old.replace("return x;", "return added(x + 1);"))
        user = ("int %s(int);\nint __attribute__((noinline)) %s_use(int x)\n"
                "{ return %s(x + %d); }\n")
        k = KernelImage(self.kernel)
        pairs = []
        for name in ("one", "two", "third"):
            mdir = os.path.join(w, name)
            src = user % ("twin_run", name, "twin_run", 1)
            objs = [self.compile(mdir, "%s_use" % name, src)]
            if name != "third":
                objs.append(self.compile(mdir, "twin", old))
            tp.sh([tp.LD, "-r", "-o", os.path.join(w, name + ".ko")] + objs)
            image = ModuleImage(os.path.join(w, name + ".ko"))
            if name != "third":
                pairs.append(("twin.c", objs[1], self.compile(
                    os.path.join(mdir, "p"), "twin", new), image))
            pairs.append(("%s_use.c" % name, objs[0], self.compile(
                os.path.join(mdir, "p"), "%s_use" % name,
                user % ("added", name, "added", 2)), image))
        kmod = os.path.join(w, "kmod")
        diffs, exs = build.analyze(pairs[:4], k, kmod)
        self.assertEqual([e for r in diffs + exs for e in r.errors], [])
        self.assertEqual([m for ex in exs for m in ex.missing], [])
        out = os.path.join(w, "patch.o")
        tp.sh([tp.LD, "-r", "-o", out] + [ex.out_path for ex in exs])
        syms = {s.name: s for s in elf.ElfFile(out).symbols if s.name}
        for obj in ("one.ko", "two.ko"):
            for name in ("added", "added_state", "up"):
                self.assertTrue(syms[extract.shared_name(obj, name)].defined)
                self.assertNotIn(name, syms)
        # Each module's code has its own.
        for ex, obj in zip(exs, ("one_ko", "one_ko", "two_ko", "two_ko")):
            self.assertEqual({s.name.split("_ko_")[0][len("__kpb_"):] + "_ko"
                              for s in elf.ElfFile(ex.out_path).symbols
                              if "_ko_" in s.name}, {obj})
        # And its own hook, but the patch has no such one.
        ups = {o: {"coming": "up", "going": "down"} for o in ("one.ko",)}
        self.assertEqual(build.own_hooks(exs, {}, ups), {"one.ko": {
            "coming": "__kpb_one_ko_up", "going": "down"}})
        with self.assertRaisesRegex(build.BuildError,
                                    "hook up is new in one.ko and in two.ko"):
            build.own_hooks(exs, {"pre_patch": "up"}, None)
        # Which one a third module means nobody can tell.
        diffs, exs = build.analyze(pairs, k, kmod)
        self.assertEqual([e for r in diffs + exs for e in r.errors], [
            "'added' is new in one.ko and in two.ko; which of them third.ko "
            "means cannot be told"])

    # What <sys/linker.h>, <sys/linker_set.h> and LinuxKPI have.
    OWN = ("extern char __this_linker_file;\n"
           "extern int *__attribute__((weak)) __start_set_own;\n"
           "extern int *__attribute__((weak)) __stop_set_own;\n"
           "%s\n"
           "static void *const owner[] = { &__this_linker_file, 0 };\n"
           "void *__attribute__((noinline)) own_file(int x)\n"
           "{ return x == %d ? owner[x & 1] : &__this_linker_file; }\n"
           "int __attribute__((noinline)) own_count(int x)\n"
           "{ return &__stop_set_own - &__start_set_own + x + %d; }\n")
    ENTRY = ("static int one = 1;\nstatic int *const in_set\n"
             "__attribute__((used, section(\"set_own\"))) = &one;")

    def own_names(self, entry, new=(3, 5), kernel_knows=True):
        """(the module, the extraction) of a patch for both functions of
        OWN in own.ko, the module that has them."""
        w = self.work()
        ko = self.kld(w, "own", self.OWN % (entry, 2, 4))
        old, pat = (diff.ObjInfo(self.compile(
            os.path.join(w, d), "own", self.OWN % ((entry,) + n)))
            for d, n in (("o", (2, 4)), ("p", new)))
        m = ModuleImage(ko)
        knows = mock.patch.object(extract, "_HAS_FILES", "_start") \
            if kernel_knows else contextlib.nullcontext()
        with knows:
            return m, w, extract.extract(
                diff.diff_objects(old, pat), pat, KernelImage(self.kernel), 0,
                os.path.join(w, "tu.o"), m, OtherModules([w]))

    def test_names_that_mean_the_module(self):
        # The linker of the kernel gives these to every file on its own:
        # in a patch they would be the patch and an empty set.
        m, w, ex = self.own_names(self.ENTRY)
        self.assertEqual((ex.errors, ex.warnings), ([], []))
        names = ["__start_set_own", "__stop_set_own", "__this_linker_file"]
        self.assertEqual(sorted((r.real_name, r.sympos, r.obj)
                                for r in ex.relocs),
                         [(n, 0, "own.ko") for n in names])
        syms = {s.name: s for s in elf.ElfFile(ex.out_path).symbols}
        self.assertFalse(set(names) & set(syms))
        for r in ex.relocs:
            self.assertFalse(syms[r.local_name].defined)
        # inspect finds them, too.
        cfile = os.path.join(w, "meta.c")
        with open(cfile, "w") as fh:
            fh.write(module.render_meta_c(
                "fix_own", [ex], KernelImage(self.kernel).build_id))
        tp.sh([tp.CC, "-c"] + tp.KFLAGS + [cfile, "-o", cfile[:-2] + ".o"])
        ko = os.path.join(w, "fix_own.ko")
        tp.sh([tp.LD, "-r", "-o", ko, cfile[:-2] + ".o", ex.out_path])
        rc, out, err = main("inspect", "--kernel", self.kernel,
                            "--target", m.path, ko)
        self.assertEqual(rc, 0, out + err)
        self.assertRegex(out, r"reloc __stop_set_own #0 = own\.ko\+0x")
        self.assertRegex(out, r"reloc \d: __this_linker_file #0 \(own\.ko\)")

    def test_a_set_that_the_module_does_not_have(self):
        # The kernel looks for one of its own then, as it does when it
        # links the module, and the symbols are weak.
        m, _w, ex = self.own_names("")
        self.assertEqual((ex.errors, ex.warnings), ([], []))
        self.assertEqual([r.real_name for r in ex.relocs],
                         ["__this_linker_file"])
        self.assertIsNone(m.set_end("__start_set_own"))
        self.assertIsNone(m.set_end("own_count"))
        syms = {s.name: s for s in elf.ElfFile(ex.out_path).symbols}
        self.assertEqual(syms["__start_set_own"].bind, elf.STB_WEAK)

    def test_a_set_nobody_goes_through(self):
        # Nothing in the module asks for the ends, so the kernel's linker
        # does not work them out.
        w = self.work()
        m = ModuleImage(self.kld(w, "quiet", self.ENTRY + "\nint x;\n"))
        with self.assertRaisesRegex(KernelError, "quiet.ko has the linker "
                                    "set set_own, but no code"):
            m.set_end("__start_set_own")

    def test_a_kernel_that_does_not_know_the_file(self):
        _m, _w, ex = self.own_names(self.ENTRY, kernel_knows=False)
        self.assertEqual(ex.warnings, [])
        self.assertEqual(len(ex.errors), 1, ex.errors)
        self.assertRegex(ex.errors[0], "'__this_linker_file' cannot be "
                         "satisfied: it is THIS_MODULE and has to be own.ko, "
                         "not the patch, and this kernel has an older version")
        # The name is that of the function in kernel/.
        with open(os.path.join(os.path.dirname(HERE), "kernel", "sys", "kern",
                               "kern_livepatch.c")) as fh:
            self.assertIn("\nstatic __noinline bool\n%s(" %
                          extract._HAS_FILES, fh.read())


def write_module_metas(moddir, makefile):
    """Meta files for the build directory of the module of
    module_tree(), as bmake writes them with filemon(4)."""
    link = []
    for line in tp.sh(["make", "-n", "-B", "-C", moddir, "-f", makefile,
                       "all"]).splitlines():
        if " -c " not in line:
            link.append(line)
            continue
        src = line.split()[-1]
        target = os.path.basename(src)[:-2] + ".o"
        tb.write(os.path.join(moddir, target + ".meta"), tb.meta_text(
            moddir, target, [line, ""], oodate=src,
            filemon=["E 300 /usr/bin/" + tp.CC, "R 300 " + src]))
    tb.write(os.path.join(moddir, "demo.ko.meta"), tb.meta_text(
        moddir, "demo.ko", link, filemon=[]))


@unittest.skipUnless(NEEDS, "needs clang, ld.lld, objcopy, make, patch")
class ModuleMetaBuildTest(ModuleBuildTest):
    """The same builds on a tree built in meta mode: the commands of the
    kernel's and of the module's objects come from the meta files, and
    make is not asked about the sources."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tb.write_metas(cls.objdir, True)
        write_module_metas(cls.moddir, os.path.join(
            cls.srcdir, "sys", "modules", "demo", "Makefile"))
        cls.no_asking = os.path.join(cls.tmp, "make-no-n")
        with open(cls.no_asking, "w") as fh:
            fh.write(tb.NO_ASKING % FAKEMAKE)
        os.chmod(cls.no_asking, 0o755)

    def build(self, **kw):
        kw.setdefault("commands", "meta")
        kw.setdefault("make", self.no_asking)
        return super().build(**kw)

    def test_same_module_as_with_make(self):
        both = os.path.join(self.tree, "fix-demo.patch")
        for patches in ([self.patch], [both, self.patch]):
            ko, log = self.build(patches=patches)
            self.assertIn("compile commands from the meta files of %s\n" %
                          self.objdir, log)
            asked, log = self.build(patches=patches, commands="make",
                                    make=FAKEMAKE)
            self.assertNotIn("meta files", log)
            with open(ko, "rb") as a, open(asked, "rb") as b:
                self.assertEqual(a.read(), b.read())

    def test_with_a_module_built_outside(self):
        """--kernel-patch: two builds, each asked for itself.  The
        kernel answers from its meta files and the module built outside
        the kernel build by its make."""
        ext = os.path.join(self.tmp, "port", "extdemo-1.0")
        external_module(ext, "extdemo")
        kw = dict(patches=[external_patch(os.path.join(self.tmp,
                                                       "ext.patch"))],
                  module_dir=[ext], module_make_arg=["SYSDIR=/kpb/sys"],
                  module_src=None, name="fix_both",
                  kernel_patch=[os.path.join(self.tree, "fix-demo.patch")])
        ko, log = self.build(commands="auto", make=FAKEMAKE, **kw)
        self.assertIn("compile commands from the meta files of %s\n" %
                      self.objdir, log)
        self.assertIn("meta files not used (the module in %s was not built "
                      "in meta mode); asking make\n" % ext, log)
        self.assertEqual({f["object"] for f in
                          self.report(ko)["patched_functions"]},
                         {"kernel", "extdemo.ko"})
        asked, log = self.build(commands="make", make=FAKEMAKE, **kw)
        self.assertNotIn("compile commands from the meta files", log)
        with open(ko, "rb") as a, open(asked, "rb") as b:
            self.assertEqual(a.read(), b.read())
        with self.assertRaisesRegex(
                build.BuildError, "--commands meta: the module in %s was "
                "not built in meta mode" % ext):
            self.build(make=FAKEMAKE, **kw)

    def test_with_a_module_built_outside_in_meta_mode(self):
        """Both builds answer from their meta files, and a file that
        neither reads is reported once."""
        ext = os.path.join(self.tmp, "port", "metamod-1.0")
        external_module(ext, "metamod")
        external_metas(ext, "metamod")
        notes = os.path.join(self.srcdir, "sys", "kern", "NOTES")
        readme = os.path.join(ext, "README")
        patches = {}
        for path, name in ((notes, "sys/kern/NOTES"), (readme, "README")):
            with open(path, "w") as fh:
                fh.write("one\n")
            self.addCleanup(os.unlink, path)
            patches[path] = os.path.join(
                self.tmp, os.path.basename(path) + ".patch")
            with open(patches[path], "w") as fh:
                fh.write("--- a/%s\n+++ b/%s\n@@ -1 +1 @@\n-one\n+two\n" %
                         (name, name))
        ko, log = self.build(
            patches=[external_patch(os.path.join(self.tmp, "ext.patch")),
                     patches[readme]],
            module_dir=[ext], module_make_arg=["SYSDIR=/kpb/sys"],
            module_src=None, name="fix_both", make=FAKEMAKE,
            kernel_patch=[os.path.join(self.tree, "fix-demo.patch"),
                          patches[notes]])
        for where in (self.objdir, ext):
            self.assertIn("compile commands from the meta files of %s\n" %
                          where, log)
        self.assertIn("note: no object of the modules reads %s\n" % readme,
                      log)
        self.assertIn("note: no object of the kernel build or the modules "
                      "reads %s\n" % notes, log)
        self.assertEqual(log.count("note: no object of"), 2)
        self.assertEqual({f["object"] for f in
                          self.report(ko)["patched_functions"]},
                         {"kernel", "metamod.ko"})

    def test_module_without_meta_files(self):
        metas = [os.path.join(self.moddir, n)
                 for n in os.listdir(self.moddir) if n.endswith(".meta")]
        kept = {}
        for m in metas:
            with open(m, "rb") as fh:
                kept[m] = (fh.read(), os.stat(m))
            os.unlink(m)

        def restore():
            for m, (data, st) in kept.items():
                with open(m, "wb") as fh:
                    fh.write(data)
                os.utime(m, ns=(st.st_atime_ns, st.st_mtime_ns))
        try:
            with self.assertRaisesRegex(
                    build.BuildError, "--commands meta: the module in %s "
                    "was not built in meta mode" % self.moddir):
                self.build()
            # Make is asked instead, about the kernel too.
            ko, log = self.build(commands="auto", make=FAKEMAKE)
            self.assertIn("meta files not used (the module in", log)
            self.assertNotIn("compile commands from the meta files", log)
            # The kernel alone does not need them.
            both = os.path.join(self.tree, "fix-demo.patch")
            ko, log = self.build(patches=[both, self.patch],
                                 only=["kernel"])
            self.assertIn("compile commands from the meta files", log)
        finally:
            restore()


def external_module(d, name, sub="", sysdir="/kpb/sys", header=None,
                    margs=()):
    """A module built outside the kernel build, in place: the sources of
    the test module in d/sub, a Makefile in d that wants the SYSDIR its
    build was given, and NAME.ko as bsd.kmod.mk leaves it where nothing
    asks for debug data (no NAME.ko.full, and NAME.ko without its file
    symbols).  header: a file of SYSDIR that one more source file of
    the module reads (KPB_SCALE), as its Makefile knows.  margs: more
    arguments of its make.  Returns the module."""
    src = os.path.join(d, sub)
    os.makedirs(src, exist_ok=True)
    for f in UNITS:
        shutil.copy(os.path.join(FIX, "module", f), src)
    units = list(UNITS)
    if header:
        units.append("mod_hdr.c")
        with open(os.path.join(src, "mod_hdr.c"), "w") as fh:
            fh.write("#include <%s>\n\nint mod_hdr(int);\n\nint\n"
                     "mod_hdr(int v)\n{\n\n\tif (v < 0)\n"
                     "\t\treturn (-v * KPB_SCALE);\n"
                     "\treturn (v * KPB_SCALE + 7);\n}\n" % header)
    objs = " ".join(f[:-2] + ".o" for f in units)
    mk = ["ifeq ($(SYSDIR),)",
          "$(error SYSDIR is not set)",
          "endif",
          "CC=\t%s" % tp.CC,
          "CFLAGS=\t%s -DKPB_EXT_SYSDIR=$(SYSDIR) $(KPB_EXT_FLAGS)%s" %
          (" ".join(tp.KFLAGS), " -I$(SYSDIR)" if header else ""),
          "",
          "all: %s.ko" % name,
          "%s.ko: %s" % (name, objs),
          "\t%s -r -o %s.ko %s" % (tp.LD, name, objs),
          "\t%s %s %s.ko" % (OBJCOPY, " ".join(
              "-L " + n for n in LOCALIZED), name),
          "\t%s --strip-debug %s.ko" % (OBJCOPY, name)]
    for f in units:
        mk += ["", "%s.o: %s%s" % (f[:-2], os.path.join(sub, f),
                                   " $(SYSDIR)/" + header
                                   if f == "mod_hdr.c" else ""),
               "\t$(CC) -c $(CFLAGS) -Werror %s" % os.path.join(sub, f)]
    with open(os.path.join(d, "Makefile"), "w") as fh:
        fh.write("\n".join(mk) + "\n")
    tp.sh(["make", "SYSDIR=" + sysdir] + list(margs), cwd=d)
    return os.path.join(d, name + ".ko")


def external_metas(d, name):
    """Meta files for the module of external_module(d, name), as bmake
    writes them with filemon(4) for a module built in meta mode."""
    link = []
    for line in tp.sh(["make", "-n", "-B", "SYSDIR=/kpb/sys"],
                      cwd=d).splitlines():
        if " -c " not in line:
            link.append(line)
            continue
        src = line.split()[-1]
        target = src[:-2] + ".o"
        tb.write(os.path.join(d, target + ".meta"), tb.meta_text(
            d, target, [line, ""], oodate=src,
            filemon=["E 300 /usr/bin/" + tp.CC,
                     "R 300 " + os.path.join(d, src)]))
    tb.write(os.path.join(d, name + ".ko.meta"), tb.meta_text(
        d, name + ".ko", link, filemon=[]))


def external_patch(path, prefix=""):
    with open(os.path.join(FIX, "module", "mod_main.c")) as fh:
        before = fh.read()
    with open(os.path.join(FIX, "module_patched", "mod_main.c")) as fh:
        after = fh.read()
    with open(path, "w") as fh:
        fh.writelines(difflib.unified_diff(
            before.splitlines(True), after.splitlines(True),
            "a/%smod_main.c" % prefix, "b/%smod_main.c" % prefix))
    return path


@unittest.skipUnless(NEEDS, "needs clang, ld.lld, objcopy, make and patch")
class ExternalModuleTest(ModuleCase):
    """'kpatch-build build --module-dir': a patch for a module that was
    built outside the kernel build, in a directory of its own (a port)."""

    build = ModuleBuildTest.build
    report = ModuleBuildTest.report

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = mock.patch.dict(os.environ, {
            "KPB_TEST_CFLAGS": " ".join(
                tp.KFLAGS + ["-I", os.path.join(HERE, "stubs")])})
        cls.env.start()
        cls.side = mock.patch.object(KernelImage, "live_patch_side",
                                     new_callable=mock.PropertyMock,
                                     return_value="livepatch")
        cls.side.start()
        cls.ext = os.path.join(cls.tmp, "port", "work", "extdemo-1.0")
        cls.extko = external_module(cls.ext, "extdemo")
        cls.extpatch = external_patch(os.path.join(cls.tmp, "ext.patch"))
        # Two modules of one distribution, each in its directory.
        cls.root = os.path.join(cls.tmp, "port", "work", "two-1.0")
        cls.kos = [external_module(os.path.join(cls.root, n), n, "src")
                   for n in ("one", "two")]
        cls.rootpatch = external_patch(os.path.join(cls.tmp, "one.patch"),
                                       "one/src/")
        cls.margs = ["SYSDIR=/kpb/sys"]
        # For the kernel's tree: the patch of the test tree.
        cls.kpatch = os.path.join(cls.tree, "fix-demo.patch")

    @classmethod
    def tearDownClass(cls):
        cls.side.stop()
        cls.env.stop()
        super().tearDownClass()

    def tree_state(self):
        state = {}
        dirs = [self.ext, self.objdir, self.moddir,
                os.path.join(self.srcdir, "sys", "kern"),
                os.path.dirname(self.src)]
        for n in ("one", "two"):
            dirs += [os.path.join(self.root, n),
                     os.path.join(self.root, n, "src")]
        for d in dirs:
            for name in sorted(os.listdir(d)):
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    with open(p, "rb") as fh:
                        state[p] = (os.stat(p).st_mtime_ns, fh.read())
        return state

    def ext_build(self, **kw):
        kw.setdefault("module_dir", [self.ext])
        kw.setdefault("patches", [self.extpatch])
        kw.setdefault("module_make_arg", list(self.margs))
        kw.setdefault("module_src", None)
        kw.setdefault("name", "fix_ext")
        return self.build(**kw)

    def test_is_built_like_a_port(self):
        self.assertEqual(sorted(n for n in os.listdir(self.ext)
                                if not n.endswith(".c")),
                         ["Makefile", "extdemo.ko", "mod_main.o",
                          "mod_third.o", "mod_util.o"])
        m = ModuleImage(self.extko)
        # No extdemo.ko.full and no file symbols: the objects tell which
        # of two static symbols of a name is which.
        self.assertFalse(os.path.exists(self.extko + ".full"))
        self.assertFalse([s for s in m.elf.symbols
                          if s.type == elf.STT_FILE])
        self.assertEqual(len(m.matches("mod_helper")), 2)
        _pos, sym = m.find("mod_helper", "mod_main.c", True)
        self.assertEqual(m.file_of(sym), "mod_main.c")

    def test_where_the_objects_are(self):
        env = dict(os.environ)
        make = FAKEMAKE.split()
        self.assertEqual(
            build.external_modules([self.ext], env, make, self.margs),
            [(self.ext, self.ext)])
        # An object directory that make names, also relative to the
        # sources.
        obj = os.path.join(self.tmp, "elsewhere")
        os.makedirs(obj, exist_ok=True)
        for answer in (obj, os.path.relpath(obj, self.ext)):
            with mock.patch.dict(os.environ, {"KPB_FAKE_OBJDIR": answer}):
                self.assertEqual(build.external_modules(
                    [self.ext], dict(os.environ), make, self.margs),
                    [(self.ext, obj)])
        with mock.patch.dict(os.environ, {"KPB_FAKE_OBJDIR": "/kpb/none"}):
            with self.assertRaisesRegex(
                    build.BuildError, r"--module-dir %s: make does not say "
                    r"where its objects are \(make -V \.OBJDIR: "
                    r"'/kpb/none'\)" % self.ext):
                build.external_modules([self.ext], dict(os.environ), make,
                                       self.margs)
        with self.assertRaisesRegex(build.BuildError, "--module-dir /kpb/"
                                    "none: no such directory"):
            build.external_modules(["/kpb/none"], env, make, self.margs)
        with self.assertRaisesRegex(build.BuildError, "the build directory "
                                    "%s is that of another module" %
                                    self.ext):
            build.external_modules([self.ext, self.ext + "/"], env, make,
                                   self.margs)

    def test_discover(self):
        env = dict(os.environ)
        make = FAKEMAKE.split()
        mods = [(self.ext, self.ext)]
        self.assertEqual(build.discover_external(mods, self.objdir, env,
                                                 make, self.margs), {})
        src = os.path.join(self.ext, "mod_main.c")
        st = os.stat(src)
        os.utime(src)
        try:
            cmds = build.discover_external(
                mods, self.objdir, env, make,
                self.margs + ["KPB_EXT_FLAGS=-DKPB_EXT_SEEN"])
            # The module's make needs what its build was given.
            with self.assertRaisesRegex(build.BuildError,
                                        "SYSDIR is not set"):
                build.discover_external(mods, self.objdir, env, make, [])
        finally:
            os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
        # Not under the kernel's build directory: named by its path.
        key = os.path.join(self.ext, "mod_main.o")
        self.assertEqual(list(cmds), [key])
        c = cmds[key]
        self.assertEqual((c.src, c.cwd, c.module, c.target),
                         (src, self.ext, self.extko, "extdemo.ko"))
        self.assertIn("-DKPB_EXT_SYSDIR=/kpb/sys", c.argv)
        self.assertIn("-DKPB_EXT_SEEN", c.argv)

    def test_build(self):
        ko, log = self.ext_build()
        ident = ModuleImage(self.extko).func_id()
        self.assertIn("module %s: 8 function(s), id %08x" %
                      (self.extko, ident[1]), log)
        rep = self.report(ko)
        self.assertEqual(rep["modules"], [{
            "name": "extdemo.ko", "functions": 8, "id": "%08x" % ident[1]}])
        self.assertEqual(
            sorted((f["name"], f["sympos"], f["object"])
                   for f in rep["patched_functions"]),
            [("mod_helper", 0, "extdemo.ko"), ("mod_run", 0, "extdemo.ko")])
        pm = module.PatchModule(ko)
        self.assertEqual(pm.objs, [{"name": "extdemo.ko", "funcs": ident[0],
                                    "id": ident[1]}])
        self.assertEqual({f["old_obj"] for f in pm.sets[0]["funcs"]},
                         {"extdemo.ko"})
        self.assertEqual({r["obj"] for r in pm.relocs}, {"extdemo.ko"})
        # The same functions as the patch for the module of the kernel
        # build, which has these sources too.
        rc, out, _err = main("inspect", "--kernel", self.kernel,
                             "--target", self.extko, ko)
        self.assertEqual(rc, 0, out)
        self.assertIn("changes:   extdemo.ko (8 functions, id %08x)" %
                      ident[1], out)
        self.assertRegex(out, r"func  mod_helper #0 = extdemo\.ko\+0x")

    def test_a_date_of_its_build(self):
        """A source that writes the date and time of its build into its
        object (__FBSDID() with __DATE__ and __TIME__, as the driver of
        net/realtek-re-kmod does) is never compiled to the same bytes
        again.  In .comment, which nothing loads, that does not count;
        in what is loaded the build must give the compiles one
        SOURCE_DATE_EPOCH."""
        def dated(name, text, epoch):
            h = os.path.join(self.tmp, name + ".h")
            with open(h, "w") as fh:
                fh.write(text)
            margs = ["KPB_EXT_FLAGS=-include " + h]
            d = os.path.join(self.tmp, "port", "work", name + "-1.0")
            with mock.patch.dict(os.environ, {"SOURCE_DATE_EPOCH": epoch}):
                external_module(d, name, margs=margs)
            return d, self.margs + margs

        d, margs = dated("ident", '__asm__(".ident \\"$Id: " __DATE__ '
                         '" " __TIME__ " $\\"");\n', "86400")
        ko, log = self.ext_build(module_dir=[d], module_make_arg=margs)
        self.assertTrue(os.path.isfile(ko))
        self.assertIn("%s: .comment differs only in a date and time of "
                      "the build (__DATE__, __TIME__), which no code "
                      "reads" % os.path.join(d, "mod_main.o"), log)

        text = ("static const char kpb_stamp[] __attribute__((used)) = "
                "__DATE__ \" \" __TIME__;\n")
        d, margs = dated("rodata", text, "86400")
        with self.assertRaisesRegex(
                build.BuildError, r"mod_main\.o differs from what its "
                r"source gives with the commands of this make only in a "
                r"date and time of its build \(\.rodata\S*, __DATE__ or "
                r"__TIME__\): build the module with SOURCE_DATE_EPOCH "
                r"set, and the patch with the same value"):
            self.ext_build(module_dir=[d], module_make_arg=margs)
        with mock.patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "86400"}):
            ko, log = self.ext_build(module_dir=[d], module_make_arg=margs)
        self.assertNotIn("date and time", log)
        # Without one of its own, every compile of a run has the same.
        d, margs = dated("epoch", text, build.EPOCH)
        ko, log = self.ext_build(module_dir=[d], module_make_arg=margs)
        self.assertNotIn("date and time", log)
        self.assertEqual(
            sorted(f["name"] for f in self.report(ko)["patched_functions"]),
            ["mod_helper", "mod_run"])

    def test_sysdir_is_given(self):
        # No argument for the module's make: it gets the tree's sys.
        with mock.patch.object(build, "discover_external",
                               wraps=build.discover_external) as d:
            # The flags differ from those of its build (/kpb/sys), which
            # this fake compiler does not mind.
            self.ext_build(module_make_arg=None)
        self.assertEqual(d.call_args[0][4],
                         ["SYSDIR=" + os.path.join(self.srcdir, "sys")])
        with mock.patch.object(build, "discover_external",
                               wraps=build.discover_external) as d:
            self.ext_build(module_make_arg=["X=1", "SYSDIR=/kpb/sys"])
        self.assertEqual(d.call_args[0][4], ["X=1", "SYSDIR=/kpb/sys"])

    def test_the_module_as_it_was_built(self):
        """With other arguments than its build had, the module's make
        compiles other code: the tool compares before it trusts it."""
        other = self.margs + ["KPB_EXT_FLAGS=-fomit-frame-pointer"]
        with self.assertRaisesRegex(
                build.BuildError, r"mod_main\.o is not what its source "
                r"gives with the commands of this make \(.*\.text.* "
                r"differs?\): rebuild the module, or give the arguments "
                r"its make was given \(--module-make-arg\)"):
            self.ext_build(module_make_arg=other)
        # Told not to look, it builds what it is given.
        ko, log = self.ext_build(module_make_arg=other,
                                 skip_build_check=True)
        self.assertTrue(os.path.isfile(ko))
        # The same arguments, the same code.
        self.assertEqual(build.same_code(
            os.path.join(self.ext, "mod_main.o"),
            os.path.join(self.ext, "mod_main.o")), [])
        self.assertTrue(build.same_code(
            os.path.join(self.ext, "mod_main.o"),
            os.path.join(self.ext, "mod_util.o")))

    def test_two_directories(self):
        dirs = [os.path.join(self.root, n) for n in ("one", "two")]
        with self.assertRaisesRegex(build.BuildError, "several "
                                    "--module-dir: say with --module-src"):
            self.ext_build(module_dir=dirs, patches=[self.rootpatch])
        ko, log = self.ext_build(module_dir=dirs, module_src=self.root,
                                 patches=[self.rootpatch])
        rep = self.report(ko)
        # The patch is for the first; the second is asked and has
        # nothing to say.
        self.assertEqual([m["name"] for m in rep["modules"]], ["one.ko"])
        self.assertEqual({f["object"] for f in rep["patched_functions"]},
                         {"one.ko"})

    def test_refusals(self):
        for kw in ({"module_make_arg": ["A=b"]}, {"module_src": self.ext},
                   {"kernel_patch": [self.kpatch]}):
            with self.assertRaisesRegex(build.BuildError, "--module-make-arg, "
                                        "--module-src and --kernel-patch go "
                                        "with --module-dir"):
                self.ext_build(module_dir=None, **dict(
                    {"module_make_arg": None, "module_src": None}, **kw))
        for kw in ({}, {"module_dir": None}):
            with self.assertRaisesRegex(build.BuildError, "--kernel-strip "
                                        "goes with --kernel-patch"):
                self.ext_build(kernel_strip=1, **kw)
        with self.assertRaisesRegex(build.BuildError, "a patch for a module "
                                    "cannot be built with --buildpatch"):
            self.ext_build(buildpatch="auto")
        self.side.stop()
        try:
            with self.assertRaisesRegex(build.BuildError, "needs a kernel "
                                        "with 'options LIVEPATCH'"):
                self.ext_build()
        finally:
            self.side.start()
        # A patch for the kernel's tree is not one for these sources.
        with self.assertRaisesRegex(build.BuildError, "patch"):
            self.ext_build(patches=[self.patch])
        # Not built in meta mode; asked for it by name.
        with self.assertRaisesRegex(
                build.BuildError, "--commands meta: the module in %s was "
                "not built in meta mode" % self.ext):
            self.ext_build(commands="meta")
        # A file of the directory that no object is made from.
        other = os.path.join(self.ext, "README")
        with open(other, "w") as fh:
            fh.write("one\n")
        patch = os.path.join(self.tmp, "readme.patch")
        with open(patch, "w") as fh:
            fh.write("--- a/README\n+++ b/README\n@@ -1 +1 @@\n-one\n"
                     "+two\n")
        try:
            with self.assertRaisesRegex(
                    build.BuildError, "make -n reports nothing to rebuild "
                    "when README changes; "
                    "is %s the build directory of these sources, and are "
                    "the arguments of its make the same" % self.ext):
                self.ext_build(patches=[patch])
        finally:
            os.unlink(other)

    def functions(self, ko):
        return sorted((f["name"], f["sympos"], f["object"])
                      for f in self.report(ko)["patched_functions"])

    def test_with_the_kernel(self):
        """One patch module from a patch for the kernel's tree and one
        for the sources of the module (--kernel-patch)."""
        alone, _log = self.ext_build()
        kernel, _log = self.build(patches=[self.kpatch], name="fix_kern")
        ko, log = self.ext_build(kernel_patch=[self.kpatch])
        self.assertIn("comparing what is built with what the original "
                      "sources give now", log)
        self.assertNotIn("change no object of", log)
        want = sorted(self.functions(alone) + self.functions(kernel))
        self.assertEqual(self.functions(ko), want)
        self.assertEqual({o for _n, _p, o in want}, {"kernel", "extdemo.ko"})
        self.assertEqual([m["name"] for m in self.report(ko)["modules"]],
                         ["extdemo.ko"])
        pm = module.PatchModule(ko)
        self.assertEqual(len(pm.sets), 1)
        self.assertEqual({f["old_obj"] for f in pm.sets[0]["funcs"]},
                         {"kernel", "extdemo.ko"})
        # The strip count of the kernel's patch is its own.
        ko, _log = self.ext_build(kernel_patch=[self.kpatch],
                                  kernel_strip=1, strip=1)
        self.assertEqual(self.functions(ko), want)
        with self.assertRaisesRegex(build.BuildError, "patch"):
            self.ext_build(kernel_patch=[self.kpatch], kernel_strip=0)
        # A patch for the module's sources is not one for the tree.
        with self.assertRaisesRegex(build.BuildError, "patch"):
            self.ext_build(kernel_patch=[self.extpatch])
        # The patch for the tree may change a module built with the
        # kernel too.
        ko, _log = self.ext_build(kernel_patch=[self.kpatch, self.patch])
        self.assertEqual([m["name"] for m in self.report(ko)["modules"]],
                         ["demo.ko", "extdemo.ko"])
        self.assertEqual({o for _n, _p, o in self.functions(ko)},
                         {"kernel", "demo.ko", "extdemo.ko"})

    def test_a_header_of_the_tree(self):
        """The module's make is asked about the files of the patch for
        the kernel's tree too: the module may read one of them."""
        sysdir = os.path.join(self.srcdir, "sys")
        hdr = os.path.join(sysdir, "kpb_scale.h")
        with open(hdr, "w") as fh:
            fh.write("#define KPB_SCALE 3\n")
        self.addCleanup(os.unlink, hdr)
        d = os.path.join(self.tmp, "port", "work", "hdrmod-1.0")
        external_module(d, "hdrmod", sysdir=sysdir, header="kpb_scale.h")
        patch = os.path.join(self.tmp, "scale.patch")
        with open(patch, "w") as fh:
            fh.write("--- a/sys/kpb_scale.h\n+++ b/sys/kpb_scale.h\n"
                     "@@ -1 +1 @@\n-#define KPB_SCALE 3\n"
                     "+#define KPB_SCALE 5\n")
        st = os.stat(hdr)
        ko, log = self.ext_build(module_dir=[d], module_make_arg=None,
                                 kernel_patch=[patch, self.kpatch])
        self.assertEqual(
            [f for f in self.functions(ko) if f[2] != "kernel"],
            [("mod_hdr", 0, "hdrmod.ko"), ("mod_helper", 0, "hdrmod.ko"),
             ("mod_run", 0, "hdrmod.ko")])
        self.assertIn(("demo_handler", 0, "kernel"), self.functions(ko))
        # Nothing of the kernel reads the header: its side is empty, and
        # the header is as it was.
        ko, log = self.ext_build(module_dir=[d], module_make_arg=None,
                                 kernel_patch=[patch])
        self.assertIn("note: the patches change no object of the kernel "
                      "build (%s)\n" % self.objdir, log)
        self.assertEqual(self.functions(ko), [
            ("mod_hdr", 0, "hdrmod.ko"), ("mod_helper", 0, "hdrmod.ko"),
            ("mod_run", 0, "hdrmod.ko")])
        with open(hdr) as fh:
            self.assertEqual(fh.read(), "#define KPB_SCALE 3\n")
        self.assertEqual(os.stat(hdr).st_mtime_ns, st.st_mtime_ns)

    def test_with_the_kernel_one_side_only(self):
        ko, log = self.ext_build(kernel_patch=[self.kpatch],
                                 only=["kernel"])
        self.assertIn("note: mod_main.o of extdemo.ko left out (--only)",
                      log)
        self.assertEqual({o for _n, _p, o in self.functions(ko)},
                         {"kernel"})
        self.assertNotIn("comparing the module's objects", log)
        ko, log = self.ext_build(kernel_patch=[self.kpatch],
                                 only=["extdemo.ko"])
        self.assertEqual({o for _n, _p, o in self.functions(ko)},
                         {"extdemo.ko"})
        # A file of the tree that nothing is made from: the build says
        # which side has nothing, and goes on with the other.
        other = os.path.join(self.srcdir, "sys", "kern", "NOTES")
        with open(other, "w") as fh:
            fh.write("one\n")
        patch = os.path.join(self.tmp, "notes.patch")
        with open(patch, "w") as fh:
            fh.write("--- a/sys/kern/NOTES\n+++ b/sys/kern/NOTES\n"
                     "@@ -1 +1 @@\n-one\n+two\n")
        try:
            ko, log = self.ext_build(kernel_patch=[patch])
            self.assertIn("note: the patches change no object of the "
                          "kernel build (%s)\n" % self.objdir, log)
            self.assertEqual({o for _n, _p, o in self.functions(ko)},
                             {"extdemo.ko"})
            readme = os.path.join(self.ext, "README")
            with open(readme, "w") as fh:
                fh.write("one\n")
            mpatch = os.path.join(self.tmp, "readme2.patch")
            with open(mpatch, "w") as fh:
                fh.write("--- a/README\n+++ b/README\n@@ -1 +1 @@\n-one\n"
                         "+two\n")
            try:
                ko, log = self.ext_build(patches=[mpatch],
                                         kernel_patch=[self.kpatch])
                self.assertIn("note: the patches change no object of the "
                              "modules (%s)\n" % self.ext, log)
                self.assertEqual({o for _n, _p, o in self.functions(ko)},
                                 {"kernel"})
                with self.assertRaisesRegex(
                        build.BuildError, "make -n reports nothing to "
                        "rebuild when sys/kern/NOTES, README changes; "
                        "are %s and %s the build directories of "
                        "this tree and of the module's sources, and are "
                        "the arguments of the module's make the same" %
                        (self.objdir, self.ext)):
                    self.ext_build(patches=[mpatch], kernel_patch=[patch])
            finally:
                os.unlink(readme)
        finally:
            os.unlink(other)

    def test_meta_files(self):
        # A module built in meta mode: its meta files give the commands,
        # and its make is asked only where the objects are.
        d = os.path.join(self.tmp, "port", "work", "metamod-1.0")
        ko = external_module(d, "metamod")
        external_metas(d, "metamod")
        no_asking = os.path.join(self.tmp, "make-no-n")
        with open(no_asking, "w") as fh:
            fh.write(tb.NO_ASKING % FAKEMAKE)
        os.chmod(no_asking, 0o755)
        patch = external_patch(os.path.join(self.tmp, "meta.patch"))
        got, log = self.ext_build(module_dir=[d], patches=[patch],
                                  commands="meta", make=no_asking)
        self.assertIn("compile commands from the meta files of %s\n" % d,
                      log)
        asked, log = self.ext_build(module_dir=[d], patches=[patch],
                                    commands="make")
        self.assertNotIn("meta files", log)
        with open(got, "rb") as a, open(asked, "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertEqual(self.report(got)["modules"][0]["name"],
                         os.path.basename(ko))
        # With a patch for the kernel's tree each build is asked for
        # itself: this kernel was not built in meta mode.
        both, log = self.ext_build(module_dir=[d], patches=[patch],
                                   kernel_patch=[self.kpatch])
        self.assertIn("compile commands from the meta files of %s\n" % d,
                      log)
        self.assertNotIn("meta files of %s\n" % self.objdir, log)
        self.assertEqual({o for _n, _p, o in self.functions(both)},
                         {"kernel", "metamod.ko"})
        with self.assertRaisesRegex(
                build.BuildError, "--commands meta: %s has no meta files" %
                self.objdir):
            self.ext_build(module_dir=[d], patches=[patch],
                           kernel_patch=[self.kpatch], commands="meta")

    def test_command_line(self):
        w = self.work()
        rc, _out, err = main(
            "build", "-s", self.srcdir, "-d", self.objdir, "-n", "fix_cli",
            "-w", os.path.join(w, "work"), "-O", os.path.join(w, "out"),
            "--make", FAKEMAKE, "--module-dir", self.ext,
            "--module-make-arg", "SYSDIR=/kpb/sys", self.extpatch)
        self.assertEqual(rc, 0, err)
        self.assertIn("note:   extdemo.ko is patched while it is loaded",
                      err)
        self.assertTrue(os.path.exists(os.path.join(w, "out",
                                                    "fix_cli.ko")))
        # And with a patch for the kernel's tree in the same module.
        rc, _out, err = main(
            "build", "-s", self.srcdir, "-d", self.objdir, "-n", "fix_both",
            "-w", os.path.join(w, "work2"), "-O", os.path.join(w, "out"),
            "--make", FAKEMAKE, "--module-dir", self.ext,
            "--module-make-arg", "SYSDIR=/kpb/sys", "--kernel-patch",
            self.kpatch, "--kernel-strip", "1", self.extpatch)
        self.assertEqual(rc, 0, err)
        rc, out, _err = main("inspect", "--kernel", self.kernel, "--target",
                             self.extko, os.path.join(w, "out",
                                                      "fix_both.ko"))
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"func  mod_helper #0 = extdemo\.ko\+0x")
        self.assertRegex(out, r"func  demo_handler #\d+ = (kernel\+)?0x")


class ModulePiecesTest(unittest.TestCase):
    """What needs no compiler."""

    LINE = ('cd /usr/src/sys/modules; MAKEOBJDIRPREFIX=/usr/obj/usr/src/'
            'amd64.amd64/sys/GENERIC/modules KMODDIR=/boot/kernel '
            'MODULES_EXTRA="" MODULES_OVERRIDE="cc/cc_dctcp" DEBUG_FLAGS="-g" '
            '__MPATH="/usr/src/sys/a_if.m /usr/src/sys/b_if.m" '
            'SYSDIR="/usr/src/sys" MODULE_TIED=yes /usr/obj/bin/bmake  all')

    def test_submake(self):
        d, env, argv = build.submake(self.LINE, "/usr/obj/k")
        self.assertEqual(d, "/usr/src/sys/modules")
        self.assertEqual(argv, ["/usr/obj/bin/bmake", "all"])
        self.assertEqual(env["MAKEOBJDIRPREFIX"],
                         "/usr/obj/usr/src/amd64.amd64/sys/GENERIC/modules")
        self.assertEqual(env["MODULES_EXTRA"], "")
        self.assertEqual(env["__MPATH"],
                         "/usr/src/sys/a_if.m /usr/src/sys/b_if.m")
        for line in ("cc -c -O2 x.c", "MAKE=make sh newvers.sh GENERIC",
                     "MAKEOBJDIRPREFIX=/x", "", "echo 'unbalanced"):
            self.assertIsNone(build.submake(line, "/o"), line)

    def test_discover_modules_reads_the_second_make(self):
        tmp = tempfile.mkdtemp(prefix="kpb-modp.")
        self.addCleanup(shutil.rmtree, tmp)
        objdir = os.path.join(tmp, "obj")
        prefix = os.path.join(objdir, "modules")
        top = os.path.join(tmp, "src", "sys", "modules")
        mobj = prefix + os.path.join(top, "cc", "cc_dctcp")
        os.makedirs(mobj)
        os.makedirs(prefix + os.path.join(top, "empty"))
        with open(os.path.join(mobj, "cc_dctcp.ko"), "w"):
            pass
        line = "cd %s; MAKEOBJDIRPREFIX=%s KMODDIR=/boot/kernel bmake  all" % (
            top, prefix)
        second = "\n".join([
            "===> cc (all)",
            "===> cc/cc_dctcp (all)",
            "cc -O2 -DKLD_MODULE -I. -c /s/netinet/cc/cc_dctcp.c "
            "-o cc_dctcp.o",
            "ld -r -o cc_dctcp.ko.full cc_dctcp.o",
            "===> empty (all)",
            "ld -r -o empty.ko.full empty.o",
        ])
        calls = []

        def run(argv, cwd=None, env=None, capture=False):
            calls.append((argv, cwd, env.get("MAKEOBJDIRPREFIX")))
            return second if argv[-1] == "-n" and len(calls) > 1 else \
                "cc -c vers.c\n%s\n" % line
        with mock.patch.object(build, "run", run):
            cmds = build.discover_modules(objdir, {"PATH": "/bin"},
                                          ["bmake", "-m", "/mk"])
        self.assertEqual(calls, [
            (["bmake", "-m", "/mk", "-n", "modules-all"], objdir, None),
            (["bmake", "all", "-n"], top, prefix)])
        key = os.path.relpath(os.path.join(mobj, "cc_dctcp.o"), objdir)
        self.assertEqual(list(cmds), [key])
        self.assertEqual(cmds[key].cwd, mobj)
        self.assertEqual(cmds[key].target, "cc_dctcp.ko")
        # Two modules in one directory: no telling which.
        with open(os.path.join(mobj, "second.ko"), "w"):
            pass
        with mock.patch.object(build, "run", run), \
                self.assertRaisesRegex(build.BuildError, "2 modules in"):
            del calls[:]
            build.discover_modules(objdir, {})

    def test_output_names(self):
        cmds = [build.CompileCmd("/s/a/x.c", "x.o", []),
                build.CompileCmd("/s/b/x.c", "modules/s/m/x.o", []),
                build.CompileCmd("/s/b/y.c", "modules/s/m/y.o", []),
                build.CompileCmd("/s/c/x.c", "modules/s/n/x.o", [])]
        self.assertEqual(build.output_names(cmds), {
            "x.o": "x.o", "modules/s/m/x.o": "1_x.o",
            "modules/s/m/y.o": "y.o", "modules/s/n/x.o": "3_x.o"})

    def test_records_name_their_object(self):
        target = types.SimpleNamespace(name="foo.ko",
                                       func_id=lambda: (12, 0x8AE9DCB7))
        obj = "foo.ko"
        ex = types.SimpleNamespace(
            srcfile="x.c", out_path="/w/kpb_tu0.o", target=target,
            funcs=[extract.PatchedFunc("f", "__kpb_new_0_f", 2, "x.c",
                                       True, obj)],
            relocs=[extract.LocalReloc("__kpb_0_v", "v", 1, "x.c", obj),
                    extract.LocalReloc("__kpb_0_k", "k", 0, "x.c")])
        self.assertEqual(module.targets_of([ex, ex]),
                         [("foo.ko", 12, 0x8AE9DCB7)])
        text = module.render_meta_c("p", [ex], bytes(20))
        self.assertIn('\t{ __kpb_new_0_f, "f", "foo.ko", 2, 1 },', text)
        self.assertIn('\t{ "v", "foo.ko", 1, 1 },\t/* 0: __kpb_0_v */', text)
        self.assertIn('\t{ "k", "kernel", 0, 1 },\t/* 1: __kpb_0_k */', text)
        self.assertIn('\t{ "foo.ko", 12, 0x8ae9dcb7 },\n\t{ 0, 0, 0 },', text)
        # A record for a module without its image, and too many modules.
        ex.target = None
        with self.assertRaisesRegex(module.ModuleError,
                                    "no module image for 'foo.ko'"):
            module.render_meta_c("p", [ex], bytes(20))
        many = [types.SimpleNamespace(
            srcfile="x.c", out_path="/w/o", funcs=[], relocs=[],
            target=types.SimpleNamespace(name="m%d.ko" % i,
                                         func_id=lambda: (1, 1)))
            for i in range(module.MAX_OBJS + 1)]
        with self.assertRaisesRegex(module.ModuleError, "65 modules"):
            module.render_meta_c("p", many, bytes(20))
        # A patch for the kernel alone has no list, and exports none.
        ex.funcs[0].obj = ex.relocs[0].obj = extract.KERNEL
        self.assertNotIn(module.OBJS_SYMBOL,
                         module.render_meta_c("p", [ex], bytes(20)))
        self.assertIn("EXPORT_SYMS=\tkpatch_info\n",
                      module.render_makefile("p", ["/w/o"], "/usr/src", "f"))
        self.assertIn("EXPORT_SYMS=\tkpatch_info livepatch_objs\n",
                      module.render_makefile("p", ["/w/o"], "/usr/src", "f",
                                             (), True))

    def test_module_hook_records(self):
        def ex_for(*names):
            return [types.SimpleNamespace(
                srcfile="x.c", out_path="/w/o%d" % i,
                funcs=[extract.PatchedFunc("f", "__kpb_new_%d_f" % i, 0,
                                           "x.c", True, name)],
                relocs=[],
                target=types.SimpleNamespace(name=name,
                                             func_id=lambda: (1, 1)))
                for i, name in enumerate(names)]

        text = module.render_meta_c("p", ex_for("foo.ko", "bar.ko"),
                                    bytes(20), obj_hooks={
            "foo.ko": {"coming": "up", "going": "down"},
            "bar.ko": {"going": "down"}})
        # One declaration for a function used twice; the modules in
        # the order of their names.
        self.assertEqual(text.count("void down(struct linker_file *);"), 1)
        self.assertIn("void up(struct linker_file *);", text)
        self.assertNotIn(module.OBJCHECKS_SYMBOL, text)
        self.assertRegex(text, r'struct kpb_objhook livepatch_objhooks\[\] '
                               r'.*"\.kpatch\.objhooks".* = \{\n'
                               r'\t\{ "p", "bar\.ko", 0, down \},\n'
                               r'\t\{ "p", "foo\.ko", up, down \},\n'
                               r'\t\{ 0, 0, 0, 0 \},\n\};\n')
        self.assertIn("_Static_assert(sizeof(struct kpb_objhook) == 32",
                      text)
        self.assertNotIn(module.OBJHOOKS_SYMBOL,
                         module.render_meta_c("p", ex_for("foo.ko"),
                                              bytes(20)))
        # Those that can refuse, one module with both kinds.
        text = module.render_meta_c("p", ex_for("foo.ko", "bar.ko"),
                                    bytes(20), obj_hooks={
            "foo.ko": {"check": "ask", "cancel": "down", "going": "down"},
            "bar.ko": {"check": "ask"}})
        self.assertEqual(text.count("int ask(struct linker_file *);"), 1)
        self.assertEqual(text.count("void down(struct linker_file *);"), 1)
        self.assertRegex(text, r'struct kpb_objcheck livepatch_objchecks\[\] '
                               r'.*"\.kpatch\.objchecks".* = \{\n'
                               r'\t\{ "p", "bar\.ko", ask, 0 \},\n'
                               r'\t\{ "p", "foo\.ko", ask, down \},\n'
                               r'\t\{ 0, 0, 0, 0 \},\n\};\n')
        self.assertRegex(text, r'struct kpb_objhook livepatch_objhooks\[\] '
                               r'.* = \{\n\t\{ "p", "foo\.ko", 0, down \},\n'
                               r'\t\{ 0, 0, 0, 0 \},\n\};\n')
        for hooks, why in (
                ({"baz.ko": {"coming": "up"}},
                 "hooks for baz.ko, which is not a module the patch "
                 "changes"),
                ({"kernel": {"coming": "up"}}, "hooks for kernel, which is "
                 "not a module"),
                ({"foo.ko": {"coming": "1up"}},
                 "invalid name of a hook function for foo.ko: '1up'"),
                ({"foo.ko": {"going": "a b"}}, "invalid name of a hook"),
                ({"foo.ko": {}}, "no hook function for foo.ko"),
                ({"foo.ko": {"cancel": "undo"}},
                 "the hook undo for foo.ko is for what a check has made, "
                 "and there is none"),
                ({"foo.ko": {"check": "f", "going": "f"}},
                 "the hook f cannot be both one that refuses and one that "
                 "does not"),
                ({"foo.ko": {"coming": None, "going": ""}},
                 "no hook function for foo.ko")):
            with self.assertRaisesRegex(module.ModuleError, why):
                module.render_meta_c("p", ex_for("foo.ko"), bytes(20),
                                     obj_hooks=hooks)
        self.assertIn("EXPORT_SYMS=\tkpatch_info livepatch_objs "
                      "livepatch_objhooks\n",
                      module.render_makefile("p", ["/w/o"], "/usr/src", "f",
                                             (), True, obj_hooks=[
                                                 module.OBJHOOKS_SYMBOL]))
        self.assertIn("EXPORT_SYMS=\tkpatch_info livepatch_objs "
                      "livepatch_replaces livepatch_objhooks\n",
                      module.render_makefile("p", ["/w/o"], "/usr/src", "f",
                                             (), True, True,
                                             [module.OBJHOOKS_SYMBOL]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
