#!/bin/sh
# regen.sh — write the filemon(4) fixtures again in a FreeBSD VM (kpatch-build)
#
# The meta files here are what bmake wrote, in meta mode with filemon(4),
# for the two trees of tests/test_bmeta.py (tp.fake_tree() and
# header_tree()) on a FreeBSD host.  Run this after a change to those
# trees or to the compiler flags of the tests
# (RealFilemonBuildTest.test_fixtures_are_current says when).
#
# usage: [IMAGE=~/kpb-work/vm.raw] tests/fixtures/filemon/regen.sh
#
# IMAGE is the FreeBSD BASIC-CI image of docs/CLOUD-TEST.md (step 6): it
# has cc, make and filemon.ko.  Needs clang and ld.lld (the trees are
# built once here), mtools, dosfstools, qemu and python3-pexpect.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.2.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
KPB=$(cd "$HERE/../../.." && pwd)
IMAGE=${IMAGE:-${WORK:-$HOME/kpb-work}/vm.raw}
GUEST=/kpbtree			# GUEST of tests/test_bmeta.py
MODE='.MAKE.MODE=meta curdirOk=yes silent=yes'

[ -f "$IMAGE" ] || { echo "regen.sh: no VM image $IMAGE" >&2; exit 1; }
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT

# The trees, without what the build makes.
python3 - "$KPB" "$T/t" <<'PY'
import os, sys
sys.path.insert(0, os.path.join(sys.argv[1], "tests"))
import test_bmeta, test_pipeline
os.makedirs(sys.argv[2])
_src, objdir, _patch, _old = test_pipeline.fake_tree(sys.argv[2])
for n in os.listdir(objdir):
    if n != "Makefile":
        os.unlink(os.path.join(objdir, n))
test_bmeta.header_tree(sys.argv[2])
PY
tar -cf "$T/tree.tar" -C "$T/t" .

cat > "$T/regen.vm" <<VM
mount -t msdosfs /dev/vtbd1 /mnt
@expect-rc 0
kldload -n filemon
@expect-rc 0
rm -rf $GUEST && mkdir $GUEST && tar -xf /mnt/tree.tar -C $GUEST
@expect-rc 0
sed -i '' 's|$T/t|$GUEST|g' $GUEST/obj/sys/GENERIC/Makefile $GUEST/hdr/obj/Makefile
@expect-rc 0
cd $GUEST/obj/sys/GENERIC && make -r "$MODE" kernel.full
@expect-rc 0
cd $GUEST/hdr/obj && make -r "$MODE" all
@expect-rc 0
grep -c 'filemon acquired' $GUEST/obj/sys/GENERIC/kern_demo.o.meta
@expect-rc 0
cd $GUEST && tar -cf /mnt/metas.tar obj/sys/GENERIC/*.meta hdr/obj/*.meta
@expect-rc 0
uname -r; cc --version | head -1; make -V MAKE_VERSION
cd / && rm -rf $GUEST; umount /mnt
@expect-rc 0
VM

truncate -s 64M "$T/x.img"
mkfs.vfat -n KPBXFER "$T/x.img" > /dev/null
mcopy -i "$T/x.img" "$T/tree.tar" ::/
python3 "$KPB/tools/vmtest/vm.py" --image "$IMAGE" --xfer "$T/x.img" \
    --log "$T/vm.log" "$T/regen.vm"
mkdir "$T/m"
mcopy -i "$T/x.img" ::/metas.tar "$T/m/"
tar -xf "$T/m/metas.tar" -C "$T/m"
rm -f "$HERE"/kernel/*.meta "$HERE"/hdr/*.meta
cp "$T"/m/obj/sys/GENERIC/*.meta "$HERE/kernel/"
cp "$T"/m/hdr/obj/*.meta "$HERE/hdr/"
tr -d '\r' < "$T/vm.log" | grep -A3 'cc --version | head -1; make' | tail -3
echo "regen.sh: meta files written to $HERE; note the versions in README.md"
