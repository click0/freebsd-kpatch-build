# Changelog

## Unreleased

- The port (`port/sysutils/kpatch-build`) follows release 0.5.0.

## 0.5.0 (2026-12-31)

`docs/releases/0.5.0.md` has the short version.

- Version 0.5.0 (`kpb/__init__.py`, file headers, READMEs).
- The port (`port/sysutils/kpatch-build`) follows release 0.4.2.
- `snapshot --compiler` takes the compiler of the build along: clang, its
  headers and the shared libraries it loads, in a directory of the
  archive. `build` in a directory unpacked from it compiles with that one,
  whatever the host has by then. The copy is started and has to write the
  kernel's `.comment` string before the archive is made, and `build`
  compares every file of it with the manifest first
  (`kpb/toolchain.py`; docs/PUBLISHING.md).
- `build --keep-layout NAME`: a patch that adds members to a structure is
  built against the structure as it is, and the kernel keeps the new
  members beside the objects. The diff stays as it is: the tool finds each
  use of a new member by the messages of clang and rewrites it
  (`kpb/members.py`). The members begin with zeros for an object that is
  there, go with the memory the object lies in, and a cumulative patch
  takes them over. Eight of the 13 fixes that were refused for a structure
  so far are live patches with it. `kernel/` has two functions for it
  (`livepatch_member_ref()`, `livepatch_member_peek()`) and the sysctls
  `kern.patch.members` and `kern.patch.member_lost`; `uma_zfree(9)` and
  `kmem_free(9)` report how much memory goes, so a kernel has to be built
  with this `kernel/`. `keep.vm`, `tests/test_members.py`,
  `tests/fuzz/test_fuzz_members.py`; docs/DESIGN.md 2 and 4.7.
- `trap()`, `nmi_handle_intr()` and `mca_intr()` can be patched. An NMI
  or a machine check runs them before `kernel/` can hold it back, so a
  patch for one was refused. The functions that ask stand before them now
  and do nothing else, on every branch from 14 on, and the sources of the
  three stay as they are, so a fix for one applies (`ea5714dd3` of
  `stable/15` is one). Only the two entries of FRED are still refused. A
  kernel has to be built with this `kernel/`. `nmi-bodies.vm`;
  docs/DESIGN.md 4.11.
- A driver may get a method, lose one or have them in another order. Such
  a fix changes the table of methods of a class of `kobj(9)`; it was refused
  for the table's size, or written over the old one, and a class that had
  been asked for the method before went on without it. With `build
  --change-data TABLE` the patch brings the whole table now, and the kernel
  gives it to the class and has that, and what inherits from it, look for
  their methods again. The kernel needs this `kernel/`, and `build` says so
  when it has an older one. Other data that gets smaller is written to in
  place. `methods.vm`; docs/DESIGN.md 4.14.
- `kernel/apply.sh` refuses a tree whose allocators, or whose handlers of
  NMIs and machine checks, have the hooks of an older version. It took
  them for the new ones.
- New code for a function of a module may use `THIS_MODULE` of LinuxKPI
  and go through the module's own linker sets (`SET_FOREACH()`). Such a
  patch loaded before and did something else: `THIS_MODULE` was the
  patch (`build` warned that it would not load), a set was empty, and one
  that the kernel has too, like that of the sysctls, was the kernel's
  (`build` said nothing). For `THIS_MODULE` the kernel needs this
  `kernel/`, and `build` says so when it has an older one. `own.vm`;
  docs/DESIGN.md 4.8.
- `build` warns of a changed function that the kernel calls once for what
  comes: the event handler of a module, `vfs_init` and the like, the
  `probe` and `attach` of a driver. A module or a device that is there
  when the patch is enabled has been through the old code. The warning
  names a new static variable of such a handler, which has its first value
  then. It comes for three of the 155 fixes built for 15.2 as patches of
  their own; docs/DESIGN.md 2.
- New code of the kernel that goes through one of its linker sets, or
  uses `VNET_START` or `DPCPU_START`, got the patch's own set instead
  when the same patch brings a sysctl or a new `VNET_DEFINE()` or
  `DPCPU_DEFINE()` variable. It is the kernel's now, with any `kernel/`.
- `build` warns of a macro that has another value with the patch (`JOB_BUSY
  4 (was 2)`), as it does of the constants of an enumeration: the objects
  that are there hold the old one. It asks the preprocessor of the build,
  and only when a patched file defines a macro in another way.
  `kpb/macros.py`, `tests/test_macros.py`; docs/DESIGN.md 2.
- Hooks for a module that can refuse (`kernel/` only): `build --obj-check
  MODULE.ko=FUNC` runs before the functions of a patch in that module come
  into effect; a value other than 0 keeps the patch from being enabled, or
  the module from being loaded under the enabled patch. `--obj-cancel`
  undoes what it has done when something else refuses. All hooks for a
  module are given that module now (`struct linker_file *`): a hooks file
  written for `--obj-coming` or `--obj-going` before has to take the
  argument, and `build` says so for a kernel that does not give it.
  `struct livepatch_md_objcheck`, `tests/realkernel/objhooks.vm`;
  docs/DESIGN.md 4.8.
- A switch sees a thread in the part of a function that gcc has moved
  elsewhere (`foo.cold`): `kernel/` looks for the part when it binds the
  function. `build` warned of it before, and still does for a kernel that
  does not look. `tests/realkernel/cold.vm`; docs/DESIGN.md 2.
- The build of a module is told by its data too, not by its code alone: a
  module that was built with another first value of a variable no longer
  passes for the one that a patch was made for. The text of strings does
  not count. A kernel has to be built with this `kernel/`; for one with an
  older one the tool goes on as before. docs/DESIGN.md 4.8.
- README.md says how a patch is loaded and enabled when the system boots
  (`loader.conf`, `sysctl.conf`), and what happens to it under a new
  kernel. `tests/realkernel/preload.vm` does so.
- `build --state NAME=VERSION` (repeatable; `kernel/` only) names what the
  callbacks of a patch do to the system beside its functions, as
  `klp_state` does in Linux. A cumulative patch that does not know a state
  of the patch it is to replace, or only an older version of it, is
  refused with `EINVAL`, and a plain patch with a state that an enabled
  one has with `EBUSY`; before, what the callbacks had done was left
  behind. The callbacks ask `livepatch_state_prev(name)` in which version
  it is there; `kern.patch.<set>.states` shows them, `inspect` prints
  them, and `hooks-template --state NAME` writes the callbacks to start
  from. A shadow variable of the object NULL (one for the whole kernel)
  no longer goes with `free(NULL)` when its id is followed. A kernel has
  to be built with this `kernel/`. `state.vm`; docs/DESIGN.md 4.6.

## 0.4.2 (2026-12-29)

`docs/releases/0.4.2.md` has the short version.

- Version 0.4.2 (`kpb/__init__.py`, file headers, READMEs).
- The port (`port/sysutils/kpatch-build`) follows release 0.4.1, and
  installs `docs/DESIGN.uk.md` and `docs/PUBLISHING.uk.md`.
- `build` warns when constants of an enumeration have other numbers with
  the patch, because it puts a new one before them: the diff does not
  show it, and the objects that are there hold the old numbers. It also
  warns of a variable of the patch that the kernel links into a list of
  its own (a callout, a task, an event handler): disabling the patch
  leaves it there. Both are read from the debug information;
  docs/DESIGN.md 2.
- `kernel/`: a function that jumps to another one before it makes its
  frame no longer counts as one without a frame when the scan of the
  stacks asks whether a return address is left over: it goes on in the
  other. 99.5% of the functions that call others are known so on amd64
  (98.5% before) and 99.8% on arm64 (98.9%), so fewer threads keep a
  switch waiting. `stale.vm`, `tests/fuzz/test_fuzz_frames.py`;
  docs/DESIGN.md 4.12.
- `ahead.vm` no longer fails when a stop catches another CPU with the lock
  of a process: a switch that has one attempt is started over then.

## 0.4.1 (2026-12-29)

The entries are in no order of time. `docs/releases/0.4.1.md` has the
short version.

- Version 0.4.1 (`kpb/__init__.py`, file headers, READMEs).
- The port (`port/sysutils/kpatch-build`) follows release 0.4.0, and is
  for arm64 (`aarch64`) too. `tools/vmtest/port-check.sh --arch arm64`
  checks it in the arm64 VM.
- README.uk.md is a full translation of README.md, section by section.
  It was a shorter text of its own, without the table of the options of
  `build` and the section "What cannot be live-patched".
- `kernel/README.md`, `docs/DESIGN.md`, `docs/ANALYSIS.md` and
  `docs/PUBLISHING.md` in Ukrainian, too: the `.uk.md` files next to
  them. README.uk.md and the Ukrainian overview link them.
- `build --per-thread` takes functions that have a `call`, a `ret` or a
  jump without a condition in their first five bytes, on amd64: 99.9% of
  the kernel's functions instead of 99.2%. The stub makes the call by a
  push of the address behind it in the function and a jump, and the scan
  of the stacks looks for that call in the bytes the function had,
  because the jump at the entry has overwritten it.
  `tests/realkernel/kpbmod/kpbmod_call.c`, `perthread.vm`;
  docs/DESIGN.md 4.9.
- `kernel/` tells a return address that a call long over has left on a
  stack in more cases: also where the function that was called, or the
  one that called the sleeper's, tests something and may return before
  it makes its frame. Of the functions that call others 98.5% are known
  for functions with a frame on amd64 and 98.9% on arm64 (92.7% on both
  before), so fewer sleeping threads keep a switch waiting.
  `tests/realkernel/stale.vm`, `tests/fuzz/test_fuzz_frames.py`;
  docs/DESIGN.md 4.12.
- A patch for a module knows the module's build by its code. Until now
  the number and a checksum of the names and sizes of its functions told
  it, and a build with another constant or with the fields of a structure
  in another order passed for the same one. The checksum now goes on over
  the code and its relocations; `kernel/` makes it when the module is
  linked. The kernel and the tool have to be of the same version for
  this: with one of them older, a patch that names a module is refused
  (`built for another foo.ko`). `tests/realkernel/extmod.vm`,
  `tests/fuzz/test_fuzz_modid.py`; docs/DESIGN.md 4.8.
