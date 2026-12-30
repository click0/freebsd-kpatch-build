#!/usr/bin/env python3
"""vm.py — drive a FreeBSD VM in QEMU over its serial console (kpatch-build)

Boots a FreeBSD BASIC-CI image (serial console, root without password),
logs in, and runs a script of shell commands, recording everything the
console prints.  Used by the real-kernel test in docs/CLOUD-TEST.md.

Script format (one item per line):

    command ...         run in the VM's shell; its exit status is recorded
    @reboot [command]   run 'reboot' (or the command), then boot again in a
                        new QEMU and wait for login (VM.reboot())
    @expect REGEX       the output of the previous command must match;
                        ${VAR} is replaced with the host environment's VAR
    @expect-rc N        the previous command must have exited with N
    @include FILE       the items of FILE (relative to this script); a file
                        included again in the same run is skipped, so
                        several scripts can share one boot (boot.vm)
    @module NAME PATCH [ARG...]
                        the script loads NAME.ko built from PATCH (relative
                        to the script) with the further arguments for
                        'kpatch-build build' (one that names a file next
                        to the script, as in '--hooks hooks.c', is taken
                        as that file, and so is the directory after
                        --module-dir); read by run-cycle.sh (--modules),
                        skipped when running
    @fuzz NAME COUNT [SEED]
                        the script wants COUNT damaged copies of NAME.ko
                        (fuzzmod.py, seed SEED or 1) on the transfer disk;
                        read by run-cycle.sh (--fuzz), skipped when running
    @timeout SECONDS    time limit of the next command (default
                        --cmd-timeout)
    @nmi PER_SECOND     while the next command runs, QEMU sends the guest
                        that many NMIs a second (inject-nmi over QMP, to
                        every CPU); how many were sent goes to the log
    @mce PER_SECOND     the same with machine checks (the monitor's mce
                        command, one CPU after the other): an error that
                        is uncorrected and not enabled (MCE_STATUS),
                        which the handler of the guest returns from
                        (a command takes @nmi or @mce, not both).  The
                        command should start few programs: see
                        VM.settle()
    # comment           ignored

The run stops at the first failed @expect or @expect-rc (exit status 1).
QEMU runs with -no-reboot: a reboot that no @reboot asked for ends the
run ("QEMU exited", status 2).
A kernel panic or a ddb prompt stops it as well: the driver runs 'bt'
and 'show registers' in ddb, saves the output and exits with status 3.
A command that does not end in its time stops the run too (status 2);
the log then gets what can tell why: the command is interrupted and the
state of the system read (HANG_COMMANDS), or, when the guest no longer
answers, the QEMU monitor shows the registers of every CPU and an NMI
from it takes the guest into ddb for the processes, the CPUs and the
locks held (HANG_DDB), and a backtrace of every thread that is on a
CPU and not its idle thread (running_threads()).

Needs python3-pexpect (tools/cloud-setup.sh installs it).  This helper runs
on the Linux test host only; the tool itself stays standard library only.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import argparse
import json
import os
import re
import socket
import sys
import threading
import time

try:
    import pexpect
except ImportError:
    pexpect = None

PROMPT = "KPB> "
# The command that sets the prompt is typed as KPB''>, so its echo never
# matches the prompt itself.
SET_PROMPT = "PS1='KPB''> '; export PS1; stty -echoctl cols 300 2>/dev/null"
# Not savecore's "reboot after panic: ..." at the boot after one.
PANIC = re.compile(r"((?<!reboot after )panic: .*|Fatal trap \d+.*|\bdb> )")
# Typed behind every command.
ASK_RC = "; echo __KPB_RC=$?"
# The status with what follows it: the console may hand over
# "__KPB_RC=12" before the "4" of 124.  That is the end of the line
# ("\r\r\n" on the guest's console) or a message of the kernel that came
# before it.
RC = re.compile(r"__KPB_RC=(\d+)(?=\D)")
# After a command that did not end: what the guest is asked, if it still
# answers, and what ddb is asked when it does not.
HANG_COMMANDS = (
    "sysctl kern.patch",
    "dmesg | tail -n 30",
    "ps -axl | tail -n 40",
    "procstat -kk -a | grep -v -e ' idle ' -e ' intr ' | tail -n 60",
)
HANG_DDB = ("ps", "show allpcpu", "show alllocks", "bt")
PCPU_THREAD = re.compile(r"^(curthread|idlethread)\s*=\s*(0x[0-9a-f]+):"
                         r".*?\btid (\d+)", re.M)
# A line goes to the guest in pieces of this many characters, PAUSE
# seconds apart.  The guest's uart(4) keeps 384 received characters for
# its tty; QEMU hands it a whole line at once, and what is over is lost
# with the newline: the command then never runs, which looks like a
# guest that hangs.
PIECE = 96
PAUSE = 0.05
# How long the guest may take to go down at an @reboot.
SHUTDOWN_TIMEOUT = 300


class VMError(Exception):
    pass


class Panic(Exception):
    pass


# A machine check for QEMU's mce command: bank 1, valid and uncorrected,
# reporting not enabled (FreeBSD's handler takes that for a spurious one
# and returns); in MCG_STATUS a machine check in progress whose
# interrupted code can go on (MCIP, RIPV).  A processor shuts down at a
# machine check that finds MCIP still set, and QEMU resets the guest when
# it is asked to send such a one ("Previous MCE still in progress", which
# the sender reports).  Without MCIP the second one would overwrite the
# frame of the first on the handler's stack.
MCE_STATUS = 0xa000000000000000
MCE_COMMAND = "mce %%d 1 %#x 0x5 0 0" % MCE_STATUS

# How full QEMU's buffer of translated code is, in what the monitor's
# "info jit" says, and how full it may be when machine checks begin.
CODE_BUFFER = re.compile(r"gen code size\s+(\d+)/(\d+)")
SETTLE_BELOW = 0.5
# A command for the guest that makes QEMU translate code: each program
# that starts has addresses of its own, and its code is translated anew.
SETTLE_COMMAND = ("i=0; while [ $i -lt 25 ]; do /bin/ls / > /dev/null; "
                  "i=$((i + 1)); done")
SETTLE_ROUNDS = 60


class Qmp:
    """A conversation with QEMU's QMP socket, which takes one at a time."""

    def __init__(self, path, timeout=30):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.fh = None
        try:
            self.sock.settimeout(timeout)
            self.sock.connect(path)
            self.fh = self.sock.makefile("rw")
            self.reply()
            self.command("qmp_capabilities")
        except (OSError, ValueError):
            self.close()
            raise

    def reply(self):
        """The greeting or the answer to a command; events are skipped."""
        while True:
            line = self.fh.readline()
            if not line:
                raise OSError("QMP connection closed")
            msg = json.loads(line)
            if "error" in msg:
                raise OSError("QMP: %s" % msg["error"].get("desc"))
            if "return" in msg or "QMP" in msg:
                return msg.get("return")

    def command(self, name, **arguments):
        msg = {"execute": name}
        if arguments:
            msg["arguments"] = arguments
        self.fh.write(json.dumps(msg) + "\n")
        self.fh.flush()
        return self.reply()

    def human(self, line):
        """A command of the human monitor; what the monitor says to it."""
        said = self.command("human-monitor-command",
                            **{"command-line": line})
        return said if isinstance(said, str) else ""

    def close(self):
        if self.fh is not None:
            self.fh.close()
        self.sock.close()


