#!/bin/bash
# port-check.sh — stage the FreeBSD port in a VM with the ports framework (kpatch-build)
#
# Checks port/sysutils/kpatch-build of this repository as far as that
# can be done without a ports host: the distfile against distinfo here,
# then 'make stage' and 'make check-plist' in the FreeBSD VM of
# docs/CLOUD-TEST.md with the framework of a ports tree
# (tests/port/stage.vm), and portlint, 'make package', the package and
# 'make install' there (tests/port/package.vm).  The VM has no network:
# pkg, the port's Python and portlint are fetched here as packages of
# pkg.FreeBSD.org (fetch-packages.py) and go with the transfer disk.
#
#   tools/vmtest/port-check.sh [--arch amd64|arm64] [--no-vm]
#
# --arch arm64: in the arm64 VM of that document.  The two can run at the
# same time.
#
# Environment: WORK (default ~/kpb-work), IMAGE ($WORK/vm.raw; arm64:
# $WORK/arm64/vm.raw), PORTS (a ports tree with at least Mk, Templates,
# Keywords and the port of the default Python, whose version the
# framework reads; default $WORK/ports, fetched as a sparse clone when it
# is not there), DISTDIR (where the release file is, or is fetched to;
# default $WORK/distfiles), PKGS (where the packages are, or are fetched
# to; default $WORK/pkgs; arm64: $WORK/pkgs-arm64), ABI (whose packages;
# default FreeBSD:15:amd64 or FreeBSD:15:aarch64, the VM's).
# Log: $WORK/port-vm.log; arm64: $WORK/port-vm-arm64.log.
# Exit status: that of vm.py, or 4 when a step here fails.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.4.2
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -euo pipefail

KPB=$(cd "$(dirname "$0")/../.." && pwd)
WORK=${WORK:-$HOME/kpb-work}
PORTS=${PORTS:-$WORK/ports}
DISTDIR=${DISTDIR:-$WORK/distfiles}
PORT=$KPB/port/sysutils/kpatch-build
ARCH=amd64
DO_VM=1
while [ $# -gt 0 ]; do
	case $1 in
	--arch) ARCH=${2:-}; shift ;;
	--no-vm) DO_VM=0 ;;
	*) ARCH= ;;
	esac
	[ $# -eq 0 ] || shift
done
# Packages of both have the same file names: a directory for each.
case $ARCH in
amd64)
	IMAGE=${IMAGE:-$WORK/vm.raw}
	PKGS=${PKGS:-$WORK/pkgs}
	ABI=${ABI:-FreeBSD:15:amd64}
	XFER=$WORK/port-xfer
	LOG=$WORK/port-vm.log ;;
arm64)
	IMAGE=${IMAGE:-$WORK/arm64/vm.raw}
	PKGS=${PKGS:-$WORK/pkgs-arm64}
	ABI=${ABI:-FreeBSD:15:aarch64}
	XFER=$WORK/port-xfer-arm64
	LOG=$WORK/port-vm-arm64.log ;;
*)
	echo "usage: $0 [--arch amd64|arm64] [--no-vm]" >&2
	exit 2 ;;
esac

log() { echo "port-check: $(date +%H:%M:%S) $*" >&2; }
fail() { echo "port-check: $*" >&2; exit 4; }

var() { sed -n "s/^$1=[[:space:]]*//p" "$PORT/Makefile"; }
VERSION=$(var DISTVERSION)
DIST="$(var GH_ACCOUNT)-$(var GH_PROJECT)-v${VERSION}_GH0.tar.gz"
URL="https://codeload.github.com/$(var GH_ACCOUNT)/$(var GH_PROJECT)/tar.gz/v$VERSION?dummy=/$DIST"

mkdir -p "$DISTDIR"
if [ ! -f "$DISTDIR/$DIST" ]; then
	log "fetching $DIST"
	curl -fsSL -o "$DISTDIR/$DIST.$$" "$URL" &&
	    mv "$DISTDIR/$DIST.$$" "$DISTDIR/$DIST" ||
	    { rm -f "$DISTDIR/$DIST.$$"; fail "cannot fetch $URL"; }
fi
sum=$(sha256sum "$DISTDIR/$DIST" | cut -d' ' -f1)
size=$(stat -c %s "$DISTDIR/$DIST")
grep -qx "SHA256 ($DIST) = $sum" "$PORT/distinfo" ||
    fail "distinfo: SHA256 of $DIST is $sum"
grep -qx "SIZE ($DIST) = $size" "$PORT/distinfo" ||
    fail "distinfo: SIZE of $DIST is $size"
log "$DIST matches distinfo"

if [ ! -d "$PORTS/Mk" ]; then
	log "fetching the ports framework to $PORTS"
	git clone -q --depth 1 --filter=blob:none --sparse \
	    https://github.com/freebsd/freebsd-ports.git "$PORTS" &&
	    git -C "$PORTS" sparse-checkout set Mk Templates Keywords ||
	    fail "cannot fetch the ports framework"
fi
PY=lang/python$(sed -n 's/^PYTHON_DEFAULT?=[[:space:]]*//p' \
    "$PORTS/Mk/bsd.default-versions.mk" | tr -d .)
[ -f "$PORTS/$PY/Makefile.version" ] ||
    git -C "$PORTS" sparse-checkout add "$PY" 2> /dev/null ||
    fail "no $PY in $PORTS"
log "packages of pkg.FreeBSD.org, in $PKGS"
FILES=$(python3 "$KPB/tools/vmtest/fetch-packages.py" --abi "$ABI" "$PKGS" \
    pkg "${PY#lang/}" portlint) || fail "cannot fetch the packages"

log "preparing transfer disk"
rm -rf "$XFER" "$XFER.img"
mkdir -p "$XFER/pkgs"
# portlint reads MOVED, UIDs and GIDs.
tar -cf "$XFER/ports.tar" -C "$PORTS" Mk Templates Keywords "$PY" \
    MOVED UIDs GIDs
tar -cf "$XFER/port.tar" -C "$KPB/port" sysutils
cp "$DISTDIR/$DIST" "$XFER/"
for p in $FILES; do
	cp "$PKGS/$p" "$XFER/pkgs/"
done
truncate -s 256M "$XFER.img"
mkfs.vfat -n KPBXFER "$XFER.img" > /dev/null
mcopy -s -i "$XFER.img" "$XFER"/* ::/

[ "$DO_VM" = 1 ] || { log "done (--no-vm)"; exit 0; }
[ -f "$IMAGE" ] || fail "no VM image $IMAGE (docs/CLOUD-TEST.md, step 6)"
log "running package.vm in the VM (log: $LOG)"
rc=0
KPB_PORT_VERSION=$VERSION KPB_PYTHON=${PY#lang/} \
    python3 "$KPB/tools/vmtest/vm.py" --arch "$ARCH" --image "$IMAGE" --snapshot \
    --xfer "$XFER.img" --log "$LOG" \
    "$KPB/tests/port/package.vm" || rc=$?
log "vm.py exit status $rc"
exit $rc
