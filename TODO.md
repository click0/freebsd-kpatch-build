# Roadmap

Idea and kernel subsystem: Federico Angelilli. Items marked *(upstream)*
depend on the author's kernel side and are tracked, not implemented,
here; the work on this repository's own kernel side has a section below.

## Next

- [x] Run on a real FreeBSD amd64 kernel built from the `gsoc-livepatch`
      branch: build, load, enable, disable, unload (2026-12-05, QEMU,
      `KPATCH-MINI`; needed a local fix for the boot panic B10; see
      docs/UPSTREAM.md). `tools/vmtest/run-cycle.sh` repeats it.
- [x] Same cycle with the `KPATCH` (GENERIC-NODEBUG) config and with
      `kpatch-backup` (the code of D59491, `jmp` instead of `int3`)
      (2026-12-06, `--suite`, 4 CPUs; docs/UPSTREAM.md).
- [x] D59491 on a debug kernel (`WITNESS`, `INVARIANTS`): its stack walk
      sets `scheduler_stopped` (A4) (`tests/realkernel/KPATCH-DEBUG`,
      2026-12-06, also the branch: no report names the code;
      docs/UPSTREAM.md).
- [x] Fuzz tests: damaged input for every reader of the tool
      and damaged modules against `kernel/` in the VM (`tests/fuzz/`),
      unit tests for the error paths
      (`tests/test_units.py`) (2026-12-06; docs/UPSTREAM.md).
- [x] Fuzz tests for C code of `kernel/` on the host, under
      AddressSanitizer: the shadow variables under random operations
      (`test_fuzz_shadow.py`), `livepatch_stale()` on random stacks
      (`test_fuzz_stale.py`, which found a sum that wrapped in
      `livepatch_md_frame_up()`: a program's `%rbp` of -8 panicked
      the kernel in a switch; fixed, `stale.vm` sleeps under one)
      (2026-12-19; docs/UPSTREAM.md).
- [x] Upstream branch: stress run, `kern.hostname` read in a loop while
      enabling and disabling (B2, B5), and 64+ enable/disable cycles (B5)
      (`tests/realkernel/stress-upstream.vm` with `KPATCH-MINI`,
      2026-12-06: B5 confirmed, B2 not hit; docs/UPSTREAM.md).
- [x] Relocations into static data from instructions with an immediate
      operand (`movb $1, flag(%rip)`: addend -5, not -4): the tool decodes
      instruction ends (`kpb/x86.py`).
- [x] Write modules without buildpatch(8) (`kpb/module.py`).
- [x] Independent kernel side `kernel/` (`options LIVEPATCH`,
      docs/DESIGN.md).
