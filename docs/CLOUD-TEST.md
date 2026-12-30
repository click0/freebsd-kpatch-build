# Real-kernel test in a Claude Code cloud session

A task description for an agent (Claude Code on the web, or any Ubuntu 24.04
x86_64 machine): build a FreeBSD kernel with the live-patching subsystem
of **Federico Angelilli** (branch `gsoc-livepatch`), boot it in QEMU, build a
live patch with `kpatch-build` from a source diff, load it, enable it,
check that it works, disable it, unload it, and record what happened.

The steps below were run end to end on 2026-12-05 (docs/UPSTREAM.md). If
one fails on a newer tree or image, use the listed fallback, fix the tool
if needed, and write down what you changed. Report to the owner in
Ukrainian.

## Fast loop (after the first setup)

First run on 2026-12-05 passed (docs/UPSTREAM.md). Once steps 1, 2 and 6
are done (tools, sources, VM image), one command repeats steps 3-7:
incremental kernel build, live patch inside `make buildenv`, transfer
disk, VM run with checks:

```sh
WORK=$HOME/kpb-work tools/vmtest/run-cycle.sh            # KPATCH-MINI, hostname.vm
tools/vmtest/run-cycle.sh --suite                        # every script, one run
tools/vmtest/run-cycle.sh -k KPATCH -p my.patch -n my_fix -s my.vm
```

A script names the modules it loads (`@module NAME PATCH`, then any
arguments for `kpatch-build build`, such as `--replace` or `--hooks
FILE.c`) and starts
with `@include boot.vm`, which boots the kernel under test; `vm.py` runs
an included file once per run, so `tests/realkernel/suite.vm` (kernel/)
and `suite-upstream.vm` (upstream branch) run several scripts in one boot,
and `run-cycle.sh` builds every module they declare. `-p` builds one patch
instead.

It also bootstraps the toolchain on the first run (and `buildpatch(8)`
with `--buildpatch`). After a kernel-side change only the changed files
are recompiled (seconds with `KPATCH-MINI`).

The kernel side of this repository (`kernel/`) is tested the same way on a
stock tree; `--overlay` applies it first and the config defaults to
`LIVEPATCH-MINI`. A stock tree can be a separate worktree of the same
checkout with the branch's kernel changes reversed, or a clone of FreeBSD
main (each source path gets its own object directory and toolchain):

```sh
SRC=$WORK/src-lp tools/vmtest/run-cycle.sh --overlay      # hostname.vm
SRC=$WORK/src-lp tools/vmtest/run-cycle.sh --no-kernel \
    -s tests/realkernel/nanosleep.vm
SRC=$WORK/src-lp SMP=4 tools/vmtest/run-cycle.sh --overlay \
    -k LIVEPATCH-DEBUG --suite                           # all, WITNESS, load
SRC=$WORK/src-lp SMP=4 tools/vmtest/run-cycle.sh --overlay \
    -k LIVEPATCH-GENERIC --suite                         # the same on GENERIC
SRC=$WORK/src-lp SMP=4 tools/vmtest/run-cycle.sh --overlay \
    -k LIVEPATCH-DEBUG -s tests/fuzz/fuzz.vm             # damaged modules
```

The `LIVEPATCH-*` configs build three kernel modules with the kernel
(`makeoptions MODULES_OVERRIDE="cc/cc_dctcp cc/cc_htcp kpbmod"`):
`cc_dctcp.ko` is the target of `module.vm` and `preload.vm`, and a copy
of `cc_htcp.ko` under the name `cc_dctcp.ko` stands in for another
build of it. `kpbmod.ko` is the test module of `twomodules.vm` and
`busy.vm` (`tests/realkernel/kpbmod`: two files with the same static
names, and a sysctl that keeps its writer asleep in the module);
it is not part of FreeBSD, and `run-cycle.sh` copies its directory to
`sys/modules/kpbmod` of the tree before the kernel is built. `preload.vm` has the boot loader load the patch (by
`loader.conf`, then by `nextboot -e dctcp_shift_load=YES`), so the suite boots the kernel under test
three times. `run-cycle.sh` leaves `NO_MODULES=yes` out for a config
with such a line and puts the modules on the transfer disk, `boot.vm`
copies them next to the kernel under test. Before that they go through
`tools/vmtest/relaxko.py`: the host's clang 18 (not clang 21) reads
`__stack_chk_guard` through the GOT (`R_X86_64_REX_GOTPCRELX`), which
the kernel's module loader refuses ("unexpected relocation type 42");
the script rewrites those references as direct ones, as the tool does
in a patch module. It does so in the build directory, before the patches
are built: a patch knows its module by the code, too.

