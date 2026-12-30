# kernel/ — live-patching kernel side for FreeBSD (amd64, arm64)

[Українською](README.uk.md)

An overlay for a stock FreeBSD source tree that lets the kernel load and
apply the live patches `kpatch-build` writes. It implements the module
format of Federico Angelilli's GSoC 2026 work (D59491, branch
`gsoc-livepatch`) independently; no code of that branch is used. The
design, its reasons and its limits are in [../docs/DESIGN.md](../docs/DESIGN.md).

**Experimental. Use a VM.** A bug here can crash the kernel.

**Place in the project.** An experimental reference implementation: it
lets `kpatch-build` be tested on a kernel side this project controls and
tries out the design changes proposed in [../docs/ANALYSIS.md](../docs/ANALYSIS.md).
It is not a replacement for, or a competitor to, the author's subsystem,
which stays the primary target of the tool; the author is free to take or
leave any idea from it.

## Files

| File | Goes to | What |
|---|---|---|
| `sys/sys/livepatch.h` | `sys/sys/` | record layout, hooks for the module linker, MD interface, shadow variables |
| `sys/kern/kern_livepatch.c` | `sys/kern/` | records, sysctls, transitions (rendezvous + stack scan), cumulative sets, modules as targets, shadow variables |
| `sys/amd64/amd64/livepatch_machdep.c` | `sys/amd64/amd64/` | `jmp rel32`, text write, stack bounds and frame pointers, NMIs and machine checks held back during a switch |
| `sys/arm64/arm64/livepatch_machdep.c` | `sys/arm64/arm64/` | the same for arm64: a branch to a veneer in the kernel's text or, for a function of a module, in the patch (else what the veneer holds, in place), text write, stack bounds |
| `patches/link_elf_obj.c.diff`, `patches/link_elf.c.diff`, `patches/link_elf-ctf.c.diff` | `sys/kern/link_elf_obj.c`, `sys/kern/link_elf.c` | four hooks in the module linker of amd64 and in that of arm64, two functions for the live-patching code (`-ctf`: a lookup that FreeBSD 14 has not) |
| `sys/sys/textown.h`, `sys/kern/subr_textown.c` | `sys/sys/`, `sys/kern/` | who writes the kernel's text where: the entries that hold a jump of a patch, and the question other writers ask before they write (in every kernel) |
| `patches/sdt_machdep.c.diff`, `patches/sdt_machdep-arm64.c.diff` | `sys/x86/x86/sdt_machdep.c`, `sys/arm64/arm64/sdt_machdep.c` | DTrace's sdt asks that question |
| `patches/trap-nmi.c.diff`, and from FreeBSD 15 on `patches/cpu_machdep.c.diff` | `sys/x86/x86/cpu_machdep.c`, `sys/amd64/amd64/trap.c` | the handler of an NMI asks first whether a switch is being made |
| `patches/mca.c.diff` | `sys/x86/x86/mca.c` | the handler of a machine check asks the same |
| `patches/kern_malloc.c.diff`, `patches/uma_core.c.diff`, `patches/vm_kern.c.diff`, `patches/vm_page.c.diff` | `sys/kern/kern_malloc.c`, `sys/vm/uma_core.c`, `sys/vm/vm_kern.c`, `sys/vm/vm_page.c` | `free(9)`, `uma_zfree(9)` and `kmem_free(9)` report what they are given (the last two also how large it is), and a page that is freed its `struct vm_page`, while a patch has asked for its shadow variables to go with their objects, or keeps new members beside them |
| `patches/exception.S.diff`, `patches/trap.c.diff` | `sys/amd64/amd64/exception.S`, `sys/amd64/amd64/trap.c` | a breakpoint in kernel mode goes to the live-patching code first while it writes jumps with the other CPUs running (`trap.c`: with FRED) |
| `patches/kern_thread.c.diff`, `patches/kern_fork.c.diff` | `sys/kern/kern_thread.c`, `sys/kern/kern_fork.c` | a thread that is made while a switch marks the threads marks itself |
| `patches/kern_linker.c.diff` | `sys/kern/kern_linker.c` | an unload that a module or a handler refuses after it has begun: the patch can be used again |
| `apply.sh` | | puts all of the above in place |

