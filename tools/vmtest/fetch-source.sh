#!/bin/sh
# fetch-source.sh — the sources of a test module kept elsewhere (kpatch-build)
#
# Usage: fetch-source.sh DIR DEST
#
# DIR/SOURCE names a git repository and a commit (lines REPO=... and
# REF=..., read as text, never run).  The files of that commit are put
# into DEST, once: a DEST that holds them already is left as it is, so
# a build there keeps its timestamps.  run-cycle.sh calls it for the
# '--module-dir' of a @module line whose directory has a SOURCE file:
# the module of a port, whose code is fetched for the test and not kept
# in this repository.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.2.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -eu

[ $# -eq 2 ] || { echo "usage: $0 DIR DEST" >&2; exit 2; }
DIR=$1
DEST=$2
value() {
	sed -n "s/^$1=\\([^[:space:]]*\\)[[:space:]]*\$/\\1/p" "$DIR/SOURCE" |
	    tail -1
}
REPO=$(value REPO)
REF=$(value REF)
case "$REPO" in
https://*) ;;
*) echo "$DIR/SOURCE: REPO is not an https:// address" >&2; exit 1 ;;
esac
case "$REF" in
*[!0-9a-f]*|"") echo "$DIR/SOURCE: REF is not a commit id" >&2; exit 1 ;;
esac
[ ${#REF} -eq 40 ] || { echo "$DIR/SOURCE: REF is not a full commit id" >&2
	exit 1; }

KEY="$REPO $REF"
if [ -f "$DEST/.kpb-source" ] && [ "$(cat "$DEST/.kpb-source")" = "$KEY" ]
then
	exit 0
fi
rm -rf "$DEST"
mkdir -p "$DEST"
T=$(mktemp -d "${TMPDIR:-/tmp}/kpb-source.XXXXXX")
trap 'rm -rf "$T"' EXIT
git -C "$T" init -q
git -C "$T" remote add origin "$REPO"
git -C "$T" -c protocol.version=2 fetch -q --depth=1 origin "$REF"
[ "$(git -C "$T" rev-parse FETCH_HEAD)" = "$REF" ] ||
    { echo "$REPO: fetched another commit than $REF" >&2; exit 1; }
git -C "$T" archive FETCH_HEAD | tar -x -C "$DEST"
echo "$KEY" > "$DEST/.kpb-source"
echo "fetch-source.sh: $REPO at $REF in $DEST" >&2
