#!/bin/sh
# fetch_upstream.sh — fetch the upstream live-patching interface for tests (kpatch-build)
#
# Downloads only the files the compatibility test needs from the author's
# branch, pinned to the commit this project was checked against.  Nothing is
# vendored into this repository.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Phone: +38(099)6053340
# Version: 0.1.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -eu

REPO="${KPB_UPSTREAM_REPO:-https://github.com/fedang/freebsd-src}"
REF="${KPB_UPSTREAM_REF:-4754573dd97453c99c7649b73c7e53d7566415be}"
DEST="${1:-$(dirname "$0")/.upstream}"

if [ -f "$DEST/.ref" ] && [ "$(cat "$DEST/.ref")" = "$REF" ]; then
	exit 0
fi
rm -rf "$DEST"
mkdir -p "$DEST"
cd "$DEST"
git init -q repo
cd repo
git remote add origin "$REPO"
git -c protocol.version=2 fetch -q --depth=1 --filter=blob:none origin "$REF"
git sparse-checkout set --no-cone \
	/tools/tools/buildpatch/ /sys/sys/kpatch.h /sys/sys/elf_common.h \
	/share/mk/buildpatch.mk
git checkout -q FETCH_HEAD
cd ..
echo "$REF" > .ref
echo "upstream files at $REF in $DEST"
