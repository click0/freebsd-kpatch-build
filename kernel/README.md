# kernel/ — live-patching kernel side for FreeBSD (amd64)

An overlay for a stock FreeBSD source tree that lets the kernel load and
apply the live patches `kpatch-build` writes. It implements the module
format of Federico Angelilli's GSoC 2026 work (D59491, branch
`gsoc-livepatch`) independently; no code of that branch is used. The
design, its reasons and its limits are in [../docs/DESIGN.md](../docs/DESIGN.md).

**Experimental. Use a VM.** A bug here can crash the kernel.

## Files

| File | Goes to | What |
|---|---|---|
| `sys/sys/livepatch.h` | `sys/sys/` | record layout, hooks for the module linker, MD interface |
| `sys/kern/kern_livepatch.c` | `sys/kern/` | records, sysctls, transitions (rendezvous + stack scan) |
| `sys/amd64/amd64/livepatch_machdep.c` | `sys/amd64/amd64/` | `jmp rel32`, text write, stack bounds |
| `patches/link_elf_obj.c.diff` | `sys/kern/link_elf_obj.c` | four hooks in the module linker |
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
CPUs, and 600 damaged modules given to `kldload`:
`tests/realkernel/fuzz.vm`), both in `tests/realkernel/`, QEMU; see
`../docs/UPSTREAM.md` for the log.
