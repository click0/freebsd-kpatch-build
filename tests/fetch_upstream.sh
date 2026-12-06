#!/bin/sh
# fetch_upstream.sh — fetch the upstream live-patching interface for tests (kpatch-build)
#
# Downloads only the files the tests need from the author's branch (the
# compatibility test; kern_kpatch.c for tools/b10-workaround.sh), pinned to
# the commit this project was checked against.  Nothing is vendored into
# this repository.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.1.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -eu

REPO="${KPB_UPSTREAM_REPO:-https://github.com/fedang/freebsd-src}"
REF="${KPB_UPSTREAM_REF:-4754573dd97453c99c7649b73c7e53d7566415be}"
DEST="${1:-$(dirname "$0")/.upstream}"
FILES="/tools/tools/buildpatch/ /sys/sys/kpatch.h /sys/sys/elf_common.h
/share/mk/buildpatch.mk /sys/kern/kern_kpatch.c"
KEY=$(printf '%s\n%s' "$REF" "$FILES")

if [ -f "$DEST/.ref" ] && [ "$(cat "$DEST/.ref")" = "$KEY" ]; then
	exit 0
fi
rm -rf "$DEST"
mkdir -p "$DEST"
cd "$DEST"
git init -q repo
cd repo
git remote add origin "$REPO"
git -c protocol.version=2 fetch -q --depth=1 --filter=blob:none origin "$REF"
# shellcheck disable=SC2086
git sparse-checkout set --no-cone $FILES
git checkout -q FETCH_HEAD
cd ..
echo "$KEY" > .ref
echo "upstream files at $REF in $DEST"
