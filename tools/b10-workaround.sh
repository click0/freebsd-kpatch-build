#!/bin/sh
# b10-workaround.sh — local workaround for boot panic B10 of the upstream branch (kpatch-build)
#
# A kernel built from gsoc-livepatch@4754573 panics at boot (docs/ANALYSIS.md,
# B10): kpatch_init() runs from a SYSINIT at SI_SUB_KLD and calls
# kthread_add(), which needs proc0 (set up at SI_SUB_INTRINSIC).  For the
# tests, "apply" moves that call, as it stands in the checkout, into a
# SYSINIT of its own at SI_SUB_KTHREAD_INIT.  Only the local checkout
# changes; no upstream code is kept in this repository.
#
#   tools/b10-workaround.sh check FILE   is B10 in this kern_kpatch.c?
#                                        (FILE - reads standard input)
#   tools/b10-workaround.sh apply SRC    work around it in a source tree
#
# Exit status: check: 0 present, 1 absent (fixed upstream, code changed,
# or already worked around); apply: 0 done or nothing to do.  2: error,
# also when B10 is present but the code is not in the expected shape.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.1.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -eu

# The body of kpatch_init() calls kthread_add(), and kpatch_init() is
# registered at SI_SUB_KLD.
CHECK='
/^kpatch_init[ \t]*\(/ { inf = 1 }
inf && /^}/ { inf = 0 }
inf && /kthread_add[ \t]*\(/ { call = 1 }
/^SYSINIT\(.*SI_SUB_KLD.*[ \t,]kpatch_init[ \t]*,/ { early = 1 }
END { exit !(call && early) }
'

# Moves the one-line call into kpatch_b10_td(), registered right after the
# SYSINIT of kpatch_init().  Fails on anything else (call on several lines,
# more than one call, SYSINIT before the function or inside its body).
APPLY='
/^kpatch_init[ \t]*\(/ { inf = 1 }
inf && /^}/ { inf = 0 }
inf && /kthread_add[ \t]*\(/ {
	if (call != "" || $0 !~ /\);[ \t]*$/)
		bad = 1
	call = $0
	next
}
{ print }
/^SYSINIT\(.*SI_SUB_KLD.*[ \t,]kpatch_init[ \t]*,/ {
	if (call == "" || done || inf)
		bad = 1
	print ""
	print "/* kpatch-build, docs/ANALYSIS.md B10: kthread_add() needs proc0. */"
	print "static void"
	print "kpatch_b10_td(void *dummy __unused)"
	print "{"
	print call
	print "}"
	print "SYSINIT(kpatch_b10_td, SI_SUB_KTHREAD_INIT, SI_ORDER_ANY, kpatch_b10_td, NULL);"
	done = 1
}
END { exit (bad || !done) ? 1 : 0 }
'

usage() {
	echo "usage: $0 check FILE | apply SRC" >&2
	exit 2
}

[ $# -eq 2 ] || usage
case "$1" in
check)
	if [ "$2" = - ]; then
		awk "$CHECK"
	else
		[ -f "$2" ] || { echo "b10-workaround: no file $2" >&2; exit 2; }
		awk "$CHECK" "$2"
	fi
	;;
apply)
	f=$2/sys/kern/kern_kpatch.c
	[ -f "$f" ] || { echo "b10-workaround: no $f" >&2; exit 2; }
	if ! awk "$CHECK" "$f"; then
		if grep -q '^kpatch_b10_td(' "$f"; then
			echo "b10-workaround: already applied to $f" >&2
		else
			echo "b10-workaround: B10 not present in $f, nothing to do" >&2
		fi
		exit 0
	fi
	tmp=$(mktemp)
	trap 'rm -f "$tmp"' EXIT
	# The result must no longer have the problem.
	if ! awk "$APPLY" "$f" > "$tmp" || awk "$CHECK" "$tmp"; then
		echo "b10-workaround: $f has B10 but not in the expected" \
		    "shape; see docs/ANALYSIS.md, B10" >&2
		exit 2
	fi
	cat "$tmp" > "$f"
	echo "b10-workaround: applied to $f" \
	    "(kthread_add() moved to SI_SUB_KTHREAD_INIT)" >&2
	;;
*)
	usage
	;;
esac
