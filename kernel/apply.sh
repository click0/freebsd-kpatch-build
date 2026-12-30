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
#
# For arm64 it does the same with sys/arm64/arm64/livepatch_machdep.c,
# sys/conf/files.arm64 and patches/link_elf.c.diff (a module is a shared
# object there); of what follows, sdt has a diff of its own
# (patches/sdt_machdep-arm64.c.diff), and fbt and kinst have files of their
# own (sys/cddl/dev/fbt/aarch64/fbt_isa.c, sys/cddl/dev/kinst/aarch64/
# kinst_isa.c), which are asked to disable interrupts for their write as
# well.  NMIs, machine checks and writes with the CPUs running are amd64's.
#
# Then the other writers of kernel text learn to leave patched entries
# alone: sys/kern/subr_textown.c and sys/sys/textown.h are copied (in every
# kernel: sys/conf/files), patches/sdt_machdep.c.diff is applied, and
# DTrace's fbt and kinst (sys/cddl/dev/fbt/x86/fbt_isa.c,
# sys/cddl/dev/kinst/amd64/kinst_isa.c) get the question before their
# writes and before they make probes for a function, and fbt
# (sys/cddl/dev/fbt/fbt.c) makes the probes it left out so once the
# function's entry is given up.  Those files are under the CDDL, so no
# diff of them is kept here: the lines are put in by sed, next to lines
# that must be there.  A tree without one of the providers' files is left
# as it is for that provider.
#
# patches/trap-nmi.c.diff, patches/cpu_machdep.c.diff: trap(), and from
# FreeBSD 15 on nmi_handle_intr(), ask whether a switch is being made
# before they handle an NMI;
# patches/mca.c.diff: the handler of a machine check asks the same; and
# patches/kern_malloc.c.diff, patches/uma_core.c.diff,
# patches/vm_kern.c.diff and patches/vm_page.c.diff: free(9),
# uma_zfree(9), kmem_free(9) and a page that is freed report what they
# are given while a patch has its shadow variables freed with them.
#
# A switch thread by thread may write its jumps while the CPUs run, a
# breakpoint first: patches/exception.S.diff and patches/trap.c.diff
# (FRED) have the trap code ask about a breakpoint in kernel mode before
# DTrace does, and patches/kern_thread.c.diff and patches/kern_fork.c.diff
# mark the threads that are created while such a switch marks every
# thread.  patches/kern_linker.c.diff tells of an unload that is refused
# half way.
#
# Running it again on the same tree is safe.  -n only checks that the tree
# can take the changes.  Then add 'options LIVEPATCH' to the kernel config.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.4.2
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
if grep -q link_elf_obj_livepatch_sum "$SYS/kern/link_elf_obj.c"; then
	HOOKS=done
elif grep -q livepatch_link_prepare "$SYS/kern/link_elf_obj.c"; then
	die "sys/kern/link_elf_obj.c has the hooks of an older version;" \
	    "restore the file (git checkout) and run this again"
else
	HOOKS=todo
	(cd "$1" && patch -p1 -N -s -F0 --dry-run < "$DIFF") > /dev/null ||
	    die "patches/link_elf_obj.c.diff does not apply to $1"
fi
# The linker of modules that are shared objects, for arm64.
LINK=$SYS/kern/link_elf.c
LINKDIFF=$HERE/patches/link_elf.c.diff
[ -f "$LINK" ] || die "no sys/kern/link_elf.c in $1"
[ -f "$SYS/conf/files.arm64" ] || die "no sys/conf/files.arm64 in $1"
if grep -q link_elf_livepatch_sum "$LINK"; then
	LINKS=done
elif grep -q livepatch_link_prepare "$LINK"; then
	die "sys/kern/link_elf.c has the hooks of an older version;" \
	    "restore the file (git checkout) and run this again"