`fuzz.vm` gives 300 damaged copies of each test module to `kldload`
(nine modules; the copies of the five that patch a module are tried
twice: with that module loaded before them and after them).
`KPB_FUZZ_N` and `KPB_FUZZ_SEED` in the
environment change the count and the seed (default 1); the copies and
an `index` that says what was changed in each stay in `$WORK/xfer/fuzz/`.
Run it after a change to what `kernel/` reads from a module
(`tests/fuzz/README.md`).

A kernel in meta mode, to check that `kpatch-build` takes the compile
commands from its `.meta` files and from those of the modules built
with it (a config of its own keeps the other build directories as they
are; the cross-build has no filemon(4)):

```sh
sed 's/^ident.*/ident\t\tLIVEPATCH-META/' tests/realkernel/LIVEPATCH-MINI \
    > $WORK/src-lp/sys/amd64/conf/LIVEPATCH-META
SRC=$WORK/src-lp KERNEL_MAKE_ARGS="WITH_META_MODE=yes -DNO_FILEMON" \
    KPB_BUILD_ARGS="--commands meta" \
    tools/vmtest/run-cycle.sh --overlay -k LIVEPATCH-META --suite
```

The code of D59491 (branch `kpatch-backup`) has its own base, so it is
a third tree; the same scripts apply:

```sh
git clone --depth 1 --branch kpatch-backup \
    https://github.com/fedang/freebsd-src $WORK/src-kb
SRC=$WORK/src-kb SMP=4 tools/vmtest/run-cycle.sh --suite
SRC=$WORK/src-kb SMP=4 tools/vmtest/run-cycle.sh -k KPATCH-DEBUG --suite
```

`KPATCH-DEBUG` (`WITNESS`, `INVARIANTS`) is for both upstream trees what
`LIVEPATCH-DEBUG` is for `kernel/`. It builds DTrace and sdt as modules,
for the SDT probes of new code on these sides:

```sh
SRC=$WORK/src SMP=4 tools/vmtest/run-cycle.sh -k KPATCH-DEBUG \
    -s tests/realkernel/sdt-upstream.vm
```

arm64 (`--arch arm64`, `LIVEPATCH-ARM64`) needs a `WORK` of its own,
with an arm64 image in it, and a tree or worktree of its own is best
(`--overlay` changes the tree):

```sh
mkdir -p $WORK/arm64 && cd $WORK/arm64
U=https://download.freebsd.org/snapshots/VM-IMAGES/15.2-STABLE/aarch64/Latest
F=FreeBSD-15.2-STABLE-arm64-aarch64-BASIC-CLOUDINIT-ufs.raw
curl -fLO $U/$F.xz && curl -fLO $U/CHECKSUM.SHA256 && sha256sum $F.xz
grep $F.xz CHECKSUM.SHA256                               # compare
unxz -k $F.xz && cp --sparse=always $F vm.raw
cd $KPB
WORK=$WORK/arm64 SRC=$WORK/src-arm64 MAKEOBJDIRPREFIX=$WORK/obj SMP=4 \
    tools/vmtest/run-cycle.sh --arch arm64 --overlay --suite
```

There is no BASIC-CI image for arm64; the BASIC-CLOUDINIT one has a
serial console and `root` without a password, too. QEMU runs its `virt`
machine from UEFI (`qemu-efi-aarch64`) with a processor that has BTI and
PAC (`-cpu max`). The suite is `suite-arm64.vm`: that of amd64 without
the functions written with instructions of amd64, NMIs, machine checks
and the port's driver. `-k LIVEPATCH-ARM64-DEBUG` runs it with
`INVARIANTS` and `WITNESS`. The first run builds a toolchain for arm64
(some minutes); a run of `hostname.vm` takes about five after that, of
which the kernel is less than two.

FreeBSD 14 (`LIVEPATCH-DEBUG14`: `MINIMAL` of a release or stable branch
has no debug options, so this configuration names them) is a tree, an
image and a `WORK` of their own as well:

