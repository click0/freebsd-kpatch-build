# Upstream tracking

The kernel live-patching work by **Federico Angelilli** evolves in public.
This file records which upstream state this repository was last checked
against. `tools/check-upstream.sh` compares it with the current state; a
weekly CI job opens an issue when something moves, and each change gets a
written analysis below.

## Tracked references

The machine-readable copy is [`upstream.lock`](upstream.lock).

| Reference | Value | Meaning |
|---|---|---|
| `fedang/freebsd-src` `gsoc-livepatch` | `4754573dd974` (2026-10-29) | latest work: per-task consistency (WIP) |
| `fedang/freebsd-src` `kpatch-backup` | `ff759c7605d1` (2026-09-08) | code of D59491 |
| `fedang/freebsd-src` `link-elf` | `bb501e5f8aba` (2026-10-06) | "linker: Harden checks for ELFs" |
| `fedang/freebsd-src` `link-set` | `0c9650ba35a3` (2026-10-29) | `linker_set.9`, cleanup of linker-set macros |
| `fedang/freebsd-src` `manpages` | `be76e5c2876c` (2026-10-29) | `smp_rendezvous.9` |
| Phabricator D59491 | Diff 186144, "Needs Review" | review of the subsystem |
| B10 at the tip of `gsoc-livepatch` | present | boot panic (ANALYSIS.md); `tools/b10-workaround.sh check` |

Tests fetch upstream files at `gsoc-livepatch@4754573dd974`
(`tests/fetch_upstream.sh`). When the interface changes (`buildpatch.h`,
`sys/kpatch.h`, `SHN_FREEBSD_KPATCH`), bump the pin there and in
`upstream.lock` together with the code.

## Log

### 2026-12-04: initial review

Full review in [ANALYSIS.md](ANALYSIS.md). Compatibility: `kpatch-build`
0.1.0 generates metadata for the `buildpatch.h` interface of
`gsoc-livepatch@4754573dd974` and has been checked against the
`buildpatch(8)` from that commit.

### 2026-12-05: first real-kernel run

Upstream unchanged since the review (`tools/check-upstream.sh`: no change).
First end-to-end test of `kpatch-build` with the author's kernel side, in
a Claude Code cloud session (Ubuntu 24.04, 4 CPUs, no KVM), following
[CLOUD-TEST.md](CLOUD-TEST.md):

| Item | Value |
|---|---|
| Source | `fedang/freebsd-src` `gsoc-livepatch@4754573dd974` |
| Kernel config | `tests/realkernel/KPATCH-MINI` (MINIMAL-NODEBUG, no modules, no shrink-wrapping) |
| Compiler | Ubuntu clang 18.1.3, ld.lld 18.1.3 (cross-build with `make.py`) |
| VM | QEMU 8.2.2, TCG, `-cpu qemu64 -smp 2`, FreeBSD 15.2-STABLE BASIC-CI image of 2026-11-26 (`1c7d92d51f26`) |
| Patch | `tests/realkernel/hostname.patch` (`sysctl_hostname()` in `kern_mib.c`) |

Results:

1. **The branch tip panics at boot** (new finding B10 in ANALYSIS.md):
   `kthread_add()` is called from a SYSINIT at `SI_SUB_KLD`, before
   `proc0` exists. For the rest of the test the call was moved, in the
   local checkout only, into a separate SYSINIT at `SI_SUB_KTHREAD_INIT`
   (not committed anywhere).
2. `kpatch-build build` inside `make buildenv` (path A) found the one
   affected object, exactly one changed function (`sysctl_hostname`) and
   built `hostname_tag.ko` with `bsd.kmod.mk`, `buildpatch.mk` and the
   upstream `buildpatch(8)`. It first stopped at GOT relocations in the
   patched code (clang 18 and `__stack_chk_guard`), now rewritten by the
   tool; see the toolchain note in ANALYSIS.md §5a.
3. In the VM: `kldload` OK, `kern.patch.hostname_tag.*` present;
   `enable=1` → `kern.patch.trampolines` lists `sysctl_hostname`,
   `kern.hostname` reads `kpatched-freebsd`; `enable=0` → `freebsd`;
   `kldunload` OK, `kldstat` shows only the kernel, the system keeps
   running. Boot also prints `Kernel thread "[kpatch]" (pid 0) exited
   prematurely` (B4).

Times: kernel build from scratch about 1 minute after the toolchain
(1078 objects), incremental rebuild 2 seconds; the whole cycle
(`tools/vmtest/run-cycle.sh`: kernel, patch, two VM boots, checks) about
4 minutes under TCG: builds 5 seconds, boot of the image's own kernel
1 minute, reboot into the test kernel 2.5 minutes, checks 20 seconds.