- [x] `kernel/` under load on a debug kernel: `stress.vm` on
      `LIVEPATCH-DEBUG` (`WITNESS`, `INVARIANTS`), 4 CPUs (2026-12-06;
      found and fixed a disable blocked for good by a stale word on an
      idle thread's stack; docs/UPSTREAM.md).
- [x] VM: `nanosleep.vm` and `stress.vm` in every cycle
      (`run-cycle.sh --suite`, one boot).
- [x] VM: `GENERIC` + `LIVEPATCH` (`tests/realkernel/LIVEPATCH-GENERIC`,
      `--suite`, 4 CPUs, 2026-12-06; docs/UPSTREAM.md).
- [x] Measure how many kernel functions fail the `push %rbp` rule with and
      without `-enable-shrink-wrap=false` (`kernel-info --functions`;
      `GENERIC-NODEBUG`: 2952 of 39345 without the flag, 220 with it;
      docs/UPSTREAM.md).
- [ ] Send findings C1–C5 of `docs/ANALYSIS.md` upstream with patches;
      offer A1/B3 (`-fpatchable-function-entry=5`) as a design proposal.
      *(The owner's to send; nothing has been sent. The texts are
      `docs/drafts/C1-C5-note.md`, 2026-12-23, with C7 and C8, and
      `docs/drafts/B10-note.md`; there is none for A1/B3 yet.)*
- [x] Read compile commands from META_MODE `.meta` files when present
      (exact commands, no dependence on file timestamps): `kpb/bmeta.py`,
      `build --commands` (2026-12-06; checked on a kernel built in meta
      mode without filemon, and on the meta files a bmake with
      filemon(4) wrote for the test trees on FreeBSD 15.2:
      `tests/fixtures/filemon`).
- [ ] Run `build` on a FreeBSD host with a whole kernel built in meta
      mode with filemon(4): the cross-build on Linux has no filemon, and
      a kernel build in the VM (QEMU without KVM) takes hours.
      *(Not in a cloud session: the owner will run the items that need
      a FreeBSD host or hardware later, from a Linux host with ssh
      access to a FreeBSD machine (2026-12-21). So also the run in a
      real `make release` and the hardware items of the kernel side
      below.)*
- [x] Detect `__LINE__`-only differences (kernels with `WITNESS` or
      `INVARIANTS`) and report them separately (`kpb/patchmap.py`; left
      out of the patch unless `--keep-line-only`). Since 2026-12-25 also
      `vn_lock()` in kernels without them, a call through a pointer.
- [x] Two boots of `preload.vm` (the patch from the loader) hung in
      QEMU on 2026-12-16, one on `LIVEPATCH-GENERIC` and one on
      `LIVEPATCH-DEBUG`: one CPU held in the timer interrupt
      (`callout_process()`), nothing of the live patch on any stack.
      It was QEMU's (2026-12-20): the kernel stack of the thread under
      that interrupt lay on a page that still held code of
      `/lib/libc.so.7` from earlier boots, of which QEMU kept 14366
      translations, and every write to the stack went through QEMU's
      check for changed code. Writing the page with its own bytes made
      QEMU drop them, and the guest went on. `vm.py` now boots every
      `@reboot` in a new QEMU; 32 boots so passed (docs/UPSTREAM.md,
      2026-12-20).

## Later

- [x] Callback templates and shadow-variable helpers (state that a fix needs
      to add without touching existing structures): `kpatch-build
      hooks-template [--shadow]`, `livepatch_shadow_*()` in `kernel/`
      (2026-12-07; `tests/realkernel/shadow.vm`; docs/DESIGN.md 4.7).
- [x] Patches for kernel modules (`.ko`): on `kernel/` a patch can
      change functions of a module (2026-12-07;
      `tests/realkernel/module.vm`; docs/DESIGN.md 4.8). *(The upstream
      kernel side takes only the `kernel` object; the tool refuses such
      a patch for it.)*
- [x] A patch for a module that is loaded later, or unloaded and loaded
      again while the patch stays: the functions are redirected each
      time the module is loaded, before its code runs
      (`kern.patch.<set>.pending` counts those that wait). A patch the
      boot loader loads, alone or with its target (2026-12-07;
      `tests/realkernel/module.vm`, `preload.vm`; docs/DESIGN.md 4.8).
- [x] The compile commands of a module's objects from the meta files
      of its build directory, when the kernel was built in meta mode
      (2026-12-08; `build.discover_meta()`; checked on `LIVEPATCH-META`
      with its two modules; docs/UPSTREAM.md).
- [x] A patch for a module built outside the kernel build (a port, a
      driver of one's own): `build --module-dir DIR`, with
      `--module-src` and `--module-make-arg` (2026-12-10;
      `tests/realkernel/extmod.vm` with the test module
      `tests/realkernel/extmod`; docs/DESIGN.md 4.8). The module's make
      is asked for the objects and the commands; the tool compares the
      module's objects with what those commands give before it uses
      them, and tells the files of static symbols from the objects
      when there is no `foo.ko.full`.
- [x] One patch for the kernel and a module built outside its build
      (2026-12-15): `build --module-dir DIR --kernel-patch PATCH`, a
      diff for each place and one patch module with one set; the new
      code of the module may call what the kernel's diff adds
      (`ext_both` in `tests/realkernel/extmod.vm`; docs/DESIGN.md 4.8).
- [x] A patch for the module of a real port (2026-12-20):
      `tests/realkernel/port.vm` patches `re_probe()` of `if_re.ko`,
      the driver of `net/realtek-re-kmod`, fetched at the commit the
      port names (`tests/realkernel/ports/re/SOURCE`,
      `tools/vmtest/fetch-source.sh`) and built as the port builds it;
      the driver loads, probes a device of QEMU that it does not take,
      and comes and goes under the patch. It found three things in the
      tool: bmake's times in whole seconds, the date and time of the
      build in `.comment`, and the names clang numbers through a file
      (docs/UPSTREAM.md).
- [x] Module targets, what was left (2026-12-21): nothing on amd64.
      A module of which only the binary is at hand (no objects, no
      sources) cannot be a target: the tool needs both (docs/DESIGN.md
      6). The modules `link_elf.c` loads (shared objects) are those of
      the other architectures: arm64 below.
- [x] Module targets in a real kernel: one patch that changes two
      modules; a module of several source files with statics of one
      name (2026-12-08; `tests/realkernel/twomodules.vm` with the test
      module `tests/realkernel/kpbmod`; docs/UPSTREAM.md).
- [x] Cumulative patches that replace a previous set atomically: `build
      --replace`, `LIVEPATCH_SET_REPLACE` in `kernel/` (2026-12-07;
      `tests/realkernel/replace.vm`; docs/DESIGN.md 4.6). *(The upstream
      kernel side has no such flag and treats the module as a plain
      set.)*
- [x] arm64 in the tool and in `kernel/`, for functions of the kernel
      and of its modules (2026-12-22; `kpb/a64.py`, `kernel/sys/arm64`,
      `tests/realkernel/suite-arm64.vm`; docs/DESIGN.md 4.13; what is
      left is below). *(The upstream kernel side is amd64 only.)*
- [x] Integration with release builds: `kpatch-build snapshot` keeps of
      the kernel build directory of a published kernel what later
      patches need (one archive, with the sources the build read by
      their SHA-256), and `kpatch-build index` lists the published
      patches by the kernel's build-id (2026-12-10;
      docs/PUBLISHING.md; `tests/test_publish.py`; on the real tree
      `LIVEPATCH-META` 2026-12-15, docs/UPSTREAM.md).
- [x] A signature for the list of patches: `index --sign-key KEY`
      has openssl(1) sign the list (`INDEX.json.sig`), and `index
      --pubkey KEY` reads it only when the signature is one by that
      key; the list names every module by its SHA-256 (2026-12-20;
      `tests/test_publish.py`; checked both ways against the openssl
      of FreeBSD 15.2 in the VM, docs/UPSTREAM.md; docs/PUBLISHING.md
      4, 5). The list says when it was written (`"issued"`), and
      `--seen FILE` refuses one older than the list taken last,
      `--max-age DAYS` one older than that (2026-12-20).
- [x] The patches of a real kernel built in a directory unpacked
      from its snapshot by the `tar` FreeBSD has (libarchive's
      `bsdtar`): the 29 modules of the suite on `LIVEPATCH-META`, byte
      for byte those of the whole build directory; the guest's `tar`
      unpacks the same files, modes, times and links (2026-12-20;
      docs/UPSTREAM.md).
- [x] The compiler of a published kernel: `kernel.full`, which the
      snapshot keeps, names it, and `build` compiles an empty object
      with the compiler of the commands and compares its `.comment`
      with the kernel's string for string, as Linux's `kpatch-build`
      does: another build of the same version is refused too
      (2026-12-20; `test_compiler_identity`; docs/PUBLISHING.md 1).
      On the way: the value of `-target x86_64-...`, two arguments in
      the kernel's commands, was left out of what asked the compiler
      for its version.
- [x] A snapshot of a kernel built without meta mode: the sources
      from the compiler's `.depend` files and the makefiles make reads
      (manifest format 2); a build in the unpacked directory takes the
      commands from `make -n` and the objects that read the patch from
      the `.depend` files (2026-12-20; `tests/test_publish.py`; the 29
      modules of the suite on `LIVEPATCH-DEBUG`, byte for byte those
      of the whole build directory, docs/UPSTREAM.md). A patch to a
      file the build makes other files from (`vnode_if.src`, a `.m`
      file) needs meta mode.
- [ ] Published kernels, what is left: a run in a real `make release`
      on a FreeBSD host (with the toolchain that `kernel-toolchain`
      makes again, and with `snapshot --compiler`).
- [x] FreeBSD port (`sysutils/kpatch-build`): in the repository,
      `port/sysutils/kpatch-build`, for the last release (2026-12-09;
      `tools/vmtest/port-check.sh`, `tests/test_port.py`). In the VM:
      `make stage`, `check-plist`, `portlint -A` ("looks fine"), `make
      package` with the checks of `DEVELOPER`, the package added and
      run, `make install` and `deinstall` (2026-12-22). Not submitted to
      the ports tree, by the owner's decision (2026-12-09). Before it
      could be: a build in poudriere, on a FreeBSD host.

## Limits: the plan (2026-12-30)

326 kernel fixes of FreeBSD have been tried as live patches (97 of
15.1, 45 of 14.5, 184 of `stable/15` on 15.2). 300 of them change code
that was in the kernel built for the test. 282 of those worked before
step 1, some with `--change-data` or `--per-thread`. The 18 others:

| Why | Fixes | Can it be solved |
|---|---|---|
| a structure gets another layout | 13 | 8 yes (step 1); 2 are for the user (`--layout-ok`: the structure is on the stack only); 3 change what the data mean |
| a changed `SYSINIT` that has run | 2 | no |
| a table of methods with another size | 1 | yes (step 2) |
| a function that an NMI runs before `kernel/` can hold it back | 1 | yes (step 2) |
| a function that a kernel thread never leaves | 1 | no; it builds, and works when the module comes after the patch |

In the order in which they are to be done, each in a PR of its own:

- [x] 1. Structures that get members: `build --keep-layout NAME` keeps
      the old layout and the new members beside the objects
      (2026-12-30; `keep.vm`, docs/DESIGN.md 2 and 4.7).
- [x] 2. The functions that an NMI or a machine check runs before the
      question of `kernel/` (4.11): `trap()`, `nmi_handle_intr()`,
      `mca_intr()`. What asks is a function of its own before each of
      them, and the bodies can be patched (2026-12-30; `nmi-bodies.vm`;
      `ea5714dd3`). Left: the two entries of FRED, for want of a
      processor or an emulator that has it.
- [x] Tables of methods with another size (`snd_uaudio` in 14.5 and
      15.1): the patch brings the new table, and the kernel turns the
      pointer of the class to it (2026-12-30; `methods.vm`,
      docs/DESIGN.md 4.14).
- [x] 3. Small things, in one PR (2026-12-30):
  - a warning for a macro that has another value with the patch, like
    that for enumerations (`kpb/macros.py`);
  - the build of a module told by its data, too, without the strings of
    the compiler (docs/DESIGN.md 4.8);
  - hooks of a module that can refuse, and get an argument, as in Linux
    (`--obj-check`, `--obj-cancel`; `objhooks.vm`);
  - gcc's `foo.cold` as a second range of the old function (`cold.vm`);
  - a patch that is loaded and enabled at boot (README.md, "At boot";
    `preload.vm`).
- [x] 4. State that one cumulative patch hands over to the next, with a
      version, as `klp_state` of Linux (`build --state`, `state.vm`;
      docs/DESIGN.md 4.6); and the compiler in the snapshot, when asked
      for (`snapshot --compiler`, docs/PUBLISHING.md).

What stays, by what it is:

- a function that a thread never leaves, a `SYSINIT` that has run, data
  whose meaning changes (the values that are there are the old ones), a
  machine check that says nothing can go on, the 20 functions of the
  kernel's lowest code, a module of which there are no objects;
- a kernel thread in a sleep that no signal ends keeps a switch thread
  by thread open; about 0.5% (arm64: 0.2%) of the functions that call
  others are not known to make their frame first, so a return address
  that such a call has left over counts (docs/DESIGN.md 4.12);
- objects that a subsystem hands out again without freeing them keep
  their shadow variables, and DTrace cannot have a probe in the bytes of
  a patch's jump: both would need changes in code of FreeBSD that is not
  about live patches;
- by the owner's decision (2026-12-17): the stop of all CPUs for a switch
  with all threads at once, and one switch thread by thread at a time.

## Kernel side (`kernel/`)

`kernel/` is an experimental reference implementation: the items here
are design changes to try out on a kernel side this project controls,
not a plan to replace the author's subsystem.

- [x] `-fpatchable-function-entry` NOPs; a switch that does not stop
      every CPU to read the stacks: a switch thread by thread scans the
      threads that are off the CPUs under their locks and stops the
      CPUs only for the few that were on one; on a kernel with a `nop`
      at every entry its start reads no stack, and every C function
      can be switched so (2026-12-10; `tests/realkernel/LIVEPATCH-NOP`,
      `nop.vm`, `kern.patch.stops`; docs/DESIGN.md 4.9).
- [x] The writes of the text without a rendezvous, where a stop
      would be for the writes alone: the start of a switch thread by
      thread that reads no stack (every disable, and every enable on a
      kernel with `nop` entries) writes its entries while the other
      CPUs run, as Linux does (`int3` first, the rest of the jump, the
      first byte, a round of interrupts in between; a hook in the
      breakpoint trap path before DTrace's; threads marked one by one,
      and new ones mark themselves meanwhile). The owner asked for it
      on 2026-12-16 (`kern.patch.pokes`, `poke_traps`,
      `transition_poke`; `nop.vm`, `perthread.vm`; docs/DESIGN.md
      4.4, 4.9).
- [x] What is left of it is not done, by the owner's decision
      (2026-12-17): a switch with all threads at once still stops the
      CPUs to see every thread outside the code, which that model needs
      by what it is, and the last write of a switch thread by thread is
      made in the stop that reads the stacks of the threads on the
      CPUs, which is there anyway.
- [x] A shorter stop for a switch with all threads at once: the stacks
      are read before it, and in it only those of the threads that have
      run since; a thread asleep in the way costs one stop instead of
      twenty (2026-12-29; `ahead.vm`, `kern.patch.stop_time`;
      docs/DESIGN.md 4.3).
- [x] Kernel stacks that FreeBSD 14 has taken out of memory: a switch
      at such a moment was a panic (2026-12-29; `swapped.vm`, on 14
      only).
- [x] Per-task consistency model with asynchronous transitions, for
      functions that are always on some stack: `build --per-thread`,
      `LIVEPATCH_SET_PERTHREAD`, stubs in the patch module that choose
      the code by a bit of the thread, a kernel thread that moves the
      threads one by one (2026-12-09; `tests/realkernel/perthread.vm`;
      docs/DESIGN.md 4.9).
- [x] Get a thread that sleeps in a patched function out of it:
      `kern.patch.transition_wake=1` ends the sleeps a signal could
      end, and a thread changes sides by itself on its way to user
      mode (`TDA_LIVEPATCH`, `kern.patch.crossed`,
      `kern.patch.woken`; 2026-12-15; `perthread.vm`; docs/DESIGN.md
      4.9).
- [ ] What is left of it: a thread of the kernel, or one in a sleep
      that no signal ends, still keeps a switch open until it is
      turned round. The first instructions that are still not taken (20
      of the 17159 functions of `LIVEPATCH-MINI`) are those of the
      kernel's own low code, which change the interrupt flag or a
      control register, and they are left alone on purpose.
      (Since 2026-12-28 a stub also makes a `call` that stands there, by
      a push and a jump, returns and jumps without a condition: 99.9% of
      the functions, docs/DESIGN.md 4.9; `kpbmod_call.c`,
      `perthread.vm`. Memory addressed by registers, by `%gs` and by
      `%rip` is taken since 2026-12-15, and so are a test with an
      immediate, 16-bit operations, a `lock` prefix and a jump on a
      condition; since 2026-12-16 also first instructions of sixteen
      bytes, as a function that starts with a loop has them, long nops,
      a `push` of an immediate, `bswap`, `pause`, `rdtsc` and the
      fences: 99.2% of the functions instead of 76%.) More than one
      switch at a time is not planned: a limit kept by the owner's
      decision (2026-12-17; one bit of a thread says which side it is
      on, and Linux has one transition at a time too).
      (The check that no jump of a function aims into the
      instructions the stub runs is the kernel's too since
      2026-12-15: `livepatch_md_entry_jumps()`.)
- [x] Text ownership shared with DTrace fbt, kinst and sdt (A3): the
      kernel side refuses a function with a probe in the bytes of its
      jump, and the providers ask before they write and leave patched
      entries alone (`sys/sys/textown.h`, `kern.text_claims`;
      2026-12-10; `tests/realkernel/dtrace.vm`; docs/DESIGN.md 4.10).
      Found on the way: the tool refused every changed function with
      an SDT probe in it (its tracepoint records move with the code);
      it now patches them.
- [x] The SDT probes of a changed function fire in its new code: the
      patch carries the records of its probe sites, sdt takes them at
      the load, and `kernel/` writes the sites of a probe that was
      enabled before that at the end of the next stop
      (`kern.patch.probe_sites`). A probe enabled or disabled while
      its function was patched is in that state when the patch goes:
      the write that was kept out is noted and made then
      (`text_claimed_write()`, `kern.text_deferred`; 2026-12-15;
      `dtrace.vm`, `priv-check.patch`; docs/DESIGN.md 4.10).
- [x] fbt loaded while a function is patched makes its probes for it
      once the patch is gone, without a new load: the functions it
      leaves out are noted, and given to it when DTrace asks for probes
      (2026-12-20; `kern.text_left`, `text_provide_left()`, lines
      that `kernel/apply.sh` puts into fbt.c; `dtrace.vm`; docs/DESIGN.md
      4.10). kinst makes its probes when they are asked for and had
      them already.
- [x] The carried records on the upstream kernel sides: sdt writes
      them when their probe is enabled after the patch was loaded,
      and the probe fires in the new code; one enabled before stays
      silent there until it is enabled again, which these sides do
      nothing about (2026-12-20, both branches; `sdt-upstream.vm`,
      `KPATCH-DEBUG` builds DTrace and sdt).
- [x] The sites of a probe that the patched module defines itself: sdt
      must not have them (the module could not go while the patch is
      loaded), so the tool puts them into a set of their own, and
      `kernel/` writes them when sdt writes one of the same probe in
      the module's code (`text_write_seen`,
      `kern.patch.probe_follows`; `dtrace.vm`, `kpbmod_sdt.c`;
      docs/DESIGN.md 4.10).