```sh
git clone --depth 1 --branch releng/14.5 \
    https://github.com/freebsd/freebsd-src $WORK/src-145
mkdir -p $WORK/r145 && cd $WORK/r145
U=https://download.freebsd.org/releases/CI-IMAGES/14.5-RELEASE/amd64/Latest
F=FreeBSD-14.5-RELEASE-amd64-BASIC-CI-ufs.raw
curl -fLO $U/$F.xz && curl -fLO $U/CHECKSUM.SHA256 && sha256sum $F.xz
grep $F.xz CHECKSUM.SHA256                               # compare
unxz -k $F.xz && cp --sparse=always $F vm.raw
cd $KPB
WORK=$WORK/r145 SRC=$WORK/src-145 MAKEOBJDIRPREFIX=$WORK/obj SMP=4 \
    tools/vmtest/run-cycle.sh --overlay -k LIVEPATCH-DEBUG14 --suite
```

The suite is the one of `main`. DTrace's sdt writes no code there, which
`dtrace.vm` sees by `kern.osreldate`.

`-s tests/realkernel/swapped.vm` is for FreeBSD 14 alone, which may take the
kernel stacks of a sleeping process out of memory: it has the kernel do so
and switches patches of both kinds meanwhile. It is not in the suite because
it sets the machine to be short of memory.

For arm64 (`--arch arm64 -k LIVEPATCH-ARM64-DEBUG14`) the image is that of
`releases/VM-IMAGES/14.5-RELEASE/aarch64/Latest`. A release image runs
`freebsd-update` when it boots for the first time; in QEMU that was not
over after five minutes. Boot the fresh image once by hand with the QEMU
command that `vm.py` prints, press Ctrl-C when the console says `Looking
up update.FreeBSD.org mirrors`, log in, run `sysrc
firstboot_freebsd_update_enable=NO` and shut it down.

FreeBSD 15.2 (`releng/15.2`) takes the same two configurations.
`releases/CI-IMAGES/15.2-RELEASE` has a `BASIC-CI` image for arm64 too,
which does not run `freebsd-update`. To have the kernel compiled as the
release was, give the rig that version of LLVM (21.1.8;
<https://apt.llvm.org> has `clang-21`, `lld-21` and `llvm-21` for the
host's Ubuntu):

```sh
LLVM_BIN=/usr/lib/llvm-21/bin WORK=$WORK/r152 SRC=$WORK/src-152 \
    MAKEOBJDIRPREFIX=$WORK/r152/obj SMP=4 tools/vmtest/run-cycle.sh \
    --overlay -k LIVEPATCH-DEBUG14 --suite
```

Both architectures can use one tree at the same time: the kernel of the
one waits while a patch of the other is in the sources.

The VM image is not reset between runs; scripts that leave files behind
should remove them first (`stress.vm` does).

## 0. Environment (set up once in claude.ai/code → Cloud environments)

| Setting | Value |
|---|---|
| Network access | **Limited**, *Allow package managers* on, Allowed domains: `download.freebsd.org` |
| Environment variables | `BASH_DEFAULT_TIMEOUT_MS=600000`<br>`BASH_MAX_TIMEOUT_MS=3600000` |
| Setup script | `bash tools/cloud-setup.sh` |

GitHub goes through its own proxy, so cloning `fedang/freebsd-src` works at
any access level. The VM is Ubuntu 24.04 x86_64, so FreeBSD is
cross-built on Linux with `tools/build/make.py`, exactly as FreeBSD's own CI
does (`.github/workflows/cross-bootstrap-tools.yml` in freebsd-src).

Long steps (clone, kernel-toolchain, buildkernel, booting under TCG) must run
in the background with output to a log file; poll the log instead of
waiting on one command.

## Success criteria

1. `sysctl -n kern.hostname` in the VM prints `kpatched-<name>` after
   `sysctl kern.patch.hostname_tag.enable=1`;
2. it prints the original name again after `...enable=0`;
3. `kldunload` succeeds and the VM keeps running;
4. results, logs and any panics are written down (step 8).

## 1. Preflight

```sh
bash tools/cloud-setup.sh          # if the environment did not run it
nproc; df -h / ; ls -l /dev/kvm    # KVM is probably absent: TCG then
python3 -m unittest discover -s tests -v
```

Variables used below:

```sh
export WORK=$HOME/kpb-work
export SRC=$WORK/src
export MAKEOBJDIRPREFIX=$WORK/obj
export KPB=$PWD                     # this repository
mkdir -p $WORK $MAKEOBJDIRPREFIX
```

## 2. Sources

```sh
git clone --depth 1 -b gsoc-livepatch https://github.com/fedang/freebsd-src $SRC
git -C $SRC rev-parse HEAD          # record this SHA
cp $KPB/tests/realkernel/KPATCH $SRC/sys/amd64/conf/KPATCH
```

At `4754573` the kernel panics at boot (ANALYSIS.md, B10): `kpatch_init()`
calls `kthread_add()` from a SYSINIT at `SI_SUB_KLD`, before `proc0`
exists. `tools/vmtest/run-cycle.sh` applies `tools/b10-workaround.sh` to
the checkout before it builds: the script moves that call into a SYSINIT
of its own at `SI_SUB_KTHREAD_INIT` (by hand:
`$KPB/tools/b10-workaround.sh apply $SRC`), and leaves the file alone once
the branch no longer has the problem. The change stays in the local
checkout; do not commit or push it anywhere.

`KPATCH` is `GENERIC-NODEBUG` plus `CONF_CFLAGS="-mllvm
-enable-shrink-wrap=false"`. NODEBUG keeps lock macros from embedding
`__LINE__`; disabling shrink-wrapping makes every function start with
`push %rbp`, which the branch's kernel side requires (ANALYSIS.md, B3;
without the flag 7.5% of the functions of `GENERIC-NODEBUG` do not).