else
	LINKS=todo
	(cd "$1" && patch -p1 -N -s -F0 --dry-run < "$LINKDIFF") > /dev/null ||
	    die "patches/link_elf.c.diff does not apply to $1"
	# One more lookup, which FreeBSD 14 has not.
	if grep -q '^link_elf_lookup_debug_symbol_ctf(' "$LINK"; then
		LINKS="todo, ctf"
		(cd "$1" && patch -p1 -N -s -F0 --dry-run \
		    < "$HERE/patches/link_elf-ctf.c.diff") > /dev/null ||
		    die "patches/link_elf-ctf.c.diff does not apply to $1"
	fi
fi

# The other writers of kernel text (sys/sys/textown.h).
# patch(1) is told not to guess (-F0), here and below: in a tree that has
# changed around one of these places the script stops, where a guess could
# compile to something else or not at all.
SDT=$SYS/x86/x86/sdt_machdep.c
SDTDIFF=$HERE/patches/sdt_machdep.c.diff
if [ ! -f "$SDT" ]; then
	SDTS=none
elif grep -q text_claimed_write "$SDT"; then
	SDTS=done
elif grep -q text_claimed "$SDT"; then
	SDTS=older
else
	SDTS=todo
	(cd "$1" && patch -p1 -N -s -F0 --dry-run < "$SDTDIFF") > /dev/null ||
	    die "patches/sdt_machdep.c.diff does not apply to $1"
fi
# The same for arm64.
SDT64=$SYS/arm64/arm64/sdt_machdep.c
SDT64DIFF=$HERE/patches/sdt_machdep-arm64.c.diff
if [ ! -f "$SDT64" ]; then
	SDT64S=none
elif grep -q text_claimed_write "$SDT64"; then
	SDT64S=done
else
	SDT64S=todo
	(cd "$1" && patch -p1 -N -s -F0 --dry-run < "$SDT64DIFF") > /dev/null ||
	    die "patches/sdt_machdep-arm64.c.diff does not apply to $1"
