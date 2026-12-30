"""test_vmscripts.py — the VM scripts of tests/realkernel and their parser (kpatch-build)

tools/vmtest/vm.py expands @include (each file once per run) and collects
@module lines; run-cycle.sh builds the modules a script declares.  Checks
the parser and that every script in tests/realkernel is consistent: one
boot per suite, every declared patch exists, every module a script loads
is declared.  @fuzz lines ask run-cycle.sh for damaged copies of a module
(tests/fuzz/, where the script that uses them is checked).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import contextlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RK = os.path.join(HERE, "realkernel")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools", "vmtest"))

import relaxko  # noqa: E402
import vm  # noqa: E402
from kpb import diff, elf, x86  # noqa: E402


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
            # The directory of a module built outside the kernel
            # build, after its option only.
            os.mkdir(os.path.join(tmp, "sub"))
            with open(p, "w") as f:
                f.write("@module d_ext a.patch --module-dir sub "
                        "--only sub\n")
            _items, mods = vm.parse_script(p)
            self.assertEqual(mods, [(
                "d_ext", os.path.join(tmp, "a.patch"), "--module-dir",
                os.path.join(tmp, "sub"), "--only", "sub")])
            with open(p, "w") as f:
                f.write("@module c_all a.vm --replace "
                        "--hooks boot.vm --pre-patch boot\necho c\n")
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
                head = f.read(2500)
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
                             3 if name in ("preload.vm", "suite.vm",
                                           "suite-arm64.vm") else 1,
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
                    if flag == "--module-dir":
                        # The module's sources, or a SOURCE file that
                        # says where those of a port's module are.
                        self.assertTrue(any(os.path.isfile(
                            os.path.join(arg, f))
                            for f in ("Makefile", "SOURCE")), (name, arg))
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
            "@timeout 900\n@nmi 200\nsh run.sh\n@mce 30\necho done\n"),
            fuzz=fuzz)
        self.assertEqual(fuzz, [("a_tag", 50, 1), ("a_tag", 20, 7)])
        self.assertEqual(items, [("f.vm:4", "@timeout 900"),
                                 ("f.vm:5", "@nmi 200"),
                                 ("f.vm:6", "sh run.sh"),
                                 ("f.vm:7", "@mce 30"),
                                 ("f.vm:8", "echo done")])
        for bad in ("@fuzz a_tag\n", "@fuzz a_tag many\n",
                    "@fuzz a_tag 5 6 7\n", "@fuzz a_tag 5 -1\n",
                    "@timeout\n", "@timeout soon\n", "@timeout 5 6\n",
                    "@nmi\n", "@nmi 0\n", "@nmi often\n", "@nmi 5 6\n",
                    "@mce\n", "@mce 0\n", "@mce often\n", "@mce 5 6\n",
                    # one sender for a command
                    "@nmi 5\n@mce 5\necho\n",
                    "@mce 5\n@timeout 9\n@nmi 5\necho\n"):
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
                         ["hostname_tag", "sysctl_one", "sysctl_two",
                          "fail_name", "nanosleep_edom", "loadav_often",
                          "shadow_reads",
                          "shadow_follow", "shadow_dtor", "cumulative",
                          "veto_tag", "only_shadow", "state_one",
                          "state_two", "state_not", "state_dup",
                          "dctcp_shift", "cc_both",
                          "mod_statics", "mod_two", "mod_use", "ext_fix",
                          "ext_both",
                          "re_probe", "mod_hold",
                          "hold_all", "mod_fault", "mod_cold", "pt_cold",
                          "host_nano", "mod_data",
                          "mod_stale", "priv_note",
                          "mod_objhook", "pt_objcheck", "data_two",
                          "data_pt", "vop_short", "mod_methods",
                          "methods_two", "methods_pt", "pci_pnpinfo",
                          "mod_vars", "ip_vars",
                          "mod_own", "kern_set",
                          "mod_keep", "keep_two", "keep_pt", "class_finds",
                          "pt_hold", "pt_all",
                          "pt_two", "pt_back", "pt_forms", "pt_call",
                          "host_pt", "nano_pt", "pt_entry", "req_all", "req_pt",
                          "purge_null", "priv_veto", "own_probes",
                          "nmi_step", "mca_quiet", "nmi_bodies",
                          "bodies_pt"])
        # On arm64 that without what is not there: the functions written
        # with instructions of amd64, a port's driver, NMIs and machine
        # checks.
        amd64 = mods
        items, mods = vm.parse_script(os.path.join(RK, "suite-arm64.vm"))
        self.assertEqual([m[0] for m in amd64
                          if m[0] not in {m[0] for m in mods}],
                         ["re_probe", "pt_back", "pt_forms", "pt_call",
                          "nmi_step", "mca_quiet", "nmi_bodies",
                          "bodies_pt"])
        self.assertEqual([m[0] for m in mods if "--per-thread" in m],
                         ["state_one", "state_two", "pt_cold", "host_nano",
                          "pt_objcheck", "data_pt", "methods_pt", "keep_pt",
                          "pt_hold", "pt_all", "pt_two", "pt_first",
                          "host_pt", "nano_pt", "pt_entry", "req_pt"])
        items, mods = vm.parse_script(os.path.join(RK, "suite-upstream.vm"))
        self.assertEqual([m[0] for m in mods],
                         ["hostname_tag", "loadav_often"])
        files = {label.split(":")[0] for label, _ in items}
        self.assertEqual(files, {"boot.vm", "hostname.vm", "callout.vm",
                                 "stress-upstream.vm"})


class FakeMonitor(threading.Thread):
    """QEMU's QMP socket, as far as vm.Nmis talks to it: answers every
    command, a human-monitor-command with what says() returns for it."""

    def __init__(self, path, says=lambda line: ""):
        threading.Thread.__init__(self, daemon=True)
        self.says = says
        self.got = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(path)
        self.server.listen(1)

    def run(self):
        conn, _ = self.server.accept()
        fh = conn.makefile("rw")
        fh.write(json.dumps({"QMP": {"version": {}}}) + "\n")
        fh.flush()
        for line in fh:
            msg = json.loads(line)
            self.got.append(msg)
            ret = {}
            if msg["execute"] == "human-monitor-command":
                ret = self.says(msg["arguments"]["command-line"])
            # An event comes between; the sender skips it.
            fh.write(json.dumps({"event": "NMI"}) + "\n" +
                     json.dumps({"return": ret}) + "\n")
            fh.flush()
        conn.close()
        self.server.close()


class SenderTest(unittest.TestCase):
    """@nmi and @mce: what vm.Nmis asks of QEMU's monitor."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-qmp.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "qmp")

    def send(self, monitor, *args):
        monitor.start()
        sender = vm.Nmis(self.path, *args)
        sender.start()
        deadline = time.time() + 30
        while sender.sent < 6 and sender.is_alive() and \
                time.time() < deadline:
            time.sleep(0.01)
        sender.stop()
        monitor.join(30)
        return sender

    def test_nmis(self):
        monitor = FakeMonitor(self.path)
        sender = self.send(monitor, 500)
        self.assertIsNone(sender.error)
        self.assertEqual(sender.what, "NMIs")
        self.assertGreaterEqual(sender.sent, 6)
        self.assertEqual(monitor.got[0], {"execute": "qmp_capabilities"})
        self.assertEqual(len(monitor.got), sender.sent + 1)
        self.assertEqual(monitor.got[1:],
                         [{"execute": "inject-nmi"}] * sender.sent)

    def test_machine_checks(self):
        monitor = FakeMonitor(self.path)
        sender = self.send(monitor, 500, 4)
        self.assertIsNone(sender.error)
        self.assertEqual(sender.what, "machine checks")
        self.assertGreaterEqual(sender.sent, 6)
        lines = [m["arguments"]["command-line"] for m in monitor.got[1:]]
        self.assertEqual({m["execute"] for m in monitor.got[1:]},
                         {"human-monitor-command"})
        # One CPU after the other: bank 1, valid and uncorrected but
        # not enabled, a machine check in progress that can be returned
        # from.
        self.assertEqual(lines[:6], [
            "mce %d 1 0xa000000000000000 0x5 0 0" % (i % 4)
            for i in range(6)])
        self.assertEqual(vm.MCE_STATUS, 1 << 63 | 1 << 61)

    JIT = ("Accelerator settings:\r\none-insn-per-tb: off\r\n\r\n"
           "Translation buffer state:\r\n"
           "gen code size       %d/1073577984\r\n"
           "TB count            1542254\r\nTB flush count      9\r\n")

    def test_translated_code(self):
        # Before machine checks: while QEMU's buffer of translated code
        # is more than half full the guest starts programs, which fills
        # it, and QEMU empties it.
        sizes = iter([925397507, 1070000000, 83180739])
        monitor = FakeMonitor(self.path, lambda line: self.JIT % next(sizes))
        monitor.start()
        guest = vm.VM(None, None)
        guest.qmp = self.path
        ran, notes = [], []
        guest.run = lambda cmd, timeout: ran.append(cmd) or (0, "")
        guest.note = notes.append
        guest.settle()
        monitor.join(30)
        self.assertEqual(ran, [vm.SETTLE_COMMAND] * 2)
        self.assertEqual([m["arguments"]["command-line"]
                          for m in monitor.got[1:]], ["info jit"] * 3)
        self.assertEqual(len(notes), 1)
        self.assertIn("86% full", notes[0])

    def test_translated_code_unknown(self):
        # With KVM nothing is translated and the monitor says so: the
        # guest is left alone.  A buffer with room is, too.
        for said in ("TCG disabled\r\n", self.JIT % 83180739, ""):
            path = self.path + str(len(said))
            monitor = FakeMonitor(path, lambda line: said)
            monitor.start()
            guest = vm.VM(None, None)
            guest.qmp = path
            ran = []
            guest.run = lambda cmd, timeout: ran.append(cmd) or (0, "")
            guest.note = ran.append
            guest.settle()
            monitor.join(30)
            self.assertEqual(ran, [], said)

    def test_translated_code_stays(self):
        # A guest whose programs do not fill the buffer: the run goes on
        # after some tries, and the log says so.
        monitor = FakeMonitor(self.path, lambda line: self.JIT % 925397507)
        monitor.start()
        guest = vm.VM(None, None)
        guest.qmp = self.path
        ran, notes = [], []
        guest.run = lambda cmd, timeout: ran.append(cmd) or (0, "")
        guest.note = notes.append
        guest.settle()
        monitor.join(30)
        self.assertEqual(len(ran), vm.SETTLE_ROUNDS)
        self.assertIn("still 86% full", notes[-1])

    def test_what_the_monitor_says(self):
        # QEMU sends no machine check that the guest has not enabled,
        # and says so: the script fails with that.
        monitor = FakeMonitor(self.path, lambda line: (
            "" if line.startswith("mce 0 ") else
            "CPU 1: Uncorrected error reporting disabled for bank 1\r\n"))
        sender = self.send(monitor, 500, 4)
        self.assertEqual(sender.error, "mce: CPU 1: Uncorrected error "
                                       "reporting disabled for bank 1")
        self.assertEqual(sender.sent, 1)