def code_buffer(qmp):
    """How full QEMU's buffer of translated code is, 0 to 1; None when
    the monitor does not say (QEMU does not translate: KVM)."""
    m = CODE_BUFFER.search(qmp.human("info jit"))
    if m is None or int(m.group(2)) == 0:
        return None
    return int(m.group(1)) / int(m.group(2))


class Nmis(threading.Thread):
    """Sends the guest NMIs over QEMU's QMP socket until stop(); with
    cpus, machine checks to that many CPUs in turn instead."""

    what = "NMIs"

    def __init__(self, path, rate, cpus=0):
        threading.Thread.__init__(self)
        self.daemon = True
        self.path = path
        self.period = 1.0 / rate
        self.cpus = cpus
        if cpus:
            self.what = "machine checks"
        self.sent = 0
        self.error = None
        self.halt = threading.Event()

    def inject(self, qmp):
        if not self.cpus:
            qmp.command("inject-nmi")
            return
        # The monitor says why it did not send one (reporting disabled
        # in the guest), or that it reset the guest instead (the CPU had
        # not finished with the one before).
        said = qmp.human(MCE_COMMAND % (self.sent % self.cpus))
        if said.strip():
            raise OSError("mce: %s" % said.strip())

    def run(self):
        qmp = None
        try:
            qmp = Qmp(self.path)
            while not self.halt.is_set():
                self.inject(qmp)
                self.sent += 1
                self.halt.wait(self.period)
        except (OSError, ValueError) as e:
            self.error = str(e)
        finally:
            if qmp is not None:
                qmp.close()

    def stop(self):
        self.halt.set()
        self.join(60)