For fast iterations use `KPATCH-MINI` instead (copy it the same way and
pass `KERNCONF=KPATCH-MINI` below): `MINIMAL-NODEBUG` with the same
compiler flag, `FFS` and `MSDOSFS` built in (there are no modules) and no
CTF pass. It compiles far fewer files than `GENERIC` and probes fewer
devices at boot. `FIRECRACKER` is not an alternative here: it needs KVM,
enables `INVARIANTS`/`WITNESS` (`__LINE__` in lock macros) and boots
without `loader(8)`, which loads the full symbol table that static targets
such as `sysctl_hostname` need.

## 3. Cross-build the kernel

Same commands as FreeBSD CI, with our config:

```sh
cd $SRC
MK="./tools/build/make.py --cross-bindir=/usr/lib/llvm-18/bin TARGET=amd64 TARGET_ARCH=amd64"
# Without full paths for all of these, the cross-tools stage builds LLVM's
# binutils and libllvm from source with the host g++ (an hour on 4 CPUs).
L=/usr/lib/llvm-18/bin
export XAR=$L/llvm-ar XNM=$L/llvm-nm XOBJCOPY=$L/llvm-objcopy XSIZE=$L/llvm-size \
    XSTRINGS=$L/llvm-strings XSTRIPBIN=$L/llvm-strip
$MK -n                                                        # bootstraps bmake
$MK kernel-toolchain -s -j$(nproc) -DWITH_DISK_IMAGE_TOOLS_BOOTSTRAP > $WORK/toolchain.log 2>&1
$MK KERNCONF=KPATCH NO_MODULES=yes buildkernel -s -j$(nproc) > $WORK/kernel.log 2>&1
```

Expected result: `$MAKEOBJDIRPREFIX$SRC/amd64.amd64/sys/KPATCH/kernel.full`
(or `kernel`); call that directory `$KOBJ`. Check it:

```sh
$KPB/kpatch-build kernel-info $KOBJ/kernel.full
$KPB/kpatch-build kernel-info $KOBJ/kernel.full --symbol sysctl_hostname --file kern_mib.c
# expect: one match, "selected: sympos 0" with no problems listed
```

## 4. buildpatch(8) on Linux

The same way the test suite builds it (elftoolchain API shim for elfutils):

```sh
mkdir -p $WORK/shim/sys $WORK/bin
cp $SRC/sys/sys/kpatch.h $SRC/sys/sys/elf_common.h $WORK/shim/sys/
cc -O1 -w -include stdint.h -I $WORK/shim \
   $SRC/tools/tools/buildpatch/buildpatch.c $KPB/tests/stubs/libelf_compat.c \
   -o $WORK/bin/buildpatch -lelf
```

## 5. Build the live patch