- `build --change-data NAME`: a patch may change static data that the
  running kernel has, a function in a table of methods or the first
  value of a variable. `kernel/` writes the new values in the stop that
  writes the jumps and the old ones when the set is disabled; it does
  not enable a set whose data holds something else by then, and an
  unload waits for threads that have read an address of the patch from
  the data (`struct livepatch_md_data`, `kern.patch.<set>.data`). Tables
  of vnode operations that take theirs from a changed one are changed
  with it. A set may have data and no function. Without the option such
  a patch is refused as before. `tests/realkernel/data.vm`;
  docs/DESIGN.md 4.14.
- A changed constant that only functions of its file read comes along
  with the patch, together with those functions; it may change its size.
- A patch may add variables of `DPCPU_DEFINE()` and `VNET_DEFINE()`:
  every CPU, or every network stack, gets its own when the patch is
  loaded. Until now any change to these sets was refused, also in a file
  that only took such a variable away. A pointer in the first value is
  refused, and so are more bytes than the kernel has room for.
  `tests/realkernel/vars.vm`; docs/DESIGN.md section 2.
- `build` refuses a patch that gives a structure another layout. It
  compares the debug information of the original and of the patched
  objects (`kpb/dwarf.py`, `kpb/layout.py`) and names the structure and
  the member: until now such a patch was built without a word, and its
  code read a member that the objects of the running kernel do not have.
  `--layout-ok NAME` is for a structure of which no such object gets to
  the new code; `diff` and `extract` have it too. `tests/test_layout.py`,
  `tests/fuzz/test_fuzz_layout.py`; docs/DESIGN.md section 2.
- Fixed in `kernel/`, on FreeBSD 14: a switch panicked when the kernel
  stack of a sleeping process was out of memory at that moment, which
  FreeBSD 14 does when memory is short, or for processes that sleep long
  with `vm.swap_idle_enabled=1`. The stacks are brought back and read
  before the CPUs are stopped. FreeBSD 15 and later never take them out.
  `tests/realkernel/swapped.vm`; docs/DESIGN.md 4.3.
- `kernel/`: a switch with all threads at once stops the CPUs for a
  shorter time. The stacks of the threads that sleep are read before the
  stop, and in it only those of the threads that have run since. A thread
  that sleeps in the way costs one stop, not one for each of the 20
  attempts. `kern.patch.stop_time` counts the microseconds;
  `tests/realkernel/ahead.vm`; docs/DESIGN.md 4.3.
- Fixed in `kernel/`: a switch could find the thread that asked for it in
  a function where it was not, and fail each time, because a function of
  the switch had saved a register that looks like a return address. Seen
  with `kern.patch.unwind=0`. `tests/test_kernel_side.py`; docs/DESIGN.md
  4.3.
- The test kernel for FreeBSD 14 on amd64 (`LIVEPATCH-DEBUG14`) has
  `options VIMAGE`, which `vars.vm` needs.

## 0.4.0 (2026-12-27)

The entries are in no order of time. `docs/releases/0.4.0.md` has the
short version.

- Version 0.4.0 (`kpb/__init__.py`, file headers, READMEs).
- arm64, for functions of the kernel and of its modules. The tool
  compares, extracts and links arm64 objects (`kpb/a64.py`: the kernel's
  data is reached through a table of addresses, because a module is
  loaded further from the kernel than an instruction reaches), and
  `kernel/` has an arm64 part (`livepatch_machdep.c`, hooks in
  `link_elf.c`): the entry of a function gets a branch to a veneer in
  the kernel's text, which leads to the new code and takes back the
  signature of the return address (PAC) where the function had made one.
  A function of a module, too far from that text, gets what the veneer
  holds, or the branch to a veneer in the patch when the patch is built
  with `--per-thread`: such a set is switched thread by thread there,
  too. A return address that a call long over has left on a stack is
  told from a live one by the frame records. Run in QEMU:
  `tests/realkernel/suite-arm64.vm`, configurations `LIVEPATCH-ARM64`
  and `LIVEPATCH-ARM64-DEBUG`, `run-cycle.sh --arch arm64`;
  docs/DESIGN.md 4.13.
- `kernel/` sees a thread that is asleep below a call which has a probe
  of DTrace's kinst on it. The breakpoint of the probe took the place
  of the byte that tells a return address, so the function could be
  switched under the thread. `tests/realkernel/dtrace.vm`.
- `kernel/` sees a thread in the memory where DTrace's kinst runs the
  instruction under its breakpoint: one that sleeps in a page fault this
  instruction caused, or was interrupted there. Nothing on its stack
  named the function, which could be switched, or its patch unloaded,
  under the thread. `apply.sh` has kinst say which memory that is, also
  in a tree that an earlier version of it has changed
  (`kern.text_copies`; `tests/realkernel/dtrace.vm`; docs/DESIGN.md
  4.10).
- A switch that finds a thread in the code tries again, and the thread
  that asked for it no longer finds the address of the first try on its
  own stack, where `kernel/` kept it for the message. Where the frame
  pointers could not tell that word for a left-over one, every further
  try failed because of it and the message named the wrong thread. Seen
  on an arm64 debug kernel; the amd64 code had it too.
- On arm64 a probe of DTrace's kinst that is disabled no longer passes
  for a write of sdt when the instruction it puts back is a branch or a
  `nop`: `kernel/` went through its list of patches then while other
  CPUs could change it, and a debug kernel stopped there.
- The port (`port/sysutils/kpatch-build`) follows release 0.3.0 and
  installs `docs/PUBLISHING.md` with the other documents.
  `tools/vmtest/port-check.sh` goes on to `portlint -A`, `make package`,
  the package itself and `make install` in the VM
  (`tests/port/package.vm`), with packages that
  `tools/vmtest/fetch-packages.py` fetches on the host and checks
  against the sums of the catalogue.
- `kernel/` on arm64 sees a thread in an instruction that the linker has
  laid elsewhere (`ld.lld --fix-cortex-a53-843419`, 39 places in a
  kernel): it was in none of the functions the scan knows, and its own
  could be switched under it. The three functions that clean the
  instruction cache for a write of the kernel's text cannot be patched
  any more. `tests/realkernel/busy.vm`; docs/DESIGN.md 4.13.
- `build` for a kernel compiled by gcc: a part that gcc puts elsewhere
  (`foo.cold`) goes into the patch with its function. When only one of
  the two differed, the new code of the one went on in the old code of
  the other. The report lists the parts, and a warning says that
  `kernel/` does not see a thread in the old one. Two other functions of
  which one jumps into the middle of the other are refused.
- A patch whose unload is refused by a module in its file can be enabled
  again without a new load (`kernel/patches/kern_linker.c.diff`), unless
  another module of the file has been unloaded by then.
- A `kldunload` that is refused no longer leaves the SDT probe sites in
  the code of the patch to nobody: sdt had dropped them from its lists
  by the time `kernel/` said that a set was enabled. A site that was on
  stayed so when its probe was disabled, and one that was off did not
  fire any more. `tests/realkernel/dtrace.vm`.
- A patch that moves the lines of a `TUNABLE_INT()`, `TUNABLE_STR()` and
  the like is no longer refused with `linker set 'set_sysinit_set'
  changed`. These macros name what they make after their line; the tool
  pairs the names by the lines that the patch moves. Found with the fix
  for `ptrace(2)` in FreeBSD 14.5. docs/DESIGN.md 2.
- `build` warns of a changed function that never returns: the patch
  cannot be enabled, nor disabled, while a kernel thread runs in it. The
  fix of FreeBSD 14.5 for a record type of TLS 1.3 is one
  (`ktls_work_thread()`). README.md, "What cannot be live-patched".