`apply.sh` also declares `options LIVEPATCH` (`sys/conf/options`,
`sys/conf/files.amd64`, `sys/conf/files.arm64`), adds `subr_textown.c` to `sys/conf/files`,
defines `SHN_FREEBSD_KPATCH` in `sys/sys/elf_common.h` when the tree
lacks it, and makes DTrace's fbt and kinst ask the same question
(`fbt_isa.c` and `kinst_isa.c` below `sys/cddl/dev/`, those of x86 and
of aarch64), and kinst say in which memory it runs its copies of
instructions (`trampoline.c`).
Those files are under the CDDL, so there is no diff of them here:
it inserts a few lines of its own into each, next to lines it looks for,
and stops without changing anything if a file is not as it expects. A
tree without kinst or without sdt tracepoints is left as it is there,
and one that has the question of an earlier version of this directory
(which did not say what would be written) gets its lines changed.

The diffs are made against `main`. On 2026-12-26 they applied to `main`,
`stable/15`, `releng/15.2`, `releng/15.1`, `stable/14`, `releng/14.5` and
`releng/14.4` as they were that day. `patch(1)` is told not to guess, so
in a tree that has changed around one of the places the script stops and
names the file; `tools/check-trees.sh` looks at the branches every week.

What the branches lack is left out: FRED before 15.2, and in FreeBSD 14
the SDT probes that are patched in place. A probe there is a test in the
code, which needs nothing from `kernel/` (DTrace's fbt and kinst ask
before they write as elsewhere).

Kernels were built and run of `main`, `releng/15.2` (15.2-RELEASE, with
the LLVM 21.1.8 of that release), `releng/15.1` and `releng/14.5`, for
amd64 and for arm64 (docs/UPSTREAM.md); for the others only the diffs
were applied.

## Install

```sh
kernel/apply.sh -n /usr/src      # check only
kernel/apply.sh /usr/src         # safe to run again
```

Kernel configuration:

```
include 	GENERIC
ident		GENERIC-LIVEPATCH
options 	LIVEPATCH
```

Build and install the kernel as usual, and keep its build directory: patches
are built against it (`kpatch-build build -d ...`).

### arm64

The same options and commands, with less behind them: the switch of a set
built with `--per-thread` stops the CPUs once when it starts
(`kern.patch.transition_poke` is 0), and there are no NMIs or machine
checks to hold back. `kern.patch.veneers` counts the ways from the kernel
to the loaded patches: one for each function of the kernel, two in a
patch built with `--per-thread` or one that changes a module, too (1024
at most). For functions of modules a patch brings the room for them
itself (`kern.patch.veneers_patch`); where the module is too far from the
patch for that, the function is redirected in place. Such a function has
to have 16 bytes, 24 when it signs its return address. How it is done:
`../docs/DESIGN.md`, 4.13.

## Use

```sh
kldload ./fix_foo.ko                    # checks build-id and every record
sysctl kern.patch.fix_foo.syms          # what it replaces
sysctl kern.patch.fix_foo.enable=1      # EBUSY: a thread is in an old function
sysctl kern.patch.trampolines           # enabled redirections
sysctl kern.patch.fix_foo.enable=0
kldunload fix_foo                       # refused while enabled
```

On `EBUSY` the console names the thread that blocks the switch, for
example `livepatch: fix_foo: thread 100123 (pid 42, sleep) is in
kern_clock_nanosleep`. `kern.patch.transition_tries` (default 20, 100 ms
apart) sets how long it keeps trying.

### Cumulative patches

A patch built with `kpatch-build build --replace` holds every change the
kernel should have. Enabling it disables every other enabled set in the
same transition; their modules can be unloaded afterwards.