# QEMU for each architecture: the program, its machine, the CPU model.
# An arm64 guest starts from UEFI (qemu-efi-aarch64 of the host).  Its
# pointer authentication uses QEMU's own hash: the architected one takes
# most of the time of a kernel that signs every return address.
MACHINES = {
    "amd64": ("qemu-system-x86_64", [], "qemu64"),
    "arm64": ("qemu-system-aarch64",
              ["-machine", "virt,gic-version=3",
               "-bios", os.environ.get(
                   "KPB_EFI", "/usr/share/qemu-efi-aarch64/QEMU_EFI.fd")],
              "max,pauth-impdef=on"),
}


def without_echo(out):
    """What a command wrote: out without the echo of its line, which a
    message of the kernel can break in two."""
    out = out.replace("\r", "")
    return out[max(out.find(ASK_RC), 0):].partition("\n")[2]


class VM:
    def __init__(self, args, logfh):
        self.args = args
        self.log = logfh
        self.child = None
        self.qmp = None             # QMP socket, once QEMU has one

    def qemu_argv(self):
        a = self.args
        # -no-reboot: QEMU exits when the guest resets (see reboot()).
        prog, machine, cpu = MACHINES[a.arch]
        argv = [prog] + machine + ["-m", str(a.mem), "-smp", str(a.smp),
                                   "-nographic", "-no-reboot"]
        if a.kvm:
            argv += ["-enable-kvm", "-cpu", "host"]
        else:
            argv += ["-cpu", a.cpu or cpu]
        argv += ["-drive", "file=%s,format=raw,if=virtio%s" %
                 (a.image, ",snapshot=on" if a.snapshot else "")]
        for x in a.xfer or ():
            argv += ["-drive", "file=%s,format=raw,if=virtio" % x]
        argv += ["-netdev", "user,id=n0",
                 "-device", "virtio-net-pci,netdev=n0"]
        # For @nmi; nobody is waited for.  With a QMP socket QEMU no
        # longer puts its monitor on the console by itself, and hang()
        # needs it there (and Ctrl-C must go to the guest, not to QEMU).
        self.qmp = os.path.abspath(a.log) + ".qmp"
        argv += ["-qmp", "unix:%s,server=on,wait=off" % self.qmp,
                 "-serial", "mon:stdio"]
        return argv

    def start(self):
        argv = self.qemu_argv()
        self.note("starting: " + " ".join(argv))
        self.child = pexpect.spawn(argv[0], argv[1:], encoding="utf-8",
                                   codec_errors="replace", timeout=None,
                                   dimensions=(50, 300))
        self.child.logfile_read = self.log

    def note(self, msg):
        line = "\n[vm.py %s] %s\n" % (time.strftime("%H:%M:%S"), msg)
        self.log.write(line)
        self.log.flush()
        sys.stderr.write(line.lstrip("\n"))
        sys.stderr.flush()

    def expect(self, patterns, timeout):
        """Wait for one of patterns; a panic always wins."""
        pats = [PANIC] + list(patterns)
        try:
            i = self.child.expect(pats, timeout=timeout)
        except pexpect.TIMEOUT:
            raise VMError("timeout after %ds waiting for %r" %
                          (timeout, [getattr(p, "pattern", p)
                                     for p in patterns]))
        except pexpect.EOF:
            raise VMError("QEMU exited")
        if i == 0:
            raise Panic(self.child.match.group(0))
        return i - 1

    def reboot(self, cmd):
        """Reboot the guest by cmd, in a new QEMU.  QEMU keeps what it
        has translated of the guest's code across a reset, by physical
        address, and the guest's memory keeps what the boot before left
        in it.  A kernel stack can then be laid on a page whose code QEMU
        still has translated: a library's, which every program that maps
        it at an address of its own has translated anew (14366
        translations on one page on 2026-12-20).  QEMU checks every
        write to such a page against all of them, and interrupts run on
        that stack too; its CPU no longer came out of its timer
        interrupt, and the boot stopped (docs/UPSTREAM.md, 2026-12-20).
        A new QEMU starts with neither the translations nor the
        memory."""
        self.sendline(cmd)
        try:
            i = self.child.expect([PANIC, pexpect.EOF],
                                  timeout=SHUTDOWN_TIMEOUT)
        except pexpect.TIMEOUT:
            raise VMError("timeout after %ds waiting for QEMU to exit after "
                          "%r" % (SHUTDOWN_TIMEOUT, cmd))
        if i == 0:
            raise Panic(self.child.match.group(0))
        self.child.close()
        self.stop()
        self.start()
        self.login()

    def sendline(self, text):
        """Type a line into the guest, slowly enough for its console."""
        text += "\n"
        for i in range(0, len(text), PIECE):
            if i:
                time.sleep(PAUSE)
            self.child.send(text[i:i + PIECE])

    def login(self):
        self.note("waiting for login prompt")
        self.expect([r"login: "], self.args.boot_timeout)
        self.child.sendline("root")
        i = self.expect([r"Password:", r"[#$] $"], 120)
        if i == 0:
            self.child.sendline("")
            self.expect([r"[#$] $"], 120)
        self.child.sendline(SET_PROMPT)
        self.expect([re.escape(PROMPT)], 120)
        self.note("logged in")

    def run(self, cmd, timeout):
        self.sendline(cmd + ASK_RC)
        self.expect([RC], timeout)
        rc = int(self.child.match.group(1))
        out = self.child.before
        self.expect([re.escape(PROMPT)], 120)
        return rc, without_echo(out)

    def settle(self):
        """Before machine checks are sent: QEMU's buffer of translated
        code must not fill up while they come.  When it is full QEMU
        throws all translations away, and every CPU of the guest then
        takes milliseconds over the first run of its handler; a machine
        check sent at such a time finds the one before in progress on
        its CPU, and QEMU resets the guest.  A guest that starts
        programs one after the other fills the buffer in half a minute
        (1 GB; seen with FreeBSD), so the guest is made to do that until
        QEMU has emptied the buffer, and the command that the machine
        checks are for should start few programs itself."""
        try:
            qmp = Qmp(self.qmp, 120)
        except (OSError, ValueError):
            return                  # the sender will say what is wrong
        try:
            for attempt in range(SETTLE_ROUNDS):
                full = code_buffer(qmp)
                if full is None or full < SETTLE_BELOW:
                    return
                if attempt == 0:
                    self.note("QEMU's buffer of translated code is %d%% "
                              "full: the guest starts programs until QEMU "
                              "has emptied it" % (100 * full))
                self.run(SETTLE_COMMAND, 300)
            self.note("QEMU's buffer of translated code is still %d%% full"
                      % (100 * full))
        except (OSError, ValueError) as e:
            self.note("QEMU's monitor about its translated code: %s" % e)
        finally:
            qmp.close()

    def ddb(self):
        """At a panic: collect a backtrace from ddb, if there is one."""
        try:
            self.child.expect([r"db> "], timeout=60)
        except (pexpect.TIMEOUT, pexpect.EOF):
            return
        for c in ("bt", "show registers", "show thread"):
            self.child.sendline(c)
            try:
                self.child.expect([r"db> "], timeout=60)
            except (pexpect.TIMEOUT, pexpect.EOF):
                return

    def hang(self):
        """After a command that did not end: put into the log what can
        tell why.  Never raises: the run is over either way."""
        try:
            self.child.send("\x03")
            try:
                self.child.expect([re.escape(PROMPT)], timeout=30)
            except pexpect.TIMEOUT:
                self.child.sendline("")
                self.child.expect([re.escape(PROMPT)], timeout=30)
            self.note("the guest answers; its state:")
            for c in HANG_COMMANDS:
                self.sendline(c + ASK_RC)
                self.child.expect([RC], timeout=60)
                self.child.expect([re.escape(PROMPT)], timeout=30)
            return
        except (pexpect.TIMEOUT, pexpect.EOF):
            pass
        self.note("the guest does not answer; where its CPUs are, then "
                  "an NMI from the monitor")
        try:
            # -nographic: Ctrl-A c goes to the monitor and back.
            self.child.send("\x01c")
            self.child.expect([r"\(qemu\) "], timeout=20)
            self.child.sendline("info registers -a")
            self.child.expect([r"\(qemu\) "], timeout=60)
            self.child.sendline("nmi")
            self.child.expect([r"\(qemu\) "], timeout=20)
            self.child.send("\x01c")
            self.child.expect([r"db> "], timeout=60)
            running = []
            for c in ("set $lines = 0",) + HANG_DDB:
                self.child.sendline(c)
                self.child.expect([r"db> "], timeout=120)
                if c == "show allpcpu":
                    running = running_threads(self.child.before)
            for tid in running:
                self.child.sendline("bt %s" % tid)
                self.child.expect([r"db> "], timeout=120)
        except (pexpect.TIMEOUT, pexpect.EOF):
            self.note("no ddb prompt either")

    def stop(self):
        if self.child is not None and self.child.isalive():
            self.child.terminate(force=True)
        if self.qmp is not None:
            try:
                os.unlink(self.qmp)
            except OSError:
                pass


