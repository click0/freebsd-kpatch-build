"""test_vmscripts.py — the VM scripts of tests/realkernel and their parser (kpatch-build)

tools/vmtest/vm.py expands @include (each file once per run) and collects
@module lines; run-cycle.sh builds the modules a script declares.  Checks
the parser and that every script in tests/realkernel is consistent: one
boot per suite, every declared patch exists, every module a script loads
is declared.  @fuzz lines ask run-cycle.sh for damaged copies of a module
(tests/fuzz/, where the script that uses them is checked).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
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
            self.assertEqual(len(reboots), 1, name)     # boots exactly once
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
                          "cumulative"])
        items, mods = vm.parse_script(os.path.join(RK, "suite-upstream.vm"))
        self.assertEqual([m[0] for m in mods], ["hostname_tag"])
        files = {label.split(":")[0] for label, _ in items}
        self.assertEqual(files, {"boot.vm", "hostname.vm",
                                 "stress-upstream.vm"})


if __name__ == "__main__":
    unittest.main()
