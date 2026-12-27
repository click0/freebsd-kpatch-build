# Review of the FreeBSD kernel live-patching work (D59491 / `gsoc-livepatch`)

[Українською](ANALYSIS.uk.md)

Author of the reviewed work and of the idea: **Federico Angelilli**
([FreeBSD Google Summer of Code 2026](https://wiki.freebsd.org/SummerOfCode2026Projects), "Live-patching for the FreeBSD kernel",
Phabricator [D59491](https://reviews.freebsd.org/D59491)).
This review is an independent reading of public code; it is meant as
constructive input, not as a verdict on a work in progress that its author
already marks "WIP, do not merge".

Reviewer: Vladyslav V. Prodan (github.com/click0), 2026-12-04.

## 1. What was reviewed

| Snapshot | Where | Commit | Date |
|---|---|---|---|
| Phabricator review | [D59491](https://reviews.freebsd.org/D59491), "kpatch: Add kernel live-patching subsystem", Diff 186144 | same code as branch `kpatch-backup` | 2026-09-07 |
| Phabricator snapshot | `fedang/freebsd-src` branch `kpatch-backup` | `ff759c7605d1` | 2026-09-08 |
| Latest work | `fedang/freebsd-src` branch `gsoc-livepatch` | `4754573dd974` | 2026-10-29 |

Line numbers below refer to these commits. `D59491` = `kpatch-backup`,
`branch` = `gsoc-livepatch`.

## 2. Design in one page

**Patch module.** A patch is an ordinary kld (`.ko`). It carries a
`kpatch_info` record (`struct kpatch_metadata`, `sys/sys/kpatch.h`) with the
GNU build-id of the kernel it was built for, a list of *sets* (a set is what
gets enabled and disabled as one unit), each with functions to replace
(`old_sym`, `sympos`, `new_addr`), and a table of *private relocations* for
references to static kernel symbols.

**Build side.** The patch author writes the replacement functions by hand in
C and describes them with the macros of `tools/tools/buildpatch/buildpatch.h`
(`PATCH_DECLARE`, `PATCH_FUNC`, `PATCH_RELOC`). `share/mk/buildpatch.mk`
builds the module with `bsd.kmod.mk` and runs `buildpatch(8)`, which converts
the `.buildpatch.*` records into `.kpatch.*` sections, reads the build-id from
`kernel.full`, and marks symbols that must resolve to static kernel symbols
with a new section index `SHN_FREEBSD_KPATCH` (`SHN_LOOS + 1`).

**Load side.** `link_elf_obj.c` calls `kpatch_detect()` after the module's
local relocations have been applied and before external ones, so the metadata
pointers are already valid when `elf_obj_lookup()` meets a
`SHN_FREEBSD_KPATCH` symbol and asks `kpatch_lookup_elf()` to resolve it by
name and position in the kernel's full symbol table. After the module's
SYSINITs, `kpatch_register()` resolves target functions and creates
`kern.patch.<set>.{enable,syms,file}` and `kern.patch.trampolines`.

**Patching, D59491.** `sysctl kern.patch.<set>.enable=1` runs an
`smp_rendezvous()`: every CPU checks its own stack, the initiating CPU walks
all threads of all processes, and if no return address lies inside a function
being replaced, the initiating CPU overwrites the first 5 bytes of each old
function with `jmp rel32` to the new one; the teardown runs `wbinvd`.

**Patching, branch (per-task consistency, WIP).** Instead of a `jmp`, the
first byte (`push %rbp`, required by `kpatch_func_validate()`) becomes `int3`.
`exception.S` calls `kpatch_trap_handler()` for kernel `#BP`; a thread whose
`td_kpatch_mask` has the set's bit is redirected to the new function, any
other thread gets `push %rbp` emulated and continues in the old code. The
mask is refreshed on syscall return and thread creation. A kernel thread to
migrate the remaining threads is a stub.

The overall direction (build-id binding, declarative metadata, private
relocations through the regular linker, sysctl control, callbacks, and the
move to a per-task model like Linux livepatch) is sound. The findings below
are about correctness and robustness of the current code.

## 3. Findings

Severity: **High**: can crash the kernel or apply a patch wrongly;
**Medium**: wrong behaviour or a resource leak under realistic use;
**Low**: edge cases, robustness; **Info**: remarks.

### 3.1 D59491 (`jmp` trampoline, stop-the-world check)

**A1. High: threads can resume inside the 5 overwritten bytes.**
`kpatch_install_trampoline()` (`kpatch_machdep.c:41-56`, D59491) replaces
5 bytes that normally hold several instructions (`push %rbp` 1 byte,
`mov %rsp,%rbp` 3 bytes, then 1 byte of the next instruction). A thread
preempted at `F+1` or `F+4`, or a CPU interrupted there by the rendezvous IPI
itself, resumes after the patch into the middle of `jmp rel32` and executes
the displacement bytes as code. The stack check cannot see this: `stack_save()`
and `stack_save_td()` (`sys/x86/x86/stack_machdep.c`, `stack_capture()`) only
follow frame-pointer return addresses. The program counter of the innermost,
interrupted function lives in the trap frame and is never inspected.
*Suggestion:* make the patch site a single instruction. Building the kernel
with `-fpatchable-function-entry=5` gives every function a 5-byte NOP at entry
that can be swapped for `jmp` atomically, which is also the cleanest base for
the per-task model. Otherwise, check the interrupted PCs of all threads and
CPUs, i.e. the trap frames, against `[F, F+5)`.

**A2. High: disabling a patch and unloading the module can lead to a
use-after-free.** `kpatch_check_stack()` (`kern_kpatch.c:340-353`, D59491)
compares stacks only with the *old* function ranges, for enabling and for
disabling alike (`kpatch_set_disable()` → `kpatch_rendezvous(set,
kpatch_func_rollback)`, line 564). A thread sleeping inside a *replacement*
function is not noticed. Disable succeeds, and `kpatch_unregister()` only
refuses unload while a set is `enabled`, so `kldunload` frees the text that
the thread later returns into. *Suggestion:* record the sizes of the new
functions in the metadata, check them on disable, and keep the module
referenced until no thread can still be executing its code.

**A3. High: conflicts with DTrace FBT and kinst.** FBT on amd64 patches the
first byte of a function (`push %rbp` → `int3`) and writes the saved byte back
when the probe is disabled (`sys/cddl/dev/fbt/x86/fbt_isa.c`). kinst patches
arbitrary instructions. Nothing coordinates these writers with kpatch. If FBT
probes for the kernel were created before the patch (any earlier `dtrace -l`
does that), enabling an entry probe puts `0xcc` over the `jmp` opcode. FBT
then emulates `push %rbp` and resumes at `F+1`, in the middle of the
displacement. A kinst probe on `F+1`..`F+4` corrupts the displacement. In the
branch the effect is milder but still wrong: disabling an FBT probe restores
`0x55` over kpatch's `int3` and silently deactivates the patch while
`kern.patch.<set>.enable` still reads 1. *Suggestion:* a small "text owner"
registry shared by FBT, kinst and kpatch. Refuse to patch functions with
probes, and make the providers skip patched functions.

**A4. Medium: long stop-the-world window and a global lock override.**
`kpatch_check_allproc()` (`kern_kpatch.c:358-384`, D59491) runs in the
rendezvous setup with interrupts disabled on every CPU and walks every thread
of every process. It also sets `scheduler_stopped = true` to silence lock
assertions (lines 366-367), which changes lock semantics system-wide for the
duration. On machines with tens of thousands of threads this freezes all CPUs
for a long time. *Suggestion:* do the walk before the rendezvous with proper
locking and only re-validate inside it, or, better, the per-task model.

**A5. Medium: `wbinvd` is not needed and is expensive.**
`kpatch_flush_icache()` runs `wbinvd` on every CPU (`kpatch_machdep.c:65-68`
D59491, `79-82` branch). On x86, cross-modifying code requires a serializing
event on each CPU, which the `iret` at the end of the rendezvous IPI already
provides. Writing back and invalidating all caches with interrupts disabled
costs a lot on large-cache servers and traps to the hypervisor in VMs.
*Suggestion:* remove it, or use `cpuid`/`serialize` where an explicit
serialization is wanted.

**A6. Low: functions that are always on some stack can never be patched.**
Without a retry or transition mechanism (the scheduler, sleepqueues, idle
loops, long-lived kernel threads), the enable returns `EBUSY` forever. The
per-task work addresses this.

### 3.2 Branch `gsoc-livepatch` (per-task consistency, WIP)

**B1. High: no FRED path.** `kpatch_trap_handler()` is reached only from
the IDT entry (`exception.S:266-272`, `alltraps`). With FRED event delivery,
a kernel `#BP` goes to `trap_fred_k()` → `trap_fred_handle_k_exc()`
(`trap.c:1739`, `case IDT_BP` at line 1768) → `kdb_trap()` or panic. On a
CPU with FRED enabled, the first call of any patched function is fatal.
*Suggestion:* call the hook from `trap_fred_handle_k_exc()` as well.

**B2. High: the trap handler reads a red-black tree that is modified
concurrently.** `kpatch_func_find()` (`kern_kpatch.c:861-869`) runs
`RB_FIND` on `kpatch_syms` from the `#BP` handler on any CPU without a lock.
`kpatch_set_enable()` modifies the same tree with `RB_INSERT` under
`kpatch_sx` only (line 520), outside the rendezvous, while other CPUs may be
trapping on already-enabled sets. A lookup during rebalancing can miss. The
trap then falls through to DTrace and `trap()`, which ends in a panic.
`RB_REMOVE` on disable has the same problem. *Suggestion:* change the lookup
structure only inside the rendezvous action, or publish it in an
SMR/epoch-protected form.

**B3. High: only functions that start with `push %rbp` qualify.**
`kpatch_func_validate()` requires `insn[0] == 0x55`
(`kpatch_machdep.c:32`). clang shrink-wraps by default at `-O2`: a function
with an early-exit fast path sets up its frame later, so its first
instruction is something else. This repository's tests show it with clang 18
and the amd64 kernel flags (`-O2 -fno-omit-frame-pointer
-mno-omit-leaf-frame-pointer`, `sys/conf/Makefile.amd64:35`): `demo_handler`
in `tests/fixtures/orig/kern_demo.c` starts with `incl` and is rejected.
Security fixes often land in exactly such functions, and FBT entry probes
have the same blind spot. *Suggestion:* `-fpatchable-function-entry=5`
(see A1). Until then, building with `-mllvm -enable-shrink-wrap=false` makes
every function eligible, at some cost in speed. Measured on
`GENERIC-NODEBUG` from the branch (2026-12-06, `UPSTREAM.md`): 2952 of
39345 functions (7.5%) do not start with `push %rbp`; with the flag 220
(ifunc resolvers and assembly), for 4 KB more text.

**B4. Medium: threads migrate only on syscall return.** `td_kpatch_mask`
is refreshed in `amd64_syscall()` (`trap.c:1317`, marked `XXX`) and
`thread_alloc()` (`kern_thread.c:812`). The update in `ast_handler()` is
commented out (`subr_trap.c:356`). `kpatch_stack_walker()` is an empty TODO
(`kern_kpatch.c:399-403`), so the thread started at line 880 exits
immediately. As a result, kernel threads never migrate, CPU-bound user
threads that leave the kernel through traps rather than syscalls never
migrate, and nothing ever completes a transition (`kpatch_transition_mask`
is set but never consumed). This is the known unfinished part; it is listed
for completeness.

**B5. Medium: active-set ids leak.** A bit of `kpatch_allocated_mask` is
released only when enabling fails (`kern_kpatch.c:544-556,569-574`). Disable
(lines 582-619) clears `kpatch_active_mask` but neither releases the
allocated bit nor clears `kpatch_sets[]`. After 64 enable/disable cycles
every enable returns `EBUSY` until reboot.

**B6. Medium: every call of a patched function traps, permanently.** Even
after all threads have migrated, each call still goes through `#BP`, the
trap path and an RB lookup. That costs a lot for hot functions, which are
exactly the ones that tend to need fixes. *Suggestion:* once a transition
completes, switch the site to a direct `jmp`. That requires the int3-first
protocol and the guarantee from A1. A patchable NOP entry makes both easier.

**B7. Medium: unpatching is not per-task and unloading is still unsafe.**
Disable restores the original byte for all threads at once, with no reverse
transition. A2 also applies here: threads inside replacement code are not
tracked.

**B8. Low: `kpatch_set_attach()` returns an uninitialized `error`** when a
set has no functions (`kern_kpatch.c:641`, returned at 682).

**B10. High: a kernel built from the branch tip panics at boot.**
`kpatch_init()` runs as `SYSINIT(kpatch, SI_SUB_KLD, SI_ORDER_ANY)` and
calls `kthread_add()` for the stack walker (`kern_kpatch.c:880,885`).
`SI_SUB_KLD` (`0x2000000`) comes before `SI_SUB_INTRINSIC` (`0x2200000`),
where `proc0` is set up, and `kthread_add()` panics while
`proc0.p_stats` is NULL (`kern_kthread.c:269-270`). Found on the first
real-kernel run (2026-12-05, QEMU, `KPATCH-MINI`):

```
panic: kthread_add called too soon
kthread_add() at kthread_add+0x3a8
kpatch_init() at kpatch_init+0x8f
mi_startup() at mi_startup+0x1d7
```

This is the "tmp" commit `4754573`; every kernel configuration is
affected because `kern_kpatch.c` is `standard`. *Suggestion:* create the
thread from a separate SYSINIT after `SI_SUB_INTRINSIC` (the test used
`SI_SUB_KTHREAD_INIT`), or with `kproc_kthread_add()` at the time the
walker is first needed.

*Tracking:* `tools/b10-workaround.sh` tells whether a `kern_kpatch.c`
still has the problem (`check`) and applies the workaround of the tests
to a local checkout (`apply`; `run-cycle.sh` does it before each build).
`tools/check-upstream.sh` runs the check on the branch tip every week
(`finding:B10` in `upstream.lock`). A note for the author is drafted in
`drafts/B10-note.md` (not sent).

**B9. Low: target type is not checked.** `kpatch_resolve()` accepts any
symbol type for a function target (`kern_kpatch.c:197-287`). Only the
first-byte test stands between a wrong match (see C1) and patching data.

### 3.3 `tools/tools/buildpatch` (branch)

**C1. High: symbol positions disagree with the kernel.**
`find_kernel_symbol()` counts only `STT_FUNC` symbols (`buildpatch.c:159-195`,
test at line 180). The kernel counts every symbol with the same name and
`st_value != 0`, whatever its type (`kpatch_resolve_cb()` and
`kpatch_each_symbol_nameval()`, `kern_kpatch.c:197-250`). If a static
variable that comes earlier in the symbol table has the same name as the
target function, the kernel resolves the patch to the *variable*. This
repository's test `test_sympos_counts_like_the_kernel` builds exactly that
case: the kernel's list is `[object in kern_aaa.c, func in kern_demo.c, func
in kern_other.c]`, buildpatch computes 0 and the kernel needs 1. For
`PATCH_RELOC` against static *variables*, the function finds nothing and
returns -1 ("automatic"), so the load fails whenever the variable's name is
not unique, although the file was given. In `GENERIC-NODEBUG` this concerns
5 of 39345 functions (`map()` of `vm_map.c` and four `scsi_*` functions)
and 707 of 29335 static variables. A function target is stopped by the test
of its first byte; a `PATCH_RELOC` to such a function is not checked by
anything, and the module loads with the address of the variable (section
5b). *Suggestion:* count exactly like the kernel and fail at build time
when a symbol is missing or ambiguous.

**C2. Medium: off-by-one in `index_map_set()`, which leads to a heap
overflow.** The map grows only when `ndx_in > idx_size`, and by a single
slot, then writes `idx_map[ndx_in]` (`buildpatch.c:270-279`). An input with
more than 1024 section headers writes past the buffer. *Suggestion:* grow to at
least `ndx_in + 1`, doubling.

**C3. Low: sets are assumed to be contiguous.** `create_kpatch_sets()` uses
the first matching function index plus a count (`buildpatch.c:785-806`).
When functions of different sets are interleaved in `.buildpatch.funcs`
(several source files, link order), the sets point at the wrong functions.

**C4. Low: NULL dereference.** `parse_patch_funcs()` is called even when the
module has no `.buildpatch.funcs` section (`buildpatch.c:604`).

**C5. Low: dangling symbols.** Dropped metadata sections leave their symbols
behind as `STB_LOCAL`/`SHN_UNDEF` entries with their names, values and sizes
(`fix_patch_relocations()` maps them to section 0). It is untidy, no more:
`readelf`, `llvm-readelf`, `ld -r` and `ld.lld -r` say nothing about them.
(An earlier text here said that `llvm-readelf` warns; it does not.)

**C6. Info: licensing.** None of the new files carry an
`SPDX-License-Identifier` or a copyright notice, which the FreeBSD tree
requires. The reuse terms are unclear for now, so this project does not copy
any of that code. It talks to the interface and fetches the upstream files
only for its compatibility test.

**C7. Low: NULL as the source file crashes the tool.** `create_kpatch_funcs()`
and `create_kpatch_relocs()` take a NULL file for "none given"
(`buildpatch.c:724`, `901`), but the messages before that read through the
pointer (lines 546, 587).

**C8. Low: the symbol table is not in order.** `add_section_symbol()` appends
local symbols behind the global ones and sets `sh_info` behind them
(`buildpatch.c:694-696`). The kernel's loader does not look at it; `ld.lld`
refuses the module as input ("non-local symbol found at index < .symtab's
sh_info"). *Suggestion:* put the section symbols into the entries that C5
leaves unused.

### 3.4 Linker integration

**D1. Info.** The ordering `link_elf_reloc_local()` → `kpatch_detect()` →
external relocations (`link_elf_obj.c:1248/1253`, preload path `635/694`) is
what makes the private relocations work. It is correct but implicit; a
comment or an assertion would protect it from future refactoring.

**D2. Low.** `kpatch_register()` runs after the module's SYSINITs
(`kern_linker.c:556`; see the author's TODO at line 545). If registration
then fails, module code has already run.

## 4. Priorities

0. B10: the branch tip does not boot; a one-line move of `kthread_add()`.
1. A1/B3: a single-instruction patch site (`-fpatchable-function-entry=5`)
   removes A1 and B3 together and simplifies B6.
2. B1, B2: required before the int3 path can be enabled anywhere real.
3. A2/B7: track replacement code on disable; keep the module until it is
   quiescent.
4. A3: coordinate text ownership with FBT and kinst.
5. C1: count symbols exactly like the kernel.
6. B5, C2-C5, C7, C8, B8: straightforward fixes.

## 5. What `kpatch-build` (this repository) does about it

| Finding | Handling in kpatch-build |
|---|---|
| C1 | computes `sympos` with the kernel's rules and always passes it explicitly (`PATCH_USING_SYMPOS`); errors out at build time on missing or ambiguous symbols |
| B3 | checks every target in `kernel.full` (size > 5, first byte `0x55`) before building; documents the shrink-wrapping issue; `kernel-info --functions` counts the functions each kernel side accepts. D59491 has no `push %rbp` rule: the tool tells it apart by the missing `kpatch_trap_handler` |
| B9 | only `STT_FUNC` targets are accepted |
| C3, C4 | always generates exactly one set with at least one function |
| A1, A2, A3, B1, B2, B4-B7, B10 | kernel side; documented in README, nothing a build tool can fix |

## 5a. Real-kernel test, 2026-12-05

First end-to-end run on a real kernel: branch `gsoc-livepatch@4754573`,
config `KPATCH-MINI`, Ubuntu clang 18.1.3, QEMU 8.2 (TCG), FreeBSD
15.2-STABLE BASIC-CI userland; details in `UPSTREAM.md`.

| Finding | Result |
|---|---|
| B10 | **new, confirmed**: panic at boot; with the thread created later the kernel boots |
| B4 | confirmed: `Kernel thread "[kpatch]" (pid 0) exited prematurely` at boot |
| per-task path | works for new threads: after `enable=1` a new `sysctl` process runs the replacement, after `enable=0` the original; `kldunload` succeeds and the system keeps running |
| C5 | confirmed: the module from `buildpatch(8)` keeps named `LOCAL`/`SHN_UNDEF` symbols (`__patch_hostname_tag_info`, `__kpb_func_0`); the loader accepts them |
| B3 | not hit: with `-enable-shrink-wrap=false` the target starts with `push %rbp` |
| A1-A3, B1, B2, B5-B7 | not exercised by this test (no concurrency, FBT or FRED; one enable/disable cycle) |

Stress run, 2026-12-06 (`tests/realkernel/stress-upstream.vm`, 4 CPUs,
two processes reading `kern.hostname` in a loop):

| Finding | Result |
|---|---|
| B5 | **confirmed**: 64 enables succeed; the 65th and every later one fail with `EBUSY`, also after `kldunload` and a new `kldload` of the module, until reboot |
| B2 | not hit: 64 enable/disable pairs under load, no panic; the readers saw only the old and the new hostname (25667 and 5733 times) |
| A2 | not hit: `kldunload` right after the last disable succeeded and the system kept running (a thread inside the module would be needed) |

The same with the `KPATCH` config (`GENERIC-NODEBUG`, no shrink-wrapping):
B5 again (the 64th enable of the boot fails), nothing else.

D59491 (`kpatch-backup@ff759c7`), 2026-12-06, `KPATCH-MINI`, 4 CPUs,
`suite-upstream.vm`:

| Finding | Result |
|---|---|
| A6 | in a mild form: 2 of 70 enables under load returned `EBUSY` (a reader was inside `sysctl_hostname`); the next ones succeeded |
| A1 | not hit in 68 switches under load |
| B4, B5, B10 | do not apply to this code: no kernel thread, no set ids; the kernel boots, a reloaded module enables again |

Both codes on a debug kernel (`KPATCH-DEBUG`: `WITNESS`, `INVARIANTS`),
2026-12-06, 4 CPUs, `suite-upstream.vm`:

| Finding | Result |
|---|---|
| A4 | no report: in 70 switches under load neither `WITNESS` nor `INVARIANTS` names `kpatch_*` (all 52 and 56 reports come from the stock `vtnet` driver at boot); the length of the stop was not measured |
| A6 | D59491: 6 of 70 enables returned `EBUSY`, the next ones succeeded |
| B4, B5 | `gsoc-livepatch`: both again, as on the other kernels |

Toolchain note: clang 18 references `__stack_chk_guard` through the GOT
(`R_X86_64_REX_GOTPCRELX`) for FreeBSD targets; newer LLVM in the FreeBSD
tree does not. In the kernel, ld.lld rewrites these references while
linking, but the module linker (`sys/amd64/amd64/elf_machdep.c`) has no
GOT relocations at all. `kpatch-build` now rewrites them itself, as a
static linker does. Whether ordinary modules built with that compiler
load was not tested.

## 5b. buildpatch(8) on test modules, 2026-12-23

`buildpatch.c` of `4754573`, built on Linux with elfutils' libelf, plain and
with AddressSanitizer, on small modules against a made-up kernel; C1 also on
`KPATCH-MINI` in QEMU (with the B10 workaround):

| Finding | Result |
|---|---|
| C1 | confirmed. `PATCH_FUNC` on `map()`: "Function map cannot be patched"; `PATCH_RELOC` on it: loads, and the reference is the address of the variable `map` of `cam_xpt.c`; `PATCH_RELOC` on `ifnet_departure_event_tag` of `frag6.c`: "is ambiguous", the module does not load |
| C2 | confirmed: 1113 section headers, heap buffer overflow in `index_map_set()`, abort without AddressSanitizer; 1013 pass |
| C3 | confirmed: functions of the sets a, b, a give set a the function of b, and the second of a is in no set |
| C4 | confirmed: segmentation fault |
| C5 | confirmed, harmless (see above) |
| C7, C8 | **new, confirmed** |

A fix for each of C1-C5 and C7 was tried on a local copy of the file: every
case gives the right module, the three modules of C1 load and find the right
addresses in QEMU, and the compatibility test of this repository passes. A
note for the author is drafted in `drafts/C1-C5-note.md` (not sent).

## 6. Tracking

This review is re-checked periodically against new revisions of D59491 and
new commits on the author's branches; see `docs/UPSTREAM.md`.
