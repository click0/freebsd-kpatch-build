#!/bin/bash
# run-cycle.sh — build a kernel and a live patch, test them in a FreeBSD VM (kpatch-build)
#
# One command for the edit-build-test loop of docs/CLOUD-TEST.md on an
# Ubuntu host (cloud session): incremental kernel build with make.py,
# kpatch-build inside 'make buildenv', a FAT transfer disk, and the VM run
# with tools/vmtest/vm.py.  The first run also bootstraps the toolchain and
# builds buildpatch(8).
#
#   tools/vmtest/run-cycle.sh [-k KERNCONF] [-n NAME] [-p PATCH] [-s SCRIPT]
#                             [--arch amd64|arm64] [--suite] [--overlay]
#                             [--buildpatch] [--no-kernel] [--no-vm]
#
# SRC is either a checkout of the upstream live-patching branch or a stock
# tree with the kernel side of this repository (kernel/); --overlay applies
# kernel/apply.sh to SRC first.  --buildpatch packs the module with
# buildpatch(8) of the upstream branch (built for Linux on first use)
# instead of kpatch-build's own writer.  On an upstream checkout it applies
# tools/b10-workaround.sh (boot panic B10) first.  The modules to build
# come from the script's @module lines (tools/vmtest/vm.py; a line can add
# arguments for 'kpatch-build build'), or from -p
# PATCH (named -n NAME, default <patch>_tag).  On FreeBSD 14 a patch of a
# @module line is NAME-14.patch when there is one.  For the script's @fuzz lines
# (tests/fuzz/fuzz.vm) the transfer disk also gets damaged copies of
# those modules (tests/fuzz/fuzzmod.py) in fuzz/NAME, and
# tests/fuzz/fuzz-guest.sh; KPB_FUZZ_N and KPB_FUZZ_SEED override the
# count and the seed of the lines.  A kernel is built without modules,
# unless its configuration names them (makeoptions MODULES_OVERRIDE);
# those go to kmod/ of the transfer disk, with the modules that a script
# has built outside the kernel build (@module ... --module-dir DIR: a
# copy of DIR in $WORK/ext).  When it names kpbmod or kpbuse, the test
# modules of tests/realkernel are copied to sys/modules of SRC first.
# --suite runs every script that applies to the tree in one boot
# (tests/realkernel/suite.vm, or suite-upstream.vm).  Defaults:
# LIVEPATCH-MINI for a tree with kernel/, else KPATCH-MINI;
# tests/realkernel/hostname.vm.
# --arch arm64 cross-builds for arm64 and runs QEMU's 'virt' machine
# (LIVEPATCH-ARM64, tests/realkernel/hostname.vm); give it a WORK of its
# own, whose vm.raw is an arm64 image.
# Environment: WORK (default ~/kpb-work), SRC ($WORK/src), SMP (VM CPUs,
# default 2), MAKEOBJDIRPREFIX
# ($WORK/obj), IMAGE ($WORK/vm.raw, a BASIC-CI image), LLVM_BIN
# (/usr/lib/llvm-18/bin); KERNEL_MAKE_ARGS, more arguments for
# buildkernel (a kernel in meta mode: "WITH_META_MODE=yes -DNO_FILEMON",
# best with a KERNCONF of its own), and KPB_BUILD_ARGS, more arguments
# for 'kpatch-build build' (e.g. "--commands make").
# Logs: $WORK/{toolchain,kernel,patch,vm}.log.
# Exit status: that of vm.py (0 passed, 1 check failed, 2 VM error,
# 3 kernel panic), or 4 when a build step fails.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.4.2
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -euo pipefail

KPB=$(cd "$(dirname "$0")/../.." && pwd)
WORK=${WORK:-$HOME/kpb-work}
SRC=${SRC:-$WORK/src}
export MAKEOBJDIRPREFIX=${MAKEOBJDIRPREFIX:-$WORK/obj}
IMAGE=${IMAGE:-$WORK/vm.raw}
LLVM_BIN=${LLVM_BIN:-/usr/lib/llvm-18/bin}