class FakeGuest:
    """What vm.VM types into, in place of the QEMU process: answers the
    patterns its test names and lets the others run out of time."""

    def __init__(self, answers=()):
        self.sent = []
        self.answers = list(answers)
        self.match = None
        self.before = ""
        self.closed = False

    def send(self, text):
        self.sent.append(text)

    def sendline(self, text=""):
        self.sent.append(text + "\n")

    def expect(self, patterns, timeout=None):
        for i, pat in enumerate(patterns):
            pat = getattr(pat, "pattern", pat)
            if pat in self.answers:
                return i
        raise vm.pexpect.TIMEOUT("no answer")

    def isalive(self):
        return not self.closed

    def close(self):
        self.closed = True

    def terminate(self, force=False):
        self.closed = True


class VmConsoleTest(unittest.TestCase):
    """What vm.VM sends to the guest."""

    def machine(self, answers=()):
        self.log = io.StringIO()
        m = vm.VM(None, self.log)
        m.child = FakeGuest(answers)
        return m

    def setUp(self):
        self.pause, vm.PAUSE = vm.PAUSE, 0
        self.err, sys.stderr = sys.stderr, io.StringIO()

    def tearDown(self):
        vm.PAUSE = self.pause
        sys.stderr = self.err

    def test_a_line_goes_in_pieces(self):
        # Less at a time than the guest's console keeps (384 characters).
        self.assertLessEqual(vm.PIECE * 3, 384)
        m = self.machine()
        for n in (0, 1, vm.PIECE - 1, vm.PIECE, vm.PIECE + 1, 1000):
            m.child.sent = []
            line = "".join(chr(ord("a") + i % 26) for i in range(n))
            m.sendline(line)
            self.assertEqual("".join(m.child.sent), line + "\n")
            self.assertTrue(all(0 < len(s) <= vm.PIECE
                                for s in m.child.sent))
        # The longest command of the scripts is one that needs it.
        longest = max(len(line) for name in scripts()
                      for _, line in vm.parse_script(
                          os.path.join(RK, name))[0])
        self.assertGreater(longest, 384 - len("; echo __KPB_RC=$?\n"))

    @unittest.skipIf(vm.pexpect is None, "needs python3-pexpect")
    def test_panic_pattern(self):
        for line in ("panic: NMI", "Fatal trap 12: page fault", "db> "):
            self.assertTrue(vm.PANIC.search(line), line)
        # What savecore says at the boot after a panic is not one.
        for line in ("savecore 1082 - - reboot after panic: NMI",
                     "freebsd savecore[1082]: reboot after panic: x"):
            self.assertIsNone(vm.PANIC.search(line), line)

    def test_status_with_its_line_end(self):
        # A status that has come in part is not read yet.
        self.assertIsNone(vm.RC.search("echo __KPB_RC=$?\r\n__KPB_RC=12"))
        m = vm.RC.search("echo __KPB_RC=$?\r\n__KPB_RC=124\r\nKPB> ")
        self.assertEqual(m.group(1), "124")
        self.assertEqual(vm.RC.search("__KPB_RC=0\n").group(1), "0")
        # What the guest's console sends.
        m = vm.RC.search("__KPB_RC=0\r\r\nKPB> ")
        self.assertEqual(m.group(1), "0")
        # A message of the kernel before that (a suite waited in vain
        # for the end of a command that had one, 2026-12-30).
        m = vm.RC.search("__KPB_RC=0livepatch: pt_two: enabled\r\r\n\r\r\n")
        self.assertEqual(m.group(1), "0")

    def test_output_without_the_echo(self):
        ask = "sysctl -n a b; echo __KPB_RC=$?"
        self.assertTrue(ask.endswith(vm.ASK_RC))
        self.assertEqual(vm.without_echo(ask + "\r\r\n0\r\r\n1\r\r\n"),
                         "0\n1\n")
        self.assertEqual(vm.without_echo(ask + "\r\r\n"), "")
        # A message of the kernel in the middle of the line (seen on
        # arm64: perthread-arm64.vm, "pt_all: disabled").
        self.assertEqual(vm.without_echo(
            ask[:9] + "livepatch: x: disabled\r\r\n" + ask[9:] +
            "\r\r\n0\r\r\n"), "0\n")
        # And in what the line ends with: the first line goes, as ever.
        self.assertEqual(vm.without_echo(
            ask[:-1] + "livepatch: x: disabled\r\r\n?\r\r\n0\r\r\n"),
            "?\n0\n")

    @unittest.skipIf(vm.pexpect is None, "needs python3-pexpect")
    def test_reboot_in_a_new_qemu(self):
        m = self.machine([vm.pexpect.EOF])
        old, calls = m.child, []
        m.start = lambda: calls.append("start")
        m.login = lambda: calls.append("login")
        m.reboot("reboot")
        self.assertEqual("".join(old.sent), "reboot\n")
        # The old QEMU is gone before the new one starts.
        self.assertTrue(old.closed)
        self.assertEqual(calls, ["start", "login"])
        # A panic on the way down stops the run as any other does.
        m = self.machine([vm.PANIC.pattern])
        m.child.match = vm.PANIC.search("panic: going down")
        m.start = m.login = lambda: self.fail("started again")
        with self.assertRaises(vm.Panic):
            m.reboot("reboot")
        # A guest that does not go down is a hang.
        m = self.machine()
        m.start = m.login = lambda: self.fail("started again")
        with self.assertRaisesRegex(vm.VMError, "^timeout after .* exit"):
            m.reboot("reboot")

    def test_qemu_does_not_reboot(self):
        for arch, prog in (("amd64", "qemu-system-x86_64"),
                           ("arm64", "qemu-system-aarch64")):
            a = vm.argparse.Namespace(mem=2048, smp=2, kvm=False, cpu=None,
                                      arch=arch, image="vm.raw", xfer=["x"],
                                      snapshot=False, log="vm.log")
            argv = vm.VM(a, io.StringIO()).qemu_argv()
            self.assertIn("file=vm.raw,format=raw,if=virtio", argv)
            # --snapshot is for the image, not for the other disks.
            a.snapshot = True
            self.assertEqual([x for x in vm.VM(a, io.StringIO()).qemu_argv()
                              if x.endswith(",snapshot=on")],
                             ["file=vm.raw,format=raw,if=virtio,snapshot=on"])
            self.assertIn("-no-reboot", argv)
            self.assertEqual(argv[0], prog)
            # A guest of arm64 has no firmware of its own in QEMU.
            self.assertEqual("-bios" in argv, arch == "arm64")
            self.assertEqual(argv[argv.index("-cpu") + 1],
                             vm.MACHINES[arch][2])
            a.cpu = "neoverse-n1"
            self.assertIn("neoverse-n1", vm.VM(a, io.StringIO()).qemu_argv())

    @unittest.skipIf(vm.pexpect is None, "needs python3-pexpect")
    def test_how_a_run_ends(self):
        """The guest is shut down when it answered to the last, also when
        what it answered was wrong: its image is used again."""
        tmp = tempfile.mkdtemp(prefix="kpb-vm.")
        self.addCleanup(shutil.rmtree, tmp)
        script = os.path.join(tmp, "s.vm")
        ran = []

        class Guest(vm.VM):
            def start(self):
                self.child = FakeGuest([vm.pexpect.EOF])
                ran.append(self)

            def login(self):
                pass

            def run(self, cmd, timeout):
                if cmd == "silent":
                    raise vm.VMError("timeout after 1s")
                return 0, "out\n"

            def hang(self):
                self.child.sendline("(hang)")
        self.addCleanup(setattr, vm, "VM", vm.VM)
        vm.VM = Guest

        def end(text, *more):
            with open(script, "w") as fh:
                fh.write(text)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    status = vm.main(["--image", "x", "--log", script + ".log"]
                                     + list(more) + [script])
                except SystemExit as e:
                    return e.code, err.getvalue()
            return status, "".join(ran[-1].child.sent)
        down = "shutdown -p now\n"
        self.assertEqual(end("true\n@expect out\n"), (0, down))
        self.assertEqual(end("true\n@expect no\n"), (1, down))
        self.assertEqual(end("true\n@expect-rc 1\n"), (1, down))
        self.assertEqual(end("silent\n"), (2, "(hang)\n"))
        self.assertEqual(end("true\n", "--snapshot"), (0, down))
        # What the guest wrote would be gone after the reboot.
        status, err = end("true\n@reboot\n", "--snapshot")
        self.assertEqual(status, 2)
        self.assertIn("has @reboot", err)

    def test_hang_guest_answers(self):
        m = self.machine([re.escape(vm.PROMPT), vm.RC.pattern])
        m.hang()
        sent = "".join(m.child.sent)
        self.assertTrue(sent.startswith("\x03"))
        for c in vm.HANG_COMMANDS:
            self.assertIn(c + "; echo __KPB_RC=$?\n", sent)
        self.assertNotIn("nmi", sent)
        self.assertIn("the guest answers", self.log.getvalue())

    @unittest.skipIf(vm.pexpect is None, "needs python3-pexpect")
    def test_hang_guest_silent(self):
        m = self.machine([r"\(qemu\) ", r"db> "])
        m.hang()
        sent = "".join(m.child.sent)
        # The monitor is asked where the CPUs are before the NMI.
        self.assertIn("\x01cinfo registers -a\nnmi\n\x01c", sent)
        for c in vm.HANG_DDB:
            self.assertIn(c + "\n", sent)
        self.assertIn("does not answer", self.log.getvalue())
        # Neither the shell nor ddb: it ends all the same.
        m = self.machine()
        m.hang()
        self.assertIn("no ddb prompt either", self.log.getvalue())

    @unittest.skipIf(vm.pexpect is None, "needs python3-pexpect")
    def test_hang_running_threads(self):
        m = self.machine([r"\(qemu\) ", r"db> "])
        m.child.before = ALLPCPU
        m.hang()
        sent = "".join(m.child.sent)
        self.assertTrue(sent.endswith("bt\nbt 100068\n"), sent[-40:])

    def test_running_threads(self):
        # What a guest that did not answer showed (a GENERIC kernel,
        # CPU 0 in the interrupt thread of the disk, the others idle).
        self.assertEqual(vm.running_threads(ALLPCPU), ["100068"])
        two = ALLPCPU.replace('0xfffff80004c9d000: pid 11 tid 100006',
                              '0xfffff8007c9e5000: pid 39 tid 100092')
        self.assertEqual(vm.running_threads(two), ["100068", "100092"])
        self.assertEqual(vm.running_threads(""), [])
        self.assertEqual(vm.running_threads(None), [])


