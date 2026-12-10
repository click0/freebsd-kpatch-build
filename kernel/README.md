# kernel/ — live-patching kernel side for FreeBSD (amd64)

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
| `sys/amd64/amd64/livepatch_machdep.c` | `sys/amd64/amd64/` | `jmp rel32`, text write, stack bounds |
| `patches/link_elf_obj.c.diff` | `sys/kern/link_elf_obj.c` | four hooks in the module linker, one function for the live-patching code |
| `apply.sh` | | puts all of the above in place |

`apply.sh` also declares `options LIVEPATCH` (`sys/conf/options`,
`sys/conf/files.amd64`) and defines `SHN_FREEBSD_KPATCH` in
`sys/sys/elf_common.h` when the tree lacks it.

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

The hooks of the replaced sets do not run; the new set takes their
state over.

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
needs done as a module comes and goes, a set can have two hooks for a
module (`kpatch-build build --obj-coming cc_dctcp.ko=FUNC --obj-going
cc_dctcp.ko=FUNC`, functions of the `--hooks` file):

| Hook | Runs |
|---|---|
| coming | after the set is enabled with the module loaded (after `post_patch`); after the module is loaded with the set enabled: its functions are redirected, none of its code has run |
| going | after the set is disabled with the module loaded (before `post_unpatch`); when the module is unloaded with the set enabled, after its last code |

They take no argument and cannot refuse; they run under the lock of the
subsystem, so they may sleep but must not load or unload a module or
switch a set. Like the hooks of a set they do not run for a set that a
cumulative set replaces.

### A switch thread by thread

A set switched as above needs a moment at which no thread is in the
functions it changes; with a thread that sleeps in one, the write to
`enable` fails with `EBUSY`. A patch built with `kpatch-build build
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
two scans in milliseconds.

The scans read the stacks of the threads that are off the CPUs one by
one, with nothing stopped; the CPUs are stopped to write the text and
for the few threads that were on one (`kern.patch.stops`,
`kern.patch.stop_stacks`). On a kernel built with

```
makeoptions	CONF_CFLAGS="-fpatchable-function-entry=5"
```

every C function starts with one `nop` that makes room for the jump:
there every such function can be switched thread by thread (otherwise
about three of four, those that start with instructions which can run
elsewhere), and the start of a switch reads no stack at all. See
`../docs/DESIGN.md`, 4.9.

### Shadow variables

New state for an existing object, without a new field in its structure
(`<sys/livepatch.h>`):

```c
struct fix_state *st;

st = livepatch_shadow_get_or_alloc(pr, FIX_ID, sizeof(*st), M_NOWAIT);
if (st != NULL)
	st->count++;
...
livepatch_shadow_free(pr, FIX_ID, NULL);        /* where pr is freed */
livepatch_shadow_free_all(FIX_ID, NULL);        /* post_unpatch hook */
```

`kpatch-build hooks-template --shadow -n fix_foo` writes the hooks file
with the id and the `post_unpatch` hook; `sysctl kern.patch.shadow_count`
and `vmstat -m | grep livepatch_shadow` show what is in use. Details:
../docs/DESIGN.md, 4.6 and 4.7.

## License

BSD 2-Clause ([LICENSE](LICENSE)), the license FreeBSD asks for in new
contributions; the rest of the kpatch-build repository is BSD 3-Clause.
Each file starts with the FreeBSD template for new files (copyright line
and `SPDX-License-Identifier: BSD-2-Clause`), followed by the repository's
own header, which can be dropped for a submission. The changes in
`patches/link_elf_obj.c.diff` are contributed under that file's
BSD-2-Clause terms.

## Tested on

The base of `gsoc-livepatch` (FreeBSD main, October 2026) with the
branch's own kernel changes reverted, `LIVEPATCH-MINI` and the debug
kernel `LIVEPATCH-DEBUG` (`WITNESS`, `INVARIANTS`; stress run with 4
CPUs, shadow variables, cumulative sets, a patch for a module and
switches thread by thread included, and 1200 damaged modules given to
`kldload`: `tests/fuzz/fuzz.vm`), `LIVEPATCH-GENERIC` and
`LIVEPATCH-NOP` (a `nop` at every function's entry), all in
`tests/realkernel/`, QEMU; see `../docs/UPSTREAM.md` for the log.