```sh
sysctl kern.patch.fix_foo.enable=1      # the first fix
kldload ./fixes_2.ko                    # built with --replace: fix_foo + more
sysctl kern.patch.fixes_2.replace       # 1
sysctl kern.patch.fixes_2.enable=1      # livepatch: fix_foo: replaced by fixes_2
kldunload fix_foo
```

The hooks of the replaced sets do not run; the new set takes over what
they have done. A set can name that, with a version (`build --state
NAME=VERSION`, `kern.patch.<set>.states`): then a cumulative patch that
does not know it, or only an older version of it, is refused (`EINVAL`),
and so is a plain patch that has the same state as an enabled one
(`EBUSY`). The hooks of the new set ask `livepatch_state_prev(name)`
in which version it is there. `kpatch-build hooks-template --state NAME`
writes them; ../docs/DESIGN.md, 4.6.

A patch built with `--replace-set fix_foo` (the option can be repeated)
replaces only the sets it names and leaves the other enabled ones
alone; `kern.patch.<set>.replaces` shows the names, or `*` for a set
that replaces every other one. A function that such a patch and a set
it does not name both change stays with the one enabled first
(`EBUSY`), as between two plain sets.

### Patches for modules

A patch can change functions of a module as well as of the kernel;
`kpatch-build build` finds the module's objects when the modules were
built with the kernel. The module may be loaded before or after the
patch, and may come and go while the patch is loaded: it is patched
each time it is linked, before its code runs.

```sh
kldload ./fix_dctcp.ko                  # cc_dctcp.ko is not loaded; its functions
                                        # are patched when it is
sysctl kern.patch.fix_dctcp.enable=1
sysctl kern.patch.fix_dctcp.pending     # 1: functions that wait for their module
kldload cc_dctcp                        # cc_dctcp.ko is loaded, 1 function(s)
                                        # redirected
kldunload cc_dctcp                      # the set stays enabled for the next load
```

Module and patch must be the same build: of two that do not fit, the
one loaded second is refused. The boot loader may load the patch, with
its modules or without. Details: ../docs/DESIGN.md, 4.8.

The hooks of a set run when the set is switched. For what the new code
needs done as a module comes and goes, a set can have four hooks for a
module (`kpatch-build build --obj-coming cc_dctcp.ko=FUNC`,
`--obj-going`, `--obj-check`, `--obj-cancel`, functions of the `--hooks`
file):

| Hook | Runs |
|---|---|
| check | before the set's functions in the module come into effect: as the set is enabled with the module loaded (after `pre_patch`), or as the module is loaded with the set enabled; a value other than 0 refuses, and the set is not enabled, or the module not loaded |
| cancel | after `check` returned 0 for the module, when something else refuses or a switch thread by thread is turned back |
| coming | after the set is enabled with the module loaded (after `post_patch`); after the module is loaded with the set enabled: its functions are redirected, none of its code has run |
| going | after the set is disabled with the module loaded (before `post_unpatch`); when the module is unloaded with the set enabled, after its last code |

Each is given the module (`struct linker_file *`), and only `check` can
refuse. They run under the lock of the subsystem, so they may sleep but
must not load or unload a module or switch a set. Like the hooks of a set they do not run for a set that a
cumulative set replaces.

### Static data

A patch built with `kpatch-build build --change-data NAME` also changes
the first value of an object: a function in a table of methods, a limit.
The new values are written together with the jumps and taken back when
the set is disabled.

```
# sysctl kern.patch.fix_foo.data
kern.patch.fix_foo.data: tmpfs_vnodeop_entries+424:8=new
```

When a driver gets or loses a method, the patch brings the whole table of
its methods, and the record is the pointer of its class to that
(`kpbmod_base_class+8:8`). The class, and those that inherit from it, look
for their methods again.

The set is not enabled when the object no longer holds what it was built
with (`EFTYPE`), and an object that something else has written to since
stays as it is when the set is disabled; the console names it. `kldunload`
of such a patch can fail with `EBUSY` while a thread still has the
address of one of its functions from the table; try again later. See
`../docs/DESIGN.md`, 4.14.

