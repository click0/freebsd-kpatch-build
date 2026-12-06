"""test_vmscripts.py — the VM scripts of tests/realkernel and their parser (kpatch-build)

tools/vmtest/vm.py expands @include (each file once per run) and collects
@module lines; run-cycle.sh builds the modules a script declares.  Checks
the parser and that every script in tests/realkernel is consistent: one
boot per suite, every declared patch exists, every module a script loads
is declared.  @fuzz lines ask run-cycle.sh for damaged copies of a module
(fuzzmod.py); tools/vmtest/fuzz-guest.sh, which loads them in the guest,
is run here against stand-ins for kldload(8), kldunload(8) and sysctl(8).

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
            declared = {m for m, p in mods}
            for m, p in mods:
                self.assertTrue(os.path.isfile(p), (name, p))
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

    def test_fuzz_script(self):
        fuzz = []
        items, mods = vm.parse_script(os.path.join(RK, "fuzz.vm"), fuzz=fuzz)
        declared = [m for m, _p in mods]
        self.assertEqual(declared, ["hostname_tag", "nanosleep_edom"])
        self.assertEqual([f[0] for f in fuzz], declared)
        lines = [line for _label, line in items]
        for name, _count, _seed in fuzz:
            # the mutants of each module are run, with room to finish
            run = [i for i, line in enumerate(lines)
                   if "fuzz-guest.sh /mnt/fuzz/%s %s " % (name, name) in line]
            self.assertEqual(len(run), 1, name)
            self.assertRegex(lines[run[0] - 1], r"^@timeout \d{4}$")
            self.assertEqual(lines[run[0] + 1], "@expect-rc 0")
            self.assertRegex(lines[run[0] + 2],
                             r"^@expect FUZZ: %s: .* 0 bad$" % name)
        # No other script asks for mutants: the suites stay short.
        for name in scripts():
            if name != "fuzz.vm":
                fuzz = []
                vm.parse_script(os.path.join(RK, name), fuzz=fuzz)
                self.assertEqual(fuzz, [], name)

    def test_suites(self):
        _, mods = vm.parse_script(os.path.join(RK, "suite.vm"))
        self.assertEqual([m for m, _ in mods],
                         ["hostname_tag", "nanosleep_edom"])
        items, mods = vm.parse_script(os.path.join(RK, "suite-upstream.vm"))
        self.assertEqual([m for m, _ in mods], ["hostname_tag"])
        files = {label.split(":")[0] for label, _ in items}
        self.assertEqual(files, {"boot.vm", "hostname.vm",
                                 "stress-upstream.vm"})


STUBS = {
    "kldload": """#!/bin/sh
echo "kldload $(basename "$1")" >> "$STATE/log"
grep -q refuse "$1" && { echo "kldload: cannot load $1" >&2; exit 1; }
cp "$1" "$STATE/current"
""",
    "kldunload": """#!/bin/sh
echo "kldunload $1" >> "$STATE/log"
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
esac
exit 0
""",
}


class FuzzGuestTest(unittest.TestCase):
    """tools/vmtest/fuzz-guest.sh, with stand-ins for the guest's tools:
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

    def run_guest(self, mutants, check=None):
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
        argv = ["sh", os.path.join(ROOT, "tools", "vmtest", "fuzz-guest.sh"),
                self.dir, "demo"] + ([check] if check else [])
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
            "sysctl kern.patch.demo.enable=1",
            "sysctl kern.patch.demo.enable=0", "kldunload e0001.ko",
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


if __name__ == "__main__":
    unittest.main()
