#!/bin/sh
#
# Copyright (c) 2026 Vladyslav V. Prodan
#
# SPDX-License-Identifier: BSD-2-Clause
#
# apply.sh — add the live-patching kernel side to a FreeBSD source tree (kpatch-build)
#
#   kernel/apply.sh [-n] SRCDIR
#
# Copies sys/kern/kern_livepatch.c, sys/amd64/amd64/livepatch_machdep.c and
# sys/sys/livepatch.h into SRCDIR, declares 'options LIVEPATCH' in
# sys/conf/options and sys/conf/files.amd64, defines SHN_FREEBSD_KPATCH in
# sys/sys/elf_common.h when missing, and applies patches/link_elf_obj.c.diff.
# Running it again on the same tree is safe.  -n only checks that the tree
# can take the changes.  Then add 'options LIVEPATCH' to the kernel config.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.1.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
CHECK=0
if [ "${1:-}" = "-n" ]; then
	CHECK=1
	shift
fi
[ $# -eq 1 ] || { echo "usage: $0 [-n] SRCDIR" >&2; exit 2; }
SYS=$1/sys

die() { echo "apply.sh: $*" >&2; exit 1; }
say() { echo "apply.sh: $*"; }

[ -f "$SYS/kern/link_elf_obj.c" ] || die "$1 is not a FreeBSD source tree"
[ -f "$SYS/conf/files.amd64" ] || die "no sys/conf/files.amd64 in $1"
if [ -f "$SYS/kern/kern_kpatch.c" ]; then
	die "$1 already has a live-patching kernel side (kern_kpatch.c)"
fi

DIFF=$HERE/patches/link_elf_obj.c.diff
if grep -q link_elf_obj_livepatch_relocate "$SYS/kern/link_elf_obj.c"; then
	HOOKS=done
elif grep -q livepatch_link_prepare "$SYS/kern/link_elf_obj.c"; then
	die "sys/kern/link_elf_obj.c has the hooks of an older version;" \
	    "restore the file (git checkout) and run this again"
else
	HOOKS=todo
	(cd "$1" && patch -p1 -N -s --dry-run < "$DIFF") > /dev/null ||
	    die "patches/link_elf_obj.c.diff does not apply to $1"
fi
if [ "$CHECK" = 1 ]; then
	say "$1 can take the changes (linker hooks: $HOOKS)"
	exit 0
fi

for f in sys/kern/kern_livepatch.c sys/amd64/amd64/livepatch_machdep.c \
    sys/sys/livepatch.h; do
	cp "$HERE/$f" "$1/$f"
done
say "copied kern_livepatch.c, livepatch_machdep.c, livepatch.h"

if ! grep -q '^LIVEPATCH[[:space:]]' "$SYS/conf/options"; then
	printf '\n# Kernel live patching (kpatch-build kernel/)\nLIVEPATCH\t\topt_livepatch.h\n' \
	    >> "$SYS/conf/options"
	say "declared LIVEPATCH in sys/conf/options"
fi
if ! grep -q 'kern/kern_livepatch\.c' "$SYS/conf/files.amd64"; then
	printf '%s\n' \
	    'amd64/amd64/livepatch_machdep.c	optional	livepatch' \
	    'kern/kern_livepatch.c		optional	livepatch' \
	    >> "$SYS/conf/files.amd64"
	say "added the files to sys/conf/files.amd64"
fi
if ! grep -q 'SHN_FREEBSD_KPATCH' "$SYS/sys/elf_common.h"; then
	sed -i.orig '/^#define[[:space:]]*SHN_FREEBSD_CACHED[[:space:]]/a\
#define	SHN_FREEBSD_KPATCH	(SHN_LOOS + 1)	/* Live patch reference. */
' "$SYS/sys/elf_common.h"
	rm -f "$SYS/sys/elf_common.h.orig"
	grep -q 'SHN_FREEBSD_KPATCH' "$SYS/sys/elf_common.h" ||
	    die "cannot define SHN_FREEBSD_KPATCH in sys/sys/elf_common.h"
	say "defined SHN_FREEBSD_KPATCH in sys/sys/elf_common.h"
fi
if [ "$HOOKS" = todo ]; then
	(cd "$1" && patch -p1 -N -s < "$DIFF")
	rm -f "$SYS/kern/link_elf_obj.c.orig"
	say "patched sys/kern/link_elf_obj.c"
fi
say "done; add 'options LIVEPATCH' to the kernel config"
