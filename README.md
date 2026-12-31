# freebsd-kpatch-build

Build **live patches for the FreeBSD kernel from ordinary source diffs**:
the FreeBSD counterpart of Linux
[`kpatch-build`](https://github.com/dynup/kpatch) / `klp-build`.

> **Idea and kernel subsystem: Federico Angelilli.** Live patching for the
> FreeBSD kernel (live-patching subsystem, `buildpatch(8)`, `buildpatch.mk`)
> is his work from
> [FreeBSD Google Summer of Code 2026](https://wiki.freebsd.org/SummerOfCode2026Projects): Phabricator
> [D59491](https://reviews.freebsd.org/D59491), branch
> [`fedang/freebsd-src@gsoc-livepatch`](https://github.com/fedang/freebsd-src/tree/gsoc-livepatch).
> This repository is an independent companion project: a tool that writes
> the patch module from a diff, and `kernel/`, an independent kernel side
> for the same module format. It is not affiliated with the FreeBSD
> Project, with the dynup/kpatch project, or with the author of the kernel
> work.

[Українською](README.uk.md) ·
[How it works, in pictures](docs/HOW-IT-WORKS.md) ·
[Design](docs/DESIGN.md) ·
[Review of the kernel code](docs/ANALYSIS.md) · [Roadmap](TODO.md) ·
[Upstream tracking](docs/UPSTREAM.md)

## Status

**Experimental.** Live patching is not in FreeBSD yet; read
[docs/ANALYSIS.md](docs/ANALYSIS.md) and [docs/DESIGN.md](docs/DESIGN.md)
before loading any patch on a machine you care about. amd64; on
`kernel/` also arm64, with less of it (docs/DESIGN.md, 4.13).

Three kernel sides can load the modules this tool writes:

* the author's branch `gsoc-livepatch` (work in progress; its tip needs a
  local fix to boot, B10 in docs/ANALYSIS.md, applied by
  `tools/b10-workaround.sh`). On 2026-12-05 one small
  patch went through the whole cycle on it in QEMU: build, load, enable,
  disable, unload ([docs/UPSTREAM.md](docs/UPSTREAM.md));
* the code under review in D59491 (branch `kpatch-backup`): a `jmp` at
  the entry of functions larger than 5 bytes, written while every CPU
  waits. On 2026-12-06 the same cycle and 70 switches under load passed
  on it in QEMU;
* [`kernel/`](kernel/README.md) of this repository: an overlay for a stock
  source tree (`options LIVEPATCH`), written from the same interface and the
  review's findings: a `jmp` at the entry of any function of 5+ bytes, a
  stop-the-world switch that scans every kernel stack, unloading only when
  no thread can still run the module; cumulative patches that replace the
  enabled ones in one switch, shadow variables for new per-object
  state, DTrace kept out of the entries it has patched, and NMIs and
  machine checks held back while a switch is made
  ([docs/DESIGN.md](docs/DESIGN.md)).

`kernel/` is an **experimental reference implementation**. It exists to
test the tool on a kernel side this project controls and to try out the
design changes the review proposes. It is not meant to replace or compete
with the author's subsystem, which stays the primary target of
`kpatch-build`; the author is free to take or leave any idea from it.

The tool is tested against a synthetic kernel image and against the real
`buildpatch(8)` from the author's branch (see [Testing](#testing)).

## What it does

```
fix.patch ──► which objects do its files go into, and how are they
              compiled?  The meta files of a kernel built in meta mode
              tell; else apply to /usr/src and ask make -n in the
              kernel build dir
                                      │
                                      ▼
        compile each one twice (patched / original) with the same command
        plus -ffunction-sections -fdata-sections
                                      │
                                      ▼
        compare function by function (code + normalized relocations)
                                      │
                                      ▼
        copy changed and new functions into a new object; references to
        unchanged kernel code/data become undefined symbols:
          global  -> resolved by the kld linker
          static  -> PATCH_RELOC record, exact symbol position
                                      │
                                      ▼
        write the kernel's records (kpatch_info: sets, functions, relocs),
        build the .ko with bsd.kmod.mk, mark the static references
        (or, with --buildpatch, buildpatch.mk + buildpatch(8))
```

The source tree is reverted and file timestamps restored afterwards, so the
next `make buildkernel` does not rebuild anything because of the patch.
That holds for a build that is ended from the keyboard or by `SIGTERM`
or `SIGHUP` too (exit code 128 + the signal). `SIGKILL` leaves the patch
in the sources: the next build says so, and what a make built from them
meanwhile has to be built again once the patch is taken out.

A kernel built with `WITH_META_MODE` has a `.meta` file next to every
object: the compile command as bmake ran it and, with filemon(4), every
file the compiler read (without filemon the headers are in the
compiler's `.depend.*` files). `build` takes the objects and their
commands from there when the build directory has them: the exact
commands, no look at any timestamp, and headers handled like sources.
It also refuses a patch to something the build generates other files
from (an interface `.m` file, the linker script), which `make -n` on a
patched tree would pass over. `--commands make` or `meta` picks one way.

Checks before anything is built:

* the kernel image's GNU build-id is embedded in the patch (the kernel
  refuses a patch for another build); `--check-running` also compares it
  with `sysctl kern.build_id`;
* the compiler that compiles the patch must be the one recorded in
  `kernel.full`'s `.comment` (different inlining could leave old code in
  place silently): of the same version, and an empty object it compiles
  must carry the same `.comment` string, as Linux's `kpatch-build`
  checks, so another build of that version (another vendor's) is
  refused too;
* every target function must exist in `kernel.full` and be one the kernel
  side accepts: at least 5 bytes for `kernel/`; larger than 5 bytes for
  the code of D59491 (`kpatch-backup`); larger than 5 bytes and starting
  with `push %rbp` for the author's branch `gsoc-livepatch`
  (`kernel-info --functions` counts the functions each rule accepts);
* symbol positions (`sympos`) are computed with **the kernel's** counting
  rules and passed explicitly. This avoids a mismatch in the upstream
  `buildpatch` that can select the wrong symbol (finding C1 in
  [docs/ANALYSIS.md](docs/ANALYSIS.md));
* a changed constant that only functions of its file read comes along with
  the patch; other static data that is changed has to be named
  (`--change-data`), and the kernel writes the new values when the patch is
  enabled and the old ones when it is disabled (`kernel/` only). A driver
  that gets or loses a method gets the whole new table of the patch;
* a new sysctl goes into the patch, and is there while the patch is
  loaded; so does a new variable of which every CPU or every network
  stack has its own (`DPCPU_DEFINE()`, `VNET_DEFINE()`);
* changes that a live patch cannot express are refused: static data that
  is not named so or gets larger, linker sets (SYSINIT, MODULE, a
  sysctl that changes), assembly sources (a header that they include may
  change, as long as their code stays the same). A changed SYSINIT
  callback gets a warning, and so does a function that has run already for
  what is there: the event handler of a module, the `attach` of a driver.
  The DTrace SDT probe sites of a changed function go into the patch
  with it, so its probes fire in the new code as well; those of a probe
  that another module than the patched one defines stay out, and the
  build says so.

## Requirements

On the FreeBSD build host:

* the kernel source tree **at the exact commit of the running kernel**, with
  a kernel side: `kernel/` of this repository (`kernel/apply.sh /usr/src`,
  then `options LIVEPATCH` in the kernel configuration; for FreeBSD 14, 15
  and `main`) or the author's live-patching branch;
* the kernel build directory of that kernel (`kernel.full` and the object
  files), for example `/usr/obj/usr/src/amd64.amd64/sys/GENERIC`. Keep it
  for every kernel you deploy: a patch is built against it. `build`
  compiles the original sources of what the patch changes as the build
  did and compares them with the kernel: a tree updated since then stops
  it, because the update would go into the patch as well;
* `python3` (3.6 or newer, standard library only), `patch(1)`, `make(1)`.

```
# kernel configuration file, with kernel/ applied to the tree
options 	LIVEPATCH
```

With the author's branch instead, add (see B3 in the review):

```
makeoptions	CONF_CFLAGS="-mllvm -enable-shrink-wrap=false"
```

Without it, clang moves the frame setup of functions with an early-exit
fast path away from the entry point, and that kernel side refuses them.
`kernel/` does not need it.

The tool runs from a checkout (`./kpatch-build`). For a package there
is a FreeBSD port of the last release in
[port/sysutils/kpatch-build](port/sysutils/kpatch-build), not in the
ports tree: copy the directory to `/usr/ports/sysutils/kpatch-build`,
then `make install clean` there. It installs the command `kpatch-build`,
the tool under `share/kpatch-build`, `kernel/` next to it and the
documentation. The port is for amd64 and arm64 (`aarch64`), and has not
been submitted to the ports tree.

## Usage

```sh
# Build the patch inside the build environment of the same tree, so the
# compiler is the one the kernel was built with.
cd /usr/src
make buildenv BUILDENV_SHELL="/opt/freebsd-kpatch-build/kpatch-build build \
    -s /usr/src -d /usr/obj/usr/src/amd64.amd64/sys/GENERIC \
    -n fix_foo -O /root/patches /root/fix-foo.patch"

# Load and enable
kldload /root/patches/fix_foo.ko
sysctl kern.patch.fix_foo.enable=1
sysctl kern.patch.trampolines        # what is redirected where

# Roll back
sysctl kern.patch.fix_foo.enable=0
kldunload fix_foo
```

At boot: the boot loader loads the patch with the kernel, and the start
of the system enables it, before the network comes up and any daemon
runs:

```sh
cp /root/patches/fix_foo.ko /boot/modules/
echo 'fix_foo_load="YES"' >> /boot/loader.conf
echo 'kern.patch.fix_foo.enable=1' >> /etc/sysctl.conf
```

- Until then the old code runs: what the kernel does before it starts
  `init(8)`, such as finding the devices, a patch cannot change.
- A patch is for one build of the kernel. Under a new kernel it is not
  loaded (`livepatch: fix_foo.ko: built for another kernel`), and the
  system starts without it. Take the lines out then, or build the patch
  for the new kernel.
- `sysctl.conf` is not read in single-user mode (`boot -s` at the prompt
  of the loader). So if the system does not come up with the patch, start
  it there and take the lines out: a patch that is loaded and not enabled
  changes nothing.

`build` options:

| Option | Meaning |
|---|---|
| `-s, --srcdir` | kernel source tree (default `/usr/src`) |
| `-d, --objdir` | kernel build directory (default `$KERNBUILDDIR` or `/usr/obj/<srcdir>/<arch>.<arch>/sys/<kernconf>`) |
| `-k, --kernconf` | kernel configuration name for the default objdir (`GENERIC`) |
| `-n, --name` | patch name, becomes `kern.patch.<name>` (default: from the patch file name) |
| `-p, --strip` | `patch -p` level (default 1, fits `git diff`) |
| `-O, --output-dir` | where to put the `.ko` |
| `-w, --workdir` | keep intermediate files here (objects, `report.json`) |
| `-j, --jobs` | parallel compiles |
| `--buildpatch PATH\|auto` | pack the module with `buildpatch(8)` of the author's branch (`auto`: from `$PATH` or built from the tree) instead of writing the records itself |
| `--hooks FILE.c` + `--pre-patch/--post-patch/--pre-unpatch/--post-unpatch FUNC` | callbacks run around enabling and disabling (`hooks-template` writes a file to start from) |
| `--obj-coming MODULE.ko=FUNC`, `--obj-going MODULE.ko=FUNC` | functions of `--hooks` to run when the patch's functions in that module come into effect and when they go out of it: around a switch with the module loaded, and when the module is loaded or unloaded under the enabled patch; can be repeated (`kernel/` only) |
| `--obj-check MODULE.ko=FUNC`, `--obj-cancel MODULE.ko=FUNC` | a function of `--hooks` to run before they come into effect, which can refuse the enable of the patch or the load of the module, and one to undo what it has done when something else refuses; can be repeated (`kernel/` only) |
| `--replace` | a cumulative patch: enabling it disables every other enabled patch in the same switch (`kernel/` only) |
| `--replace-set SET` | a cumulative patch that takes the place of the patch `SET` only and leaves the other enabled ones alone; can be repeated (`kernel/` only) |
| `--state NAME[=VERSION]` | the callbacks of the patch do something to the system beside its functions (a limit they set, for one): its name, and a number that grows when a later patch does it in another way (default 1). A cumulative patch can take the place of this one only when it has the same state in that version or a later one; can be repeated (`kernel/` only) |
| `--per-thread` | a patch that is switched thread by thread: enabling and disabling do not fail while threads are in the functions, each thread moves to the other code when it has left them (`kernel/` only) |
| `--change-data NAME` | the patch changes the first value of this static data (a function in a table of methods, a limit; for a driver that gets or loses a method, the table): the kernel writes the new values when the patch is enabled and the old ones when it is disabled, and refuses to enable it when the data holds something else by then; can be repeated (`kernel/` only) |
| `--layout-ok NAME` | the patch gives the structure `NAME` another layout (a member more, a member elsewhere), and no object of it that is there when the patch is enabled or disabled gets to code that expects the other layout, or that code can do with it (a new member in a hole of memory that was cleared is zero); can be repeated. Only you can know that; without the option `build` refuses the patch |
| `--keep-layout NAME` | the patch adds members to the structure `NAME`: it keeps the layout it has, and the kernel keeps the new members beside its objects. They begin with zeros for an object that is there when the patch is enabled ([docs/DESIGN.md](docs/DESIGN.md#2-pieces)); can be repeated (`kernel/` and clang only) |
| `--only OBJECT` | patch only this object: `kernel`, or a module by its file name (`cc_dctcp.ko`); can be repeated (default: the kernel and every module built with it that the patch changes) |
| `--module-dir DIR` | a module built outside the kernel build (a port, a driver of your own): the directory of its `Makefile`, with the module built there. The patches are then for its sources and apply in `DIR`, not in `SRCDIR`; can be repeated (`kernel/` only) |
| `--module-src DIR` | with several `--module-dir`: the directory the patches apply in |
| `--kernel-patch PATCH` | with `--module-dir`: a patch for `SRCDIR` that belongs to the same fix. The one patch module then changes the kernel (and the modules built with it) and the module of `--module-dir`; can be repeated |
| `--kernel-strip N` | path components to strip from the names in `--kernel-patch` (default: as `-p`) |
| `--module-make-arg ARG` | an argument that module's build gave its make (`VAR=value`); can be repeated. `SYSDIR=SRCDIR/sys` is added when none names `SYSDIR` |
| `--skip-build-check` | do not compare what the original sources compile to now with the kernel (and with the objects of its build or of a module built outside it): the check that the tree is the one the kernel was built from (not recommended) |
| `--check-running` | require the running kernel to have the same build-id |
| `--skip-compiler-check` | do not compare the compiler with the kernel's (not recommended) |
| `--no-module` | stop after writing the module sources (debugging) |
| `--make CMD` | make(1) to run; on Linux e.g. `"bmake -m /usr/src/share/mk"` |
| `--commands auto\|meta\|make` | where the compile commands come from: the `.meta` files of a kernel built in meta mode (its own and those of the modules built with it), or `make -n` on the patched tree (default: the meta files when the build directory has them and they can tell) |

Callbacks and new state. `kpatch-build hooks-template -n fix_foo -o
fix_foo_hooks.c` writes a C file with the four callbacks, each with a
comment on when it runs and what it may do; keep the ones the fix needs
and name them with `--hooks` and `--pre-patch` etc. With `--shadow` the
file also shows a *shadow variable*: data the fix keeps for an existing
kernel object (found by the object's address and an id) instead of a new
structure field, which a live patch cannot add. (When the fix is a diff
that adds a field, `--keep-layout` does the same without a change to it.)
Its `pre_patch`
callback has the kernel free each of them when the memory of its
object is freed, so the fix needs no patched destructor, and the
`post_unpatch` callback frees the rest. Shadow variables need `kernel/`
([kernel/README.md](kernel/README.md#shadow-variables)).

A cumulative patch (`--replace`) is the diff of *all* fixes against the
kernel as it was built. Enabling it takes the place of every patch that
is enabled, without a moment in which a function runs unpatched; the
older modules can then be unloaded. Functions the older patches changed
and the new one does not get their original code back. With
`--replace-set fix_foo` the patch is cumulative for the fixes it names:
it takes the place of `fix_foo` (and of each other set named the same
way) and leaves every other enabled patch as it is, so independent
fixes can be updated one at a time.

The callbacks of a patch that is replaced do not run. When they have done
something to the system that has to be undone one day, name it with
`--state`: the kernel then refuses a cumulative patch that does not know
of it, and the callbacks of one that does ask with
`livepatch_state_prev()` what they have found. `hooks-template --state
NAME` writes such callbacks
([docs/DESIGN.md](docs/DESIGN.md#46-cumulative-sets-atomic-replace)).

A patch for a function that some thread is always in. Enabling a
patch waits for a moment at which no thread is in the functions it
changes, and fails with `EBUSY` when there is none in a few seconds: a
function that threads sleep in (`kern_clock_nanosleep()` while any
`sleep` runs) may never have one, and one that the request itself goes
through (`amd64_syscall()`, `sysctl_root()`) never has. A patch built
with `--per-thread` is switched thread by thread instead: `sysctl kern.patch.fix_foo.enable=1`
returns at once, every thread that is outside the functions runs the
new code from then on, and a thread that is in one finishes it in the
old code and moves when it has left. `kern.patch.transition` shows who
is left; writing the other value to `enable` turns the switch round.
Until it is complete no other patch can be switched. The functions
must start with instructions the kernel can run elsewhere (99 of 100
do; `build` names the ones that do not, `kernel-info --functions`
counts the ones that do). On a
kernel built with `makeoptions
CONF_CFLAGS="-fpatchable-function-entry=5"` every C function starts
with one `nop` that makes room for the jump: all of them can be
switched this way, and the switch starts without reading a stack or
stopping the CPUs: its jumps are written while they run, a breakpoint
first, as Linux does (a disable starts so on any kernel;
`kern.patch.pokes` counts it).
While it waits for a thread, no CPU is stopped: the scans read the
threads that are off the CPUs one by one (`kern.patch.stops` and
`kern.patch.stop_stacks` count what the switches did stop and read).
This needs `kernel/`
([docs/DESIGN.md](docs/DESIGN.md#49-a-switch-thread-by-thread)).

Kernel modules. When the modules were built with the kernel (their
build directories are under `modules/` of the kernel's), `build` also
finds the objects of the modules that the patch changes, and the patch
then changes those functions in the modules. This needs `kernel/`. A
module may be loaded before or after the patch and may come and go
while the patch is loaded: it is patched each time it is loaded, before
its code runs. The new code can use what another module gives the
patched one (`libalias.ko` for `alias_smedia.ko`). Module and patch must
be the same build; of two that do not fit, the one loaded second is
refused. For a file that is compiled into the kernel and into modules,
`--only kernel` (or `--only foo.ko`) picks what the patch is for
([docs/DESIGN.md](docs/DESIGN.md#48-modules-as-targets)).
The four callbacks of a patch run when it is enabled or disabled, not
when a module comes or goes. State that the new code keeps for a module
gets hooks of its own: `--obj-coming foo.ko=FUNC` runs when the patch's
functions in `foo.ko` come into effect (the patch is enabled with the
module loaded, or the module is loaded under the enabled patch, before
any of its code runs), `--obj-going foo.ko=FUNC` when they go (the
patch is disabled, or the module is unloaded). `--obj-check foo.ko=FUNC`
runs before the first of them and can refuse: the patch is not enabled
then, or the module not loaded; `--obj-cancel foo.ko=FUNC` when something
else refuses after it. Each is given the module, a `struct linker_file *`.
`hooks-template --module foo.ko` writes all four to start from.

A module that was built on its own (a port, a driver outside the tree)
is named by the directory of its `Makefile`, where it was built:

```sh
cd /usr/src && make buildenv
kpatch-build build -s /usr/src -d /usr/obj/usr/src/amd64.amd64/sys/GENERIC \
    --module-dir /path/to/driver -n driver_fix driver-fix.patch
```

The patch is then for the module's sources (`a/driver.c`, as `git
diff` in that directory writes it). A fix that also changes the kernel
comes as a second diff, for the kernel's tree, and both go into one
patch module that is switched as a whole:

```sh
kpatch-build build -s /usr/src -d /usr/obj/usr/src/amd64.amd64/sys/GENERIC \
    --module-dir /path/to/driver --kernel-patch kernel-half.patch \
    -n driver_fix driver-half.patch
```

The new code of the module may call a function that the kernel's half
adds: both halves are linked into the same module. The tool asks the module's own
make where its objects are and how they are compiled, with
`SYSDIR=SRCDIR/sys` and what `--module-make-arg` adds (give it what
the module's build was given, `KERNBUILDDIR=...` for one). The kernel
build directory is still needed, for the kernel the module was built
for. Such a module usually has no `foo.ko.full`; the tool then tells
the static symbols of one name apart by the objects next to the
module, and says so when they cannot tell. Before it uses the
commands of that make, it compiles the affected objects once as the
build did and compares them with the module's: a module built with
other arguments or from other sources stops the build
(`--skip-build-check` leaves the comparison out). A date and time of
the build in `.comment` (`__FBSDID()` with `__DATE__` and `__TIME__`)
does not count; in code or data the module and the patch need one
`SOURCE_DATE_EPOCH`.

Published kernels. Whoever builds kernels for other machines keeps of
each build what later patches need, and says which kernel each patch
is for:

```sh
kpatch-build snapshot -o kernel-GENERIC.tar.xz        # after buildkernel
kpatch-build index -o patches.json --update \
    --sign-key patches-key.pem fix_2.ko               # the list, signed
kpatch-build index --select running \
    --pubkey patches-pub.pem patches.json             # on a machine
```

`snapshot` writes an archive of the kernel build directory without the
kernel's objects and debug files, with a list of the sources the build
read: from the meta files of a kernel built in meta mode
(`WITH_META_MODE=yes`, best), else from the compiler's `.depend` files
and the makefiles make reads (then later builds take the commands
from `make -n`). With `--compiler` the archive has the compiler of the
build as well, for a host that has another one by then.
A `build` in the directory unpacked from it gives the same patch
module, and first checks that the directory, the kernel and every
source file are those of the build. `index` writes a list of patch
modules (file, size, SHA-256, the kernel's build-id, sets) and has
openssl(1) sign it, prints the entries for one kernel once the
signature is the publisher's, and compares fetched files with the list
(`--verify DIR`). The steps are in
[docs/PUBLISHING.md](docs/PUBLISHING.md).

Lower-level subcommands, useful for debugging and on non-FreeBSD hosts:

```sh
kpatch-build diff orig/kern_mib.o:patched/kern_mib.o        # what changed
kpatch-build extract --kernel kernel.full -n fix -o out \
    orig/kern_mib.o:patched/kern_mib.o                       # objects + metadata
kpatch-build kernel-info kernel.full --symbol sysctl_hostname --file kern_mib.c
kpatch-build kernel-info kernel.full --functions             # patchable, per side
kpatch-build inspect --kernel kernel.full fix.ko             # records, checked
```

## What cannot be live-patched

* structure layouts: the objects that are there keep the old one. `build`
  compares the structures of both builds and refuses the patch
  ([docs/DESIGN.md](docs/DESIGN.md#2-pieces)). A patch that only adds
  members can be built with `--keep-layout` on `kernel/`; one that gives
  a member another type or meaning cannot. `build` warns when constants of
  an `enum` get other numbers, because the patch puts one before them, and
  when a macro does;
* static or global data that changes its size (a constant that only
  functions of its file read may); on the upstream kernel side no static
  data at all (see below);
* new or changed `SYSINIT` and `MODULE` entries (linker sets), and
  changed `SYSCTL` entries; new ones can;
* the first value of a variable of `DPCPU_DEFINE()` or `VNET_DEFINE()`,
  which every CPU or network stack has copied; a new variable can come
  with the patch, without a pointer in its first value and within the
  room the kernel keeps for modules (2048 bytes for each CPU, eight
  pages for each network stack);
* assembly files;
* code in kernel modules (`.ko`) on the upstream kernel side, which
  supports only the kernel itself as a target (`kernel/` patches
  modules too, whenever they are loaded);
* functions the kernel side refuses (see above), and functions that are
  always on some thread's stack (the scheduler, sleep queues, idle
  loops, and what the request to enable the patch goes through:
  `amd64_syscall()`, `sysctl_root()`): `--per-thread` on `kernel/` gets
  past the ones that every thread leaves now and then, not past a loop
  that a kernel thread never leaves (`build` warns of such a function);
  the two entries of FRED, which an NMI runs before `kernel/` can hold it
  back (`trap_fred_k()`, `trap_fred_u()`;
  [docs/DESIGN.md](docs/DESIGN.md#6-limitations)).

A fix that gives existing data another value (one more function in a
table of operations, a larger limit) has to name the data. In FreeBSD
15.1 the fix that gives fdescfs a `VOP_ACCESS()` method is one of these:

```sh
kpatch-build build --change-data fdesc_vnodeops fix-fdescfs.patch
```

`build` says so when it refuses such a patch without the option. Look at
the fix first: the kernel writes the new first value over the old one,
which is right for data that nothing else writes to
([docs/DESIGN.md](docs/DESIGN.md#414-static-data-that-a-patch-changes)).

When a value depends on more than that, or on the upstream kernel side,
leave the line out of the patch and set the value in a hook. The hook may
stand in the patched source file, where the file's static data is in
reach. For fdescfs that would be

```c
void	fix_coming(void);
void	fix_going(void);

void
fix_coming(void)
{
	fdesc_vnodeops.vop_access = fdesc_access;
}

void
fix_going(void)
{
	fdesc_vnodeops.vop_access = VOP_NULL;	/* as it was */
}
```

at the end of `fdesc_vnops.c`, and is built with `--obj-coming
fdescfs.ko=fix_coming --obj-going fdescfs.ko=fix_going`; for data of the
kernel the hooks are `--post-patch` and `--post-unpatch`. A patch has to
change one function at least. Where a fix only adds some, as this one,
`--keep-line-only` takes the functions whose line numbers have moved. A
structure that grows is for a shadow variable, not for a hook.

A function that gives the kernel its own address (a callout that sets
itself again, a handler) can be patched like any other: where the new
code takes the address of a changed function, it gets that of the
function in the kernel, which stays valid when the patch is disabled and
unloaded. The address of a function that only the patch has is another
matter: when the kernel keeps it, disabling the patch does not take it
back, and unloading the module leaves a pointer to nothing. The report
warns about each function whose address is taken so; have a
`pre_unpatch` hook drain the callout or remove the handler, or leave
the module loaded. The same goes for a variable of the patch that the
kernel links into a list of its own (a callout, a task), and the report
warns about it, too.

DTrace and a live patch can want the same bytes: fbt and kinst put a
breakpoint over an instruction, sdt a jump over a tracepoint. `kernel/`
keeps them apart: it does not patch over a probe, and a probe in the
bytes of its jump is not written while the function is patched, so it
does not fire (`kern.text_claims`, `kern.text_refusals`), and is
written when the patch is disabled (`kern.text_deferred`;
[docs/DESIGN.md](docs/DESIGN.md#410-other-writers-of-kernel-text)).
The upstream kernel side has no such rule yet (finding A3): do not
enable fbt or kinst probes on a function it has patched.

An NMI does not wait for the stopped CPUs. `kernel/` puts off the ones
that come while a switch is made and has each CPU send itself the NMI
again afterwards, so a function that NMI handlers call (profiling with
hwpmc, a watchdog) can be patched like any other
(`kern.patch.nmi_held`, `kern.patch.nmi_resent`). A machine check
that the kernel can go on after is put off in the same way, and its
CPU runs the handler when the switch is over (`kern.patch.mc_held`,
`kern.patch.mc_again`;
[docs/DESIGN.md](docs/DESIGN.md#411-nmis-and-machine-checks-during-a-switch)).

A switch is refused with `EBUSY` while a thread is in the code it
changes, which `kernel/` reads from the kernel stacks. A return address
that a call long over has left on the stack of a sleeping thread used
to count as well, and kept a set out for as long as the thread slept;
`kernel/` now follows the frame pointers and tells such an address from
a live one where it can, also after a call through a pointer and next
to what an interrupt left on the stack (`kern.patch.stale` counts them,
`kern.patch.unwind=0` turns that off;
[docs/DESIGN.md](docs/DESIGN.md#412-return-addresses-left-over-on-a-stack)).

A change to an inline function shows up as changes to all its callers, and
they are all patched, which is what you want. `vn_lock()` passes on
`__LINE__`, and so do the lock and assertion functions of kernels with
`WITNESS` or `INVARIANTS`, so a patch that adds or removes lines changes
the code of such functions below it.
The tool recognizes these functions and leaves them out (`line` in the
report): the patch touches none of their source lines, and their code
differs only in line numbers that go to a call and match the line shift
of the patch. `--keep-line-only` patches them anyway. On a debug kernel
this took `tests/realkernel/nanosleep.patch` from 16 functions to 1.
The numbers clang gives statics of one name (`f.buf.263`) and the tables
of switches count through the file, and a patch that adds a string
renumbers them: the tool pairs them with the original's in order
(`renamed` in the report), and refuses new code that uses a static of a
name the patch adds one more of. What `TUNABLE_INT()` and its like name
after their line is paired by the lines the patch moves.

A changed function that never returns, as the main loop of a kernel
thread, gets a warning: from the moment such a thread runs, the patch can
be neither enabled nor disabled, and with `--per-thread` the switch does
not end. A thread that starts after the patch was enabled runs the new
code, so there may be a moment for it: the threads of kernel TLS start
with its first use, those of a module with the module (enable the patch,
then load the module again).

## Testing

```sh
python3 -m unittest discover -s tests -v
```

Needs `clang` and `ld.lld` (FreeBSD base has both; on Linux install them).
The suite:

* builds a small `kernel.full` with homonymous static symbols in several
  files, a jump table, moved string literals, a function without a frame
  pointer;
* checks detection of changed and new functions and refusal of data and
  linker-set changes;
* runs the full `build` pipeline on a fake source tree (patch, `make -n`,
  compile twice, revert, restore timestamps);
* takes the error paths one by one (`tests/test_units.py`; the suite runs
  99% of the lines of `kpb/`);
* reads compile commands from meta files written by hand, by a real
  bmake in meta mode where one is installed, and by a bmake with
  filemon(4) on FreeBSD (kept in `tests/fixtures/filemon`)
  (`tests/test_bmeta.py`);
* feeds damaged objects, kernel images, modules, diffs and meta files to
  every reader ([tests/fuzz/](tests/fuzz/README.md), seeded:
  `KPB_FUZZ_SEED`, `KPB_FUZZ_N`): each must end in a one-line error;
  the x86 length decoder is compared with llvm-objdump on random bytes;
* compiles C code of `kernel/` on the host, with AddressSanitizer and
  UndefinedBehaviorSanitizer, and runs it on random input (the shadow
  variables' table under random operations, the test for left-over
  return addresses on random stacks), with known mistakes put in to
  show that each is found;
* fetches `buildpatch` from the author's branch (pinned commit, nothing
  vendored), compiles it, post-processes the generated module with it, and
  emulates the kernel's symbol resolution on the result. Needs network access
  and libelf headers (`libelf-dev` on Debian/Ubuntu); skipped otherwise.

CI runs the same suite on every push, and a weekly job reports new upstream
activity (`tools/check-upstream.sh`).

Test on a real kernel without a FreeBSD machine (Ubuntu cloud session,
cross-build + QEMU): [docs/CLOUD-TEST.md](docs/CLOUD-TEST.md), setup script
`tools/cloud-setup.sh`. After the first setup, `tools/vmtest/run-cycle.sh`
rebuilds the kernel and the patch and runs the checks in a VM in about
4 minutes; `--overlay` applies `kernel/` to a stock tree first.
`tests/realkernel/nanosleep.vm` checks that a set cannot be enabled while
a thread sleeps in the old function, and that the patch writes a kernel
static at the right address; `tests/realkernel/stress.vm` switches a set
200 times under load and loads and unloads it 30 times, best on the
`LIVEPATCH-DEBUG` kernel (`WITNESS`, `INVARIANTS`) with `SMP=4`;
`shadow.vm` keeps a counter in a shadow variable of each jail's prison
and frees it from a callback; in `follow.vm` the variable of a jail
goes with the jail, by itself and past a destructor; `replace.vm` lets a cumulative patch take
the place of two enabled ones (and 60 times under load);
`replace-set.vm` has one take the place of the set it names only; in
`state.vm` one takes over what the callbacks of another have done;
`module.vm`
patches functions of a module (`cc_dctcp.ko`) that comes and goes while
the patch is loaded, alone and together with a function of the kernel;
`twomodules.vm` has one patch for two modules, one for a module of
two files with statics of the same name (`tests/realkernel/kpbmod`), and
one for a module that depends on another (`tests/realkernel/kpbuse`);
`busy.vm` keeps a thread asleep in the code a switch would change, old
or new, and checks that enabling, replacing and disabling fail with
`EBUSY` and change nothing; `stale.vm` is the other half: a sleeper
that has left the function, with the return address of its call still
on its stack, no longer keeps a set from being switched;
`objhooks.vm` counts the calls of a
patch's hooks for a module as the module comes and goes and the patch
is switched, and has one refuse each; `data.vm` changes static data of a module and an operation
of the file system the VM runs from (`--change-data`); `methods.vm`
gives drivers of a module and the PCI buses of the kernel other methods;
`vars.vm` adds
per-CPU and per-vnet variables to `ip_input()` and to a module and counts
packets in two jails; `own.vm` has a patch whose code asks for the
module's own linker file and linker sets; `keep.vm` adds members to
structures of a module and of the kernel (`--keep-layout`), whose objects
come and go, and shows one of them in `ps`;
`perthread.vm` switches the same patches thread by thread
(`--per-thread`): over a sleeping thread the switch starts, stays open
until the thread has left, and can be turned round, and nothing is
stopped while it waits; a sleeper in the way is woken on request
(`kern.patch.transition_wake`) and sleeps on in the other code;
`dtrace.vm` runs the guest's `dtrace` with fbt, kinst and sdt probes at
patched functions, the probe first and the patch first: the one that
comes second is refused or kept out, and neither breaks the other; a
probe that was kept out is back when the patch goes, and sdt probes
fire in the new code of a function, also one enabled before the patch,
and also those a module defines, which still comes and goes;
`nmi.vm` has QEMU send the guest hundreds of NMIs a second while sets
are switched, one of them a patch for a function the NMI handler runs:
the NMIs that fall into a switch are put off and come again;
`mce.vm` does the same with machine checks, and patches a function
their handler runs;
`nmi-bodies.vm` patches the first functions of both, `trap()`,
`nmi_handle_intr()` and `mca_intr()`;
`nop.vm`, for the kernel `LIVEPATCH-NOP` with a `nop` at every
function's entry, checks that a switch there reads only a few stacks
with the CPUs stopped, and then runs `perthread.vm`;
`preload.vm` has the boot loader load the patch and `sysctl.conf` enable
it.
`run-cycle.sh --suite` runs all of them in one run of the VM (one boot,
and two more for `preload.vm`); they also
pass on `LIVEPATCH-GENERIC` (`GENERIC` with `options LIVEPATCH`).
`tests/fuzz/fuzz.vm` gives 2700 damaged copies of the test modules
to `kldload` on the debug kernel: none may panic it, stay loaded or leak,
and those that must be refused are.

`tools/vmtest/port-check.sh` checks the port: the release file against
`distinfo`, then `make stage` and `make check-plist` in the same VM with
the framework of the ports tree (`tests/port/stage.vm`), and `portlint`,
`make package`, the package and `make install` there
(`tests/port/package.vm`), with the Python that the port asks for. The
VM has no network: the packages for it are fetched on the host. `--arch
arm64` does the same in the arm64 VM.

## Author and license

* Author: Vladyslav V. Prodan
* Contact: github.com/click0
* Idea and kernel live-patching subsystem: **Federico Angelilli**
  ([FreeBSD GSoC 2026 project "Live-patching for the FreeBSD kernel"](https://wiki.freebsd.org/SummerOfCode2026Projects),
  Phabricator [D59491](https://reviews.freebsd.org/D59491))
* Version: 0.5.0
* License: BSD 3-Clause "New" or "Revised" License (see [LICENSE](LICENSE));
  the kernel side in `kernel/` is BSD 2-Clause ([kernel/LICENSE](kernel/LICENSE)),
  the license FreeBSD asks for in new contributions
* Year: 2026
