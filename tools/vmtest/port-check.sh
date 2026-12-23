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
#   tools/vmtest/port-check.sh [--no-vm]
#
# Environment: WORK (default ~/kpb-work), IMAGE ($WORK/vm.raw), PORTS (a
# ports tree with at least Mk, Templates, Keywords and the port of the
# default Python, whose version the framework reads; default
# $WORK/ports, fetched as a sparse clone when it is not there), DISTDIR
# (where the release file is, or is fetched to; default $WORK/distfiles),
# PKGS (where the packages are, or are fetched to; default $WORK/pkgs),
# ABI (whose packages; default FreeBSD:15:amd64, the VM's).
# Log: $WORK/port-vm.log.  Exit status: that of vm.py, or 4 when a step
# here fails.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.3.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -euo pipefail

KPB=$(cd "$(dirname "$0")/../.." && pwd)
WORK=${WORK:-$HOME/kpb-work}
IMAGE=${IMAGE:-$WORK/vm.raw}
PORTS=${PORTS:-$WORK/ports}
DISTDIR=${DISTDIR:-$WORK/distfiles}
PKGS=${PKGS:-$WORK/pkgs}
ABI=${ABI:-FreeBSD:15:amd64}
PORT=$KPB/port/sysutils/kpatch-build
DO_VM=1
[ "${1:-}" != --no-vm ] || DO_VM=0

log() { echo "port-check: $(date +%H:%M:%S) $*" >&2; }
fail() { echo "port-check: $*" >&2; exit 4; }

var() { sed -n "s/^$1=[[:space:]]*//p" "$PORT/Makefile"; }
VERSION=$(var DISTVERSION)
DIST="$(var GH_ACCOUNT)-$(var GH_PROJECT)-v${VERSION}_GH0.tar.gz"
URL="https://codeload.github.com/$(var GH_ACCOUNT)/$(var GH_PROJECT)/tar.gz/v$VERSION?dummy=/$DIST"

mkdir -p "$DISTDIR"
if [ ! -f "$DISTDIR/$DIST" ]; then
	log "fetching $DIST"
	curl -fsSL -o "$DISTDIR/$DIST" "$URL" || fail "cannot fetch $URL"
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
rm -rf "$WORK/port-xfer" "$WORK/port-xfer.img"
mkdir -p "$WORK/port-xfer/pkgs"
# portlint reads MOVED, UIDs and GIDs.
tar -cf "$WORK/port-xfer/ports.tar" -C "$PORTS" Mk Templates Keywords "$PY" \
    MOVED UIDs GIDs
tar -cf "$WORK/port-xfer/port.tar" -C "$KPB/port" sysutils
cp "$DISTDIR/$DIST" "$WORK/port-xfer/"
for p in $FILES; do
	cp "$PKGS/$p" "$WORK/port-xfer/pkgs/"
done
truncate -s 256M "$WORK/port-xfer.img"
mkfs.vfat -n KPBXFER "$WORK/port-xfer.img" > /dev/null
mcopy -s -i "$WORK/port-xfer.img" "$WORK"/port-xfer/* ::/

[ "$DO_VM" = 1 ] || { log "done (--no-vm)"; exit 0; }
[ -f "$IMAGE" ] || fail "no VM image $IMAGE (docs/CLOUD-TEST.md, step 6)"
log "running package.vm in the VM (log: $WORK/port-vm.log)"
rc=0
KPB_PORT_VERSION=$VERSION KPB_PYTHON=${PY#lang/} \
    python3 "$KPB/tools/vmtest/vm.py" --image "$IMAGE" --snapshot \
    --xfer "$WORK/port-xfer.img" --log "$WORK/port-vm.log" \
    "$KPB/tests/port/package.vm" || rc=$?
log "vm.py exit status $rc"
exit $rc