KERNCONF=
NAME=
PATCH=
SCRIPT=$KPB/tests/realkernel/hostname.vm
GIVEN=
SUITE=0
DO_KERNEL=1
DO_VM=1
USE_BP=0
OVERLAY=0
ARCH=amd64
while [ $# -gt 0 ]; do
	case "$1" in
	-k) KERNCONF=$2; shift 2 ;;
	-n) NAME=$2; shift 2 ;;
	-p) PATCH=$(realpath "$2"); shift 2 ;;
	-s) [ -z "$GIVEN" ] || {
		echo "$0: one -s only: a script takes others in by @include" >&2
		exit 2
	    }
	    GIVEN=1 SCRIPT=$(realpath "$2"); shift 2 ;;
	--arch) ARCH=$2; shift 2 ;;
	--suite) SUITE=1; shift ;;
	--overlay) OVERLAY=1; shift ;;
	--buildpatch) USE_BP=1; shift ;;
	--no-kernel) DO_KERNEL=0; shift ;;
	--no-vm) DO_VM=0; shift ;;
	*) echo "usage: $0 [-k KERNCONF] [-n NAME] [-p PATCH] [-s SCRIPT]" \
	       "[--arch amd64|arm64] [--suite] [--overlay] [--buildpatch]" \
	       "[--no-kernel] [--no-vm]" >&2
	   exit 2 ;;
	esac
done
case $ARCH in
amd64) CPUARCH=amd64 ;;
arm64) CPUARCH=aarch64 ;;
*) echo "$0: --arch amd64 or arm64" >&2; exit 2 ;;
esac

log() { echo "run-cycle: $(date -u +%H:%M:%S) $*" >&2; }
fail() { log "FAILED: $*"; exit 4; }

# Two cycles may share a tree, one for each architecture.  The patches
# that one of them builds are in the sources meanwhile, and the kernel or
# the modules of the other must not be compiled from those: the lock is
# the one that kpatch-build takes.
exec 9< "$SRC" || fail "no tree at $SRC"
flock -n 9 || { log "waiting for another build in $SRC"; flock 9; }

if [ "$OVERLAY" = 1 ]; then
	log "applying kernel/ to $SRC"
	"$KPB/kernel/apply.sh" "$SRC" >&2 || fail "kernel/apply.sh"
fi
if [ -f "$SRC/sys/kern/kern_livepatch.c" ]; then
	case $ARCH in
	amd64) : "${KERNCONF:=LIVEPATCH-MINI}" ;;
	arm64) : "${KERNCONF:=LIVEPATCH-ARM64}" ;;
	esac
	case $SUITE$ARCH in
	1amd64) SCRIPT=$KPB/tests/realkernel/suite.vm ;;
	1arm64) SCRIPT=$KPB/tests/realkernel/suite-arm64.vm ;;
	esac
elif [ -f "$SRC/sys/kern/kern_kpatch.c" ]; then
	: "${KERNCONF:=KPATCH-MINI}"
	[ "$SUITE" = 1 ] && SCRIPT=$KPB/tests/realkernel/suite-upstream.vm
	# The branch tip does not boot without it (docs/ANALYSIS.md, B10).
	"$KPB/tools/b10-workaround.sh" apply "$SRC" || fail "b10-workaround.sh"
else
	fail "$SRC has no live-patching kernel side: use --overlay," \
	    "or a checkout of the upstream branch (docs/CLOUD-TEST.md, step 2)"
fi
mkdir -p "$WORK" "$MAKEOBJDIRPREFIX" "$WORK/bin"

# NAME PATCH per line: -p, or the script's @module lines.
if [ -n "$PATCH" ]; then
	[ -n "$NAME" ] || NAME=$(basename "$PATCH" .patch)_tag
	echo "$NAME $PATCH" > "$WORK/modules.txt"