The patch `tests/realkernel/hostname.patch` changes only `sysctl_hostname()`
in `sys/kern/kern_mib.c`: on read, `kern.hostname` gets a `kpatched-`
prefix.

**Path A, preferred (verified 2026-12-05):** run inside the build
environment of the same tree, so `CC`, `make` and paths match the kernel
build. Inside `buildenv` only the build's own tools are on `PATH` (no
`python3`) and `MAKEOBJDIRPREFIX` is not passed on, so run a small script
as `BUILDENV_SHELL` (`tools/vmtest/run-cycle.sh` writes this one):

```sh
cat > $WORK/bin/kpb-in-env.sh <<EOF
#!/bin/sh
PATH=\$PATH:/usr/local/bin:/usr/bin:/bin
exec python3 $KPB/kpatch-build build \\
    --make '$MAKEOBJDIRPREFIX/bmake-install/bin/bmake -m $SRC/share/mk' \\
    -s $SRC -d $KOBJ -n hostname_tag -O $WORK/out -w $WORK/kpb \\
    --buildpatch $WORK/bin/buildpatch $KPB/tests/realkernel/hostname.patch
EOF
chmod +x $WORK/bin/kpb-in-env.sh
cd $SRC && $MK KERNCONF=KPATCH buildenv BUILDENV_SHELL=$WORK/bin/kpb-in-env.sh
```

In a Claude Code cloud session `rm` on `PATH` is a wrapper that hands
over to the next `rm` on `PATH`; the build links it into its legacy
`bin` directory, where no other `rm` follows, and linking `kernel.full`
fails with `rm: command not found`. Give it one after it on the build's
`PATH`: `ln -s /usr/bin/rm $MAKEOBJDIRPREFIX$SRC/amd64.amd64/tmp/legacy/usr/libexec/rm`
(`run-cycle.sh` does this).

**Path B, fallback:** if `buildenv` does not work through `make.py`, set
the environment by hand and stop before the module step:

```sh
$KPB/kpatch-build build --make "bmake -m $SRC/share/mk" --no-module \
    -s $SRC -d $KOBJ -n hostname_tag -w $WORK/kpb \
    $KPB/tests/realkernel/hostname.patch
```

`make -n` must print `cc -c ... kern_mib.c` lines; pass `CC=...` and
other variables the way `$KOBJ/Makefile` expects if it does not. Then
link the module without `bsd.kmod.mk`:

1. Take the compile command of `kern_mib.o` from the `make -n` output (or
   `$WORK/kpb/report.json` and the log). Add `-DKLD_MODULE -I
   $SRC/tools/tools/buildpatch`, compile `$WORK/kpb/kmod/kpb_meta.c` into
   `kpb_meta.o`.
2. `ld.lld -m elf_x86_64_fbsd -r -d --build-id=sha1 -T
   $SRC/sys/conf/ldscript.kmod.amd64 -o raw.ko kpb_tu0.o kpb_meta.o`
3. `$WORK/bin/buildpatch raw.ko $WORK/out/hostname_tag.ko $KOBJ/kernel.full`

If path B is needed, turn it into a proper option (`kpatch-build build
--link direct`) with a test, in the same pull request.

Before going on, check the report: exactly one changed function,
`sysctl_hostname`; `snprintf`/`strlcpy` as external references; no errors.

## 6. FreeBSD VM

Use the CI image: serial console, `root` without password
(`release/tools/basic-ci.conf`).

```sh
cd $WORK
V=15.2-STABLE      # see https://download.freebsd.org/snapshots/CI-IMAGES/
U=https://download.freebsd.org/snapshots/CI-IMAGES/$V/amd64/Latest
curl -fLO $U/FreeBSD-$V-amd64-BASIC-CI-ufs.raw.xz
curl -fLO $U/CHECKSUM.SHA256 && grep BASIC-CI CHECKSUM.SHA256   # compare
sha256sum FreeBSD-$V-amd64-BASIC-CI-ufs.raw.xz
unxz FreeBSD-$V-amd64-BASIC-CI-ufs.raw.xz
cp --sparse=always FreeBSD-$V-amd64-BASIC-CI-ufs.raw vm.raw   # keep a pristine copy
```