ALLPCPU = "\r\n".join([
    "show allpcpu",
    "Current CPU: 2",
    "",
    "cpuid        = 0",
    "dynamic pcpu = 0xa18300",
    'curthread    = 0xfffff80004cd8780: pid 12 tid 100068 critnest 2 '
    '"irq28: virtio_pci1"',
    "curpcb       = 0xfffff80004cd8cd0",
    "fpcurthread  = none",
    'idlethread   = 0xfffff80004c9e780: tid 100003 "idle: cpu0"',
    "spin locks held:",
    "",
    "cpuid        = 1",
    'curthread    = 0xfffff80004c9e000: pid 11 tid 100004 critnest 1 '
    '"idle: cpu1"',
    'idlethread   = 0xfffff80004c9e000: tid 100004 "idle: cpu1"',
    "spin locks held:",
    "",
    "cpuid        = 3",
    'curthread    = 0xfffff80004c9d000: pid 11 tid 100006 critnest 1 '
    '"idle: cpu3"',
    'idlethread   = 0xfffff80004c9d000: tid 100006 "idle: cpu3"',
    "spin locks held:",
    ""])


class TestModuleTest(unittest.TestCase):
    """tests/realkernel/kpbmod, the module of twomodules.vm and busy.vm,
    and the patches for it."""

    MOD = os.path.join(RK, "kpbmod")
    STATICS = ("kpbmod_value", "kpbmod_add", "kpbmod_show")

    def read(self, name):
        with open(os.path.join(self.MOD, name)) as f:
            return f.read()

    def sources(self, arch):
        """The files the module is made of on arch, in order."""
        res, on = [], [True]
        for line in self.read("Makefile").splitlines():
            m = re.match(r'\.if \$\{MACHINE_CPUARCH\} == "(\w+)"$', line)
            if m:
                on.append(m.group(1) == arch)
            elif line == ".endif":
                on.pop()
            elif line.startswith("."):
                self.assertRegex(line, r"^\.include ")
            elif re.match(r"SRCS\+?=", line):
                self.assertFalse(line.endswith("\\"), line)
                if all(on):
                    res += line.split("=", 1)[1].split()
        self.assertEqual(on, [True])
        return res

    def test_same_static_names_in_both_files(self):
        for name in ("kpbmod_a.c", "kpbmod_b.c"):
            text = self.read(name)
            self.assertIn("static int kpbmod_value = ", text)
            for fn in ("kpbmod_add", "kpbmod_show"):
                self.assertRegex(text, r"(?m)^static [^;]*\n%s\(" % fn,
                                 (name, fn))
        # A global of the objects, used across the files.
        self.assertRegex(self.read("kpbmod_a.c"), r"(?m)^int\nkpbmod_scale\(")
        self.assertIn("kpbmod_scale(3)", self.read("kpbmod_b.c"))
        for arch in ("amd64", "aarch64"):
            self.assertEqual(self.sources(arch)[:2],
                             ["kpbmod_a.c", "kpbmod_b.c"])

    def test_it_takes_nmis(self):
        """nmi.vm: a handler of NMIs in a third file (the lines of the
        other two stay where the patches for them expect them), which
        counts in a function of its own that module-nmi.patch changes."""
        self.assertIn("kpbmod_nmi.c", self.sources("amd64"))
        self.assertNotIn("kpbmod_nmi.c", self.sources("aarch64"))
        text = self.read("kpbmod_nmi.c")
        # From FreeBSD 15 on there is a list of handlers; before, the
        # place of hwpmc(4) is taken, and no CPU is left in the handler.
        new, old = re.search(
            r"(?s)#if __FreeBSD_version >= 1500000\n(\tif \(on\).*?)"
            r"#else\n(.*?)#endif", text).groups()
        self.assertIn("nmi_register_handler(kpbmod_nmi);", new)
        self.assertIn("nmi_remove_handler(kpbmod_nmi);", new)
        self.assertRegex(old, r"(?s)&pmc_intr,.*on \? kpbmod_nmi : NULL"
                              r".*smp_rendezvous\(")
        self.assertRegex(text, r"(?m)^static __noinline void\n"
                               r"kpbmod_nmi_step\(void\)")
        # The module does not go with its handler registered.
        self.assertRegex(text, r"(?s)kpbmod_nmi_fini\(.*?kpbmod_nmi_take"
                               r"\(false\);.*SYSUNINIT\(kpbmod_nmi,")
        # No name of the other files, whose statics are found by position.
        for name in self.STATICS:
            self.assertNotRegex(text, r"\b%s\b" % name)
        with open(os.path.join(RK, "module-nmi.patch")) as f:
            self.assertIn("+\tatomic_add_long(&kpbmod_nmis, 1UL << 20);",
                          f.read())
        _, mods = vm.parse_script(os.path.join(RK, "nmi.vm"))
        self.assertEqual([(m[0], os.path.basename(m[1])) for m in mods],
                         [("hostname_tag", "hostname.patch"),
                          ("nmi_step", "module-nmi.patch")])

    def test_a_thread_can_be_kept_in_it(self):
        """busy.vm: a thread sleeps in kpbmod_hold(), which the first two
        patches of that script change, the second as a cumulative one."""
        text = self.read("kpbmod_a.c")
        self.assertRegex(text, r"(?m)^static int\nkpbmod_hold\(")
        self.assertIn("tsleep(&kpbmod_gen, PCATCH,", text)
        # The module does not go from under a sleeping thread.
        self.assertRegex(text, r"case MOD_UNLOAD:\n[^\n]*kpbmod_held[^\n]*"
                               r"EBUSY")
        _, mods = vm.parse_script(os.path.join(RK, "busy.vm"))
        self.assertEqual([(m[0], os.path.basename(m[1])) + tuple(m[2:])
                          for m in mods],
                         [("mod_hold", "module-hold.patch"),
                          ("hold_all", "module-hold-all.patch",
                           "--replace"),
                          ("mod_fault", "module-fault.patch")])
        for m in mods[:2]:
            with open(m[1]) as f:
                self.assertRegex(f.read(), r"(?m)^ \tv = atomic_load_int"
                                           r"\(&kpbmod_held\);\n\+")

    def test_it_leaves_an_address_behind(self):
        """stale.vm: a sleeper with the return address of a call that is
        over on its stack, under a buffer that the compiler must keep
        whole and that nobody writes."""
        for arch in ("amd64", "aarch64"):
            self.assertIn("kpbmod_stale.c", self.sources(arch))
        text = self.read("kpbmod_stale.c")
        for fn in ("kpbmod_stale_leaf", "kpbmod_stale_work",
                   "kpbmod_stale_wait"):
            self.assertRegex(text, r"(?m)^static __noinline int\n%s\(" % fn)
        self.assertEqual(text.count("KPBMOD_KEEP("), 6)    # and its define
        self.assertRegex(text, r"char buf\[KPBMOD_STALE_BUF\];")
        self.assertEqual(len(re.findall(r"\bbuf\[", text)), 3)
        # What was on the stack before is cleared, deeper than the
        # buffer reaches, before the call that leaves the address.
        sizes = dict(re.findall(
            r"(?m)^#define\tKPBMOD_STALE_(\w+)\t+(\d+)\t", text))
        self.assertGreater(int(sizes["DEEP"]),
                           int(sizes["BUF"]) + int(sizes["PAD"]) + 256)
        self.assertRegex(text, r"\t\tkpbmod_stale_clear\(\);\n\t\tif \(.*\n"
                         r".*\n\t\t\tw = kpbmod_stale_kern\(v\);\n\t\telse\n"
                         r"\t\t\tw = kpbmod_stale_work\(v\);\n")
        # An interrupt between that and the sleep writes its frame where
        # the buffer lies: the sleeper looks first, from the leaf's frame
        # down, and is made again from the clearing on.
        self.assertIn("\tkpbmod_stale_low = (uintptr_t)"
                      "__builtin_frame_address(0);\n", text)
        self.assertIn("\tKPBMOD_KEEP(buf);\n\tif (!kpbmod_stale_intact(buf))\n"
                      "\t\treturn (KPBMOD_STALE_AGAIN);\n", text)
        self.assertRegex(text, r"\tfor \(tries = 0;; tries\+\+\) \{\n"
                         r"\t\tkpbmod_stale_clear\(\);\n")
        self.assertIn("\t\tif (error != KPBMOD_STALE_AGAIN)\n"
                      "\t\t\treturn (error);\n"
                      "\t\tatomic_add_int(&kpbmod_stale_again, 1);\n", text)
        # The two harder sleepers: the words of a saved context in the
        # buffer, away from the address, and a call through a pointer.
        self.assertEqual((sizes["SAVED"], sizes["PTR"]), ("1", "2"))
        self.assertIn("\t\tsaved[1] = GSEL(GCODE_SEL, SEL_KPL);\n"
                      "\t\tsaved[2] = PSL_KERNEL | PSL_I;\n", text)
        self.assertIn("static int (*volatile kpbmod_stale_fn)(int) = "
                      "kpbmod_stale_leaf;", text)
        self.assertIn("\t\treturn (kpbmod_stale_fn(v) + v + pad[0]);\n", text)
        # Two functions that test something before they make a frame, by
        # hand: a compiler may lay them out otherwise.  The way out is
        # behind the first bytes that livepatch_entry_framed() reads.
        self.assertEqual((sizes["LATE"], sizes["LIVE"]), ("16", "32"))
        for fn in ("late", "over"):
            for test, frame in (("cbz\tw0, 1f", "stp\tx29, x30, [sp, #-16]!"),
                                ("je\t1f", "pushq\t%rbp")):
                self.assertRegex(text, r'"kpbmod_stale_%s:\\n"\n(?:"\t(?:mov|test)'
                                 r'l\t%%edi,%%e[ad][xi]\\n"\n)*"\t%s\\n"\n"\t%s\\n"'
                                 % (fn, re.escape(test), re.escape(frame)))
        # Two that jump to another function before they make a frame, of
        # which the first never makes one.
        self.assertEqual(sizes["JUMP"], "64")
        for fn, jumps in (("pass", ("b\tkpbmod_stale_late",
                                    "jmp\tkpbmod_stale_late")),
                          ("past", ("b\tkpbmod_stale_late",
                                    "je\tkpbmod_stale_late"))):
            codes = re.findall(r'"kpbmod_stale_%s:\\n"\n(.*?)\.size' % fn,
                               text, re.S)
            self.assertEqual(len(codes), 2, fn)
            for code, jump in zip(codes, jumps):
                self.assertIn('"\t%s\\n"' % jump, code)
                before, after = code.split(jump)
                self.assertNotRegex(before, "x29|rbp|sp")
                self.assertEqual(fn == "past", re.search(
                    "x29|rbp", after) is not None)
        # The call whose return address stays is not the last thing the
        # function does (a jump would leave none).
        self.assertIn("return (kpbmod_stale_leaf(v) + v + pad[0]);", text)
        for name in self.STATICS:
            self.assertNotRegex(text, r"\b%s\b" % name)
        with open(os.path.join(RK, "module-stale.patch")) as f:
            patch = f.read()
        for call in ("\tkpbmod_stale_leaf", "\t\tkpbmod_stale_fn"):
            call = call.replace("kpb", "return (kpb")
            self.assertIn("+%s(v) + v + pad[0] + 1000);" % call, patch)
        items, mods = vm.parse_script(os.path.join(RK, "stale.vm"))
        self.assertEqual([(m[0], os.path.basename(m[1])) for m in mods],
                         [("mod_stale", "module-stale.patch"),
                          ("priv_note", "priv-check.patch")])
        text = "\n".join(cmd for _, cmd in items if isinstance(cmd, str))
        # Both ways, each first without the frame pointers.
        self.assertEqual(text.count("kern.patch.unwind=0"), 2)
        # Then the three the frames alone cannot tell: refused with
        # them, switched with the symbols of the calling code as well;
        # and one refused both ways.
        self.assertEqual(text.count("kern.patch.unwind=1"), 10)
        self.assertEqual(text.count("kern.patch.unwind=2"), 9)
        lines = text.split("\n")
        modes = [i for i, line in enumerate(lines)
                 if "debug.kpbmod.stale_mode=" in line]
        self.assertEqual([lines[i].split("stale_mode=")[1] for i in modes],
                         ["2", "1", "0", "5", "0", "8", "0", "16", "18", "32",
                          "0", "64", "66", "96", "0"])
        # The fourth of them is about a function of the kernel, with no
        # patch for the test module loaded.
        self.assertEqual(sizes["KERN"], "4")
        self.assertIn("\treturn (priv_check(curthread, PRIV_MSGBUF) + 3 * v "
                      "+ pad[0]);\n", self.read("kpbmod_stale.c"))
        self.assertIn("kldunload mod_stale && sysctl "
                      "debug.kpbmod.stale_mode=0", lines[modes[2]])
        self.assertIn("kldload /mnt/priv_note.ko && ", lines[modes[3]])
        with open(os.path.join(RK, "priv-check.patch")) as f:
            self.assertIn("--- a/sys/kern/kern_priv.c\n", f.read())
        for a, b in zip(modes, modes[1:]):
            part = lines[a:b]
            if lines[a].split("stale_mode=")[1] in (
                    "0", "8", "16", "32", "64", "96"):
                continue
            name = "priv_note" if "stale_mode=5" in lines[a] else "mod_stale"
            alone = part.index("sysctl kern.patch.unwind=1 "
                               "kern.patch.transition_tries=2")
            both = [i for i, line in enumerate(part)
                    if "kern.patch.unwind=2 " in line][0]
            on = [i for i, line in enumerate(part)
                  if line == "sysctl kern.patch.%s.enable=1" % name]
            self.assertEqual(len(on), 2)
            self.assertLess(alone, on[0])
            self.assertLess(on[0], both)
            self.assertLess(both, on[1])
        # Under a frame pointer of -8, as a program may leave in the
        # outermost frame: refused both ways, nothing else read.
        self.assertEqual(sizes["FP"], "8")
        part = lines[modes[5]:modes[6]]
        self.assertEqual([line for line in part if line ==
                          "sysctl kern.patch.mod_stale.enable=1"],
                         ["sysctl kern.patch.mod_stale.enable=1"] * 2)
        self.assertIn("\t\t\treturn (kpbmod_stale_badfp(kpbmod_stale_wait,\n"
                      "\t\t\t    kpbmod_stale_ret));\n", self.read(
                          "kpbmod_stale.c"))
        self.assertIn('"\tmovq\t$-8,%rbp\\n"\n"\tcallq\t*%rdi\\n"\n',
                      self.read("kpbmod_stale.c"))
        # A call of a function that tests first: told by the frames alone
        # when it is over, and refused when it is under way.
        for mode, unwind, want in (("16", "1", 0), ("32", "2", 1),
                                   ("64", "1", 0), ("96", "2", 1)):
            at = [i for i, x in enumerate(items) if isinstance(x[1], str) and
                  x[1].endswith("stale_mode=" + mode)][0]
            part = [cmd for _, cmd in items[at:]]
            on = part.index("sysctl kern.patch.mod_stale.enable=1")
            self.assertIn("kern.patch.unwind=%s " % unwind, "\n".join(
                x for x in part[:on] if isinstance(x, str)))
            self.assertEqual(part[on + 1], "@expect-rc %d" % want)
        # The default is the second: the sysctl of the kernel side.
        with open(os.path.join(ROOT, "kernel", "sys", "kern",
                               "kern_livepatch.c")) as f:
            self.assertIn("static int livepatch_unwind = 2;", f.read())
        with open(os.path.join(RK, "stale.vm")) as f:
            self.assertIn("@expect (?s)^2\\s+20\\s*$", f.read())

    def test_one_attempt_is_made_again(self):
        """ahead.vm: where a switch has one attempt, a stop that catches a
        CPU with the lock of a process ends it; the script starts over."""
        items, _ = vm.parse_script(os.path.join(RK, "ahead.vm"))
        lines = [cmd for _, cmd in items if isinstance(cmd, str)]
        first = [i for i, line in enumerate(lines)
                 if "kern.patch.transition_tries=1 " in line][0]
        last = [i for i, line in enumerate(lines)
                if "kern.patch.transition_tries=20 " in line][0]
        writes = [line for line in lines[first:last]
                  if re.search(r"nanosleep_edom [01]$", line)]
        self.assertEqual(len(writes), 4)
        for line in writes:
            self.assertRegex(line, "^one ")
        with open(os.path.join(ROOT, "kernel", "sys", "kern",
                               "kern_livepatch.c")) as f:
            text = f.read()
        # The words that the script looks for, as the kernel writes them.
        for part in ("process %d (%s) kept %s\\n", '= "the process lock";'):
            self.assertTrue(part in text, part)

    def test_variables_that_go_with_their_object(self):
        """follow.vm: the template's callbacks, then a destructor whose
        module leaves without its callbacks."""
        _, mods = vm.parse_script(os.path.join(RK, "follow.vm"))
        got = {m[0]: [os.path.basename(a) for a in m[1:]] for m in mods}
        self.assertEqual(got["shadow_follow"], [
            "shadow.patch", "--hooks", "shadow-hooks.c", "--pre-patch",
            "kpbtest_pre_patch", "--post-patch", "kpbtest_post_patch",
            "--post-unpatch", "kpbtest_post_unpatch"])
        # No callback that would end the following: the module's unload
        # has to.
        self.assertEqual(got["shadow_dtor"], [
            "shadow.patch", "--hooks", "follow-hooks.c", "--pre-patch",
            "kpbfollow_pre_patch"])
        with open(os.path.join(RK, "follow-hooks.c")) as f:
            text = f.read()
        with open(os.path.join(RK, "shadow.patch")) as f:
            patch = f.read()
        sid = re.search(r"#define\tKPBFOLLOW_ID\t(0x[0-9a-f]+)\b",
                        text).group(1)
        self.assertIn("livepatch_shadow_get_or_alloc(pr, %s," % sid, patch)
        self.assertIn("livepatch_shadow_follow(KPBFOLLOW_ID, kpbfollow_dtor)",
                      text)
        self.assertNotIn("unfollow(KPBFOLLOW_ID", text)
        self.assertNotIn("free_all(KPBFOLLOW_ID", text)
        # The objects the file makes itself have an id of their own,
        # one object for every way memory is given back (two of them
        # inside another allocation, one given back by kmem_free(9)
        # alone, one by free(9) and kmem_free(9), and two pages by
        # their struct vm_page), and the script asks for the eleven
        # counts.
        oid = re.search(r"#define\tKPBFOLLOW_OBJ_ID (0x[0-9a-f]+)\b",
                        text).group(1)
        self.assertNotEqual(int(oid, 16), int(sid, 16))
        for call in ("zfree(obj, M_TEMP)", "uma_zfree(zone, obj)",
                     "uma_zfree_smr(zone, obj)",
                     "realloc(obj, 8192, M_TEMP, M_WAITOK)",
                     "kpbfollow_within(obj, s, 0)",
                     "kpbfollow_within(&s->head, s, ENOENT)",
                     "kpbfollow_within(obj, obj, 0)",
                     "kpbfollow_within(obj, zpcpu_offset_to_base(obj), 0)",
                     "uma_zfree_pcpu(zone, obj)",
                     "kmem_malloc(PAGE_SIZE, M_WAITOK)",
                     "kmem_free(obj, PAGE_SIZE)",
                     "malloc(KPBFOLLOW_LARGE_SIZE, M_TEMP, M_WAITOK)",
                     "vm_page_alloc_noobj(VM_ALLOC_WIRED | VM_ALLOC_WAITOK)",
                     "vm_page_free(m)",
                     "kpbfollow_tag_size(m, KPBFOLLOW_KPAGE, "
                     "KPBFOLLOW_LARGE_SIZE)",
                     "VM_OBJECT_WOWNED(kernel_object)",
                     "livepatch_shadow_unfollow(KPBFOLLOW_OBJ_ID)"):
            self.assertIn(call, text)
        with open(os.path.join(RK, "follow.vm")) as f:
            script = f.read()
        self.assertIn("sysctl debug.kpbfollow.objects=25 ", script)
        self.assertIn("sysctl -n debug.kpbfollow.zfree debug.kpbfollow.zone "
                      "debug.kpbfollow.smr debug.kpbfollow.moved "
                      "debug.kpbfollow.inside debug.kpbfollow.pcpu "
                      "debug.kpbfollow.kmem debug.kpbfollow.large "
                      "debug.kpbfollow.page debug.kpbfollow.kpage "
                      "debug.kpbfollow.left debug.kpbfollow.wrong\n", script)
        self.assertIn("@expect rc=0 freed=250 count=0 within=0\\b\n",
                      script)
        # The destructors of the pages of kmem_malloc(9) ran under the
        # lock of kernel_object, and no record waits at the end.
        self.assertIn("sysctl -n debug.kpbfollow.locked "
                      "kern.patch.shadow_late\n@expect (?m)^25\\s+0\\s*$\n",
                      script)
        # Many at a time: more than the first table and the two after it
        # take at two variables a chain, fewer than the fourth would.
        # The few that are left afterwards fit the first size again.
        with open(os.path.join(ROOT, "kernel", "sys", "kern",
                               "kern_livepatch.c")) as f:
            kern = f.read()
        first, grow, load, sparse = [int(re.search(
            r"(?m)^#define\tLIVEPATCH_SHADOW_%s\t(\d+)\t" % name,
            kern).group(1)) for name in ("HASH", "GROW", "LOAD", "SPARSE")]
        writers, each = re.search(
            r"for n in ([\d ]+); do sysctl debug\.kpbfollow\.many=(\d+) "
            r"> /dev/null & done", script).groups()
        writers, each = len(writers.split()), int(each)
        many = writers * each
        # Whether they overlap or not: one writer alone is past the
        # third table, all together are short of a fifth.
        for n in (each, many):
            chains, tables = first, 0
            while n > chains * load:
                chains *= grow
                tables += 1
            self.assertEqual((first, chains, tables), (1024, 65536, 3))
        # Three variables of jails and the 25 left behind above.
        self.assertLess((3 + 25) * sparse, first * grow)
        self.assertIn('[ "$(sysctl -n debug.kpbfollow.many_ready)" = %d ]'
                      % writers, script)
        self.assertIn("@expect (?s)ready=%d\\b.*freed=%d count=0\\b\n"
                      % (writers, many // 2), script)
        self.assertIn("@expect (?m)^%d\\s+0\\s+%d\\s+%d\\s*$\n"
                      % (many, chains, first), script)
        # Two writers' worth or more at a time: they ran together.
        peak = re.search(r"@expect peak=(\S+)\\b\n", script).group(1)
        for n, fits in ((2 * each - 1, False), (2 * each, True),
                        (many, True), (many + 10000, False)):
            self.assertEqual(bool(re.match(peak + "$", "%d" % n)), fits, n)
        self.assertIn("@expect tables=1\\b\n", script)
        self.assertLessEqual(each, int(re.search(
            r"#define\tKPBFOLLOW_MANY_MAX (\d+)\b", text).group(1)))
        mid = re.search(r"#define\tKPBFOLLOW_MANY_ID (0x[0-9a-f]+)\b",
                        text).group(1)
        self.assertEqual(len({int(x, 16) for x in (sid, oid, mid)}), 3)
        self.assertIn("((uintptr_t)curthread->td_tid << 32) | "
                      "KPBFOLLOW_MANY_ID", text)
        self.assertIn("livepatch_shadow_free_all(id, kpbfollow_many_dtor)",
                      text)
        self.assertIn('MALLOC_DEFINE(M_LIVEPATCH_SHTAB, "livepatch_shtab"',
                      kern)
        # shadow.patch frees nothing itself.
        self.assertNotIn("livepatch_shadow_free", patch)

    def test_headers(self):
        for name in os.listdir(self.MOD):
            head = self.read(name)[:1600]
            self.assertIn("(kpatch-build)", head, name)
            for field in ("Author: Vladyslav V. Prodan",
                          "Contact: github.com/click0", "Version: ",
                          "Idea: Federico Angelilli"):
                self.assertIn(field, head, name)

    def test_configs_name_it(self):
        for conf in ("LIVEPATCH-MINI", "LIVEPATCH-DEBUG",
                     "LIVEPATCH-GENERIC", "LIVEPATCH-NOP",
                     "LIVEPATCH-ARM64", "LIVEPATCH-ARM64-DEBUG",
                     "LIVEPATCH-DEBUG14", "LIVEPATCH-ARM64-DEBUG14"):
            with open(os.path.join(RK, conf)) as f:
                text = f.read()
            m = re.search(r'(?m)^makeoptions\s+MODULES_OVERRIDE="([^"]*)"',
                          text)
            for mod in ("kpbmod", "kpbuse"):
                self.assertIn(mod, m.group(1).split(), conf)
            # dtrace.vm: DTrace and the providers that write kernel text.
            for mod in ("opensolaris", "dtrace/dtrace", "dtrace/fbt",
                        "dtrace/kinst", "dtrace/sdt"):
                self.assertIn(mod, m.group(1).split(), conf)
            # One of them has a nop at every function's entry.
            self.assertEqual("-fpatchable-function-entry=5" in text,
                             conf == "LIVEPATCH-NOP", conf)
        with open(os.path.join(ROOT, "tools", "vmtest", "run-cycle.sh")) as f:
            text = f.read()
        self.assertIn("for m in kpbmod kpbuse; do\n", text)
        self.assertIn('"$KPB/tests/realkernel/$m"/*', text)

    def test_one_script_only(self):
        """A second -s is refused, not taken instead of the first."""
        r = subprocess.run(
            ["bash", os.path.join(ROOT, "tools", "vmtest", "run-cycle.sh"),
             "-s", os.path.join(RK, "busy.vm"),
             "-s", os.path.join(RK, "stale.vm")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"one -s only", r.stderr)

    def test_a_module_that_depends_on_it(self):
        """twomodules.vm: kpbuse.ko uses kpbmod_scale() already, and the
        patch for it a variable that it has no reference to."""
        with open(os.path.join(RK, "kpbuse", "kpbuse.c")) as f:
            text = f.read()
        self.assertIn("MODULE_DEPEND(kpbuse, kpbmod, 1, 1, 1);", text)
        self.assertIn("kpbmod_scale(4)", text)
        self.assertNotIn("kpbmod_base", text)
        with open(os.path.join(RK, "module-use.patch")) as f:
            self.assertIn("+\tv = kpbmod_base + kpbmod_scale(5);", f.read())
        self.assertRegex(self.read("kpbmod_a.c"),
                         r"(?m)^int kpbmod_base = 7000;$")

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_a_jump_into_its_first_instructions(self):
        """perthread.vm: a function written by hand, whose bytes the
        module's sysctl and its comment count on, and what the tool says
        of it with the jump either way."""
        self.assertIn("kpbmod_back.c", self.sources("amd64"))
        self.assertNotIn("kpbmod_back.c", self.sources("aarch64"))
        text = self.read("kpbmod_back.c")
        asm = re.search(r"(?s)\n(__asm__\(.*?\);)\n", text).group(1)
        where = {k: int(v) for k, v in re.findall(
            r"(?m)^#define\tKPBMOD_BACK_(\w+)\t+(\d+)", text)}
        self.assertEqual(sorted(where), ["IN", "JS", "OUT"])
        tmp = tempfile.mkdtemp(prefix="kpb-vm.")
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "back.c"), "w") as f:
            f.write(asm + "\n")
        subprocess.check_call(["clang", "-c", "back.c"], cwd=tmp)
        ef = elf.ElfFile(os.path.join(tmp, "back.o"))
        sec = [s for s in ef.sections if s.name == ".text.kpbmod_back"][0]
        sym = [s for s in ef.symbols if s.name == "kpbmod_back"][0]
        self.assertEqual((sym.type, sym.value, sym.size),
                         (elf.STT_FUNC, 0, sec.size))
        code = bytes(sec.data)
        ends = [i.end for i in x86.decode(code)]
        self.assertEqual(ends, [1, 4, 6, 8, 10, 15, 16, 17])
        js = where["JS"]
        self.assertEqual(code[js], 0x78)
        self.assertEqual(js + 2 + code[js + 1], where["OUT"])
        self.assertEqual(code[where["OUT"]:].hex(), "5dc3")
        # What a stub would run, and the jump away from it and into it.
        self.assertEqual(x86.entry_len(code), 6)
        self.assertIsNone(x86.per_thread_problem(code))
        self.assertLess(0, where["IN"])
        self.assertLess(where["IN"], 6)
        back = bytearray(code)
        back[js + 1] = (where["IN"] - (js + 2)) & 0xff
        self.assertRegex(x86.per_thread_problem(bytes(back)),
                         r"^a jump at \+0x8 aims at \+0x4, ")
        with open(os.path.join(RK, "module-back.patch")) as f:
            self.assertIn('+"\tmov\t$71, %eax\\n"', f.read())
        items, mods = vm.parse_script(os.path.join(RK, "perthread.vm"))
        self.assertIn(("pt_back", "module-back.patch", ("--per-thread",)),
                      [(m[0], os.path.basename(m[1]), m[2:]) for m in mods])

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_entries_written_by_hand(self):
        """perthread.vm: functions that start with a test of a byte,
        jumps on a condition of both lengths, 16 bits and a locked
        count of a global, with sixteen bytes before a loop, with
        rdtsc, with a push of an immediate: as the module's comment
        says they do."""
        self.assertIn("kpbmod_entry.c", self.sources("amd64"))
        self.assertNotIn("kpbmod_entry.c", self.sources("aarch64"))
        text = self.read("kpbmod_entry.c")
        asm = re.findall(r"(?s)\n(__asm__\(.*?\);)\n", text)
        self.assertEqual(len(asm), 7)
        tmp = tempfile.mkdtemp(prefix="kpb-vm.")
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "entry.c"), "w") as f:
            f.write("unsigned kpbmod_entry_calls;\n" + "\n".join(asm) + "\n")
        subprocess.check_call(["clang", "-c", "entry.c"], cwd=tmp)
        ef = elf.ElfFile(os.path.join(tmp, "entry.o"))
        want = {
            # name: the ends of its instructions, what a stub runs of
            # them, and where its jump aims
            "test": ([3, 9, 14, 15, 20, 21], 9, (0x0f, 15)),
            "word": ([2, 4, 9, 14, 15, 20, 21], 9, (0x78, 15)),
            "count": ([2, 4, 11, 16, 17, 19, 20], 11, (0x74, 17)),
            # A frame and a nop of twelve bytes: the head of the loop
            # is the first byte that runs in place.
            "loop": ([1, 4, 16, 19, 21, 23, 25, 26, 27], 16, None),
            "time": ([2, 5, 10, 11], 5, None),
            "push": ([2, 4, 6, 7, 9, 10], 6, None),
            # What the first finds, the second reads from the carry.
            "bit": ([4, 7, 10, 13, 14], 7, None),
        }
        for name, (ends, entry, jump) in sorted(want.items()):
            sec = [s for s in ef.sections
                   if s.name == ".text.kpbmod_entry_" + name][0]
            sym = [s for s in ef.symbols
                   if s.name == "kpbmod_entry_" + name][0]
            self.assertEqual((sym.type, sym.value, sym.size),
                             (elf.STT_FUNC, 0, sec.size))
            code = bytes(sec.data)
            insns = x86.decode(code)
            self.assertEqual([i.end for i in insns], ends, name)
            self.assertEqual(x86.entry_len(code), entry, name)
            self.assertFalse(x86.entry_single(code), name)
            self.assertIsNone(x86.per_thread_problem(code), name)
            # The offsets of the file's comment.
            self.assertRegex(text, r"\tkpbmod_entry_%s\(.*\n \*\t\+0\t"
                             % name)
            if jump is None:
                continue
            op, to = jump
            self.assertEqual(code[insns[1].start], op, name)
            self.assertEqual(x86.jump_target(code, insns[1]), to, name)
            self.assertIn(" *\t+%d\tj" % insns[1].start, text)
        # The loop comes back to the byte behind what the stub runs, and
        # one byte less far it could not be switched so.
        code = bytes([s for s in ef.sections
                      if s.name == ".text.kpbmod_entry_loop"][0].data)
        jne = x86.decode(code)[5]
        self.assertEqual((code[jne.start], x86.jump_target(code, jne)),
                         (0x75, 16))
        self.assertEqual(code[4:16].hex(), "6666662e0f1f840000000000")
        back = bytearray(code)
        back[jne.end - 1] -= 1
        self.assertRegex(x86.per_thread_problem(bytes(back)),
                         r"^a jump at \+0x15 aims at \+0xf, ")
        with open(os.path.join(RK, "module-entry.patch")) as f:
            patch = f.read()
        for n in (101, 102, 103, 104, 106):
            self.assertEqual(patch.count("mov\t$%d, %%eax" % n), 1, n)
        self.assertIn('+"1:\tadd\t$105, %esi\\n"', patch)
        self.assertIn('+"\tpush\t$107\\n"', patch)
        self.assertIn('+"\tadd\t$109, %eax\\n"', patch)
        self.assertIn("+\tv += 1000;\n", patch)
        items, mods = vm.parse_script(os.path.join(RK, "perthread.vm"))
        self.assertIn(("pt_forms", "module-entry.patch", ("--per-thread",)),
                      [(m[0], os.path.basename(m[1]), m[2:]) for m in mods])
        text = "\n".join(str(i) for _l, i in items)
        self.assertEqual(text.count(
            "test 1 2 word 3 -1 1234 0 count 4 0 1 loop 15 time 6 push 8 "
            "bit 9 10"),
            4)
        self.assertEqual(text.count(
            "test 101 102 word 103 -1 1234 0 count 104 0 1 loop 315 "
            "time 106 push 108 bit 109 110"), 2)
        # A stub for each of the seven and for the handler of the patch.
        self.assertIn("own=20 open=1 stubs=8", text)
        self.assertIn('"loop %d time %d push %d bit %d %d"', self.read(
            "kpbmod_entry.c"))

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_entries_with_a_call(self):
        """perthread.vm: functions whose call lies under the jump at
        their entry, and where it returns to, which the script looks for
        on the stacks; and two that start with a return and a jump."""
        self.assertIn("kpbmod_call.c", self.sources("amd64"))
        self.assertNotIn("kpbmod_call.c", self.sources("aarch64"))
        text = self.read("kpbmod_call.c")
        asm = re.findall(r"(?s)\n(__asm__\(.*?\);)\n", text)
        self.assertEqual(len(asm), 4)
        tmp = tempfile.mkdtemp(prefix="kpb-vm.")
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "call.c"), "w") as f:
            f.write("\n".join(asm) + "\n")
        subprocess.check_call(["clang", "-O1", "-c", "call.c"], cwd=tmp)
        ef = elf.ElfFile(os.path.join(tmp, "call.o"))
        script = os.path.join(RK, "perthread.vm")
        with open(script) as f:
            lines = f.read()
        for name, ends, entry, single in (
                ("frame", [1, 4, 9, 12, 13, 14], 9, False),
                ("alone", [5, 8, 9], 5, True),
                ("ret", [2, 4, 5, 11, 12], 5, False),
                ("jump", [1, 4, 6, 9, 11, 13, 15, 17, 18, 19], 6, False)):
            sec = [s for s in ef.sections
                   if s.name == ".text.kpbmod_call_" + name][0]
            sym = [s for s in ef.symbols
                   if s.name == "kpbmod_call_" + name][0]
            self.assertEqual((sym.type, sym.value, sym.size),
                             (elf.STT_FUNC, 0, sec.size))
            code = bytes(sec.data)
            self.assertEqual([i.end for i in x86.decode(code)], ends, name)
            self.assertEqual(x86.entry_len(code), entry, name)
            self.assertEqual(x86.entry_single(code), single, name)
            self.assertIsNone(x86.per_thread_problem(code), name)
            if name in ("frame", "alone"):
                self.assertEqual(code[entry - 5], 0xe8, name)
                self.assertRegex(lines, r"kpbmod_call_%s\\\+0x%x( |\\s)"
                                 % (name, entry))
                continue
            # The comment's offsets of the jump and of the return.
            last = x86.decode(code, 0, entry)[-1]
            self.assertEqual(code[last.start], 0xc3 if name == "ret" else
                             0xeb, name)
            self.assertIn(" *\t+%d\t%s" % (last.start, "ret" if name == "ret"
                                           else "jmp\t+11"), text)
        with open(os.path.join(RK, "module-call.patch")) as f:
            patch = f.read()
        self.assertIn('+"\tadd\t$120, %eax\\n"', patch)
        self.assertIn('+"\tadd\t$130, %eax\\n"', patch)
        self.assertIn('+"1:\tmovl\t$140, (%rsi)\\n"', patch)
        self.assertIn('+"1:\tadd\t$40, %esi\\n"', patch)
        _, mods = vm.parse_script(script)
        self.assertIn(("pt_call", "module-call.patch", ("--per-thread",)),
                      [(m[0], os.path.basename(m[1]), m[2:]) for m in mods])

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_a_function_in_two_parts(self):
        """cold.vm: kpbmod_cold.cold is one more function for the symbol
        table, which kpbmod_cold() jumps to and which jumps back into its
        middle, on both architectures, and only it has a call."""
        text = self.read("kpbmod_cold.c")
        asm = re.search(r"(?s)\n(#ifdef __aarch64__\n__asm__\(.*?\n#endif\n)",
                        text).group(1)
        self.assertEqual(asm.count("__asm__("), 2)
        tmp = tempfile.mkdtemp(prefix="kpb-vm.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "cold.c")
        with open(src, "w") as f:
            f.write(asm)
        for arch in ("x86_64", "aarch64"):
            obj = os.path.join(tmp, arch + ".o")
            p = subprocess.run(["clang", "--target=%s-unknown-freebsd15" %
                                arch, "-c", "-o", obj, src],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            if "unknown target" in p.stdout or "No available" in p.stdout:
                continue
            self.assertEqual(p.returncode, 0, p.stdout)
            oi = diff.ObjInfo(obj, "kpbmod_cold.c")
            self.assertEqual(sorted(oi.funcs), ["kpbmod_cold",
                                                "kpbmod_cold.cold"])
            jumps = []
            for name, sym in sorted(oi.funcs.items()):
                for r in oi.relas_in(sym.shndx, sym.value,
                                     sym.value + sym.size):
                    other, off = diff.reached(oi, sym.shndx, r)
                    jumps.append((name, other and other.name,
                                  0 < off < (other.size if other else 0)))
            self.assertEqual(jumps, [
                ("kpbmod_cold", "kpbmod_cold.cold", False),
                ("kpbmod_cold.cold", None, False),      # the call
                ("kpbmod_cold.cold", "kpbmod_cold", True)], arch)
            for m in ("amd64", "aarch64"):
                self.assertIn("kpbmod_cold.c", self.sources(m))
        with open(os.path.join(RK, "module-cold.patch")) as f:
            patch = f.read()
        self.assertEqual(re.findall(r'(?m)^[+-]"(\S+|.*?)\\n"', patch), [
            "\tadd\tw0, w0, #50", "\tadd\tw0, w0, #150",
            "\tadd\t$50, %eax", "\tadd\t$150, %eax"])
        _, mods = vm.parse_script(os.path.join(RK, "cold.vm"))
        self.assertEqual([(m[0], os.path.basename(m[1]), m[2:])
                          for m in mods],
                         [("mod_cold", "module-cold.patch", ()),
                          ("pt_cold", "module-cold.patch",
                           ("--per-thread",))])

    def test_machine_checks(self):
        """mce.vm: a patch for the function that the handler of a machine
        check scans the banks with, which is not one of those that
        cannot be patched."""
        from kpb import kernel
        _, mods = vm.parse_script(os.path.join(RK, "mce.vm"))
        self.assertEqual([(m[0], os.path.basename(m[1])) for m in mods],
                         [("hostname_tag", "hostname.patch"),
                          ("mca_quiet", "mca-scan.patch")])
        with open(os.path.join(RK, "mca-scan.patch")) as f:
            patch = f.read()
        self.assertTrue(patch.startswith("--- a/sys/x86/x86/mca.c\n"))
        self.assertIn("+\t\t\twrmsr(mca_msr_ops.status(bank), 0);\n", patch)
        with open(os.path.join(RK, "mce.vm")) as f:
            text = f.read()
        self.assertIn("@expect mca_scan:0 ", text)
        self.assertNotIn("mca_scan", kernel.NMI_PATH)
        # A machine check and an NMI for one command would be two
        # senders on one socket.
        self.assertEqual(text.count("\n@mce "), 5)
        self.assertNotIn("\n@nmi ", text)

    def test_first_functions_of_an_nmi(self):
        """nmi-bodies.vm: a patch for trap(), nmi_handle_intr() and
        mca_intr() as FreeBSD has them, and one for FreeBSD 14."""
        _, mods = vm.parse_script(os.path.join(RK, "nmi-bodies.vm"))
        self.assertEqual([(m[0], os.path.basename(m[1])) + tuple(m[2:])
                          for m in mods],
                         [("nmi_bodies", "nmi-bodies.patch"),
                          ("bodies_pt", "nmi-bodies.patch",
                           "--per-thread")])
        for name, files in (
                ("nmi-bodies.patch", ["sys/amd64/amd64/trap.c",
                                      "sys/x86/x86/cpu_machdep.c",
                                      "sys/x86/x86/mca.c"]),
                ("nmi-bodies-14.patch", ["sys/amd64/amd64/trap.c",
                                         "sys/x86/x86/mca.c"])):
            with open(os.path.join(RK, name)) as f:
                patch = f.read()
            self.assertEqual(re.findall(r"(?m)^\+\+\+ b/(\S+)$", patch),
                             files)
            # Made for the files without kernel/, which adds its lines
            # elsewhere.
            self.assertNotRegex(patch, "(?i)livepatch|(trap|intr)1")

    def test_a_patch_for_freebsd_14(self):
        """run-cycle.sh takes NAME-14.patch where there is one, on a tree
        of FreeBSD 14 only."""
        with open(os.path.join(ROOT, "tools", "vmtest", "run-cycle.sh")) as f:
            text = f.read()
        part = text[text.index("\tif [ \"$(awk '$1 == \"#define\""):]
        part = part[:part.index("\n\tfi\n") + 5]
        tmp = tempfile.mkdtemp(prefix="kpb-rc.")
        try:
            os.makedirs(os.path.join(tmp, "sys", "sys"))
            for name in ("a.patch", "a-14.patch", "b.patch"):
                with open(os.path.join(tmp, name), "w"):
                    pass
            lines = ["one %s/a.patch --per-thread --hooks h.c" % tmp,
                     "two %s/b.patch" % tmp, "three %s/a.patch" % tmp]
            for version, name in ((1405000, "a-14"), (1500000, "a"),
                                  (1600034, "a")):
                with open(os.path.join(tmp, "sys", "sys", "param.h"),
                          "w") as f:
                    f.write("#undef __FreeBSD_version\n"
                            "#define __FreeBSD_version %d\n" % version)
                with open(os.path.join(tmp, "modules.txt"), "w") as f:
                    f.write("\n".join(lines) + "\n")
                subprocess.run(["bash", "-euc", part], check=True,
                               env=dict(os.environ, SRC=tmp, WORK=tmp))
                with open(os.path.join(tmp, "modules.txt")) as f:
                    self.assertEqual(
                        f.read().splitlines(),
                        [ln.replace("/a.", "/%s." % name) for ln in lines])
        finally:
            shutil.rmtree(tmp)

    def test_probes_of_its_own(self):
        """dtrace.vm: two DTrace SDT probes that the module defines, one
        with its only site at the start of a function, where the patch
        puts its jump."""
        for arch in ("amd64", "aarch64"):
            self.assertIn("kpbmod_sdt.c", self.sources(arch))
        text = self.read("kpbmod_sdt.c")
        self.assertIn("SDT_PROVIDER_DEFINE(kpbmod);\n", text)
        self.assertEqual(re.findall(r"(?m)^SDT_PROBE_DEFINE\d\(kpbmod, , , "
                                    r"(\w+)", text), ["enter", "odd"])
        self.assertEqual(re.findall(r"\tSDT_PROBE\d\(kpbmod, , , (\w+)",
                                    text), ["enter", "odd", "odd"])
        self.assertIn("\nkpbmod_sdt_enter(void)\n{\n\n"
                      "\tSDT_PROBE0(kpbmod, , , enter);\n", text)
        for name in self.STATICS:
            self.assertNotRegex(text, r"\b%s\b" % name)
        with open(os.path.join(RK, "module-sdt.patch")) as f:
            patch = f.read()
        self.assertIn("+\tkpbmod_sdt_calls += 1000;\n", patch)
        self.assertIn("+\treturn (v + 1001);\n", patch)
        with open(os.path.join(RK, "dtrace.vm")) as f:
            script = f.read()
        self.assertIn("@module own_probes module-sdt.patch\n", script)
        for probe in ("kpbmod:::enter", "kpbmod:::odd"):
            self.assertIn("\ndt_on '%s'\n" % probe, script)

    def test_asleep_in_a_page_fault(self):
        """dtrace.vm: a function whose one read of memory sleeps until
        the script lets the page come, with and without a probe of kinst
        on that instruction."""
        for arch in ("amd64", "aarch64"):
            self.assertIn("kpbmod_fault.c", self.sources(arch))
        text = self.read("kpbmod_fault.c")
        # Something comes before the read, which so lies behind the bytes
        # a jump at the entry replaces.
        self.assertIn("\nkpbmod_fault_read(const volatile int *p)\n{\n"
                      "\tint v;\n\n"
                      "\tatomic_add_int(&kpbmod_fault_reads, 1);\n"
                      "\tv = *p;\n\treturn (v + 1);\n}\n", text)
        # The other function's read is behind its end on arm64 (busy.vm).
        moved = text[text.index("\nkpbmod_moved_read("):]
        moved = moved[:moved.index("\n}\n")]
        self.assertRegex(moved, r'#ifdef __aarch64__\n(.*\n)*'
                         r'.*"\t\.subsection 1\t(.*\n)*.*"\tb\t2b\t(.*\n)*'
                         r"#else\n\tv = \*p;\n#endif\n\treturn \(v \+ 2\);")
        # The pager sleeps without the lock of the object.
        self.assertRegex(text, r"\tVM_OBJECT_WUNLOCK\(object\);\n(.*\n)*"
                               r"\t\ttsleep\(.*\n(.*\n)*"
                               r"\tVM_OBJECT_WLOCK\(object\);\n")
        for name in self.STATICS:
            self.assertNotRegex(text, r"\b%s\b" % name)
        with open(os.path.join(RK, "module-fault.patch")) as f:
            patch = f.read()
        self.assertIn("+\treturn (v + 1001);\n", patch)
        self.assertIn("+\treturn (v + 1002);\n", patch)
        with open(os.path.join(RK, "busy.vm")) as f:
            script = f.read()
        self.assertIn("\n@module mod_fault module-fault.patch\n", script)
        self.assertIn(" is in kpbmod_moved_read ", script)
        with open(os.path.join(RK, "dtrace.vm")) as f:
            script = f.read()
        self.assertIn("@module mod_fault module-fault.patch\n", script)
        for where in ("kpbmod.ko:", "mod_fault.ko:__kpb_new_0_"):
            self.assertIn('\nfault_on "kinst:%skpbmod_fault_read:$off"\n' %
                          where, script)

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_patches_apply(self):
        """The parts of the patches for the module apply to its files,
        where run-cycle.sh puts them."""
        seen = set()
        for name in ("module-statics.patch", "module-two.patch",
                     "module-hold.patch", "module-hold-all.patch",
                     "module-nmi.patch", "module-stale.patch",
                     "module-back.patch", "module-entry.patch",
                     "module-sdt.patch", "module-fault.patch",
                     "module-call.patch", "module-cold.patch"):
            with open(os.path.join(RK, name)) as f:
                parts = re.split(r"(?m)^(?=--- a/)", f.read())
            for part in parts:
                m = re.match(r"--- a/(sys/modules/kpbmod/(\S+))", part)
                if not m:
                    continue
                tmp = tempfile.mkdtemp(prefix="kpb-vm.")
                self.addCleanup(shutil.rmtree, tmp, True)
                shutil.copytree(self.MOD,
                                os.path.join(tmp, "sys/modules/kpbmod"))
                p = subprocess.Popen(["patch", "-p1", "-s", "-F0"], cwd=tmp,
                                     stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT,
                                     universal_newlines=True)
                out, _ = p.communicate(part)
                self.assertEqual(p.returncode, 0, (name, out))
                with open(os.path.join(tmp, m.group(1))) as f:
                    self.assertNotEqual(f.read(), self.read(m.group(2)))
                seen.add(m.group(2))
        self.assertEqual(seen, {"kpbmod_a.c", "kpbmod_b.c",
                                "kpbmod_nmi.c", "kpbmod_stale.c",
                                "kpbmod_back.c", "kpbmod_entry.c",
                                "kpbmod_sdt.c", "kpbmod_fault.c",
                                "kpbmod_call.c", "kpbmod_cold.c"})


class ExternalTestModuleTest(unittest.TestCase):
    """tests/realkernel/extmod, the module of extmod.vm that
    run-cycle.sh builds outside the kernel build, and its patch."""

    MOD = os.path.join(RK, "extmod")

    def read(self, name):
        with open(os.path.join(self.MOD, name)) as f:
            return f.read()

    def test_same_static_names_in_both_files(self):
        for name in ("kpbext_a.c", "kpbext_b.c"):
            text = self.read(name)
            self.assertIn("static int kpbext_value = ", text)
            for fn in ("kpbext_add", "kpbext_show"):
                self.assertRegex(text, r"(?m)^static [^;]*\n%s\(" % fn,
                                 (name, fn))
        self.assertRegex(self.read("kpbext_a.c"), r"(?m)^int\nkpbext_scale\(")
        self.assertIn("kpbext_scale(3)", self.read("kpbext_b.c"))

    def test_it_is_built_like_a_port(self):
        """No debug information (so no kpbext.ko.full), and nothing of
        the kernel build's directories."""
        text = self.read("Makefile")
        self.assertIn("kpbext_a.c kpbext_b.c", text)
        self.assertIn(".include <bsd.kmod.mk>", text)
        self.assertNotIn("DEBUG_FLAGS", text)
        self.assertNotIn("KERNBUILDDIR", text)
        with open(os.path.join(ROOT, "tools", "vmtest", "run-cycle.sh")) as f:
            sh = f.read()
        self.assertIn('if ($i == "--module-dir")', sh)
        self.assertRegex(sh, r"-C \S+ SYSDIR='\$SRC/sys'")
        _items, mods = vm.parse_script(os.path.join(RK, "extmod.vm"))
        self.assertEqual(mods, [
            ("ext_fix", os.path.join(RK, "extmod.patch"),
             "--module-dir", self.MOD),
            ("ext_both", os.path.join(RK, "extmod-both.patch"),
             "--module-dir", self.MOD, "--kernel-patch",
             os.path.join(RK, "extmod-kernel.patch"))])
        # The kernel configurations do not build it.
        for conf in os.listdir(RK):
            if conf.startswith(("LIVEPATCH", "KPATCH")):
                with open(os.path.join(RK, conf)) as f:
                    self.assertNotIn("kpbext", f.read(), conf)

    def test_headers(self):
        for name in os.listdir(self.MOD):
            head = self.read(name)[:1600]
            self.assertIn("(kpatch-build)", head, name)
            for field in ("Author: Vladyslav V. Prodan",
                          "Contact: github.com/click0", "Version: ",
                          "Idea: Federico Angelilli"):
                self.assertIn(field, head, name)

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_patch_applies(self):
        """The patch names its files from the module's directory."""
        tmp = tempfile.mkdtemp(prefix="kpb-vm.")
        self.addCleanup(shutil.rmtree, tmp, True)
        mod = os.path.join(tmp, "extmod")
        shutil.copytree(self.MOD, mod)
        with open(os.path.join(RK, "extmod.patch")) as f:
            res = subprocess.run(["patch", "-p1", "-s", "-F0"], cwd=mod,
                                 stdin=f, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT,
                                 universal_newlines=True)
        self.assertEqual(res.returncode, 0, res.stdout)
        with open(os.path.join(mod, "kpbext_b.c")) as f:
            self.assertIn("7000 + kpbext_value", f.read())
        with open(os.path.join(mod, "kpbext_a.c")) as f:
            self.assertEqual(f.read(), self.read("kpbext_a.c"))

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_the_patch_with_the_kernel(self):
        """ext_both: the module's half names its file from the module's
        directory and calls what the kernel's half adds to the tree."""
        tmp = tempfile.mkdtemp(prefix="kpb-vm.")
        self.addCleanup(shutil.rmtree, tmp, True)
        mod = os.path.join(tmp, "extmod")
        shutil.copytree(self.MOD, mod)
        with open(os.path.join(RK, "extmod-both.patch")) as f:
            res = subprocess.run(["patch", "-p1", "-s", "-F0"], cwd=mod,
                                 stdin=f, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT,
                                 universal_newlines=True)
        self.assertEqual(res.returncode, 0, res.stdout)
        with open(os.path.join(mod, "kpbext_b.c")) as f:
            text = f.read()
        self.assertIn("int\tkpb_ext_base(void);", text)
        self.assertIn("7000 + kpbext_value + kpb_ext_base()", text)
        with open(os.path.join(RK, "extmod-kernel.patch")) as f:
            kernel = f.read()
        self.assertTrue(kernel.startswith("--- a/sys/kern/kern_mib.c\n"))
        self.assertRegex(kernel, r"(?m)^\+kpb_ext_base\(void\)$")
        self.assertIn("+\treturn (300);", kernel)
        self.assertIn('"kpatched " MACHINE_ARCH;', kernel)
        with open(os.path.join(RK, "extmod.vm")) as f:
            script = f.read()
        # 2 + 20 + 30, and 7000 + 20 + 300 more.
        self.assertIn("@expect (?m)^7372\\s*$", script)


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class PortModuleTest(unittest.TestCase):
    """port.vm: the module of a port, whose source run-cycle.sh fetches
    at the commit tests/realkernel/ports/re/SOURCE names."""

    PORT = os.path.join(RK, "ports", "re")
    FETCH = os.path.join(ROOT, "tools", "vmtest", "fetch-source.sh")

    def test_source(self):
        with open(os.path.join(self.PORT, "SOURCE")) as f:
            text = f.read()
        for field in ("Author: Vladyslav V. Prodan",
                      "Contact: github.com/click0", "Version: ",
                      "Idea: Federico Angelilli", "net/realtek-re-kmod"):
            self.assertIn(field, text)
        self.assertRegex(text, r"(?m)^REPO=https://github\.com/"
                         r"alexdupre/rtl_bsd_drv$")
        self.assertRegex(text, r"(?m)^REF=[0-9a-f]{40}$")
        # Nothing of the driver is kept here.
        self.assertEqual(os.listdir(self.PORT), ["SOURCE"])
        _items, mods = vm.parse_script(os.path.join(RK, "port.vm"))
        self.assertEqual(mods, [("re_probe", os.path.join(
            RK, "re-probe.patch"), "--module-dir", self.PORT)])
        with open(os.path.join(ROOT, "tools", "vmtest", "run-cycle.sh")) as f:
            sh = f.read()
        self.assertIn('if [ -f "$d/SOURCE" ]', sh)
        self.assertIn("fetch-source.sh", sh)

    def fetch(self, source, dest):
        d = os.path.dirname(source)
        return subprocess.run(["sh", self.FETCH, d, dest],
                              stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT,
                              universal_newlines=True)

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_fetch_source(self):
        tmp = tempfile.mkdtemp(prefix="kpb-fetch.")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = os.path.join(tmp, "repo")
        os.makedirs(repo)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

        def git(*args):
            return subprocess.run(["git", "-C", repo] + list(args), env=env,
                                  check=True, stdout=subprocess.PIPE,
                                  universal_newlines=True).stdout.strip()
        git("init", "-q")
        with open(os.path.join(repo, "Makefile"), "w") as f:
            f.write("KMOD= m\n")
        git("add", "Makefile")
        git("commit", "-q", "-m", "one")
        first = git("rev-parse", "HEAD")
        with open(os.path.join(repo, "Makefile"), "w") as f:
            f.write("KMOD= m2\n")
        git("commit", "-q", "-a", "-m", "two")
        src = os.path.join(tmp, "port", "SOURCE")
        os.makedirs(os.path.dirname(src))
        dest = os.path.join(tmp, "dest")

        def source(repo_, ref):
            with open(src, "w") as f:
                f.write("# a port\nREPO=%s\nREF=%s\n" % (repo_, ref))
        # Not an https address, not a full commit id: nothing is fetched.
        source("http://example.org/x", first)
        res = self.fetch(src, dest)
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("REPO is not an https:// address", res.stdout)
        source("https://example.org/x", first[:12])
        res = self.fetch(src, dest)
        self.assertIn("REF is not a full commit id", res.stdout)
        source("https://example.org/x", "main")
        self.assertIn("REF is not a commit id", self.fetch(src, dest).stdout)
        self.assertFalse(os.path.exists(dest))
        # The first commit, not the newest: a file:// repository stands
        # for the https one here.
        with open(self.FETCH) as f:
            script = f.read().replace("https://*) ;;", "https://*|file://*) ;;")
        self.FETCH = os.path.join(tmp, "fetch-source.sh")
        with open(self.FETCH, "w") as f:
            f.write(script)
        source("file://" + repo, first)
        res = self.fetch(src, dest)
        self.assertEqual(res.returncode, 0, res.stdout)
        with open(os.path.join(dest, "Makefile")) as f:
            self.assertEqual(f.read(), "KMOD= m\n")
        self.assertNotIn(".git", os.listdir(dest))
        # A second time it leaves the files as they are: a build there
        # keeps its timestamps.
        old = os.stat(os.path.join(dest, "Makefile")).st_mtime_ns
        os.utime(os.path.join(dest, "Makefile"), ns=(old - 10 ** 9,) * 2)
        res = self.fetch(src, dest)
        self.assertEqual((res.returncode, res.stdout), (0, ""))
        self.assertEqual(os.stat(os.path.join(dest, "Makefile")).st_mtime_ns,
                         old - 10 ** 9)
        # Another commit: the directory is made again.
        source("file://" + repo, git("rev-parse", "HEAD"))
        self.assertEqual(self.fetch(src, dest).returncode, 0)
        with open(os.path.join(dest, "Makefile")) as f:
            self.assertEqual(f.read(), "KMOD= m2\n")

    def test_patch_names_the_driver(self):
        """The patch names its file from the module's directory, and
        adds a line to re_probe() that says it was called."""
        with open(os.path.join(RK, "re-probe.patch")) as f:
            text = f.read()
        self.assertTrue(text.startswith("--- a/if_re.c\n+++ b/if_re.c\n"))
        self.assertIn('+        printf("kpbtest: re_probe %04x:%04x\\n"',
                      text)
        self.assertIn("kpatch-build test", text)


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

    def test_in_place(self):
        # A patch names the build of its module by the code, so the file
        # that the tool reads is the one that is loaded.
        from kpb.kernel import ModuleImage
        ko, plain = self.build(self.ASM), os.path.join(self.tmp, "plain.ko")
        src = os.path.join(self.tmp, "m.s")
        with open(src, "w") as fh:
            fh.write("\t.text\nf:\n\tretq\n")
        subprocess.check_call(["clang", "--target=x86_64-unknown-freebsd14.0",
                               "-c", src, "-o", plain])
        out = os.path.join(self.tmp, "out.ko")
        self.assertEqual(relaxko.main([ko, out]), 0)
        self.assertNotEqual(ModuleImage(ko).func_id(),
                            ModuleImage(out).func_id())
        os.chmod(ko, 0o444)
        for f in (ko, plain):
            os.utime(f, ns=(10 ** 18, 10 ** 18 + 7))
        inode = os.stat(plain).st_ino
        self.assertEqual(relaxko.main(["--in-place", ko, plain]), 0)
        with open(ko, "rb") as a, open(out, "rb") as b:
            self.assertEqual(a.read(), b.read())
        for f in (ko, plain):
            self.assertEqual(os.stat(f).st_mtime_ns, 10 ** 18 + 7)
        self.assertEqual(os.stat(ko).st_mode & 0o777, 0o444)
        # What needs nothing is left alone; so is all of it now.
        self.assertEqual(os.stat(plain).st_ino, inode)
        inode = os.stat(ko).st_ino
        self.assertEqual(relaxko.main(["--in-place", ko]), 0)
        self.assertEqual(os.stat(ko).st_ino, inode)
        self.assertEqual(sorted(f for f in os.listdir(self.tmp)
                                if f.endswith(".relaxed")), [])
        with open(plain, "w") as fh:
            fh.write("not a module\n")
        self.assertEqual(relaxko.main(["--in-place", plain, ko]), 1)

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