- [x] The arm64 files of fbt, kinst and sdt (2026-12-22; `apply.sh`,
      `patches/sdt_machdep-arm64.c.diff`).
- [x] A probe of kinst on a call hid the return address of a thread
      asleep below it from the scan (2026-12-22;
      `livepatch_md_retaddr()`, `dtrace.vm`; docs/DESIGN.md 4.10).
- [x] `dtrace.vm` on arm64 (2026-12-22): the probes in the new code
      were silent there, because `link_elf.c` finds a set by the
      symbols of its ends (`module.set_problems()`).
- [x] A thread in kinst's copy of an instruction, asleep in a page fault
      that the copy caused or interrupted there, is one inside the
      function (2026-12-23; `text_copies_add()`, `livepatch_md_copy()`;
      `dtrace.vm`, `kpbmod_fault.c`; docs/DESIGN.md 4.10).
- [x] Scan NMI/IST stacks, or refuse functions reachable from them:
      neither; the NMIs that come while the CPUs are stopped for a
      switch are put off and sent again after it, so their stacks have
      nothing to scan, and what an NMI runs before that question is
      refused by the tool and by the kernel (2026-12-10;
      `patches/cpu_machdep.c.diff`, `kern.patch.nmi_held`;
      `tests/realkernel/nmi.vm`; docs/DESIGN.md 4.11).