### A switch thread by thread

A set switched as above needs a moment at which no thread is in the
functions it changes; with a thread that sleeps in one, the write to
`enable` fails with `EBUSY`. The CPUs are stopped for that moment, and only
the stacks of the threads that ran just before it are read then: those of
the sleepers have been read shortly before (`kern.patch.stop_stacks`,
`kern.patch.stop_time` in microseconds). A patch built with `kpatch-build build
--per-thread` is switched thread by thread instead:

```sh
sysctl kern.patch.<set>.enable=1    # returns at once
sysctl kern.patch.transition        # who is still in the old code
<set>: enabling, scan 7, 1 thread(s) to go: 100097 (pid 1436, sleep) in kern_clock_nanosleep
```

Every thread outside the functions runs the new code from then on; a
thread inside one finishes it in the old code, and a kernel thread
(`livepatch <set>`) completes the switch when the last one has left.
Writing the other value to `enable` turns the switch round. One such
switch at a time; meanwhile no other set is switched and the modules
it concerns stay. `kern.patch.transition_period` is the time between
two scans in milliseconds. A thread that a scan cannot move changes
sides by itself the next time it returns to user mode
(`kern.patch.crossed`). One that sleeps in a function of the set for
good keeps the switch open:

```sh
sysctl kern.patch.transition_wake=1
```

wakes the threads that sleep in the way, when a signal could end
their sleep: the system call starts again, in the other code, as
after a signal whose handler does nothing (a few calls return `EINTR`
instead: `nanosleep(2)`, `select(2)`, `poll(2)`), so a program may
notice, and it is done on request only (`kern.patch.woken`). A sleep
no signal ends and a thread of the kernel stay; then the switch can
only be turned round.

The scans read the stacks of the threads that are off the CPUs one by
one, with nothing stopped; the CPUs are stopped to write the text and
for the few threads that were on one (`kern.patch.stops`,
`kern.patch.stop_stacks`). A start that reads no stack does without
the stop: it writes its jumps while the other CPUs run, a breakpoint
first, as Linux does (`kern.patch.pokes`; `kern.patch.poke_traps`
counts the CPUs that met such a breakpoint and went where the jump
leads; `kern.patch.transition_poke=0` stops the CPUs for it instead).
That is every disable, and every enable on a kernel built with

```
makeoptions	CONF_CFLAGS="-fpatchable-function-entry=5"
```

every C function starts with one `nop` that makes room for the jump:
there every such function can be switched thread by thread (otherwise
99 of 100, those that start with instructions which can run elsewhere),
and the start of a switch reads no stack and stops nothing.

See `../docs/DESIGN.md`, 4.4, 4.9 and 4.13.

### DTrace

DTrace changes the kernel's text too: fbt and kinst put a breakpoint
over an instruction, sdt a jump over the nops of a tracepoint. A probe
and a patch at the same bytes are kept apart, in both orders:

```
# dtrace -n 'kinst::sysctl_hostname:0' &
# kldload ./fix_host.ko
livepatch: fix_host.ko: set fix_host: sysctl_hostname: breakpoint at the entry (DTrace probe?)
```

and with the patch enabled first, a probe in the bytes of its jump can
be enabled but is not written, and does not fire: the code there no
longer runs. `sysctl kern.text_claims` shows how many entries are kept
that way, `kern.text_refusals` how often a provider was kept out. What
the provider wanted to write is noted (`kern.text_deferred`) and
written when the patch is disabled: the probe fires in the function's
own code again. fbt loaded while a function is patched makes no probes
for it, but notes it (`kern.text_left`) and makes them the next time
DTrace asks it for probes after the patch is gone (`dtrace -l` will
do); kinst makes its probes when they are asked for, and none for a
patched function.

kinst runs the instruction that a probe of its stands on in memory of
its own (`kern.text_copies` pages of it). A thread that is there, asleep
in a page fault for instance, counts as one in the function: a switch
waits for it like for any other.

