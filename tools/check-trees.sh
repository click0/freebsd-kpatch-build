#!/bin/sh
# check-trees.sh — does kernel/ still apply to FreeBSD's branches? (kpatch-build)
#
# Fetches the files that kernel/apply.sh changes from the head of each
# branch, a few hundred kilobytes, and runs it on them; whether the result
# compiles is not checked.  Prints a Markdown report.
#
#   tools/check-trees.sh               the branches below
#   tools/check-trees.sh BRANCH...     these (a tag or a commit will do)
#
# Exit status: 0 it applies to all of them, 10 not to all, 2 error.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.3.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -u

# main, the stable branches from 14 on, and their releases that are still
# supported (freebsd.org/security/).
BRANCHES="main stable/15 releng/15.2 releng/15.1 stable/14 releng/14.5 releng/14.4"
URL="${KPB_FREEBSD_URL:-https://raw.githubusercontent.com/freebsd/freebsd-src}"
ROOT=$(cd "$(dirname "$0")/.." && pwd)

[ $# -gt 0 ] || set -- $BRANCHES

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# The files the diffs are for, and those apply.sh changes with sed.
{
	sed -n 's|^--- a/||p' "$ROOT"/kernel/patches/*.diff
	sed -n 's|.*="*\$SYS/\([a-zA-Z0-9_/]*\.[a-zA-Z0-9]*\)"*$|sys/\1|p' \
	    "$ROOT/kernel/apply.sh"
	echo sys/conf/files
	echo sys/conf/files.amd64
	echo sys/conf/files.arm64
	echo sys/conf/options
	echo sys/sys/elf_common.h
} | sort -u > "$tmp/files"

rc=0
out=""
for b in "$@"; do
	dir=$tmp/tree
	rm -rf "$dir"
	mkdir "$dir"
	while read -r f; do
		printf 'url = "%s/%s/%s"\noutput = "%s/%s"\n' \
		    "$URL" "$b" "$f" "$dir" "$f"
	done < "$tmp/files" > "$tmp/config"
	# One line for each file: 404 is a file that this branch does not
	# have, which apply.sh knows how to take.
	curl -sSL --max-time 300 --create-dirs -w '%{http_code}\n' \
	    -K "$tmp/config" > "$tmp/codes" 2> "$tmp/err"
	bad=$(grep -cv '^\(200\|404\)$' "$tmp/codes")
	if [ "$bad" -ne 0 ] || ! grep -q '^200$' "$tmp/codes" ||
	    [ "$(grep -c . "$tmp/codes")" -ne "$(grep -c . "$tmp/files")" ]
	then
		echo "error: cannot fetch the files of $b from $URL" >&2
		sort -u "$tmp/err" >&2
		exit 2
	fi
	paste -d ' ' "$tmp/codes" "$tmp/files" | sed -n 's/^404 //p' |
	    while read -r f; do
		rm -f "$dir/$f"
	done
	# These two are made here, so that a branch without them (13 and
	# older on arm64) fails for what it lacks and not for a directory.
	mkdir -p "$dir/sys/amd64/amd64" "$dir/sys/arm64/arm64"
	if msg=$(sh "$ROOT/kernel/apply.sh" "$dir" 2>&1); then
		out="$out
- \`$b\`: applies"
	else
		rc=10
		out="$out
- \`$b\`: $(printf '%s\n' "$msg" | tail -1 | sed "s|$dir|the tree|g")"
	fi
done

if [ "$rc" -eq 0 ]; then
	echo "kernel/ applies to FreeBSD's branches."
	echo "$out"
	exit 0
fi
echo "## kernel/ does not apply to a branch of FreeBSD"
echo "$out"
echo
echo "Next step: look at what changed there, choose places for the lines of"
echo "\`kernel/patches/\` (or of \`kernel/apply.sh\`) that all branches have,"
echo "and compile a kernel."
exit $rc