- [x] Machine checks during a switch: put off like the NMIs when the
      kernel can go on after them, and handled by a call of
      `mca_intr()` on their CPU after the switch (2026-12-15;
      `patches/mca.c.diff`, `kern.patch.mc_held`, `kern.patch.mc_again`;
      `tests/realkernel/mce.vm`; docs/DESIGN.md 4.11).
- [ ] What is left of it: a machine check that cannot be returned
      from runs its handler during the switch (it panics either way);
      arm64 has neither; the test's NMIs and machine checks come from QEMU:
      hwpmc(4) sampling under a switch has not been run (TCG has no
      PMU), nor a processor that reports an error of its own, nor a
      machine check that leaves an error for the handler to record
      (on QEMU's processor FreeBSD takes every such one for fatal;
      docs/UPSTREAM.md, 2026-12-15).
- [x] Unwind frame pointers where the chain is intact, so that a stale
      return address left in an unused slot does not block a switch
      (2026-12-10; `livepatch_stale()`, `kern.patch.stale`,
      `kern.patch.unwind`; `tests/realkernel/stale.vm`;
      docs/DESIGN.md 4.12).
- [x] A word after a call through a pointer, and one next to a trap
      frame that was left over itself (2026-12-15: the code that
      called the function of the frame below decides,
      `kern.patch.unwind=2`; docs/DESIGN.md 4.12).
