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

### 2026-12-06: both upstream codes on a debug kernel

New config `tests/realkernel/KPATCH-DEBUG` (`MINIMAL` with its
`std.debug`: `WITNESS`, `INVARIANTS`; plus FFS and MSDOSFS), the
counterpart of `LIVEPATCH-DEBUG`. `run-cycle.sh -k KPATCH-DEBUG --suite`
with `SMP=4` on both trees. The question was finding A4: the stack walk
of D59491 runs with every CPU stopped and sets `scheduler_stopped` to
quiet the lock assertions.

| | D59491 (`kpatch-backup@ff759c7`) | `gsoc-livepatch@4754573` |
|---|---|---|
| whole cycle | 12 min 18 s, passes | 7 min 54 s, passes |
| enables under load | 64 of 70; 6 returned `EBUSY` (the first at the 36th), a reader was inside `sysctl_hostname` | 63; the 64th and all later ones fail (B5), also after a reload |
| readers | 17313 old and 9686 new values, nothing else | 22988 and 4011, nothing else |
| `WITNESS` / `INVARIANTS` reports | 52, all from the stock `vtnet` driver at boot; none names `kpatch_*` | 56, all `vtnet`; none names `kpatch_*` |
| other | a reloaded module enables again | B4 again: `Kernel thread "[kpatch]" (pid 0) exited prematurely` |

So a debug kernel has nothing to say about either code in 70 switches
under load: the override in A4 does what it is meant to. What A4 is
about, the length of the stop on a machine with many threads, was not
measured.

### 2026-12-06: fuzzing the tool and kernel/

**The tool.** `tests/fuzz/` (then `tests/test_fuzz.py`) damages the objects, the kernel
image and the module of the pipeline test (bit flips, truncation,
fields set to boundary values) and gives them to every reader and to
the command line; it also compares the x86 length decoder with
llvm-objdump on random encodings, line maps with `difflib`, and feeds
damaged diffs, VM scripts and sources to the helpers. Seeded
(`KPB_FUZZ_SEED`, `KPB_FUZZ_N`; 300 cases per target by default). Found and fixed: the ELF reader trusted offsets and
indexes of the file (`struct.error`, `IndexError`, `OverflowError`
instead of an error message); the command line did not catch `ElfError`;
`ExtractError` left `build` as a traceback; a REX byte followed by a
legacy prefix was decoded as the instruction's REX (no compiler emits
that; a whole kernel still decodes like llvm-objdump);
`b10-workaround.sh apply` reported success on a `kpatch_init()` whose
body was not closed. `tests/test_units.py` then took the remaining
error paths one by one (line coverage of `kpb/` 87% to 99%) and found
three more: `build` left new timestamps on the sources when it stopped
between applying the patch and compiling, `make -n` output ending in
`-o` raised `IndexError`, and global symbols were shown with the name of
the last source file.

**`kernel/`.** `tests/fuzz/fuzz.vm` on `LIVEPATCH-DEBUG`, 4 CPUs:
`tests/fuzz/fuzzmod.py` writes 300 damaged copies of each of the two
test modules (seed 1), `tests/fuzz/fuzz-guest.sh` gives them to
`kldload` in the guest. A copy stays a well-formed relocatable object
and only what `kernel/` reads is changed (record fields, counters,
build-id, the relocations and symbols of the record sections, strings),
because the stock module linker trusts section headers and relocation
offsets of any module.

| | `hostname_tag` | `nanosleep_edom` |
|---|---|---|
| mutants | 300 | 300 |
| refused by `kldload` | 231 | 235 |
| loaded, sysctls read, unloaded | 69 | 65 |
| of those: differ only in ignored fields, enabled and checked | 44 of 44 | 43 of 43 |
| must be refused (replacement or hook not at a function), and were | 17 | 9 |
| panics, failed checks, failed unloads | 0 | 0 |

Afterwards nothing is loaded, malloc type `livepatch` has 0 in use
after 1877 requests, no report of the debug kernel names
`kern_livepatch.c`, and the undamaged modules load and work. The whole
run takes 8 minutes, the 600 mutants 80 seconds of it.

Two things the first runs showed in `kernel/`, both fixed:

- A replacement or a hook only had to lie inside the module. Thirteen
  mutants loaded whose replacement pointed into the middle of the new
  function, at the record sections or at a string; enabling one would
  have run that. It must now be the address of a function symbol of the
  module (`livepatch_func_ok()`), and the fuzzer has a class of mutants
  that must be refused for it.
- Names in the records only had to be terminated; a damaged one went to
  the console as raw bytes in the "no function ..." message. Names must
  now be printable ASCII without spaces.

The mutants the kernel still accepts without being asked to enable them
are equivalent to the module for what it reads: another size or binding
of the `kpatch_info` symbol, an equivalent relocation type, a build-id
length of 19 instead of 20 bytes.

One observation outside this project, about the stock module linker
(not sent anywhere): the first run used every relocation type that
stores an address, and a relocatable `.ko` with an `R_X86_64_RELATIVE`
relocation panics an `INVARIANTS` kernel in `elf_relocaddr()`
(`sys/kern/link_elf.c`, "unexpected linker file"): the amd64
relocation code calls it for a file of the other linker class. Only
root can load a module, so it is a robustness matter; the fuzzer no
longer emits that type.

### 2026-12-06: compile commands from meta files

`LIVEPATCH-MINI` built once more as `LIVEPATCH-META` with
`WITH_META_MODE=yes -DNO_FILEMON` (stock tree with `kernel/`; the
cross-build on Linux has no filemon(4)): 1157 `.meta` files in the build
directory, 1078 of them for objects, and a `.depend.*` file for every
compiled object but `vers.o`.

| Check | Result |
|---|---|
| `build --commands meta` against `--commands make`, both test patches | the same modules, byte for byte |
| choosing the objects | 1.6 seconds for the whole directory |
| a header instead of a source | `sys/jail.h` 80 objects, `machine/pcpu.h` (through the `machine` link) 1027, `sys/param.h` 1046: the sets a search of the `.depend` files gives |
| `kern/vnode_if.src`, `conf/ldscript.amd64` | refused: `vnode_if.c` and `vnode_if.h`, or `kernel.full`, are generated from them |
| `run-cycle.sh -k LIVEPATCH-META --suite` with the modules built from the meta files | passes in the VM (23 checks) |

The filemon records (`R`, `E`, `C`, `F`) were first read as
`sys/dev/filemon` writes them and tested on hand-written files. On
2026-12-07 the two test trees were built in the VM (FreeBSD 15.2-STABLE,
its own `make` in meta mode with `filemon.ko`, clang 21.1.8), and the
meta files are kept as `tests/fixtures/filemon`:

- the records are as assumed: paths as the process gave them (`R 1330
  ./machine/m.h`, `R 1333 b.c` after `C 1333 /…/kern`), a child after
  `F parent child` reads in its parent's directory;
- `build` gives the same module from them as from `make -n` (compiler
  of the host, commands of the guest);
- a compile after `cd DIR &&` was read wrong by both ways of asking (the
  source taken as relative to the build directory); fixed. No kernel
  object is built so, modules are neither;
- as fuzz seeds the files found a `TypeError` in the reader (a `C`
  record in a file without `CWD`); fixed.

A whole kernel built with filemon is still to try (TODO.md): in the VM
without KVM that build takes hours.
Found on the way: `build` did not put back the timestamp of a file a
patch deletes.

### 2026-12-07: cumulative patches and shadow variables in kernel/

Two things the upstream branch does not have (Linux livepatch has both:
atomic replace, shadow variables), added to `kernel/` and the tool
(DESIGN.md 4.6, 4.7). A cumulative set is marked in the set flags of the
module format (bit 0), a field the branch has and ignores; nothing else
in the format changes, and `build --replace` is refused for a kernel
without `kernel/`.

Stock tree with `kernel/`, `LIVEPATCH-DEBUG` (`WITNESS`, `INVARIANTS`),
QEMU with 4 CPUs:

| Check | Result |
|---|---|
| `shadow.vm`: a counter per prison in a shadow variable | two jails count apart (`jailed-read3`, `other-read1`), `kern.patch.shadow_count` 3 with the host's; a jail that is removed leaves its variable; after the disable the `post_unpatch` callback has freed all three, and a new enable starts from 0 |
| `replace.vm`: `cumulative` (built with `--replace`) enabled over `shadow_reads` and `nanosleep_edom` | one transition: `sysctl_hostname()` now runs the new set's code and goes on with the old set's count (`jailed-seen2`), `kern_clock_nanosleep()` has its own code back, `sysctl_osreldate()` is patched; both old sets read `enable` 0 and unload |
| a plain set over a function another set has | `EBUSY`, also when that set is the cumulative one |
| 60 rounds (enable a plain set, replace it, disable) while two processes read the sysctl | 60 of 60 replaced, no busy attempt; 43999 values read, each from one of the three functions |
| `--suite` (hostname, nanosleep, shadow, replace, stress; one boot, 8 min 14 s) | 68 checks pass; no report of the debug kernel names the code; malloc types `livepatch` and `livepatch_shadow` back to 0 |
| `fuzz.vm`, 600 damaged modules | as on 2026-12-06: 466 refused, 134 loaded and unloaded, 87 with only ignored fields changed work when enabled (the set flags are among those fields: a cumulative set alone is enabled like any other), no panic, nothing left |
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs | 68 checks pass |
| `--suite` on `LIVEPATCH-MINI`, 2 CPUs | 68 checks pass |

Two failures on the way were the tests' own assumptions, not the
kernel's doing:

- sysctl(8) calls a string handler twice (once for the length), so each
  read counted two. The test patches now count only a call with a
  buffer.
- On `LIVEPATCH-GENERIC` the host's count ran ahead of the script (4
  more reads in 2 seconds; which program was not looked up): other
  programs read the host's name. The exact counts are now read in
  jails made for the test; the host's is only checked for its form.

Not tested: a replace that fails as busy (no thread can be made to
stay in the replaced code with these patches; the path is the one of
a busy enable, nothing is written), and more than two replaced sets.

### 2026-12-07: patches for kernel modules in kernel/

A third thing the upstream branch does not have: a patch for a
function of a loaded module (DESIGN.md 4.8). The records name the
module's file as their object, a field the format has and the branch
accepts only as `kernel`; the list of the modules a patch changes
(`livepatch_objs`) is new. The tool refuses such a patch for a kernel
without `kernel/`.

The test module is `cc_dctcp.ko`, built with the kernel
(`MODULES_OVERRIDE` in the `LIVEPATCH-*` configs). `module.patch`
changes `dctcp_shift_g_handler()`, a static function that reads a
per-vnet variable of the module: the sysctl shows the value 4000
larger. The tool finds the object through `make -n modules-all`, reads
`cc_dctcp.ko` (12 functions) and writes one function record and one
reloc, both with the module as their object. `module-kernel.patch`
changes two files, `cc_dctcp.c` of the module (another handler) and
`cc.c` of the kernel (the heading of `net.inet.tcp.cc.available`): one
set with a function record for each object.

Stock tree with `kernel/`, `LIVEPATCH-DEBUG`, QEMU with 4 CPUs:

| Check | Result |
|---|---|
| patch loaded before its module | refused, `ENOENT`: `cc_dctcp.ko is not loaded; load it first` |
| module, then patch; enable | `net.inet.tcp.cc.dctcp.shift_g` reads 4004 instead of 4; `kern.patch.trampolines` lists `dctcp_shift_g_handler` |
| write 5 through the patched handler | reads 4005: the new code reaches the module's per-vnet variable by position |
| `kldunload cc_dctcp`, `kldunload -f cc_dctcp` while the patch is loaded (enabled, and disabled) | refused: `cc_dctcp.ko is patched by dctcp_shift.ko; unload that first` |
| disable | reads 5; then the patch unloads, then the module |
| module and patch loaded again | 4004 again: the addresses are resolved anew for each load |
| a second patch for the same module, with a function of the kernel in its set, enabled next to the first | one switch: the heading reads `CCpatched`, `dctcp.slowstart` 7000 instead of 0, `shift_g` still 4004 |
| the first patch disabled and unloaded | the module still cannot be unloaded (`is patched by cc_both.ko`); `slowstart` 7000, `shift_g` 4 |
| the second disabled | heading and `slowstart` as before; patch and module unload |
| `--suite` (hostname, nanosleep, shadow, replace, module, stress; one boot, 8 min 28 s with the build) | 88 checks pass; the reports of the debug kernel are the `vtnet` driver's, none names the code |
| `fuzz.vm`, 900 damaged modules | 696 refused, 204 loaded and unloaded, 127 with only ignored fields changed work when enabled, all 35 with a replacement or hook off a function refused; of the 300 copies of the module patch 230 are refused (22 for a damaged list of modules, others for a record that names an object the list lacks or a module that is not loaded), 40 of 40 work when enabled; no panic, nothing left loaded, malloc type `livepatch` 0 in use after 2823 requests; 4 min 12 s, the mutants 80 seconds of it |
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs | 88 checks pass |
| `--suite` on `LIVEPATCH-MINI`, 2 CPUs | 88 checks pass |

Found on the way:

- A forced unload cannot take a module away under its patch.
  `linker_file_unload()` invokes the `kld_unload_try` handlers for
  `kldunload -f` as well, and a handler's refusal stands. The first
  version of the kernel code also handled a target that was gone
  (marked the patch stale); the VM showed that this cannot happen, and
  the code was removed.
- A message of the new code named the symbol `livepatch_objs`; the
  fuzz script takes a console line with `livepatch_` in it for a report
  of the debug kernel about the code and failed. The message now does
  without the name.

One observation outside this project, about the toolchain of the cloud
host (not sent anywhere): its clang 18.1.3 reads `__stack_chk_guard`
through the GOT (`R_X86_64_REX_GOTPCRELX`) when the translation unit
does not declare the symbol, `ld -r` leaves the relocation as it is,
and the kernel's module loader refuses the module ("kldload: unexpected
relocation type 42"). So a stock module cross-built on this host does
not load, whatever `kernel/` does; the first run of `module.vm` failed
at `kldload cc_dctcp` for it. The modules of a release are built with
the base compiler and load. For the test rig `tools/vmtest/relaxko.py`
rewrites the references in the copies that go to the guest (3 in
`cc_dctcp.ko`), as the tool has done for patch modules since
2026-12-05.

Not tested in a real kernel: a patch that changes two modules, a
module of several files with statics of one name (both only in the
unit tests of the tool, the first in pieces), a patch module preloaded
by the loader together with its target, and a module built outside the
kernel build.

### 2026-12-07: modules that come and go

The entry above describes the first version of module targets: the
module had to be loaded before the patch and could not be unloaded
while the patch was. The same day that was replaced by what Linux
livepatch does for a module that is loaded later (DESIGN.md 4.8,
"Coming and going"); the rows of that table about a refused patch and a
refused `kldunload` no longer hold, the others do.

A patch now loads without its module. The records that name the module
stay unbound (`kern.patch.<set>.pending` counts their functions), and
each time the module is linked, before any of its code runs,
`kernel/` resolves them, has the linker apply the patch's relocations
against them again (`link_elf_obj_livepatch_relocate()`, the one
function the diff for `link_elf_obj.c` adds next to the hooks) and
redirects the functions of enabled sets. Unloading the module unbinds
them. Nothing of this exists in the upstream branch, whose only target
is the kernel.

Stock tree with `kernel/`, `LIVEPATCH-DEBUG`, QEMU with 4 CPUs:

| Check | Result |
|---|---|
| patch loaded and enabled before its module | loads: `cc_dctcp.ko is not loaded; its functions are patched when it is`; `pending` 1; nothing in `kern.patch.trampolines` |
| `kldload cc_dctcp` | `cc_dctcp.ko is loaded, 1 function(s) redirected`; `pending` 0; the first read of `net.inet.tcp.cc.dctcp.shift_g` gives 4004; a write of 5 reads 4005 (the patch's relocation against the module's per-vnet variable was applied again) |
| `kldunload cc_dctcp` under the enabled set, then `kldload` | `cc_dctcp.ko is unloaded`, `pending` 1; after the load 4004 again |
| module loaded under a disabled set | `0 function(s) redirected`, reads 4; enabling switches it as before (4004) |
| a set with a function of the kernel and one of the module, the module away | the kernel half works alone (`CCpatched`), `pending` 1; the module's half (`slowstart` 7000) follows each load; the set is disabled while the module is away |
| another build of the module (`cc_htcp.ko` under the name `cc_dctcp.ko`), loaded first | the patch is refused: `built for another cc_dctcp.ko (12 functions, id …; this one: 7, …)` |
| the same file loaded next to the loaded patch | the module is refused: `cc_dctcp.ko does not fit the loaded patch dctcp_shift.ko and is not loaded; unload the patch first`; the patch stays usable for the right build |
| the patch loaded by the boot loader (`nextboot -e dctcp_shift_load=YES`) | `pending` 1 after the boot; enabled; `kldload cc_dctcp` gives 4004, a write of 6 reads 4006: the relocations of a preloaded file can be applied again too |
| patch and module both loaded by the boot loader | `pending` 0 after the boot, 4 until the set is enabled, then 4004; the module unloaded and loaded again: 4004 |
| `--suite` (hostname, nanosleep, shadow, replace, module, stress in one boot, then preload with two more; 7 min 58 s with the build) | 115 checks pass (36 of `module.vm`, 11 of `preload.vm`); the reports of the debug kernel are the `vtnet` driver's, none names the code |
| `fuzz.vm`: 900 damaged modules, the 300 of the module patch a second time with the module loaded after each | first pass as before: 690 refused, 210 loaded and unloaded, 127 of 127 with only ignored fields changed work when enabled, all with a replacement or hook off a function refused. Second pass: 203 refused, 97 loaded without the module; 21 of them kept the module out (a function or a symbol the damaged record names is not in it), under the other 76 it loaded, and under all 40 with only ignored fields changed it worked patched (4004) at its first read. No panic, nothing left loaded, malloc type `livepatch` 0 in use after 4568 requests; 8 min 16 s, the mutants 111 seconds of it |
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs | 115 checks pass |
| `--suite` on `LIVEPATCH-MINI`, 2 CPUs | 115 checks pass |

All four runs are of the code as committed, after the change to the
linker's function noted below.

Fewer mutants are refused than on the entry above (690, then 696): a
damaged module name is no longer an error at load time, only a module
that never comes.

Found on the way:

- The text of a loaded module can be relocated again. The linker maps
  a module's sections with their final protection after the first
  pass; `link_elf_obj_livepatch_relocate()` makes the whole file
  writable for the second one and restores the protection
  (`link_elf_protect()`), which the VM showed to work for a file
  `kldload` loaded and for one the boot loader loaded.
- The linker's symbol lookup for a patch (`livepatch_link_lookup()`)
  runs under that second pass too, when the lock of the code is
  already held exclusively by the caller; it takes the lock only when
  it is not.
- A relocation can be applied twice only when its addend is in the
  record (`RELA`, the only kind an amd64 module has). The first version
  of the linker's function also went through `REL` tables, where the
  first pass has overwritten the addend; it now gives `ENOEXEC` for a
  patch that has such a relocation against a record, and the module is
  kept out. Found by reading the code: no test has such a module.
- The veto of `kld_unload_try` for a patched module, described above,
  is gone with the reason for it: an unloaded module takes the jumps
  along with its text, and its records wait for the next load.
- `kernel/apply.sh` took a tree with the four hooks for an applied one
  and would have left the new function out; it now tells the versions
  apart and asks for a restored `link_elf_obj.c`.

Not tested in a real kernel: a patch that changes two modules, a
module of several files with statics of one name, a module built
outside the kernel build, and a module loaded by `link_elf.c` (none on
amd64; such a module is never bound). Two patches that wait for the
same module are tested (`module.vm` loads the module under both).

### 2026-12-08: the objects of modules from meta files

Nothing changed in `kernel/` or upstream; this is about how the tool
learns the compile commands. Until now a kernel built in meta mode gave
them for its own objects only, and a patch that reached a module built
with it was sent to `make -n` as a whole. `build.discover_meta()` now
reads the meta files of every module's build directory as well
(`objdir/modules/<path of sys>/modules/<dir>/`), under the same rule as
for the kernel: all the directories or none, and never the kernel one
way and the modules the other.

On the real tree (`LIVEPATCH-META`: `LIVEPATCH-MINI` built with
`WITH_META_MODE=yes -DNO_FILEMON`, with its two modules `cc_dctcp` and
`cc_htcp`):

| Check | Result |
|---|---|
| `module.patch`, `module-kernel.patch` built with `--commands meta` and with `--commands make` | the same bytes both ways (`dctcp_shift.ko`, `cc_both.ko`) |
| A patch for a header both the kernel and the modules read (`sys/netinet/cc/cc.h`), which objects each way finds | the same 21: 19 of the kernel, `cc_dctcp.o`, `cc_htcp.o` |
| `run-cycle.sh --overlay -k LIVEPATCH-META --suite` with `KPB_BUILD_ARGS="--commands meta"` | passed, 115 checks; all six patch modules built from the meta files, none asked make |

Without filemon(4) (the Linux cross-build) a module's meta file has no
list of the files the compiler read; the tool takes it from the
`.depend.<object>` file next to it, as it does for the kernel. A
module's directory also holds meta files of things that are not
compiled (`machine`, `opt_*.h`, `<name>.ko.full`, `<name>.ko`); they
have no compile command and are passed over.

Not tested: a module built outside the kernel build (a port), whose
meta files, if any, are in a build directory the tool is not told
about.

### 2026-12-08: one patch for two modules; statics of one name

Two cases of module targets that only the unit tests of the tool had
(entries of 2026-12-07) are now tried in real kernels. No stock module
that loads in the test VM has two static functions of one name with an
effect a script can read, so the test kernels are built with a module
of this repository, `kpbmod.ko` (`tests/realkernel/kpbmod`, which
`run-cycle.sh` copies to `sys/modules/kpbmod` of the tree): two source
files, each with a static variable `kpbmod_value`, a static function
`kpbmod_add()` and a static sysctl handler `kpbmod_show()`, and a
global of the first file that the second calls and the module's build
makes local.

`tests/realkernel/twomodules.vm`, part of `--suite`:

| Check | Result |
|---|---|
| `module-statics.patch` changes `kpbmod_show()` of the second file | bound to the second symbol of that name (`kpbmod_show:1` in `kern.patch.trampolines`; positions count from 0); `debug.kpbmod.b` changes, `debug.kpbmod.a` does not |
| Its new code reads `kpbmod_value` and calls `kpbmod_add()`, both by position, and the global the build made local | the values are those of the second file, also after a write to that file's variable; a write to the first file's variable changes nothing in it |
| The module is unloaded and loaded again under the enabled set | patched again, with the module's first values |
| `module-two.patch`: `kpbmod_show()` of the first file and a function of `cc_dctcp.ko`, loaded and enabled before either module | `pending` 2; each half works when its module comes (`pending` 1, then 0) and stays when the other module goes |
| Both patches enabled | both functions of the name are redirected, each by its own set |
| The two-module set is disabled with both modules loaded | one switch restores both modules; the other set stays |

The suite with it passes with 151 checks on `LIVEPATCH-DEBUG` (4
CPUs), `LIVEPATCH-GENERIC` (4 CPUs) and `LIVEPATCH-META`
(`LIVEPATCH-MINI` built in meta mode, 2 CPUs, `--commands meta`: all
eight patch modules built from the meta files, those of `kpbmod`'s
build directory included).

Found on the way: `kpatch-build inspect` showed a symbol the module's
build made local as a symbol of the module's last source file (the
build puts such symbols after those of the last file). It is shown as
global now; what the tool resolves was right before.

Not tested in a real kernel: a module built outside the kernel build,
and a module loaded by `link_elf.c` (none on amd64).

### 2026-12-08: a switch over a thread in the code it changes

What a switch does when a thread is in the affected code had one
deterministic test, `nanosleep.vm` (a thread asleep in the old
function of the kernel); a replace that fails as busy was only met by
chance in the loops of `replace.vm`, and never with a thread in the
*new* code of the set that is replaced. That needs a patched function
a thread can be kept in, so the test module `kpbmod.ko` got one:
a write of a non-zero value to `debug.kpbmod.hold` sleeps in
`kpbmod_hold()` (`tsleep()` with `PCATCH`, in a loop) until 0 is
written or a signal comes, and a read gives the number of threads
asleep there. `module-hold.patch` changes that function;
`module-hold-all.patch`, built with `--replace`, changes it and
`kpbmod_show()` of the first file.

`tests/realkernel/busy.vm`, part of `--suite`:

| Check | Result |
|---|---|
| A thread asleep in the old `kpbmod_hold()`; `mod_hold` is enabled | `EBUSY`, `livepatch: mod_hold: thread N (pid N, sysctl) is in kpbmod_hold (0x...); try again later`; no trampoline; `kldunload kpbmod` is refused by the module |
| The thread is let go | the set is enabled; a thread that enters now sleeps in the new code (`__kpb_new_0_kpbmod_hold` in `procstat -kk`) |
| A thread in the new code; the cumulative `hold_all` is enabled | `EBUSY`, `... is in mod_hold.ko (0x...)`; `mod_hold` still enabled, `hold_all` not, the trampoline is that of `mod_hold`, `kpbmod_show()` (only in the cumulative patch) is not redirected, no `replaced by` line |
| The same thread; `mod_hold` is disabled, then unloaded | `EBUSY` with the same line for `mod_hold`; `kldunload` refused |
| `kern.patch.transition_tries=600`, the thread is let go once the switching thread is seen asleep between two attempts (`lpatch`) | the replace goes through in that one call, with no busy line; both functions are those of `hold_all`; `mod_hold` unloads |
| A thread in the code of `hold_all`; it is disabled | `EBUSY`, `... is in hold_all.ko (0x...)`; after `kill` (the sleep ends with the signal) it is disabled |

The suite with it passes with 185 checks on `LIVEPATCH-DEBUG` (4 CPUs;
`WITNESS` has nothing to say about the sleep or the switches) and
`LIVEPATCH-GENERIC` (4 CPUs); the script alone on `LIVEPATCH-MINI`
(2 CPUs).

Not tested: a busy switch whose thread is in a function of the kernel
reached through a replaced set's new code (the scan covers the whole
patch module either way), and more than one thread held at once.

### 2026-12-08: a cumulative patch for the sets it names

A cumulative set replaced every other enabled set (entry of 2026-12-07,
DESIGN.md 4.6), which fits one line of fixes and nothing else: two
unrelated fixes could not be updated one at a time. A patch can now name
the sets it replaces: `kpatch-build build --replace-set NAME`
(repeatable) writes a list behind the global symbol
`livepatch_replaces` (`struct livepatch_md_replace`: a set of the
patch, the name of a set it replaces), and `kernel/` replaces only the
enabled sets on it. The conflict rule holds between such a set and
every set it does not replace. `kern.patch.<set>.replaces` shows the
names, `*` for a set that replaces every other one; `inspect` prints
`replace=a,b` and reports a list the kernel side would refuse. The
upstream side does not look for the symbol, as it ignores the flag.

`tests/realkernel/replace-set.vm`, part of `--suite`
(`cumulative.patch` built with `--replace-set shadow_reads`):

| Check | Result |
|---|---|
| `shadow_reads` and `nanosleep_edom` enabled, then the new set | `shadow_reads: replaced by only_shadow`, once; `nanosleep_edom` stays enabled and `kern_clock_nanosleep()` patched; the shadow counter goes on |
| The replaced module is unloaded | the set that names it works on |
| `hostname_tag`, which it does not name, has `sysctl_hostname()` | `EBUSY`, `only_shadow: sysctl_hostname is already patched by hostname_tag`; nothing switched, no callback run |
| The named set is not loaded | enabled like a plain set, no `replaced by` line |
| `replace.vm`: the patch built with `--replace` | `replaces` is `*` |

The suite with it passes with 214 checks on `LIVEPATCH-DEBUG` and
`LIVEPATCH-GENERIC` (4 CPUs each); the script alone on
`LIVEPATCH-MINI`. The list is one more thing the kernel side reads from
a module, so `tests/fuzz/fuzz.vm` builds one of its three modules with
`--replace-set` (two names, one of a set that does not exist) and
`fuzzmod.py` damages the new section and its strings too: 900 damaged
modules on `LIVEPATCH-DEBUG`, none bad (300 for each module: 69, 76
and 76 loaded, the third again with its target loaded after it, 97);
33 of them were refused for the list (`bad replace record`).

Not tested: a module with more than one set, of which one is replaced
(the tool writes one set per module), and a list with more entries than
the kernel side takes other than through the fuzzers.