On 2026-12-05 the mirror had CI images for 14.5-STABLE and 15.2-STABLE
only, no 16.0-CURRENT. The branch's kernel (16.0-CURRENT, base 2026-10-06)
with 15.2 userland is the supported direction (newer kernel, older
userland, `COMPAT_FREEBSD15`); note the image date in the results.

Transfer disk with the kernel and the patch, FAT via mtools (no root
needed):

```sh
mkdir -p xfer && cp $KOBJ/kernel xfer/kernel && cp $WORK/out/hostname_tag.ko xfer/
truncate -s 256M xfer.img && mkfs.vfat xfer.img && mcopy -i xfer.img xfer/* ::/
```

(`makefs -t ffs` from the bootstrapped tools in `$MAKEOBJDIRPREFIX` also
works and gives UFS: `find $MAKEOBJDIRPREFIX -name makefs -type f`.)

Boot (TCG without KVM; QEMU 8.2 has no FRED, which avoids ANALYSIS.md B1):

```sh
qemu-system-x86_64 -m 2048 -smp 2 -cpu qemu64 -nographic \
  -drive file=vm.raw,format=raw,if=virtio \
  -drive file=xfer.img,format=raw,if=virtio \
  -netdev user,id=n0 -device virtio-net-pci,netdev=n0
# with /dev/kvm: add -enable-kvm and use -cpu host (QEMU 8.2 does not
# expose FRED; with a newer QEMU on FRED hardware add ",-fred")
```

`tools/vmtest/vm.py` does this over the serial console: it starts QEMU,
logs in as `root`, runs a script of commands with `@expect REGEX`,
`@expect-rc N` and `@reboot` checks, logs the console, and on a panic
collects `bt` from ddb (exit status 3). An `@reboot` boots the guest
again in a new QEMU (`-no-reboot`): QEMU keeps the code it translated
across a reset of the guest, and boots hung when a kernel stack lay on
a page with code of the boot before (docs/UPSTREAM.md, 2026-12-20).
By hand, power the guest off and start QEMU again in the same way:

```sh
python3 $KPB/tools/vmtest/vm.py --image vm.raw --xfer xfer.img \
    --log $WORK/vm.log commands.vm
```

Measured on 2026-12-05 (4 vCPU cloud VM, TCG, `-smp 2`): the stock
15.2-STABLE `GENERIC` image reaches `login:` in about 80 seconds.

## 7. In the VM

```sh
mount -t msdosfs /dev/vtbd1 /mnt          # vtbd1s1 if partitioned
mkdir -p /boot/kernel.kpatch && cp /mnt/kernel /boot/kernel.kpatch/
nextboot -k kernel.kpatch && reboot
# after reboot, log in again
uname -a; sysctl kern.build_id            # must equal the build-id of kernel.full
sysctl kern.patch                         # node exists
mount -t msdosfs /dev/vtbd1 /mnt
sysctl -n kern.hostname                   # baseline
kldload /mnt/hostname_tag.ko && dmesg | tail
sysctl kern.patch
sysctl kern.patch.hostname_tag.enable=1
sysctl kern.patch.trampolines
sysctl -n kern.hostname                   # expect kpatched-<baseline>
sysctl kern.patch.hostname_tag.enable=0
sysctl -n kern.hostname                   # expect <baseline>
kldunload hostname_tag
dmesg | tail -30
```

A panic is a result, not a blocker: at the `db>` prompt run `bt`, save the
console output, note which finding of ANALYSIS.md it matches, and stop the
VM. Only after the main path works, optional stress:
`tests/realkernel/stress.vm` reads `kern.hostname` in a loop while
enabling and disabling, then loads and unloads the module 30 times
(probes B2/B5 on the upstream branch; may panic there).

## 8. Record the results

On a branch `realkernel-test-<YYYY-MM-DD>`, with a pull request:

- `docs/UPSTREAM.md`: dated log entry with the src SHA, kernel config,
  compiler, image date, what worked, the relevant parts of `vm.log`;
- `docs/ANALYSIS.md`: findings confirmed or refuted by the test, with
  evidence;
- `TODO.md`: tick "Run on a real FreeBSD amd64 kernel" or describe what is
  left;
- `CHANGELOG.md`, and any tool changes (with tests).

Do not post anything to Phabricator, mailing lists or the author's
repository. If a step keeps failing after two or three different attempts,
stop, commit the logs and notes, and report what blocks it.