else
	python3 "$KPB/tools/vmtest/vm.py" --modules "$SCRIPT" \
	    > "$WORK/modules.txt" || fail "vm.py --modules $SCRIPT"
	[ -s "$WORK/modules.txt" ] ||
	    fail "$(basename "$SCRIPT") declares no @module; use -p PATCH"
	# A patch that FreeBSD 14 needs in another form: NAME-14.patch.
	if [ "$(awk '$1 == "#define" && $2 == "__FreeBSD_version" \
	    { print $3 }' "$SRC/sys/sys/param.h")" -lt 1500000 ]; then
		while read -r n p rest; do
			[ ! -f "${p%.patch}-14.patch" ] ||
			    p=${p%.patch}-14.patch
			echo "$n $p${rest:+ $rest}"
		done < "$WORK/modules.txt" > "$WORK/modules14.txt"
		mv "$WORK/modules14.txt" "$WORK/modules.txt"
	fi
fi
# A module built outside the kernel build ('--module-dir DIR' of a
# @module line): the tests build a copy of its directory, in place, as
# a port does in its work directory.  A file that is there already
# keeps its timestamp.  A directory with a SOURCE file is that of a
# port's module, whose files are fetched (tools/vmtest/fetch-source.sh).
EXT=()
while read -r d; do
	c=$WORK/ext/$(basename "$d")
	mkdir -p "$c"
	from=$d
	if [ -f "$d/SOURCE" ]; then
		from=$WORK/fetch/$(basename "$d")
		"$KPB/tools/vmtest/fetch-source.sh" "$d" "$from" ||
		    fail "fetching the source of $d"
	fi
	for f in "$from"/*; do
		cmp -s "$f" "$c/$(basename "$f")" || cp "$f" "$c/" ||
		    fail "copying $f"
	done
	awk -v d="$d" -v c="$c" '{ for (i = 3; i < NF; i++)
		if ($i == "--module-dir" && $(i + 1) == d) $(i + 1) = c
		print }' "$WORK/modules.txt" > "$WORK/modules.txt.new" &&
	    mv "$WORK/modules.txt.new" "$WORK/modules.txt" ||
	    fail "rewriting modules.txt"
	EXT+=("$c")
	# Another build of the module: the same files, with other.mk for
	# the Makefile.  No patch is made for it.
	[ -f "$from/other.mk" ] || continue
	mkdir -p "$c-other"
	for f in "$from"/*; do
		case ${f##*/} in
		Makefile) continue ;;
		other.mk) o=$c-other/Makefile ;;
		*) o=$c-other/${f##*/} ;;
		esac
		cmp -s "$f" "$o" || cp "$f" "$o" || fail "copying $f"
	done
	EXT+=("$c-other")
done < <(awk '{ for (i = 3; i < NF; i++)
	if ($i == "--module-dir") print $(i + 1) }' "$WORK/modules.txt" |
    sort -u)

# With full paths for all binutils, Makefile.inc1 does not build LLVM's
# binutils and libllvm from source in the cross-tools stage.
export XAR=$LLVM_BIN/llvm-ar XNM=$LLVM_BIN/llvm-nm \
    XOBJCOPY=$LLVM_BIN/llvm-objcopy XSIZE=$LLVM_BIN/llvm-size \
    XSTRINGS=$LLVM_BIN/llvm-strings XSTRIPBIN=$LLVM_BIN/llvm-strip
# bmake is built with its tests, two of which send themselves SIGINT: a
# script that is started in the background has it ignored.
MK=(env --default-signal=INT
    "$SRC/tools/build/make.py" "--cross-bindir=$LLVM_BIN"
    TARGET="$ARCH" TARGET_ARCH="$CPUARCH")
mk() { (cd "$SRC" && "${MK[@]}" "$@"); }

LEGACY=$MAKEOBJDIRPREFIX$SRC/$ARCH.$CPUARCH/tmp/legacy
if [ ! -d "$LEGACY/bin" ]; then
	log "bootstrapping bmake and the kernel toolchain"
	mk -n > "$WORK/bmake.log" 2>&1 || fail "bmake bootstrap, see $WORK/bmake.log"
	mk kernel-toolchain -s -j"$(nproc)" -DWITH_DISK_IMAGE_TOOLS_BOOTSTRAP \
	    > "$WORK/toolchain.log" 2>&1 || fail "kernel-toolchain, see $WORK/toolchain.log"
fi
# The build links host tools into $LEGACY/bin.  When 'rm' on the host PATH
# is a wrapper that hands over to the next rm on PATH (Claude Code cloud
# sessions put one first), the build's own PATH has no next rm: give the
# wrapper one, after it on the build's PATH.
if [ -L "$LEGACY/bin/rm" ] && [ ! -e "$LEGACY/usr/libexec/rm" ]; then
	case "$(readlink "$LEGACY/bin/rm")" in
	/bin/rm|/usr/bin/rm) ;;
	*) ln -s /usr/bin/rm "$LEGACY/usr/libexec/rm" ;;
	esac
