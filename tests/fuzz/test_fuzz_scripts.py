"""test_fuzz_scripts.py — random VM scripts and sources for the helpers (kpatch-build)

tools/vmtest/vm.py on random scripts (includes, @module, @fuzz,
@timeout) and tools/b10-workaround.sh on damaged sources.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
import vm  # noqa: E402


class ScriptFuzzTest(fuzzlib.FuzzCase):

    def test_vm_scripts(self):
        tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, tmp, True)
        parts = ("@include", "@module", "@expect", "@expect-rc", "@reboot",
                 "@fuzz", "@timeout", "7", "-1",
                 "a.vm", "b.vm", "c.vm", "x.patch", "name", "echo hi", "#",
                 " ", "\t", "0", "../a.vm", "@", "\\")

        def generate(rng):
            files = {}
            for name in ("a.vm", "b.vm", "c.vm"):
                files[name] = "\n".join(
                    " ".join(rng.choice(parts)
                             for _ in range(rng.randrange(0, 4)))
                    for _ in range(rng.randrange(0, 8))) + "\n"
            return files

        def run(files):
            for name, text in files.items():
                with open(os.path.join(tmp, name), "w") as fh:
                    fh.write(text)
            fuzz = []
            items, mods = vm.parse_script(os.path.join(tmp, "a.vm"),
                                          fuzz=fuzz)
            for label, line in items:
                self.assertRegex(label, r"^[abc]\.vm:\d+$")
                self.assertFalse(line.strip().startswith(("@include",
                                                          "@module",
                                                          "@fuzz")))
                if line.strip().startswith("@timeout"):
                    self.assertRegex(line.strip(), r"^@timeout\s+\d+$")
            for name, patch in mods:
                self.assertTrue(name and os.path.isabs(patch))
            for name, count, seed in fuzz:
                self.assertTrue(name and count >= 0 and seed >= 0)
        # A missing include or a malformed @module ends the run with a
        # message (OSError, SystemExit); recursion must not.
        self.campaign("vm script", generate, run, (OSError, SystemExit))

    def test_b10_workaround(self):
        script = os.path.join(fuzzlib.ROOT, "tools", "b10-workaround.sh")
        import test_b10_workaround as tb
        base = tb.SYNTH
        tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, tmp, True)

        def generate(rng):
            lines = base.splitlines()
            for _ in range(rng.randrange(1, 5)):
                pos = rng.randrange(len(lines))
                how = rng.randrange(4)
                if how == 0:
                    del lines[pos]
                elif how == 1:
                    lines.insert(pos, rng.choice(lines))
                elif how == 2:
                    lines[pos] = lines[pos][:rng.randrange(
                        len(lines[pos]) + 1)]
                else:
                    lines[pos] = lines[pos].replace(
                        rng.choice(("kthread_add", "SI_SUB_KLD", "(", ";",
                                    "kpatch_init")), rng.choice(("", "x")))
                if not lines:
                    lines = [""]
            return "\n".join(lines) + "\n"

        def run(text):
            src = os.path.join(tmp, "src")
            path = os.path.join(src, "sys", "kern", "kern_kpatch.c")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)

            def call(*args):
                p = subprocess.run(["sh", script] + list(args),
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT)
                return p.returncode
            present = call("check", path)
            self.assertIn(present, (0, 1))
            rc = call("apply", src)
            self.assertIn(rc, (0, 2))
            with open(path) as fh:
                after = fh.read()
            if rc == 2 or present == 1:
                self.assertEqual(after, text)       # left alone
            else:
                self.assertEqual(call("check", path), 1)    # worked around
                self.assertEqual(after.count("\tkthread_add("),
                                 text.count("\tkthread_add("))
                self.assertEqual(call("apply", src), 0)     # idempotent
                with open(path) as fh:
                    self.assertEqual(fh.read(), after)
        self.campaign("b10", generate, run, (), n=max(1, fuzzlib.N // 10))


if __name__ == "__main__":
    unittest.main()