- [x] The code that called, in any module that is loaded and not only
      in those a patch changes (2026-12-15: `livepatch_mods`;
      `stale.vm`; docs/DESIGN.md 4.12).
- [x] A word below the innermost frame of a thread that is switched
      out, in the variables of the function that called the switch
      (2026-12-16: `mce.vm` on `LIVEPATCH-NOP`;
      `livepatch_md_switch_ret()`; docs/DESIGN.md 4.12).
- [x] The same on arm64, by the frame records (2026-12-22;
      `livepatch_md_frame_up()`; `stale.vm` in `suite-arm64.vm`;
      docs/DESIGN.md 4.13).
- [x] A function that tests something before it makes its frame
      (2026-12-28, amd64 and arm64: `livepatch_framed()` follows every
      way from its start and `livepatch_md_step()` reads the
      instructions; `stale.vm`, `tests/fuzz/test_fuzz_frames.py`;
      docs/DESIGN.md 4.12).
- [x] A function that jumps to another one before it makes its frame
      (2026-12-29, amd64 and arm64: `livepatch_entry_framed()` goes on
      in the other, eight at most; `stale.vm`,
      `tests/fuzz/test_fuzz_frames.py`; docs/DESIGN.md 4.12).
- [ ] What is left of it: a word in the frame of code that is not
      known for a function with a frame (assembly; a function that
      jumps through a pointer before it makes its frame: 0.5% of the
      functions that call on amd64, 0.2% on arm64).