fi

if [ -f "$KPB/tests/realkernel/$KERNCONF" ]; then
	cp "$KPB/tests/realkernel/$KERNCONF" "$SRC/sys/$ARCH/conf/$KERNCONF"
fi
# The test modules of twomodules.vm, for a configuration that names them.
# A file that is there already keeps its timestamp: a newer source would
# make every later 'make -n' ask for the module's objects.
for m in kpbmod kpbuse; do
	grep -q "^makeoptions[[:space:]]*MODULES_OVERRIDE=.*$m" \
	    "$SRC/sys/$ARCH/conf/$KERNCONF" || continue
	mkdir -p "$SRC/sys/modules/$m"
	for f in "$KPB/tests/realkernel/$m"/*; do
		cmp -s "$f" "$SRC/sys/modules/$m/$(basename "$f")" ||
		    cp "$f" "$SRC/sys/modules/$m/" || fail "copying $f"
	done
done
KOBJ=$MAKEOBJDIRPREFIX$SRC/$ARCH.$CPUARCH/sys/$KERNCONF
# No modules, but for a configuration that names the ones it wants (the
# LIVEPATCH-* ones: a module for tests/realkernel/module.vm).
MODARG=NO_MODULES=yes
if grep -q '^makeoptions[[:space:]]*MODULES_OVERRIDE=' \
    "$SRC/sys/$ARCH/conf/$KERNCONF"; then
	MODARG=
fi
if [ "$DO_KERNEL" = 1 ] || [ ! -f "$KOBJ/kernel.full" ]; then
	log "building kernel $KERNCONF (incremental)"
	# shellcheck disable=SC2086
	mk KERNCONF="$KERNCONF" $MODARG -DNO_KERNELCLEAN \
	    ${KERNEL_MAKE_ARGS:-} buildkernel \
	    -s -j"$(nproc)" > "$WORK/kernel.log" 2>&1 ||
	    fail "buildkernel, see $WORK/kernel.log"
fi
# The kernel does not load the GOT references of the host's clang.  They
# are rewritten where the module was built: a patch names the build of its
# module by the code, too.
if [ -z "$MODARG" ] && [ -d "$KOBJ/modules" ]; then
	find "$KOBJ/modules" -name '*.ko' -exec \
	    python3 "$KPB/tools/vmtest/relaxko.py" --in-place {} + ||
	    fail "relaxko.py"
fi
BUILD_ID=$(python3 -c 'import sys
sys.path.insert(0, sys.argv[1])
from kpb.kernel import KernelImage
print(KernelImage(sys.argv[2]).build_id_hex)' "$KPB" "$KOBJ/kernel.full")
log "kernel $KOBJ/kernel.full, build-id $BUILD_ID"
exec 9<&-			# kpatch-build wants it for the patches

BP=$WORK/bin/buildpatch
BPARG=
if [ "$USE_BP" = 1 ] && [ ! -x "$BP" ]; then
	log "building buildpatch(8) for Linux"
	mkdir -p "$WORK/shim/sys"
	cp "$SRC/sys/sys/kpatch.h" "$SRC/sys/sys/elf_common.h" "$WORK/shim/sys/"
	cc -O1 -w -include stdint.h -I "$WORK/shim" \
	    "$SRC/tools/tools/buildpatch/buildpatch.c" \
	    "$KPB/tests/stubs/libelf_compat.c" -o "$BP" -lelf ||
	    fail "buildpatch build (libelf-dev installed?)"
fi

# Inside buildenv only the build's own tools are on PATH and
# MAKEOBJDIRPREFIX is not passed on: give kpatch-build what it needs.
INNER=$WORK/bin/kpb-in-env.sh
cat > "$INNER" <<EOF
#!/bin/sh
set -eu
PATH=\$PATH:/usr/local/bin:/usr/bin:/bin
export PATH
rm -rf '$WORK/kpb' '$WORK/out'
for d in ${EXT[*]-}; do
	echo "== module \$(basename "\$d")"
	'$MAKEOBJDIRPREFIX/bmake-install/bin/bmake' -m '$SRC/share/mk' \\
	    -C "\$d" SYSDIR='$SRC/sys' > "\$d.log" 2>&1 || {
		cat "\$d.log"
		exit 1
	}
	python3 '$KPB/tools/vmtest/relaxko.py' --in-place "\$d"/*.ko
done
while read -r name patch more; do
	echo "== \$name (\$(basename "\$patch")\${more:+ \$more})"
	python3 '$KPB/kpatch-build' build \\
	    --make '$MAKEOBJDIRPREFIX/bmake-install/bin/bmake -m $SRC/share/mk' \\
	    -s '$SRC' -d '$KOBJ' -n "\$name" -O '$WORK/out' \\
	    -w "$WORK/kpb/\$name" $BPARG ${KPB_BUILD_ARGS:-} \$more "\$patch"
	python3 '$KPB/kpatch-build' inspect --kernel '$KOBJ/kernel.full' \\
	    "$WORK/out/\$name.ko"
done < '$WORK/modules.txt'
EOF
chmod +x "$INNER"
log "building live patches: $(awk '{printf "%s%s", s, $1; s=", "}' \
    "$WORK/modules.txt")"
mk KERNCONF="$KERNCONF" buildenv BUILDENV_SHELL="$INNER" \
    > "$WORK/patch.log" 2>&1 || {
	grep -E '^(kpatch-build|  |    )' "$WORK/patch.log" >&2 || true
	fail "kpatch-build, see $WORK/patch.log"
}
grep -E '^(== |  |    )|^(module|build-id|set|problem):' "$WORK/patch.log" >&2 ||
    true

log "preparing transfer disk"
rm -rf "$WORK/xfer" "$WORK/xfer.img"
mkdir "$WORK/xfer"
cp "$KOBJ/kernel" "$WORK/xfer/kernel"
cp "$WORK"/out/*.ko "$WORK/xfer/"
if [ -z "$MODARG" ] && [ -d "$KOBJ/modules" ]; then
	mkdir "$WORK/xfer/kmod"
	find "$KOBJ/modules" -name '*.ko' -exec cp {} "$WORK/xfer/kmod/" \; ||
	    fail "copying the modules"
fi
for d in ${EXT[@]+"${EXT[@]}"}; do
	mkdir -p "$WORK/xfer/kmod"
	cp "$d"/*.ko "$WORK/xfer/kmod/" || fail "copying the modules of $d"
done
if [ -z "$PATCH" ]; then
	python3 "$KPB/tools/vmtest/vm.py" --fuzz "$SCRIPT" |
	    while read -r name count seed; do
		python3 "$KPB/tests/fuzz/fuzzmod.py" \
		    --count "${KPB_FUZZ_N:-$count}" \
		    --seed "${KPB_FUZZ_SEED:-$seed}" \
		    "$WORK/out/$name.ko" "$WORK/xfer/fuzz/$name" >&2 ||
		    fail "fuzzmod.py $name"
	done
	[ ! -d "$WORK/xfer/fuzz" ] ||
	    cp "$KPB/tests/fuzz/fuzz-guest.sh" "$WORK/xfer/"
fi
# FAT with room for the files (mutants take a cluster or more each).
SIZE=$(du -sm "$WORK/xfer" | awk '{ n = $1 * 2 + 16; print n < 64 ? 64 : n }')
truncate -s "${SIZE}M" "$WORK/xfer.img"
mkfs.vfat -n KPBXFER "$WORK/xfer.img" > /dev/null
mcopy -s -i "$WORK/xfer.img" "$WORK"/xfer/* ::/

[ "$DO_VM" = 1 ] || { log "done (--no-vm)"; exit 0; }
[ -f "$IMAGE" ] || fail "no VM image $IMAGE (docs/CLOUD-TEST.md, step 6)"
log "running $(basename "$SCRIPT") in the VM (log: $WORK/vm.log)"
rc=0
KPB_BUILD_ID=$BUILD_ID python3 "$KPB/tools/vmtest/vm.py" --arch "$ARCH" \
    --image "$IMAGE" --xfer "$WORK/xfer.img" --log "$WORK/vm.log" \
    --smp "${SMP:-2}" \
    "$SCRIPT" || rc=$?
log "vm.py exit status $rc"
exit $rc