def running_threads(allpcpu):
    """The thread ids of what ddb's 'show allpcpu' finds on the CPUs,
    each CPU's idle thread left out: the threads whose backtraces tell
    where a guest that does not answer is."""
    tids = []
    for block in re.split(r"^cpuid\s*=", allpcpu or "", flags=re.M)[1:]:
        seen = dict((m.group(1), (m.group(2), m.group(3)))
                    for m in PCPU_THREAD.finditer(block))
        cur, idle = seen.get("curthread"), seen.get("idlethread")
        if cur and (not idle or cur[0] != idle[0]) and cur[1] not in tids:
            tids.append(cur[1])
    return tids


def parse_script(path, seen=None, modules=None, fuzz=None):
    """([(label, line), ...], [(name, patch path, argument...), ...]) of
    a script, with @include expanded (each file once) and @module
    collected; @fuzz lines go to the list fuzz as (name, count, seed)."""
    seen = set() if seen is None else seen
    modules = [] if modules is None else modules
    fuzz = [] if fuzz is None else fuzz
    path = os.path.realpath(path)
    if path in seen:
        return [], modules
    seen.add(path)
    base, name = os.path.dirname(path), os.path.basename(path)
    items = []
    sends = None                # @nmi or @mce, for the next command
    with open(path) as fh:
        for n, line in enumerate(fh, 1):
            line = line.rstrip("\n")
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("@include"):
                sub, _ = parse_script(os.path.join(base, s[8:].strip()),
                                      seen, modules, fuzz)
                items.extend(sub)
                continue
            if s.startswith("@module"):
                parts = s.split()
                if len(parts) < 3:
                    sys.exit("vm.py: %s:%d: expected @module NAME PATCH "
                             "[ARG...]" % (name, n))
                # A word that names a file next to the script is that
                # file; so is a directory, as the source directory of
                # a module.
                more = [os.path.join(base, a)
                        if os.path.isfile(os.path.join(base, a)) or
                        (flag in ("--module-dir", "--module-src") and
                         os.path.isdir(os.path.join(base, a))) else a
                        for flag, a in zip(parts[2:], parts[3:])]
                mod = (parts[1], os.path.join(base, parts[2])) + tuple(more)
                same = [m for m in modules if m[0] == mod[0]]
                if same and same[0] != mod:
                    sys.exit("vm.py: %s:%d: module %s is declared "
                             "differently elsewhere" % (name, n, mod[0]))
                if not same:
                    modules.append(mod)
                continue
            if s.startswith("@fuzz"):
                parts = s.split()
                if len(parts) not in (3, 4) or \
                        not all(x.isdigit() for x in parts[2:]):
                    sys.exit("vm.py: %s:%d: expected @fuzz NAME COUNT [SEED]"
                             % (name, n))
                fuzz.append((parts[1], int(parts[2]),
                             int(parts[3]) if len(parts) == 4 else 1))
                continue
            if s.startswith("@timeout") and not s[8:].strip().isdigit():
                sys.exit("vm.py: %s:%d: expected @timeout SECONDS" %
                         (name, n))
            for word in ("@nmi", "@mce"):
                if not s.startswith(word):
                    continue
                if not (s[4:].strip().isdigit() and int(s[4:]) > 0):
                    sys.exit("vm.py: %s:%d: expected %s PER_SECOND" %
                             (name, n, word))
                # The socket of the monitor takes one sender at a time.
                if sends not in (None, word):
                    sys.exit("vm.py: %s:%d: %s and %s for one command" %
                             (name, n, sends, word))
                sends = word
            if not s.startswith("@"):
                sends = None
            items.append(("%s:%d" % (name, n), line))
    return items, modules


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--image", help="boot disk (raw)")
    p.add_argument("--snapshot", action="store_true",
                   help="leave the image as it is: what the guest writes to "
                        "it goes with QEMU (not for a script with @reboot)")
    p.add_argument("--xfer", action="append",
                   help="extra raw disk(s), e.g. a FAT transfer disk")
    p.add_argument("--log", default="vm.log", help="console log file")
    p.add_argument("--mem", type=int, default=2048)
    p.add_argument("--smp", type=int, default=2)
    p.add_argument("--arch", choices=sorted(MACHINES), default="amd64",
                   help="the machine of the image (default amd64)")
    p.add_argument("--cpu",
                   help="QEMU CPU model without KVM (default for amd64: "
                        "qemu64, no FRED; for arm64: max, with BTI and "
                        "pointer authentication)")
    p.add_argument("--kvm", action="store_true", help="use /dev/kvm")
    p.add_argument("--boot-timeout", type=int, default=1200,
                   help="seconds to wait for the login prompt")
    p.add_argument("--cmd-timeout", type=int, default=600)
    p.add_argument("--modules", action="store_true",
                   help="print the script's @module lines (NAME PATCH "
                        "[ARG...]) and exit")
    p.add_argument("--fuzz", action="store_true",
                   help="print the script's @fuzz lines (NAME COUNT SEED) "
                        "and exit")
    p.add_argument("script", help="commands to run, see the module doc")
    a = p.parse_args(argv)

    fuzz = []
    items, modules = parse_script(a.script, fuzz=fuzz)
    if a.modules:
        for mod in modules:
            print(*mod)
        return 0
    if a.fuzz:
        for entry in fuzz:
            print(*entry)
        return 0
    if not a.image:
        p.error("--image is required")
    if a.snapshot and any(line.strip().startswith("@reboot")
                          for _label, line in items):
        p.error("--snapshot: %s has @reboot" % a.script)
    if pexpect is None:
        sys.exit("vm.py: python3-pexpect is required (tools/cloud-setup.sh)")
    with open(a.log, "a") as logfh:
        vm = VM(a, logfh)
        status = 0
        last_rc, last_out = None, ""
        timeout = a.cmd_timeout
        nmi_rate = mce_rate = 0
        try:
            vm.start()
            vm.login()
            for n, line in items:
                s = line.strip()
                if s.startswith("@reboot"):
                    cmd = s[len("@reboot"):].strip() or "reboot"
                    vm.note("%s: %s, then a new QEMU" % (n, cmd))
                    vm.reboot(cmd)
                    continue
                if s.startswith("@expect-rc"):
                    want = int(s.split()[1])
                    if last_rc != want:
                        vm.note("%s: FAILED: exit status %s, expected %d"
                                % (n, last_rc, want))
                        status = 1
                        break
                    continue
                if s.startswith("@expect"):
                    rx = re.sub(r"\$\{(\w+)\}",
                                lambda m: os.environ.get(m.group(1), ""),
                                s[len("@expect"):].strip())
                    if not re.search(rx, last_out):
                        vm.note("%s: FAILED: output does not match %r"
                                % (n, rx))
                        status = 1
                        break
                    vm.note("%s: ok, matches %r" % (n, rx))
                    continue
                if s.startswith("@timeout"):
                    timeout = int(s.split()[1])
                    continue
                if s.startswith("@nmi"):
                    nmi_rate = int(s.split()[1])
                    continue
                if s.startswith("@mce"):
                    mce_rate = int(s.split()[1])
                    continue
                vm.note("%s: %s" % (n, s))
                senders = []
                if nmi_rate:
                    senders.append(Nmis(vm.qmp, nmi_rate))
                if mce_rate:
                    vm.settle()
                    senders.append(Nmis(vm.qmp, mce_rate, a.smp))
                nmi_rate = mce_rate = 0
                for sender in senders:
                    sender.start()
                try:
                    last_rc, last_out = vm.run(s, timeout)
                finally:
                    for sender in senders:
                        sender.stop()
                        vm.note("%s: %d %s sent" % (n, sender.sent,
                                                    sender.what))
                timeout = a.cmd_timeout
                vm.note("%s: exit status %d" % (n, last_rc))
                for sender in senders:
                    if sender.error:
                        raise VMError("%s: %s" % (sender.what, sender.error))
        except Panic as e:
            vm.note("KERNEL PANIC: %s" % e)
            vm.ddb()
            vm.note("ddb output saved; stopping")
            status = 3
        except VMError as e:
            vm.note("ERROR: %s" % e)
            if str(e).startswith("timeout") and vm.child.isalive():
                vm.hang()
            status = 2
        finally:
            # A guest that answered to the last is shut down also when it
            # answered wrongly: its file system is not left half written.
            if status in (0, 1):
                try:
                    vm.child.sendline("shutdown -p now")
                    vm.child.expect([pexpect.EOF], timeout=300)
                except Exception:
                    pass
            vm.stop()
        vm.note("done, status %d, log in %s" % (status, os.path.abspath(a.log)))
    return status


if __name__ == "__main__":
    sys.exit(main())