- [x] Atomic replace, shadow variables (see above).
- [x] Replace a chosen set instead of every enabled one: `build
      --replace-set NAME`, `livepatch_replaces` in the module
      (2026-12-08; `tests/realkernel/replace-set.vm`; docs/DESIGN.md
      4.6).
- [x] Free shadow variables with their object without a patched
      destructor (2026-12-10; `livepatch_shadow_follow()`,
      `patches/kern_malloc.c.diff`, `patches/uma_core.c.diff`;
      `tests/realkernel/follow.vm`; docs/DESIGN.md 4.7).
- [x] More chains for many variables: the table grows from 1024
      chains to 2^20, four times at two variables a chain, a few
      chains moved by every call (2026-12-15; `livepatch_shadow_step()`;
      a host test of the table in `tests/test_kernel_side.py`, and
      120000 variables of three threads in `follow.vm`; docs/DESIGN.md
      4.7).
- [x] The table gets smaller again, and the tables it is done with
      are freed (2026-12-19; `livepatch_shadow_fit()`,
      `livepatch_shadow_reap()`: a free reads the table in a critical
      section, and a call that may sleep frees a table after every CPU
      was seen outside one; the host test stops a free between its two
      reads, and `follow.vm` sees 1024 chains and one table after its
      120000 variables; docs/DESIGN.md 4.7).
