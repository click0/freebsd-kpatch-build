# Real-kernel test in a Claude Code cloud session

A task description for an agent (Claude Code on the web, or any Ubuntu 24.04
x86_64 machine): build a FreeBSD kernel with the live-patching subsystem
of **Federico Angelilli** (branch `gsoc-livepatch`), boot it in QEMU, build a
live patch with `kpatch-build` from a source diff, load it, enable it,
check that it works, disable it, unload it, and record what happened.

Nobody has run this end to end yet. Steps marked **(unverified)** are the
best current plan; if one fails, use the listed fallback, fix the tool if
needed, and write down what you changed. Report to the owner in Ukrainian.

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

`KPATCH` is `GENERIC-NODEBUG` plus `CONF_CFLAGS="-mllvm
-enable-shrink-wrap=false"`. NODEBUG keeps lock macros from embedding
`__LINE__`; disabling shrink-wrapping makes every function start with
`push %rbp`, which the kernel side requires (ANALYSIS.md, B3).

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

**Path A, preferred (unverified):** run inside the build environment of
the same tree, so `CC`, `make` and paths match the kernel build:

```sh
cd $SRC
$MK KERNCONF=KPATCH buildenv BUILDENV_SHELL="$KPB/kpatch-build build \
    -s $SRC -d $KOBJ -n hostname_tag -O $WORK/out -w $WORK/kpb \
    --buildpatch $WORK/bin/buildpatch $KPB/tests/realkernel/hostname.patch"
```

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
collects `bt` from ddb (exit status 3):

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
VM. Only after the main path works, optional stress: a loop of
`sysctl -n kern.hostname` in the background while enabling and disabling
(probes B2/B5; may panic).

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