### 2026-12-05: kernel/ (own kernel side) in the VM

`kernel/` of this repository applied with `kernel/apply.sh` to a stock
tree: `gsoc-livepatch@4754573dd974` with the branch's own kernel changes
reverted (its base, FreeBSD main of late October 2026). Config
`tests/realkernel/LIVEPATCH-MINI` (no shrink-wrap option), same compiler,
QEMU and image as above. `patches/link_elf_obj.c.diff` also applies
(with line offsets) to `sys/kern/link_elf_obj.c` of FreeBSD main as of
2026-12-05; a kernel from main was not built.

| Test | Result |
|---|---|
| build | kernel without warnings; toolchain bootstrap 2.5 min, kernel 1.3 min for a new tree |
| `hostname.vm` | pass: `kldload`, `kern.patch.hostname_tag.{enable,syms,file}`, enable → `kpatched-freebsd`, trampolines list `sysctl_hostname`, disable, `kldunload` |
| `nanosleep.vm` | pass: with `sleep 300` blocked in `kern_clock_nanosleep()`, `enable=1` fails with `EBUSY` after the retries and the console names the thread: `thread 100060 (pid 1467, sleep) is in kern_clock_nanosleep (0xffffffff8057f672)`, which is `kern_clock_nanosleep+0x252` in `procstat -kk`; after `pkill sleep` it succeeds; `sleep 4242` fails with `EDOM`; `sleep 4243` clears `nanosleep_precise` (`movb $0` into `.data.read_mostly`, reloc through `SHN_FREEBSD_KPATCH`) and `kern.timecounter.nanosleep_precise` reads 0; `kldunload` refused while enabled; after disable `sleep 4242` sleeps again; unload OK |

Each cycle took about 4 minutes, as with the upstream branch. The B10
panic does not apply: `kernel/` creates no kernel thread.

### 2026-12-06: kernel/ under load on a debug kernel

Same tree and image as above. Config `tests/realkernel/LIVEPATCH-DEBUG`
(`MINIMAL`, whose `std.debug` brings `INVARIANTS`, `WITNESS`,
`QUEUE_MACRO_DEBUG_TRASH`, `DDB`), QEMU with 4 CPUs (`SMP=4`), new script
`tests/realkernel/stress.vm`. On this kernel `hostname.patch` changes five
functions of `kern_mib.c` and `nanosleep.patch` sixteen of `kern_time.c`:
lock and assertion macros embed `__LINE__`, so every function below the
inserted lines differs.

