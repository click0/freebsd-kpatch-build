# freebsd-kpatch-build

Build **live patches for the FreeBSD kernel from ordinary source diffs**:
the FreeBSD counterpart of Linux
[`kpatch-build`](https://github.com/dynup/kpatch) / `klp-build`.

> **Idea and kernel subsystem: Federico Angelilli.** The kernel side
> (live-patching subsystem, `buildpatch(8)`, `buildpatch.mk`) is his work from
> [FreeBSD Google Summer of Code 2026](https://wiki.freebsd.org/SummerOfCode2026Projects): Phabricator
> [D59491](https://reviews.freebsd.org/D59491), branch
> [`fedang/freebsd-src@gsoc-livepatch`](https://github.com/fedang/freebsd-src/tree/gsoc-livepatch).
> This repository is an independent companion tool that automates the step
> his subsystem leaves to a human: writing the patch module by hand. It is
> not affiliated with the FreeBSD Project, with the dynup/kpatch project, or
> with the author of the kernel work.

[Українською](README.uk.md) · [Review of the kernel code](docs/ANALYSIS.md) ·
[Roadmap](TODO.md) · [Upstream tracking](docs/UPSTREAM.md)

## Status

**Experimental.** The kernel side is work in progress and not in FreeBSD yet;
read [docs/ANALYSIS.md](docs/ANALYSIS.md) before loading any patch on a
machine you care about. The tool is tested against a synthetic kernel image
and against the real `buildpatch(8)` from the author's branch (see
[Testing](#testing)). On 2026-12-05 one small patch went through the whole
cycle on a real kernel from the author's branch in QEMU: build, load,
enable, disable, unload ([docs/UPSTREAM.md](docs/UPSTREAM.md)); the branch
tip needed a local fix to boot (B10 in docs/ANALYSIS.md). amd64 only,
because the kernel side is amd64 only.

## What it does

```
fix.patch ──► apply to /usr/src ──► make -n in the kernel build dir
                                      │ (which objects rebuild, and how)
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
        generate metadata (PATCH_DECLARE / func_metadata / reloc_metadata)
        and build the .ko with buildpatch.mk + buildpatch(8)
```

The source tree is reverted and file timestamps restored afterwards, so the
next `make buildkernel` does not rebuild anything because of the patch.

Checks before anything is built:

* the kernel image's GNU build-id is embedded in the patch (the kernel
  refuses a patch for another build); `--check-running` also compares it
  with `sysctl kern.build_id`;
* the compiler that compiles the patch must be the one recorded in
  `kernel.full`'s `.comment` (different inlining could leave old code in
  place silently);
* every target function must exist in `kernel.full`, be larger than 5 bytes
  and start with `push %rbp` (what the kernel side accepts);
* symbol positions (`sympos`) are computed with **the kernel's** counting
  rules and passed explicitly. This avoids a mismatch in the upstream
  `buildpatch` that can select the wrong symbol (finding C1 in
  [docs/ANALYSIS.md](docs/ANALYSIS.md));
* changes that a live patch cannot express are refused: modified static data
  or initializers, linker sets (SYSINIT, SYSCTL, MODULE, DPCPU, VNET),
  assembly sources. A changed SYSINIT callback gets a warning.

## Requirements

On the FreeBSD build host:

* the kernel source tree **at the exact commit of the running kernel**, with
  the live-patching branch applied (kernel side, `tools/tools/buildpatch`,
  `share/mk/buildpatch.mk`);
* the kernel build directory of that kernel (`kernel.full` and the object
  files), for example `/usr/obj/usr/src/amd64.amd64/sys/GENERIC`. Keep it
  for every kernel you deploy: a patch is built against it;
* `python3` (3.6 or newer, standard library only), `patch(1)`, `make(1)`.

Recommended for kernels meant to be live-patched (see B3 in the review):

```
# in the kernel configuration file
makeoptions	CONF_CFLAGS="-mllvm -enable-shrink-wrap=false"
```

Without it, clang moves the frame setup of functions with an early-exit
fast path away from the entry point, and the kernel side refuses them.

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
| `--buildpatch` | path to `buildpatch(8)`; otherwise `$PATH`, otherwise built from the tree |
| `--hooks FILE.c` + `--pre-patch/--post-patch/--pre-unpatch/--post-unpatch FUNC` | callbacks run around enabling and disabling |
| `--check-running` | require the running kernel to have the same build-id |
| `--skip-compiler-check` | do not compare compiler versions (not recommended) |
| `--no-module` | stop after writing the module sources (debugging) |
| `--make CMD` | make(1) to run; on Linux e.g. `"bmake -m /usr/src/share/mk"` |

Lower-level subcommands, useful for debugging and on non-FreeBSD hosts:

```sh
kpatch-build diff orig/kern_mib.o:patched/kern_mib.o        # what changed
kpatch-build extract --kernel kernel.full -n fix -o out \
    orig/kern_mib.o:patched/kern_mib.o                       # objects + metadata
kpatch-build kernel-info kernel.full --symbol sysctl_hostname --file kern_mib.c
```

## What cannot be live-patched

* changes to existing static/global data, initializers or structure layouts;
* new or changed `SYSINIT`, `SYSCTL`, `MODULE`, `DPCPU`, `VNET` entries
  (linker sets);
* assembly files; code in kernel modules (`.ko`), since the kernel side
  supports only the kernel itself as a target;
* functions the kernel side refuses (see above), and functions that are
  always on some thread's stack, until the per-task consistency model is
  finished.

A change to an inline function shows up as changes to all its callers, and
they are all patched, which is what you want. Kernels with `WITNESS` or
`INVARIANTS` embed `__LINE__` in many functions; a patch that shifts lines
then touches more functions than it seems.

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
4 minutes.

## Author and license

* Author: Vladyslav V. Prodan
* Contact: github.com/click0
* Idea and kernel live-patching subsystem: **Federico Angelilli**
  ([FreeBSD GSoC 2026 project "Live-patching for the FreeBSD kernel"](https://wiki.freebsd.org/SummerOfCode2026Projects),
  Phabricator [D59491](https://reviews.freebsd.org/D59491))
* Version: 0.1.0
* License: BSD 3-Clause "New" or "Revised" License (see [LICENSE](LICENSE))
* Year: 2026
