"""test_vmscripts.py — the VM scripts of tests/realkernel and their parser (kpatch-build)

tools/vmtest/vm.py expands @include (each file once per run) and collects
@module lines; run-cycle.sh builds the modules a script declares.  Checks
the parser and that every script in tests/realkernel is consistent: one
boot per suite, every declared patch exists, every module a script loads
is declared.  @fuzz lines ask run-cycle.sh for damaged copies of a module
(tests/fuzz/, where the script that uses them is checked).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RK = os.path.join(HERE, "realkernel")
sys.path.insert(0, os.path.join(ROOT, "tools", "vmtest"))

import relaxko  # noqa: E402
import vm  # noqa: E402


def scripts():
    return sorted(f for f in os.listdir(RK) if f.endswith(".vm"))


class VmScriptsTest(unittest.TestCase):

    def test_include_once_and_modules(self):
        tmp = tempfile.mkdtemp(prefix="kpb-vm.")
        try:
            files = {
                "boot.vm": "echo boot\n@reboot\n",
                "a.vm": "@module a_tag a.patch\n@include boot.vm\necho a\n",
                "b.vm": "# comment\n@module a_tag a.patch\n"
                        "@module b_tag sub/b.patch\n@include boot.vm\n"
                        "echo b\n",
                "all.vm": "@include a.vm\n@include b.vm\n@include a.vm\n",
            }
            for name, text in files.items():
                with open(os.path.join(tmp, name), "w") as f:
                    f.write(text)
            items, mods = vm.parse_script(os.path.join(tmp, "all.vm"))
            self.assertEqual(items, [("boot.vm:1", "echo boot"),
                                     ("boot.vm:2", "@reboot"),
                                     ("a.vm:3", "echo a"),
                                     ("b.vm:5", "echo b")])
            self.assertEqual(mods, [("a_tag", os.path.join(tmp, "a.patch")),
                                    ("b_tag",
                                     os.path.join(tmp, "sub", "b.patch"))])
            # Further words go to 'kpatch-build build'; one that names a
            # file next to the script is that file.
            p = os.path.join(tmp, "c.vm")
            with open(p, "w") as f:
                f.write("@module c_all a.vm --replace --hooks boot.vm "
                        "--pre-patch boot\n@module c_all a.vm --replace "
                        "--hooks boot.vm --pre-patch boot\necho c\n")
            _items, mods = vm.parse_script(p)
            self.assertEqual(mods, [(
                "c_all", os.path.join(tmp, "a.vm"), "--replace", "--hooks",
                os.path.join(tmp, "boot.vm"), "--pre-patch", "boot")])
            res = subprocess.run(
                [sys.executable, os.path.join(ROOT, "tools", "vmtest",
                                              "vm.py"), "--modules", p],
                stdout=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(res.stdout, " ".join(mods[0]) + "\n")
            # One name, one way to build it.
            with open(p, "a") as f:
                f.write("@module c_all a.vm\n")
            with self.assertRaisesRegex(SystemExit, "declared differently"):
                vm.parse_script(p)
            with open(p, "w") as f:
                f.write("@module lonely\n")
            with self.assertRaisesRegex(SystemExit, "expected @module"):
                vm.parse_script(p)
        finally:
            shutil.rmtree(tmp)

    def test_every_script(self):
        for name in scripts():
            path = os.path.join(RK, name)
            with open(path) as f:
                head = f.read(1500)
            self.assertTrue(head.startswith("# %s — " % name), name)
            for field in ("Author: Vladyslav V. Prodan",
                          "Contact: github.com/click0", "Version: ",
                          "Idea: Federico Angelilli"):
                self.assertIn(field, head, name)
            items, mods = vm.parse_script(path)
            reboots = [i for i in items if i[1].strip().startswith("@reboot")]
            # boots exactly once; preload.vm (and the suite with it)
            # twice more, for the loader
            self.assertEqual(len(reboots),
                             3 if name in ("preload.vm", "suite.vm") else 1,
                             name)
            if name == "boot.vm":
                continue
            self.assertTrue(mods, name)
            declared = {m[0] for m in mods}
            for m in mods:
                self.assertTrue(os.path.isfile(m[1]), (name, m[1]))
                # A file among the build arguments exists as well.
                for flag, arg in zip(m[2:], m[3:]):
                    if flag == "--hooks":
                        self.assertTrue(os.path.isfile(arg), (name, arg))
            loaded = set()
            for _, line in items:
                loaded.update(re.findall(r"/mnt/(\w+)\.ko", line))
            self.assertTrue(loaded, name)
            self.assertLessEqual(loaded, declared, name)

    def test_fuzz_and_timeout_lines(self):
        tmp = tempfile.mkdtemp(prefix="kpb-vm.")
        self.addCleanup(shutil.rmtree, tmp, True)

        def script(text):
            p = os.path.join(tmp, "f.vm")
            with open(p, "w") as f:
                f.write(text)
            return p
        fuzz = []
        items, mods = vm.parse_script(script(
            "@module a_tag a.patch\n@fuzz a_tag 50\n@fuzz a_tag 20 7\n"
            "@timeout 900\nsh run.sh\necho done\n"), fuzz=fuzz)
        self.assertEqual(fuzz, [("a_tag", 50, 1), ("a_tag", 20, 7)])
        self.assertEqual(items, [("f.vm:4", "@timeout 900"),
                                 ("f.vm:5", "sh run.sh"),
                                 ("f.vm:6", "echo done")])
        for bad in ("@fuzz a_tag\n", "@fuzz a_tag many\n",
                    "@fuzz a_tag 5 6 7\n", "@fuzz a_tag 5 -1\n",
                    "@timeout\n", "@timeout soon\n", "@timeout 5 6\n"):
            with self.assertRaises(SystemExit, msg=bad):
                vm.parse_script(script(bad))
        # --fuzz and --modules list what run-cycle.sh has to prepare.
        p = script("@module a_tag a.patch\n@fuzz a_tag 50\necho hi\n")
        for flag, want in (("--fuzz", "a_tag 50 1\n"),
                           ("--modules", "a_tag %s\n" %
                            os.path.join(tmp, "a.patch"))):
            res = subprocess.run(
                [sys.executable, os.path.join(ROOT, "tools", "vmtest",
                                              "vm.py"), flag, p],
                stdout=subprocess.PIPE, universal_newlines=True)
            self.assertEqual((res.returncode, res.stdout), (0, want))

    def test_suites(self):
        _, mods = vm.parse_script(os.path.join(RK, "suite.vm"))
        self.assertEqual([m[0] for m in mods],
                         ["hostname_tag", "nanosleep_edom", "shadow_reads",
                          "cumulative", "dctcp_shift", "cc_both"])
        items, mods = vm.parse_script(os.path.join(RK, "suite-upstream.vm"))
        self.assertEqual([m[0] for m in mods], ["hostname_tag"])
        files = {label.split(":")[0] for label, _ in items}
        self.assertEqual(files, {"boot.vm", "hostname.vm",
                                 "stress-upstream.vm"})


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class RelaxModuleTest(unittest.TestCase):
    """tools/vmtest/relaxko.py: a module the kernel loads, from one with
    GOT references."""

    ASM = "\n".join([
        "\t.text", "\t.globl\tf", "\t.type\tf,@function", "f:",
        "\tmovq\tguard@GOTPCREL(%rip), %r14",
        "\tcallq\t*helper@GOTPCREL(%rip)",
        "\tmovq\tother(%rip), %rax",
        "\tretq", "\t.size\tf, .-f", ""])

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-relax.")
        self.addCleanup(shutil.rmtree, self.tmp)

    def build(self, text):
        src = os.path.join(self.tmp, "m.s")
        with open(src, "w") as fh:
            fh.write(text)
        obj = os.path.join(self.tmp, "m.ko")
        subprocess.check_call(["clang", "--target=x86_64-unknown-freebsd14.0",
                               "-c", src, "-o", obj])
        return obj

    def test_got_references_become_direct(self):
        from kpb import elf
        ko = self.build(self.ASM)
        before = elf.ElfFile(ko)
        text = before.section(".text")
        self.assertEqual([r.type for r in before.relas_for(text.index)],
                         [elf.R_X86_64_REX_GOTPCRELX, elf.R_X86_64_GOTPCRELX,
                          elf.R_X86_64_PC32])
        out = os.path.join(self.tmp, "out.ko")
        res = subprocess.run(
            [sys.executable, os.path.join(ROOT, "tools", "vmtest",
                                          "relaxko.py"), ko, out],
            stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("m.ko: 2 GOT reference(s) rewritten", res.stderr)
        after = elf.ElfFile(out)
        relas = after.relas_for(after.section(".text").index)
        self.assertEqual([r.type for r in relas], [elf.R_X86_64_PC32] * 3)
        self.assertEqual([(r.offset, r.sym, r.addend) for r in relas],
                         [(r.offset, r.sym, r.addend)
                          for r in before.relas_for(text.index)])
        code = bytes(after.section(".text").data)
        # mov -> lea into the same register; call *GOT -> addr32 call.
        self.assertEqual(code[:3], b"\x4c\x8d\x35")
        self.assertEqual(code[7:9], b"\x67\xe8")
        self.assertEqual(len(code), text.size)
        self.assertEqual([(s.name, s.value, s.size) for s in after.symbols],
                         [(s.name, s.value, s.size) for s in before.symbols])
        # Nothing else in the file moved.
        with open(ko, "rb") as a, open(out, "rb") as b:
            a, b = a.read(), b.read()
        self.assertEqual(len(a), len(b))
        self.assertEqual(sum(x != y for x, y in zip(a, b)), 5)

    def test_other_modules_are_copied(self):
        ko = self.build("\t.text\n\t.globl\tf\nf:\n\tcallq\thelper\n"
                        "\tretq\n")
        data, count = relaxko.relax(ko)
        with open(ko, "rb") as fh:
            self.assertEqual((data, count), (fh.read(), 0))

    def test_what_it_cannot_do(self):
        # A GOT reference no static linker rewrites either.
        ko = self.build("\t.text\nf:\n\taddq\tguard@GOTPCREL(%rip), "
                        "%rax\n\tretq\n")
        out = os.path.join(self.tmp, "out.ko")
        self.assertEqual(relaxko.main([ko, out]), 1)
        self.assertFalse(os.path.exists(out))
        with open(ko, "w") as fh:
            fh.write("not a module\n")
        self.assertEqual(relaxko.main([ko, out]), 1)
        self.assertEqual(relaxko.main([ko]), 2)


if __name__ == "__main__":
    unittest.main()