The first run found a bug. Enabling worked, but a disable never succeeded:
`thread 100048 (pid 0, acpi_task_2) is in hostname_tag.ko
(0xffffffff81a19868)`, 217 times until the VM timed out. The address lies
in the module's `.rodata`, in the middle of a string: a stale word on the
stack of an idle kernel thread, not a thread in the module. It probably
dates from before the module was loaded there (the addresses after the
kernel first hold the loader's preloaded files, such as `/boot/entropy`).
Retries cannot get past a thread that never runs. Fixed in `kernel/`
(docs/DESIGN.md 4.3): a word counts only as a return address after a call
in the range or as the program counter of a trap frame, and disabling
checks the module's functions, not its data.

| Test | Result |
|---|---|
| build | `LIVEPATCH-DEBUG` from scratch in 52 seconds (toolchain present), no warnings |
| `stress.vm` (`LIVEPATCH-DEBUG`, 4 CPUs) | pass: 200 enable/disable pairs while two processes read `kern.hostname` in a loop: every switch succeeded (none failed after the retries), the readers got `freebsd` 41849 times and `kpatched-freebsd` 35746 times and nothing else; 30 load-enable-check-disable-unload cycles; afterwards `kldstat` shows only the kernel, `kern.patch.trampolines` is empty, malloc type `livepatch` has 0 in use after 1044 requests; no `WITNESS` or `INVARIANTS` report names `kern_livepatch.c` (the only reports are the `vtnet0` warnings at boot: `vtnet_init_locked()` creates sysctls with its lock held) |
| `nanosleep.vm` (`LIVEPATCH-DEBUG`, 4 CPUs) | pass, as on `LIVEPATCH-MINI`: blocked by `thread 100072 (pid 1467, sleep) is in kern_clock_nanosleep (0xffffffff8058d3c2)`, which is `kern_clock_nanosleep+0x252`, right after `callq _sleep` (`procstat -kk` agrees) |
| `stress.vm` (`LIVEPATCH-MINI`, 2 CPUs, after the fix) | pass: 200 of 200 switches, readers got `freebsd` 51158 and `kpatched-freebsd` 42239 times and nothing else, 30 cycles |

A whole cycle took 5.5 to 7 minutes with the debug kernel, 3.5 minutes
with `LIVEPATCH-MINI`.

### 2026-12-06: B10 workaround as a script

The local fix for B10 was a manual step (CLOUD-TEST.md, step 2) and lived
only in the checkout. It is now `tools/b10-workaround.sh`: `check` tells
whether a `kern_kpatch.c` has the problem, `apply` moves the call to
`kthread_add()`, as it stands in the checkout, into a SYSINIT at
`SI_SUB_KTHREAD_INIT`, and does nothing when the problem is gone.
`run-cycle.sh` applies it to an upstream checkout before each build, and
the weekly `check-upstream.sh` runs `check` on the branch tip
(`finding:B10` in `upstream.lock`).

Test: the pristine `kern_kpatch.c` of `4754573`, `run-cycle.sh` with
`KPATCH-MINI` and `hostname.vm`: the script changed the file, the kernel
booted (`kpatch: Kernel live-patching available`, then B4's `Kernel
thread "[kpatch]" (pid 0) exited prematurely`), and the cycle passed, in
4 minutes 13 seconds.

### 2026-12-06: upstream branch under load

Same tree (`gsoc-livepatch@4754573` with the B10 workaround), config
`KPATCH-MINI`, QEMU with 4 CPUs, new script
`tests/realkernel/stress-upstream.vm`: two processes read `kern.hostname`
in a loop while the set is switched 70 times; then the module is unloaded,
loaded again and enabled once more. `stress.vm` itself does not fit this
branch: its 200 switches and 30 cycles need more than 64 enables (B5).

| Check | Result |
|---|---|
| B5 | confirmed: 64 enables succeeded, the 65th failed with `Device busy` (`EBUSY`), and so did the 66th to 70th; after `kldunload` and a new `kldload`, enabling still fails |
| B2 | not hit in 64 enable/disable pairs under load (no panic) |
| readers | 25667 `freebsd`, 5733 `kpatched-freebsd`, nothing else |
| unload | `kldunload` after the last disable succeeded; `kldstat` shows only the kernel |

The cycle took 7 minutes (the VM was slowed by a parallel build).

### 2026-12-06: one boot for all scripts; patches without __LINE__-only functions

`run-cycle.sh --overlay -k LIVEPATCH-DEBUG --suite` with `SMP=4` on the
stock tree: both modules the scripts declare were built in one buildenv
call, now without the functions that differ only in `__LINE__`
(`hostname_tag`: `sysctl_hostname` only, 4 functions left out;
`nanosleep_edom`: `kern_clock_nanosleep` only, 15 left out), and
`suite.vm` ran `hostname.vm`, `nanosleep.vm` and `stress.vm` after a
single boot. Every check passed (23 `@expect`): `EBUSY` naming
`kern_clock_nanosleep+0x252` while `sleep 300` runs, then `EDOM` and the
static write; 200 of 200 switches under load (readers: 43786 old, 34210
new values, nothing else), 30 load-to-unload cycles, no `WITNESS` report
about `kern_livepatch.c`. 6 minutes 22 seconds in all, about a third of
three separate runs.

### 2026-12-06: GENERIC + LIVEPATCH

`tests/realkernel/LIVEPATCH-GENERIC` is `GENERIC` with `options LIVEPATCH`:
every driver, `WITNESS`, `INVARIANTS` and the DTrace hooks, the
configuration most -CURRENT systems run. `run-cycle.sh --overlay
-k LIVEPATCH-GENERIC --suite` with `SMP=4` on the stock tree: the kernel
built in 126 seconds (4 host CPUs, no modules, no CTF), and the patches
came out as on `LIVEPATCH-DEBUG` (`hostname_tag`: `sysctl_hostname`, 4
functions left out as `__LINE__`-only; `nanosleep_edom`:
`kern_clock_nanosleep`, 15 left out). The suite passed (23 `@expect`):
`EBUSY` while `sleep 300` is in `kern_clock_nanosleep()`, then `EDOM` and
the static write; 200 of 200 switches under load (readers: 40778 old,
32017 new values, nothing else), 30 load-to-unload cycles, malloc type
`livepatch` back to 0, and no lock order reversal or other `WITNESS`
report at all. 9 minutes 25 seconds in all, kernel build included.

### 2026-12-06: upstream branch with the KPATCH (GENERIC-NODEBUG) config

`run-cycle.sh -k KPATCH --suite` with `SMP=4` on `gsoc-livepatch@4754573`
with the B10 workaround: `GENERIC-NODEBUG` with
`-mllvm -enable-shrink-wrap=false` (and CTF), built in 220 seconds. The
patch changes `sysctl_hostname` only (no debug options, so no
`__LINE__`-only functions). `suite-upstream.vm` passed: `hostname.vm`,
then 70 switches under load. B5 again: the 64th enable of the boot (63 in
the loop, after one in `hostname.vm`) and every later one failed with
`EBUSY`, also after reloading the module; the readers saw 23035 old and
4365 new values and nothing else; unload left only the kernel. B4's
`Kernel thread "[kpatch]" (pid 0) exited prematurely` is still printed at
boot. 10 minutes 26 seconds in all.

`kernel-info --functions` on this kernel: 39345 functions; the branch's
rule (more than 5 bytes, `push %rbp` first) accepts 39097 (99.4%). Of the
220 without `push %rbp`, 81 are ifunc resolvers (`*_resolver`, run while
the kernel relocates itself at boot) and 139 are assembly (`cpu_switch`,
trap entry points, `_key_expansion_*`); 113 functions are 5 bytes or
smaller and 26 are `kpatch_*`.

### 2026-12-06: shrink-wrapping measured (B3)

`GENERIC-NODEBUG` and `KPATCH` (the same plus
`-mllvm -enable-shrink-wrap=false`), built from the same tree
(`gsoc-livepatch@4754573`), compared with
`kpatch-build kernel-info --functions`:

| | `GENERIC-NODEBUG` | `KPATCH` |
|---|---|---|
| functions | 39345 | 39345 |
| no `push %rbp` first | 2952 (7.5%) | 220 (0.6%) |
| accepted, `gsoc-livepatch` rule | 36369 (92.4%) | 39097 (99.4%) |
| accepted, D59491 rule (more than 5 bytes) | 39207 (99.6%) | 39207 (99.6%) |
| accepted, `kernel/` rule (5 bytes or more) | 39232 (99.7%) | 39232 (99.7%) |
| `.text` | 15642716 bytes | 15646860 bytes (+4144, +0.03%) |

The flag makes 2732 functions valid targets for the branch and adds none
to the refused ones. They are ordinary C code that checks something
before it builds its frame: 29 `vm_*` and 19 `tcp_*` functions, 5
syscall handlers (`sys_mprotect`, `sys_unlinkat`, ...), drivers, ZSTD,
ACPI, GEOM (e.g. `vm_reserv_alloc_contig`, `sig_sleepq_abort`,
`module_release`). The size cost is small; the speed cost (a frame on
early-exit paths) was not measured. The 220 left are ifunc resolvers and
assembly (previous entry). The rules of D59491 and of `kernel/` do not
depend on the flag.

### 2026-12-06: D59491 (branch kpatch-backup) in the VM

A shallow clone of `kpatch-backup@ff759c7` (FreeBSD main of 2026-07-09
plus the four commits of D59491) as a third tree;
`run-cycle.sh --suite` with `SMP=4` and its default `KPATCH-MINI` needed
no change. B10 is not in this code (it starts no kernel thread;
`b10-workaround.sh` leaves the file alone), and the module format is the
same: `buildpatch.h` is identical, and `sys/kpatch.h` differs only in the
kernel's internal `struct kpatch_set`. The kernel has no
`kpatch_trap_handler`, so `kpatch-build` now applies the D59491 rule
(more than 5 bytes, side `kpatch-jmp`) instead of the branch's
`push %rbp` rule. Toolchain bootstrap 2.5 minutes, kernel 70 seconds,
10 minutes in all.

| Check | Result |
|---|---|
| `hostname.vm` | passes: load, enable (the `jmp` is written), new hostname, disable, unload |
| switching under load | 68 of 70 enables succeeded; 2 (the first at the 17th) returned `EBUSY` because the stop-the-world check found a reader inside `sysctl_hostname`, as designed; the next ones succeeded |
| readers | 18116 old and 12882 new values, nothing else |
| B5 | does not apply: after `kldunload` and a new `kldload` the set enables again |
| B4 | does not apply: no kernel thread, nothing printed at boot |
| A1 | not hit (a thread would have to stop inside the first 5 bytes of `sysctl_hostname` at a switch) |