The sdt probes compiled into a function fire in its replacement too:
`kpatch-build` puts the records of their sites into the patch, and sdt
reads them like those of any module. For a probe that was enabled
before the patch was loaded, which sdt does not write then, the stop
that enables the set writes the site (`kern.patch.probe_sites`), when a
site of the same probe in the kernel shows that it is on. The sites of
a probe that the patched module defines itself are kept from sdt, which
would not let the module go while a patch has one: they are in a set of
their own (`livepatch_sites`) and are written together with a site of
the same probe in the module's own code (`kern.patch.probe_follows`).
On a kernel with a `nop` at every entry (above) the jump
takes the place of that `nop` alone, and fbt's entry probe and a patch
do not meet. See `../docs/DESIGN.md`, 4.10.

### NMIs

An NMI does not wait for the stopped CPUs, and its handlers (hwpmc(4)
profiling, a watchdog, the debugger's request to stop) could run a
function while its entry is written. The ones that come while a switch
is made are put off, and each CPU sends itself the NMI again when the
switch is over:

```
# sysctl kern.patch.nmi_held kern.patch.nmi_resent
kern.patch.nmi_held: 187
kern.patch.nmi_resent: 187
```

(several put off on one CPU come back as one). So a function that NMI
handlers call can be patched like any other, and so can `trap()` and
`nmi_handle_intr()`: the functions that ask stand before them, and
their bodies are `trap1()` and `nmi_handle_intr1()` in such a kernel.
Two cannot: `trap_fred_k()` and `trap_fred_u()`, the entries of FRED, run
before an NMI can be held back, and a patch for one of them is refused
when it is loaded (`kpatch-build` refuses to build it).

A machine check is held back by the same state, but nothing can send
it again: `mca_intr()` asks first (`patches/mca.c.diff`), and after the
stop the thread that made it goes to each CPU that has put one off and
calls the handler there, which reads what the processor recorded in
its banks. Only one that the interrupted code can go on after
(`RIPV` in `MCG_STATUS`) is put off; another one stops the kernel at
once, as it does without a patch.

```
kern.patch.mc_seen: 771
kern.patch.mc_held: 41
kern.patch.mc_again: 41
```

The body of `mca_intr()` is `mca_intr1()` here and can be patched, too.
See `../docs/DESIGN.md`, 4.11.

### A set that stays busy

A switch fails with `EBUSY` and names a thread when it finds a return
address into the code it changes on that thread's stack. Such a word
can also be what a call long over has left, under a buffer that a
later function never filled; the thread is not in the code then, and
used to keep the set out for as long as it slept. The frame pointers
of the stack tell most of these words from live ones, and a switch
passes them by:

```
# sysctl kern.patch.stale
kern.patch.stale: 2
```

After a call through a pointer, or next to what an interrupt long over
left on the stack, the frames alone tell nothing; there the code that
called the function the thread is in decides, when it is a function of
the kernel or of a loaded module that makes its frame before it calls.
What neither can tell still counts (a word in the frame of assembly
code, for one). `kern.patch.unwind=1` leaves the symbols out,
`kern.patch.unwind=0` reads the stacks as before, word by word, if this
is ever in doubt. See `../docs/DESIGN.md`, 4.12.

### Shadow variables

New state for an existing object, without a new field in its structure
(`<sys/livepatch.h>`):

```c
struct fix_state *st;

st = livepatch_shadow_get_or_alloc(pr, FIX_ID, sizeof(*st), M_NOWAIT);
if (st != NULL)
	st->count++;
...
livepatch_shadow_follow(FIX_ID, NULL);          /* pre_patch hook */
livepatch_shadow_free_all(FIX_ID, NULL);        /* post_unpatch hook */
```

After `livepatch_shadow_follow()` the variable of an object goes when
the object's memory is freed with `free(9)`, `uma_zfree(9)` or
`kmem_free(9)`, and that of a `struct vm_page` when its page is freed,
so the
fix does not have to change the place where that happens; a function
given in place of `NULL` sees the variable and the object first (in
the thread that frees: it cannot sleep). A patch that does change that
place can free the variable there itself, with
`livepatch_shadow_free(pr, FIX_ID, NULL)`, and leave the first call
out. An object that is not the start of its memory (a member of a
larger structure, an item of a per-CPU zone) is not what is freed;
`livepatch_shadow_within(obj, FIX_ID, base, M_NOWAIT)` has its variable
go with the memory that begins at `base` instead (for a per-CPU item,
`zpcpu_offset_to_base(obj)`).

`kpatch-build hooks-template --shadow -n fix_foo` writes the hooks file
with the id and these hooks; `sysctl kern.patch.shadow_count` and
`vmstat -m | grep livepatch_shadow` show what is in use
(`kern.patch.shadow_chains`: the size of the hash table, which grows
with the variables and gets smaller again when they are gone),
`kern.patch.shadow_followed` and `kern.patch.shadow_freed` what is
followed and what went that way, `kern.patch.shadow_within` how many
variables go with other memory. Details: ../docs/DESIGN.md, 4.6 and
4.7.

A patch that adds members to a structure need not be written so:
`kpatch-build build --keep-layout NAME` keeps the new members beside the
objects by itself, in the same table (`livepatch_member_ref()`), and they
go with the memory the object lies in, whatever that is. `sysctl
kern.patch.members` shows how many such members the enabled patches have,
and `kern.patch.member_lost` how often one was used that could not be kept
(no memory in a place that cannot wait, an object on the stack, a patch
that is disabled).

## License

BSD 2-Clause ([LICENSE](LICENSE)), the license FreeBSD asks for in new
contributions; the rest of the kpatch-build repository is BSD 3-Clause.
Each file starts with the FreeBSD template for new files (copyright line
and `SPDX-License-Identifier: BSD-2-Clause`), followed by the repository's
own header, which can be dropped for a submission. The changes in
`patches/link_elf_obj.c.diff`, the two for `link_elf.c`, the two for
`sdt_machdep.c`,
`patches/mca.c.diff`, `patches/uma_core.c.diff`,
`patches/kern_linker.c.diff` and
`patches/kern_thread.c.diff` are contributed under those files'
BSD-2-Clause terms, the ones in `patches/cpu_machdep.c.diff`,
`patches/trap.c.diff`, `patches/trap-nmi.c.diff`,
`patches/kern_malloc.c.diff`,
`patches/exception.S.diff` and `patches/kern_fork.c.diff` under those
files' (the 4-clause BSD license of the University of California for
the first three, its 3-clause license for the other three), and the ones
in `patches/vm_kern.c.diff` and `patches/vm_page.c.diff` under
BSD-3-Clause, the University's part of those files' terms
(BSD-3-Clause AND MIT-CMU). The lines that
`apply.sh` inserts into the DTrace providers under the CDDL are
this project's own; the files they go into stay under their license.

## Tested on

The base of `gsoc-livepatch` (FreeBSD main, October 2026) with the
branch's own kernel changes reverted, `LIVEPATCH-MINI` and the debug
kernel `LIVEPATCH-DEBUG` (`WITNESS`, `INVARIANTS`; stress run with 4
CPUs, shadow variables, cumulative sets, a patch for a module,
switches thread by thread and DTrace's fbt, kinst and sdt at patched
functions included, and 2400 damaged modules given to
`kldload`: `tests/fuzz/fuzz.vm`), `LIVEPATCH-GENERIC` and
`LIVEPATCH-NOP` (a `nop` at every function's entry), all in
`tests/realkernel/`, QEMU; on arm64 `LIVEPATCH-ARM64` and
`LIVEPATCH-ARM64-DEBUG` (`suite-arm64.vm`, `fuzz.vm`, QEMU's `virt`
machine with BTI and PAC); see `../docs/UPSTREAM.md` for the log.