### 2026-12-09: hooks of a set for a module that comes and goes

The four hooks of a set run when the set is switched; a module that
came later was patched without any of them running (DESIGN.md 6 listed
it as a limitation). A set can now have two hooks for each module it
changes: `kpatch-build build --obj-coming MODULE.ko=FUNC --obj-going
MODULE.ko=FUNC` (functions of the `--hooks` file) writes a list behind
the global symbol `livepatch_objhooks` (`struct livepatch_md_objhook`:
set, module, `coming`, `going`), and `kernel/` runs `coming` when the
set's functions in that module have come into effect and `going` when
they go, by a switch of the set or by the module's load and unload
(DESIGN.md 4.8). They take no argument and cannot refuse. `inspect`
prints them and reports a list the kernel side would refuse;
`hooks-template --module MODULE.ko` writes the two functions. The
upstream side does not look for the symbol.

`tests/realkernel/objhooks.vm`, part of `--suite` (`module-two.patch`,
which changes `kpbmod.ko` and `cc_dctcp.ko`, with hooks for the first
that count their calls, `tests/realkernel/obj-hooks.c`):

| Step | Calls of `coming`, `going` |
|---|---|
| The patch is loaded and enabled, neither module is | 0, 0 |
| `kldload kpbmod` | 1, 0; the console has `kpbmod.ko is loaded, 1 function(s) redirected`, then the hook's line; the patched handler answers |
| `cc_dctcp.ko`, which has no hooks, comes and goes | 1, 0 |
| `kldunload kpbmod` | 1, 1; the hook's line, then `kpbmod.ko is unloaded` |
| The module again; the set disabled, enabled, disabled | 2, 1; 2, 2; 3, 2; 3, 3 |
| The module goes and comes under the disabled set | 3, 3 |
| The set enabled, then replaced by a cumulative set; the module unloaded | 4, 3 and no more |