- On arm64 a cumulative patch can replace a patch for a module thread by
  thread also when that one was built without `--per-thread`: `build`
  gives every patch for a module the room for the way out of the
  module's functions that one instruction can take. Before, the kernel
  switched all threads at once then ("more than one instruction leads to
  a replacement"), or not at all when the cumulative patch changes the
  path of a system call. docs/DESIGN.md 4.13.
- A patch for arm64 can be loaded by the boot loader of FreeBSD 14.5 and
  15.1 (`<name>_load="YES"` in `loader.conf`), which said "input/output
  error" and went on without it. docs/DESIGN.md 4.13.
- `kernel/` works on FreeBSD 14. The same files go into `stable/14`,
  `releng/14.5` and `releng/14.4`: `apply.sh` has a diff of its own for
  the place where `trap()` hands out the NMIs there
  (`patches/trap-nmi.c.diff`). SDT probes are not patched in place in
  these branches, so there is nothing to do for them. Test kernel:
  `tests/realkernel/LIVEPATCH-DEBUG14`; docs/CLOUD-TEST.md.
- `kernel/` applies to FreeBSD's `main`, `stable/15`, `releng/15.2` and
  `releng/15.1` as of 2026-12-26, and `apply.sh` has `patch(1)` make no
  guesses: in `main` and `stable/15`, where a disabled SDT probe is one
  `nop` now and not five, it would have put a line into a function that
  has no such variable any more. `kernel/` knows both forms.
  `tools/check-trees.sh` checks every week that it still applies.
  The test suite passes on a kernel of that day's `main`, and on
  15.2-RELEASE for amd64 and arm64, compiled with the LLVM 21 of that
  release; 130 fixes from `stable/15` were live patches of its kernel
  (docs/UPSTREAM.md, 2026-12-27).
- `build` takes a patch that changes a header read by assembly code.
  make rebuilds every `.S` file of the kernel after a change to a
  header that `genassym.c` reads, and the tool refused all such patches
  ("assembly sources changed"). It compiles these files too now, and
  refuses only a patch that changes their code, or a size or offset
  that `genassym.c` tells them.
- `build` takes several patches of which one changes what an earlier one
  has made (a fix and the fix for it, a cumulative patch); each was
  checked against the unpatched source.
- Two runs of `build` in one source tree wait for one another. They
  had compiled each other's patch into their objects.
- Functions with two names (`__strong_reference()`, `#pragma weak`), as
  in ZFS's `dbuf.c`, no longer stop the build of every patch for their
  file. A patch that turns a second name into a function, or back, is
  refused.
- A string that code reads from its middle, and the line number in a
  fail point, no longer count as static data that the patch renames or
  changes.
- A sysctl that the patch adds goes into the patch module, with its
  nodes, and a fail point with its sysctls: the kernel registers those
  of every module. They were refused as a changed linker set. A sysctl
  that leads to something in a module the patch is for is refused.
  `tests/realkernel/sysctl.vm`. When the file is part of the kernel and
  of a module, or of two modules, each brings the sysctl and the kernel
  registers one: `build` says so.
- A patch for a module that takes functions or data from another module
  (`alias_smedia.ko` from `libalias.ko`, `linux.ko` from
  `linux_common.ko`): the new code reaches them by position, as those of
  its own module, and `inspect` lists the other module as `refers to:`.
  The build warned that such a patch would not load, and it did not.
  `tests/realkernel/twomodules.vm`, `kpbuse.ko`.
- arm64: new code of a module can use a global variable that another
  source file of the module defines. It was refused.
- A patch that cannot be built because of one object it changes (a test
  module, say) names the part that has no problem and could be patched
  alone: `--only kernel`.
- `build` names the files when no object depends on what the patch
  changes, and asks about the architecture and the options too.
- `build` takes a patch that makes a global function or variable static,
  or takes `static` away and uses the name in another file. The first
  was refused ("not found in the kernel"); the second was reported as a
  symbol that is not there, or reached another file's static of the same
  name. docs/DESIGN.md 3.
- `build` takes a patch that adds a global function to a file which is
  part of several modules (`linux.ko` and `linux64.ko`): the copies got
  one name, and the link of the patch module failed with `duplicate
  symbol`. docs/DESIGN.md 3.
- Functions that differ only in `__LINE__` are told in three more cases:
  when the patch applies at other lines than it says, when several
  patches change the file, and for the function right above or below one
  that the patch adds or removes. They were patched without need. A
  number that the patch changes in the source is never taken for a line.
  docs/DESIGN.md 2.
- Functions with a `vn_lock()` below a change are no longer patched
  because of the number of their line. In a kernel without `INVARIANTS`
  this number goes to a call through a pointer, which the tool did not
  take for a call; nor did it know a number that is pushed, the seventh
  argument of a function on amd64. A fix of FreeBSD 15.1 in
  `vfs_vnops.c` replaced 17 functions for one. docs/DESIGN.md 2.
- A patch for up to 64 modules and 1024 functions (16 and 256 before; a
  kernel built with an earlier `kernel/` still takes no more than that).
  One cumulative patch of the kernel fixes of FreeBSD 15.1 changes 25
  modules and takes functions from three more.
- A patch for a function that the request to enable it is in
  (`amd64_syscall()`, `sysctl_root()`) needs `--per-thread`. `build`
  says so, and so does `kernel/`, after one try and not five.
  `tests/realkernel/perthread-kernel.vm`; docs/DESIGN.md 4.3.
- `--per-thread` takes functions that start with a test of a bit, `adc`,
  `sbb`, `setcc`, `cmovcc`, `bsr`, `cdqe`, a rotation, a shift by `%cl`
  or a `push` of memory: a fix of FreeBSD 15.1 changes one
  (`rack_update_pcm_ack()` of tcp_rack.ko, a `bt`). A kernel built with
  an earlier `kernel/` switches such a function with all threads at once.
  `tests/realkernel/perthread.vm`; docs/DESIGN.md 4.9.
- arm64: a switch thread by thread takes functions that start with the
  address of a page (`adrp`, `adr`), with a test that branches (`cbz`,
  `cbnz`, `tbz`, `tbnz`) or with the barrier `dmb`, 99.4% of a kernel's
  instead of 96.5%. The stub
  loads the address, and turns the test round to choose between two
  addresses. `tests/realkernel/perthread-arm64.vm`; docs/DESIGN.md 4.13.
- A patch that brings a fail point (fail(9)) can be unloaded while the
  fail point is set. FreeBSD keeps the setting in a list with a pointer
  into the module that is gone, and the next `sysctl -a` could panic the
  kernel; `kernel/` takes it back. For a kernel without that `build` says
  to set the fail point to `off` first. `tests/realkernel/sysctl.vm`;
  docs/DESIGN.md 2.
- `build` takes along a global variable that a patch adds to a file for
  another file to use, and a new sysctl, when no function of that file
  changes. They were left out: the patch was built with a warning that the
  variable is missing, and the kernel did not load it; a sysctl alone
  was missing without a word. docs/DESIGN.md 2.
- `build` leaves no `FILE.orig` in the source tree, and does not write
  over one that is there. FreeBSD's `patch(1)` makes such a file of each
  source it changes, GNU's of one in which a hunk has moved.
- `tools/vmtest/run-cycle.sh` holds the lock of the source tree while it
  builds the kernel, as `kpatch-build` does while a patch is in the
  tree: a second cycle, for the other architecture, waits.
- README.md, "What cannot be live-patched": how to make a fix fit that
  gives a table or a variable another value, with an example from
  FreeBSD 15.1. The error for such a patch names the place, and a patch
  that only adds functions gets an error of its own.
- `docs/ANALYSIS.md`: the findings C1 to C5 in `buildpatch(8)` run on
  test modules, C1 also on a real kernel and counted in `GENERIC`; C5
  is harmless, C7 (NULL as the source file) and C8 (`sh_info`) are new.
  `docs/drafts/C1-C5-note.md`: a note about them for the owner to send.

## 0.3.0 (2026-12-22)

The newest change comes first, so an entry can extend one further down.
`docs/releases/0.3.0.md` has the short version.

- Version 0.3.0 (`kpb/__init__.py`, file headers, READMEs).
- The DTrace SDT probes that a module defines itself fire in the new
  code of its functions too (`kernel/` only). sdt would not let the
  module go while a patch has a site of its probes, so the tool puts
  the records into a linker set of their own (`livepatch_sites`), and
  `kernel/` writes such a site when sdt writes one of the same probe in
  the module's code (`kern.patch.probe_follows`). The module still
  comes and goes while the patch is loaded. Only the sites of a probe
  that has none in the module's code, or that another module defines,
  are left out with a warning. `tests/realkernel/dtrace.vm`,
  `kpbmod_sdt.c`, `module-sdt.patch`.
- A review of the whole tool on 2026-12-21 found defects that a patch
  could meet, all fixed here:
  - New code that takes the address of a changed function gets the
    address of the function in the kernel, not of its new copy. The
    kernel keeps such an address (a callout that sets itself again),
    and jumped into the unloaded module: a patch for `loadav()` was a
    page fault two seconds after its `kldunload`. Comparisons with an
    address the kernel holds were wrong too. Calls still go to the new
    code directly. The report warns about functions that only the patch
    has when their address is taken. `tests/realkernel/callout.vm`.
  - The end of an array (`&tbl[N]`, where a loop stops) and other places
    outside an object belong to the object they were made from. Those of
    a `static const` array led to a copy in the patch while its start
    was the kernel's, so the loop would have run past the kernel's
    array; those of a writable one had the patch refused, in 13
    functions of a small kernel (`kern_jail_set()`, `kern_jail_get()`).
  - `build` refuses a source tree that is not the one the kernel was
    built from. A tree updated after the build put the update into the
    patch along with the fix, without a word. The original source of
    each object the patch changes is compiled as the build compiled it
    and compared with the code in `kernel.full` (or the module) and
    with the object; `--skip-build-check`, which was for modules built
    outside the kernel build, leaves this out too. Sources newer than
    their objects that the patch does not touch are named, and an
    assembly file among them no longer reads as one that the patch
    changes.
  - A diff is read by the line counts of its hunks: a removed line that
    starts with `-- ` was taken for the name of a file. Lines are
    counted as `patch(1)` and the compiler do: a form feed (old sources
    have them between functions) no longer counts as one, which moved
    every line below it in the check for `__LINE__`-only changes.
  - Two symbols whose names differ only in what C cannot write (the
    static `count` of `go()`, which is `go.count`, and a `go_count`)
    were given one name in the patch: `build` stopped with "listed
    twice". A patched function named with a dot, as gcc names a part of
    a function, did not compile.
  - Writable statics of one name in one function are paired by their
    order in the file. A patch that changed their order, or took one
    away and added another, was built with the new code using the
    variable of the wrong block. Such a patch is refused now, and one
    whose new code uses statics that only their order tells apart gets
    a warning; so do the parts that clang makes of a static structure
    (`x.0`, `x.1`) when the patch names the structure.
  - `kernel/` says why a set cannot be enabled after a module in its
    file has refused the unload (`tests/realkernel/veto.vm`); there was
    only "No such file or directory".
  - `build` refuses a patch with more functions or relocation records
    than `kernel/` takes in one module (256, 4096); before, `kldload`
    said "bad function list".
- A patch for the module of a port: `tests/realkernel/port.vm` patches
  `re_probe()` of `if_re.ko`, the driver of `net/realtek-re-kmod`,
  built as the port builds it from its source (fetched at the commit
  the port names, `tests/realkernel/ports/re/SOURCE`,
  `tools/vmtest/fetch-source.sh`), on a device that QEMU has and the
  driver does not take. Three things it found in the tool, fixed:
  - bmake compares times in whole seconds: a file patched in the second
    in which its object was made looked no newer, and `make -n` had
    nothing to rebuild. The patched files are dated a second ahead
    while the tree is patched, and get their times back.
  - The driver writes the date and time of its build into `.comment`
    (`__FBSDID()` with `__DATE__` and `__TIME__`), so its object never
    compiles to the same bytes again, and the check that the module was
    built with the commands of its make refused it. A section that is
    not loaded and differs only so no longer counts; a loaded one asks
    for `SOURCE_DATE_EPOCH`, and the compiles of one run share one.
  - clang numbers names it has to set apart through the whole file (a
    static of a block, `f.buf.263`; the table of a switch), and a
    string that the patch adds renumbers them: one `printf` marked
    seven functions as changed and made a new copy of a static. Tables
    are now told by their contents and statics paired in the order of
    their numbers (`renamed` in the report); new code that uses a
    static of a name the patch adds one more of is refused.
- `snapshot` keeps the build directory of a kernel built without meta
  mode too, when the compiler wrote its `.depend` files (the kernel's
  build always asks it to). The manifest (format 2, `"commands":
  "make"`) lists the sources those files name and the makefiles make
  reads (`make -V .MAKE.MAKEFILES`, `--make` names the make), each
  held to the time of what was built from it. A `build` in the
  directory unpacked from it takes the commands from `make -n` and
  keeps those of the objects whose `.depend` files name a patched
  file; a patched file that no object reads is refused unless it is a
  C source or header. On `LIVEPATCH-DEBUG` the 29 patch modules of the
  VM suite built in the unpacked directory were those of the whole
  one, byte for byte.
- A followed shadow variable (`kernel/`) also goes with a page, named by
  its `struct vm_page`: `kernel/patches/vm_page.c.diff` has
  `vm_page_free_prep()`, which every page goes through on its way back
  to the free pages, report it (`LIVEPATCH_PAGE_FREED()`). The
  destructor runs there, possibly with the VM's locks held, that of
  `kernel_object` for a page of `kmem_malloc(9)`; the record of the
  variable waits for a call that may sleep, because `free(9)` of one
  larger than the zones of `malloc(9)` would take that lock again
  (`kern.patch.shadow_late` counts them). `follow.vm` checks pages of
  `vm_page_alloc_noobj(9)` and of `kmem_malloc(9)`.
- `build` compares the compiler with the kernel's as Linux's
  `kpatch-build` does: besides the version, an empty object it compiles
  must carry the `.comment` string that `kernel.full` has, so another
  build of the same version (another vendor's clang 19.1.7) is refused.
  The flags that select the target keep their values when the compiler
  is asked: `-target x86_64-unknown-freebsd15.0` of the kernel's
  commands is two arguments, and `--version` was given the target
  `--sysroot=...`.
- The SDT probe sites that a patch carries were tested on the two
  upstream kernel sides (`tests/realkernel/sdt-upstream.vm`; the
  `KPATCH-DEBUG` config builds DTrace and sdt now): a probe enabled
  after the patch was loaded fires in the new code, one enabled before
  stays silent there until it is enabled again.
- A followed shadow variable (`kernel/`) also goes with memory that
  `kmem_free(9)` gives back, that of `kmem_malloc(9)` and
  `kmem_alloc_contig(9)`: `kernel/patches/vm_kern.c.diff`, which
  `apply.sh` applies with the other two allocator diffs. An
  allocation of `malloc(9)` larger than its zones is reported by
  `free(9)` and again by `kmem_free(9)`, which finds nothing then.
  `follow.vm` checks both.
- fbt loaded while a function is patched (`kernel/`) makes the probes
  it left out for it once the patch is gone, without being loaded
  again: `subr_textown.c` notes the functions it leaves out
  (`kern.text_left`), and `apply.sh` gives fbt the blanket provider
  operation that DTrace calls whenever it wants probes, which makes
  those whose entries are no longer claimed. The notes of a module go
  with the module, before DTrace takes its probes away, and all of
  them with fbt. A tree that `apply.sh` changed before gets the new
  lines (`fbt: older` with `-n`). `dtrace.vm` checks it on the kernel
  and on a module that comes and goes with a note; kinst, which makes
  its probes when they are asked for, had them already.
- The sleeper of `stale.vm` is made again when an interrupt wrote where
  it was to sleep, over its left-over word or next to it
  (`debug.kpbmod.stale_again`): two runs of the suite in a row had
  stopped there so.
- A shadow variable of an object that is not the start of its memory
  goes with that memory (`kernel/`): `livepatch_shadow_within(obj, id,
  base, mflags)` names where the memory begins, the outer structure of
  a member or the base of an item of a per-CPU zone
  (`zpcpu_offset_to_base()`), and the variable goes when `base` is
  freed while its id is followed. A second call moves it, one with
  `obj` as `base` takes it back; `kern.patch.shadow_within` counts
  them. The fuzz test of the table does it under random operations
  (three more mistakes it must find), and `follow.vm` with a member of
  a structure and the items of a per-CPU zone.
- `kpatch-build index` signs the list of published patches:
  `--sign-key KEY` has openssl(1) sign the list (`openssl dgst -sha256
  -sign`, RSA or EC keys) into `INDEX.json.sig`, and `--pubkey KEY`
  (with `--select`, `--verify`, or alone) reads the list only when that
  is a signature of its bytes by the publisher's key. The list names
  every module by its SHA-256, so a checked list vouches for the files
  it describes. A machine without the tool checks it with `openssl dgst
  -sha256 -verify` of the base system; signatures were checked both
  ways against FreeBSD 15.2's openssl in the VM (docs/PUBLISHING.md).
- The list of `index` says when it was written (`"issued"`, seconds
  since 1970, always later than the list it was written over), so that
  an older signed list cannot be served for the newest: with
  `--pubkey`, `--seen FILE` refuses a list written before the one
  taken last (whose time `FILE` records), and `--max-age DAYS` one
  written more than that many days ago. Lists written before have no
  time of issue; they read as before, but not with these two options.
- `tools/vmtest/vm.py` boots every `@reboot` in a new QEMU. QEMU keeps
  the code it has translated across a reset of the guest, and the
  guest's memory keeps what the boot before left in it: in the boots
  of `preload.vm` that hung (2026-12-16, and again in a loop of
  boots on 2026-12-20) a kernel stack lay on a page that still held a
  library's code from an earlier boot, of which QEMU had 14366
  translations; every write to that stack went through QEMU's check
  for changed code, and its CPU no longer came out of the timer
  interrupt. Nothing of `kernel/` was involved (docs/UPSTREAM.md,
  2026-12-20). QEMU now always runs with `-no-reboot`, a reboot that
  no `@reboot` asked for ends the run, and `--no-reboot` is gone.
- A program could panic a kernel with `kernel/` while a set was
  switched (fixed): the outermost frame of a thread that came from
  user mode keeps the program's `%rbp`, and `livepatch_md_frame_up()`
  worked out the end of a frame as `up + 16`, which wraps for -8 or
  -16; the test for left-over return addresses could then read
  address 0. It now compares without a sum. A new fuzz target found
  it, and a sleeper of the test module under a frame pointer of -8
  reproduced it in `stale.vm` (`Fatal trap 12`, address 0, on
  `LIVEPATCH-DEBUG`).
- Fuzz targets for C code of `kernel/`, compiled on the host with
  AddressSanitizer and UndefinedBehaviorSanitizer:
  `tests/fuzz/test_fuzz_shadow.py` runs the shadow variables under
  random operations, with what other CPUs do in the middle of a step,
  against a model; `tests/fuzz/test_fuzz_stale.py` runs
  `livepatch_stale()` on random stacks against the three arguments of
  docs/DESIGN.md 4.12. Each also builds the code with known mistakes
  and must find them.
- The table of the shadow variables gets smaller again (`kernel/`),
  and the tables it is done with are freed. A table that had grown
  to 2^20 chains (8 MB) stayed when the variables were gone, and the
  tables it had outgrown with it. Now, below one variable in 32
  chains, a table with four, sixteen or more times fewer chains is
  made, never fewer than 1024; `livepatch_shadow_free_all()` fills it
  at once. A free reads the table without a lock in a critical
  section, and a call that may sleep frees the tables that are done
  with after `cpus_fence_seq_cst()` and `quiesce_all_critical()`, as
  lock profiling frees its records. docs/DESIGN.md 4.7.
- The start of a switch thread by thread no longer stops the CPUs
  when it has no stack to read (`kernel/`): every disable, and every
  enable on a kernel with a `nop` at the entries. Its jumps are
  written while the other CPUs run, as Linux writes its text: a
  breakpoint over the first byte, the rest of the jump, the first
  byte, and a round of interrupts to every CPU between the steps; a
  CPU that meets such a breakpoint meanwhile goes where the jump
  leads. The first byte is written a second time after its round,
  for QEMU, which can keep code it translated while the byte was
  written. The trap code asks about a breakpoint before DTrace does,
  and only while such a write is made (`kernel/patches/exception.S.diff`,
  `trap.c.diff` for FRED); the threads are marked one by one, and a
  thread that is made meanwhile marks itself (`kern_thread.c.diff`,
  `kern_fork.c.diff`). `kern.patch.pokes` and `kern.patch.poke_traps`
  count; `kern.patch.transition_poke=0` stops the CPUs for the start
  as before. docs/DESIGN.md 4.4, 4.9.
- A few more functions can be switched thread by thread: 99.2% of
  the patchable functions of the test kernels instead of 98.9%. A
  function that starts with a loop was refused because of one byte:
  the compiler aligns the head of the loop with a long `nop` behind
  the frame, sixteen bytes together, and a stub took fifteen. The
  first instructions may now fill the sixteen bytes a stub has room
  for, a `nop` may have any length, and a `push` of an immediate,
  `bswap`, `pause`, `rdtsc`, `rdtscp`, `lfence`, `mfence` and `sfence`
  are taken too. What is left starts with a `call` (four in five), or
  with what changes the interrupt flag or a control register, which
  stays out on purpose. `tests/realkernel/perthread.vm` runs three
  more functions written by hand through their stubs.
- `build` puts the source tree back when a signal ends it. `SIGTERM`
  and `SIGHUP` used to end the tool where it stood, with the patch
  still in the sources, and the next make there built from them
  without a word. They now end the build as an error does, sources
  and timestamps first (exit code 128 + the signal), and no signal,
  Ctrl-C included, ends a `patch` halfway or comes between the steps
  of the way back. A signal that is ignored (`nohup`) stays ignored.
  After `SIGKILL`, which nothing can handle, the next build with that
  patch says that it is in the sources already.
- A return address left over in the variables of the scheduler no
  longer keeps a switch waiting (`kernel/`). A thread that sleeps has
  the variables of the function that called `cpu_switch()` below its
  innermost frame, where the test of left-over words did not look,
  and they are written on some paths and not on others: in a run of
  the suite on `LIVEPATCH-NOP` the taskqueue thread of `mca(4)` kept
  an address of the patch's `mca_scan()` there, and a disable failed
  500 times with `EBUSY`. When that function makes its frame first,
  those words are its own storage, and they count as left over
  (`kern.patch.unwind=2`). `tests/test_kernel_side.py` runs
  `livepatch_stale()` on a made-up stack on the host. docs/DESIGN.md
  4.12.
- `tools/vmtest/vm.py`: when a guest does not answer, ddb also gives
  the backtrace of every thread that is on a CPU and not its idle
  thread, not only of the one where the NMI stopped. A guest whose
  disk interrupt thread kept a CPU was left with only that CPU's
  registers to tell why. It also reads the status of a command only
  with the end of its line: a status of 124 that came in two pieces
  was read as 12.
- `tests/realkernel/perthread.vm` waits for the end of a switch thread
  by thread that nobody is in the way of. A stop that finds the lock
  of a process held leaves the switch to its thread for a moment
  (docs/DESIGN.md 4.9), and a run of the suite on `LIVEPATCH-DEBUG`
  read `transition` in that moment.
- The table of the shadow variables grows with them (`kernel/`). It
  had 1024 chains for any number of variables, so with many of them
  every lookup walked a long chain under the spin mutex, and with an
  id followed nearly every `free(9)` in the kernel took that mutex.
  Now a table with four times the chains is made at two variables a
  chain, up to 2^20 chains, and the calls move the chains over a few
  at a time; a free still reads one head without the mutex.
  `kern.patch.shadow_chains` shows the size. The hash is a
  multiplication now: addresses of objects of one size differ in few
  bits. `tests/test_kernel_side.py` runs the table on the host,
  `tests/realkernel/follow.vm` makes 120000 variables in three threads
  at once. docs/DESIGN.md 4.7.
- A return address left over on a stack is told from a live one in
  more cases (`kernel/`): the code that called the function a thread
  waits in is now looked up in every module that is loaded, not only
  in the kernel, the patches and the modules they change. A thread
  that sleeps in a driver nobody patches, with such a word in its
  frame next to what an interrupt left there, no longer keeps a set
  out. `tests/realkernel/stale.vm` has that sleeper. docs/DESIGN.md
  4.12.
- Still more functions can be switched thread by thread: 98.9% of the
  patchable functions of the test kernels instead of 95%. The first
  instructions of a function, which a stub runs in its place, may now
  be a test with an immediate (`testb $1, 4(%rdi)`), an operation on
  16 bits, `inc`, `dec`, `not`, `neg`, a shift, `imul`, `xchg`, a mov
  of an immediate to a register of 8 or 64 bits, any of those that
  write memory with a `lock` prefix, and a jump on a condition: the
  stub gets a copy of the jump with 32 bits of distance that aims at
  the same place in the function. A function whose jump aims at one of
  those first instructions, or whose first instructions do not fit
  into a stub with the longer jumps, is switched with all threads at
  once as before. What is left starts with a `call`, which a stub
  cannot run (docs/DESIGN.md 4.9). The rule is still the kernel's and
  the tool's, compared on random code; `tests/realkernel/perthread.vm`
  runs three functions written by hand through their stubs
  (`kpbmod_entry.c`, `module-entry.patch`).
- Machine checks wait for a switch too (`kernel/`). They were the case
  left over from the NMIs: a function that `mca_intr()` calls, switched
  at the moment of a machine check. The handler now asks first
  (`patches/mca.c.diff`): a machine check that comes while the CPUs
  are stopped, and that the interrupted code can be returned to after,
  is put off, and its CPU calls the handler when the switch is over;
  the banks still hold what was recorded. One that cannot be returned
  from is not put off (the kernel stops for it at once).
  `kern.patch.mc_held` and `kern.patch.mc_again` count, and
  `kern.patch.mc_seen` the machine checks as such. `mca_intr()` joins
  the functions that `build` refuses a patch for on this kernel side.
  `tests/realkernel/mce.vm` (in `--suite`): 200 machine checks a
  second from QEMU while sets are switched, one of them a patch for
  `mca_scan()`, which the handler runs. docs/DESIGN.md 4.11.
- `tools/vmtest/vm.py`: `@mce PER_SECOND` sends the guest machine
  checks through QEMU's monitor while the next command runs (an
  uncorrected error that is not enabled, which FreeBSD returns from).
  Before they begin the guest is made to fill QEMU's buffer of
  translated code when it is more than half full: QEMU empties it
  then, and not in the middle of the machine checks, where a CPU that
  has to have its handler translated again gets the next one too
  early and QEMU resets the guest.
- `build --kernel-patch PATCH` (with `--module-dir`): one patch module
  for the kernel and a module built outside its build, which were two
  patches. The positional patches stay those for the module's sources;
  `--kernel-patch` names a diff for the kernel's tree
  (`--kernel-strip N` when its names are cut differently from `-p`),
  which may change modules built with the kernel too. Each build is
  asked for itself, from its meta files or by its make; the module's
  make is asked about the files of both diffs, for a header of the
  tree that the module reads. The two halves are one set and are
  switched together, and the new code of the module may call a
  function that the kernel's half adds: `build` no longer warns that
  the kernel lacks an external which another object of the same patch
  defines. `tests/realkernel/extmod.vm` has such a patch (`ext_both`).
- More return addresses left over on a stack are told from live ones
  (`kernel/`). The frames alone gave up after a call through a pointer
  and next to the words of a context that an interrupt had saved; a
  buffer nobody fills keeps those as it keeps a return address, and
  `stale.vm` was refused by one in a run of the suite. Now the code
  that called the function of the frame below the word decides as
  well: inside a function that makes its frame first, the frame above
  the word is that function's and the word lies in its own storage.
  `kern.patch.unwind=2` (the default; `1` is the rule as it was).
  `stale.vm` has a sleeper for each case, and the test module clears
  the stack before it makes one.
- `kernel/` checks the new functions and the hooks of a patch again
  when a module that the patch changes is loaded after it. The
  relocations of the patch are applied a second time then, and a
  damaged record could get its hook from a symbol of that module: NULL
  (no hook) while the module was not there, so the patch loaded, and an
  address in the module afterwards, which nothing looked at. Such a
  patch now keeps the module out (`hook for cc_dctcp.ko is not a
  function of the module`). No tool writes such a record. Found by
  reading the code after a fuzz run; `tests/fuzz/fuzzmod.py` now makes
  these copies on purpose (kind `k`: refused when the module is loaded
  first, the module kept out when the patch is), and no longer expects
  a refusal for a hook at a symbol that keeps the value 0 of the file
  (a section the kernel does not load), which is no hook.
- `build --per-thread`: a patch that is switched thread by thread
  (`kernel/` only). Enabling and disabling such a set do not wait for a
  moment at which no thread is in its functions, and do not fail with
  `EBUSY` when there is none: the write to `enable` returns, every
  thread outside the functions runs the other code from then on, a
  thread inside one finishes it in the code it is in, and a kernel
  thread completes the switch when the last one has left.
  `kern.patch.transition` shows the switch and who is left
  (`kern.patch.<set>.transition`, `.per_thread`,
  `kern.patch.transition_period`); writing the other value to `enable`
  turns it round. In the module: bit 1 of the set flags
  (`LIVEPATCH_SET_PERTHREAD`) and 48 bytes of executable room for each
  function behind the symbol `livepatch_stubs`, where the kernel writes
  the stubs that choose the code by a bit of the running thread
  (`TDF_LIVEPATCH`). A function must start with instructions that can
  run in a stub and no jump may aim into them: `build` checks both and
  names the functions that fail, `kernel-info --functions` counts the
  ones that pass (95% of the test kernel's), `inspect` prints
  `per-thread` and checks the room. A cumulative patch can be switched
  so too. `tests/realkernel/perthread.vm` (in `--suite`);
  docs/DESIGN.md 4.9.
- More functions can be switched thread by thread: the first
  instructions of a function, which a stub runs in its place, may now
  read and write memory that registers address, `%gs` at a fixed
  offset (the load of `curthread`), or `%rip` (a global variable: the
  stub gives the instruction the displacement that reaches the same
  place from where it is). 95% of the patchable functions of the test
  kernels start so (76 to 80% before), 96% of `LIVEPATCH-GENERIC`.
  The rule is the kernel's and the tool's (`livepatch_md_movable()`,
  `x86.movable()`), compared on random code by a test.
- `kernel/` checks by itself that no jump of a function aims into the
  first instructions that a stub runs in its place (so far only the
  tool did, when it built the patch): it reads the function with a
  decoder of instruction lengths of its own, and switches a set with
  such a function, or with one it cannot read, with all threads at
  once. No function of the test kernels is one.
- A switch thread by thread no longer waits for a thread to be caught
  outside the functions, nor for one that sleeps there for good
  (`kernel/`). A thread that a scan cannot move changes sides by
  itself the next time it returns to user mode (an AST,
  `kern.patch.crossed`), so one that keeps coming back into the
  function between two scans is not missed. `sysctl
  kern.patch.transition_wake=1` wakes the threads that sleep in the
  way when a signal could end their sleep: the system call starts
  again in the other code, as after a signal whose handler does
  nothing (`nanosleep(2)`, `select(2)` and `poll(2)` return `EINTR`
  instead, so it is done on request only; `kern.patch.woken`). Threads
  of the kernel and sleeps no signal ends are not helped.
  `tests/realkernel/perthread.vm`; docs/DESIGN.md 4.9.
- A switch thread by thread no longer stops every CPU to read the
  stacks (`kernel/`). A scan reads the threads that are off the CPUs
  one by one, each under its thread lock, with nothing stopped; the
  CPUs stop only for the threads that were on one, and only when no
  other thread is in the way. While a switch waits for a sleeper,
  nothing stops. The stubs are left in the same way before the switch
  ends, so the next one writes them without looking.
  `kern.patch.stops` and `kern.patch.stop_stacks` count the stops and
  the stacks read in them.
- Kernels built with `-fpatchable-function-entry=5`
  (`tests/realkernel/LIVEPATCH-NOP`): `nop` in all its forms is an
  instruction a stub can run, so every C function of such a kernel can
  be switched thread by thread (99.9% of the test kernel's patchable
  functions, 95% without the option), and since one instruction makes
  room for the jump there, the start of a switch reads no stack at all
  (4 stacks of 83 threads for a whole switch in the test).
  `kernel-info --functions` counts the functions with such an entry.
  `tests/realkernel/nop.vm`; docs/DESIGN.md 4.9.
- DTrace and a live patch no longer write over each other (`kernel/`,
  finding A3). The kernel side does not redirect a function with a
  probe in the bytes its jump replaces (a breakpoint of fbt or kinst
  where an instruction starts, an enabled sdt tracepoint), and the
  three providers leave the entries it has patched alone: a probe
  there can be enabled, is not written and does not fire.
  `sys/kern/subr_textown.c` and `sys/sys/textown.h` (in every kernel)
  keep the list of those entries, worked out from the text whenever the
  CPUs are stopped; `kern.text_claims` and `kern.text_refusals` show
  it. `kernel/apply.sh` puts the question into the providers:
  `patches/sdt_machdep.c.diff` for sdt, and lines of its own inserted
  into fbt and kinst, which are under the CDDL (no diff of them is kept
  here). A module that comes under an enabled patch is now redirected
  with the CPUs stopped. `tests/realkernel/dtrace.vm` (in `--suite`)
  runs the guest's `dtrace` against both orders; the `LIVEPATCH-*`
  configs build the DTrace modules for it. docs/DESIGN.md 4.10.
- A changed function with DTrace SDT probes in it can be patched. Its
  probe sites are records of a linker set that move with its code,
  which `build` took for a change of the set and refused. They are now
  compared function by function (`tests/realkernel/cache-purge.patch`).
- The SDT probes of a changed function fire in its new code. The patch
  carries the records of the probe sites of the functions it defines
  (`set_sdt_tracepoint_set`), bound to the new code, when the probe is
  a global symbol of the kernel; `build` says how many go in, and
  warns about a site it leaves out (a static probe, one of another
  module). sdt takes the records at the load of the patch like those of
  any module. On `kernel/` a probe that was enabled before the patch
  came fires there too: its sites in the new code are written at the
  end of the next stop of the CPUs (`kern.patch.probe_sites`).
- A probe that DTrace enabled or disabled while its function was
  patched is in that state when the patch goes (`kernel/`). The
  providers now ask with `text_claimed_write()`, which notes the write
  that was kept out; the stop after which the place is no longer
  claimed makes it (`kern.text_deferred`). Until now a probe enabled
  under a patch stayed silent until it was enabled again.
  `kernel/apply.sh` rewrites the question of an earlier version in a
  tree that has it. `tests/realkernel/dtrace.vm`, with
  `priv-check.patch` (a function with four probe sites);
  `tests/fuzz/fuzz.vm` damages the records of the sites in a fifth
  group of modules.
- A return address left over on a stack no longer keeps a set from
  being switched (`kernel/`). The scan of the kernel stacks took every
  return address into the code that a switch changes for a thread
  inside it, also one that a call long over had left under a buffer
  nobody filled: such a sleeper made every attempt fail with `EBUSY`.
  The scan now follows the frame pointers of the stack. A word that is
  not the return address of a frame in the chain, with no trap frame
  beside it, after a call of a function that makes its frame before
  anything else, was left over and is passed by; everything else
  counts as before. `kern.patch.stale` counts those words,
  `kern.patch.unwind=0` turns the test off. `tests/realkernel/stale.vm`
  (in `--suite`) makes such a sleeper with the test module and
  switches a set past it both ways. docs/DESIGN.md 4.12.
- Shadow variables can go with their objects (`kernel/`). A variable
  left behind when its object is freed is found again by whatever is
  allocated at that address next, and until now only the patch could
  free it, in a destructor it had to change for that.
  `livepatch_shadow_follow(id, dtor)` has the kernel do it: `free(9)`,
  `zfree(9)`, `uma_zfree(9)` and `uma_zfree_smr(9)` report the address
  they are given while an id is followed (`patches/kern_malloc.c.diff`,
  `patches/uma_core.c.diff`; one read of a variable when none is), and
  a variable of a followed id at that address is freed after its
  destructor, which can still read the object.
  `livepatch_shadow_unfollow()` ends it, and so do
  `livepatch_shadow_free_all()` and the unload of the destructor's
  module; all of them wait for destructors under way.
  `kern.patch.shadow_followed`, `kern.patch.shadow_freed`.
  `hooks-template --shadow` writes a `pre_patch` callback that follows
  the id and a `post_patch` that takes it back after a failed switch.
  `tests/realkernel/follow.vm` (in `--suite`); docs/DESIGN.md 4.7.
- A hooks file may have code that reads through the GOT (with clang up
  to 18 any function with a stack protector does: the guard). `build`
  rewrites those references in the module as it does in the code of a
  patch; the kernel refused such a module at the load ("unexpected
  relocation type 42").
- `build --module-dir DIR`: a patch for a module that was built outside
  the kernel build, a port or a driver of one's own (`kernel/` only).
  `DIR` is the directory of the module's `Makefile`, with the module
  built there; the patches are for its sources and apply in that
  directory (`--module-src` picks it when `--module-dir` is given more
  than once), and the kernel's sources are left alone. The module's
  own make says where the objects are and how they are compiled, with
  `SYSDIR=SRCDIR/sys` and what `--module-make-arg` adds. Before it
  trusts those commands the tool compiles the affected objects as the
  build did and compares them with the module's; a module built with
  other arguments, or from other sources, stops the build
  (`--skip-build-check`). A module without `foo.ko.full`, as a port
  builds one, no longer leaves static symbols of one name ambiguous:
  the objects next to the module are fitted to its symbol table, and
  a symbol is refused as ambiguous only when they cannot tell either.
  `tests/realkernel/extmod.vm` with the test module
  `tests/realkernel/extmod` (in `--suite`); docs/DESIGN.md 4.8.
- Published kernels: `kpatch-build snapshot` and `kpatch-build index`
  (docs/PUBLISHING.md). `snapshot` writes an archive of a kernel build
  directory without what a later `build` does not read (the kernel's
  objects, the split debug files), for a kernel built in meta mode,
  and a manifest with the build-id and the SHA-256 of every source
  file the build read. `build` in a directory unpacked from one takes
  the commands from the meta files and first checks the place, the
  kernel, the links into the source tree and the sources against the
  manifest: a tree of another revision is refused instead of patched. `index` writes a list of
  patch modules (file, size, SHA-256, the kernel's build-id, sets,
  modules), prints the entries for one kernel (`--select BUILD-ID` or
  `running`) and compares fetched files with it (`--verify DIR`).
- NMIs are held back while a switch is made (`kernel/`). An NMI does
  not wait for the stopped CPUs, and its handlers (hwpmc(4) profiling,
  a watchdog, a request to stop) could run a function whose entry was
  being written, or old and new code of one change. The handler of an
  NMI now asks first (`patches/cpu_machdep.c.diff`): one that comes
  while the CPUs are stopped for a switch is put off, and its CPU sends
  itself the NMI again when the switch is over; the stop waits for the
  handlers that had begun before. `kern.patch.nmi_held` and
  `kern.patch.nmi_resent` count that. So a function that NMI handlers
  call can be patched like any other. `trap()`, `trap_fred_k()`,
  `trap_fred_u()` and `nmi_handle_intr()` run before the question is
  asked: `build` refuses a patch for one of them on this kernel side,
  and the kernel refuses to load one. `tests/realkernel/nmi.vm` (in
  `--suite`): 400 NMIs a second from QEMU while sets are switched, one
  of them a patch for the function that the test module's NMI handler
  counts in. docs/DESIGN.md 4.11.
- `tools/vmtest/vm.py`: `@nmi PER_SECOND` sends the guest NMIs through
  QEMU's QMP socket while the next command runs; a guest that does not
  answer has the registers of every CPU printed from the monitor
  before the NMI that asks for ddb; savecore's line about the panic of
  an earlier boot is no longer read as a panic.
- `tools/vmtest/vm.py` types long command lines in pieces (the guest's
  console kept 384 characters of a line that came at once and lost the
  rest), and says why a command did not end: the state of the guest,
  or, through an NMI, of the kernel in ddb.
- A FreeBSD port of the last release, `port/sysutils/kpatch-build`
  (not in the ports tree): the command, the tool under
  `share/kpatch-build`, `kernel/` for reference, the documentation.
  `tools/port-distinfo.sh X.Y.Z` points it at a release;
  `tools/vmtest/port-check.sh` stages it in the test VM with the
  framework of the ports tree.
- Hooks of a patch for a module that comes and goes: `build
  --obj-coming MODULE.ko=FUNC` and `--obj-going MODULE.ko=FUNC`
  (repeatable; functions of the `--hooks` file). `coming` runs when the
  patch's functions in that module have come into effect (the patch is
  enabled with the module loaded, or the module is loaded under the
  enabled patch, before any of its code), `going` when they go (the
  patch is disabled, or the module is unloaded). In the module they
  are a list behind the symbol `livepatch_objhooks` (`kernel/` only);
  `inspect` prints them, `hooks-template --module MODULE.ko` writes
  the two functions to start from. `tests/realkernel/objhooks.vm` (in
  `--suite`); the fuzz run of the kernel side damages the list too.
- `build --replace-set SET` (repeatable): a cumulative patch that takes
  the place of the sets it names and leaves the other enabled ones
  alone, so that independent fixes can be updated one at a time. In the
  module the names are a list behind the symbol `livepatch_replaces`
  (`kernel/` only, like `--replace`); `kern.patch.<set>.replaces` shows
  them (`*`: every other set), `inspect` prints `replace=a,b`. A
  function that such a patch and a set it does not name both change
  stays with the one enabled first. `tests/realkernel/replace-set.vm`
  (in `--suite`); the fuzz run of the kernel side damages the list too.
- `tests/realkernel/twomodules.vm` (in `--suite`): one patch that
  changes two modules, and a patch for the second of two static
  functions of one name in a module of two source files, whose new code
  uses that file's statics. The module is `tests/realkernel/kpbmod`, a
  test module the `LIVEPATCH-*` configs now build with the kernel
  (`run-cycle.sh` copies it to `sys/modules/kpbmod` of the tree).
- `tests/realkernel/busy.vm` (in `--suite`): a thread is kept asleep in
  the code a switch would change (`debug.kpbmod.hold` of the test
  module). Enabling a set over a thread in the old function, replacing
  a set with a cumulative patch and disabling it over a thread in its
  new code all fail with `EBUSY`, name the thread and change nothing;
  with more attempts the replace waits for the thread.
- `inspect` shows a symbol that the module's build made local as
  global, not as a symbol of the module's last source file.

## 0.2.0 (2026-12-08)

- Version 0.2.0 (`kpb/__init__.py`, file headers, READMEs).
- Releases are made by `.github/workflows/release.yml`, started by hand
  on `main`: it runs the tests, checks the version against
  `kpb/__init__.py` and CHANGELOG.md (`tools/release-notes.py`) and
  creates the tag and the release, with the text of
  `docs/releases/X.Y.Z.md` or of the changelog's section.
- `kernel/` is labelled an experimental reference implementation
  (README.md, README.uk.md, kernel/README.md, docs/DESIGN.md, CLAUDE.md):
  for testing the tool and trying out the review's design changes, not a
  replacement for the author's subsystem, which stays the primary target.
- An overview in pictures of what the tool and `kernel/` do:
  docs/HOW-IT-WORKS.md (Mermaid diagrams), docs/HOW-IT-WORKS.uk.md
  (Ukrainian) and docs/how-it-works.html (one web page with both
  languages and a step-by-step picture of a switch; it loads nothing
  from the network). `tests/test_docs.py` keeps the three in step.
- Patches for kernel modules, on `kernel/`. A patch may change
  functions of a module (`cc_dctcp.ko`), alone or
  together with functions of the kernel. The records name the module as
  their object, `sympos` counts the symbols the module defines, and the
  patch lists each module it changes with the number of its functions
  and a checksum of their names and sizes (`livepatch_objs`, section
  `.kpatch.objs`, `struct livepatch_md_obj`; an extension of the
  format). docs/DESIGN.md 4.8, `tests/realkernel/module.vm`.
- The module of such a patch may come and go while the patch is
  loaded. A patch loads without it ("its functions are patched when it
  is"; `kern.patch.<set>.pending` counts the functions that wait), and
  each time the module is loaded `kernel/` binds the records, applies
  the patch's relocations again and redirects the functions of enabled
  sets before the module's code runs
  (`link_elf_obj_livepatch_relocate()`, a function the diff for
  `link_elf_obj.c` adds next to the four hooks; `kernel/apply.sh` asks
  for a restored file when it finds the hooks of an older version).
  Unloading the module unbinds them. Of a module and a patch of
  different builds the one loaded second is refused. The boot loader
  may load the patch, alone or with its module
  (`tests/realkernel/preload.vm`). `build` says so at the end ("is
  patched while it is loaded, and each time it is loaded").
- `build` finds the objects of the modules built with the kernel
  (from the meta files of their build directories when the kernel was
  built in meta mode, else `make -n modules-all` in the kernel build
  directory) and reads the
  module itself (`kernel.ModuleImage`: `foo.ko`, `foo.ko.full` and the
  objects next to it, which tell the symbols the module's build made
  local from the statics). Everything of the module a patched function
  uses is reached by position. `build --only OBJECT` (`kernel`,
  `foo.ko`) keeps the patch to the named objects; such a patch is
  refused with `--buildpatch` and for a kernel without `kernel/`.
  `extract --target FILE.ko`; `inspect` resolves the records of a
  module against `--target FILE.ko` or the module under `modules/`
  next to `--kernel`.
- Test rig: the `LIVEPATCH-*` configs build `cc_dctcp.ko` and
  `cc_htcp.ko` (which stands in for another build of the former) with
  the kernel (`MODULES_OVERRIDE`), `run-cycle.sh` puts the modules on the
  transfer disk and `boot.vm` installs them. `tools/vmtest/relaxko.py`
  rewrites the GOT references the host's clang 18 leaves in a module
  (`__stack_chk_guard`), which the kernel's module loader refuses.
  `fuzz.vm` damages a third module, a patch for `cc_dctcp.ko` (900
  mutants), and tries its copies twice: with the module loaded before
  them and after each of them (`fuzz-guest.sh DIR SET CHECK MODULE`).
- Cumulative patches. `build --replace` (and `extract --replace`) marks
  the set (`LIVEPATCH_SET_REPLACE`, bit 0 of the set flags, an extension
  of the format; refused with `--buildpatch` and for a kernel without
  `kernel/`). In `kernel/`, enabling such a set disables every other
  enabled set in the same stop of the CPUs: functions both patch are
  redirected anew, functions only the old sets patched get their code
  back, the code of the old modules is checked as for a disable, their
  hooks do not run. `kern.patch.<set>.replace`; `inspect` shows the
  flag. `tests/realkernel/replace.vm`.
- Shadow variables in `kernel/`: `livepatch_shadow_get()`, `_alloc()`,
  `_get_or_alloc()`, `_free()`, `_free_all()` in `<sys/livepatch.h>`
  give a patch data of its own for an existing object, found by the
  object's address and an id; `kern.patch.shadow_count`, malloc type
  `livepatch_shadow`. `tests/realkernel/shadow.vm`.
- `kpatch-build hooks-template [-n NAME] [-o FILE.c] [--shadow]` writes
  a C file with the four callbacks of a patch to start from, with
  `--shadow` also a shadow variable and the callback that frees it
  (`kpb/hooks.py`).
- `kernel/`: the frames of the transition itself are skipped only for
  the code of a module that is left (a disable, a replace), not as a
  whole: a replace still checks them against the old functions.
- `vm.py`: `@module NAME PATCH [ARG...]` passes arguments on to
  `kpatch-build build` (hooks, `--replace`); `run-cycle.sh` follows.

- `build` reads the compile commands from the `.meta` files of a kernel
  built in meta mode (`WITH_META_MODE`), when the build directory has
  them: the commands as bmake ran them, the objects chosen by what they
  read (filemon data, or the compiler's `.depend.*` files without
  filemon), no dependence on the timestamps of a patched tree, and
  before the tree is touched. New `kpb/bmeta.py`; `--commands
  auto|meta|make`. A patch to an input of a generated file (an
  interface `.m` file, the linker script) is refused with a message.
  When the meta files cannot tell, `make -n` is asked as before.
- `build` puts back the timestamp of a file that a patch deletes.
- A compile command after a `cd` (`cd DIR && cc -c file.c`, also in a
  subshell, also with `;` right after a word) is read with the right
  source and runs in that directory; it was taken as run in the build
  directory.
- `tests/fixtures/filemon`: meta files written by bmake with filemon(4)
  on FreeBSD 15.2 for the test trees, and tests on them (the records
  `R`, `E`, `C`, `F`; the same module as with `make -n`); `regen.sh`
  writes them again in the VM. As fuzz seeds they found a `TypeError` in
  the reader (a `C` record in a file without `CWD`).
- The fuzz tests have a directory of their own, `tests/fuzz/` (with a
  README): one file per target instead of `tests/test_fuzz.py`, a new
  target for meta files, and the VM run of the kernel side (`fuzz.vm`,
  `fuzzmod.py`, `fuzz-guest.sh`, before in `tests/realkernel/` and
  `tools/vmtest/`). Run alone with
  `python3 -m unittest discover -s tests/fuzz`.
- `run-cycle.sh`: `KERNEL_MAKE_ARGS` and `KPB_BUILD_ARGS` in the
  environment (e.g. a kernel in meta mode, `--commands make`).
- `kernel/`: a replacement function or a hook must be the start of a
  function of the module (a function symbol with that address); before,
  any address inside the module passed, so a damaged record could send
  a patched function into the middle of code or into data. Names in the
  records must be printable ASCII without spaces; before, a damaged one
  was printed to the console as it was. Both found by `fuzz.vm`.
- `tests/fuzz/fuzz.vm`: damaged modules against `kernel/` in the
  VM. `tests/fuzz/fuzzmod.py` writes seeded mutants of a patch module
  that stay well-formed objects (record fields, counters, build-id,
  relocations and symbols of the records, strings) and sorts them: to
  enable (only ignored fields differ), to be refused (a replacement or
  hook not at a function), to load and unload;
  `tests/fuzz/fuzz-guest.sh` runs them in the guest. `vm.py` scripts
  get `@fuzz NAME COUNT [SEED]` and `@timeout SECONDS`. 600 mutants on
  `LIVEPATCH-DEBUG`: no panic, nothing left behind (docs/UPSTREAM.md).
- `tests/fuzz/`: damaged objects, kernel images, modules, diffs
  and scripts for every reader and the command line (`KPB_FUZZ_SEED`,
  `KPB_FUZZ_N`). What it found is fixed: the ELF reader validates
  offsets, sizes and indexes and raises `ElfError` (before:
  `struct.error`, `IndexError`, `OverflowError`); the command line
  prints `ElfError` as one line; `ExtractError` is one of the errors of
  the report of `build`, `diff` and `extract` instead of a traceback.
- `kpb/x86.py`: a REX byte counts only right before the opcode (found by
  comparing with llvm-objdump on random encodings; compilers do not
  emit the other order).
- `tools/b10-workaround.sh apply` refuses a `kpatch_init()` whose body
  is not closed, and checks its result before replacing the file.
- `tests/test_units.py` and `tests/test_line_only.py`: the error paths
  one by one, with `tests/stubs/fakemake.py` standing in for
  `bsd.kmod.mk`, so the whole `build` command runs in the suite; 99% of
  the lines of `kpb/` are run (before 87%). Fixed on the way: `build`
  restores the timestamps of the sources also when it stops between
  applying the patch and compiling; `make -n` output ending in `-o` no
  longer raises `IndexError`; global symbols are no longer shown with
  the name of the last source file.
- `tests/realkernel/KPATCH-DEBUG` (`WITNESS`, `INVARIANTS`) for the two
  upstream trees. Both pass the suite on it with 4 CPUs; no report of
  the debug kernel names the live-patching code (finding A4,
  docs/UPSTREAM.md).
- `kernel-info --functions [--side SIDE]`: how many of a kernel's
  functions each kernel side accepts as targets, why the others are
  refused, and which first bytes stand where the `gsoc-livepatch` branch
  wants `push %rbp`.
- Target rules for the code of D59491 (branch `kpatch-backup`, side
  `kpatch-jmp`): functions larger than 5 bytes, without the `push %rbp`
  rule of `gsoc-livepatch`. The side is told by the missing
  `kpatch_trap_handler`; before, such a kernel got the stricter rule.
- `tests/realkernel/LIVEPATCH-GENERIC`: `GENERIC` (every driver,
  `WITNESS`, `INVARIANTS`, DTrace hooks) with `options LIVEPATCH`. The
  whole suite passes on it with 4 CPUs.
- VM scripts share one boot: `@include` (each file once per run) and
  `@module NAME PATCH` in `tools/vmtest/vm.py`, `tests/realkernel/boot.vm`,
  and `suite.vm` / `suite-upstream.vm`. `run-cycle.sh` builds every module
  the script declares, and `--suite` runs all scripts that apply to the
  tree.
- Functions whose code differs only in `__LINE__` values (lock and
  assertion macros of `WITNESS`/`INVARIANTS` kernels, when a patch moves
  lines) are reported as `line` and left out of the patch, as Linux
  kpatch-build does; `--keep-line-only` keeps them. New `kpb/patchmap.py`
  maps old to new lines and finds function extents in the original source;
  the patch must touch none of the function's lines, and every differing
  value must go to a call and match the map. `diff` and `extract` take
  `--patch` (and `diff` `--srcdir`). On `LIVEPATCH-DEBUG`,
  `hostname.patch` now changes 1 function instead of 5, `nanosleep.patch`
  1 instead of 16.
- `tests/realkernel/stress-upstream.vm`: switching under load on the
  upstream branch. It confirms finding B5 on a real kernel (the 65th
  enable fails with `EBUSY` until reboot); B2 was not hit in 64 switches.
- `tools/b10-workaround.sh`: the local fix for the boot panic B10 of the
  upstream branch, kept as a script instead of a manual step. `check` tells
  whether a `kern_kpatch.c` has the problem, `apply` moves the call to
  `kthread_add()` in a local checkout (no upstream code in this
  repository). `run-cycle.sh` applies it to an upstream checkout, and
  `check-upstream.sh` reports when the branch tip no longer has B10
  (`finding:B10` in `docs/upstream.lock`).
- `docs/drafts/`: texts for the owner to send upstream, each with a status
  line; `B10-note.md` (not sent).
- `kernel/`: the stack scan of a transition counts a word only if it is a
  return address (a call in the same code precedes it) or the program
  counter of an interrupted kernel context (a trap frame follows it), and
  disabling checks the module's functions instead of the whole module.
  Before, a stale pointer into the module's data on the stack of an idle
  kernel thread blocked every disable for good (found by the stress run).
- `tests/realkernel/LIVEPATCH-DEBUG` (`WITNESS`, `INVARIANTS`) and
  `stress.vm`: 200 switches while two processes read the patched sysctl,
  then 30 load-to-unload cycles; passes on the debug kernel with 4 CPUs.
  `run-cycle.sh` takes the VM's CPU count from `SMP`.
- `kernel/` is now BSD 2-Clause (`kernel/LICENSE`), the license the
  FreeBSD license guide asks for in new contributions; the files use its
  template (copyright line, `SPDX-License-Identifier: BSD-2-Clause`, no
  "All rights reserved"). The rest of the repository stays BSD 3-Clause.
- `kernel/`: an independent kernel side for the same module format, as an
  overlay for a stock source tree (`kernel/apply.sh`, `options LIVEPATCH`).
  Four hooks in the module linker check every record before any module code
  runs; sets appear as `kern.patch.<set>.{enable,syms,file}`. Enabling
  writes `jmp rel32` at the entry of each old function (any function of 5+
  bytes, no compiler options) after a rendezvous in which every kernel
  stack is scanned for addresses in the affected code: the old functions
  on enable, the whole module on disable, so a module is never unloaded
  under a thread (findings A1, A2, A4, A5, B3, B9, B10, D2). Busy
  transitions are retried (`kern.patch.transition_tries`) and fail with
  `EBUSY`, naming the thread. Design and limits: `docs/DESIGN.md`.
- `tests/realkernel/LIVEPATCH-MINI` and `nanosleep.patch` / `nanosleep.vm`:
  VM test of the consistency check (enable refused while a thread sleeps in
  the old function) and of a write to a kernel static through a patch
  relocation. `run-cycle.sh --overlay` applies `kernel/` first and picks
  the config from the tree.
- `kpb/kernel.py` applies the target rules of the kernel side found in
  `kernel.full` (`kernel/`: at least 5 bytes; upstream branch: larger than
  5 bytes and `push %rbp`).
- Patch modules are now written in the kernel's record format by
  kpatch-build itself (`kpb/module.py`): the C compiler lays out
  `kpatch_info` and the `.kpatch.*` arrays (layout pinned with
  `_Static_assert`), `bsd.kmod.mk` links the module, and the new
  `kpatch-build finalize` step marks static references with
  `SHN_FREEBSD_KPATCH`. buildpatch(8) and buildpatch.mk are no longer
  needed; `--buildpatch PATH|auto` keeps the old path. Every built module
  is read back and checked. The records match those of buildpatch(8)
  (test), and a module built this way passed the VM cycle on the
  upstream kernel.
- `kpatch-build inspect MODULE.ko [--kernel kernel.full]`: show a patch
  module's records and resolve them like the kernel does.
- Fix: references to static data from instructions with an immediate
  operand (`movb $1, flag(%rip)`: `section + off - 5`) were mapped with a
  fixed 4-byte bias and could resolve to the neighbouring variable when
  several statics share a section (`__read_mostly` and similar), so the
  patch would write the wrong variable. The tool now decodes instruction
  boundaries (`kpb/x86.py`, checked against llvm-objdump on a whole amd64
  kernel) and uses the real end of each instruction; if a function cannot
  be decoded, an ambiguous reference stops the build.
- First real-kernel run (2026-12-05): build, load, enable, disable and
  unload of `tests/realkernel/hostname.patch` on a `gsoc-livepatch` kernel
  in QEMU. It also found that the branch tip panics at boot (B10 in
  `docs/ANALYSIS.md`).
- `tools/vmtest/run-cycle.sh`: one command for the edit-build-test loop
  (incremental kernel build, live patch in `make buildenv`, transfer disk,
  VM run with `tests/realkernel/hostname.vm`).
- GOT-relative references (`R_X86_64_GOTPCRELX`, `R_X86_64_REX_GOTPCRELX`)
  in patched code are rewritten as direct ones, as a static linker does
  (`mov` → `lea`, `call`/`jmp` through the GOT → direct). clang up to 18
  loads `__stack_chk_guard` through the GOT on FreeBSD targets, and the
  kernel's module linker has no GOT: without this, any patched function
  with a stack protector failed to build. Found on the first real-kernel
  build.
- `tests/realkernel/KPATCH-MINI`: small kernel config (MINIMAL-NODEBUG
  without modules) for fast build and boot cycles under QEMU without KVM.
- `tools/vmtest/vm.py`: drives a FreeBSD BASIC-CI VM over the serial
  console (login, command scripts with `@expect`/`@expect-rc`/`@reboot`,
  ddb backtrace on panic).
- `tools/cloud-setup.sh`: install `time` and `flex`, which the FreeBSD
  cross-build on Ubuntu needs.
- `docs/CLOUD-TEST.md`: 15.2-STABLE CI image (no 16.0-CURRENT images on
  the mirror), `KPATCH-MINI`, `vm.py`, measured boot time.
- `docs/CLOUD-TEST.md`: step-by-step real-kernel test for a cloud session
  (cross-build with `make.py`, QEMU, BASIC-CI image); `tools/cloud-setup.sh`;
  `tests/realkernel/` with the `KPATCH` kernel config and a smoke-test patch.
- `build --make CMD`: run bmake with FreeBSD's `share/mk` on non-FreeBSD
  hosts.
- `CLAUDE.md` with project rules for AI agents (credits, conventions,
  upstream rules, next steps).
- Credits link the FreeBSD GSoC 2026 project page and Phabricator D59491.
- Phone number removed from file headers (public repository).

## 0.1.0 — 2026-12-04

First public version.

- `kpatch-build build`: full pipeline on a FreeBSD build host. It applies the
  patch, discovers affected objects and their compile commands with
  `make -n`, compiles patched and original sources with function/data
  sections, compares them, extracts the changed code, generates metadata for
  `buildpatch.mk`, and builds the `.ko`. The tree and its timestamps are
  restored afterwards.
- Object comparison with normalized relocations: string literals compared
  by contents, constants by bytes, jump tables by digest, section-relative
  references mapped back to symbols.
- Symbol positions computed with the kernel's own counting rules, always
  passed explicitly (`PATCH_USING_SYMPOS`).
- Pre-flight checks: build-id, compiler identity, target size and prologue,
  `kpatch_*` protection, refusal of data/linker-set/assembly changes,
  warnings for SYSINIT callbacks and unresolved externals.
- `diff`, `extract` and `kernel-info` subcommands for debugging.
- Tests against a synthetic kernel and the upstream `buildpatch(8)`, with an
  emulation of the kernel's resolution of the result.
- `docs/ANALYSIS.md`: review of D59491 and branch `gsoc-livepatch` (author of
  the kernel work and of the idea: Federico Angelilli).