- [x] An object that is not the start of its allocation (a member of
      a structure, an item of a per-CPU zone):
      `livepatch_shadow_within(obj, id, base, mflags)` has its variable
      go with the memory that begins at `base` (2026-12-20; a link in
      the chain of `base`; the fuzz test of the table, and `follow.vm`
      with a member of a structure and the items of a per-CPU zone;
      docs/DESIGN.md 4.7).
- [x] Memory given back by `kmem_free(9)` (`kmem_malloc(9)`,
      `kmem_alloc_contig(9)`): its variables go with it (2026-12-20;
      `patches/vm_kern.c.diff`; `follow.vm` with pages of
      `kmem_malloc()` and allocations of `malloc(9)` larger than its
      zones, which `free()` and `kmem_free()` both report;
      docs/DESIGN.md 4.7).
- [x] Pages, by their `struct vm_page`: `vm_page_free_prep()`, which
      every page goes through on its way back to the free pages,
      reports it (2026-12-20; `patches/vm_page.c.diff`,
      `LIVEPATCH_PAGE_FREED()`). The VM's locks may be held there, the
      lock of `kernel_object` for a page of `kmem_malloc(9)`, so the
      records of what goes wait for a call that may sleep
      (`kern.patch.shadow_late`); `follow.vm` with pages of
      `vm_page_alloc_noobj(9)` and those of `kmem_malloc()` with
      variables larger than the zones of `malloc(9)`; docs/DESIGN.md
      4.7).
- [ ] What is left of it: objects a subsystem keeps and hands out
      again without freeing them are not seen.
- [x] A VM test of a replace that fails as busy: a thread kept in the
      new code of the set that is replaced (2026-12-08;
      `tests/realkernel/busy.vm`, `debug.kpbmod.hold` of the test
      module; docs/UPSTREAM.md).
- [x] Module targets (see above).
- [x] Hooks for a module that comes and goes: `build --obj-coming
      MODULE.ko=FUNC`, `--obj-going MODULE.ko=FUNC`,
      `livepatch_objhooks` in the module (2026-12-09;
      `tests/realkernel/objhooks.vm`; docs/DESIGN.md 4.8). Those that
      can refuse a module's load came on 2026-12-30 (`--obj-check`).
- [x] arm64, functions of the kernel and of modules (see above).
- [x] arm64: the patch loaded by the boot loader (`preload.vm`),
      `dtrace.vm`, `fuzz.vm`, switches thread by thread of functions of
      the kernel and of modules (2026-12-22; `perthread-kernel.vm`,
      `perthread-module.vm`, `perthread-arm64.vm`; docs/DESIGN.md 4.13).
