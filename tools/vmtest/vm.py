#!/usr/bin/env python3
"""vm.py — drive a FreeBSD VM in QEMU over its serial console (kpatch-build)

Boots a FreeBSD BASIC-CI image (serial console, root without password),
logs in, and runs a script of shell commands, recording everything the
console prints.  Used by the real-kernel test in docs/CLOUD-TEST.md.

Script format (one item per line):

    command ...         run in the VM's shell; its exit status is recorded
    @reboot [command]   run 'reboot' (or the command), wait for login again
    @expect REGEX       the output of the previous command must match;
                        ${VAR} is replaced with the host environment's VAR
    @expect-rc N        the previous command must have exited with N
    # comment           ignored

The run stops at the first failed @expect or @expect-rc (exit status 1).
A kernel panic or a ddb prompt stops it as well: the driver runs 'bt'
and 'show registers' in ddb, saves the output and exits with status 3.

Needs python3-pexpect (tools/cloud-setup.sh installs it).  This helper runs
on the Linux test host only; the tool itself stays standard library only.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import argparse
import os
import re
import sys
import time

try:
    import pexpect
except ImportError:
    sys.exit("vm.py: python3-pexpect is required (tools/cloud-setup.sh)")

PROMPT = "KPB> "
# The command that sets the prompt is typed as KPB''>, so its echo never
# matches the prompt itself.
SET_PROMPT = "PS1='KPB''> '; export PS1; stty -echoctl cols 300 2>/dev/null"
PANIC = re.compile(r"(panic: .*|Fatal trap \d+.*|\bdb> )")
RC = re.compile(r"__KPB_RC=(\d+)")


class VMError(Exception):
    pass


class Panic(Exception):
    pass


class VM:
    def __init__(self, args, logfh):
        self.args = args
        self.log = logfh
        self.child = None

    def qemu_argv(self):
        a = self.args
        argv = ["qemu-system-x86_64", "-m", str(a.mem), "-smp", str(a.smp),
                "-nographic"]
        if a.no_reboot:
            argv.append("-no-reboot")
        if a.kvm:
            argv += ["-enable-kvm", "-cpu", "host"]
        else:
            argv += ["-cpu", a.cpu]
        argv += ["-drive", "file=%s,format=raw,if=virtio" % a.image]
        for x in a.xfer or ():
            argv += ["-drive", "file=%s,format=raw,if=virtio" % x]
        argv += ["-netdev", "user,id=n0",
                 "-device", "virtio-net-pci,netdev=n0"]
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
        self.child.sendline("%s; echo __KPB_RC=$?" % cmd)
        self.expect([RC], timeout)
        rc = int(self.child.match.group(1))
        out = self.child.before
        self.expect([re.escape(PROMPT)], 120)
        # Drop the echoed command line.
        lines = out.replace("\r", "").split("\n")
        return rc, "\n".join(lines[1:])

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

    def stop(self):
        if self.child is not None and self.child.isalive():
            self.child.terminate(force=True)


def parse_script(path):
    items = []
    with open(path) as fh:
        for n, line in enumerate(fh, 1):
            line = line.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            items.append((n, line))
    return items


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--image", required=True, help="boot disk (raw)")
    p.add_argument("--xfer", action="append",
                   help="extra raw disk(s), e.g. a FAT transfer disk")
    p.add_argument("--log", default="vm.log", help="console log file")
    p.add_argument("--mem", type=int, default=2048)
    p.add_argument("--smp", type=int, default=2)
    p.add_argument("--cpu", default="qemu64",
                   help="QEMU CPU model without KVM (default qemu64: no FRED)")
    p.add_argument("--kvm", action="store_true", help="use /dev/kvm")
    p.add_argument("--boot-timeout", type=int, default=1200,
                   help="seconds to wait for the login prompt")
    p.add_argument("--cmd-timeout", type=int, default=600)
    p.add_argument("--no-reboot", action="store_true",
                   help="pass -no-reboot to QEMU (a reboot ends the run)")
    p.add_argument("script", help="commands to run, see the module doc")
    a = p.parse_args(argv)

    items = parse_script(a.script)
    with open(a.log, "a") as logfh:
        vm = VM(a, logfh)
        status = 0
        last_rc, last_out = None, ""
        try:
            vm.start()
            vm.login()
            for n, line in items:
                s = line.strip()
                if s.startswith("@reboot"):
                    cmd = s[len("@reboot"):].strip() or "reboot"
                    vm.note("line %d: %s, then waiting for login" % (n, cmd))
                    vm.child.sendline(cmd)
                    vm.login()
                    continue
                if s.startswith("@expect-rc"):
                    want = int(s.split()[1])
                    if last_rc != want:
                        vm.note("line %d: FAILED: exit status %s, expected %d"
                                % (n, last_rc, want))
                        status = 1
                        break
                    continue
                if s.startswith("@expect"):
                    rx = re.sub(r"\$\{(\w+)\}",
                                lambda m: os.environ.get(m.group(1), ""),
                                s[len("@expect"):].strip())
                    if not re.search(rx, last_out):
                        vm.note("line %d: FAILED: output does not match %r"
                                % (n, rx))
                        status = 1
                        break
                    vm.note("line %d: ok, matches %r" % (n, rx))
                    continue
                vm.note("line %d: %s" % (n, s))
                last_rc, last_out = vm.run(s, a.cmd_timeout)
                vm.note("line %d: exit status %d" % (n, last_rc))
        except Panic as e:
            vm.note("KERNEL PANIC: %s" % e)
            vm.ddb()
            vm.note("ddb output saved; stopping")
            status = 3
        except VMError as e:
            vm.note("ERROR: %s" % e)
            status = 2
        finally:
            if status == 0:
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
