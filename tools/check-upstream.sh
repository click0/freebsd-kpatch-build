#!/bin/sh
# check-upstream.sh — report changes in the upstream live-patching work (kpatch-build)
#
# Compares docs/upstream.lock with the current state of the author's branches
# and of Phabricator review D59491.  Prints a Markdown report.
#
#   tools/check-upstream.sh            report only
#   tools/check-upstream.sh --update   also rewrite docs/upstream.lock
#
# Exit status: 0 nothing changed, 10 something changed, 2 error.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Phone: +38(099)6053340
# Version: 0.1.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -u
set -f		# patterns below must not expand against the file system

ROOT=$(cd "$(dirname "$0")/.." && pwd)
LOCK="$ROOT/docs/upstream.lock"
REPO="${KPB_UPSTREAM_REPO:-https://github.com/fedang/freebsd-src}"
PHAB="${KPB_PHAB_URL:-https://reviews.freebsd.org}"
# Branches of the author that are unrelated to live patching (patterns).
IGNORE="main pciconf stable/* releng/*"
UPDATE=0
[ "${1:-}" = "--update" ] && UPDATE=1

heads=$(git ls-remote --heads "$REPO" 2>/dev/null) || {
	echo "error: cannot reach $REPO" >&2
	exit 2
}

phab_diff() {
	curl -fsSL --max-time 30 "$PHAB/$1" 2>/dev/null |
	    grep -oE 'Diff [0-9]+' | awk '{print $2}' | sort -n | tail -1
}

changed=0
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
out=""
known=""

while read -r key val; do
	case "$key" in
	""|\#*)
		printf '%s %s\n' "$key" "$val" | sed 's/ $//' >> "$tmp"
		continue
		;;
	esac
	kind=${key%%:*}
	name=${key#*:}
	cur=""
	case "$kind" in
	branch)
		known="$known $name"
		cur=$(printf '%s\n' "$heads" |
		    awk -v r="refs/heads/$name" '$2 == r {print $1}')
		[ -z "$cur" ] && cur="(deleted)"
		;;
	phab)
		cur=$(phab_diff "$name")
		;;
	esac
	if [ -z "$cur" ]; then
		out="$out
- \`$key\`: could not be checked (recorded \`$val\`)"
		cur=$val
	elif [ "$cur" != "$val" ]; then
		changed=1
		case "$kind" in
		branch)
			out="$out
- \`$key\`: \`$(echo "$val" | cut -c1-12)\` -> \`$(echo "$cur" | cut -c1-12)\` ([compare]($REPO/compare/$val...$cur))"
			;;
		phab)
			out="$out
- \`$key\`: Diff $val -> Diff $cur ($PHAB/$name)"
			;;
		esac
	fi
	printf '%-27s %s\n' "$key" "$cur" >> "$tmp"
done < "$LOCK"

# New branches of the author that are not tracked yet.
for b in $(printf '%s\n' "$heads" | awk '{sub("refs/heads/", "", $2); print $2}'); do
	skip=0
	for pat in $known $IGNORE; do
		case "$b" in
		$pat) skip=1 ;;
		esac
	done
	[ "$skip" -eq 1 ] && continue
	changed=1
	sha=$(printf '%s\n' "$heads" | awk -v r="refs/heads/$b" '$2 == r {print $1}')
	out="$out
- new branch \`$b\` at \`$(echo "$sha" | cut -c1-12)\` ($REPO/tree/$b)"
	printf '%-27s %s\n' "branch:$b" "$sha" >> "$tmp"
done

if [ "$changed" -eq 1 ]; then
	echo "## Upstream live-patching work changed"
	echo "$out"
	echo
	echo "Next step: read the changes, update docs/ANALYSIS.md and"
	echo "docs/UPSTREAM.md, re-run the tests against the new code, then"
	echo "run \`tools/check-upstream.sh --update\`."
	[ "$UPDATE" -eq 1 ] && cp "$tmp" "$LOCK"
	exit 10
fi
echo "No upstream changes.$out"
exit 0