fi
# FILE, then the lines that must be there once each: the store, and the
# end of the function's range where probes are made.
FBT=$SYS/cddl/dev/fbt/x86/fbt_isa.c
FBT_STORE='^	\*fbt->fbtp_patchpoint = val;$'
FBT_RANGE='^	limit = (uint8_t \*) symval->value + symval->size;$'
KINST=$SYS/cddl/dev/kinst/amd64/kinst_isa.c
KINST_STORE='^	\*kp->kp_patchpoint = val;$'
KINST_RANGE='^	limit = (uint8_t \*)symval->value + symval->size;$'
FBT64=$SYS/cddl/dev/fbt/aarch64/fbt_isa.c
FBT64_STORE='^	\*(fbt_patchval_t \*)addr = val;$'
FBT64_RANGE='^	limit = (uint32_t \*)(symval->value + symval->size);$'
KINST64=$SYS/cddl/dev/kinst/aarch64/kinst_isa.c
KINST64_STORE='^	\*(kinst_patchval_t \*)addr = val;$'
KINST64_RANGE='^	limit = (kinst_patchval_t \*)(symval->value + symval->size);$'
# (void * there, vm_offset_t in FreeBSD 14)
ALIAS='^	v[a-z_]* \**addr;$'
provider() {	# FILE STORE RANGE: none, done or todo
	[ -f "$1" ] || { echo none; return; }
	if grep -q text_claimed_write "$1"; then
		echo done
		return
	fi
	if grep -q text_claimed "$1"; then
		echo older
		return
	fi
	[ "$(grep -c "$2" "$1")" = 1 ] && [ "$(grep -c "$3" "$1")" = 1 ] &&
	    [ "$(grep -c '^#include <sys/param\.h>$' "$1")" = 1 ] ||
	    die "${1#"$SYS"/} is not as expected: cannot keep DTrace out" \
	    "of patched entries"
	echo todo
}
FBTS=$(provider "$FBT" "$FBT_STORE" "$FBT_RANGE")
KINSTS=$(provider "$KINST" "$KINST_STORE" "$KINST_RANGE")
FBT64S=$(provider "$FBT64" "$FBT64_STORE" "$FBT64_RANGE")
KINST64S=$(provider "$KINST64" "$KINST64_STORE" "$KINST64_RANGE")
for f in "$FBT64S $FBT64" "$KINST64S $KINST64"; do
	case $f in
	todo*)	[ "$(grep -c "$ALIAS" "${f#todo }")" = 1 ] ||
		    die "${f#"todo $SYS"/} is not as expected: cannot keep" \
		    "DTrace out of patched entries" ;;
	esac
done
# kinst runs copies of the instructions with a probe on them in memory of
# its own, and says which memory that is (text_copies_add(),
# text_copies_gone()).  trampoline.c, for every architecture: the lines
# that must be there once each, behind which the memory is in use and
# before which it no longer is.
TRAMP=$SYS/cddl/dev/kinst/trampoline.c
TRAMP_NEW='^	kinst_trampoline_fill((uint8_t \*)trampaddr, KINST_TRAMPCHUNK_SIZE);$'
TRAMP_GONE='^	kmem_unback(kernel_object, (vm_offset_t)chunk->addr,$'
if [ "$KINSTS$KINST64S" = nonenone ]; then
	TRAMPS=none
elif grep -q text_copies_add "$TRAMP" 2> /dev/null; then
	TRAMPS=done
else
	TRAMPS=todo
	for a in '^#include <sys/param\.h>$' "$TRAMP_NEW" "$TRAMP_GONE"; do
		[ "$(grep -c "$a" "$TRAMP" 2> /dev/null)" = 1 ] ||
		    die "cddl/dev/kinst/trampoline.c is not as expected:" \
		    "cannot tell where kinst runs its copies"
	done
fi
# fbt makes its probes when a file is loaded.  The functions it leaves out
# are noted (text_claimed_func()), and it makes their probes when DTrace
# asks it for probes after their entries are given up
# (text_provide_left()).  fbt.c, under the CDDL too: the lines that must
# be there once each.  fbt kept out by an earlier version of this script
# gets them as well.
FBTC=$SYS/cddl/dev/fbt/fbt.c
FBT_ARGS='^fbt_provide_module_function(linker_file_t lf, int symindx,$'
FBT_ASK='^	if (text_claimed((uintptr_t)instr, 1))$'
FBTC_POPS='^static dtrace_pops_t fbt_pops = {$'
FBTC_PROVIDE='^	\.dtps_provide =		NULL,$'
FBTC_WALK='^	(void) linker_file_function_listall(lf, fbt_provide_module_function, modname);$'
FBTC_FREE='^	/\* Free the probe table\. \*/$'
FBTN=none
if [ "$FBTS" != none ] || [ "$FBT64S" != none ]; then
	FBTN=done
	if [ "$FBT64S" = todo ]; then
		FBTN=todo
		[ "$(grep -c "$FBT_ARGS" "$FBT64")" = 1 ] ||
		    die "cddl/dev/fbt/aarch64/fbt_isa.c is not as expected:" \
		    "cannot note the functions fbt leaves out"
	fi
	if [ "$FBTS" != none ] && ! grep -q text_claimed_func "$FBT"; then
		FBTN=todo
		if [ "$FBTS" = todo ]; then
			[ "$(grep -c "$FBT_ARGS" "$FBT")" = 1 ]
		else
			[ "$(grep -c "$FBT_ASK" "$FBT")" = 1 ]
		fi || die "cddl/dev/fbt/x86/fbt_isa.c is not as expected:" \
		    "cannot note the functions fbt leaves out"
	fi
	if ! grep -q text_provide_left "$FBTC" 2> /dev/null; then
		FBTN=todo
		for a in '^#include <sys/param\.h>$' "$FBTC_POPS" \
		    "$FBTC_PROVIDE" "$FBTC_WALK" "$FBTC_FREE"; do
			[ "$(grep -c "$a" "$FBTC" 2> /dev/null)" = 1 ] ||
			    die "cddl/dev/fbt/fbt.c is not as expected:" \
			    "cannot let fbt make the probes it left out"
		done
	fi
fi
FBTR=$FBTS
[ "$FBTS$FBTN" != donetodo ] || FBTR=older
# hooked TREE FILE WORD [HEAD]: whether the file, which has the word when it
# has been changed, has the change of patches/ as it is now ("done"), or can
# take it ("todo").  With another form of it this version may do less than
# it says, or something else.  HEAD: the line that begins a function of the
# file which the change gives another name without being next to it.
hooked() {
	d=$(basename "$2").diff
	[ "$2" != amd64/amd64/trap.c ] || d=trap-nmi.c.diff
	[ -f "$SYS/$2" ] || die "no sys/$2 in $1"
	if grep -Eq "$3" "$SYS/$2"; then
		(cd "$1" && patch -p1 -R -s -F0 --dry-run \
		    < "$HERE/patches/$d") > /dev/null ||
			die "sys/$2 has the hooks of an older version;" \
			    "restore the file (git checkout) and run this again"
		HOOKED=done
	else
		grep -qx "${4:-.*}" "$SYS/$2" && (cd "$1" &&
		    patch -p1 -N -s -F0 --dry-run < "$HERE/patches/$d") \
		    > /dev/null || die "patches/$d does not apply to $1"
		HOOKED=todo
	fi
}
# NMIs that come while a switch is made (livepatch_md_nmi_enter()): asked in
# trap() and, where trap() is not all that calls it, in nmi_handle_intr().
# In FreeBSD 14 trap() hands them out itself, and nmi_handle_intr() gets
# what is left.  An older version changed only one of the two files.
NMIS=done
NMIF=
NMI=$SYS/x86/x86/cpu_machdep.c
[ -f "$NMI" ] || die "no sys/x86/x86/cpu_machdep.c in $1"
for f in nmi_handle_intr:x86/x86/cpu_machdep.c trap:amd64/amd64/trap.c; do
	fn=${f%%:*}
	f=${f#*:}
	if [ "$fn" = nmi_handle_intr ] && grep -qx \
	    'nmi_handle_intr(u_int type, struct trapframe \*frame)' "$NMI"
	then
		continue
	fi
	hooked "$1" "$f" 'livepatch_md_(nmi_enter|bpt)' \
	    "$fn(struct trapframe \*frame)"
	[ "$HOOKED" = done ] || {
		NMIS=todo
		NMIF="$NMIF $f"
	}
done
# Machine checks that come while a switch is made (livepatch_md_mc_enter()).
hooked "$1" x86/x86/mca.c livepatch_md_mc_enter 'mca_intr(void)'
MCS=$HOOKED
# Memory that is freed (LIVEPATCH_OBJECT_FREED(), LIVEPATCH_PAGE_FREED(),
# sys/sys/livepatch.h).
FREES=
for f in kern/kern_malloc.c vm/uma_core.c vm/vm_kern.c vm/vm_page.c; do
	hooked "$1" "$f" 'LIVEPATCH_(OBJECT|PAGE)_FREED'
	[ "$HOOKED" = done ] || FREES="$FREES $f"
done
# Breakpoints of a switch that writes its jumps while the CPUs run
# (livepatch_md_bpt()), and threads that are created while it marks every
# thread (LIVEPATCH_THREAD_NEW()).
POKES=
for f in amd64/amd64/exception.S amd64/amd64/trap.c kern/kern_thread.c \
    kern/kern_fork.c; do
	[ -f "$SYS/$f" ] || die "no sys/$f in $1"
	if grep -q -e livepatch_md_bpt -e LIVEPATCH_THREAD_NEW "$SYS/$f"; then
		continue
	fi
	# What trap.c.diff changes is the entry of FRED, which 15.1 has not.
	if [ "$f" = amd64/amd64/trap.c ] &&
	    ! grep -q '^trap_fred_k(' "$SYS/$f"; then
		continue
	fi
	POKES="$POKES $f"
	(cd "$1" && patch -p1 -N -s -F0 --dry-run \
	    < "$HERE/patches/$(basename "$f").diff") > /dev/null ||
	    die "patches/$(basename "$f").diff does not apply to $1"
done
# An unload that is refused after it has begun (livepatch_link_stays()).
KLD=$SYS/kern/kern_linker.c
KLDDIFF=$HERE/patches/kern_linker.c.diff
[ -f "$KLD" ] || die "no sys/kern/kern_linker.c in $1"
if grep -q livepatch_link_stays "$KLD"; then
	KLDS=done
else
	KLDS=todo
	(cd "$1" && patch -p1 -N -s -F0 --dry-run < "$KLDDIFF") > /dev/null ||
	    die "patches/kern_linker.c.diff does not apply to $1"
fi
if [ "$CHECK" = 1 ]; then
	say "$1 can take the changes (linker hooks: $HOOKS; DTrace sdt:" \
	    "$SDTS, fbt: $FBTR, kinst: $KINSTS; NMI handler: $NMIS;" \
	    "machine check handler: $MCS;" \
	    "arm64: linker hooks: $LINKS, sdt: $SDT64S, fbt: $FBT64S," \
	    "kinst: $KINST64S;" \
	    "kinst's copies: $TRAMPS;" \
	    "allocators: $([ -n "$FREES" ] && echo todo || echo done);" \
	    "refused unloads: $KLDS;" \
	    "breakpoints and new threads:" \
	    "$([ -n "$POKES" ] && echo todo || echo done))"
	exit 0
fi

for f in sys/kern/kern_livepatch.c sys/amd64/amd64/livepatch_machdep.c \
    sys/arm64/arm64/livepatch_machdep.c sys/sys/livepatch.h sys/kern/subr_textown.c sys/sys/textown.h; do
	cp "$HERE/$f" "$1/$f"
done
say "copied kern_livepatch.c, livepatch_machdep.c (two), livepatch.h," \
    "subr_textown.c, textown.h"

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
if ! grep -q 'kern/kern_livepatch\.c' "$SYS/conf/files.arm64"; then
	printf '%s\n' \
	    'arm64/arm64/livepatch_machdep.c	optional	livepatch' \
	    'kern/kern_livepatch.c		optional	livepatch' \
	    >> "$SYS/conf/files.arm64"
	say "added the files to sys/conf/files.arm64"
fi
if ! grep -q 'SHN_FREEBSD_KPATCH' "$SYS/sys/elf_common.h"; then
	sed -i.orig '/^#define[[:space:]]*SHN_HIOS[[:space:]]/i\
#define	SHN_FREEBSD_KPATCH	(SHN_LOOS + 1)	/* Live patch reference. */
' "$SYS/sys/elf_common.h"
	rm -f "$SYS/sys/elf_common.h.orig"
	grep -q 'SHN_FREEBSD_KPATCH' "$SYS/sys/elf_common.h" ||
	    die "cannot define SHN_FREEBSD_KPATCH in sys/sys/elf_common.h"
	say "defined SHN_FREEBSD_KPATCH in sys/sys/elf_common.h"
fi
if [ "$HOOKS" = todo ]; then
	(cd "$1" && patch -p1 -N -s -F0 < "$DIFF")
	rm -f "$SYS/kern/link_elf_obj.c.orig"
	say "patched sys/kern/link_elf_obj.c"
fi
if [ "$LINKS" != done ]; then
	(cd "$1" && patch -p1 -N -s -F0 < "$LINKDIFF")
	[ "$LINKS" = todo ] || (cd "$1" &&
	    patch -p1 -N -s -F0 < "$HERE/patches/link_elf-ctf.c.diff")
	rm -f "$LINK.orig"
	say "patched sys/kern/link_elf.c"
fi

if [ "$KLDS" = todo ]; then
	(cd "$1" && patch -p1 -N -s -F0 < "$KLDDIFF")
	rm -f "$KLD.orig"
	say "patched sys/kern/kern_linker.c"
fi

for f in $NMIF; do
	d=$(basename "$f").diff
	[ "$f" != amd64/amd64/trap.c ] || d=trap-nmi.c.diff
	(cd "$1" && patch -p1 -N -s -F0 < "$HERE/patches/$d")
	rm -f "$SYS/$f.orig"
	say "patched sys/$f"
done
if [ "$MCS" = todo ]; then
	(cd "$1" && patch -p1 -N -s -F0 < "$HERE/patches/mca.c.diff")
	rm -f "$SYS/x86/x86/mca.c.orig"
	say "patched sys/x86/x86/mca.c"
fi

for f in $FREES $POKES; do
	(cd "$1" && patch -p1 -N -s -F0 < "$HERE/patches/$(basename "$f").diff")
	rm -f "$SYS/$f.orig"
	say "patched sys/$f"
done

if ! grep -q 'kern/subr_textown\.c' "$SYS/conf/files"; then
	printf '%s\n' 'kern/subr_textown.c		standard' >> "$SYS/conf/files"
	say "added subr_textown.c to sys/conf/files"
fi
if [ "$SDTS" = todo ]; then
	(cd "$1" && patch -p1 -N -s -F0 < "$SDTDIFF")
	rm -f "$SDT.orig"
	say "patched sys/x86/x86/sdt_machdep.c"
fi
if [ "$SDT64S" = todo ]; then
	(cd "$1" && patch -p1 -N -s -F0 < "$SDT64DIFF")
	rm -f "$SDT64.orig"
	say "patched sys/arm64/arm64/sdt_machdep.c"
fi
# The question of an earlier version did not say what would be written
# (text_claimed_write()): its lines are ours, and are changed in place.
older() {	# FILE, then what is written and its size
	sed -i.orig -e "s/text_claimed(\\(.*\\), sizeof($3))/text_claimed_write(\\1, $2, sizeof($3))/" "$1"
	rm -f "$1.orig"
	grep -q text_claimed_write "$1" ||
	    die "cannot change ${1#"$SYS"/}"
	say "${1#"$SYS"/} says what it would have written"
}
[ "$SDTS" != older ] || older "$SDT" instr instr
# The question before the store of FILE (its pointer: PTR), and before
# probes are made for a function.
ask() {	# FILE STORE RANGE PTR
	sed -i.orig -e '/^#include <sys\/param\.h>$/a\
#include <sys/textown.h>
' -e "/$2/i\\
	if (!text_claimed_write((uintptr_t)$4, \&val, sizeof(val)))
" -e "/$2/s/^/	/" -e "/$3/a\\
	if (text_claimed((uintptr_t)instr, 1))\\
		return (0);
" "$1"
	rm -f "$1.orig"
	[ "$(grep -c text_claimed "$1")" = 2 ] &&
	    grep -q '^#include <sys/textown\.h>$' "$1" ||
	    die "cannot change ${1#"$SYS"/}"
	say "${1#"$SYS"/} asks before it writes"
}
[ "$FBTS" != todo ] ||
    ask "$FBT" "$FBT_STORE" "$FBT_RANGE" 'fbt->fbtp_patchpoint'
[ "$KINSTS" != todo ] ||
    ask "$KINST" "$KINST_STORE" "$KINST_RANGE" 'kp->kp_patchpoint'
# On arm64 the two write with interrupts enabled, and through another
# address: they are disabled from the question to the write.
ask64() {	# FILE STORE RANGE PTR
	sed -i.orig -e "/$ALIAS/a\\
	register_t intr;
" -e "/$2/i\\
	intr = intr_disable();
" -e "/$2/a\\
	intr_restore(intr);
" "$1"
	rm -f "$1.orig"
	[ "$(grep -c -e '^	register_t intr;$' \
	    -e '^	intr = intr_disable();$' \
	    -e '^	intr_restore(intr);$' "$1")" = 3 ] ||
	    die "cannot change ${1#"$SYS"/}"
	ask "$1" "$2" "$3" "$4"
}
[ "$FBT64S" != todo ] ||
    ask64 "$FBT64" "$FBT64_STORE" "$FBT64_RANGE" 'fbt->fbtp_patchpoint'
[ "$KINST64S" != todo ] ||
    ask64 "$KINST64" "$KINST64_STORE" "$KINST64_RANGE" 'kp->kp_patchpoint'
[ "$FBTS" != older ] || older "$FBT" '\&val' val
[ "$KINSTS" != older ] || older "$KINST" '\&val' val
if [ "$TRAMPS" = todo ]; then
	sed -i.orig -e '/^#include <sys\/param\.h>$/a\
#include <sys/textown.h>
' -e "/$TRAMP_NEW/a\\
	text_copies_add(trampaddr, KINST_TRAMPCHUNK_SIZE);
" -e "/$TRAMP_GONE/i\\
	text_copies_gone((uintptr_t)chunk->addr);
" "$TRAMP"
	rm -f "$TRAMP.orig"
	[ "$(grep -c -e '^#include <sys/textown\.h>$' \
	    -e '^	text_copies_add(trampaddr, KINST_TRAMPCHUNK_SIZE);$' \
	    -e '^	text_copies_gone((uintptr_t)chunk->addr);$' \
	    "$TRAMP")" = 3 ] || die "cannot change ${TRAMP#"$SYS"/}"
	say "cddl/dev/kinst says where it runs its copies of instructions"
fi
# fbt: the functions it leaves out are noted, and their probes made when
# their entries are given up.
if [ "$FBTN" = todo ]; then
	for f in "$FBT" "$FBT64"; do
		[ -f "$f" ] && ! grep -q text_claimed_func "$f" || continue
		sed -i.orig -e "/$FBT_ASK/s/text_claimed(.*)/text_claimed_func(lf, symindx, symval))/" "$f"
		rm -f "$f.orig"
		grep -q '^	if (text_claimed_func(lf, symindx, symval))$' "$f" ||
		    die "cannot change ${f#"$SYS"/}"
	done
	if ! grep -q text_provide_left "$FBTC"; then
		sed -i.orig -e '/^#include <sys\/param\.h>$/a\
#include <sys/textown.h>
' -e "/$FBTC_POPS/i\\
static void\\
fbt_provide_left(void *arg __unused, dtrace_probedesc_t *desc __unused)\\
{\\
\\
	text_provide_left(fbt_provide_module_function);\\
}\\

" -e "/$FBTC_PROVIDE/s/NULL,/fbt_provide_left,/" \
		    -e "/$FBTC_WALK/s/linker_file_function_listall(/text_provide_file(/" \
		    -e "\\#$FBTC_FREE#i\\
	text_provide_forget(fbt_provide_module_function);\\

" "$FBTC"
		rm -f "$FBTC.orig"
		[ "$(grep -c -e '^#include <sys/textown\.h>$' \
		    -e '^	text_provide_left(fbt_provide_module_function);$' \
		    -e '^	\.dtps_provide =		fbt_provide_left,$' \
		    -e '^	(void) text_provide_file(lf, fbt_provide_module_function, modname);$' \
		    -e '^	text_provide_forget(fbt_provide_module_function);$' \
		    "$FBTC")" = 5 ] || die "cannot change ${FBTC#"$SYS"/}"
	fi
	say "cddl/dev/fbt makes the probes it left out when their entries are" \
	    "given up"
fi
say "done; add 'options LIVEPATCH' to the kernel config"