The suite with it passes with 233 checks on `LIVEPATCH-DEBUG` (4 CPUs;
`WITNESS` and `INVARIANTS` have nothing to say about a hook run under
the lock of the subsystem from the linker's hooks) and
`LIVEPATCH-GENERIC` (4 CPUs); the script alone on `LIVEPATCH-MINI`
(2 CPUs). The list is one more thing the kernel side reads from a
module: `tests/fuzz/fuzz.vm` builds its patch for `cc_dctcp.ko` with
both hooks, and `fuzzmod.py` damages the new section, its strings and
its relocations: 900 damaged modules on `LIVEPATCH-DEBUG`, none bad
(69, 76 and 81 of each 300 loaded; of the third, with its target loaded
after it, 101, and `cc_dctcp.ko` was kept out 20 times). In the two
runs of the third module 45 loads were refused for the list (`bad
module hook record`) and 13 for a hook that is not the start of a
function of the patch module.

Not tested: hooks for two modules in one patch other than in the unit
tests and the fuzz seeds of the host, a hook that sleeps, and a patch
loaded by the boot loader with hooks for a module that the loader loads
too.

### 2026-12-09: the port

`port/sysutils/kpatch-build` is a FreeBSD port of release 0.2.0, kept
in this repository (not submitted to the ports tree). It installs the
command, the tool under `share/kpatch-build`, `kernel/` for reference
and the documentation. `tools/vmtest/port-check.sh` checks it in the
test VM (15.2-STABLE) with `Mk`, `Templates` and `Keywords` of the
ports tree of that day (`tests/port/stage.vm`, 28 checks):

| Check | Result |
|---|---|
| The release file against `distinfo` (on the host and with `make checksum`) | the same |
| `make -V` of the name, the distfile, the directories, the dependency | `kpatch-build-0.2.0`, the file of the tag `v0.2.0`, `lang/python312` at run time only |
| `make stage` | the command starts the port's Python on the tool; the tool's first line names it too; no bytecode files |
| `make check-plist`, with and without the `DOCS` option | no issues |

The first run found that `USES=python` does not put `PYTHON_CMD` on the
list of substitutions (the command had the placeholder in it); the port
now does.

Not tested: `portlint`, a build in poudriere, `make package` and
`make install` (the VM has no network, no `pkg` and no Python, so the
dependency cannot be installed there and the staged tool is not run;
`tests/test_port.py` runs the tool from the same directories on the
host).

### 2026-12-10: sets switched thread by thread

`kernel/` can switch a set without a moment at which no thread is in
the code it changes (`build --per-thread`, docs/DESIGN.md 4.9): each
thread moves on its own, when a scan finds it outside that code. The
upstream branch has no counterpart yet (its switch is the one of
finding A6); the names and the format stay compatible, the bit of the
set flags is one it ignores.

| Run | Result |
|---|---|
| `perthread.vm` on `LIVEPATCH-MINI` (2 CPUs) | 71 checks: a set enabled and disabled over a thread that sleeps in the old code, turned round in both directions, 60 switches under load without a wait, 40 against sleepers |
| `--suite` on `LIVEPATCH-DEBUG` (4 CPUs, `WITNESS`, `INVARIANTS`) | 304 checks; no lock order report that names this code |
| `--suite` on `LIVEPATCH-GENERIC` (4 CPUs) | 304 checks |
| `--suite` on `LIVEPATCH-NOP` (2 CPUs) | 304 checks |
| `fuzz.vm` on `LIVEPATCH-DEBUG` | 1200 damaged modules, 300 of them of a patch built with `--per-thread` and enabled through its stubs (44 of those meant to enable): none bad |

A scan reads the stacks of the threads that are off the CPUs one by
one, under their thread locks, with nothing stopped; the CPUs stop only
for the threads that were running, and only when no other is in the
way. Over a switch held open by a sleeper for 107 scans,
`kern.patch.stops` did not move.

**A nop at the entry.** A kernel built with
`makeoptions CONF_CFLAGS="-fpatchable-function-entry=5"`
(`tests/realkernel/LIVEPATCH-NOP`) starts every C function with one nop
of five bytes. The jump to a stub then replaces one instruction, no
thread can be stopped inside what is replaced, and the start of a
switch reads no stack at all:

| | `LIVEPATCH-MINI` | `LIVEPATCH-NOP` |
|---|---|---|
| functions | 17341 | 17341 |
| can be switched thread by thread | 13116 (75.6 %) | 17115 (98.7 %) |
| of them, by one instruction | 153 | 17100 |
| text | 8115930 bytes | 8197517 (+1 %) |

`nop.vm` there (2 CPUs, 83 checks): enabling a set read 4 stacks of 82
threads with the CPUs stopped, the ones that were on a CPU or could not
be read otherwise; disabling it the same.

**A finding about the test rig, not the kernel.** The first run of the
suite on the debug kernel stopped at a command of 441 characters: the
guest's uart(4) keeps 384 characters of input, and the rest of a line
typed faster than the shell reads is lost with its newline. `vm.py` now
types a line in pieces of 96 characters, and when a command does not
end it says what the console shows and asks the guest's debugger for
the threads.

Not tested: a switch thread by thread on real hardware or with KVM (the
VM is emulated, so the timing of the scans is not that of a real
machine), more than 4 CPUs, and a kernel with the nop entries under the
debug options.

### 2026-12-10: DTrace and a live patch on the same function

Finding A3 of the review: fbt, kinst and the live-patching code write
the same bytes and nothing coordinates them. `kernel/` now has the
registry the finding suggests (`sys/sys/textown.h`, docs/DESIGN.md
4.10): it refuses a function with a probe in the bytes of its jump, and
the three providers of the base system ask before they write and leave
patched entries alone. The upstream branch is as it was.

| Run | Result |
|---|---|
| `dtrace.vm` on `LIVEPATCH-DEBUG` (4 CPUs), the guest's `dtrace` of 15.2 with the test kernel's modules | 38 checks |
| `--suite` on `LIVEPATCH-DEBUG` (4 CPUs, `WITNESS`, `INVARIANTS`) | 342 checks; the only lock order reports are the stock pair of vtnet(4) and the sysctl lock |
| `fuzz.vm` on `LIVEPATCH-DEBUG` | 1200 damaged modules (47, 46, 37 and 44 of each 300 meant to enable): none bad, nothing left allocated |
| `--suite` on `LIVEPATCH-NOP` (2 CPUs) and on `LIVEPATCH-GENERIC` (4 CPUs), run with the next entry's code | 352 checks each, 35 of them `dtrace.vm`; on `LIVEPATCH-NOP` the probes behind the nop work under the patch, as the script expects there |

What `dtrace.vm` saw, in both orders:

| First | Then | Result |
|---|---|---|
| `kinst::sysctl_hostname:0` enabled | `kldload` of the patch | refused: `breakpoint at the entry (DTrace probe?)` |
| patch loaded, then the kinst probe | `enable=1` | refused with the CPUs stopped: `the text of sysctl_hostname is not as expected (DTrace probe?)` |
| patch enabled | the kinst probe | `No probe matches description`: no probe is made |
| patch enabled | `fbt::sysctl_hostname:entry` | enabled, not written, `fired=0`; the patched function answers as before, the patch is disabled under the probe |
| patch enabled | `kldload fbt` | no probe for the function; one again after the patch is gone and fbt is loaded again |
| `fbt::sysctl_hostname:entry` enabled | `kldload` of the patch | refused |
| patch for `cache_purge()` enabled | `vfs:namecache:purge:done` (a tracepoint at the entry) | its site in the patched entry is not written |
| that probe enabled | `enable=1` | refused |

**A finding about the tool.** The first patch for a function with an
SDT probe in it (`cache_purge()`) did not build: `linker set
'set_sdt_tracepoint_set' changed`. The probe sites of a function are
records of that set and move with its code, so every such function was
refused: 22 functions of `vfs_cache.c` alone. The set is now compared
function by function, and the patch is built with a warning that the
probes do not fire in the new code.

How often a tracepoint lies where the jump goes (a nop of five bytes,
`66 0f 1f 04 00`):

| Kernel | tracepoints | within 5 bytes of an entry | within 16 |
|---|---|---|---|
| `LIVEPATCH-DEBUG` | 1376 | 3 | 25 |
| `LIVEPATCH-GENERIC` | 1585 | 4 | 36 |
| `LIVEPATCH-MINI` | 2614 | 4 | 96 |
| `LIVEPATCH-NOP` | 2614 | 0 (they start at offset 5) | 16 |

Not tested: DTrace with a set that is switched thread by thread while
the switch is open (the stub sites are claimed, `perthread.vm` checks
the count only), providers outside the base system, and dtrace(1) of
the same version as the kernel (the guest's is 15.2, the kernel main).

### 2026-12-10: NMIs while a set is switched

A switch stops every CPU, and an NMI does not wait for that: the
handlers of hwpmc(4), of a watchdog or of a request to stop could run
a function whose entry is being written. `kernel/` now puts the NMIs
of that time off and has each CPU send itself one afterwards
(docs/DESIGN.md 4.11); the four functions an NMI runs before that
question can be asked are refused by the tool and by the kernel. The
upstream branch stops the CPUs in the same way; NMIs against it were
not tried.

The NMIs of the test come from QEMU (`inject-nmi` over QMP, to every
CPU, 400 a second), and a handler of the test module takes them.

| Run | Result |
|---|---|
| `nmi.vm` on `LIVEPATCH-DEBUG` (4 CPUs) | 11 checks |
| `--suite` on `LIVEPATCH-DEBUG` (4 CPUs, `WITNESS`, `INVARIANTS`) | 352 checks; lock order reports: the stock pair of vtnet(4) and the sysctl lock only |
| `fuzz.vm` on `LIVEPATCH-DEBUG` (the reader refuses four names now) | 1200 damaged modules: none bad, nothing left allocated |
| `--suite` on `LIVEPATCH-NOP` (2 CPUs) | 352 checks; 81 NMIs put off in the 300 switches, 26 in the 100 |
| `nop.vm` on `LIVEPATCH-NOP` (2 CPUs) | 84 checks |
| `--suite` on `LIVEPATCH-GENERIC` (4 CPUs) | 352 checks; 231 NMIs put off in the 300 switches, 80 in the 100 |

What `nmi.vm` counted on `LIVEPATCH-DEBUG` (two runs):

| Step | NMIs sent by QEMU | Result |
|---|---|---|
| 2 seconds at 50 a second, no switch | 101, 100 | none put off; the handler counted 404 and 400 (one for each CPU) |
| `hostname_tag` enabled and disabled 300 times | 11938, 12038 | 187 and 122 put off, each sent again (`nmi_held` = `nmi_resent`); the handler counted 47630 and 48064 |
| the handler's function patched (`kpbmod_nmi_step()`), 2 seconds | 101 | 404 counted by the new code, none by the old |
| that set disabled and enabled 100 times | 4097, 4075 | 48 and 50 put off; the new code counted 8353 and 8113, the old 7930 and 7886 |
| the set disabled, 2 seconds | 101, 100 | the old code only |

**Found on the way, in the stock path.** The first version of the test
left the NMIs to the kernel (`machdep.panic_on_nmi=0`): an NMI that no
handler takes ends in `isa_nmi()`, which writes a line to the log from
the NMI handler. At 400 a second the guest stopped answering within
seconds. Where its CPUs were, in two runs with switches: three in
`nmi_call_kdb_smp()` waiting for its lock, the fourth in a loop of
protection faults at the `%gs`-relative load of the fault entry
(`prot_addrf`). A control run with the patch code idle (no patch
loaded, no switch) ended the same way: the console went silent in the
first second of the NMIs and the machine reset later. Whether that is
the kernel or QEMU's emulation (TCG) was not looked into; a guest with
a handler for its NMIs does not get there, and the test has one.

Not tested: NMIs of a real source (hwpmc(4) sampling needs a PMU,
which TCG does not have), a machine check during a switch (not held
back), FRED entry (`trap_fred_k()`; not on this CPU model), and a
kernel without `options SMP`. *(2026-12-20: there is none on amd64,
`sys/amd64/amd64/machdep.c` has `#error amd64 requires options SMP`.)*

### 2026-12-10: return addresses left over on a stack

A switch reads every kernel stack word by word and takes a
call-preceded address into the code it changes for a thread inside that
code. A stack also keeps what calls long over wrote, wherever a later
function reserved room and did not fill it; such a word kept a set out
for as long as its thread slept, and the report named a thread that was
not there. `kernel/` now follows the frame pointers of the stack and
passes a word by when it can show that no frame belongs to it
(docs/DESIGN.md 4.12); what it cannot show still counts. The upstream
branch reads no stacks.

The test module makes the case: `kpbmod_stale_work()` calls a leaf and
returns, and `kpbmod_stale_wait()` then sleeps above that return
address, under a buffer it never writes (`stale.vm`,
`module-stale.patch`).

| Run | Result |
|---|---|
| `stale.vm` on `LIVEPATCH-DEBUG` (4 CPUs) | 17 checks |
| `--suite` on `LIVEPATCH-DEBUG` (4 CPUs, `WITNESS`, `INVARIANTS`) | 368 checks, 16 of them `stale.vm`; 177 NMIs put off in the 300 switches of `nmi.vm`, 82 in the 100 |
| `fuzz.vm` on `LIVEPATCH-DEBUG` | 1200 damaged modules: none bad, nothing left allocated |
| `--suite` on `LIVEPATCH-NOP` (2 CPUs) | 368 checks; 122 NMIs put off in the 300 switches, 35 in the 100 |
| `nop.vm` on `LIVEPATCH-NOP` (2 CPUs) | 84 checks |
| `--suite` on `LIVEPATCH-GENERIC` (4 CPUs) | 368 checks; 274 NMIs put off in the 300 switches, 78 in the 100 |

What `stale.vm` saw (the same in every run, on the three kernels):

| Step | `kern.patch.unwind=0` | `kern.patch.unwind=1` |
|---|---|---|
| enable a patch for `kpbmod_stale_work()`, one sleeper above its left-over address | refused, `EBUSY`: "thread … (pid …, sysctl) is in kpbmod_stale_work" | enabled; `kern.patch.stale` +1 |
| disable it, a second sleeper above an address of the patch module | refused: "… is in mod_stale.ko" | disabled; `kern.patch.stale` +1, and the module unloads |

The sleepers woke afterwards and returned over their frames;
`procstat -kk` had shown them in `kpbmod_stale_wait()` only. `busy.vm`,
where the thread is in the code, refuses as before with the rule on.

Not tested: a left-over address in the stack of a thread that is on a
CPU when the CPUs are stopped (the rule is the same, the frame pointer
comes from the stop's own handler), one under a trap frame, and code
built without frame pointers (the rule finds no chain there and counts
every word, as before).

### 2026-12-15: shadow variables that go with their objects

A shadow variable of `kernel/` lived until the patch freed it. A patch
that does not change the code where its object dies had no place to do
that: the variable of a prison that was removed stayed, and the next
object at that address found it. `livepatch_shadow_follow()` now has
the allocators tell (`free(9)`, `uma_zfree(9)`, `uma_zfree_smr(9)`;
docs/DESIGN.md 4.7), and the template of `hooks-template --shadow`
asks for it in its `pre_patch` callback. The upstream branch has no
shadow variables.

`follow.vm` uses the patch of `shadow.vm` (a count for every prison
that reads the host name; nothing of the code that frees a prison is
changed) with three sets of callbacks:

| Step | Seen |
|---|---|
| the template's callbacks; three prisons read, one jail removed | 3 variables, then 2; `kern.patch.shadow_freed` +1; a new jail of that name starts at "read1" |
| 40 jails made and removed, 26 of them after a read | 3 variables as before, `shadow_freed` +26 |
| the set disabled | no variable left, nothing followed |
| a destructor of the patch module (`follow-hooks.c`); a jail removed after 3 reads | the destructor ran once and read the prison's name and the count: "kpbfollow: prison kpbtwo is freed after 3 reads" |
| 25 objects each that the hooks file makes and gives back with `zfree(9)`, `uma_zfree(9)` of a zone of its own, `uma_zfree_smr(9)`, and a `realloc(9)` that moves them; 25 more freed after `livepatch_shadow_unfollow()` | a second destructor saw 25 of each kind, every object still whole and the one of its variable; `shadow_freed` +100; the last 25 variables stayed behind their objects |
| a cumulative patch replaces that set, then the first module is unloaded | "shadow variables 0x5364f9d are no longer freed with their objects"; nothing followed; the variables are the new set's, which frees them when it is disabled |
| at the end | `vmstat -m`: nothing of `livepatch_shadow` in use; no line of the kernel's log names the patch code (`WITNESS` and `INVARIANTS` were on) |

The allocators are changed in every kernel with `options LIVEPATCH`,
so everything was run again (the suite has `follow.vm` and `extmod.vm`,
below, since this change):

| Run | Result |
|---|---|
| `follow.vm` on `LIVEPATCH-DEBUG` (4 CPUs) | 30 checks |
| `--suite` on `LIVEPATCH-DEBUG` (4 CPUs, `WITNESS`, `INVARIANTS`) | 414 checks, 29 of them `follow.vm`, 17 `extmod.vm`; 234 NMIs put off in the 300 switches of `nmi.vm`, 57 in the 100 |
| `fuzz.vm` on `LIVEPATCH-DEBUG` | 1200 damaged modules: none bad, nothing left allocated |
| `--suite` on `LIVEPATCH-NOP` (2 CPUs) | 414 checks; 114 NMIs put off in the 300 switches, 35 in the 100 |
| `nop.vm` on `LIVEPATCH-NOP` (2 CPUs) | 84 checks |
| `--suite` on `LIVEPATCH-GENERIC` (4 CPUs) | 414 checks; 247 NMIs put off in the 300 switches, 93 in the 100 |
| `follow.vm` with the objects of the other allocators (the row above), on `LIVEPATCH-DEBUG` | 33 checks |
| `--suite` with that `follow.vm`, on `LIVEPATCH-DEBUG` (4 CPUs) | 417 checks, 32 of them `follow.vm`; 270 NMIs put off in the 300 switches, 120 in the 100 |
| the same on `LIVEPATCH-NOP` (2 CPUs) | 417 checks; 127 NMIs put off in the 300 switches, 40 in the 100 |
| the same on `LIVEPATCH-GENERIC` (4 CPUs) | 417 checks; 266 NMIs put off in the 300 switches, 99 in the 100 |

**Found on the way, in the tool.** The function that makes those
objects has a local the compiler protects, and clang 18 reads the
stack protector's guard through the GOT. The code of a patch has such
references rewritten when it is extracted; a hooks file is compiled by
the module's make as it is, and the kernel refused the module
("unexpected relocation type 42"). `build` now rewrites what is left
in the module after its make ("1 GOT reference(s) of the hooks file
rewritten as direct ones").

Not tested: what a free costs while an id is followed (every free then
looks at a chain of the table; not measured), an object freed in an
interrupt or with a spin lock held (the rules for a destructor say what
it may do there; the test's objects are freed by a thread), and an SMR
zone whose readers still hold an object when its variable goes.

### 2026-12-15: a patch for a module built outside the kernel build

The modules the tool could patch were the ones the kernel's make
builds. A module of a port, or a driver of one's own, has a directory
with a Makefile and its objects, and is not in the source tree. `build
--module-dir DIR` takes such a module (docs/DESIGN.md 4.8): the patch
is for the sources in that directory, the commands come from the
module's own make, and before anything is compared the tool compiles
the unpatched sources once more and holds the result against the
objects that are there. `kernel/` only: the upstream branch patches
the kernel alone.

The test module `tests/realkernel/extmod` (`kpbext.ko`: two files with
a static `kpbext_show()`, `kpbext_add()` and `kpbext_value` in each)
is built as a port builds one: in a copy of its directory outside the
tree, with the tree's make, `SYSDIR` and no debug information, so
there is no `kpbext.ko.full` and the module's symbol table names no
source files. `extmod.patch` changes the second `kpbext_show()`;
which of the two it is, and which `kpbext_value` it reads, the tool
has to work out from the objects next to the module.

| Step (`extmod.vm`, `LIVEPATCH-DEBUG`, 4 CPUs: 18 checks) | Seen |
|---|---|
| the module loaded, the patch loaded and enabled | `kern.patch.trampolines` names `kpbext_show:1`; `debug.kpbext.b` 52 becomes 7072, `debug.kpbext.a` (the function of that name in the other file) stays 11 |
| `b_value` of the module written, then `a_value` | 7046, and no change: the new code reads the `kpbext_value` of its own file |
| the module unloaded and loaded under the enabled patch | "kpbext.ko is loaded, 1 function(s) redirected"; 7072 again |
| the patch loaded and enabled before the module | "kpbext.ko is not loaded; its functions are patched when it is", `kern.patch.ext_fix.pending` 1; 0 and 7072 once the module is loaded |

The same script is part of the suite on the three kernels (the table
above).

What the tool says of that patch, and that its three references to
the module go by position:

```
kpatch-build: meta files not used (the module in .../ext/extmod was not built in meta mode); asking make
kpatch-build: module .../ext/extmod/kpbext.ko: 6 function(s), id 83342796
kpatch-build: comparing the module's objects with what its make compiles now
  func  kpbext_show #1 (kpbext.ko) -> __kpb_new_0_kpbext_show
  reloc 0: kpbext_add #1 (kpbext.ko) <- __kpb_0_kpbext_add
  reloc 1: kpbext_scale #0 (kpbext.ko) <- __kpb_0_kpbext_scale
  reloc 2: kpbext_value #1 (kpbext.ko) <- __kpb_0_kpbext_value
```

The check of the build, with an argument the module's own build did not
have (`--module-make-arg DEBUG_FLAGS=-g`), ends it there:

```
kpatch-build: error: .../ext/extmod/kpbext_b.o is not what its source gives with the commands of this make (.strtab, .rela.text, .rela.data, .llvm_addrsig and 1 more differ): rebuild the module, or give the arguments its make was given (--module-make-arg)
```

Not tested: a module from the ports tree (the test module has a
Makefile of three lines), one built with a compiler other than the
kernel's, a module whose make needs more than `SYSDIR` to print the
commands of its build, and one patch for the kernel and such a module
together (two patches for now).

### 2026-12-15: a snapshot of a real build directory

`kpatch-build snapshot` keeps of a kernel build directory what a later
`build` reads, and `build` in a directory unpacked from one checks it
against the manifest first (docs/PUBLISHING.md). Until now that ran on
the test trees only. On the real tree: `LIVEPATCH-META`
(`LIVEPATCH-MINI` with `WITH_META_MODE=yes -DNO_FILEMON`, the tree with
`kernel/`; `cc_dctcp.ko`, the test module `kpbmod.ko` and the DTrace
modules are built with it).

| | |
|---|---|
| the build directory | 255 MB |
| the snapshot | 2791 entries (2759 files, 32 links), 87 MB; 168 MB left out (1088 files: the kernel's objects, the split debug files); 2256 source files listed with their SHA-256 |
| as `.tar.xz` | 19 MB, 42 seconds, 139 MB of memory |
| the archive against the directory | every file the same, every link with the target of the build's |
| the archive unpacked by the `tar` of FreeBSD 15.2-STABLE, in the guest | 2760 files with the SHA-256 of the archive's, 32 links with the targets of the manifest |
| `build` where only what the snapshot holds is left, the 23 patches of the suite (kernel, modules, hooks, `--per-thread`, `--replace`) | "build directory from a snapshot of revision 16c6a7d5…+: 2256 source file(s) are as the build read them"; the 23 modules are the ones the whole directory gives, byte for byte |
| one line added to `sys/kern/kern_mib.c` | "… is not the source tree this kernel was built from: sys/kern/kern_mib.c differs from what the build read; check out revision 16c6a7d5…" |

**Found: the links.** The build directory has 32 symbolic links, 27 of
them into the source tree (`machine`, `x86`, `i386` in the kernel's
directory and in every module's). The `tar` of this host makes no link
that leads outside the directory it unpacks into and writes a plain
file in its place; a build there ended in a compiler error about a
header. The manifest now lists the links, and `build` names the first
that is missing before it compiles anything:

```
kpatch-build: error: …/sys/LIVEPATCH-META: i386 and 26 more are not the symbolic links of the build (i386 -> …/src-lp/sys/i386/include): unpack the snapshot with a tar that keeps them
```

For the same reason the build above did not run in a directory this
host's `tar` unpacked: it ran in the build directory itself, after
everything that is not in the archive was moved away and the manifest
put in. What that leaves out is below.

Not tested: a build in a directory that FreeBSD's `tar` unpacked (the
guest unpacked the archive right, as the table says, but has no
toolchain of this tree; the unit tests build in a directory Python's
`tarfile` unpacked, on the test trees), a kernel the size of `GENERIC`
(the numbers above are of the small one), a build directory made with
filemon(4), a snapshot taken in a `make release`, and a source tree
checked out again at the revision of the manifest (the tree here was
the one the kernel was built from).

### 2026-12-15: SDT probes in the new code; probes that come back

Two things the entry of 2026-12-10 left open. A patch built for a
function with SDT probes carried none of their sites, so the probes
were silent in the new code; and a probe that a provider was kept from
writing while its function was patched stayed unwritten after the
patch had gone. Now the patch carries the records of the probe sites
of the functions it defines (`set_sdt_tracepoint_set`), sdt reads them
at its load, `kernel/` writes the sites of a probe that was enabled
before the patch came (`kern.patch.probe_sites`), and the providers
leave a note of the write that was kept out, which the stop that ends
the claim makes (`kern.text_deferred`; docs/DESIGN.md 4.10). The
upstream branch is as it was.

| Run | Result |
|---|---|
| `dtrace.vm` on `LIVEPATCH-DEBUG` (4 CPUs) | 56 checks |
| `--suite` on `LIVEPATCH-DEBUG` (4 CPUs), `LIVEPATCH-NOP` (2 CPUs) and `LIVEPATCH-GENERIC` (4 CPUs) | 437 checks each, 55 of them `dtrace.vm` |
| `fuzz.vm` on `LIVEPATCH-DEBUG`, with a fifth group of 300 for the records of probe sites | stopped at one copy of the third group: see below |
| after the two changes below: `fuzz.vm` on `LIVEPATCH-DEBUG` | 1500 damaged modules (47, 48, 30, 36 and 84 of each 300 meant to enable; 19, 5, 17, 18 and 2 to be refused; 2 of the new kind): none bad, nothing left allocated |
| after them: `--suite` on `LIVEPATCH-DEBUG` | 437 checks, at the second attempt: see "Seen once" |

What `dtrace.vm` saw that it could not before:

| First | Then | Result |
|---|---|---|
| patch for `sysctl_hostname()` enabled, `fbt::sysctl_hostname:entry` enabled over it (not written, `kern.text_deferred` 1) | the set disabled | the probe is written then and fires in the function's own code; `kern.text_deferred` 0 |
| patch for `cache_purge()` enabled | `vfs:namecache:purge:done` | fires: the site of the new code came with the patch ("1 DTrace SDT probe site(s) of the new code go into the patch") |
| that probe on, the set disabled under it | | the jump sdt was kept from writing at the entry is written, and the probe fires in the old code |
| `priv:kernel:priv_check:priv-ok` enabled | the patch for `priv_check_cred()` (4 sites) loaded and enabled | sdt wrote nothing at the load; the stop that enables the set writes the sites of the new code (`kern.patch.probe_sites` +2), and the probe fires there |
| the patch first | the probe | sdt writes the sites itself (`probe_sites` +0) |
| the patch unloaded while the probe is on | | the probe stays in the kernel's own code and fires |

**Found by the fuzz run: the test was wrong.** One copy of the module
patch loaded though the test expected a refusal: the relocation of its
hook for the module's unload named another symbol. The symbol was the
one of a section the kernel's linker does not load (`.llvm_addrsig`),
which keeps the value 0 of the file: the hook was NULL, no hook, and
the kernel was right to load the copy. `fuzzmod.py` now knows which
sections are loaded and expects a refusal only for a value that is not
0.

**Found by reading the code for it: a pointer that changes later.**
When a module that a loaded patch changes comes, the relocations of
the patch are applied a second time. A damaged record could take a
hook from a symbol of that module: NULL when the patch was loaded, so
it passed the check, and an address inside the module afterwards,
which nothing looked at again; an enable would have called it. No tool
writes such a record, and no copy of the earlier fuzz runs held one.
The checks of the new functions and the hooks now run again after the
second relocation, and a patch that fails keeps the module out. The
fuzz run makes such copies on purpose (kind `k`, two of the 300 of the
module patch):

```
livepatch: k0056.ko: set dctcp_shift: hook for cc_dctcp.ko is not a function of the module
linker_load_file: /mnt/fuzz/dctcp_shift/k0056.ko - unsupported file type
```

with the module loaded first, and with the copy loaded first:

```
livepatch: k0056.ko: cc_dctcp.ko is not loaded; its functions are patched when it is
livepatch: k0056.ko: set dctcp_shift: hook for cc_dctcp.ko is not a function of the module
livepatch: cc_dctcp.ko does not fit the loaded patch k0056.ko and is not loaded; unload the patch first
```

**Seen once: `stale.vm` refused.** The first run of the suite after
these changes stopped at `stale.vm`: with the frame pointers followed
the set was still refused for the sleeper (`thread … is in
kpbmod_stale_work`). The script alone passed right after (17 checks),
and so did the whole suite at the second attempt; the suite had passed
on three kernels before with the same code but for the check above,
which that path does not reach. The cause was not established.
One that fits: the sleeper's buffer, never written, held the words of
a context that an interrupt had saved there earlier, and next to such
words the rule of 2026-12-10 does not call an address left over (a
limit it names). The next entry is about that rule.

Not tested: `LIVEPATCH-NOP` and `LIVEPATCH-GENERIC` with the second
check (their suites ran before it); the carried records on the two
upstream kernel sides with DTrace (the tool writes them for every
side, and sdt reads the set of any module); `livepatch_sites()` on a
damaged record with sdt loaded (the fuzz run has no sdt in the kernel,
which would trust the records); a probe of a module, or a static one,
in new code (the tool leaves those sites out and says so); and what
the entry of 2026-12-10 lists.

### 2026-12-15: switches thread by thread: the way to user mode, more first instructions, jumps

Three changes to the sets that are switched thread by thread
(docs/DESIGN.md 4.9), all in `kernel/` and the tool; the upstream
branch has no such sets.

**The way to user mode.** A scan can move only a thread it finds
outside the stubs, and a thread asleep in a system call under one
stays where it is. Now such a thread is asked to look for itself when
it leaves the kernel (`TDA_LIVEPATCH`, `livepatch_ast()`;
`kern.patch.crossed` counts), and `kern.patch.transition_wake=1` ends
the interruptible sleeps of the threads that are in the way
(`sleepq_abort()` with `ERESTART`; `kern.patch.woken`). The write is
a request for the switch that is open; nothing wakes a thread
unasked, because a program can see the interrupted call.

**More first instructions.** A stub runs the first instructions of
the old function in their place, so they must be ones that can run
elsewhere. Instructions with a memory operand are now among them,
also relative to `%gs` and to `%rip` (for the last the kernel corrects
the displacement when it writes the stub). What `kernel-info
--functions` counts as fit for such a switch:

| Kernel | functions | fit before | with memory operands | with `%rip` as well |
|---|---|---|---|---|
| `LIVEPATCH-MINI` | 17160 | 13116 (76%) | 15755 | 16301 (95.0%) |
| `LIVEPATCH-DEBUG` | 17472 | | | 16639 (95.2%) |
| `LIVEPATCH-GENERIC` | 39646 | | | 37960 (95.7%) |
| `LIVEPATCH-NOP` | 17166 | | | 17155 (99.9%) |

The rest start with a test of a byte in memory, an operation of 16
bits or a jump: a long tail.

**Jumps into those instructions.** That no jump of a function aims
into the instructions a stub runs was checked by the tool only. The
kernel now reads the function itself (`livepatch_md_insn()`, a decoder
of instruction lengths with the tables of `kpb/x86.py`), and a set
with a function that fails, or that it cannot read, is switched with
all threads at once. Both decoders on every function of the four
kernels, the kernel's compiled on the host:

| Kernel | functions read | differences | with such a jump | not readable |
|---|---|---|---|---|
| `LIVEPATCH-DEBUG` | 17565 | 0 | 0 | 0 |
| `LIVEPATCH-GENERIC` | 39743 | 0 | 0 | 0 |
| `LIVEPATCH-NOP` | 17259 | 0 | 0 | 0 |
| `LIVEPATCH-MINI` | 17231 | 0 | 0 | 0 |

No function of these kernels has such a jump, so the test module has
one written by hand (`kpbmod_back.c`), whose jump a sysctl points
into its first instructions and back.

| Run | Result |
|---|---|
| `perthread.vm` on `LIVEPATCH-DEBUG` (4 CPUs) | 94 checks |
| `--suite` on `LIVEPATCH-DEBUG` (4 CPUs), `LIVEPATCH-NOP` (2 CPUs) and `LIVEPATCH-GENERIC` (4 CPUs), with the next entry's code | 467 checks each, 93 of them `perthread.vm` |
| `nop.vm` on `LIVEPATCH-NOP` (2 CPUs) | 105 checks |
| `fuzz.vm` on `LIVEPATCH-DEBUG` | 1500 damaged modules (47, 48, 30, 36 and 84 of each 300 meant to enable): none bad, nothing left allocated |

These suites are also the first on `LIVEPATCH-NOP` and
`LIVEPATCH-GENERIC` with the second check of a patch's pointers (the
entry before this one).

What `perthread.vm` saw that it could not before:

| Step | Result |
|---|---|
| a set for `kern_clock_nanosleep()` enabled over a `sleep` | the switch stays open, the sleeper is named |
| `kern.patch.transition_wake=1` | the switch completes; `kern.patch.woken` counts the sleeper, the `sleep` is still there (its call was started again), and `kern.patch.crossed` has counted threads on their way out |
| the same for the way back | the same |
| `pt_entry`: a patch for three functions whose first instructions read memory, one of them through `%rip` (`sysctl_intrnames()`) | enabled thread by thread; each answers from the new code (`prot=64 osrel=4000000`, 8 bytes of `hw.intrnames`), and from the old code again after the way back |
| `pt_back` with the jump of `kpbmod_back()` aimed into its first instructions | `livepatch: pt_back: not switched thread by thread (kpbmod_back: a jump in it aims into its first instructions, which run in a stub); all threads at once instead`, for the enable and for the disable; the function answers 71, then 17 |
| the jump aimed back | switched thread by thread, no new message |

Not tested: kernel threads that never leave the kernel and sleep
without `PCATCH` (the request does not reach them; the scans still
do); a program that does not restart its call; a function whose
displacement does not fit after the move (`ERANGE`, in the host
harness only); a kinst probe inside a function under the kernel's
check of jumps (its breakpoint reads as an instruction that cannot be
told apart: all threads at once, by the code, not by a run); real
hardware.

### 2026-12-15: return addresses left over, by the code that called

The rule of 2026-12-10 gives up after a call through a pointer and
next to the words of a context that an interrupt saved; `stale.vm`
was refused once in a run of the suite (the entry before the last),
perhaps by such words in the sleeper's buffer. A second test now
decides where the first cannot (docs/DESIGN.md 4.12,
`kern.patch.unwind=2`, the default): the return address above the
frame below the word lies inside a function that makes its frame
before anything else, so the frame above the word is that function's
and the word is in its own storage.

What `stale.vm` saw (26 checks alone on `LIVEPATCH-DEBUG`, 4 CPUs; 25
in each of the three suites above):

| Sleeper | `kern.patch.unwind=1` | `kern.patch.unwind=2` |
|---|---|---|
| after a call by name, the stack below cleared first | enabled, `kern.patch.stale` counts | |
| after a call through a pointer | `Device busy`: `thread … is in kpbmod_stale_work` | enabled, counted |
| after a call by name, with `%rip`, `%cs` and `%rflags` of an interrupted kernel context written into its buffer | `Device busy` | enabled, counted |

The third row is the refusal of the suite run, made on purpose: so
words like these do stop the first rule. That it was what happened
then is still not shown. The test module now clears the stack below
its handler before it makes a sleeper, which takes the chance out of
the first row.

The argument needs the entry code of interrupts and traps to lie
inside no function with a frame. In the four test kernels the code
that calls `trap()`, `trap_check()`, `amd64_syscall()`,
`lapic_handle_timer()`, `lapic_handle_intr()`,
`smp_rendezvous_action()`, the handlers of the other IPIs, `ast()` and
`fork_exit()` from assembly is inside no function symbol with a size
(the calls from C, as from `trap_fred_extint()`, are inside functions
with a frame, which are links of the chain themselves).

Not tested: a word in the frame of a module that no loaded patch
changes, or of assembly (they count as before, by the code); a kernel
without the symbols of its static functions (the function is not
found then, and the first rule decides); arm64.

### 2026-12-15: one patch for the kernel and a module built outside its build

`build --module-dir DIR --kernel-patch PATCH` (docs/DESIGN.md 4.8): a
diff for the module's sources and one for the kernel's tree go into
one patch module with one set. Until now such a fix was two patch
modules, enabled one after the other. Nothing in `kernel/` changed for
it: records for the kernel and for a module in one set were there
since the module targets (`module-kernel.patch`).

`ext_both` of `tests/realkernel/extmod.vm` is built from
`extmod-both.patch` (the handler of `kpbext_b.c`) and
`extmod-kernel.patch` (`sysctl_kern_supported_archs()` of
`kern_mib.c`, and a new function `kpb_ext_base()` that the new code of
both calls). What the build said and the guest did:

| Kernel | The kernel's half | The module's half | `extmod.vm` |
|---|---|---|---|
| `LIVEPATCH-DEBUG` | `make -n` in the build directory | `make -n` in the module's directory | 33 checks |
| `LIVEPATCH-META` (built with `WITH_META_MODE=yes -DNO_FILEMON`) | its meta files | `make -n` (the module was not built in meta mode) | 33 checks |

In the suite on `LIVEPATCH-DEBUG` (4 CPUs), with `ext_both` next to
the other 26 patch modules: 482 checks, 32 of them in `extmod.vm`.

- The object of `kern_mib.c` gave one changed function, the new one,
  and five whose `__LINE__` values moved (left out); the object of
  `kpbext_b.c` one changed function with three references to statics
  of the module by position. No warning about `kpb_ext_base`, which
  the kernel does not have: the other object of the patch defines it.
- Loaded before the module and enabled, the patch switched the
  kernel's function at once (`kern.supported_archs` reads `kpatched
  amd64`) and showed one function pending; `kldload kpbext` redirected
  it (`debug.kpbext.b` 7372: 300 of it from the function in the patch
  module). One write of 0 to `enable` took both back and one write of
  1 brought both; with the module unloaded the kernel's function
  stayed as the patch has it.

Not tested on a real tree: a diff for the tree that changes a header
the module reads (the module's make is asked about those files too,
and its `.depend` or meta files decide; the host tests have such a
header in their tree, `test_a_header_of_the_tree`); a snapshot of a
real kernel together with such a module (the host tests build from a
snapshot of their tree). Not tested at all: a module from the ports
tree.

### 2026-12-15: machine checks during a switch

`kernel/` now holds machine checks back while the CPUs are stopped for
a switch (docs/DESIGN.md 4.11; `patches/mca.c.diff`), as it does NMIs
since 2026-12-10. The upstream branch has nothing of the kind.

Where the handler runs for the ones put off was decided twice. The
first version called `mca_intr()` from the action of the rendezvous,
on each CPU, before the stop was over; `mce.vm` passed with it (300
switches under 12147 machine checks, 34 put off). Reading
`smp_rendezvous_action()` then showed that it must not: an action may
not make a thread runnable, and the handler queues a task for an
error it has recorded; on the CPU that started the stop it would also
take the locks of a sleep queue under `smp_ipi_mtx`. Now the thread
that made the stop binds itself to each CPU that has put one off,
after the stop, and calls the handler there.

`tests/realkernel/mce.vm` on `LIVEPATCH-DEBUG`, 4 CPUs, QEMU's own
processor (the numbers of one run):

| Step | Machine checks sent | What the guest counted |
|---|---|---|
| none switched, 2 s | 99 | 99 seen, 0 put off, a record for each CPU at the next scan |
| `hostname_tag` switched 2000 times | 631 | 41 put off, 41 calls of the handler after a stop |
| `mca_quiet` enabled (a patch for `mca_scan()`), 2 s | 98 | 98 seen, no record at the scan: the handlers ran the new code |
| `mca_quiet` switched 500 times each way | 351 | 15 put off |
| `mca_quiet` disabled, 2 s | 99 | records again; none left after the unload and a scan |

In the suite on `LIVEPATCH-DEBUG` (4 CPUs, `mca_quiet` next to the
other 27 patch modules): 494 checks, 12 of them in `mce.vm`; there 51
of 697 machine checks fell into the 2000 switches and 24 of 423 into
the 1000 of `mca_quiet`. The scripts before it had left QEMU's buffer
of translated code 83% full, see below.

`mce.vm` alone on the other two kernels (4 CPUs, 12 checks each):

| Kernel | Sent during the 2000 switches | Put off | Sent during the 1000 of `mca_quiet` | Put off |
|---|---|---|---|---|
| `LIVEPATCH-GENERIC` | 721 | 50 | 371 | 25 |
| `LIVEPATCH-NOP` | 568 | 18 | 360 | 31 |

The test first failed for a reason that has nothing to do with the
switch, and that is worth knowing for any test with QEMU's `mce`
command:

- With the switches made by a loop of `sysctl` commands and 400
  machine checks a second, the guest was reset in two runs of three,
  without a message of its own. QEMU's log of interrupts (`log
  int,cpu_reset`) had its line for it: `CPU 2: Previous MCE still in
  progress, raising triple fault`. QEMU does that when it is asked to
  send a machine check to a CPU whose `MCG_STATUS` still has `MCIP`,
  as a processor would shut down.
- The same happened with no patch loaded and nothing switched: 3000
  runs of `sysctl kern.hostname` under the machine checks, reset
  after 21623 of them. So it is not the code of this change.
- In the log 8430 machine checks were delivered in the order they
  were sent, one CPU after the other. Then the ones for two idle CPUs
  came late, after that of the CPU sent to after them, and the next
  one for the first of the two found its handler unfinished.
- The cause is QEMU's buffer of translated code. `info jit` in the
  monitor showed it growing by 33 MB a second under that loop (each
  program that starts is translated anew) and emptied when it reached
  its 1 GB: `TB flush count` went from 4 to 10 in three minutes, once
  every 30 seconds. After that every CPU has its handler translated
  again at its next machine check, which took longer than the 14 ms
  until the one after it.
- Leaving `MCIP` out of what is sent does not help: the guest then
  hung. One CPU stood at `doreti_iret` on the stack of the machine
  check, returning to that same instruction (the second machine
  check had overwritten the frame of the first), and the others
  waited for it in a rendezvous.

So `vm.py` asks the monitor how full the buffer is before it sends
machine checks, and when it is more than half full it has the guest
start programs until QEMU has emptied it (`VM.settle()`); and `mce.vm`
switches a set with one `sysctl` that is given all the values, so that
nothing is translated while the machine checks come. That also makes
the test short: 2000 switches in 5 seconds.

Not tested:

- A machine check that leaves an error to record. On QEMU's default
  processor (an AMD family 15) every uncorrected error that is
  enabled is fatal to FreeBSD, so the handler never got as far as
  recording one and queueing its task, neither at once nor in the
  call after a stop. The test's machine checks are of the kind the
  handler returns from at once.
- A second machine check for a CPU between the one it put off and its
  call of the handler (what clearing `MCIP` at the put-off is for):
  with some 30 ms between two for one CPU none came that early.
- A machine check that cannot be returned from (it panics).
- A processor's own machine checks, KVM, real hardware.

### 2026-12-15: still more first instructions: tests, 16 bits, jumps on a condition

A stub of `kernel/` runs the first instructions of a function in its
place while a set is switched thread by thread (docs/DESIGN.md 4.9), so
a function can be switched that way only when it starts with
instructions the stub can run. Three kinds were left out and are now
taken, with some smaller ones: a test with an immediate (`testb $1,
4(%rdi)`), operations on 16 bits, and a jump on a condition. For a jump
the stub writes one of its own, with 32 bits of distance, to the place
in the function that the original aimed at; a short jump is four bytes
longer in the stub, which both sides count against the stub's room.
The upstream branch has no such switch.

What `kernel-info --functions` counts as fit for a switch thread by
thread, of the patchable functions:

| Kernel | functions | before | now |
|---|---|---|---|
| `LIVEPATCH-MINI` | 17159 | 16301 (95.0%) | 16972 (98.9%) |
| `LIVEPATCH-DEBUG` | 17471 | 16638 (95.2%) | 17282 (98.9%) |
| `LIVEPATCH-GENERIC` | 39649 | 37963 (95.7%) | 39219 (98.9%) |
| `LIVEPATCH-NOP` | 17165 | 17155 (99.9%) | 17155 (99.9%) |

What each kind adds on `LIVEPATCH-DEBUG`, taken alone (they add up to
more together, because a test is mostly followed by a jump): a jump on
a condition 317, a test with an immediate 124, 16 bits 31, `inc` and
`dec` 30, a mov of 64 bits to a register 20, shifts 17, the short
forms for `%al` and `%eax` 15, `not` and `neg` 13, a mov of 8 bits 12,
a `lock` prefix 10, `imul` 5.

The 189 that are left on `LIVEPATCH-DEBUG`: 110 have a `call` in their
first five bytes; 23 start with a loop (behind the frame comes a `nop`
of twelve bytes, and with it the first instructions are sixteen bytes,
one more than is taken); 6 return within the first five bytes (`test;
je; ret`); one has two short jumps and more than the stub has room
for; and the other 49 are written by hand or start with something
rare (`rdtsc`, `mfence`, moves of control registers, `pushf`, `bswap`,
a push of an immediate). A call is left out for a reason, not for want of
code: called from a stub it leaves a return address into the stub on
the stack of a thread that may sleep, and made of a `push` and a `jmp`
it leaves the address of an instruction that no `call` stands before
any more (the jump to the stub has overwritten it), which the reading
of a stack would not take for a return address.

The rule is in two places as before, `livepatch_md_movable()` and
`x86.movable()`; besides the test of the suite, 800000 random byte
strings gave the same answer from both (the kernel's function compiled
on the host), 187763 of them a start that is taken.

`tests/realkernel/perthread.vm` has a new part. The test module got
three functions written by hand (`kpbmod_entry.c`): one starts with a
test of a byte and a long jump, one with a short jump and a store of
16 bits, one with a short jump and a locked count of a global, whose
displacement the stub has to correct by the four bytes its jump is
longer as well. `module-entry.patch` changes them and the function a
writer of `debug.kpbmod.hold` sleeps in. On `LIVEPATCH-DEBUG`, 4 CPUs:

| Step | Result |
|---|---|
| enabled, nobody inside | `test 101 102 word 103 -1 1234 0 count 104 0 1`: the new code |
| a sleeper in the new code, then disabled | open, 1 thread to go, 4 entries lead to stubs |
| `debug.kpbmod.entry` read 20 times meanwhile | `test 1 2 word 3 -1 1234 0 count 4 0 1` each time: the old code, its first instructions in the stubs, each function with its jump taken and not taken, the store made and the global counted once |
| turned round, and back | the new answers, then the old ones again |
| the sleeper woken | complete, disabled, nothing refused |

`perthread.vm` alone: 102 checks, passed. The suite on
`LIVEPATCH-DEBUG` (29 patch modules): 502 checks, passed.
`nop.vm` on `LIVEPATCH-NOP` (all of `perthread.vm` with it; the
functions written by hand have no `nop` at their entry there either):
113 checks, passed.

Not tested: a jump on a condition at the start of a function of the
kernel itself in a stub (the three of the test module are the ones
that ran; the tool and the kernel agree on the 644 more functions of
`LIVEPATCH-DEBUG`, and the stub writer is checked on the host);
`LIVEPATCH-GENERIC` was counted, not run; `fuzz.vm` was not run again
(nothing that is read from a module changed).

### 2026-12-15: return addresses left over: the calling code in any module

The second rule of docs/DESIGN.md 4.12 calls a return address on a
stack left over when the function of the frame below it was called
from inside a function that makes its frame first. The calling code
was looked up in the kernel, the patches and the modules they change;
a thread asleep in any other module kept such a word, and the set
out. `kernel/` now keeps a list of every module the linker has loaded
(`livepatch_mods`, from `livepatch_link_finish()` to
`livepatch_link_unload()`, with a malloc type of its own, so that
`vmstat -m` still shows under `livepatch` only what the patches hold)
and asks it in the two places that need it: `livepatch_func_of()`,
which finds the function around an address, and
`livepatch_code_ok()`, which says whether the start of that function
may be read. The upstream branch does not read stacks this way.

`tests/realkernel/stale.vm` has a new part: the sleeper of the test
module calls `priv_check()` first, so that a return address into
`priv_check_cred()` is left in the buffer it then sleeps over, next
to words that look like a context an interrupt saved; the patch is
`priv-check.patch`, for the kernel, and no patch for the test module
is loaded. On `LIVEPATCH-DEBUG`, 4 CPUs:

| Kernel side | `kern.patch.unwind=1` | `kern.patch.unwind=2` |
|---|---|---|
| as it was (control run) | refused, `is in priv_check_cred` | refused the same way after 20 tries: the script stops there, 28 checks passed |
| with the list, the lookup only | refused | refused: the function was found, its first bytes were not read |
| with the list in both places | refused | switched, `kern.patch.stale` one more; 31 checks, passed |

The middle row is the first run of the change: the lookup found
`kpbmod_stale_wait()`, and the check of its first instructions said
no because it still knew only the patches' modules. A printout of
what the rule saw (not kept in the code) showed the frame, the return
address and the function found, with `push %rbp; mov %rsp,%rbp` at
its start.

The suite on `LIVEPATCH-DEBUG` (29 patch modules): 507
checks, passed; the leak checks (`livepatch=0` after each script)
hold with the list in a malloc type of its own.

Not tested: a module loaded by the boot loader as the calling code
(`link_elf_link_preload_finish()` calls the same hook; `preload.vm`
loads patches that way, not the caller of a sleeper); `fuzz.vm` was
not run again (the hooks read nothing new from a module: they note
the file, and a file whose load fails is taken off the list by the
unload that follows).

### 2026-12-15: the table of the shadow variables grows

The shadow variables of `kernel/` were in a hash table of 1024 chains
whatever their number (Linux has a fixed table for its shadow
variables too, of 4096 chains). With many variables every lookup
walked a long chain under the spin mutex, and, worse, with an id
followed nearly every `free(9)` in the kernel found a variable in the
chain of its address and took the mutex to look. Now `alloc` makes a
table with four times the chains when there are two variables a chain,
up to 2^20 chains, and the calls that take the mutex anyway move the
old table over, eight chains each; docs/DESIGN.md 4.7 has the three
rules that keep the read without the mutex right meanwhile. The
upstream branch has no shadow variables.

The hash changed as well. It was the address shifted and folded;
objects of one size from one zone differ in few bits of their
addresses, and with 65536 chains they used a quarter of them. It is a
multiplication with an odd constant now, the upper half of the
product.

On the host (`test_shadow_table_grows` of `tests/test_kernel_side.py`:
the kernel's code over stand-ins for the mutex and malloc(9), one
thread, so it tests the rules and not the timing):

| Variables | Chains in the end | Tables allocated | Checked |
|---|---|---|---|
| 1500 | 1024 | 0 | as before |
| 100000 | 65536 | 3 | after every `alloc`, eight variables made so far are found, and a free that read any of the tables there have been would take the mutex for them; 300 of the variables were made while a table was being filled |
| 100000, no memory for a table without waiting | 1024 | 0 | the same, on long chains |
| 700000 | 1048576 (the most) | 5 | the same |
| 32769, then on while the fourth table is being filled | 65536 | 3 | the three ways out (with the object, `free`, `free_all`) with most chains still in the old table |

What a free with nothing to find costs, with 334 variables left
behind: of 100000 frees, 32671 took the mutex on 1024 chains, 494 on
65536 (3224 with the old hash). Three mistakes put into the code on
purpose (a moved chain left empty, the new table read before it is
complete, the chain not looked up again under the mutex) were each
noticed by this test.

`free_all` has to see every chain and gives the mutex up between
pieces of 4096. The stand-in for the mutex lets "another CPU" in at
that moment, which makes variables until a table is begun and then 0,
100 or 5000 more (the table just begun, partly filled, complete when
the walk goes on): the walk starts again each time and frees all
32760 variables of its id. A walk that went on in the old table
instead was noticed as well. The other CPU also frees 64 objects of
that id at that moment, most of them in chains the walk has not come
to: their variables go with them there and then, because the id stays
followed until the walk is over. (The first version of the change
ended the following before the walk, as the code did when the walk
was one hold of the mutex; such a variable then stayed behind its
object until the walk came to it. Found by reading, then put into the
test.)

In the VM, `tests/realkernel/follow.vm` has a new part: three writers
of a sysctl of the hooks file (`debug.kpbfollow.many`), let go
together, each keep 40000 objects with a variable of an id of their
own, find every one, free half with their objects (the ids are
followed) and half with `livepatch_shadow_free_all()`. So the table is
filled, moved and read by three CPUs at once, and a writer notices a
variable of its own that a free did not find. On `LIVEPATCH-DEBUG`,
4 CPUs:

| Step | Result |
|---|---|
| 3 x 40000 variables made, found and freed | two seconds; `kern.patch.shadow_freed` +60000, the destructor saw 120000, none wrong, none left |
| the most objects at a time | 120000: all three had all of theirs |
| `kern.patch.shadow_chains` | 65536 |
| `vmstat -m`, `livepatch_shtab` | 3 tables in use; `livepatch_shadow` 0 at the end of the script |
| the jails' variables, made before the table grew | found afterwards: the rest of the script as before |

`follow.vm` alone: 38 checks, passed; that run was made before the
walk of `free_all` kept the following to its end. The suite on
`LIVEPATCH-DEBUG` (29 patch modules) was run with the code as it is
now: 512 checks, passed, with the same numbers in this table.

Not tested: a table allocated with `M_NOWAIT` in the kernel (on the
host only); more than 120000 variables in the VM; in the VM, a table
begun in the middle of the walk of `free_all` (the host test makes
that happen, the VM run does not show whether it did).

### 2026-12-16: a build that is ended by a signal

Found by a mistake of the test host, not by a test. A run of the
suite was stopped while `kpatch-build build` was compiling the patch
for `cc_dctcp.ko`: the tool was ended by a signal (which one was
not recorded) with `module.patch` still in
`sys/netinet/cc/cc_dctcp.c`. `build` promises
the tree back however it ends, and kept that for an error and for the
keyboard's signal only. The next run built the kernel first, so its
make compiled `cc_dctcp.o` from the patched source, and stopped two
minutes later at the dry run of the same patch ("command failed"),
which is the only reason the left-over patch was seen at all: with
another patch the run would have tested a module that already had the
change.

| Now | Checked by (`tests/test_units.py`) |
|---|---|
| `SIGTERM`, `SIGHUP` while the tree is patched: sources and timestamps back, then exit code 128 + the signal | a build on the command line held at its `make -n`; signal for the tool alone, and for its whole process group; `make -n` in the build directory has nothing to do afterwards |
| no signal ends a `patch` halfway, or comes between a patch and the note that it is applied, or between the steps of the way back | `build.held()`: a signal sent inside comes when it is left |
| an ignored signal stays ignored | the same build under an ignored `SIGHUP` ends with its module |
| a patch that is in the tree already | said in those words, nothing touched |

Without the handler both signal tests fail with "the tree was left
patched". The suite on `LIVEPATCH-DEBUG` was started again on the
tree with the patch taken out: 512 checks, passed (the entry above).

Not covered: `SIGKILL`; a signal while the original sources are
compiled (the tree is back by then, only the timestamps are still to
restore: the same handler, not timed by a test); a tree that another
program patched meanwhile.

### 2026-12-16: first instructions of sixteen bytes, long nops, instructions without operands

TODO.md said of the functions that could not be switched thread by
thread that some "start with a loop, with sixteen bytes to move where
fifteen are taken". Two things kept them out, and neither was the
room of a stub, which holds sixteen bytes of first instructions:

- `livepatch_md_entry()` was shown at most sixteen bytes and refused
  instructions that used all it was shown, to be sure that the
  function goes on behind them. It could not tell the end of a
  function from the end of its own look. It is now given the
  function's size (`x86.entry_len()`: the end of the code).
- The nop that the compiler puts behind the frame to align the head
  of a loop has twelve bytes there: `66 66 66 2e 0f 1f 84 00 00 00 00
  00`. The rule took a nop after two `66` at most and no `2e`.

While at it, the instructions without operands that the remaining
functions start with were looked at one by one. Taken now: `push` of
an immediate, `bswap`, `pause`, `rdtsc`, `rdtscp`, `lfence`, `mfence`,
`sfence` (the same anywhere; they trap only on a processor that does
not have them, where the function itself would). Left out on purpose:
`sti`, `cli`, `pushf`, moves of control and debug registers, `fxsave`,
`wbinvd`.

Functions that can be switched thread by thread, of the patchable
ones (`kernel-info --functions`):

| Kernel | Before | Now |
|---|---|---|
| `LIVEPATCH-MINI` | 16972 of 17159, 98.9% | 17017, 99.2% |
| `LIVEPATCH-DEBUG` | 17282 of 17471, 98.9% | 17324, 99.2% |
| `LIVEPATCH-GENERIC` | 39219 of 39649, 98.9% | 39278, 99.1% |
| `LIVEPATCH-NOP` | 17155 of 17165 | the same: every C function starts with one nop there |

Of the 142 left in `LIVEPATCH-MINI`, 113 have a `call` in their first
five bytes (docs/DESIGN.md 4.9: a stub cannot run one), 20 start with
what was left out on purpose, and 9 with single instructions the rule
does not list (`sbb`, `bt`, `bsr`, a rotation, `cdqe`, a locked `or`
of a byte, a `jmp`).

| Check | Result |
|---|---|
| the kernel's rule against the tool's (`tests/test_kernel_side.py`: the listed cases, 3000 random byte strings, 3000 sequences of instructions with the new forms among them) | the same answers |
| `perthread.vm`: `kpbmod_entry_loop()` (frame, nop of twelve bytes, loop that comes back to byte 16), `kpbmod_entry_time()` (`rdtsc`, `lfence`), `kpbmod_entry_push()` (`push $7`, `pause`, `bswap`; the `pop` in place finds what the stub pushed) | `loop 15 time 6 push 8` through the stubs while a disable waits for a sleeper (20 reads, 7 stubs), `loop 315 time 106 push 108` with the patch |
| the suite on `LIVEPATCH-DEBUG`, 4 CPUs | 512 checks, passed |
| `fuzz.vm` on `LIVEPATCH-DEBUG` | 1500 damaged modules (47, 48, 30, 36 and 84 of each 300 meant to enable; 19, 5, 17, 18 and 2 to be refused): none bad, nothing left allocated |

The fuzz run is also the one that the change of 2026-12-15 to the
link hooks asked for (every loaded module is kept in a list for
`livepatch_func_of()`), which was not run then.

Not tested: `rdtscp`, `mfence` and `sfence` in a stub in the VM (the
host compares the rule for them; whether the VM's processor has
`rdtscp` was not looked at, so the test module does not use it); a
function of the kernel itself that starts with a loop,
switched in the VM (the test module's does); `LIVEPATCH-GENERIC` and
`LIVEPATCH-NOP` were counted, not run (they were in the next entry).

### 2026-12-16: the suites on `LIVEPATCH-NOP` and `LIVEPATCH-GENERIC`; left-over words below the innermost frame

The suites on the two kernels that the entry above only counted, with
its code (`c2ee053`):

| Run | Result |
|---|---|
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs | 501 checks passed; then the first boot of `preload.vm` (the patch for `cc_dctcp.ko` from the loader, without the module) did not reach the login prompt in 20 minutes |
| `--suite` on `LIVEPATCH-NOP`, 2 CPUs | 488 checks passed; then `mce.vm` failed: not one of 500 attempts to disable `mca_quiet` went through |
| `nop.vm` on `LIVEPATCH-NOP` | 113 checks, passed |

**`mce.vm`: a word below the innermost frame.** Every attempt ended
with `EBUSY` and the same line, `thread 100043 (pid 0, mca taskq) is
in mca_quiet.ko (0xffffffff818180ba)`: a return address of the patch's
`mca_scan()` (offset 0xba), on the stack of the taskqueue thread of
`mca(4)`, which had scanned the banks with that code at the script's
`hw.mca.force_scan` before and was asleep in `msleep_spin_sbt()` since.
The thread was not in the code; the test of left-over words (4.12)
did not take the word because it lay below the innermost frame, where
neither of its two ways looks. The suite was run again with the
script held there (the test of the disable passed that time, with
`kern.patch.stale` at 9), and the thread's stack read through QEMU's
gdb server: at the stack pointer that `cpu_switch()` saved, its
return address (`sched_ule_sswitch+0x935`, the program counter saved
with it), then the 256 bytes of registers and variables of
`sched_ule_sswitch()`, then its frame. By the frames of
`taskqueue_run_locked()`, `mca_scan_cpus()` and the kernel's own
`mca_scan()`, the return address of the first call in `mca_scan()`
lies 16 bytes above that stack pointer, among those variables; the
word there read `ffffffff00000000`, the same address with its lower
half written over by a store of 32 bits, which the scheduler makes on
some paths and not on others. Earlier runs of `mce.vm` had passed
(the suite on `LIVEPATCH-DEBUG` twice today, `mce.vm` alone on all
three kernels on 2026-12-15).

The fix is a third way of 4.12 (`kern.patch.unwind=2`): for a thread
that is switched out, the call of the switch is the link below the
innermost frame. Its return address lies at the saved stack pointer
(`livepatch_md_switch_ret()` takes it only where it equals the saved
program counter); when it lies inside a function that makes its frame
before anything else, the saved frame pointer is that function's
frame, and every word between the two is the function's own storage,
whose one call under way is the switch. `test_left_over_return_addresses`
of `tests/test_kernel_side.py` runs `livepatch_stale()` as it is on a
made-up stack on the host: the three ways (7 cases), and 16 that must
refuse (a thread on a CPU, a switch that returns into assembly, a word
with no call before it, the switch's own word, the frame itself, a
saved context between two frames for the first way, the end of the
chain). Taking the new test out of the code fails it, and so does
taking out the check of the call before the return address.

**`preload.vm` on `LIVEPATCH-GENERIC`.** The console stopped after
"Dual Console: Serial Primary, Video Secondary": `init` had started
and run `rc`, and `rcorder` waited for a read of the disk (`biord`,
holding the buffer and the vnode, `show alllocks`; nothing of the
live patch). CPU 0 ran the interrupt thread of the virtio disk
(`irq28: virtio_pci1`) and was found twice, a minute apart, in
`callout_process()` of the timer interrupt with interrupts off; the
other three CPUs were idle in `acpi_cpu_c1()`. No code of the patch
was on those stacks, and the same boot passed in the earlier runs of
the suite on this kernel; the boots of this run were slow from the
start (the second boot of `boot.vm` took four and a half minutes).
`ddb` gave the backtrace of the thread the NMI stopped only, an idle
one: `tools/vmtest/vm.py` now asks for the backtrace of every thread
that is on a CPU and not its idle thread as well.

With both changes (`82eae1a`):

| Run | Result |
|---|---|
| host: `python3 -m unittest discover -s tests`, `-s tests/fuzz` | 360 and 40 tests, OK; CI green |
| `--suite` on `LIVEPATCH-NOP`, 2 CPUs | 512 checks, passed |
| `nop.vm` on `LIVEPATCH-NOP` | 113 checks, passed |
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs | 506 checks passed; then the second boot of `preload.vm` (the patch and `cc_dctcp.ko` both from the loader) did not reach the login prompt in 20 minutes |
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs | 122 checks passed; then `vm.py` read the status of a command in `replace-set.vm` as 12, where the guest had printed 124 |

**The status of a command.** `vm.py` took the status as soon as a
number followed `__KPB_RC=` on the console, and the console had
handed over "12" a moment before the "4". It now takes the status
with the end of its line only (`da0324d`; the guest's console ends a
line with `\r\r\n`, which the first form of the pattern did not
take: `5a82a90`). `tests/test_vmscripts.py` has both cases.

**The second boot of `preload.vm` on `LIVEPATCH-DEBUG`.** The console
stopped after "Mounting local filesystems:.", and the picture was that
of `LIVEPATCH-GENERIC` above: QEMU's gdb server showed one CPU in the
timer interrupt (`lapic_handle_timer()`, `callout_process()`) on top
of an `sh`, the others idle, and nothing of the live patch on any
stack; the registers that `vm.py` asked the monitor for later had a
CPU at the spin lock of the callouts (`kern_timeout.c`). The NMI of
`vm.py` did not bring `ddb` up this time. Both hangs came in a boot
with the patch from the loader, though not in the same one of the two,
and those boots had passed in every earlier run of the suite. Nine
boots of `LIVEPATCH-DEBUG` without a patch (`nextboot -k
kernel.kpatch`, `reboot`) did not hang, and the suites on
`LIVEPATCH-GENERIC` and `LIVEPATCH-DEBUG` passed afterwards, both
boots of `preload.vm` included: what keeps the timer interrupt busy is
not known.

With the status fixed (`5a82a90`):

| Run | Result |
|---|---|
| host: `python3 -m unittest discover -s tests` | 361 tests, OK; CI green |
| nine boots of `LIVEPATCH-DEBUG`, 4 CPUs, no patch | passed, one and a half to two minutes each |
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs | 512 checks, passed |
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs | 326 checks passed; then `perthread.vm` found a switch under way that was a moment from its end |

**`perthread.vm`: a switch put off by a held process lock.** The script
disabled `pt_back`, a set switched thread by thread whose function
nobody was in, and read `kern.patch.pt_back.transition` as soon as the
write had returned: 1, where it expected 0. The console had
"disabling thread by thread, 0 thread(s) to go", then "disabled". With
nobody in the way the switch ends in the write, unless the stop that
moves the threads on the CPUs finds the lock of a process held: that
stop reads no stack (4.3), the write returns with the switch left to
its thread, and the thread's next scan, 200 ms later in this script,
ends it. So the script was wrong, not the kernel: it now waits for the
end, as it does after the other switches, here and in the check before
it that nobody in the function makes a switch end at once; that one
now counts only messages that name threads in the way (`6525185`;
docs/DESIGN.md 4.9 says it).

| Run | Result |
|---|---|
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs, with the script waiting (`6525185`) | 512 checks, passed |
| `--suite` on `LIVEPATCH-NOP`, 2 CPUs, the same | 512 checks, passed |

Not tested: the third way of 4.12 in the VM on purpose. Whether a
word is left there depends on the scheduler's paths, and no script can
make it so on every kernel; the run that met it is the one on
`LIVEPATCH-NOP` above. A thread on a CPU, whose innermost frames are
those of the rendezvous, is left as it was. What held the timer
interrupt in the two boots that hung (TODO.md).

### 2026-12-16: the start of a switch thread by thread without a stop

`kernel/` (branch `int3-writes`, `e4d314f`): the start of a switch
thread by thread that reads no stack (every disable, every enable on
`LIVEPATCH-NOP`) no longer stops the CPUs. The claims are published
first, the threads are marked one by one, and the jumps are written
while the other CPUs run, as Linux's `text_poke_bp()` writes: a
breakpoint, the rest of the jump, its first byte, a round of
interrupts after each step (docs/DESIGN.md 4.4, 4.9).

| Run | Result |
|---|---|
| `nop.vm` on `LIVEPATCH-NOP`, 2 CPUs (`e4d314f`) | 116 checks, passed: `host_pt` enabled and disabled with one write each without a stop (`kern.patch.pokes`), and the stacks of 4 of 82 threads read in the stops of the moves; with `kern.patch.transition_poke=0`, no such write; `nano_pt` enabled over a sleeper with no stop at all (`stops=0 read=0 pokes=1`), and no stop in two seconds of its scans |
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs | 243 checks passed; then `busy.vm` failed (below) |
| the same with that fixed (`6f06a96`) | 375 checks passed; then `perthread.vm` stopped in `ddb` (below) |

**A held lock in the message of `busy.vm`.** The script expects the
message that names the thread in the code; it got `hold_all:
process 1408 (getty) kept the process lock`. The last of the
attempts of a stop had met the lock of a process, held for a moment,
and the message named what the last attempt met. It now names the
thread in the code when the last attempt failed so and an earlier one
found that thread (`6f06a96`): the thread is what keeps the switch
from being made, a held lock is a moment.

**A breakpoint that no table knew.** In the 60 enables and disables of
`host_pt` under four loops that read `kern.hostname`, after 46
disables, a CPU stopped in `ddb` at `sysctl_hostname+0x1`, the byte
after the breakpoint of its entry, which `livepatch_md_bpt()` had not
taken. `ddb` had stopped the other CPUs, which it cannot do while the
write holds their NMIs (it would have printed "timeout stopping
cpus"): so the write was over, and the table of its breakpoints was
gone. The likely cause is QEMU's TCG: it translates the text into
code of its own, and a translation of the entry that it begins before
the byte is written may be finished after the write and kept (in
QEMU 8.2, `accel/tcg`, a page is watched for writes from the moment
the first translation of it is linked, which is after its text was
read; a write to a page that is not watched finds nothing to throw
away). A diagnostic kernel that kept the table after
the write and counted such breakpoints saw none in 400 disables
(the same 4 loops; `kern.patch.pokes` 400, `poke_traps` 19), so the
race is rare. The fix (`8adcbfe`) writes the first byte of every
entry a second time after the round that follows the first write, the
same byte: on hardware that changes nothing; in QEMU the round has
waited for such a translation to be finished, and the write to its
page throws it away. `test_jumps_written_a_breakpoint_first` of
`tests/test_kernel_side.py` counts the writes (15 for 3 entries, 6 of
them a byte that is there already).

**The console of a boot that stood still.** In the first run of the
suite the console of the first boot of the new kernel stopped after
"Timecounters tick every 1.000 msec" for nine minutes, and went on as
soon as the QEMU monitor was asked for the registers (`info registers
-a` over QMP): the guest had been idle and had even run programs in
the meantime; what stood still was the output of QEMU's serial port.

With the fix:

| Run | Result |
|---|---|
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs | 513 checks, passed; `kern.patch.pokes` 111 and `poke_traps` 121 at the end of `stress.vm` |
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs | 410 checks passed; then `perthread.vm` read 14 claims where it expects 7 (below) |

**The claims after the write.** During a disable of `pt_forms` that
waited for a sleeper, `kern.text_claims` read 14. The claims had been
worked out before the jumps were written, when the entries still held
the jumps to the replacements, and with those of the switch the list
had each entry twice; a stop works the list out again from the text,
and on the other two kernels a scan had stopped the CPUs before the
script read it. They are now worked out once more after the write, as
the end of a stop would (`13ec77f`).

With both fixes:

| Run | Result |
|---|---|
| host: `python3 -m unittest discover -s tests`, `-s tests/fuzz` | 362 tests and the fuzz tests, OK |
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs | 291 checks passed; then `stale.vm` failed (below) |
| `--suite` on `LIVEPATCH-NOP`, 2 CPUs | 513 checks, passed; `kern.patch.pokes` 220 and `poke_traps` 128 at the end of `stress.vm` |
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs, again | 513 checks, passed; `pokes` 111, `poke_traps` 157 |
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs | 513 checks, passed; `pokes` 111, `poke_traps` 161 |

**`stale.vm` on `LIVEPATCH-GENERIC`.** With `kern.patch.unwind=1` the
enable of `priv_note` must be refused: the sleeper of the test module
keeps a return address into `priv_check_cred()` in its buffer, next to
words that look like a context an interrupt saved, and the first way
of 4.12 does not take such a word. It went through at the first
attempt. Nothing of that path changed on this branch (an enable of a
set switched with all threads at once, in a stop), the same script
passed in the run before and in the one after, and on the other two
kernels. A word the sleeper left over can be written over before it
sleeps, by an interrupt that comes after the call that left it has
returned and before the function that sleeps has made its frame over
it: then there is nothing to refuse. That this is what
happened is not shown; the run kept no more than the console.

### 2026-12-19: the table of the shadow variables gets smaller again

`kernel/` (branch `todo-next`, `2ea4fb9`): the hash table of the
shadow variables grew with them (2026-12-15) and stayed as it was when
they went, with every table it had outgrown: up to 2^20 chains, 8 MB,
and a third of that again, for a patch that had once had many
variables. Now a table with four, sixteen or more times fewer chains
is made below one variable in 32 chains, never fewer than 1024:
`free_all` makes it and fills it before it returns,
`livepatch_shadow_free()` and `alloc` begin it when they find the
table too big. Between growing (at two variables a chain) and
shrinking the number of variables changes sixteen times or more.

The tables that are done with are freed. That is what kept them: a
free reads the pointer to the table and the head of a chain without
a lock, and may read the head of a table that is no longer the one a
free reads. The free now does both reads in a critical section
(`critical_enter()`, a counter of the thread: no atomic instruction on
that path), and a call that may sleep (`alloc` with `M_WAITOK`,
`free_all`, `follow`, `unfollow`, the unload of a patch module) frees
the listed tables after `cpus_fence_seq_cst()`, an interrupt on every
CPU that makes such a section seen there, and
`quiesce_all_critical()`, which waits until each CPU has been seen
outside one. Lock profiling (`subr_lock.c`) frees its records that
way. `free_all`, which lets the mutex go between pieces of its walk,
tells a new table by a count of the tables begun, not by the pointer
to the one it walks, which may be freed and its memory handed out
again. The upstream branch has no shadow variables; Linux keeps its
own in a fixed table.

On the host (`test_shadow_table_grows`, the kernel's code over
stand-ins; a free on "another CPU" is stopped between its two reads,
around every call that makes a variable and around `free_all`, and a
table that is freed loses its heads, so that a read of it afterwards
misses):

| Variables | Chains at most | After `free_all` of most | At the end | Tables allocated at the end |
|---|---|---|---|---|
| 1500 | 1024 | 1024 (5 left) | 1024 | 0 |
| 100000, with and without waiting | 65536 | 4096 (334 left) | 1024 | 1 |
| 100000, no memory for a table without waiting | 1024 | 1024 | 1024 | 0 |
| 700000 | 1048576 | 65536 (2334 left) | 1024 | 1 |
| 32769, then on while the fourth table is being filled | 65536 | 1024 (110 left) | 1024 | 1 |

In every run each stopped free went on to the mutex, none read a table
that was freed, and no table was left on the list. With the tables
freed before the fence and the wait instead of after, 3, 1 and 5 of
the stopped frees read a freed table in the runs of 100000 (waiting,
not waiting) and 700000, and one in a walk of `free_all`.

What a free with nothing to find costs, with the 334 variables left:
8125 of 100000 frees took the mutex on 4096 chains (494 on 65536
before; 32671 on 1024). That is the price of a table of 32 KB instead
of 512 KB; a table that was made smaller has no more than one
variable in 8 chains.

In the VM:

| Run | Result |
|---|---|
| `follow.vm` on `LIVEPATCH-DEBUG`, 4 CPUs | 38 checks, passed: the three writers of 40000 variables each saw 65536 chains when each had all of its variables (`debug.kpbfollow.many_chains`, new); with fewer than 30 variables left afterwards the table had 1024 chains, and `vmstat -m` showed one allocation of `livepatch_shtab` (three before: the outgrown tables; the first is not allocated) |
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs | 513 checks, passed, `preload.vm` with them |
| `--suite` on `LIVEPATCH-GENERIC`, 4 CPUs | 513 checks, passed |

Not tested: a smaller table begun by `livepatch_shadow_free()` or
`alloc` in the VM (`follow.vm` frees its many variables with their
objects and with `free_all`, which makes the table); the tables freed
at the unload of a patch module; whether a free was in its critical
section on another CPU while a table was freed (the writers free
objects while the others make variables, but nothing counts it).

### 2026-12-19: fuzz targets for C code of `kernel/`; a frame pointer of -8

Two fuzz targets run code of `kernel/` on the host, compiled with
AddressSanitizer and UndefinedBehaviorSanitizer (gcc here: clang 18 of
the cloud host has no sanitizer runtime), on random input against a
model that the harness keeps on its own:

- `tests/fuzz/test_fuzz_shadow.py`: the shadow variables of
  `kern_livepatch.c` with smaller tables (16 to 1024 chains), under
  random operations: variables made with and without waiting, looked
  up, freed, objects freed, ids followed with destructors, `free_all`,
  bursts, allocations that fail without waiting; and, at an unlock now
  and then and around every store that publishes a table or a moved
  chain, what another CPU does: another operation, or a free stopped
  between its two reads. After every operation the table, the done
  list and every variable are checked against the model. Nothing was
  found in the code. Four copies with a known mistake (a table freed
  before the fence and the wait; a chain's mark stored after its
  variables were moved; a new variable put into the new table while
  its old chain is not moved; the walk of `free_all` without its count
  of tables) each fail within 94 runs (a run makes 200 to 3200
  operations).
- `tests/fuzz/test_fuzz_stale.py`: `livepatch_stale()` with
  `livepatch_md_frame_up()` and `livepatch_md_trappc()` on random
  stacks of made-up code: chains of frames that loop, leave the stack
  or end in any value, return addresses, contexts saved by interrupts,
  noise. Each stack is a block of its own, so a read outside it stops
  the run, and the answer must be the one the three arguments of
  DESIGN.md 4.12 give.

The second one failed at once, on every seed: `livepatch_md_frame_up()`
tested the end of a frame as `up + 2 * sizeof(uintptr_t) > top`, and for
a saved frame pointer of -8 or -16 the sum wraps to 8 or 0, so the
test passed and the next line read the word at `up + 8`: address 0.
Such a frame pointer is not only made up. The entry of a system call
or a trap from user mode (`fast_syscall`, `alltraps` in `exception.S`)
saves the program's `%rbp` in the trap frame and leaves it in the
register, so the first C function, `amd64_syscall()` or `trap_check()`,
pushes the program's value as the link of its frame, and the chain of
every thread that came from user mode ends in a value the program
chose. The trap frame above that frame holds the program's other
registers, so the program can also put there a word that reads as a
return address into the code a switch changes. A program that did
both before a system call that sleeps could have the scan read
address 0 when a set was enabled: an unprivileged way to panic the
kernel during a switch.

`stale.vm` now has such a sleeper: with `debug.kpbmod.stale_mode=8`
the test module calls the function that sleeps from a frame of its own
(`kpbmod_stale_badfp()`, in assembly) with `%rbp` set to -8 and the
return address of the patched function's last call pushed above it.
On the code before the fix (`LIVEPATCH-DEBUG`, 4 CPUs) the enable
panicked the kernel: `Fatal trap 12: page fault while in kernel mode`,
`fault virtual address = 0x0`, `rcx: fffffffffffffff8`, in the thread
of `sysctl`. The test now compares without a sum (`up >= top ||
top - up < 2 * sizeof(uintptr_t)`): the chain ends there, nothing
outside the stack is read, and the word above the end of the chain
counts as a thread inside, as every doubt does.

On the host with the fix: 3000 runs of 2000 stacks pass (33 s); in
6000000 stacks the first argument decided 20274 words, the second
279007, the third 260178. Five copies with a known mistake (the return
address of a frame taken for one left over; no search for a saved
context between two frames; the second argument with
`kern.patch.unwind=1`; a read of the word past the end of the stack;
the sum that wraps) each fail within 4 runs.

In the VM:

| Run | Result |
|---|---|
| `stale.vm` on `LIVEPATCH-DEBUG`, 4 CPUs, before the fix | panic at the first enable over the new sleeper (`stale.vm:211`): `Fatal trap 12`, fault virtual address 0x0, `rcx: fffffffffffffff8`, thread `sysctl` |
| `stale.vm` on `LIVEPATCH-DEBUG`, 4 CPUs | passed: over the new sleeper the enable is refused as busy with `unwind` 2 and 1 (`thread ... is in kpbmod_stale_work`), and goes on and off once the sleeper is gone |
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs | 518 checks (five new), passed, `preload.vm` with them |

Not tested: the suites on `LIVEPATCH-GENERIC` and `LIVEPATCH-NOP` with
the fix; a program that sets its registers so (the sleeper of the test
module makes the frame in the kernel). The shadow target found nothing
that the VM could confirm or refute.

The upstream branch walks the frame pointers with `stack_save_td()`,
whose test of a frame against the stack (`kstack_contains()` of
`amd64/include/stack.h`) takes that wrap into account
(`va + len >= va`).

### 2026-12-20: the boots that hung were QEMU's: translations left on a page that became a kernel stack

The two boots of `preload.vm` that hung on 2026-12-16 (above) came
back in a loop of the same boots: 32 boots of `LIVEPATCH-DEBUG`,
4 CPUs, in one run, taking turns with the patch for `cc_dctcp.ko`
from the loader alone, nothing, the patch and `cc_dctcp.ko`, nothing.
Eight passed (68 to 176 seconds from `reboot` to the prompt); the
ninth, the patch alone, stopped after
"/dev/gpt/efiboot0: FILESYSTEM CLEAN; SKIPPING CHECKS", a line before
where the boot of `LIVEPATCH-DEBUG` had stopped then. This time the
guest was kept past the time limit of `vm.py` and read from outside:
its memory and registers over QMP, its CPUs through QEMU's gdb server,
and QEMU itself with gdb.

**The guest.** One CPU ran `sh` (pid 92, of `rc`), the other three
were idle in `acpi_cpu_c1()`. The counters of `intrcnt` gave that CPU
0.8 timer interrupts a second, the idle ones 5 to 10; `ticks` went on
at `hz`, and the counter of the virtio disk (`irq28: virtio_pci1`)
stood still at 538. The gdb server found the busy CPU in the timer
interrupt in each of three samples (`hpet_get_timecount()`,
`callout_process()`, `handleevents()`), with nothing of the live patch
on any stack: one timer interrupt took more than a second, and the
next was due when it ended, so the `sh` under it never went on. Later the busy CPU was
another one: the `sh` had moved, and the interrupts with it.

**QEMU.** The host thread of that virtual CPU took a whole host CPU,
and gdb on the QEMU process found it in `tb_invalidate_phys_range_fast()`
in each of five samples: the check that QEMU (TCG) makes when the
guest writes to a page it holds translated code for. A breakpoint
there gave the addresses written: words from 0x1863c60 to 0x1863d50 of
the guest's physical memory, in the top page of the kernel stack of
that `sh` (0x1863000 to 0x1866fff). An interrupt runs on the stack of
the thread it interrupts. Below what the stack had used (offsets 0 to
0xaff), the page held the code of `/lib/libc.so.7`: 2768 of those 2816
bytes are those of a block of that file on `vm.raw`, and `grep` in the
guest finds a piece of them in no other file. The boots before had
left it there: a reboot in QEMU clears neither the guest's memory nor
the code QEMU has translated, which it keeps by physical address and
which stays valid while its bytes do not change.

**The test.** Writing that page with its own bytes through the gdb
server, which changes nothing the guest can see, made QEMU drop 14366
translations ("TB invalidate count" of the monitor's `info jit`), and
the guest went on at once: the disk's interrupts came again (538 to
724 within a minute), and `rc` went on to `ifconfig`. A program that
maps the library at an address of its own gets translations of its
own (the reason `VM.settle()` gives too), and every write to the page
was checked against all of them. The run then ended as a hang anyway:
`vm.py` had been stopped to keep the guest, and the guest waited for
its console.

**Why only boots with a patch from the loader.** Nothing of the patch
is on that page. The files of the loader end below 0x1400000 (the
kernel to 0x13bb090, `dctcp_shift.ko` at 0x13bc000, 0x25b0 bytes, the
entropy, the host id, the boot timestamps, the metadata at
0x13f2000); the page is memory the kernel took later. But a file from
the loader moves everything the kernel allocates first by its pages:
a boot whose files differ from those of the boot before lays its
first stacks where the boot before had other things, the code of a
library among them, and a boot like the one before puts the same
things where they were. The nine boots without a patch of 2026-12-16
were all alike; in the loop every boot differed from the one before.
That is the reading the two hangs of 2026-12-16 fit as well (on
`LIVEPATCH-GENERIC` the thread on the busy CPU was the interrupt
thread of the disk, for which `rcorder` waited), not something tested
apart.

**In `vm.py`.** Every `@reboot` now boots in a new QEMU: QEMU runs
with `-no-reboot`, the reboot of the guest ends it, and the next one
starts with empty memory and no translations (`VM.reboot()`). A
reboot that no `@reboot` asked for now ends the run ("QEMU exited"),
and `--no-reboot` is gone.

| Run | Result |
|---|---|
| 32 boots of `LIVEPATCH-DEBUG`, 4 CPUs, one QEMU | 8 passed, 68 to 176 seconds each; the ninth (the patch alone) hung, as above |
| the same 32 boots, a new QEMU for every boot (`vm.py` now) | 32 passed, 66 to 74 seconds each |
| `preload.vm` on `LIVEPATCH-DEBUG`, 4 CPUs, `vm.py` now | passed: its two boots and that of `boot.vm`, each in a new QEMU |
| host: `python3 -m unittest discover -s tests`, `-s tests/fuzz` | 368 and 44 tests, OK |

The boots in a new QEMU were also quicker and more even, which fits
translations of earlier boots that lie under the data of a later one
(the boots of the run on `LIVEPATCH-GENERIC` that hung on 2026-12-16
were slow from the start).

Nothing of `kernel/` changed, and nothing was sent to QEMU's project.

### 2026-12-20: the list of published patches, signed

`kpatch-build index --sign-key KEY` has openssl(1) sign the list
(`openssl dgst -sha256 -sign`, `INDEX.json.sig`), and `--pubkey KEY`
reads a list only when that is a signature of its bytes by the
publisher's key (docs/PUBLISHING.md 4, 5). The tool does no
cryptography of its own; whether the base system's openssl takes what
it makes, and the other way round, was tried in the VM (the stock
kernel of the image, FreeBSD 15.2-STABLE, OpenSSL 3.5.9; the host has
OpenSSL 3.0.13):

| Check | Result |
|---|---|
| a list signed on the host with a P-256 key, checked in the guest by `openssl dgst -sha256 -verify` (the file, and the same bytes on standard input) | `Verified OK` |
| the same list with one set's name changed, in the guest | `Verification failure`, status 1 |
| the list signed in the guest with an RSA and a P-256 key, checked on the host by `index --pubkey ... --signature ...` | both read |
| the guest's RSA signature with the P-256 public key, on the host | refused, status 1 (openssl: `Error verifying data`) |
| host: `python3 -m unittest discover -s tests`, `-s tests/fuzz` | 370 and 44 tests, OK |

The guest has no Python (as for the port, 2026-12-09), so the tool
itself was not run there; what it gives openssl is the command of
the first check, with the list on standard input.

### 2026-12-20: shadow variables of an object inside other memory

`kernel/` (branch `todo-next`, `92853cf`): a variable went with its
object only when the object was the address that is freed. A member
of a structure is freed with the structure, and an item of a per-CPU
zone is known to its users by an offset, while the zone frees its
base: neither was followed. `livepatch_shadow_within(obj, id, base,
mflags)` names the memory that `obj` lies inside of: the variable
stays where every lookup finds it and gets a link, a record with no
data in the hash chain of `base`, which is what a free reads; the two
leave the table together, with `obj`'s own free, with `base`'s, or by
`livepatch_shadow_free()`. A second call moves the link, one with
`obj` as `base` takes it back. The upstream branch has no shadow
variables; Linux's `klp_shadow_*()` have no such call (its variables
are not freed with their objects at all).

The fuzz target of the table (`tests/fuzz/test_fuzz_shadow.py`) now
puts variables inside other objects, moves them and takes them back,
also from another CPU in the middle of an operation. Its model had to
learn one thing on the way: another CPU that frees memory with a link
in it takes a variable of some other object along, so it leaves alone
the objects that the variables of the operation's object are inside
of (with only two or three objects in a run, it then sometimes leaves
everything alone). Nothing was found in the code; the table's size
counts the links with the variables, which the model had first left
out. Three more copies with a known mistake are found (a link left in
its chain when its variable goes, a walk that goes on from the
partner that went with the variable it took, a link taken for a
variable of the memory it is in), each within 4 runs at seeds 1 to
3 (the four of before within 64).

| Run | Result |
|---|---|
| fuzz, 300 seeds (default) | 507881 operations, 82434 of another CPU; 3892 variables put inside another object, 520 of them freed with it |
| fuzz, 3000 seeds (`KPB_FUZZ_SEED=7`) | passed |
| host: `python3 -m unittest discover -s tests`, `-s tests/fuzz` | 372 and 44 tests, OK |
| `follow.vm` on `LIVEPATCH-DEBUG`, 4 CPUs | passed: 25 members of a structure from `malloc(9)`, each put inside another allocation first, then inside the structure: the other allocation went without the variable, the structure with it; a start of the structure without a variable gave `ENOENT`; one taken back stayed when its structure went; one freed with `livepatch_shadow_free()` took its link along; 25 items of a per-CPU zone went with their base in `uma_zfree_pcpu()`; 150 variables freed with their memory, none wrong, `kern.patch.shadow_within` 0 at the end |
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs | 518 checks, passed, `preload.vm` with them |

Not tested: a link moved or freed while a table was being filled in
the VM (the fuzz target does it); a variable inside memory that
another CPU frees at the same moment (the writers of `follow.vm`
use objects of their own).

### 2026-12-20: patches built where FreeBSD's `tar` unpacked a snapshot; the suite on `LIVEPATCH-META`

The snapshot of a real build directory (2026-12-15) had been unpacked
right by the `tar` of FreeBSD 15.2 in the guest, but a build had run
only in the build directory itself with everything else moved away:
the `tar` of the cloud host made no links out of the directory. The
host now has `bsdtar` (libarchive 3.7.2, Ubuntu's `libarchive-tools`),
the program that FreeBSD's `tar` is (libarchive 3.8.11 in the guest).
On `LIVEPATCH-META` (`LIVEPATCH-MINI` in meta mode without filemon,
the tree with `kernel/` at `92853cf`, build-id `89dace52…`):

| Step | Result |
|---|---|
| `run-cycle.sh --overlay -k LIVEPATCH-META --suite` | 518 checks, passed, `preload.vm` with them; 29 patch modules, those of the kernel and its modules built from the meta files |
| `snapshot` | 2797 files, 87.4 MB (168.4 MB left out), 2258 sources listed; `.tar.xz` 19 MB, 48 seconds, 139 MB of memory |
| the build directory moved away, the archive unpacked in its place by the host's `bsdtar` | 2766 files, 32 links (`machine` and the others into the source tree) |
| the same archive unpacked by `tar` in the guest | every file with the SHA-256, the mode and the time of the host's, the same 32 links with the same targets |
| `run-cycle.sh --no-kernel --no-vm` there: the 29 modules again | "build directory from a snapshot of revision 16c6a7d5…+: 2258 source file(s) are as the build read them"; all 29 byte for byte the ones of the whole directory |

**Found: a test that wanted one kept-out place where the kernel had
two.** The suite had last run on `LIVEPATCH-META` before `dtrace.vm`
counted the writes sdt is kept from (`kern.text_deferred`). On this
kernel, without `INVARIANTS`, clang inlines `cache_purge()` into
`cache_vop_rename()` and `cache_vop_rmdir()`, so `cache-purge.patch`
changes all three (four probe sites of the new code instead of one),
and `cache_vop_rmdir()` starts with the inlined site of
`vfs:namecache:purge:done`: two places kept out, where the script
wanted one. The kernel was right; the script now wants at least one
(none on `LIVEPATCH-NOP`) and prints the count. `LIVEPATCH-DEBUG`
and `-GENERIC` have `INVARIANTS`, whose assertions keep
`cache_purge()` out of line; `LIVEPATCH-NOP` has none, but there the
inlined site comes after the five bytes of nop, which the jump
replaces alone.

Not tested: a snapshot of a kernel built with filemon(4) or in a
`make release`, a kernel the size of `GENERIC` in meta mode, and a
source tree checked out again at the revision of the manifest.

### 2026-12-20: fbt makes the probes it left out; a sleeper made again

fbt makes its probes for a file once, when the file is loaded (or fbt
is), and loaded while a function was patched it had none for that
function until it was loaded again (2026-12-10). `subr_textown.c` now
notes the functions it leaves out (`text_claimed_func()`,
`kern.text_left`), and `kernel/apply.sh` gives fbt the blanket provider
operation that DTrace calls whenever it wants probes (`dtps_provide`,
which fbt leaves empty): it makes the probes of the noted functions
whose entries are no longer claimed (`text_provide_left()`). The notes
of a module go at `kld_unload_try`, before DTrace takes the module's
probes away, and all of them when fbt is unloaded. One sx lock keeps
the notes and fbt's walk of a file apart; it is taken after DTrace's
and the linker's locks. kinst makes its probes when they are asked for
and had them already. Kernel `LIVEPATCH-DEBUG`, 4 CPUs, the tree of the
entry before with this `kernel/` applied over the earlier one.

| Run | Result |
|---|---|
| host: `python3 -m unittest discover -s tests` (`ApplyTest` on a made-up tree, stock and changed by the earlier `apply.sh`; the notes in the host harness of `subr_textown.c`), `-s tests/fuzz` | 372 tests and 44 fuzz tests, OK |
| `dtrace.vm` | 69 checks |
| `--suite`, twice | stopped in `stale.vm` after 270 and 273 checks (below) |
| `stale.vm` alone, three times | 36 checks each |
| `stale.vm` alone, with the sleeper made again where an interrupt wrote | 37 checks; `debug.kpbmod.stale_again` 1 |
| `--suite`, with that | 532 checks, passed, `preload.vm` with them; `debug.kpbmod.stale_again` 0 |

What `dtrace.vm` saw:

| Step | Result |
|---|---|
| fbt loaded again while `sysctl_hostname()` is patched | `kern.text_left` 1, `dtrace -l` lists no probe for it |
| fbt unloaded; loaded again | `kern.text_left` 0; 1 |
| the patch disabled, then `dtrace -l -n fbt::sysctl_hostname:entry` | the probe is listed, `kern.text_left` 0; enabled, it fires |
| `kinst::sysctl_hostname:` (all its instructions) | fires; at offset 0 alone it did not, because fbt, loaded after kinst, takes the breakpoint at the entry for its own probe there |
| `cc_dctcp.ko` loaded while a patch for one of its functions is enabled | `kern.text_left` 1, no probe for the function |
| `cc_dctcp.ko` unloaded | `kern.text_left` 0 |
| the patch gone, `cc_dctcp.ko` loaded again | its entry and return probes |

The only lock order report on the console, once a boot, is the stock
pair of vtnet(4) and the sysctl lock.

**`stale.vm` in the suite.** Two runs of the suite in a row stopped
there, the first because the set went on with `kern.patch.unwind=0`
(no word of the sleeper was left to keep it out), the second because
it was refused with `unwind=1`, the sleeper named. Nothing of that path
had changed; the script alone passed three times after. Both fit what
the entry of 2026-12-19 supposed: an interrupt that comes after the
test module has cleared the stack and before the sleeper sleeps writes
its frame where the sleeper's buffer will lie, over the word (it is
gone) or below it (the words of a saved context lie next to it, which
the first way of 4.12 does not get past). The sleeper now looks at its
buffer before it sleeps: the leaf's return address in its place, and
nothing below the leaf's frame but what the module wrote itself
(`kpbmod_stale_intact()`); if not, it is made again from the clearing
on (`debug.kpbmod.stale_again`, at most 100 times). In the next run of
the script alone it was made again once. Not for a sleeper in a
function of the kernel (`stale_mode` 4), whose deeper calls write
there anyway, nor under the frame pointer of -8, which keeps its word
itself.

Not tested: an unload that is refused after `kld_unload_try` (its
file keeps no notes: fbt has those probes again when it is loaded
again), `LIVEPATCH-NOP` and `LIVEPATCH-GENERIC` with these changes, and
a function noted while a set is switched thread by thread.

### 2026-12-20: shadow variables of memory that `kmem_free(9)` gives back

A followed variable (2026-12-15) went with memory that `free(9)`,
`zfree(9)`, `uma_zfree(9)` or `uma_zfree_smr(9)` gives back. Memory of
`kmem_malloc(9)` and `kmem_alloc_contig(9)` goes by `kmem_free(9)`,
which reported nothing. `kernel/patches/vm_kern.c.diff` has it report
the address it is given, before it unmaps the memory, and `apply.sh`
applies it with the other two. An allocation of `malloc(9)` larger
than its zones is now reported twice, by `free()` and by
`kmem_free()`, which gives its pages back; so are the slabs of uma(9)
zones whose items `uma_zfree()` reported. The second report finds
nothing: one more read of a hash chain while an id is followed, none
otherwise. Kernel `LIVEPATCH-DEBUG`, 4 CPUs.

| Run | Result |
|---|---|
| host: `python3 -m unittest discover -s tests` (`ApplyTest`: the diff applied to a made-up tree), `-s tests/fuzz` | 372 tests and 44 fuzz tests, OK |
| `follow.vm` | 38 checks: `debug.kpbfollow.objects=25` frees 200 variables with their memory (25 of each of eight ways), none wrong; 25 pages of `kmem_malloc()` given back by `kmem_free()`, 25 allocations of 256 KiB by `malloc()`, each variable's destructor called once |
| `--suite` | 532 checks, passed, `preload.vm` with them |

Not tested: `kmem_alloc_contig(9)` (the same `kmem_free()`), and memory
that goes back another way, which is not seen (TODO.md).

### 2026-12-20: SDT probes in the new code on the upstream kernel sides

The tool carries the probe sites of the functions a patch changes
(records of `set_sdt_tracepoint_set`) for every kernel side, and sdt
reads the set of any module it loads; until now that was tested on
`kernel/` only (2026-12-10). `tests/realkernel/sdt-upstream.vm` loads
the patch of `priv-check.patch` on the upstream sides and counts the
probes of `priv_check_cred()` with dtrace(1). `KPATCH-DEBUG` builds
DTrace and sdt as modules for it (`MODULES_OVERRIDE`); it built none
before. The build said "4 DTrace SDT probe site(s) of the new code go
into the patch" on both trees.

The probes of `priv_check_cred()` are those of
`priv_check_cred_post()`, a static function that clang inlines there
and into `priv_check_cred_vfs_lookup_slow()` and
`priv_check_cred_vfs_generation_slow()`, which the patch does not
change and which check a privilege at every lookup of a user that is
not root. A first version of the script counted those too (18 firings
with the probe enabled before the patch). The script counts the check
of a write of `kern.hostname` only: the sysctl is `CTLFLAG_PRISON`, and
`sysctl_root()` asks `priv_check()` for `PRIV_SYSCTL_WRITEJAIL` (242),
not `PRIV_SYSCTL_WRITE` (241), which counted nothing.

| Tree (`-k KPATCH-DEBUG`, 4 CPUs) | No patch | Patch, then `priv-err` on | Patch, then `priv-ok` on | `priv-err` on, then the patch | Patch gone, probe still on |
|---|---|---|---|---|---|
| `gsoc-livepatch` (4754573dd, B10 workaround; build-id 8877201d...) | 1 | 1 | 1 | 0 | 1 |
| `kpatch-backup` (ff759c760, the code of D59491; build-id 4302a43b...) | 1 | 1 | 1 | 0 | 1 |

Each run: 17 checks, passed; `kern.patch.trampolines` named
`priv_check_cred` while the patch was enabled. On both sides a probe
enabled after the patch module was loaded has its sites in the new code
written with the others and fires there. One enabled before does not
fire in the new code: sdt writes the sites of a file that comes while
its probe is enabled already into the probe's list only, and nothing
writes them until the probe is enabled again (`kernel/` does at the end
of its stop, `livepatch_sites()`). Neither side keeps fbt or kinst out
of the bytes its jump writes (finding A3); the script enables no probe
at the entry of `priv_check_cred()`.

Not tested: a probe of a module, or a static one, in new code (the
tool leaves those sites out and says so), and a patch built with
`--buildpatch`.

### 2026-12-20: the compiler compared string for string

`build` compared the compiler of the commands with the one
`kernel.full` names by its version only (clang 18.1.3). It now also
compiles an empty object with it and wants each string of that
object's `.comment` among the kernel's, as Linux's `kpatch-build`
does: another build of the same version, another vendor's, is refused.
On the way: the kernel's commands give the target as two arguments
(`-target x86_64-unknown-freebsd16.0`), and the part of the command
that asked the compiler for its version kept `-target` without its
value, so that clang was asked with the target `--sysroot=...`
(`Target: unknown-unknown-sysroot=...`); `--version` does not care,
an object would have been made for that target.

| Run | Result |
|---|---|
| host: `python3 -m unittest discover -s tests` (`test_compiler_identity`: compilers that say the kernel's version and write the kernel's string, another string, none, or make no object), `-s tests/fuzz` | 373 tests and 44 fuzz tests, OK |
| the command of `kern_priv.o` from the meta file of `LIVEPATCH-META` | `Ubuntu clang version 18.1.3 (1ubuntu1)`, the kernel's string; the target kept |
| `sdt-upstream.vm` on `gsoc-livepatch`, `-k KPATCH-DEBUG` | the patch built with the check, 17 checks, passed |

Not tried: a kernel built by FreeBSD's own clang, and a toolchain made
again by `make kernel-toolchain` for a published kernel (TODO.md).

### 2026-12-20: shadow variables that go with pages

A followed variable went with memory that `free(9)`, `zfree(9)`,
`uma_zfree(9)`, `uma_zfree_smr(9)` or `kmem_free(9)` gives back; a page
of `vm_page_alloc(9)` and the like was not seen. Now
`vm_page_free_prep()`, which every page goes through on its way back
to the free pages, reports the page by its `struct vm_page`
(`kernel/patches/vm_page.c.diff`, `LIVEPATCH_PAGE_FREED()`; not a
fictitious page). The VM's locks may be held there: `kmem_free()`
frees the pages of `kmem_malloc(9)` with the lock of `kernel_object`,
and `free(9)` of a record larger than the zones of `malloc(9)` gives
its pages back with that lock, which does not recurse. A first version
gave such a record back later only when the thread held that lock;
the order of that lock with the others a freer may hold (a pmap's, an
object's) is not this code's to know, so every record of a variable
that goes with a page now waits for a call that may sleep
(`kern.patch.shadow_late`). The destructor runs where the page is
freed. Kernel `LIVEPATCH-DEBUG`, 4 CPUs.

| Run | Result |
|---|---|
| host: `python3 -m unittest discover -s tests` (the table's host test reports every other object as a page; `ApplyTest`: the diff applied to a made-up tree), `-s tests/fuzz` (one free in ten as a page, half of those with the lock of `kernel_object` held, where no record may be given back; `KPB_FUZZ_N=3000 KPB_FUZZ_SEED=7` too) | 373 tests and 44 fuzz tests, OK |
| `follow.vm` alone | 39 checks: `debug.kpbfollow.objects=25` frees 250 variables with their memory (25 of each of ten ways), none wrong; 25 pages of `vm_page_alloc_noobj(9)` and 25 pages of `kmem_malloc()` by their `struct vm_page`, the latter with variables of 256 KiB, whose 25 destructors ran with the lock of `kernel_object` held; no record waits at the end |
| `--suite` | 533 checks, passed, `preload.vm` with them |

Not tested with a variable: the other ways pages go (the pages of an
object that is destroyed, those the page daemon frees), which take the
same `vm_page_free_prep()`; while `follow.vm` follows its ids they
pass the hook and find nothing.

### 2026-12-20: a snapshot of a kernel built without meta mode

`snapshot` refused a build directory without meta files: nothing but
the meta files told a later build the commands and the objects a
patch goes into once the objects are gone. Now the `.depend` files,
which the compiler writes next to every object of the kernel and its
modules in any mode, name the sources and headers each object read,
and `make -V .MAKE.MAKEFILES` (in the build directory, and in the
source directory of each module with the `MAKEOBJDIRPREFIX` of its
build directory) the makefiles. The manifest (format 2, `"commands":
"make"`) lists both, each held to the time of what was built from it.
A `build` in the directory unpacked from it has make print the
commands, which it does for every object since none is there, and
keeps those of the objects whose `.depend` files name a patched file
(`build.select_depend()`). On `LIVEPATCH-DEBUG` (not in meta mode, the
tree with `kernel/` at `c3f6194`, build-id `02a87862…`), `snapshot`
in buildenv with the build's bmake (`--make`):

| Step | Result |
|---|---|
| the 29 patch modules of the suite in the whole build directory (`run-cycle.sh --no-kernel --no-vm --suite`) | 52 seconds, the commands from `make -n` on the patched tree |
| `snapshot` | 1526 files, 88.1 MB (169.2 MB left out), 2253 sources listed, 41 of them makefiles (`share/mk`, `sys/conf`, the modules' `Makefile`s); `.tar.xz` 19 MB, 42 seconds, 148 MB of memory |
| the build directory moved away, the archive unpacked in its place by `bsdtar` | 1494 files with the bytes and times of the build directory's, 32 links with the same targets |
| the 29 modules there | "build directory from a snapshot of revision 16c6a7d5…+: 2253 source file(s) are as the build read them", the commands of 28 (all but the one for the module built outside the kernel build) from make filtered by the `.depend` files; 76 seconds; all 29 byte for byte the ones of the whole directory |

Not tested on the real tree: a patch to a file that the build makes
others from (`vnode_if.src`, a `.m` file), which no `.depend` file
names: the tool refuses it without meta files, as a unit test checks
with a patch to a makefile. Not listed: the makefiles of `sys/modules`
above a module's directory, which choose the directories `make -n
modules-all` visits, not a command.

### 2026-12-20: a patch for the module of a port

Until now the modules built outside the kernel build were the test
module of `tests/realkernel/extmod`, built like a port's. `port.vm`
takes a real one: `if_re.ko` of `net/realtek-re-kmod` (1102.01), the
Realtek driver, whose source the port fetches from
github.com/alexdupre/rtl_bsd_drv at commit 5a108ea
(`tests/realkernel/ports/re/SOURCE`; `run-cycle.sh` fetches that commit
with `tools/vmtest/fetch-source.sh` and keeps nothing of it here) and
builds with its own Makefile and `SYSDIR`, in the buildenv of
`LIVEPATCH-DEBUG` (`kernel/`; build-id 52af6b2e...): one source of
47,474 lines, a module of 1.5 MB with 220 functions. The patch
(`re-probe.patch`) has `re_probe()` print the vendor and device of what
it is asked about. QEMU has no Realtek card, but the driver probes
every PCI device without a driver, so the new code runs and the driver
attaches to nothing.

In the guest the patch is loaded and enabled before the driver
(`pending` 1), `kldload if_re` binds it (`if_re.ko is loaded, 1
function(s) redirected`) and the probes of the load are the new code's
(`kpbtest: re_probe 8086:7010`, `8086:7113`); `devctl attach` of the
device without a driver (`pci0:0:1:1`) asks once more: one call of the
new code, none with the set disabled, one again enabled. Unloaded under
the enabled patch the driver leaves it pending, loaded again it is
patched at once, and everything unloads. Passed with three changes to
the tool, each found by a run that failed:

- Found: bmake compares times in whole seconds. The module was built
  at 22:14:33.299 and the patch applied in the same second, so its
  source looked no newer than the object and `make -n` had nothing to
  rebuild ("make -n reports nothing to rebuild"). The tests had never
  built a module and patched it within one second. `SourcePatch`
  dates the patched files a second ahead while the tree is patched;
  they get their own times back as before.
- Found: the driver puts the date and time of its build into
  `.comment` (`__FBSDID("... " __DATE__ " " __TIME__ ...)`), so no
  compile gives the module's object again, and the check that the
  module was built with the commands of its make refused it
  (".comment differs"). A section that is not loaded and differs only
  in such a stamp no longer counts (a note names it); a loaded one is
  refused with a word on `SOURCE_DATE_EPOCH`, and the compiles of one
  run share one.
- Found: one `printf` in `re_probe()` marked seven functions as changed
  (`OOB_mutex_lock`, `OOB_mutex_unlock`, `re_attach`,
  `re_disable_advanced_eee`, `re_hw_common_8125`, `re_hw_init` and
  `re_probe`; `pending` was 7) and made a new copy of a static. clang
  sets names apart by numbers that count through the whole file: the
  tables of switches (`.rodata..Lswitch.table.OOB_mutex_lock.269`
  became `.270`) and a static of a block
  (`re_set_mac_mcu_8168fp_1.mcu_patch_code.263` became `.264`). A
  static that the patch renumbers into the name of another of the
  original would even have been taken for that one. Tables are now
  told by their contents, statics of one name paired in the order of
  their numbers (`renamed` in the report), and new code that uses a
  static of a name the patch adds one more of is refused. The patch
  then changed `re_probe` alone (35 functions differed in `__LINE__`
  only and were left out; 15,920 bytes).

`port.vm` is in the suite now, after `extmod.vm`. `--suite` on
`LIVEPATCH-DEBUG`, 4 CPUs, with these changes: 546 checks (the 533 of
before and 13 of `port.vm`), passed, `preload.vm` with them; the
reports of the other 29 patches are those of the run before, line for
line, and none has a renamed static; the only lock order report is the
stock pair of vtnet(4) and the sysctl lock.

Not tested: a port whose module has several source files, or debug
information (`foo.ko.full`); a patch that adds a static of a name the
file numbers already.

### 2026-12-21: the fixes of a review

The whole tool and `kernel/` were read for errors, without a failing
run to start from; what was found is in `CHANGELOG.md`. What touched a
real kernel:

- The address of a changed function. `callout.vm` patches `loadav()`,
  which sets its callout again with its own address. With the tool of
  before, the kernel took a page fault in the unloaded module two
  seconds after `kldunload` (`LIVEPATCH-DEBUG`); with this one the
  script passes: enabled for 10 seconds, disabled, unloaded, the
  callout comes due, and once more from the start.
  46 functions of `LIVEPATCH-META` store an address of their own.
- Places outside an object: every object of `LIVEPATCH-META` (1068) was
  searched for references into a writable section that lead to no
  object of it. 13 functions had them, `kern_jail_set()` and
  `kern_jail_get()` among them, and a patch for one was refused; none
  has now.
- The tree against the kernel: the check compiles again what the patch
  changes, so a false alarm would refuse good patches. The objects of
  `LIVEPATCH-META` were compared with its `kernel.full`, function by
  function: 17231 functions, and only the four files whose sources have
  changed since that kernel was built differ. The 32 modules of the
  suite, one of them for a port's driver, were built with the check on
  `LIVEPATCH-DEBUG`, and none was refused.
- The same check on a FreeBSD host, where `ctfconvert(1)` writes each
  object again after the compiler: six objects of `LIVEPATCH-DEBUG`
  (`kern_mib.o`, `kern_tc.o`, `kern_jail.o`, `if_ethersubr.o`,
  `uipc_socket.o`, `cpu_switch.o`) went through the `ctfconvert` of the
  FreeBSD 15.2 guest, with `-g` and without. All twelve got a
  `.SUNW_ctf` section and other sizes, and the tool finds no difference
  in the code of any.
- Statics that only a number tells apart: one patch of the suite uses
  such, `mca-scan.patch` with `mca_msr_ops.status()`, one of the four
  pointers of a static structure that clang made four symbols of. It
  gets the warning; the four are the same in both objects.
- An unload that a module of the patch refuses: `veto.vm`. The set
  cannot be enabled afterwards, the console says why, and loaded again
  it works.

`--suite` on `LIVEPATCH-DEBUG`, 4 CPUs: 552 checks (the 546 of before,
one of `callout.vm` and five of `veto.vm`), passed, `preload.vm` with
them; `WITNESS` reports only what vtnet(4) does under its lock, as
before.

`callout.vm` needs nothing of `kernel/`, so it is in
`suite-upstream.vm` too. `--suite` with `KPATCH-DEBUG`, 4 CPUs: 11
checks, passed, on `gsoc-livepatch` (with the B10 workaround) and on
the code of D59491. The callout takes two of the 64 set ids a boot has
(B5): on `gsoc-livepatch` the 62nd enable of `stress-upstream.vm` is
the first that fails.

### 2026-12-21: the probes a module defines

First the runs that the review above did not make, on its code
(`main`, be9a8da):

| Run | Result |
|---|---|
| `--suite` on `LIVEPATCH-NOP`, 4 CPUs | 552 checks, passed |
| `nop.vm` on `LIVEPATCH-NOP` | 116 checks, passed |
| `--suite` on `LIVEPATCH-GENERIC` | 50 checks, then `follow.vm` failed: one variable more than before (`count=1` for 0) |

That one was the script's. It counts the shadow variables before and
after it makes and frees objects, and the patch it runs makes a variable
for a prison the first time a program reads `kern.hostname` in it. The
script itself had not read it on the host, so any program of the guest
that did in the middle of the count added one. The script reads the name
once before it counts now.

Then the sites of the probes that a module defines (docs/DESIGN.md
4.10). sdt keeps them in a list of the probe and lets no module go
whose list has a site of another file, so the site of a patch is not
given to it; `kernel/` writes that site when sdt writes one of the same
probe in the module.

| Run | Result |
|---|---|
| `dtrace.vm` on `LIVEPATCH-DEBUG`, with two probes of the test module (`kpbmod_sdt.c`, `module-sdt.patch`) | 95 checks, passed: they fire in the new code with the probe first and with the patch first, one of them with its only site in the bytes of the patch's jump; the patch is disabled under an enabled probe; the module goes and comes with the patch enabled |
| `fuzz.vm` on `LIVEPATCH-DEBUG`, with a sixth module, the patch with these sites | 1800 damaged modules (47, 48, 30, 36, 84 and 78 of each 300 meant to enable; 19, 5, 17, 18, 2 and 8 to be refused), those of the two patches for a module twice: none bad, nothing left allocated; the same with another seed (1221) |
| a module of FreeBSD: a patch for `ext2_valloc()` of `ext2fs.ko`, which has a site of `ext2fs::alloc:trace` (not in the repository) | on a mounted file system out of inodes the new code returns its own error and the probe fires in it (`kern.patch.probe_follows` 1), then in the old code once the set is disabled under the probe; the file system unmounted, the module goes with the set enabled, and after the next mount its probe fires in the new code again |
| `--suite` on `LIVEPATCH-DEBUG`, 4 CPUs | 579 checks (the 552 of before, 26 of `dtrace.vm` and one of `follow.vm`), passed; `WITNESS` reports only what vtnet(4) does under its lock, as before |
| `--suite` on `LIVEPATCH-GENERIC` and on `LIVEPATCH-NOP` | 579 checks each, passed |
| `nop.vm` on `LIVEPATCH-NOP` | 116 checks, passed |
| `sdt-upstream.vm` on `KPATCH-DEBUG`, `gsoc-livepatch` | 17 checks, passed: nothing changes for the probes of the kernel there |

### 2026-12-22: release 0.3.0 and the port

Release 0.3.0 is the code of the runs of 2026-12-21 with another version
in it. `port/sysutils/kpatch-build` follows it, and installs
`docs/PUBLISHING.md` with the other documents: the guide to the commands
`snapshot` and `index`, which are new in this release.
`tools/vmtest/port-check.sh` (15.2-STABLE, the framework of the ports
tree of this day) passed its 29 checks: the release file is the one of
`distinfo`, the port stages, and `make check-plist` finds no issues with
and without the `DOCS` option. What was not tested for 0.2.0
(2026-12-09) was not tested for this release either.

### 2026-12-22: arm64

The tool and `kernel/` for arm64 (docs/DESIGN.md 4.13), on the stock tree
of the amd64 runs, cross-built on the Linux host with clang 18 and run in
QEMU 8.2.2 (`-machine virt`, 4 CPUs, no KVM). Of the 23144 functions of
`LIVEPATCH-ARM64` 23015 can be patched (99.4%) and 22338 switched thread
by thread (96.5%).

What the runs found on the way, all fixed:

- `nanosleep.vm`: a return address that an earlier thread had left on the
  kernel stack of the `sysctl` stopped every try. The rules of 4.12 hold
  on arm64 now, by the frame records.
- A page fault in the first patch that used a per-VNET variable of a
  module: `link_elf.c` leaves the symbol of such a variable where the
  file has it, and the variable is elsewhere. The hook in `elf_lookup()`
  corrects the address now, as the linker does for the module itself.
- `stale.vm`: a module calls the kernel through its PLT, so the function
  behind a `bl` has to be looked for there (`livepatch_md_plt()`).
- `dtrace.vm`: a probe of kinst on a `bl` puts a breakpoint over it, and
  the return address behind it was no longer one for the scan: the
  function could be switched under a sleeping thread. amd64 had the same
  defect (`livepatch_md_retaddr()`).
- `dtrace.vm`: the sdt records of a patch were not seen, because
  `link_elf.c` finds a linker set by the symbols of its ends, and the
  patch had none.
- The suite on the debug kernel: a refused switch named the thread that
  had asked for it instead of the sleeper. The address a try had found
  was kept in a variable for the message, on the stack that the next try
  reads. 60 refused switches over one sleeper named the wrong thread
  60 times before the fix and never after it. The amd64 code had it too;
  its frame pointers tell that word for one left over in the runs made
  so far.
- `stale.vm` on the debug kernel: the context of an interrupt that the
  test module makes up had no stack pointer, which the scan looks at
  since the fix before; the test module writes one now.
- `dtrace.vm` on the debug kernel: a panic of an assertion in
  `livepatch_write_seen()`. kinst puts back a whole instruction when a
  probe is disabled, and a `b` or a `nop` of `sysctl_hostname()` looks
  like what sdt writes at a site. sdt writes with the other CPUs
  waiting, kinst does not, and the function goes through the list of
  patches on the strength of that. It leaves such a write alone now. On
  amd64 the lengths tell the two apart.

Functions of modules came last: they are switched thread by thread
through veneers in the memory of the patch, which lies near the module
(those that the logs show lay between 0xffff0000c3200000 and
0xffff0000c3823000). The switches with a sleeper of `perthread.vm` are a
script of their own for that, `perthread-module.vm`, which both
architectures run, and `perthread-arm64.vm` has a set with such veneers
and one without replace each other. Both passed when they were run for
the first time. `fuzz.vm` has a seventh patch for it,
`module-hold.patch` built with `--per-thread`.

| Run | Result |
|---|---|
| `suite-arm64.vm` on `LIVEPATCH-ARM64`, before `dtrace.vm` and the switches thread by thread were in it | 348 checks, passed |
| `perthread-kernel.vm` on `LIVEPATCH-ARM64` | 35 checks, passed; 60 switches under load |
| `--suite` on `LIVEPATCH-ARM64-DEBUG` (`INVARIANTS`, `WITNESS`), the final code | 554 checks, passed; of `WITNESS` only the reports about `vtnet(4)` |
| `fuzz.vm` on `LIVEPATCH-ARM64` | 2100 damaged modules, those of the three module patches loaded in two orders (47, 43, 31, 40, 68, 66 and 44 of each 300 enabled): none bad, nothing left allocated |
| `snapshot` of `LIVEPATCH-ARM64` (format 2), unpacked by bsdtar in place of the build directory | 1982 files, 118.2 MB; the 23 patches the suite had then, made from it, are byte for byte those made in the whole directory |
| `a64.movable()` against `llvm-mc` | 300000 random words, no difference |
| amd64: `--suite` on `LIVEPATCH-NOP`, before the scan was changed for the debug kernel | 588 checks, passed |
| amd64: `fuzz.vm` on `LIVEPATCH-DEBUG` | 2100 damaged modules (42, 44, 28, 36, 80, 73 and 40 enabled): none bad, nothing left allocated |
| amd64: `--suite` on `LIVEPATCH-DEBUG`, before the fix for kinst | 588 checks, passed; of `WITNESS` only the reports about `vtnet(4)` |
| amd64: `--suite` on `LIVEPATCH-GENERIC`, the final code | 588 checks, passed |

Not run: an arm64 machine that is not QEMU.

The port, on the same day: `tools/vmtest/port-check.sh` goes on to
`portlint -A`, `make package`, the package added, run and deleted, and
`make install` and `make deinstall`: 50 checks, passed, `portlint` finds
nothing. Of what was not tested for the port of 0.3.0 only a build in
poudriere is left.

### 2026-12-23: a thread in kinst's copy of an instruction

DTrace's kinst runs the instruction under its breakpoint in memory of its
own, and a thread there has nothing on its stack that names the function
(docs/DESIGN.md 4.10). The test module has a function for it whose one
read of memory sleeps in the page fault until the script lets the page
come (`kpbmod_fault.c`), and `dtrace.vm` switches a patch for it with
the thread asleep there, first without a probe, then with one of kinst
on the instruction that reads.

Without the change in the scan the kernel enabled the set over the thread
as soon as the probe was there (amd64, `LIVEPATCH-DEBUG`, a tree with
that one line turned off). With it the switch is refused, and so are the
disable and the unload with the thread in the new code. On amd64 the
message names the address behind the instruction, where the thread goes
on (two bytes further than without the probe); on arm64 an address in
kinst's memory. A debug kernel for arm64 panics by itself when such a
copy faults (an assertion in `data_abort()`, read in its source), so the
script leaves the probe out there and checks the rest.

| Run | Result |
|---|---|
| `dtrace.vm` on `LIVEPATCH-ARM64` | 128 checks, passed |
| `--suite` on `LIVEPATCH-ARM64-DEBUG` | 578 checks, passed; of `WITNESS` only the reports about `vtnet(4)` |
| `--suite` on `LIVEPATCH-DEBUG` | 612 checks, passed; of `WITNESS` only the reports about `vtnet(4)` |
| `--suite` on `LIVEPATCH-GENERIC` | 612 checks, passed |
| `dtrace.vm` on `LIVEPATCH-NOP` | 128 checks, passed |

The first run of the arm64 suite stopped at its check 389, in
`perthread-arm64.vm`, on values that were right: a message of the kernel
had broken the echo of the command in two, and `vm.py` read the second
half as output. It drops the whole echo now.

### 2026-12-24: a review of the arm64 code, and refused unloads

The arm64 code that is new since 0.3.0 was read once more, the kernel
side and the tool. Four faults were found, the last two not of arm64:

- A thread in an instruction that `ld.lld --fix-cortex-a53-843419` has
  laid behind the text was in no function (docs/DESIGN.md 4.13). The
  test module has one laid out so by hand, and `busy.vm` a thread asleep
  in its page fault. Without the change in the scan the kernel enabled
  the set over that thread (`LIVEPATCH-ARM64`, a tree with the check
  turned off).
- The functions that clean the instruction cache behind a write of the
  kernel's text could be patched, although the switch calls them.
- The tool did not know the parts gcc makes of a function (`foo.cold`).
  Tried with objects of the host's gcc; no kernel here is built with it.
- A `kldunload` that `kernel/` refused because a set was enabled had
  sdt forget the probe sites in the patch first (docs/DESIGN.md 4.5). A
  probe enabled after it did not fire in the new code (`dtrace.vm` on
  `LIVEPATCH-DEBUG`, a tree with the old order of the handlers).

Then the limitation "a vetoed unload" went: a patch whose unload is
refused by a module in its file can be enabled again. sdt has forgotten
the sites of the patch in this case, and they are turned off. Stock
FreeBSD has the same with any module that has SDT sites and refuses its
unload after `kld_unload_try`: a site that is on stays on when its probe
is disabled, and hands DTrace the number 0 (read in the source of
`sdt.c`, not run).

A first control run with the old order of the handlers passed, which
showed that `dtrace.vm` proved nothing there: the probes of
`priv_check_cred()` fire in the functions beside it as well. It counts
one privilege now, and exactly.

The first suite runs found two more. The new check for gcc's parts
refused a good patch of the test module (`pt_back`): a function that
takes the address of an instruction in another passed for one that jumps
there. Only calls and jumps count now. And the modules of `veto-hooks.c`
were unloaded in the other order than `veto.vm` was written for (the last
one started goes first), a fault of the test.

| Run | Result |
|---|---|
| `busy.vm` on `LIVEPATCH-ARM64`, the scan without the change | fails as it should: the set is enabled over the sleeping thread |
| `dtrace.vm` on `LIVEPATCH-DEBUG`, the old order of the handlers | fails as it should: the probe is silent after the refused `kldunload` |
| `--suite` on `LIVEPATCH-DEBUG` | 658 checks passed |
| `--suite` on `LIVEPATCH-GENERIC` | 658 checks passed |
| `--suite` on `LIVEPATCH-ARM64-DEBUG` | 618 checks passed (the patches built before the check for gcc's parts was narrowed, `dtrace.vm` without its last part) |
| `dtrace.vm` on `LIVEPATCH-ARM64-DEBUG`, complete | 148 checks passed |
| `dtrace.vm` on `LIVEPATCH-NOP` | 148 checks passed |
| `fuzz.vm` on `LIVEPATCH-DEBUG` | 2100 damaged modules, those of the three module patches loaded in two orders (42, 44, 28, 36, 80, 73 and 40 of each 300 enabled): none bad, nothing left allocated |
| `fuzz.vm` on `LIVEPATCH-ARM64` | the same modules (47, 43, 31, 40, 68, 66 and 44 enabled): none bad, nothing left allocated |

`WITNESS` reported lock orders of `vtnet(4)` only.

### 2026-12-24: the kernel fixes of FreeBSD 15.1 as live patches

What a user of live patches would do was done for a whole release: the
97 commits under `sys/` between `release/15.1.0` and the head of
`releng/15.1` (security advisories, errata and what they took along),
each as one patch, for a 15.1 kernel without debug options (`GENERIC`,
`options LIVEPATCH` and the modules the fixes are for) of the release's
sources. None was written with live patching in mind. 91 of them build:

| Fixes | |
|---|---|
| 87 | build as they are |
| 2 | need an option or one more module: a fix that also changes a table of a test module (`--only`), and one whose changed function only `mac_do.ko` uses, which the configuration had left out |
| 2 | need a change by hand: they put a function into a table of operations (`fdesc_vnodeops`, `elf_linux_sysvec`), which hooks do instead (README.md, "What cannot be live-patched") |
| 2 | no tool can do: `struct proc` grows (the mechanism that keeps `execve(2)` out), and the undo records of semaphores change their layout |
| 1 | has no code without `INVARIANTS` (an assertion) |
| 3 | are for arm64 or powerpc only |

66 of the 91 change functions of the kernel, 30 those of modules, one
to ten of 25 modules. The first run built far fewer. What it took:

- **Trees.** `kernel/` did not apply to, or compile on, all of the
  supported branches; `tools/check-trees.sh` and the workflow of that
  name look after that now.
- **A series of patches.** Fixes build on one another, so several
  patches are given to one build, applied one after the other. The map
  from old to new line numbers came from the numbers in the patch files
  and was wrong for a hunk applied with an offset, for the second patch
  of a file, and for the function next to a hunk. It is made from the
  two texts now.
- **What compilers and sources do.** A function that becomes static or
  is no longer; functions with two names; strings with a symbol
  (`.L.str.N`); a fail point, whose static data has its line in it; a
  sysctl that a fix adds, which goes into the patch and is there while
  it is loaded; a new global function in a file that is compiled into
  two modules (`linux.ko` and `linux64.ko`); a header that assembly
  reads too; a module that uses the symbols of another.
- **Sizes.** One set was for at most 16 modules and 256 functions; it is
  64 and 1024 now.
- **The request's own thread.** The fix for remote requests of
  `ptrace(2)` changes `amd64_syscall()`, and the thread that asks for
  the switch is in it. The set needs `--per-thread`; the tool and the
  kernel say so.
- **First instructions.** `rack_update_pcm_ack()` of tcp_rack.ko starts
  with a `bt`, which a stub could not run (docs/DESIGN.md 4.9).

In the VM (4 CPUs) each fix was loaded, enabled, used, disabled and
unloaded alone: files, TCP over the loopback, a ZFS pool with
snapshots, tmpfs, fdescfs, every sysctl read. For most of them this
shows that the switch is sound, not that the fix does what it is for;
that was looked at where it can be seen from outside (the new sysctls,
the access check of fdescfs). One fix panics the kernel, and that is its
own fault: the first change for a race in `unix/stream` is wrong without
`INVARIANTS`, and the next commit of the branch ("fix instant panic w/o
INVARIANTS") repairs it. The two together are fine.

Then as one would ship them: one cumulative patch of them all, which
replaced five patches of single fixes. That is one switch of 218
functions with all threads at once, or of 228, with the fix for
`amd64_syscall()`, thread by thread, over when the sleepers were woken
(`transition_wake`).

| Run (kernel of 15.1, without debug options) | Result |
|---|---|
| Each fix alone | 86 good as built, with the two changed by hand 88; one with its repair; two only thread by thread |
| Fixes that do not change the same functions, together | 64 enabled at the same time under work; each other one refused, "is already patched by" |
| One cumulative patch, 91 patches, 218 functions, 25 modules, 810 KB | replaced five patches in one switch; `linux.ko`, `linux64.ko` and `mac_do.ko` unloaded and loaded again under it; disabled and unloaded |
| The same thread by thread, 92 patches, 228 functions | the same, 25 threads to go at first, 17 asleep ones after five seconds, over at once when they were woken |

The kernel side has changed since (limits, the request's own thread, the
first instructions), so the usual runs again, and for the first time the
suite on a kernel of FreeBSD's `main` of the day (5ef002b0a). One test
patch was changed for it, whose function `main` has taken apart, and
that tree got a macro for `erets` in `dtrace_asm.S`, which the LLVM 18
of the host does not know (FreeBSD's own compiler is newer):

| Run | Result |
|---|---|
| `--suite` on `LIVEPATCH-DEBUG` | 695 checks passed |
| `fuzz.vm` on `LIVEPATCH-DEBUG` | 2100 damaged modules, those of the three module patches loaded in two orders: none bad, nothing left allocated |
| `--suite` on `LIVEPATCH-DEBUG`, `main` of 2026-12-24 | 695 checks passed |
| `--suite` on `LIVEPATCH-ARM64-DEBUG` | 661 checks passed |
| `--suite` on `LIVEPATCH-GENERIC`, 2026-12-25 | 695 checks passed |
| `--suite` on `LIVEPATCH-NOP`, 2026-12-25 | 695 checks passed |
| `nop.vm` on `LIVEPATCH-NOP`, 2026-12-25 | 124 checks passed |

`WITNESS` reported lock orders of `vtnet(4)` only.

### 2026-12-25: the same fixes on arm64

The 97 fixes of the day before for the other architecture: a 15.1
kernel for arm64 (`GENERIC`, `options LIVEPATCH`, the modules the fixes
are for, no debug options), built on Linux like the patches.

| Fixes | |
|---|---|
| 85 | build as they are, two of them for arm64 alone |
| 3 | need one more module, `ocs_fc.ko`, which FreeBSD builds for amd64 only and the configuration had left out |
| 1 | needs an option: a table of a test module (`--only`) |
| 2 | need the same change by hand as on amd64, hooks for `fdesc_vnodeops` and `elf_linux_sysvec` |
| 2 | no tool can do: the structures that grow |
| 1 | has no code without `INVARIANTS` |
| 3 | are for amd64 or powerpc only |

The tool chooses the same functions as on amd64, fix by fix, but for
drivers and a module that arm64 does not have (`linux.ko`, sound cards of
a PC), what the compiler inlines in two of them, and one function of
`tcp_bbr.ko` with a line number too far from its call. The two fixes
that change the path of a system call (`do_el0_sync()` here) need
`--per-thread`, as there.

It did not at first, and that comparison was worth more than the port:

- **Line numbers in a kernel without debug options.** `vn_lock()` hands
  its `__LINE__` to `VOP_LOCK1()` in a structure on the stack, and
  without `INVARIANTS` that is a call through the vnode's table of
  operations. The tool knew direct calls only, so a fix that moved lines
  in `vfs_vnops.c` replaced every function with a `vn_lock()` below it:
  17 functions for one, 22 for one. Nor did it know a pushed argument
  (amd64). The code was right, there was only more of it, and more that
  has to be left by every thread. With the logs of the day before the 92
  fixes that were built again for amd64 changed 371 functions, now 252
  (some of that from the line map of the day before). `llvm-objdump` of
  both objects says the same: the functions left out differ in line
  numbers alone.

Three things did not work, and one of them is not about arm64:

- **A fail point that is set when its patch goes.** One fix brings
  `debug.fail_point.crypto.inject_badmsg`. The test had set it, and some
  fixes later the kernel panicked in `fail_point_garbage_collect()`: it
  keeps the settings of all fail points in a list, and that one's fail
  point was gone with the patch. FreeBSD has this flaw for every module
  with a fail point of its own; the run on amd64 the day before did not
  hit it. `kernel/` now takes such
  settings back (docs/DESIGN.md, section 2). `sysctl.vm` looks at the
  number of settings in `vmstat -m`: two are left without the repair,
  none with it.
- **Three first instructions.** `elf64_parse_notes()`,
  `elf32_parse_notes()` and `ktls_enable_rx()` start with a test that
  branches or with the address of a page, which a stub could not run,
  so the cumulative patch could not be switched thread by thread. It can
  now (4.13).
- **Patches for modules without `--per-thread`.** On arm64 a cumulative
  patch cannot replace them thread by thread, and with
  `do_el0_sync()` in it not with all threads at once either. The kernel
  says both. That stays as it is (4.13); built with the option they are
  replaced like the others, and `kernel/README.md` advises it.

All of it was built again with the new rule for line numbers and run in
the VM (4 CPUs) with the same work as on amd64. The kernels had the new
kernel side but for the text of one message. The rule looked 12
instructions far for the call when most of the single fixes were built;
with the 20 of now the cumulative patches were built, and eight single
fixes again (52, 67, 69, 82, 85 to 87, 89: on amd64 with the same
functions as before, so the modules in the run there were the first
ones):

| Run (kernels of 15.1, without debug options) | Result |
|---|---|
| arm64, each fix alone | 88 good, two of them the ones changed by hand; one with its repair; two only thread by thread |
| arm64, fixes that do not change the same functions, together | 66 enabled at the same time under work; each other one refused |
| arm64, one cumulative patch, 94 patches, 175 functions, 23 modules, 689 KB | replaced five patches in one switch; `linux64.ko` and `mac_do.ko` unloaded and loaded again under it; disabled and unloaded |
| arm64, the same thread by thread, 95 patches, 184 functions | the same; 23 threads to go at first, 17 after five seconds, over at once when they were woken |
| amd64, the 12 fixes with fewer functions now and the one with the fail point, alone; all that go together | 13 good alone; 63 enabled at the same time |
| amd64, the cumulative patch, 189 functions (218 the day before), and thread by thread, 199 (228) | as the day before |

And the usual runs:

| Run | Result |
|---|---|
| `--suite` on `LIVEPATCH-DEBUG` | 703 checks passed |
| `--suite` on `LIVEPATCH-ARM64-DEBUG` | 677 checks passed |
| `fuzz.vm` on `LIVEPATCH-DEBUG` and on `LIVEPATCH-ARM64-DEBUG` | 2100 damaged modules each: none bad, nothing left allocated |

`WITNESS` reported lock orders of `vtnet(4)` only.

### 2026-12-26: FreeBSD 14

`kernel/` was written against `main` and had been built for 15.1. The
same files now go into `stable/14`, `releng/14.5` and `releng/14.4` as
well (all as of this day; the support of the last ends with the year).
What was different there:

- `trap()` itself hands out NMIs, there is no list of handlers, so it
  gets a frame around it that asks whether a switch is being made
  (docs/DESIGN.md 4.11).
- An SDT probe is a test in the code and not an instruction that sdt
  writes. Nothing has to be moved with a function (4.10).
- `linker_file_unload()` has another body. The diff puts a frame around
  it now, on every branch, instead of a line at each of its returns.
- On arm64 `arm64_get_writable_addr()` and `cpu_icache_sync_range()` take
  a number for an address, not a pointer.
- No FRED, no lookup of CTF in `link_elf.c`, other unused bits in
  `struct thread`, and `MINIMAL` without debug options
  (`LIVEPATCH-DEBUG14` names them).

The suite is the same one. `dtrace.vm` expects no sites of sdt on 14, the
handler of `kpbmod_nmi.c` sits where that of hwpmc(4) does, and
`nanosleep.patch` uses a variable that every branch has. (And
`run-cycle.sh` no longer starts the build with SIGINT ignored, as a shell
leaves it in the background: the tests of bmake fail then.)

Then the fixes, as for 15.1 (2026-12-24): the 45 commits under `sys/`
between `release/14.5.0` and the head of `releng/14.5`, each as one
patch for a 14.5 kernel without debug options (`GENERIC`, `options
LIVEPATCH` and the modules the fixes are for):

| Fixes | |
|---|---|
| 38 | build as they are |
| 2 | build with `--per-thread` only: they change `amd64_syscall()` |
| 3 | need a change by hand: a method in `fdesc_vnodeops` and one in `elf_linux_sysvec`, which hooks set, and one that leaves the table of methods of `snd_uaudio.ko`, where the method now answers what the default does |
| 1 | no tool can do: the undo records of semaphores change their layout |
| 1 | has no code without `INVARIANTS` |

They and the suite showed three things about the tool:

- **Names with a line number.** `TUNABLE_INT()` and its like name the
  structures they make after the line they stand on. The fix for
  `ptrace(2)` moves the one in `kern_sig.c`, and the build refused it:
  "linker set 'set_sysinit_set' changed". With one line put in front of
  the first such macro of each of the 47 files of that kernel that have
  one, 45 were refused for no reason; now the tool finds nothing changed
  in any of them (docs/DESIGN.md 2).
- **A function that never returns.** The fix for a record type of TLS 1.3
  ends in `ktls_work_thread()`, where the compiler has inlined the rest.
  That is the main loop of a kernel thread, and `kernel/` cannot switch it
  while the thread is in there, which is always. In a VM where nothing
  had used TLS in the kernel yet the patch went on and off; after one
  connection of `openssl s_server` with `Options = KTLS` there were four
  such threads, and it was refused: "fix08: thread 100153 (pid 850,
  thr_0) is in ktls_work_thread". The tool had not said that this can
  happen. `build` warns now; 80 of the 37007 functions of that kernel are
  such (docs/DESIGN.md 6).
- **The boot loader and a patch for arm64.** `preload.vm` failed on arm64:
  "can't load file '/boot/kernel.kpatch/dctcp_shift.ko': input/output
  error". A module of arm64 is a linked file, and the loader of 14.5 and
  15.1 takes one without a set of module metadata for damaged
  (`stand/common/load_elf.c`; `stable/14`, `releng/15.2` and later do
  not, so the runs with a loader of 15.2 never saw it). A patch has no
  modules in it. The tool now gives it a set that is empty.

The runs (4 CPUs each, in QEMU). The fixes, with the same work as for
15.1 (files on UFS, tmpfs and ZFS, TCP, ping, `procstat`, `sockstat`,
`sysctl -a`; for ptrace(2) `truss`, `gcore` and SIGSTOP):

| Run (14.5 for amd64, without debug options) | Result |
|---|---|
| each fix alone | 43 good, two of them thread by thread; the one of `ktls_work_thread()` before a thread was in there |
| fixes that do not change the same functions, together | 28 enabled at the same time under work; each of the 10 others refused with the name of a function that was patched already |
| one cumulative patch, 42 patches, 109 functions, 13 modules | replaced five patches in one switch; `linux.ko` and `linux64.ko` unloaded and loaded again under it; disabled and unloaded |
| the same thread by thread, 44 patches, 124 functions | the same; and once more alone, with `truss` and `gcore` before, with and after it. 19 to 23 threads to go at first, 15 to 19 after five seconds, over at once when they were woken |

`gcore -k` is not among them: it says "coredump: Device busy" on the
unchanged kernel of 14.5-RELEASE too.

And the usual ones:

| Run | Result |
|---|---|
| `--suite` on `LIVEPATCH-DEBUG14` (14.5, amd64) | 704 checks passed; no report of `WITNESS` |
| `--suite` on `LIVEPATCH-ARM64-DEBUG14` (14.5, arm64) | 678 checks passed; `WITNESS` reported a lock order of `vtnet(4)` only |
| `--suite` on `LIVEPATCH-DEBUG` (`main`, amd64) | 704 checks passed; `WITNESS` reported lock orders of `vtnet(4)` and sysctl only |
| `--suite` on `LIVEPATCH-ARM64-DEBUG` (`main`, arm64) | 678 checks passed; the same |
| `fuzz.vm` on all four | 2100 damaged modules each: none bad, nothing left allocated |

The runs on arm64 are those with the empty set of module metadata in
every patch.

### 2026-12-26: the fixes of 14.5 on arm64

The 45 fixes of the entry above once more, for a 14.5 kernel for arm64
(`GENERIC`, `options LIVEPATCH`, the modules the fixes are for, no debug
options):

| Fixes | |
|---|---|
| 37 | build as they are |
| 2 | build with `--per-thread` only: they change `do_el0_sync()` |
| 3 | need the same change by hand as on amd64 |
| 1 | no tool can do: the undo records of semaphores change their layout |
| 1 | has no code without `INVARIANTS` |
| 1 | is for amd64 only (`vmm.ko` on Intel) |

The tool chooses the same functions as on amd64, fix by fix, but for the
sound drivers, of which the two configurations had different ones,
`linux.ko`, and two functions. One is in every fix of `tcp_bbr.ko` on
amd64 alone, for a line number too far from its call, as for 15.1. The
other is `xatrr_to_extattr()` in the fix for extended attributes of
Linux, on arm64 alone: the compiler makes a table of a constant array
in the original and none after the change, so its code does differ.

**A cumulative patch over patches for modules.** The switch thread by
thread was refused first: "cumpt: not switched thread by thread
(fdesc_setattr: more than one instruction leads to a replacement)". That
is the limit written down for 15.1 the day before: the patch for
`fdescfs.ko` had been built without `--per-thread`, so it had no room for
the short way out of a module's function. It was known and still took a
search to see which of the five patches was meant, and a user who has
such a patch enabled can only disable it first, which opens the hole it
closes. `build` now gives the room to every patch that changes a module
of arm64 (`module.brings_stubs()`, docs/DESIGN.md 4.13). Nothing else
changes: not how the patch itself is switched, not the kernel side, not a
patch for the kernel alone or for amd64. All fixes were built again with
it: the same functions, the room in the 17 that change a module and had
none, and the cumulative patch replaced five of them thread by thread.

**A mutant that was none.** `fuzz.vm` ended in a panic on 14.5 then, in
`sysctl_register_oid()`: with the room in `dctcp_shift.ko` other mutants
come out of the same seed, and in one the parent of the patch's own
sysctl was marked, with the index of a variable of `cc_dctcp.ko`. That is
a sound patch that names the wrong symbol, and the kernel's linker goes
there while it loads the module, as it would with any other. `fuzzmod.py`
no longer makes that one. It was the only one of the 2100 that changed,
for 14.5 and for `main` alike, and none of those for amd64 did.

**The boot loader of 15.1.** That it takes an arm64 module without a set
of module metadata for damaged had been read in its source only
(the entry above). `preload.vm` with the `loader.efi` of 15.1-RELEASE:
a patch of the tool before the empty set gives "can't load file
'/boot/kernel.kpatch/dctcp_shift.ko': input/output error", one of today
is loaded.

The runs (4 CPUs each, in QEMU), the fixes with the same work as on
amd64:

| Run (14.5 for arm64, without debug options) | Result |
|---|---|
| each fix alone | 42 good, two of them thread by thread |
| fixes that do not change the same functions, together | 28 enabled at the same time under work; each of the 9 others refused with the name of a function that was patched already |
| one cumulative patch, 42 patches, 88 functions, 20 modules | replaced five patches in one switch; `linux64.ko` unloaded and loaded again under it; disabled and unloaded |
| the same thread by thread, 44 patches, 102 functions | the same, over five patches built without `--per-thread`; and once more alone, with `truss` and `gcore` before, with and after it. 11 to 15 threads to go at first, 6 to 11 after five seconds, over when they were woken |

And the usual ones, those for arm64 with the new room, that for amd64 of
the merged `main` before it, which builds the same patches there:

| Run | Result |
|---|---|
| `--suite` on `LIVEPATCH-ARM64-DEBUG` (`main`, arm64) | 686 checks passed; `WITNESS` reported lock orders of `vtnet(4)` and sysctl only |
| `--suite` on `LIVEPATCH-ARM64-DEBUG14` (14.5, arm64) | 686 checks passed; `WITNESS` reported a lock order of `vtnet(4)` only |
| `--suite` on `LIVEPATCH-DEBUG` (`main`, amd64) | 704 checks passed; `WITNESS` reported lock orders of `vtnet(4)` and sysctl only |
| `fuzz.vm` on all three | 2100 damaged modules each: none bad, nothing left allocated |

### 2026-12-27: FreeBSD 15.2-RELEASE

`kernel/` goes into `releng/15.2` as it is (26 files, no hunk refused;
`tools/check-trees.sh`). The kernels were compiled with LLVM 21.1.8, the
version that is in 15.2 (docs/CLOUD-TEST.md), so this was the first round
with a compiler newer than 18, for the test patches and the fixes alike:
nothing in the tool had to change for it.

| Run (15.2-RELEASE) | Result |
|---|---|
| `--suite` on `LIVEPATCH-DEBUG14` (amd64) | 704 checks passed; no report of `WITNESS` |
| `--suite` on `LIVEPATCH-GENERIC` (amd64) | 704 checks passed |
| `--suite` on `LIVEPATCH-ARM64-DEBUG14` (arm64) | 686 checks passed; no report of `WITNESS` |
| `fuzz.vm` on both debug kernels | 2100 damaged modules each: none bad, nothing left allocated |
| the host's tests with clang 18 and with clang 21 | all pass |

There is no fix in `releng/15.2` after the release yet. So the fixes came
from `stable/15`: of the 248 commits under `sys/` since the day of the
release's last one (2026-12-11), 162 change what a kernel does (not
hwpmc(4), riscv, NFS over RDMA or comments), 16 of these need older
commits that 15.2 does not have, and 146 were tried, each as one patch
for a 15.2 kernel without debug options (`GENERIC`, `options LIVEPATCH`,
the modules the fixes are for, amd64):

| Fixes | |
|---|---|
| 128 | build as they are |
| 2 | build as they are, and need `--per-thread` to be enabled: `syslogd` always sleeps in the function they change, `kqueue_scan()` |
| 5 | change a table: the methods of `ixgbe`, `tmpfs` and `msdosfs`, and in two the states of a ring of `iflib`; not tried with a hook |
| 1 | adds a per-CPU variable, which no patch can bring |
| 2 | only add functions, for later commits |
| 1 | takes back another one of the 146 |
| 7 | have no code in this kernel: assertions, an option that `GENERIC` does not have, arm64, constants that nothing uses |

**A variable without a function.** The two commits for AMD's erratum 1718
put a variable and its sysctl into `pmap.c`, where no function changes,
and use it in `machdep.c` and `mp_machdep.c`. The tool took nothing from a
file without a changed function. It said that the variable is missing and
built the patch, and the kernel did not load it: "symbol invlpgb_tlbsync2
undefined". Where a file only adds a sysctl, it said nothing at all. Both
go into the patch now (docs/DESIGN.md 2), and the two load.

**Backups.** Where a hunk had moved, GNU's patch(1) left a `FILE.orig` in
the source tree, and FreeBSD's leaves one for every file. `build` now has
both make none.

**A fix that needs another.** With the change to `deupdat()` of `msdosfs`
alone, `mount -ur` of such a file system says "Invalid argument". That is
the fix and not the patch: the function is now reached for the root
directory, for which it returns an error, and a commit of the same day
takes that error away. With both in one patch 50 remounts of 50 were good.
Whoever takes single commits from a branch has to look for such pairs;
the tool cannot tell.

**An address that goes by itself.** Once in the run over all fixes, with one
for `msdosfs` enabled, `ifconfig lo0 inet6 alias` succeeded and the address
was not there: no answer to `ping6`, "Can't assign requested address" when
it was to be removed, and "File exists" for every later attempt to add it.
No patch did that; it is a race in FreeBSD, in 15.2, `stable/15` and `main`
alike. `in6_alloc_ifa()` puts the new address into the list with a lifetime
of zero, and `in6_update_ifa_internal()` sets the lifetime afterwards.
`nd6_timer()`, once a second, takes away an address that it finds in
between, and the route that is made next stays. The unpatched kernel did not
show it in 1500 attempts; with a patch that only waits 1.2 seconds in that
place the first attempt gave the same messages, and the route was there
without an address.

The runs (4 CPUs, in QEMU), with the work of the earlier rounds and
`ext2fs`, `msdosfs`, `tarfs`, `unionfs`, UFS with a journal, `pf`, `ipfw`
with NAT, a bridge, the RACK stack of TCP and IPv6 added to it:

| Run (15.2 for amd64, without debug options) | Result |
|---|---|
| each fix alone | 130 good, two of them thread by thread |
| fixes that do not change the same functions, together | 86 enabled at the same time under work; 40 refused with the name of a function that was patched already, and the two of `kqueue_scan()`; without the two for the erratum, which did not load yet |
| one cumulative patch, 129 patches, 238 functions, 28 modules | replaced five patches in one switch; the modules of Linux unloaded and loaded again under it; disabled and unloaded |
| the same thread by thread, 131 patches, 240 functions | the same; and once more alone, with `truss` and `gcore` before, with and after it. One thread to go, over at once |

### 2026-12-27: release 0.4.0 and the port

Release 0.4.0 is the code of `main` after the round on 15.2 with another
version in it. Before it, both suites ran once more on that code, on the
debug kernels of FreeBSD's `main` (sources of 2026-12-05):

| Run | Result |
|---|---|
| amd64: `--suite` on `LIVEPATCH-DEBUG` | 704 checks, passed |
| arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG` | 686 checks, passed |

`port/sysutils/kpatch-build` follows the release and is for arm64, too:
the tool reads and writes kernels and modules of that machine since this
release, with `kernel/` as the kernel side. `tools/vmtest/port-check.sh`
has `--arch arm64` for it, with the packages of `FreeBSD:15:aarch64`.
Both VMs (15.2-STABLE) passed the 50 checks: the release file is the one
of `distinfo`, the port stages, `make check-plist` and `portlint -A` find
nothing, the package is made, added, run on the VM's kernel and deleted,
and `make install` and `make deinstall` work. Still not tested: a build
in poudriere.

### 2026-12-28: a call among the first instructions

Upstream not looked at in this round; the code is `kernel/` and the tool.
A function whose first five bytes hold a `call` was the last kind that a
switch thread by thread left out for a reason of its own: a stub that
calls leaves a return address into itself on the stack. Now the stub
pushes the address behind the call in the function and jumps to what the
call names, so the callee returns into the function, behind the jump at
its entry; `ret` and jumps without a condition are taken as the last of
the first instructions (docs/DESIGN.md 4.9). In `LIVEPATCH-MINI` 17139 of
the 17159 patchable functions start with what a stub can run (17025
before), in `LIVEPATCH-GENERIC` 39632 of 39661, in the modules of a
GENERIC kernel of 15.1 10460 of 11266 (10348 before).

What had to change with it is the scan. While the entry leads to the
stub, the five bytes before such a return address are the jump, not a
call, and a scan that asks only the text takes the word for data and the
thread for one outside. It now asks the bytes the function had. A kernel
without that question was the control: with two threads asleep in what
the old functions had called, the switch must say that two threads are to
go, and that kernel's did not; `perthread.vm` stops there.

The runs (4 CPUs, in QEMU, sources of 2026-12-05):

| Run | Result |
|---|---|
| amd64: `perthread.vm` on `LIVEPATCH-DEBUG` without the question | failed at the count of the threads, as it must |
| amd64: `--suite` on `LIVEPATCH-DEBUG` | 726 checks, passed |
| arm64 (the scan is shared): `--suite` on `LIVEPATCH-ARM64-DEBUG` | 686 checks, passed |

### 2026-12-28: functions that test something before they make their frame

Upstream not looked at in this round either; the code is `kernel/`. A
return address that a call long over left on a stack is told from a live
one by a function that has a frame while it calls (docs/DESIGN.md 4.12).
Until now only a function that makes its frame before anything else
counted, 92.7% of those that call others in both kernels. Compilers also
lay a test and an early return before the frame. `livepatch_framed()` now
follows every way from the start of a function and wants the frame
before any call, jump through a pointer or jump out of the function:

| Kernel | Functions that call others | Frame first | Frame before they call |
|---|---|---|---|
| amd64 `LIVEPATCH-MINI` | 12489 | 11578 (92.7%) | 12302 (98.5%) |
| arm64 `LIVEPATCH-ARM64` | 16968 | 15722 (92.7%) | 16782 (98.9%) |

What is left are functions that leave by a jump before they make a frame
(130 and 153), the tables of switches (24 and 12) and assembly.

A script followed every way through the functions that count, to their
ends: no call comes where the frame is not there or is given up again (a
jump through a pointer, in some 780 functions of each kernel, was not
followed). `tests/fuzz/test_fuzz_frames.py` runs the kernel's code on
random functions whose ways are known, with gcc and with clang.

The runs (4 CPUs but for the control, in QEMU, sources of 2026-12-05):

| Run | Result |
|---|---|
| amd64: the new `stale.vm` on a `LIVEPATCH-DEBUG` that looks at the first bytes only | failed at the first new sleeper, refused as busy, as it must |
| amd64: `--suite` on `LIVEPATCH-DEBUG` | 739 checks, passed |
| amd64: `nop.vm` on `LIVEPATCH-NOP` | 146 checks, passed |
| arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG` | 699 checks, passed |

### 2026-12-28: a module's build is told by its code

Upstream not looked at; the code is `kernel/` and the tool. A patch for
a module lists the number of the module's functions and a checksum of
their names and sizes, and of a patch and a module that do not fit the
one loaded second is refused (docs/DESIGN.md 4.8). A build with another
constant, or with two fields of a structure in another order, passed for
the same one, because no function changes its size there. The checksum now
goes on over the code: the bytes of the functions without the fields that
a relocation fills in, and what the relocations name. The kernel makes it
when the module is linked, before its own jumps and DTrace's probes are in
that code; the tool makes the same from the file.
`tests/fuzz/test_fuzz_modid.py` runs the kernel's function on the host
over the modules of both architectures and over damaged ones, and
compares.

`extmod.vm` has the case: `kpbext.ko` built once more with two fields of
a structure changed for one another. Its functions have the names and the
sizes of the first, and the patch would read the wrong field.

The runs (in QEMU, sources of 2026-12-05):

| Run | Result |
|---|---|
| amd64: `extmod.vm` with a kernel and a tool that leave the code out | failed: the patch was loaded next to the other build, as it must |
| amd64: `--suite` on `LIVEPATCH-DEBUG` (3 CPUs) | 742 checks, passed |
| amd64: `nop.vm` on `LIVEPATCH-NOP` (2 CPUs) | 146 checks, passed |
| amd64: `fuzz.vm` on `LIVEPATCH-DEBUG` | 2100 damaged modules: none bad, nothing left allocated |
| arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG` | 702 checks, passed |

### 2026-12-28: static data that a patch changes

Upstream not looked at; the code is `kernel/` and the tool. A patch
replaces functions, and what they read stayed as the kernel had it: a
fix that puts one more function into a table of methods, or gives a
variable another first value, was refused and left to a hook written by
hand. `build --change-data NAME` takes it now. The patch lists the places
that differ with the old and the new bytes, and the kernel writes them in
the stop in which it writes the jumps (docs/DESIGN.md 4.14). A changed
constant that only functions of its file read needs no option: it comes
with the patch, and those functions with it.

The runs found one mistake, in `data.vm`: when a set that was to take the
place of another one was refused, the kernel forgot a place of the first
set to which something else had written. `tests/fuzz/test_fuzz_data.py`
came out of that: it runs the kernel's functions on the host with random
sets, replacements, refusals and writes from outside, compares them with a
model, and finds this mistake and five others when they are put in.

Seven fixes of FreeBSD's branches that were refused for their data build
now, with the tool as it is and without a hook. Five of them were loaded
on a 15.2 kernel (`GENERIC` with `options LIVEPATCH`, amd64), and four are
good live patches:

| Fix | What it changes | In the VM |
|---|---|---|
| `stable/15`: `tmpfs`, `34a6279f0` | an operation in the table of the file system; `tmpfs_vnodeop_nonc_entries` takes it from the changed table, and is changed with it | a program that is run gets a new access time, on mounts of both kinds, while the patch is enabled, and not before or after |
| `stable/15`: `msdosfs`, `d76212501` | the same operation there | the same |
| `stable/15`: `ixgbe`, `df7290113` | a method of the driver | enabled and disabled; no such card in QEMU |
| `stable/15`: `iflib`, `fc497d31b` | the names of the states of a ring, a constant: no option | traffic through `em0`, the interface down and up, with the patch and after it |
| `stable/15`: `iflib`, `053bec5fa` (on top of the one before) | the same constant | **not a live patch**: it adds a field to `struct iflib_ctx`, and the interfaces that are there have the old one. The interface was dead after the first `ifconfig down` |
| 15.1: `fdescfs`, the Linux ABI | `vop_access`; `sv_onexec_old` | built, not loaded |

The last but one is the limit that README names first, structure layouts.
The tool does not see it: it compares code, and code that reads a field
elsewhere is changed code like any other (docs/DESIGN.md 6).

`snd_uaudio` of 15.1 stays one for a hook: it changes the size of what it
changes (a method leaves its table).

The runs (in QEMU, sources of 2026-12-05):

| Run | Result |
|---|---|
| amd64: `--suite` on `LIVEPATCH-DEBUG` (3 CPUs) | 778 checks, passed |
| amd64: `fuzz.vm` on `LIVEPATCH-DEBUG` (3 CPUs) | 2400 damaged modules, 300 of them of a patch that changes data: none bad, nothing left allocated |
| arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG` | 738 checks, passed |
| the host's tests | all pass; `test_fuzz_data.py` over 2000 cases, too |

### 2026-12-28: new per-CPU and per-vnet variables in a patch

Upstream not looked at; the code is the tool alone. A patch may add a
variable of its own, but one that every CPU has a copy of
(`DPCPU_DEFINE`) or every network stack (`VNET_DEFINE`) was refused:
such variables lie in a linker set, and a changed set is one the tool
does not know what to do with. The kernel's linker gives the variables of
any module it loads their room, copies the first values there and takes
the room back at the unload, so a patch only has to bring them as a
module does. It does now (docs/DESIGN.md 2). What stays refused: a first
value with a pointer in it, which the linker would copy before it is
relocated, and more than the room there is for all modules together
(2048 bytes for each CPU, eight pages for each network stack).

`vars.vm` has a module whose patch counts for each CPU and each jail with
a network of its own, old jails and new ones; `ip_input()`, patched to
count its packets in the same way; a second patch that finds no room next
to the first; and ten loads and unloads, which leave no room taken.

Of the real fixes tried so far (the rounds of 14.5, 15.1 and 15.2 above)
one adds such variables, `ea5714dd3` of `stable/15` for the NMIs of AMD's
IBS, two of them. The tool takes them now and refuses the fix for the
function they are for: `nmi_handle_intr()` runs before the kernel can
hold an NMI back for a switch.

Seen on the way, in FreeBSD's own code and with any module: `dpcpu_free()`
looks at the entry behind the last one of its list of free room without
asking whether there is one, when the module that took the last bytes of
the room is unloaded after the one before it.

One check of `perthread.vm` failed in the first suite run: a switch with
two sleepers in its way told of one. The sleepers of the test module wake
ten times a second; a scan that meets one of them on a CPU leaves it on
its side and, when it has found another thread in the way, ends there
(docs/DESIGN.md 4.9). 300 switches in a loop told of one sleeper at first
in 4, and of both soon after in all 300. The script waits for that now.

The runs (in QEMU, sources of 2026-12-05):

| Run | Result |
|---|---|
| amd64: `vars.vm` on `LIVEPATCH-DEBUG` (3 CPUs) | 15 checks, passed |
| arm64: `vars.vm` on `LIVEPATCH-ARM64-DEBUG` | 15 checks, passed |
| amd64: `--suite` on `LIVEPATCH-DEBUG` (3 CPUs), with the corrected `perthread.vm` | 792 checks, passed |
| arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG` | 752 checks, passed |
| the host's tests | all pass |

### 2026-12-28: a patch that gives a structure another layout

Upstream not looked at; the code is the tool alone. A member more in a
structure moves those behind it, and the functions that read them are
changed functions to a comparison of code, like any other. `build` made a
patch of them without a word, and its code read the objects of the
running kernel by a layout they do not have. It happened in the round of
15.2: `053bec5fa` of `stable/15`, for the states of a ring of `iflib`,
took the interface away. The tool now compares the types of both builds,
which the compiler writes into the debug information, and refuses such a
patch (docs/DESIGN.md 2). `--layout-ok NAME` is for a structure whose
objects of the other layout do not get to the code, or do no harm there.

The reader of the debug information (DWARF 2 to 5, no library) gives what
`llvm-dwarfdump` gives for objects of the kernel, amd64 and arm64, and for
those of clang and gcc in each version, compressed or not. Random
structures have the layout that `offsetof` and `sizeof` of the two
compilers say (`tests/fuzz/test_fuzz_layout.py`).

Then the real fixes of the three rounds again. Those of 15.1 and 15.2
were all built anew, for amd64, without any option (two of the 83 are
those for which the tool then asks for `--per-thread`):

| Fixes | tried | build | refused for a layout | of these, down as good so far |
|---|---|---|---|---|
| 15.2 (`stable/15`) | 146 | 127 | 5 | 4 |
| 15.1 (`releng/15.1`) | 97 | 83 | 6 | 4 |

So eight fixes that were built and run in those rounds are refused now.
Three of them do no harm, and `--layout-ok` is right there. Five do, or
may, and nothing in the runs had said so: what they change was not in use
in the VM, or not across a switch.

- Harm: `3e52f5095`, `db08b9b9b` (`struct mlx5e_priv`: a member is gone,
  four behind it move) and `a70e38ecb` (`struct mlx5_special_contexts`
  grows inside `struct mlx5_core_dev`) of `stable/15`. This is from the
  code: QEMU does not have that network card. The patch of the first
  takes functions of six files in which the commit changes no line,
  because they read the members that moved, and the card's structure was
  allocated when its driver attached.
- Harm: `958de92ab` of `releng/15.1`, which takes the list of pages out of
  `struct vm_object`. Enabling is fine; a mapping of `/dev/mem` made
  under the patch and read after it was disabled panicked the kernel in
  `dev_pager_getpages()`. Tried in the VM, with `--layout-ok vm_object`.
- May do harm: `d51be7d44` of `releng/15.1`, with a new flag of a ZFS
  volume where another one was. The other is set only while the volume
  goes away.
- No harm: `15ce5ce04` and `8592efdda` of `releng/15.1`. `struct
  zvol_set_prop_int_arg` and `struct phdr_closure` live on the stack of a
  function that the patch changes, and no thread that is there is moved to
  the other code.
- No harm: `5b3379087` of `stable/15`, a flag in a hole of `struct
  bstp_port`, whose memory the bridge clears. Tried in the VM with two
  bridges and two links between them, over ports that were made before
  the patch or with it. The spanning tree saw a link go within 5 s,
  which it does not on `epair(4)` without the fix.

`662ed9948` of `releng/14.5` is one more: a member in the middle of
`struct xhci_endpoint_ext`, and each USB endpoint in use would have its
mode read from another byte. It was down as good, too; of the other
44 only this one was built again.

One check of `stale.vm` failed in the first run on arm64, and not for
anything new: `procstat -kk` was to show the stack of a sleeper, which
wakes ten times a second, and said `<running>`. `stale.vm` and
`perthread.vm` ask again now.

The runs (in QEMU, sources of 2026-12-05):

| Run | Result |
|---|---|
| amd64: `--suite` on `LIVEPATCH-DEBUG` (3 CPUs), every patch built with the new check | 792 checks, passed |
| amd64: `stale.vm` and `perthread.vm` as they are now | 182 checks, passed |
| arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG`, with the corrected `stale.vm` | 752 checks, passed |
| the host's tests | all pass |

### 2026-12-29: the stacks are read before the stop; stacks out of memory

Upstream not looked at; the code is `kernel/` alone. A switch with all
threads at once read the stack of every thread with every CPU stopped,
and did so for each of its 20 attempts. The stacks of the threads that
are off the CPUs are read before the stop now, and in the stop only those
of the threads that have run since (docs/DESIGN.md 4.3). The stop itself
stays, as the owner decided on 2026-12-17. With 1084 threads it reads 3
stacks instead of 1082, and takes 1.9 ms instead of 35 ms for a patch of
49 functions (QEMU, `LIVEPATCH-MINI`; the table is in 4.3).

**A panic on FreeBSD 14, there since `kernel/` runs on it** (2026-12-26,
release 0.4.0 included). FreeBSD 14 takes the kernel stacks of sleeping
processes out of memory when memory is short, and the scan read where they
had been. `swapped.vm` on a 14.5 kernel with the `kernel/` of 0.4.0, four
`sleep` processes out:

```
Fatal trap 12: page fault while in kernel mode
current process         = 876 (sysctl)
```

The stacks are brought back before the stop now. FreeBSD 15 and `main`
never take them out.

Found on the way, in the new code, by the tests:

- `swapped.vm` hung in a `sleep 3` during a switch thread by thread: a
  scan each second brought the same stacks back each time, and the swapper
  of FreeBSD 14 stands aside for ten seconds after each such call. A
  thread that has not run is gone by a note now.
- `stale.vm` with `unwind=0`: the thread that asks for the switch was
  found in the function. Not new in itself: a function of the switch had
  saved a register with the end of the range, which looks like a return
  address when the function there ends in a call, and the compiler now
  put it where the stop reads. Of the switch's own frames only the
  addresses they return to count now.
- `vars.vm`, new since the last suite on 14.5, needs `options VIMAGE`,
  which `MINIMAL` of 14 has not: `LIVEPATCH-DEBUG14` names it now.

Each part of the notes was taken out in turn, in the VM (the count of the
runs, the flag kept off another set's switch, the test for a thread that
has not moved) or in the harness of `tests/test_kernel_side.py`, and a
test failed each time.

The fixes of `releng/14.5` were all built again with the check of the
layouts (2026-12-28 above), for amd64. `662ed9948` stays the only one that
is refused for that alone; `a412d0c46`, which was refused for its static
data, changes a structure (`undo` of `sysv_sem.c`), too. The others end
as they did.

The runs (in QEMU, sources of 2026-12-05 and of 14.5):

| Run | Result |
|---|---|
| amd64: `--suite` on `LIVEPATCH-DEBUG` (3 CPUs), with `ahead.vm` | 820 checks, passed; `WITNESS` reported a lock order of `vtnet(4)` only |
| arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG`, with `ahead.vm` | 780 checks, passed; `WITNESS` reported lock orders of `vtnet(4)` only |
| 14.5, amd64: `--suite` on `LIVEPATCH-DEBUG14` | 820 checks, passed; no report of `WITNESS` |
| 14.5, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG14` | 780 checks, passed; `WITNESS` reported lock orders of `vtnet(4)` only |
| 14.5, amd64: `swapped.vm` | 18 checks, passed; the `kernel/` of 0.4.0 panics |
| 14.5, arm64: `swapped.vm` | 18 checks, passed |
| the host's tests | all pass |

### 2026-12-29: before release 0.4.1

Release 0.4.1 is the code of `main` after the entry above with another
version in it. The suites of `main` and of 14.5 had just run on that code.
On 15.2-RELEASE they had not run since 0.4.0, and damaged modules had been
tried on `main` for amd64 alone since a patch can change data. Both were
done with the version of the release (compiled with LLVM 21.1.8 for 15.2,
18 for the others):

| Run | Result |
|---|---|
| 15.2, amd64: `--suite` on `LIVEPATCH-DEBUG14` | 820 checks, passed; no report of `WITNESS` |
| 15.2, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG14` | 780 checks, passed; no report of `WITNESS` |
| `fuzz.vm` on the debug kernels of `main`, 15.2 and 14.5, amd64 and arm64 | 2400 damaged modules on each of the six, those of four module patches loaded in two orders: none bad, nothing left allocated |
| the host's tests | all 617 pass |

The port follows the release and installs `docs/DESIGN.uk.md` and
`docs/PUBLISHING.uk.md`, too. `tools/vmtest/port-check.sh` passed its 50
checks in the amd64 VM and in the arm64 one (15.2-STABLE).

### 2026-12-29: constants that get other numbers, and variables in a list

Upstream not looked at; the change is in the tool. The debug information
that tells the layouts of structures (2026-12-28) tells two more things
that a diff does not show well: which constants of an enumeration have
another number with the patch, because it puts one before them, and which
of the patch's own variables the kernel links into a list. `build` warns
of both (docs/DESIGN.md 2).

A warning that comes with every other patch is not read. The 146 fixes of
`stable/15` that were tried on 15.2-RELEASE were built again, for the
amd64 `GENERIC` with modules: neither of the two came once, and each of
the 146 ended as before, 127 of them as a patch. One fix adds a constant,
behind the others (`fc497d31b`), and none brings a callout or a task.
`d968370b5` gives a macro another number, `RTPROT_MRT` 10 instead of 1:
that shows in the diff only.

So a patch was made that has both. It puts `SPLICE_PAUSED` in the middle
of `enum so_splice_state` of `sys/socketvar.h`, and a callout and a task
into `uipc_socket.c`:

```
warning: the patch brings 'so_listen_callout', which the kernel can link
  into a list of its own (struct callout): ...
warning: the patch brings 'so_listen_task', which the kernel can link into
  a list of its own (struct task): ...
warning: constants of enum so_splice_state have other numbers in the new
  code of uipc_socket.c: SPLICE_QUEUED 3 (was 2), SPLICE_RUNNING 4 (was 3),
  SPLICE_CLOSING 5 (was 4) and 2 more.  ...
```

The patch reaches 304 objects, and the callout and the task are told by
the names of their links only. `SPLICE_IDLE`, which stands before the new
constant, is not named.

The host's tests all pass (624); `test_layout.py` and
`test_fuzz_layout.py` have the new ones, for both architectures, DWARF 2,
4 and 5, and gcc.

### 2026-12-29: functions that go on in another one before they make a frame

Upstream not looked at; the code is `kernel/`. The entry of 2026-12-28
on functions that test something first left those that leave by a jump:
a test, and then the call that the function ends in, which a compiler
makes a jump. The scan could not say that a call of such a function has
a frame (docs/DESIGN.md 4.12). The stack is as its caller left it at the
jump, so the function that it leads to answers the call, and
`livepatch_entry_framed()` looks at that one in the same way, eight
functions at most. On amd64 `in` and `out` are read, too: a driver asks
its device before it makes a frame. The C code of `kernel/` was compiled
on the host and asked about every function of the kernels:

| Kernel | Functions that call others | Not known to have a frame before | Now |
|---|---|---|---|
| amd64 `LIVEPATCH-MINI` | 12554 | 188 (1.5%) | 63 (0.5%) |
| arm64 `LIVEPATCH-ARM64` | 16968 | 186 (1.1%) | 35 (0.2%) |
| amd64 `GENERIC` of 15.2 | 28398 | 351 (1.2%) | 120 (0.4%) |
| arm64 `LIVEPATCH-ARM64-DEBUG14` on 15.2 | 17875 | 245 (1.4%) | 46 (0.3%) |

Of the functions that leave by a jump, at most 3 (amd64) and 7 (arm64)
have to be looked at. What is left jumps through a pointer, is assembly
or divides.

`tests/fuzz/test_fuzz_frames.py` puts functions that jump to each other
together at random, some behind an entry of a procedure linkage table,
some with a patch's jump over their first bytes, and finds six mistakes
that are put into the code.

`stale.vm` has functions that jump on, written by hand, next to those of
2026-12-28: a call that is over, seen by the frames alone; a sleeper
below one, seen by the code that called; and a call under way, which
must keep the set out. The runs (in QEMU, sources of 2026-12-05 and
of 14.5):

| Run | Result |
|---|---|
| amd64: the new `stale.vm` on a `LIVEPATCH-DEBUG` that follows no jump out of a function | failed at the first new sleeper, refused as busy, as it must |
| amd64: `--suite` on `LIVEPATCH-DEBUG` (3 CPUs) | 833 checks, passed; `WITNESS` reported a lock order of `vtnet(4)` only |
| arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG` | 793 checks, passed; `WITNESS` reported lock orders of `vtnet(4)` only |
| 14.5, amd64: `stale.vm` and `swapped.vm` on `LIVEPATCH-DEBUG14` | 80 checks, passed |
| 14.5, arm64: `stale.vm` and `swapped.vm` on `LIVEPATCH-ARM64-DEBUG14` | 80 checks, passed |
| the host's tests | all 626 pass |

### 2026-12-29: before release 0.4.2

Release 0.4.2 is the code of `main` after the entry above with another
version in it. The suites of `main` had just run on that code. Those of
15.2-RELEASE and 14.5 and the damaged modules were done with the version
of the release (compiled with LLVM 21.1.8 for 15.2, 18 for the others),
three virtual machines at a time on 4 CPUs:

| Run | Result |
|---|---|
| 15.2, amd64: `--suite` on `LIVEPATCH-DEBUG14` | 833 checks, passed; no report of `WITNESS` |
| 15.2, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG14` | `ahead.vm` failed (below); with the script corrected 793 checks, passed; no report of `WITNESS` |
| 14.5, amd64: `--suite` on `LIVEPATCH-DEBUG14` | 833 checks, passed; no report of `WITNESS` |
| 14.5, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG14` | 793 checks, passed; `WITNESS` reported a lock of `vtnet(4)` only, held while its input configures an IPv6 address |
| `ahead.vm` as corrected on the debug kernels of `main`, amd64 and arm64 | 29 checks each, passed |
| `fuzz.vm` on the debug kernels of `main`, 15.2 and 14.5, amd64 and arm64 | 2400 damaged modules on each of the six: none bad, nothing left allocated |
| the host's tests | all 627 pass |

The suite on 15.2, arm64, failed the first time, in `ahead.vm`:

```
livepatch: nanosleep_edom: process 4453 (sysctl) kept the process lock
sysctl: kern.patch.nanosleep_edom.enable=1: Device busy
```

A stop that catches another CPU with the lock of a process cannot read the
stacks of that process and is made again, up to 20 times by default. The
script allows one attempt there, to show that one is enough, so a lock
held at that moment is an error. The same code passed in every run
before. The script now starts such an attempt over when the kernel names
the lock, and takes a second stop for the first where there are more
attempts.

The port follows the release. `tools/vmtest/port-check.sh` passed its 50
checks in the amd64 VM and in the arm64 one (15.2-STABLE).

### 2026-12-30: the next fixes of stable/15 on 15.2-RELEASE

`releng/15.2` still has no fix after the release. `stable/15` has 39 more
commits under `sys/` since those of 2026-12-27. One corrects a commit that
15.2 does not have; the other 38 were tried as before, each as one patch
for a 15.2 kernel without debug options (`GENERIC`, `options LIVEPATCH`,
its modules, amd64, LLVM 21.1.8), with the tool of 0.4.2:

| Fixes | |
|---|---|
| 25 | build as they are: `ena`, `ipfw` and its NAT, `ng_ubt`, firmware(9), `ffs`, `msdosfs`, IPv6 routes of a socket, and 15 for LinuxKPI and its 802.11. One needs two older fixes in the same patch |
| 10 | have no code in this kernel: headers that only drivers outside FreeBSD's tree use, a header of userland, arm64 |
| 2 | move or remove a `SYSINIT` of LinuxKPI, which has run already; refused |
| 1 | only adds a function, for a driver that comes later |

**Names that mean the module.** That last one, of `lindebugfs`, brings a
table with `.owner = THIS_MODULE`, and `build` said that the patch would
not load, as `__this_linker_file` is in no symbol table. It does load: the
linker of modules gives this name a value of its own in each file, and in
the patch that is the patch. The ends of a linker set are such names, too,
and there `build` said nothing. With a patch for `linux64_elf_modevent()`,
which registers the ioctl handlers of `linux64.ko` with `SET_FOREACH()`,
the module registered none of its 17 when it was loaded; with this change
it registers all. Both kinds mean the module of the function now
(docs/DESIGN.md 4.8). A set of the kernel in new code of the kernel was
right, unless the patch brings a sysctl or a per-CPU or per-vnet variable,
and so a set of that name: that is put right, too. No fix of this round or
of the earlier ones had come to harm by any of it.
`THIS_MODULE` in the *code* of a module is no pointer on amd64, patch or
not: the instruction has 32 bits for it, the linker does not check them
(`elf_machdep.c`), and a linker file is not in the upper 2 GB. LinuxKPI
only passes it on.

**What two of the fixes prevent.** Without the fix for the log of `ipfw`
a rule with a comment of 70 characters and `logdst rtsock` panics the
kernel at the first packet (`stack buffer overflow detected`, in
`rtsock_msg_mbuf()`); without the one for `msdosfs`, so does the mount of
a file system whose root directory cannot be read (a page fault in
`msdosfs_mount()`). With the patch enabled the comment is cut to 63
characters, and the mount fails with an error.

**A module that cannot be unloaded.** `kldunload virtio_p9fs` panics 15.2
without any patch: `VIRTIO_DRIVER_MODULE()` registers the driver for two
buses, so its handler runs twice and destroys the UMA zones of `p9fs`
twice. The runs leave that module alone. `main` has the fix since
2026-05-07 (`3fe5069ce2bf`, `1ed2ef42e017`); `stable/15` and `stable/14` do
not. The release images of 15.2, 14.5 and 14.4 panic; 14.3 has no such
module. The owner reported it as
[bug 302730](https://bugs.freebsd.org/bugzilla/show_bug.cgi?id=302730); the
text is in [drafts/virtio_p9fs-report.md](drafts/virtio_p9fs-report.md).

The runs (in QEMU), with the work of the rounds before and `ena`, `ng_ubt`,
the modules of LinuxKPI, NAT with redirects, rule logs and `ffs` reloads
added to it. QEMU has no `ena`, Wi-Fi or Bluetooth device for these
drivers and no PCI device that one of LinuxKPI takes, and nothing there
asks for a firmware file. So the fixes for them were loaded, enabled and
carried over reloads of their modules, but not executed. The cumulative
patch of the third line is by the tool and for the `kernel/` of this
change, the others by the tool of 0.4.2:

| Run (15.2 for amd64, without debug options) | Result |
|---|---|
| each fix alone | 25 good |
| fixes that do not change the same functions, together | 16 enabled at the same time under work; 9 refused with the name of a function that was patched already |
| one cumulative patch, 150 patches, 226 functions, 29 modules | replaced eight patches in one switch; the modules of Linux unloaded and loaded again under it; disabled and unloaded. Without the two for `kqueue_scan()`, as before |
| the same thread by thread, 152 patches, 228 functions | the same, with those two |

And those of the changed `kernel/` and tool (the kernels with `INVARIANTS`
and `WITNESS`):

| Run | Result |
|---|---|
| 14.5, amd64: `own.vm` with the tool of 0.4.2 | fails, as it must: the module's sets are empty and its file is another one; the kernel has 1 sysctl instead of 2040 |
| 14.5, amd64: `--suite` on `LIVEPATCH-DEBUG14`, with `own.vm` | 841 checks, passed; no report of `WITNESS` |
| 15.2, amd64: `--suite` on `LIVEPATCH-DEBUG14` | 839 checks, passed, with `own.vm` before the kernel's sets were in it; then the whole `own.vm`, passed; no report of `WITNESS` |
| 15.2, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG14` | 801 checks, passed; no report of `WITNESS` |
| 15.2, amd64 and arm64: `fuzz.vm` on the same two | 2400 damaged modules on each: none bad, nothing left allocated |
| `linux64.ko`, `ibcore.ko` and `lindebugfs.ko` of 15.2 with such patches | loaded and patched; the 17 handlers above |
| the host's tests | all 634 pass |

### 2026-12-30: the fix for virtio_p9fs.ko as a live patch

The fix of `main` for the panic of bug 302730 (`3fe5069ce2bf`) changes the
handler of the module's events: it counts how often it was called for a
load, in a new static variable, and undoes the work once. It builds as it
is for `virtio_p9fs.ko` of 15.2 (amd64, no debug options, LLVM 21.1.8). In a
VM with a directory of the host as a virtio-9p device:

| Order | Result |
|---|---|
| the patch, then the module | loaded, a file read through a mount and unloaded, twice in a row; then the patch disabled and unloaded; no panic |
| the module, then the patch | the unload does not panic, but nothing is undone: the count goes from 0 to -2. The module loads again and cannot mount (`Invalid argument`), because the transport is not registered when the count is not 0 |
| the module, then a patch that also answers `MOD_QUIESCE` with `EBUSY` while the count is 0 | `kldunload` says `Device busy`; the mount goes on working |
| that patch, then the module | as in the first line, twice in a row |

A hook that sets the count to 2 would not put the second case right: the old
code has put the transport into its list twice, which makes the list a
circle (by the macros of `queue(3)`), and has lost the first set of UMA
zones. So a live patch for this panic is the third one: it keeps a module
that the old code has loaded, and lets one that is loaded later come and
go. `kldunload -f` does not heed the answer, and gets the second line. 14.5
has the same code; the patches were not run there.

The tool said nothing of this. `build` now warns of a changed function that
the kernel calls once for what comes (docs/DESIGN.md 2). Over the 1649
objects of 15.2 that the fixes so far were built from it knows 475 such
functions by name, and of the 155 fixes that became a patch of their own
three change one: the `probe` of `ng_ubt`, the handler of `sysvmsg` and
those of `nfscommon` and `nfsd`. In that last fix the handler makes a UMA
zone for reply pages, and the rest goes the old way without it (read in the
fix, not measured): on a kernel with NFS in it the live patch is enabled and
the pages come from where they came before, which the warning now hints at.

### 2026-12-30: the suites on today's `main` of FreeBSD

`kernel/` has changed since the last run on `main` (docs/DESIGN.md 4.8,
4.12), and so has `main`: `c0995eeb0`, whose compiler is LLVM 21.1.8. The
tool and `kernel/` are those of the entries above, the kernels have
`INVARIANTS` and `WITNESS`, all in QEMU:

| Run | Result |
|---|---|
| amd64: `--suite` on `LIVEPATCH-DEBUG` | 842 checks, passed |
| arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG` | 802 checks, passed |
| amd64: `fuzz.vm` on `LIVEPATCH-DEBUG` | 2400 damaged modules: none bad, nothing left allocated |

Nothing had to be changed for it. `WITNESS` reports only what vtnet(4) does
under its locks, as before: when it starts, and on arm64 also when a router
advertisement of IPv6 comes in.

### 2026-12-30: patches that add members to a structure

`build --keep-layout NAME` (docs/DESIGN.md 2, 4.7) keeps the members that a
patch adds beside the objects that are there. The 13 fixes that were refused
for a structure, of the 326 tried on 15.1, 15.2 and 14.5, were built again
with it (amd64). Eight are live patches now, from the diffs as they are:

| Fix | Member | In a VM |
|---|---|---|
| 15.1: `46f7b5a64`, 2697 objects of the kernel and six modules | `p_execblock` of `struct proc` | enabled at once while two loops started programs and two others read `/proc/PID/map` and asked `procstat(1)` for the maps and the environment of their processes; off and on again ten times under the same load, each at the first try; 994 members went with the memory of their processes; `truss -f` works |
| 15.1: `d51be7d44`, `zfs.ko` | `zso_opening` of `struct zvol_state_os` | a volume that was there is read; 15 volumes made, read by two at once, renamed and destroyed; 116 rollbacks of a snapshot under 315 opens of the volume, which is where the flag is set, with the patch disabled and enabled in between; the member is gone when the volume is |
| 15.2: `5b3379087`, `if_bridge.ko` | `bp_media_stale` of `struct bstp_port` | a bridge that was there: its port goes down and comes up with the patch and after it; 20 bridges made and destroyed with it, 20 members gone |
| 15.2: `053bec5fa` | `ifc_active_reset_flags` of `struct iflib_ctx` | `em0`, which died after the first `ifconfig down` when the patch gave the structure another layout: 20 resets with another MTU each, the link up again; detached (the member is gone) and attached with the patch, and up after it, too |
| 15.2: `3e52f5095`, `db08b9b9b`, `mlx5en` | none: `cclk` of `struct mlx5e_priv` stays, which the fixes take out | loaded, enabled, disabled; no such card in QEMU |
| 15.2: `a70e38ecb`, `mlx5en`, `mlx5` | `terminate_scatter_list_mkey` of `struct mlx5_special_contexts` | the same; for a card that is there it needs a callback (docs/DESIGN.md 2) |
| 14.5: `662ed9948` | `trb_toggle_reset` of `struct xhci_endpoint_ext` | a USB disk that was there is read before, with and after the patch, and through eight resets of the device |

No member was lost in any of them (`kern.patch.member_lost`). Two of the
other five are for `--layout-ok` (their structures live on the stack), and
three change what the data mean: the numbers in the undo records of
semaphores get another size (15.1 and 14.5), and an object of the VM loses
its list of pages. A live patch cannot make old data out of new.

The first run of `keep.vm` found that members stayed when their objects
were freed. The code was right and the tree was not: its `uma_core.c` and
`vm_kern.c` still had the hooks of the version before, which do not say how
much memory goes, and `apply.sh` took them for the new ones. It compares them
now, and refuses such a tree.

Another mistake was found by reading, after these runs: code of a patch
that is disabled, called through an address that something has kept, would
have panicked on its first use of a member. It gets memory that nobody
keeps now, and the use is counted. The harness of the shadow table makes
such uses (`tests/fuzz/test_fuzz_shadow.py`).

The suites with `keep.vm`, all in QEMU, the kernels with `INVARIANTS` and
`WITNESS`:

| Run | Result |
|---|---|
| `main`, amd64: `--suite` on `LIVEPATCH-DEBUG` | 863 checks, passed; then `keep.vm` with the last change, passed (23 checks) |
| 14.5, amd64: `--suite` on `LIVEPATCH-DEBUG14` | 863 checks, passed; then `keep.vm` with the last change, passed (23 checks) |
| `main`, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG`, with the last change | 823 checks, passed |
| `main`, amd64: `fuzz.vm` on `LIVEPATCH-DEBUG`, with the last change | 3600 damaged modules: none that should have been refused was taken, none stayed loaded, no panic; the checks after them passed |
| the host's tests | 597 tests and 74 fuzz tests, passed |

### 2026-12-30: `trap()`, `nmi_handle_intr()` and `mca_intr()` can be patched

What asks whether a switch is being made was in these functions, so a patch
for one of them was refused: an NMI would have gone through its entry while
the CPUs were stopped and the jump was written. The question is a function
of its own now, before each of them (docs/DESIGN.md 4.11).
`nmi-bodies.patch` changes all three, and `nmi-bodies.vm` switches it under
the NMIs and machine checks that QEMU sends, up to 400 and 200 a second. On
14.5 (`LIVEPATCH-DEBUG14`), where an NMI comes through `trap()`:

| | |
|---|---|
| NMIs that went through the new code while the patch was enabled | all 200 |
| on and off 100 times, programs starting all the time | 28705 traps and 4381 NMIs in the new code, 33 NMIs put off and sent again |
| disabled | the new code sees no trap and no NMI any more |
| 400 switches under machine checks | 94 in the new code, 4 put off and handled after the switch |
| thread by thread, on and off 50 times | 31264 traps and 4995 NMIs in the new code |

`ea5714dd3` of `stable/15` was the only one of the 184 fixes built for 15.2
that was refused for this reason. It is a live patch now, from its diff as
it is: `nmi_handle_intr()` with new per-CPU variables and a sysctl,
`cpuctl_do_msr()` and the handler of the module's events in `cpuctl.ko`. In
the VM NMIs and reads and writes of MSRs went through it, `cpuctl.ko` came
and went under it, and it was switched 120 times under NMIs. What the fix is
for, the NMIs of a processor's instruction sampling, QEMU does not have.

The suites with `nmi-bodies.vm`, both in QEMU, the kernels with `INVARIANTS`
and `WITNESS`:

| Run | Result |
|---|---|
| `main`, amd64: `--suite` on `LIVEPATCH-DEBUG` | 882 checks, passed |
| 14.5, amd64: `--suite` on `LIVEPATCH-DEBUG14` | 882 checks, passed |

15.2 got the new diffs, too, for the fix above. arm64 has no such functions
and was not run again.

### 2026-12-30: drivers with other methods

A fix that gives a driver a method, or takes one away, changes the size of
the table of its methods and was refused for that, with `--change-data` too.
The patch brings the new table now, and the kernel turns the pointer of the
class to it and has the class, and those that inherit from it, look for
their methods again (docs/DESIGN.md 4.14). An entry that would become that
of another method is no longer written in place either: `kobj(9)` reads it
in two steps without a lock.

`methods.vm` gives two classes of the test module, one inheriting from the
other, a method and takes one away: 100 switches while three threads look
for the methods all the time, 20 thread by thread, a thread that sleeps
with an entry of the patch in its hand; then it takes `bus_child_pnpinfo`
from the PCI buses of the kernel and gives it back, 50 times. Its first
runs found that the kernel let a patch be unloaded while such a thread was
there, and panicked: the entries were counted when the patch met the
module, before the relocations of the table were applied, when each of
them looks like the end. They are counted afterwards now.

The fix that was refused for this reason, of `snd_uaudio.ko`, for 14.5
(`33e3dd9d5`) and for 15.1 (`cc642c826`), is a live patch, from its diff
as it is, with the changes of the other sound drivers in it. In the VM,
with the USB sound card of QEMU, sound was played before it, under it and
after it, and it was switched on and off 60 times while sound was played,
on both; no switch was refused and no write to `/dev/dsp` failed. What is
left of the fixes that were refused is in TODO.md ("Limits").

The suites with `methods.vm`, all in QEMU, the kernels with `INVARIANTS` and
`WITNESS`:

| Run | Result |
|---|---|
| `main`, amd64: `--suite` on `LIVEPATCH-DEBUG` | 910 checks, passed |
| `main`, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG` | 851 checks, passed |
| 14.5, amd64: `--suite` and `swapped.vm` on `LIVEPATCH-DEBUG14` | 910 and 18 checks, passed |
| `main`, amd64: `fuzz.vm` on `LIVEPATCH-DEBUG` | 2700 damaged modules, 300 of them of a patch with a new table of methods: none bad, nothing left allocated |

### 2026-12-30: hooks that refuse, code that gcc moved, the data of a module

Five small limits of the plan in TODO.md ("Limits", step 3) are gone:

- `build` warns of a macro that has another value with the patch
  (`kpb/macros.py`).
- A hook for a module can refuse (`--obj-check`, `--obj-cancel`), and all of
  them are given the module (docs/DESIGN.md 4.8). `objhooks.vm` has one
  refuse the switch and another refuse the load of the module.
- A switch sees a thread in `foo.cold`, the part of a function that gcc
  lays elsewhere. The clang of these kernels makes none, so `cold.vm` uses a
  function of the test module written by hand in the shape gcc gives it
  (`kpbmod_cold.c`), with a thread asleep in the part that was moved.
- The build of a module is told by its data too, so a module built with
  another first value of a variable is refused.
- A patch that the loader loads and `sysctl.conf` enables is in force when
  the system is up (`preload.vm`). In a second boot the loader also brings
  a copy that names another kernel, as there is one after an update: it
  stays out, and the boot goes on.

The runs, all in QEMU, the kernels with `INVARIANTS` and `WITNESS`:

| Run | Result |
|---|---|
| `main`, amd64: `--suite` on `LIVEPATCH-DEBUG` | 951 checks, passed |
| 14.5, amd64: `--suite` and `swapped.vm` on `LIVEPATCH-DEBUG14` | 951 and 18 checks, passed |

arm64 and `fuzz.vm` were run with the next change in as well (the states of
a patch).

### 2026-12-30: a state that one patch hands to the next; the compiler in a snapshot

Step 4 of the plan in TODO.md ("Limits"), and with it the last of it.

**States.** A cumulative patch replaces the ones before it, but what their
hooks have changed outside their code stays: a limit that was raised, memory
that was laid out in another way. A patch can give such a change a name and
a version now (`build --state NAME[=VERSION]`), as `klp_state` of Linux
does, and `kernel/` holds the next one to it (docs/DESIGN.md 4.6).
`state.vm` raises `kern.maxprocperuid` with a patch and

- replaces it by a second version, thread by thread and over a thread that
  sleeps in the old code: turned back, the limit is the first patch's
  again; done, it is the second's;
- goes back to the first version, which is refused, as is a cumulative
  patch that does not know the state and a second patch with the same one;
- disables the second patch, which gives the kernel its own limit back: the
  value from before the first patch, which the first has handed over.

FreeBSD 14 found a header that was missing in `kern_livepatch.c`
(`<sys/limits.h>`; on 15 another one brings it).

**The compiler.** `snapshot --compiler` on a kernel of 15.2-RELEASE
(`GENERIC` with `options LIVEPATCH` and 48 modules, built by LLVM 21 of the
cloud host, not in meta mode), the build directory moved away and the
archive unpacked in its place by `bsdtar`, `buildenv` with LLVM 18:

| Step | Result |
|---|---|
| `snapshot --compiler` | 5263 files, 739.8 MB, 296 of them of the compiler (clang, 15 shared libraries, its headers) |
| the eight patch modules of `state.vm`, `hostname.vm` and `replace.vm` | "compiler of the snapshot: …/kpb-compiler/bin/clang"; byte for byte the ones of the whole directory with LLVM 21 |
| the same without the directory `kpb-compiler` | "compiler mismatch: kernel built with clang 21.1.8, current compiler is 'Ubuntu clang version 18.1.3 (1ubuntu1)'" |

FreeBSD's own compiler was taken along in the VM (15.2-RELEASE, `cc` is
clang 21.1.8 with `libprivateclang.so.21` and `libprivatellvm.so.21`): 294
files, 153 MB. The copy writes the same object as `cc` and the same
`.comment`, finds its headers in the copy, and goes on doing so when `cc`,
`/usr/lib/clang` and the libraries of the base system are moved away (all
but `libtinfow`, which `/bin/sh` loads).

Not tested: a snapshot with its compiler on an older or newer release than
the one of the build, and in a `make release`.

The suites with both steps, all in QEMU, the kernels of `main` and 14.5 with
`INVARIANTS` and `WITNESS`:

| Run | Result |
|---|---|
| `main`, amd64: `--suite` on `LIVEPATCH-DEBUG` | 978 checks, passed |
| `main`, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG` | 919 checks, passed |
| 14.5, amd64: `--suite` on `LIVEPATCH-DEBUG14` | 978 checks, passed |
| `main`, amd64: `fuzz.vm` on `LIVEPATCH-DEBUG` | 2700 damaged modules, 300 of them of a patch with states: none bad, nothing left allocated |

### 2026-12-31: before release 0.5.0

Release 0.5.0 is the code of `main` after the entry above with another
version in it. The suites of `main` and of 14.5 for amd64 had just run on
that code; these came after it, three virtual machines at a time on 4 CPUs
(15.2 compiled with LLVM 21.1.8, the others with 18):

| Run | Result |
|---|---|
| 15.2, amd64: `--suite` on `LIVEPATCH-DEBUG14` | 978 checks, passed; no report of `WITNESS` |
| 15.2, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG14` | 919 checks, passed; no report of `WITNESS` |
| 14.5, arm64: `--suite` on `LIVEPATCH-ARM64-DEBUG14` | 919 checks, passed; `WITNESS` reported a lock of `vtnet(4)` only, as before 0.4.2 |
| 15.2, amd64 and arm64: `fuzz.vm` on the same kernels | 2700 damaged modules on each: none bad, nothing left allocated |
| the suite of 0.4.2 on a kernel with the `kernel/` of 0.4.2 (an older `main`, amd64, `LIVEPATCH-DEBUG`), its patches built by the tool of 0.5.0 | 833 checks, passed |
| the host's tests | all 716 pass |

The run on the older kernel is for those who take the new tool first. Its
hooks for modules are those of 0.4.2, without an argument; `build` warns of
them and goes on. The other way round, `kernel/apply.sh` of 0.5.0 on a tree
with the `kernel/` of 0.4.2 stops at `sys/kern/link_elf_obj.c` and asks for
the file as FreeBSD has it.

The port follows the release. `tools/vmtest/port-check.sh` passed its 50
checks in the amd64 VM and in the arm64 one (15.2-STABLE).

After the release `fuzz.vm` ran on the kernels that were left, `main` for
arm64 (`LIVEPATCH-ARM64-DEBUG`) and 14.5 for amd64 and arm64
(`LIVEPATCH-DEBUG14`, `LIVEPATCH-ARM64-DEBUG14`): 2700 damaged modules on
each, none bad, nothing left allocated. With that it has passed with the
code of 0.5.0 on `main`, 15.2 and 14.5 for both architectures.