- [x] arm64: a review of the code that was new since 0.3.0
      (2026-12-24): a thread in an instruction that the linker laid
      elsewhere (`livepatch_hit_moved()`, `busy.vm`), the functions that
      clean the instruction cache; docs/DESIGN.md 4.13.
- [x] A patch whose unload is refused half way can be used again, and a
      refused unload leaves no SDT probe site to nobody (2026-12-24;
      `patches/kern_linker.c.diff`, `livepatch_link_stays()`; `veto.vm`,
      `dtrace.vm`; docs/DESIGN.md 4.5).
- [x] arm64: the kernel fixes of FreeBSD 15.1 as live patches, one by
      one and all in one (2026-12-25; docs/UPSTREAM.md), and what they
      showed: first instructions that take the program counter in a stub
      (`livepatch_md_moved()`, `perthread-arm64.vm`; docs/DESIGN.md
      4.13), and a fail point that is set when its patch is unloaded, on
      both architectures (`livepatch_fail_points_gone()`, `sysctl.vm`;
      docs/DESIGN.md 2).
- [x] FreeBSD 14: `kernel/` goes into `stable/14` and `releng/14.5`, the
      suite and `fuzz.vm` run on both architectures there, and the fixes
      of 14.5 were live patches of its kernel (2026-12-26;
      `LIVEPATCH-DEBUG14`, `LIVEPATCH-ARM64-DEBUG14`; docs/DESIGN.md
      4.10, 4.11; docs/UPSTREAM.md). They showed two things about the
      tool: names that `TUNABLE_INT()` makes of its line
      (`diff.pair_lines()`), and a changed function that never returns
      (`endless()`), of which `build` warns now.
- [x] arm64: the kernel fixes of FreeBSD 14.5 as live patches
      (2026-12-26; docs/UPSTREAM.md), and room for veneers in every patch
      for a module, so that a cumulative patch replaces one built without
      `--per-thread` thread by thread (`module.brings_stubs()`,
      `perthread-arm64.vm`; docs/DESIGN.md 4.13).
- [x] FreeBSD 15.2-RELEASE: the suite and `fuzz.vm` on both
      architectures, with the LLVM 21 of that release, and the fixes in
      `stable/15` since then as live patches of its kernel (2026-12-27;
      docs/UPSTREAM.md). They showed that a variable or a sysctl was left
      out when no function of its file changes (`extract.wanted_data()`;
      docs/DESIGN.md 2).
- [x] The 39 commits that followed in `stable/15`, the same way
      (2026-12-30; docs/UPSTREAM.md). They showed that `THIS_MODULE` and
      the linker sets of a module were those of the patch in the new code
      (`own_name()`, `livepatch_sym_file()`, `own.vm`; docs/DESIGN.md
      4.8).
- [x] The build of a module that a patch changes is told by its code,
      too, not only by the names and sizes of its functions (2026-12-28;
      `extmod.vm`, `tests/fuzz/test_fuzz_modid.py`; docs/DESIGN.md 4.8).
- [x] Static data that a patch changes: `build --change-data NAME` writes
      the new first values of a table or a variable in the stop of the
      switch, and the old ones back; a changed constant that only
      functions of its file read comes with the patch without an option
      (2026-12-28; `data.vm`, `tests/fuzz/test_fuzz_data.py`,
      docs/DESIGN.md 4.14).
- [x] New per-CPU and per-vnet variables (`DPCPU_DEFINE`, `VNET_DEFINE`)
      in a patch (2026-12-28; `vars.vm`; docs/DESIGN.md 2).
- [x] A patch that gives a structure another layout is refused, told by
      the debug information of both builds; `--layout-ok NAME` lets one
      pass (2026-12-28; `tests/test_layout.py`,
      `tests/fuzz/test_fuzz_layout.py`; docs/DESIGN.md 2).
- [x] A warning for constants of an enumeration that the patch gives
      other numbers, and for its variables that the kernel links into its
      lists (2026-12-29; the same tests; docs/DESIGN.md 2). A macro with
      another value shows nowhere but in the diff.
- [x] A warning for a changed function that the kernel has called already
      for what is there: the handler of a module's events, the `attach` of
      a driver (2026-12-30; the same tests; docs/DESIGN.md 2).
- [ ] arm64, what is left: an arm64 machine that is not QEMU.

## Upstream items worth tracking

From `docs/ANALYSIS.md`, in priority order: single-instruction patch site
(A1, B3), FRED entry and lock-free lookup (B1, B2), unload safety (A2, B7),
FBT/kinst coordination (A3), migration points for all threads (B4).
