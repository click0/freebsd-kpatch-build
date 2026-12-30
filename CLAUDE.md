# CLAUDE.md

Guidance for Claude Code (and other AI agents) working in this repository.

## Project

`kpatch-build` builds live-patch modules (`.ko`) for the FreeBSD kernel from
ordinary source diffs: the FreeBSD counterpart of Linux `kpatch-build` /
`klp-build`.

- **Idea and the kernel live-patching subsystem: Federico Angelilli**
  (FreeBSD GSoC 2026, https://wiki.freebsd.org/SummerOfCode2026Projects,
  Phabricator https://reviews.freebsd.org/D59491, code in
  https://github.com/fedang/freebsd-src branch `gsoc-livepatch`).
  Keep this credit in README.md, README.uk.md, docs and file headers.
- This repository is an independent companion project by Vladyslav V.
  Prodan (github.com/click0): the build tool and `kernel/`, an independent
  kernel side for the same module format (docs/DESIGN.md). It is not
  affiliated with FreeBSD, dynup/kpatch or the author of the kernel work.
- `kernel/` is an **experimental reference implementation** (owner's
  decision, 2026-12-08): for testing the tool on a kernel side this
  project controls and for trying out the design changes of ANALYSIS.md.
  Keep it labelled so in README.md, kernel/README.md, docs/DESIGN.md
  and their translations. Never present it as a replacement for, or a
  competitor to, the author's subsystem; that subsystem stays the primary
  target.
- Status: experimental, amd64; `kernel/` also arm64, with less of it
  (since 2026-12-22, QEMU only). Tested on a synthetic kernel, against
  the real upstream `buildpatch(8)`, and in QEMU on real kernels since
  2026-12-05: the upstream branch (with the B10 workaround), the code of
  D59491 and `kernel/` (docs/UPSTREAM.md). Not yet on real hardware or
  with KVM.

## Talking to the owner

The owner writes in Ukrainian (sometimes Russian). Answer in Ukrainian.
Code, comments, commit messages and English docs stay in English;
`X.uk.md` is the Ukrainian translation of `X.md`.

## Layout

```
kpatch-build          launcher script (python3)
kpb/elf.py            ELF64 reader/writer, stdlib only
kpb/x86.py            x86-64 instruction length decoder (PC-relative bias;
                      the entry rule of a switch thread by thread)
kpb/a64.py            the same for arm64: what a relocation's instruction
                      addresses, landing pads, the entry rule
kpb/kernel.py         kernel.full: build-id, compiler, sympos (kernel rules);
                      ModuleImage: a foo.ko as the target of a patch
kpb/diff.py           per-function object comparison, normalized relocations
kpb/patchmap.py       line map of a file before and after the patches +
                      function extents (__LINE__-only differences of debug
                      kernels)
kpb/extract.py        builds the patch object, PATCH_RELOC for statics
kpb/data.py           static data that a patch changes (--change-data):
                      the places that differ, constants that come along,
                      tables of vnode operations that take from a
                      changed one, tables of the methods of drivers
                      and the classes that have or inherit them
kpb/dwarf.py          the types in an object's debug information (DWARF
                      2 to 5, stdlib only)
kpb/layout.py         structures to which a patch gives another layout
kpb/macros.py         macros to which a patch gives another value
kpb/members.py        members that a patch adds, kept beside their objects
                      (--keep-layout): rewrites the patched sources in
                      the tree by the messages of clang
kpb/module.py         module records (kpatch_info), Makefile, finalize, reader
kpb/meta.py           kpb_meta.c + Makefile for buildpatch.mk (--buildpatch)
kpb/bmeta.py          bmake meta files (META_MODE): commands, files read
kpb/hooks.py          template of a hooks file (callbacks, shadow variable,
                      state)
kpb/snapshot.py       what later patches need of a kernel build directory:
                      an archive with a manifest (the sources the build
                      read, from the meta files or, without meta mode,
                      the .depend files and the makefiles make reads);
                      build checks a directory unpacked from one
kpb/toolchain.py      the compiler of the build in a snapshot (--compiler)
kpb/index.py          a list of published patch modules by the kernel's
                      build-id, signed and checked by openssl(1)
kpb/build.py          FreeBSD pipeline: patch, meta files or make -n
                      (the modules' objects: the meta files of their
                      directories, or make -n modules-all),
                      compile x2, revert
kpb/cli.py            subcommands: build, diff, extract, finalize, inspect,
                      kernel-info, hooks-template, snapshot, index
kernel/               kernel side: sys/ overlay, link_elf_obj.c.diff
                      (link_elf.c.diff, link_elf-ctf.c.diff: the same
                      hooks for arm64), apply.sh
                      (sys/kern/subr_textown.c, sys/sys/textown.h: the
                      patched entries, which other writers of kernel
                      text ask about; patches/sdt_machdep.c.diff puts
                      the question into sdt, and apply.sh inserts it
                      into fbt and kinst, and into fbt.c what makes
                      the probes fbt left out; patches/cpu_machdep.c.diff:
                      the handler of an NMI asks whether a switch is
                      being made (trap-nmi.c.diff: trap() does, on
                      every branch), and patches/mca.c.diff: the handler
                      of a machine check does; patches/kern_malloc.c.diff,
                      uma_core.c.diff and vm_kern.c.diff: free(9),
                      uma_zfree(9) and kmem_free(9) report what they
                      free while a shadow variable is
                      followed, and vm_page.c.diff: a page that is
                      freed; patches/exception.S.diff and
                      trap.c.diff: a breakpoint in kernel mode asks
                      the live-patching code first while it writes
                      jumps with the CPUs running, and
                      kern_thread.c.diff, kern_fork.c.diff: a thread
                      made meanwhile marks itself; kern_linker.c.diff:
                      an unload that is refused half way is told to
                      the live-patching code)
tests/                unittest suite, fixtures (filemon/: meta files
                      from a FreeBSD host), stubs, fetch_upstream.sh
                      (test_pipeline: the good path; test_units: error
                      paths one by one; test_bmeta: builds from meta
                      files; test_modules: a patch for a module,
                      also one built outside the kernel build;
                      test_docs: the three forms of HOW-IT-WORKS;
                      test_release: the release script; test_port:
                      the port, and the tool where it installs it;
                      test_publish: snapshots of build directories,
                      lists of patches; test_data: static data that a
                      patch changes, for both architectures;
                      test_layout: structures with another layout;
                      test_macros: macros with another value;
                      test_members: new members beside their objects)
tests/fuzz/           fuzz tests (README.md there): test_fuzz_*.py, one
                      per reader, with fuzzlib.py; C code of kernel/
                      on the host under ASan and UBSan
                      (test_fuzz_shadow.py, shadow-harness.c;
                      test_fuzz_stale.py, stale-harness.c;
                      test_fuzz_frames.py, frames-harness.c;
                      test_fuzz_modid.py, modid-harness.c;
                      test_fuzz_data.py, data-harness.c); and the
                      VM run against kernel/: fuzz.vm, fuzzmod.py
                      (damaged copies of a module), fuzz-guest.sh
                      (loads them)
tests/realkernel/     KPATCH, KPATCH-MINI, KPATCH-DEBUG, LIVEPATCH-MINI,
                      LIVEPATCH-DEBUG (LIVEPATCH-DEBUG14: for a release
                      or stable branch), LIVEPATCH-GENERIC, LIVEPATCH-NOP
                      (a nop at every function's entry,
                      -fpatchable-function-entry=5), LIVEPATCH-ARM64,
                      LIVEPATCH-ARM64-DEBUG (LIVEPATCH-ARM64-DEBUG14)
                      configs; patches
                      (hostname, nanosleep, shadow, cumulative, module,
                      module-kernel, module-two, module-use, module-statics,
                      module-hold, module-hold-all, module-hold-two,
                      callout: loadav(), which sets its callout again;
                      new-sysctl: a node and a tunable of the patch;
                      cache-purge: a function with SDT probes;
                      priv-check: one with four probe sites;
                      entry-forms: functions whose first
                      instructions read memory; module-back;
                      module-entry: functions written by hand that
                      start with a test, a jump, 16 bits, a lock;
                      module-call: with a call, a return, a jump;
                      entry-forms-arm64: functions whose first
                      instruction there takes the program counter;
                      new-failpoint: a fail point, unloaded while set);
                      obj-hooks.c: hooks for a module that count
                      their calls;
                      kpbmod/: a test module of two files with the
                      same static names and a sysctl that keeps its
                      writer asleep in the module, a third with
                      a handler of NMIs (module-nmi: a patch for
                      it) and a fourth whose sleeper keeps the
                      return address of a call that is over
                      (module-stale) and a fifth with a function
                      written by hand whose jump a sysctl points
                      into its first instructions (module-back),
                      and a sixth with seven such functions
                      (kpbmod_entry.c, module-entry) and a seventh
                      with DTrace SDT probes the module defines
                      (kpbmod_sdt.c, module-sdt) and an eighth with a
                      function that sleeps in a page fault and one
                      that does in an instruction laid elsewhere, as
                      ld does on arm64 (kpbmod_fault.c,
                      module-fault) and a ninth with functions that
                      start with a call, a return or a jump and can
                      keep a thread asleep below the call
                      (kpbmod_call.c, module-call) and a tenth with
                      a table of functions, a variable and constants
                      (kpbmod_data.c, module-data, module-data-two)
                      and an eleventh with a per-CPU and a per-vnet
                      variable (kpbmod_vars.c, module-vars) and a
                      twelfth that shows its linker file and linker
                      sets (kpbmod_own.c, module-own) and a
                      thirteenth with five objects of one structure in
                      memory of each kind (kpbmod_keep.c, kpbmod_keep.h,
                      module-keep, module-keep-two) and a fourteenth
                      with two classes of kobj(9), one inheriting from
                      the other (kpbmod_meth.c, kpbmod_if.m,
                      module-methods, module-methods-two) and a
                      fifteenth with a function in two parts, as gcc
                      makes them (kpbmod_cold.c, module-cold), which
                      run-cycle.sh copies to sys/modules/kpbmod of the
                      tree, as it does kpbuse/, a module that takes a
                      function from kpbmod.ko (module-use)
                      + .vm scripts (sysctl.vm: a sysctl that a patch
                      adds; callout.vm: a function that gives
                      the kernel its own address; shadow.vm: shadow
                      variables and a callback, shadow-hooks.c;
                      follow.vm: variables
                      that go with their objects, follow-hooks.c: a
                      destructor for them; veto.vm: a patch with two
                      modules that refuse its unload, veto-hooks.c;
                      replace.vm: a cumulative
                      patch; replace-set.vm: one that names the set
                      it replaces; state.vm: one that takes over what
                      the hooks of another have done, state-hooks.c;
                      module.vm: patches for cc_dctcp.ko, a
                      module the LIVEPATCH-* configs are built with,
                      which comes and goes, one of them also for a
                      function of the kernel; twomodules.vm: one
                      patch for cc_dctcp.ko and kpbmod.ko, one for the
                      second of two statics of a name, one for
                      kpbuse.ko that reads data of kpbmod.ko;
                      extmod.vm: a
                      patch for kpbext.ko of extmod/, a module that
                      run-cycle.sh builds outside the kernel build,
                      as a port would, and one for it and the kernel
                      (extmod-both.patch with extmod-kernel.patch);
                      port.vm: a patch for if_re.ko of the port
                      net/realtek-re-kmod (re-probe.patch), whose
                      source ports/re/SOURCE names by its commit and
                      run-cycle.sh fetches (tools/vmtest/fetch-source.sh)
                      and builds as the port does;
                      busy.vm: switches
                      that find a thread in the code they change;
                      cold.vm: the same with the thread in the other
                      part of its function;
                      stale.vm: switches past a sleeper that has only
                      a left-over return address into that code;
                      objhooks.vm: the hooks of a set for a module
                      that comes and goes;
                      data.vm: static data that patches change, of the
                      test module and the vnode operations of UFS
                      (data-vop.patch);
                      methods.vm: classes of drivers that get a method
                      or lose one, of the test module and the PCI buses
                      of the kernel (pci-pnpinfo.patch);
                      vars.vm: per-CPU and per-vnet variables that
                      patches add, one of them in ip_input()
                      (ip-vars.patch), with jails that have their own
                      network stack;
                      own.vm: what the linker gives a module for
                      itself: its linker file (THIS_MODULE), the
                      ends of its linker sets;
                      keep.vm: members that patches add to a structure
                      of the test module and to struct loginclass
                      (loginclass.patch, keep-hooks.c), beside their
                      objects;
                      perthread.vm: sets switched thread by thread,
                      over sleeping threads and turned round, and
                      perthread-module.vm (a module's functions) and
                      perthread-kernel.vm, its parts that arm64 runs
                      too; perthread-arm64.vm: the two ways out of a
                      module's function there, one after the other, and
                      first instructions that a stub does in its own way;
                      nop.vm: the same on LIVEPATCH-NOP, with the
                      stacks read while the CPUs were stopped
                      (-k LIVEPATCH-NOP -s tests/realkernel/nop.vm;
                      not in the suite);
                      dtrace.vm: probes of fbt, kinst and sdt on a
                      function before and after its patch, and sdt
                      probes in the new code of one, those of the
                      test module too, and a thread asleep in kinst's
                      copy of an instruction, with the
                      DTrace modules the LIVEPATCH-* configs build;
                      nmi.vm: sets switched under NMIs that QEMU
                      sends, one a patch for the function the test
                      module's NMI handler counts in;
                      mce.vm: sets switched under machine checks
                      that QEMU sends, one a patch for mca_scan()
                      (mca-scan.patch, made for mca.c with kernel/
                      applied);
                      nmi-bodies.vm: a patch for trap(),
                      nmi_handle_intr() and mca_intr() themselves,
                      switched under both (nmi-bodies.patch;
                      nmi-bodies-14.patch for FreeBSD 14: run-cycle.sh
                      takes NAME-14.patch there when there is one);
                      preload.vm: the
                      patch loaded by the boot loader and enabled by
                      sysctl.conf (README, "At boot"), and one for
                      another kernel that stays out;
                      stress.vm: switching and load cycles under load;
                      stress-upstream.vm: the same for the upstream branch;
                      sdt-upstream.vm: sdt probes in the new code of
                      a patch on the upstream sides (-k KPATCH-DEBUG,
                      which builds DTrace and sdt; not in a suite);
                      boot.vm, included by all; suite*.vm: all in one
                      boot; suite-arm64.vm: those an arm64 kernel runs)
tools/vmtest/vm.py    drives a FreeBSD VM in QEMU over the serial console
                      (`@nmi N`: NMIs from QEMU while a command runs;
                      `@mce N`: machine checks; `@reboot` boots in a
                      new QEMU: QEMU keeps translated code across a
                      reset, and boots hung on a kernel stack laid on a
                      page with code of the boot before, docs/UPSTREAM.md
                      2026-12-20)
tools/vmtest/run-cycle.sh  kernel + live patch + VM test in one command
tools/vmtest/fetch-source.sh  the source of a port's module, by the
                      repository and commit of a SOURCE file (git
                      fetch of that commit only; nothing of it is kept
                      in this repository)
tools/vmtest/relaxko.py  rewrites the GOT references of the host's
                      clang 18 in a module, in place or in a copy
tools/vmtest/port-check.sh  the port: the release file against
                      distinfo, then make stage and check-plist in the
                      VM (tests/port/stage.vm) with the framework of a
                      ports tree, and portlint, make package, the
                      package and make install (tests/port/package.vm);
                      --arch arm64: in the arm64 VM
tools/vmtest/fetch-packages.py  packages of pkg.FreeBSD.org and what
                      they depend on, for a VM without a network,
                      checked against the sums of the catalogue
port/sysutils/kpatch-build  FreeBSD port of the last release (not in
                      the ports tree, see the rules below): Makefile,
                      distinfo, pkg-descr, files/kpatch-build.in (the
                      command, which starts the tool in
                      share/kpatch-build without bytecode files)
tools/port-distinfo.sh  points the port at a release: DISTVERSION and
                      distinfo
tools/cloud-setup.sh  setup script for cloud sessions (Ubuntu 24.04)
tools/b10-workaround.sh  boot panic B10 of the upstream branch: check a
                      kern_kpatch.c, or work around it in a local checkout
docs/CLOUD-TEST.md    real-kernel test plan: cross-build + QEMU
tools/check-upstream.sh  compares docs/upstream.lock with upstream
tools/check-trees.sh  does kernel/ still apply to FreeBSD's main, stable
                      and release branches (fetches only the files it changes)
tools/release-notes.py  checks a version and prints the text of its
                      release (for .github/workflows/release.yml)
docs/releases/        X.Y.Z.md: the text of a release, when it has one
                      of its own (else the section of CHANGELOG.md)
docs/ANALYSIS.md      review of D59491 / gsoc-livepatch (findings A1-D2)
docs/DESIGN.md        design of the tool + kernel/, limits, roadmap
docs/HOW-IT-WORKS.md  what the tool and kernel/ do, in pictures (Mermaid);
                      HOW-IT-WORKS.uk.md is the same in Ukrainian and
                      how-it-works.html the same as one web page with
                      both languages, which loads nothing from the
                      network: change the three together
                      (tests/test_docs.py compares their shape)
docs/PUBLISHING.md    live patches for published kernels: snapshot and
                      index, step by step
*.uk.md               Ukrainian translations: README, kernel/README,
                      docs/ANALYSIS, DESIGN, HOW-IT-WORKS, PUBLISHING
docs/UPSTREAM.md      tracked upstream state and log
docs/drafts/          texts for the owner to send upstream (Status line)
```

## Commands

```sh
python3 -m unittest discover -s tests -v   # needs clang, ld.lld; libelf-dev
                                           # + network for the compat test
KPB_KEEP=1 python3 -m unittest ...         # keep /tmp/kpb-test.* for debugging
KPB_FUZZ_N=3000 KPB_FUZZ_SEED=7 python3 -m unittest discover -s tests/fuzz
                                           # longer fuzz run (default 300, 1)
./kpatch-build --help
sh tools/check-upstream.sh                 # 0 = no change, 10 = changed
sh tools/check-trees.sh                    # 0 = kernel/ applies, 10 = not
```

CI (`.github/workflows/tests.yml`) runs the suite on Ubuntu 24.04;
`upstream-watch.yml` checks upstream weekly, and whether `kernel/` still
applies to FreeBSD's branches, and opens an issue.

## Conventions

- Python 3.6+, **standard library only** (it must run on a stock FreeBSD
  host with nothing but python3). Keep syntax compatible with 3.6; no
  third-party packages.
- Every source file starts with a header:

  ```
  """<file> — <short description> (kpatch-build)

  <optional longer description>

  Author: Vladyslav V. Prodan
  Contact: github.com/click0
  Version: x.y.z
  Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
  """
  ```

  Shell and C files carry the same fields as comments. **Do not add a phone
  number**: the repository is public.
- Files in `kernel/` (meant for the FreeBSD tree) start with the FreeBSD
  license template, then the header above as a separate comment:

  ```
  /*
   * Copyright (c) 2026 Vladyslav V. Prodan
   *
   * SPDX-License-Identifier: BSD-2-Clause
   */
  ```

  `BSD-2-Clause`, never `BSD-2-Clause-FreeBSD`; no "All rights reserved";
  no e-mail address. Changes to existing FreeBSD files (`kernel/patches/`)
  get no copyright line.
- Version lives in `kpb/__init__.py`; bump it together with the headers,
  README "Author and license" sections and CHANGELOG.md.
- License: BSD 3-Clause (LICENSE); `kernel/` is BSD 2-Clause
  (kernel/LICENSE), as FreeBSD asks for new contributions. The owner
  decided (2026-12-06) to keep the rest of the repository BSD 3-Clause;
  do not propose relicensing it.
- Keep README.md and README.uk.md in sync, and so kernel/README.md,
  docs/ANALYSIS.md, docs/DESIGN.md and docs/PUBLISHING.md with their
  `.uk.md`: full translations, section by section, with the same
  headings, tables, lists and code blocks. A change to one is a change
  to the other in the same PR. A Ukrainian document links the Ukrainian
  form of another where there is one.

## Upstream code: rules

- **Do not copy or vendor code from fedang/freebsd-src.** Its new files have
  no license headers (finding C6). Talk to the interface; the tests fetch
  upstream files at a pinned commit (`tests/fetch_upstream.sh`, `REF`).
  `kernel/` is written independently; keep it that way (stock FreeBSD
  context lines in `kernel/patches/` are fine).
- When the interface changes (`buildpatch.h`, `sys/kpatch.h`,
  `SHN_FREEBSD_KPATCH`, `kpatch_resolve()` counting rules), update
  `kpb/meta.py` / `kpb/kernel.py`, bump the pin in `tests/fetch_upstream.sh`
  and `docs/upstream.lock`, and add a log entry in `docs/UPSTREAM.md`.
- Never post to Phabricator, mailing lists or the author's repository on the
  owner's behalf. Draft text for the owner instead, when asked; the owner
  decides what is sent and when. Drafts live in `docs/drafts/`, each with
  a Status line: never send them, and do not change, add or propose one
  unless the owner asks (owner's decision, 2026-12-23), the weekly check
  included. When upstream moves and a draft's facts are out of date, say
  so to the owner and leave the file as it is.
- The port (`port/sysutils/kpatch-build`) stays in this repository: the
  owner decided (2026-12-09) not to file the request for a new port.
  Never file it (FreeBSD Bugzilla, Phabricator, a pull request to the
  ports tree) on the owner's behalf. `MAINTAINER` is the address the
  owner gave for it; it is the only address of a person in the
  repository, and belongs in the port's Makefile only.
- A weekly scheduled task (Mondays) checks upstream. It never pushes to
  `main`: all its changes, docs and code, go to a branch
  `upstream-sync-<date>` with a PR into `main` (one open PR at a time; it
  adds to an open one). Check open PRs before starting similar work.

## Key technical facts

- Symbol positions (`sympos`) must follow the kernel's rule: count every
  symbol with the same name and `st_value != 0`, any type, in symbol table
  order. Upstream `buildpatch` counts only `STT_FUNC` (C1); we always pass
  `PATCH_USING_SYMPOS`. Positions count from 0 (`kpbmod_show:1` in
  `kern.patch.trampolines` is the second symbol of that name).
- Target rules depend on the kernel side (`KernelImage.live_patch_side`,
  `kpb/kernel.py` `SIDES`): `livepatch` (`kernel/`) takes any `STT_FUNC`
  of 5+ bytes; `kpatch-jmp` (D59491, branch `kpatch-backup`, no
  `kpatch_trap_handler`) functions larger than 5 bytes; `kpatch` (branch
  `gsoc-livepatch`) only those whose first byte is also `push %rbp`
  (0x55). clang shrink-wrapping breaks the latter; such kernels should use
  `makeoptions CONF_CFLAGS="-mllvm -enable-shrink-wrap=false"`.
  `kernel-info --functions` counts what each rule accepts.
- `kernel/` (docs/DESIGN.md): hooks only in `link_elf_obj.c` and, for
  arm64, `link_elf.c`; transitions
  stop every CPU with `smp_rendezvous()` and look on the kernel stack of
  every thread for return addresses (call-preceded) and trap-frame PCs in
  the affected code (`livepatch_ahead()` reads the stacks before each
  stop and notes `td_generation` and `TDF_LIVEPATCH` of who is outside:
  the stop reads only those of threads that have run since; not while
  another set is switched thread by thread, which needs the flag,
  `rv->nomark`); disable checks the module's functions. Test changes there with
  `run-cycle.sh --overlay -k LIVEPATCH-DEBUG --suite` (`SMP=4`): hostname,
  sysctl, nanosleep, callout, shadow, follow, veto, replace,
  replace-set, state, module,
  twomodules, extmod, port (which fetches the source of a port once),
  busy, cold, ahead, stale, objhooks, data, methods, vars, own, keep,
  perthread, dtrace, nmi, mce, nmi-bodies and stress in one
  boot, then preload with two more. After a
  change to what it reads from a module (`livepatch_read()`, the link
  hooks), also run
  `-s tests/fuzz/fuzz.vm`: 2700 damaged modules (those of the five
  module patches twice, the module loaded before and after them; those of
  the two patches built with `--per-thread`, enabled through stubs), none
  may panic, stay loaded or leak, and one whose replacement or hook is not the
  start of a function must be refused (kind `r` of `fuzzmod.py`; kind
  `k`, a hook that takes its address from the module the patch
  changes, is refused when that module is loaded and keeps it out
  when it comes later: `livepatch_pointers_ok()` runs at the load of
  the patch and again whenever its relocations are applied again).
  Its checks guard against
  malformed records, not against a hostile module (a module is kernel
  code anyway). Keep its sysctl names compatible with the upstream
  branch (`kern.patch.<set>.enable`, `kern.patch.trampolines`).
- arm64 (docs/DESIGN.md 4.13): `kern_livepatch.c` is shared, what
  differs is in the two `livepatch_machdep.c` behind the MD interface of
  `sys/livepatch.h` (`livepatch_md_head()`, `livepatch_md_veneer()`,
  `livepatch_md_relocate()`, `livepatch_md_switch_pc()`): a change to
  that interface is a change to both files, and
  `tests/test_kernel_side.py` runs both on the host
  (`Arm64MachineTest`). An entry gets one `b` behind its landing pad
  (`bti c`, `paciasp`), to a veneer in the kernel's text, because
  modules are loaded gigabytes away; the veneer undoes a `paciasp` that
  has run. A function of a module gets the `b` to a veneer that a patch
  built with `--per-thread` has room for, behind the room for its stub
  (`LIVEPATCH_STUB_ROOM`, 96 bytes there, `module.stub_room()`), when
  that is in reach (`livepatch_md_reach()`), or to one of the kernel's
  where those are (a module of the boot loader); else the veneer's
  instructions and the address in place (`livepatch_md_need()`,
  `a64.entry_len(code, far=True)`, which every function of a module has
  to have room for: the tool cannot know the distance); a thread behind
  the first of them is a thread in the code that is left
  (`livepatch_md_long()`, `livepatch_range_jumps()`). Which entries can
  be patched is decided twice, by `livepatch_md_check()` there and
  `a64.entry_problem()`: change the two together. A return address left
  over is told by the frame records (`livepatch_md_step()`; the chain
  ends at a context that an interrupt saved), and
  `tests/fuzz/test_fuzz_stale.py` runs `livepatch_stale()` with the
  machine code of both architectures. In a switch thread by thread a
  second veneer leads to the stub, which does the `paciasp` again and
  runs the one instruction that the branch replaces
  (`livepatch_md_movable()` and `a64.movable()`, changed together: a
  test compares them on random words); nothing is written while other
  CPUs may run it (`LIVEPATCH_MD_POKE` 0). `link_elf.c` finds a linker
  set by the symbols of its ends, so a set the tool carries brings weak
  references to them (`module.SET_ENDS`, `module.set_problems()`).
  `livepatch_md_untouchable()` returns the reason a function cannot be
  patched, or NULL; its arm64 list is `kernel.SWITCH_PATH_ARM64` in the
  tool (a test compares them). Run it with `run-cycle.sh --arch arm64
  --overlay -k LIVEPATCH-ARM64-DEBUG --suite` (docs/CLOUD-TEST.md; a
  `WORK` of its own).
- An arm64 kernel is linked with `--fix-cortex-a53-843419`: `ld.lld`
  lays some loads and stores behind the text, with a branch in their
  place and one back. A thread stopped or asleep there has a program
  counter in no function: `livepatch_hit_moved()` looks where the
  branch behind the instruction leads (`livepatch_md_branch()`,
  `LIVEPATCH_BRANCH_LEN`, 0 on amd64), and only at ranges that are not
  a module's (`r->module`): the branch at a patched entry leads into a
  patch too, and is not a thread inside it.
- gcc makes `foo.cold` of what it takes for seldom run, entered by a
  jump from `foo()` and left by one into its middle.
  `diff.settle_parts()` takes the two into the patch together and
  redirects `foo()` only: never a part, whose first instruction may
  have a thread with the frame of the old function. `kernel/` finds the
  old part by its name and a jump between the two
  (`livepatch_cold_part()`, `__noinline`: the tool looks for its name
  and warns that a switch does not see a thread there where the kernel
  has none; `ColdPartTest`, `cold.vm`), as one more range of the code
  that a switch leaves (`livepatch_range_cold()`: wherever an old
  function becomes a range).
- `kldunload` of a patch: `livepatch_kld_unload_try()` runs first
  (`EVENTHANDLER_PRI_FIRST`; `text_left_unload()` next), before sdt's
  handler takes the sites in the file out of its lists, which it does
  not undo when the unload is refused. A later refusal comes back
  through `livepatch_link_stays()` (`kernel/patches/kern_linker.c.diff`,
  called where `linker_file_unload()` returns an error):
  the sets can be enabled again unless a module of the file is gone
  (`nmodules`), and sites sdt has forgotten are turned off for good
  (`livepatch_rv_silence()`): sdt would leave one that is on calling
  DTrace with probe number 0. `veto.vm`, `dtrace.vm`.
- `kernel/` is one set of files for all branches from 14 on
  (docs/DESIGN.md 4.10, 4.11; `kernel/README.md`). Where the branches
  differ, a diff puts a frame around a function whose body differs
  (`kern_linker.c.diff`) or a function before it that has its name
  (`trap-nmi.c.diff`), or stands alone and is
  applied when its function is there (`link_elf-ctf.c.diff`,
  `trap.c.diff`), and `sys/livepatch.h` asks `__FreeBSD_version`. After
  a change to `kernel/` run `sh tools/check-trees.sh`; after one to a
  diff also the suite on 14 (`LIVEPATCH-DEBUG14`, docs/CLOUD-TEST.md);
  after one to what reads the stacks of threads also
  `-s tests/realkernel/swapped.vm` there: 14 takes stacks out of memory
  (`LIVEPATCH_SWAPPED()`, `livepatch_live_swapin()`), and one that is
  brought back again and again for a thread that has not run keeps the
  swapper from everybody else (`struct livepatch_note`).
  A VM script tells 14 by `kern.osreldate` where it expects something
  else (`tp` in `dtrace.vm`).
- Extensions of `kernel/` that the upstream branch does not have: a
  cumulative set (`build --replace`, `LIVEPATCH_SET_REPLACE` =
  `module.SET_REPLACE`, bit 0 of the set flags, which upstream ignores;
  the tool refuses it for another kernel side and with `--buildpatch`;
  `build --replace-set NAME` makes one that replaces only the sets it
  names: `livepatch_replaces`, `struct livepatch_md_replace`,
  `kern.patch.<set>.replaces`), states of a set (`build --state
  NAME=VERSION`: `livepatch_states`, `struct livepatch_md_state`,
  `kern.patch.<set>.states`; what its hooks do to the system, which the
  set that replaces it must know in that version or a later one:
  `livepatch_states_take()`; the hooks ask `livepatch_state_prev()`,
  from `pre_patch` to `post_patch` only, and keep what they need in a
  shadow variable of the object NULL, never in the module: the older one
  may be gone; the tool knows by the name of `livepatch_state_prev()`
  whether `kernel/` has them), hooks of a set for a module
  (`build --obj-coming MODULE.ko=FUNC`, `--obj-going`:
  `livepatch_objhooks`, `struct livepatch_md_objhook`; they run when
  the set's functions in that module come into effect and go, by a
  switch or by the module's load and unload, and cannot refuse;
  `--obj-check` and `--obj-cancel`, `livepatch_objchecks`, `struct
  livepatch_md_objcheck`: one that runs before that and can, and one that
  undoes it when something else refuses. All are given the module, and
  `hooks-template --module MODULE.ko` writes them),
  a set switched thread by thread (`build --per-thread`,
  `LIVEPATCH_SET_PERTHREAD` = `module.SET_PERTHREAD`, bit 1 of the set
  flags; docs/DESIGN.md 4.9: the patch brings 48 bytes of executable
  room for each function record behind `livepatch_stubs`, the kernel
  writes stubs there that choose the code by `TDF_LIVEPATCH` of the
  thread, a scan in a kernel thread moves the threads one by one, and
  `kern.patch.transition` shows the switch; one at a time (a limit
  the owner decided to keep, 2026-12-17: do not propose lifting it),
  and it can be turned round by writing the other value to `enable`;
  the scans read the threads that are off the CPUs under their thread
  locks and stop the CPUs only for the others, `kern.patch.stops` and
  `kern.patch.stop_stacks` count that, and a switch ends only when
  every thread was seen outside the stubs; a thread a scan cannot
  move is asked to look for itself on its way to user mode,
  `livepatch_ast()` for `TDA_LIVEPATCH` = `TDA_MOD4`, and
  `kern.patch.transition_wake=1` ends the interruptible sleeps of the
  threads in the way with `sleepq_abort(td, ERESTART)`: a program can
  see that as `EINTR`, so never make it automatic)
  and shadow variables (`livepatch_shadow_*()`; a patch that uses them
  includes `<sys/livepatch.h>` and loads on `kernel/` only). The hooks
  of a replaced set do not run. `tests/realkernel/shadow-hooks.c` is
  the text of `hooks-template --shadow -n kpbtest` (a unit test
  compares them): change `kpb/hooks.py` and the file together.
- The first instructions of a function that a stub may run in its
  place are decided twice, by `livepatch_md_entry()` in
  `kernel/sys/amd64/amd64/livepatch_machdep.c` and by `x86.entry_len()`:
  change the two together (`tests/test_kernel_side.py` compiles the
  kernel's function on the host and compares them on random code).
  That no jump of the function aims into those instructions both
  check too (`x86.per_thread_problem()`; `livepatch_md_entry_jumps()`
  with `livepatch_md_insn()`, a decoder of instruction lengths whose
  tables are those of `kpb/x86.py`: a change to one is a change to
  the other, and `test_instruction_lengths_are_the_tool_s` compares
  them; a function the kernel cannot read so is switched with all
  threads at once). An instruction may have
  a memory operand; for one relative to `%rip` `livepatch_md_stub()`
  corrects the displacement, because the stub is elsewhere (the
  tool only has to know the length). A jump is one of
  them too: the stub's copy has 32 bits of distance and aims at the
  same place, which must not be one of the instructions the stub
  runs, and a short jump is four bytes longer there (three without a
  condition), which both
  sides count against the sixteen bytes (`room` in
  `livepatch_md_entry()` and `x86.entry_len()`). A `ret` and a jump
  without a condition must be the last of them (what stands behind one
  may be reached by the table of a switch). `call rel32` is the last by
  its length: the stub pushes the address behind it in the function
  and jumps, never calls (a return address into a stub), and because
  no call stands before that address in memory while the entry leads
  to the stub, the scan looks for it in the bytes the function had
  (`livepatch_retaddr()`, `livepatch_call_target()`, the `own` of
  `struct livepatch_range`: docs/DESIGN.md 4.9). No call or jump
  through a pointer, nothing that can trap but by its memory
  operand (no `div`), a `lock` only where memory is written, and
  nothing that changes the interrupt flag or a control register. The
  instructions may take all sixteen bytes when the function goes on
  behind them (`livepatch_md_entry()` is given the function's size).
  `kpbmod_entry.c` and `kpbmod_call.c` of the test module have such
  functions, written by hand; `perthread.vm` runs them through their
  stubs. `nop` is one of them: a
  kernel built with `-fpatchable-function-entry=5` starts every C
  function with one of five bytes (`livepatch_md_entry_single()`,
  `x86.entry_single()`: no thread can be stopped inside what the jump
  replaces, and the start of a switch reads no stack).
- `kernel/` and DTrace share the entries of functions by a list of
  claims (docs/DESIGN.md 4.10): `text_claimed()` of
  `sys/kern/subr_textown.c`, which is in every kernel, answers whether
  an address is in the bytes of an enabled patch's jump or of a switch
  in flight; the list is worked out from the text at the end of every
  stop (`livepatch_claims()`), so a module that comes or goes under an
  enabled patch does so in a stop too. fbt, kinst and sdt ask before
  they write (`text_claimed_write()`, which notes the last write kept
  out of a place, 64 places at most) and write nothing there; the
  stop after which the place is no longer claimed makes the noted
  write (`text_deferred_run()`; `kern.text_deferred`), and the notes
  of a file that is unloaded are forgotten. fbt, which makes its
  probes only when a file is loaded, has the functions it leaves out
  noted (`text_claimed_func()`, `kern.text_left`) and is given them
  by its blanket provide operation once their entries are free
  (`text_provide_left()`); one sx lock keeps those notes and fbt's
  walk of a file (`text_provide_file()`) apart, and is taken after
  DTrace's and the linker's locks, never before them; the notes of a
  file go at `kld_unload_try`, before DTrace takes its probes away,
  and all of them when fbt goes. The other way round
  `livepatch_md_check()` refuses a function with a breakpoint where an
  instruction starts in the bytes of the jump (at bind in the whole
  16-byte window, at the write in what is replaced), and
  `livepatch_tracepoint_on()` one with an enabled sdt tracepoint
  there. fbt and kinst are under the CDDL: no file or diff of them
  belongs in this repository, `kernel/apply.sh` inserts its own lines
  by their anchors and stops before it changes anything when the
  anchors are not there (`ApplyTest` in `tests/test_kernel_side.py`
  runs it on a made-up tree). On LIVEPATCH-NOP the jump replaces the
  nop only and the probes behind it stay usable: `dtrace.vm` expects
  that by `kern.ident`. kinst runs a copy of the instruction in memory
  of its own, and a thread there has nothing on its stack that names the
  function: `apply.sh` has `trampoline.c` say where that memory is
  (`text_copies_add()`, `text_copies_gone()`, which waits for a round of
  interrupts, so read it with interrupts disabled only), and
  `livepatch_hit_copy()` asks `livepatch_md_copy()` about the program
  counter of a saved context there: amd64 reads the way back behind the
  copy, arm64 cannot and takes the thread for one inside.
- The start of a switch thread by thread that reads no stack
  (`tr->ngate == tr->nstubs`: every disable, every enable on
  LIVEPATCH-NOP) stops nothing (`livepatch_tr_poke()`, docs/DESIGN.md
  4.4, 4.9): the claims are added and published with a terminator
  (`text_claims_set()`, a round of interrupts before the text is
  read), the threads are marked one by one (`livepatch_marking`;
  `LIVEPATCH_THREAD_NEW()` in `thread_link()` and where `do_fork()`
  sets `PRS_NORMAL`, because a pass over allproc skips `PRS_NEW`),
  `livepatch_md_poke()` writes the jumps as Linux's
  `text_poke_bp()` does: `int3`, the rest, the first byte, a round
  (`smp_rendezvous()` with no barriers) after each step, NMIs and
  machine checks held from the first breakpoint to the round after
  the last byte. A step that changes the first byte is made again
  after its round with the same byte (`livepatch_md_poke_first()`):
  a no-op on hardware, but QEMU's TCG can keep a translation of the
  entry made while the byte was written, and a CPU met the breakpoint
  after the write (DEBUG suite); a write to the page discards it.
  Then the claims are set again from the text
  (`livepatch_claims_now()`), as a stop would leave them.
  The trap code calls `livepatch_md_bpt()` for a
  kernel-mode `#BP` before DTrace's invop hook, only while
  `livepatch_md_pokes` is not NULL; `#BP` keeps interrupts disabled
  (`TRAP_NOEN`), which is why a round after the table is unpublished
  lets it be freed. `livepatch_md_bpt` is protected from patching by
  its `livepatch_` prefix. `kern.patch.pokes`, `poke_traps`,
  `poke_wait` (ms, tests), `transition_poke=0` (start in a stop as
  before). The final write and the moves stay in the stops that read
  the threads on the CPUs, and a switch with all threads at once
  stays a stop (owner's decision, 2026-12-17). `perthread.vm` and
  `nop.vm` check it.
- An NMI does not wait for stopped CPUs (docs/DESIGN.md 4.11).
  `trap()` and, from 15 on, `nmi_handle_intr()` call
  `livepatch_md_nmi_enter()` first (`kernel/patches/trap-nmi.c.diff`,
  `cpu_machdep.c.diff`): while the CPUs are stopped
  for a switch (`livepatch_md_nmi_hold()` in `livepatch_rv_action()`,
  which also waits for the handlers that had begun) an NMI is put off,
  and its CPU sends itself one after the release
  (`livepatch_md_nmi_resend()`; `kern.patch.nmi_held`,
  `kern.patch.nmi_resent`). The functions that ask do nothing else, stand
  before FreeBSD's own and have their names; a macro of the file calls the
  bodies below `trap1()`, `nmi_handle_intr1()` and `mca_intr1()`, which are
  `__noinline` and can be patched, and the sources of the bodies stay as
  they are, so that fixes apply (`patchmap.RENAME` reads the macro;
  `nmi-bodies.vm`, `test_bodies_behind_the_question`). What runs before the
  question (those that ask, and the entries of FRED) cannot be
  patched: the names are listed twice, `livepatch_md_untouchable()` in
  the kernel (refused at the load) and `kernel.NMI_PATH` in the tool
  (`problems()`, side `livepatch` only); a test compares the lists.
  In `nmi.vm` the test module takes
  the NMIs (`debug.kpbmod.nmi`): unclaimed ones at that rate hung the
  guest in QEMU with no patch loaded. `kpbmod_nmi.c` is a file of its own because
  the patches for the other two files name their lines.
- A machine check is held back by the same state
  (`kernel/patches/mca.c.diff`: `mca_intr()` asks
  `livepatch_md_mc_enter()`), but nothing can send it again: after the
  stop the thread that made it binds itself to each CPU that has put
  one off and calls `mca_intr()` there (`livepatch_mc_again()`,
  `livepatch_md_mc_again()`; `kern.patch.mc_seen`, `mc_held`,
  `mc_again`), never from the action of the rendezvous: the handler
  may wake a thread, which an action must not. Only one with `RIPV` in `MCG_STATUS` is put off, and
  `MCIP` is cleared for it (a second machine check under `MCIP` shuts
  the processor down); one without runs its handler at once, which
  panics. `mca_intr` is in both lists of names. `mce.vm` uses QEMU's
  `mce` monitor command (`@mce` of `vm.py`) with a status that is
  uncorrected and not enabled, which FreeBSD's handler returns from
  and leaves in the bank: the script ends with a scan
  (`hw.mca.force_scan`) so that no later one writes to the console.
  A command takes `@nmi` or `@mce`, not both (one QMP client).
  QEMU resets the guest when a machine check comes to a CPU that has
  not finished the one before ("Previous MCE still in progress"),
  which happens when QEMU has thrown its translated code away: it
  does when its buffer is full, every half minute while the guest
  starts program after program. So `VM.settle()` has the guest fill
  the buffer before machine checks begin, and a command under `@mce`
  must start few programs (`mce.vm` gives one `sysctl` all the
  values). Do not take `MCIP` out of what `@mce` sends to get rid of
  the reset: the second machine check then overwrites the frame of
  the first and its CPU hangs in `iretq`.
- The scan of a stack takes a return address into the code that is
  left for a thread inside it, unless `livepatch_stale()` shows that a
  call long over left it (docs/DESIGN.md 4.12): the frame pointers
  reach past the word, it is not the return address of a frame, no
  trap frame lies between the two frames around it, and the call
  before it names a function that makes its frame before it calls
  (`livepatch_md_call_target()`; `livepatch_framed()` follows every way
  from the function's start, and `livepatch_md_step()` of each
  architecture says what an instruction does: a call, a jump through a
  pointer or out of the function, a breakpoint and what is not known
  are doubts; `tests/fuzz/test_fuzz_frames.py` compares it with random
  functions whose ways are known, the host harness of
  `tests/test_kernel_side.py` with known ones); or,
  whatever lies between the two frames and whatever the call before
  the word is, the function of the lower frame was called from inside
  a function that makes its frame before it calls
  (`livepatch_func_of()`: the
  symbols of the kernel and of every loaded module, which the link
  hooks keep in `livepatch_mods`, with a malloc type of its own so
  that `vmstat -m` still shows what the patches hold;
  `kern.patch.unwind=2`, the default); or, below the innermost frame
  of a thread that is switched out, the function that its call of
  `cpu_switch()` returns to makes its frame before it calls
  (`livepatch_md_switch_ret()`: the saved stack pointer and program
  counter must agree). `test_left_over_return_addresses` runs
  `livepatch_stale()` on a made-up stack on the host, and
  `tests/fuzz/test_fuzz_stale.py` on random ones. A link of the
  chain can hold any value (the outermost frame keeps the program's
  `%rbp`): compare the ends of frames without a sum, which wraps
  (a `%rbp` of -8 had the scan read address 0 until 2026-12-19;
  `stale.vm` sleeps under one, `KPBMOD_STALE_FP`). Every
  doubt counts as a thread inside: a new way to call a word left over
  needs an argument like the three of 4.12.
  `kern.patch.unwind=0` turns it off, `kern.patch.stale` counts.
  The test module clears the stack below its handler before it makes
  the sleeper (`kpbmod_stale_clear()`): an unfilled buffer otherwise
  keeps what an interrupt left there, and `unwind=1` then refuses.
  An interrupt after that, before the sleeper sleeps, writes over the
  word or next to it: the sleeper looks at its buffer first and is
  made again then (`kpbmod_stale_intact()`,
  `debug.kpbmod.stale_again`; two suite runs in a row failed so,
  2026-12-20). `busy.vm` (a live address must still refuse) and `stale.vm` (a
  left-over one must not) belong together.
- A shadow variable goes with its object when its id is followed
  (docs/DESIGN.md 4.7): `livepatch_shadow_follow(id, dtor)`, and
  `free(9)`, `zfree(9)`, `uma_zfree(9)`, `uma_zfree_smr(9)` and
  `kmem_free(9)` report the address they free
  (`LIVEPATCH_OBJECT_FREED()`; the three allocator diffs), and
  `vm_page_free_prep()` a page by its `struct vm_page`
  (`LIVEPATCH_PAGE_FREED()`, `vm_page.c.diff`), while
  `livepatch_shadow_followed` is not 0. A page is freed with the VM's
  locks held (`kernel_object`'s for `kmem_malloc(9)`, which does not
  recurse, and `free(9)` of a record larger than the zones of
  `malloc(9)` takes it): the records of what goes with a page wait in
  `livepatch_shadow_late` for a call that may sleep
  (`livepatch_shadow_reap()`); never give one back there.
  `livepatch_shadow_object_freed()` reads the head of the hash chain
  without the mutex first, in a critical section: keep the path of a
  free that finds nothing that short (no atomic instruction). The
  table gets more chains, and fewer again below one variable in 32
  chains (`livepatch_shadow_fit()`; `livepatch_shadow_step()`, a few
  chains moved by every call that takes the mutex), and that read
  stays right by three rules, which `test_shadow_table_grows` of
  `tests/test_kernel_side.py` holds the code to on the host
  (`tests/fuzz/test_fuzz_shadow.py`: random operations, with frees
  and readers of other CPUs in the middle of a step): the old
  table is the one a free reads until its last chain is moved, a
  moved chain's head is `LIVEPATCH_SHADOW_MOVED` from one store on
  and never empty, and a new variable goes into the old chain while
  that is not moved. A table that is done with is freed only by a
  call that may sleep, after `cpus_fence_seq_cst()` and
  `quiesce_all_critical()` (`livepatch_shadow_reap()`): never free
  one where a free may still have its pointer. A destructor is code
  of a module: `unfollow`, a second `follow`, `free_all` and the
  unload of that module (`livepatch_shadow_unload()`, for a replaced
  set, whose hooks do not run) wait for the calls under way
  (`running`). The template's `pre_patch` follows its id; `follow.vm`
  runs it. An object inside other memory (a member, an item of a
  per-CPU zone) is named with that memory by
  `livepatch_shadow_within()`: its variable gets a link, a record
  with `islink` in the chain of the base, and the two leave the table
  together (`livepatch_shadow_take()`); a walk that takes one steps
  over its partner (`livepatch_shadow_after()`), and `find()` never
  returns a link.
- A changed function's SDT probe sites are records of
  `set_sdt_tracepoint_set` (32 bytes, the site's address at offset 8)
  that move with its code. `diff.diff_tracepoints()` compares that set
  function by function, and `extract` carries the records of the
  functions the patch defines (`carry_sites()`) when the probe is a
  global symbol of the kernel, or of the module the patch changes when
  that has a site of it; for another probe `build` warns that
  it is silent in the new code. sdt reads the set of every file at
  its load and trusts it. It does not write the sites of a probe that
  is enabled already: `livepatch_sites()` does at the end of every
  stop, only in the code of a patch, and only where the one
  instruction the compiler made still is
  (`livepatch_md_tracepoint_made()`; a test compares those bytes with
  what the assembler makes of sys/sdt.h's `nopw`). The records of a
  module's own probes are in `set_livepatch_sites`, never in sdt's
  set: sdt refuses the unload of a module whose probe has a site in
  another file. Each follows a site of its probe in the module's code
  (`livepatch_modsites()`, `modsite_own`): `text_claimed_write()` calls
  `text_write_seen` first, claimed or not, and `livepatch_write_seen()`
  makes the same write in the patch, from sdt's rendezvous, so
  `livepatch_files` and the arrays of these sites are changed only
  between `spinlock_enter()` and `spinlock_exit()`. A write outside a
  rendezvous is not followed: on arm64 kinst puts back a branch or a
  nop that is as long as sdt's (`kern.patch.probe_follows`;
  `test_sites_of_a_module_s_probes` runs those functions on the host).
  `fuzz.vm` damages these records without sdt in the kernel, and never
  the probe a record of sdt's set names.
- Static data (docs/DESIGN.md 4.14): a changed constant that only
  functions of its file read comes with the patch, and those functions
  with it (`data.own_constant()`); anything else has to be named by the
  user (`build --change-data NAME`, never guessed: whether the kernel
  writes to it, no object file says) and is a record that the kernel
  writes in place (`livepatch_data`, `struct livepatch_md_data`,
  `LAYOUT["data"]` of `kpb/module.py`: three places to change together;
  `kernel/` only, told by the name of `livepatch_read_data()`, which is
  why that function is `__noinline`). The kernel writes the new values
  only over the old ones, and the old only over the new
  (`livepatch_data_blocked()`, `livepatch_data_off()`), with every CPU
  stopped: in the stop of a switch, or, thread by thread, in one of its
  own after the last thread has moved and before the first goes back
  (`livepatch_data_switch()`). In a `struct vop_vector` a null pointer
  stands for what `vfs_vector_op_register()` makes of it
  (`livepatch_vop_taken()`: a copy of the rule of
  `sys/tools/vnode_if.awk`, look at it when that changes; the tool says
  with `LIVEPATCH_DATA_BYPASS` that the table has a `vop_bypass` of its
  own, which a registered one does not show), and the
  tables that take an operation from the changed one have records of
  their own behind its record (`data.heirs()`). A table of the methods of
  a driver (`struct kobj_method[]`) is written in place only when the
  methods stay the same, in the same order: kobj(9) reads an entry in two
  steps without a lock. Else the patch brings the table
  (`data.other_methods()`) and the record turns the `methods` pointer of
  each class that has it (`LIVEPATCH_DATA_KOBJ`); a class that inherits
  has a record whose two values are one symbol, which writes nothing
  (`livepatch_kobj_heir()`). Either has the class forget what it keeps
  (`livepatch_kobj_forget()`, by whose name the tool tells a kernel that
  can do this), and `livepatch_kobj_settle()` does it once more when no
  thread is in `kobj_lookup_method()`. The end of the patch's table is
  looked for when the relocations have been applied
  (`livepatch_kobj_table()`, from `livepatch_pointers_ok()`), never at
  the bind: every entry looks like the end there, and the unload then let
  a patch go whose entry a thread still had (`methods.vm`). The data can
  have led a thread into the patch which is in none of its code, so `kldunload`
  looks for those addresses in every stack and saved register
  (`livepatch_left()`, only when a value led there: `f->given`); a word
  left over counts there. A swap that is refused, or only tried
  (`rv->dry`), leaves the replaced set with its places
  (`tests/fuzz/test_fuzz_data.py` runs these functions on the host
  against a model). A set may have data and no function; it is
  switched with all threads at once. `data.vm`, `methods.vm`,
  `tests/test_data.py`.
- New variables of `DPCPU_DEFINE()` and `VNET_DEFINE()` (docs/DESIGN.md
  section 2) are in `set_pcpu` and `set_vnet` of the patch, one by one
  (`Extractor.define_variable()`: never the file's whole section, which
  holds the kernel's own too); `diff.COPIED_SETS` names the two sets. The
  kernel's module linkers do the rest, `kernel/` nothing. They copy the
  first values before they relocate them (no pointer in one), and have
  room for 2048 bytes for each CPU of all modules (`check_variables()`).
  On arm64 they correct pointers only, so `adrp` and `add` of the new
  code become a load of the variable's own address (`self.copies`), also
  when another file of the patch defines it (`extract.added_globals()`).
  `vars.vm`, `tests/test_data.py`.
- Names that the linker of modules resolves for each file on its own
  (`Extractor.own_name()`): `__this_linker_file` (`THIS_MODULE`) and the
  ends of a module's linker sets are relocs with the module as their
  object, those of a set of the kernel with the kernel, never undefined
  symbols of the patch, which may have such a set (docs/DESIGN.md 4.8). The
  tool knows by the function `livepatch_sym_file()` whether `kernel/` can
  give the first. `own.vm`.
- A patch that gives a structure another layout is refused, by the debug
  information of the original and of the patched objects
  (`layout.check()`, called when it is known which objects something is
  taken of; docs/DESIGN.md 2): the size, each member's place, size and
  type (`layout.same_type()`: what one has written the other reads), a new
  member where none was. The structures inside which a changed one lies
  are named with it, not by themselves. `--layout-ok NAME` is the user's
  word that no object of the other layout gets to the code: never guess
  it, and never warn instead of refusing. `CompileCmd.variant()` adds
  `-g` for these objects, not for those compared with the kernel's code.
  Debug information that cannot be read is a warning, not an error.
  `tests/test_layout.py`, `tests/fuzz/test_fuzz_layout.py` (against
  `offsetof` and `sizeof` of both compilers).
- `build --keep-layout NAME` (docs/DESIGN.md 2 and 4.7) builds such a
  patch against the old layout: `members.Keeper` writes the old body of
  the structure back into the patched tree, the new members into
  structures of their own behind it, and each use of a new member as a
  call. It finds the uses by clang's messages ("no member named"), reads of
  the C only the expression before the arrow, and changes no line's
  number (`__LINE__`). A use that only reads is a peek, which makes no
  record (it gives zeros where there is none); all uses are a `ref`,
  which makes one, when the compiler refuses the sources with peeks. `layout.check()` runs after it as
  always, so what the option cannot keep (a member that is gone or has
  another type or place) is refused as before. `NAME` is the user's
  word, like that of `--layout-ok`: the objects that are there begin
  with zeros. In `kernel/` the members are records of the shadow table
  with `member` set, hashed by the 1024-byte place of the object and freed
  by the range of the memory that goes (`LIVEPATCH_ITEM_FREED()`,
  `LIVEPATCH_MEMORY_FREED()`): the allocator that frees must say the
  size, which `apply.sh` therefore asks a tree with hooks for. A member
  is made where nothing may sleep, from spare records; without one, for
  an object on the stack, and when no patch has the member any more, the
  caller gets memory that nobody keeps (`kern.patch.member_lost`): a use
  must never fail.
  `keep.vm`, `tests/test_members.py`,
  `tests/fuzz/test_fuzz_members.py`.
- The address of a changed function is the original's in the patch's
  code and data, its new code is only branched to
  (`extract.takes_address()`, `func_at()`): the kernel keeps such
  addresses after the patch is gone. What names a place inside the
  function (the table of a switch, the records of `carry_sites()`)
  stays with the new code.
- Patches must be compiled with the same compiler as the kernel (checked
  against `.comment`: its version, then the `.comment` of an empty
  object it compiles, `build.compiler_marks()`, string for string, as
  Linux's kpatch-build does); run `build` inside `make buildenv` of the
  same tree. `compiler_argv()` keeps the value of a flag that selects
  the target given as two arguments (`-target x86_64-...`, as the
  kernel's commands have it).
- The tree must be the one the kernel was built from: `build` compiles
  the original source of every object the patch changes with the
  build's own flags and compares it with the code in `kernel.full` or
  the module (`other_functions()`) and with the object of the build
  (`same_code()`, which reads relocations and symbols by what they
  name, because `ctfconvert(1)` writes them anew on a FreeBSD host).
  `--skip-build-check` is for the user, not for a test of ours: a
  check that fails on a real kernel is a bug to find.
- Targets: the `kernel` object on every side; on `kernel/` also a
  module, named by its file (`cc_dctcp.ko`; docs/DESIGN.md 4.8).
  There `sympos` counts the symbols the module defines (`st_shndx`, not
  `st_value`), everything of the module is reached by position
  (`PATCH_RELOC` with the module as object; the module's build makes
  its globals local, and such a symbol is the last local one of its
  name), and the patch lists the module with the number of its function
  symbols and a CRC-32 of the names and sizes of these and of its
  variables and of the module's code and data, the strings of the compiler
  left out (`livepatch_objs`, `struct livepatch_md_obj`;
  `ModuleImage.func_id()` and `livepatch_obj_id()` must agree:
  `tests/fuzz/test_fuzz_modid.py`; `KernelImage.by_data`: an older
  `kernel/` sums up the code alone). The kernel makes it when the module
  is linked: later its code has jumps and probes in it, and its data is in
  use. So `foo.ko` in
  the build directory must be the file that is loaded, byte for byte. The module may come and go while
  the patch is loaded: its records are unbound (`old_addr` 0, every
  loop over functions skips them) until `livepatch_link_finish()` runs
  for the module, before the module's code; then the patch's
  relocations are applied again (`link_elf_obj_livepatch_relocate()`
  in the diff for `link_elf_obj.c`: with `link_elf_obj_livepatch_sum()`
  the two functions the linker has for this code, next to the four hooks) and the functions of enabled
  sets are redirected without a transition. Of a module and a patch of
  different builds the one loaded second is refused. The tool needs
  the module's build directory (`foo.ko`, `foo.ko.full`, the objects)
  and refuses such a patch with `--buildpatch` or another kernel side;
  `build --only kernel` leaves modules out.
- A module built outside the kernel build is named, not found: `build
  --module-dir DIR` (`--module-src`, `--module-make-arg`). The patches
  apply in that directory and the kernel's make is not asked
  (`build.external_modules()`, `discover_external()`); `SYSDIR` is
  the tree's unless an argument gives it. With `--kernel-patch`
  (`--kernel-strip`) the same patch module also takes a diff for the
  kernel's tree: two `SourcePatch`es, each build asked for itself (the
  kernel's about its own files, the module's make about the files of
  both), and `extract.settle_externals()` drops the warning about an
  external that another object of the patch defines (new data too, whose
  file has no changed function: `extract.wanted_data()`).
  `check_same_build()` compiles the affected objects as the build did
  and compares them with the module's (`same_code()`), because the tool
  cannot see the arguments of that build. Without `foo.ko.full`
  `ModuleImage._files_from_objects()` fits the objects next to the
  module to its local symbols; what they cannot tell stays unknown
  and `find()` reports such a symbol as ambiguous: never guess there.
- The cloud host's clang 18 reads `__stack_chk_guard` through the GOT;
  the kernel's module loader refuses that relocation in a stock module
  (not in a patch module: `extract.relax_gotpcrel` for the code of
  the patch, `extract.relax_file` after the module's make for what a
  hooks file brought). `run-cycle.sh`
  rewrites the modules it has built before a patch is made for them
  (`relaxko.py --in-place`).
- STT_FILE scoping applies to local symbols only; globals ignore the file.
- Everything the tool reads comes from outside. A damaged file must end
  in one of the tool's own errors (`ElfError`, `KernelError`,
  `ModuleError`, `DiffError`, `ExtractError`, `BuildError`, `ValueError`),
  which `cli.main` prints as one line; `tests/fuzz/` holds it to that.
  A new reader gets a fuzz target there (`bmeta.MetaError` stays
  inside `build`: it means "ask make instead").
- Compile commands: from the `.meta` files of a kernel built in meta
  mode when the build directory has them (`build.discover_meta()`,
  before the tree is patched), else from `make -n` on the patched tree;
  the objects of the modules built with the kernel in the same two
  ways, and never the kernel one way and the modules the other.
  Both must give the same module (`tests/test_bmeta.py`,
  `ModuleMetaBuildTest` in `tests/test_modules.py`; on a real tree
  `KERNEL_MAKE_ARGS="WITH_META_MODE=yes -DNO_FILEMON"` with a KERNCONF
  of its own, docs/CLOUD-TEST.md). The Linux cross-build has no
  filemon: its records are tested on the meta files a FreeBSD bmake
  wrote for the test trees (`tests/fixtures/filemon`, `regen.sh` there
  writes them again in the VM after a change to those trees or flags).
- Published kernels (docs/PUBLISHING.md): `snapshot` takes what the
  build read from the meta files of a kernel built in meta mode
  (manifest format 1, `"commands": "meta"`), else from the `.depend`
  files of the compiler and the makefiles that `make -V
  .MAKE.MAKEFILES` names (format 2, `"make"`; run it in buildenv with
  `--make`, as `build`); it refuses sources changed after the target
  that read them was made. A build directory with
  `kpb-snapshot.json` in it is one unpacked from a snapshot:
  `snapshot.check()` compares the place, the build-id, the listed
  links (`machine`, `x86`: absolute, into the source tree; not every
  unpacker makes them) and every listed source before the tree is
  touched, and the commands come from the meta files, or for format
  2 from `make -n`, which finds no object and prints every command,
  filtered by the `.depend` files (`build.select_depend()`: a patched
  file that no object reads must be a C source or header, and an
  object without a `.depend` file refuses a patched file it may
  read); never the one way for the kernel and the other for its
  modules. `snapshot --compiler` puts clang, its headers and its
  shared libraries (not the C library's) into `kpb-compiler/`
  (`toolchain.take()`), and starts the copy before it is written:
  `build.check_compiler()` has the word on it, there and in every
  `build`, which also compares the SHA-256 of each of its files first
  (`snapshot.own_compiler()`) and never falls back to the host's for a
  damaged one. The manifest and the index are read from
  outside (`SnapshotError`, `IndexFileError`, both `ValueError`;
  `tests/fuzz/test_fuzz_publish.py`). Neither command uploads
  anything. `index --sign-key` signs the bytes of the list by
  `openssl dgst -sha256 -sign` (INDEX.json.sig) and `--pubkey`
  checks them before they are parsed: `index.read()` reads the file
  once and gives openssl those bytes on its standard input, so what
  is checked is what is read; keep it so. A signature is checked by
  openssl, never parsed here. The list's `"issued"` (seconds, always
  more than that of the list it is written over) is what `--seen`
  and `--max-age` compare (`index.fresh()`), and only with
  `--pubkey`.
- `build` leaves the source tree as it found it, timestamps included,
  however it ends (`tests/test_units.py` checks sources, objects and
  `make -n` after every build), a `SIGTERM` or `SIGHUP` included
  (`build.Stops`: they raise `Stopped`, a `BaseException`, while the
  tree is patched; `build.held()` keeps every signal away from a
  `patch` that runs and from the way back). Not `SIGKILL`: a VM run
  that is stopped in the middle of its builds can leave a test patch
  in the tree, and the kernel is then built from it. The next `build`
  with that patch says "is in the sources ... already"; look at
  `git status` of the tree after stopping a run.

## Next step (see TODO.md)

The first real-kernel run passed on 2026-12-05 (docs/UPSTREAM.md), after
a local fix for the boot panic B10 (now `tools/b10-workaround.sh`, which
`run-cycle.sh` applies to an upstream checkout). In a cloud session, set
up once with **docs/CLOUD-TEST.md** (steps 1-2 and 6), then iterate with
`tools/vmtest/run-cycle.sh` (kernel, patch and VM test in one command).
Open items are in TODO.md. On a FreeBSD host the short version is:

1. Check out FreeBSD src at the base of `gsoc-livepatch`, apply the branch,
   build and install a kernel with the shrink-wrap option above, keep the
   kernel build directory.
2. Build `tools/tools/buildpatch`.
3. Write a small, safe patch (e.g. change a sysctl handler's output),
   build it with `kpatch-build build`, then `kldload`,
   `sysctl kern.patch.<name>.enable=1`, verify, disable, `kldunload`.
4. Record results (what worked, panics, dmesg) in TODO.md and
   docs/UPSTREAM.md. Use a VM: the kernel side is WIP and can panic
   (see docs/ANALYSIS.md, A1-A3, B1-B2).

## Releases

Nobody creates the tag by hand, and a cloud session cannot (tags and
releases are refused there; starting a workflow is not). The workflow
`.github/workflows/release.yml` does it, started by hand on `main`:

1. An ordinary PR prepares the release: the version in
   `kpb/__init__.py` and the headers (see Conventions), the section of
   CHANGELOG.md renamed from `(unreleased)` to its date, optionally
   `docs/releases/X.Y.Z.md` (absolute links only: a release page does
   not resolve relative ones). Merge it when CI is green.
2. Start the workflow on `main` (Actions tab, "Run workflow", or
   `gh api -X POST repos/click0/freebsd-kpatch-build/actions/workflows/release.yml/dispatches
   -f ref=main -f 'inputs[version]=X.Y.Z' -F 'inputs[prerelease]=true'`).
   It runs the tests, checks the version and that the tag is new
   (`tools/release-notes.py`), then creates the tag `vX.Y.Z` on that
   commit and the release.
3. Wait for the run and look at the release.
4. Then point the port at it, in a PR of its own:
   `sh tools/port-distinfo.sh X.Y.Z` (the release file must exist, so
   this cannot be part of step 1), and check it with
   `tools/vmtest/port-check.sh` (and `--arch arm64`) where the VMs are
   set up. The port
   installs `kpb/*.py`, `kernel/` and the documents of `KPB_DOCS` in
   its Makefile: a release that adds a subdirectory to `kpb/` or
   renames one of those documents changes the port too.

Only when the owner asks for a release.

## Commits

Small, focused commits with English messages. Run the test suite before
pushing. Default branch: `main`.
