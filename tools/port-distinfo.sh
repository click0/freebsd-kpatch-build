#!/bin/sh
# port-distinfo.sh — point the FreeBSD port at a release (kpatch-build)
#
# After a release exists (the tag vX.Y.Z, made by release.yml): sets
# DISTVERSION in port/sysutils/kpatch-build/Makefile, fetches the file
# the port would fetch and writes distinfo for it, as 'make makesum'
# does on a host with the ports tree.
#
#   tools/port-distinfo.sh X.Y.Z [FILE]
#
# FILE: the release file, when it is here already (not fetched then).
# Needs curl or fetch(1), and sha256sum or sha256(1).
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.2.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -eu

PORT=$(cd "$(dirname "$0")/.." && pwd)/port/sysutils/kpatch-build
[ $# -ge 1 ] && [ $# -le 2 ] ||
    { echo "usage: $0 X.Y.Z [FILE]" >&2; exit 2; }
V=$1
echo "$V" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' ||
    { echo "$0: $V: not a version (X.Y.Z)" >&2; exit 2; }

var() { sed -n "s/^$1=[[:space:]]*//p" "$PORT/Makefile"; }
DIST="$(var GH_ACCOUNT)-$(var GH_PROJECT)-v${V}_GH0.tar.gz"
URL="https://codeload.github.com/$(var GH_ACCOUNT)/$(var GH_PROJECT)/tar.gz/v$V?dummy=/$DIST"

TMP=
trap '[ -z "$TMP" ] || rm -f "$TMP"' EXIT
if [ $# -eq 2 ]; then
	FILE=$2
	[ -f "$FILE" ] || { echo "$0: no file $FILE" >&2; exit 1; }
else
	TMP=$(mktemp)
	FILE=$TMP
	if command -v curl > /dev/null; then
		curl -fsSL -o "$FILE" "$URL"
	else
		fetch -q -o "$FILE" "$URL"
	fi || { echo "$0: cannot fetch $URL" >&2; exit 1; }
fi
# A release file is a gzip archive with the tree of that version in it.
tar -tzf "$FILE" 2> /dev/null | head -1 |
    grep -q "^$(var GH_PROJECT)-$V/" ||
    { echo "$0: $FILE is not the archive of v$V" >&2; exit 1; }
if command -v sha256sum > /dev/null; then
	SUM=$(sha256sum "$FILE" | cut -d' ' -f1)
else
	SUM=$(sha256 -q "$FILE")
fi
SIZE=$(wc -c < "$FILE" | tr -d ' ')

sed "s/^DISTVERSION=.*/DISTVERSION=	$V/" "$PORT/Makefile" > "$PORT/Makefile.new"
mv "$PORT/Makefile.new" "$PORT/Makefile"
{
	echo "TIMESTAMP = $(date +%s)"
	echo "SHA256 ($DIST) = $SUM"
	echo "SIZE ($DIST) = $SIZE"
} > "$PORT/distinfo"
echo "port: $V, $DIST, $SIZE bytes"
