#!/bin/sh
# fuzz-guest.sh — load damaged live-patch modules in the VM (kpatch-build)
#
# Runs in the FreeBSD guest, from the transfer disk (run-cycle.sh puts it
# there for a script with @fuzz lines; see tests/realkernel/fuzz.vm):
#
#   sh fuzz-guest.sh DIR SET [CHECK]
#
# DIR holds the mutants of one module and their 'index', as written by
# tools/vmtest/fuzzmod.py.  Every mutant is given to kldload(8).  The
# kernel side may refuse it; one that loads has its sysctls read and is
# unloaded again.  Mutants of kind 'e' differ from the module only in
# fields the kernel side ignores: when they load, the set SET is enabled,
# the shell command CHECK (default: none) must succeed, and the set is
# disabled.  An enable that fails (a thread in the patched function) is
# counted as busy, not as an error.  Mutants of kind 'r' must be refused.
#
# Prints one line 'FUZZ: SET: ...' with the counts; exits 1 when a mutant
# misbehaves (one of kind 'r' that loads; a failed CHECK, disable or
# unload), with a 'FUZZ:' line for each.  A panic is the VM driver's to
# notice.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.1.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

dir=$1
set=$2
check=${3:-true}
total=0 loaded=0 refused=0 enabled=0 busy=0 bad=0

while read -r file kind what; do
	total=$((total + 1))
	if ! kldload "$dir/$file" 2> /dev/null; then
		refused=$((refused + 1))
		continue
	fi
	loaded=$((loaded + 1))
	sysctl kern.patch > /dev/null 2>&1
	if [ "$kind" = r ]; then
		echo "FUZZ: $file: loaded, should be refused ($what)"
		bad=$((bad + 1))
	fi
	if [ "$kind" = e ]; then
		if sysctl "kern.patch.$set.enable=1" > /dev/null 2>&1; then
			enabled=$((enabled + 1))
			if ! eval "$check" > /dev/null 2>&1; then
				echo "FUZZ: $file: check failed ($what)"
				bad=$((bad + 1))
			fi
			if ! sysctl "kern.patch.$set.enable=0" > /dev/null 2>&1; then
				echo "FUZZ: $file: cannot disable ($what)"
				bad=$((bad + 1))
			fi
		else
			busy=$((busy + 1))
		fi
	fi
	if ! kldunload "$file" 2> /dev/null; then
		echo "FUZZ: $file: cannot unload ($what)"
		bad=$((bad + 1))
	fi
done < "$dir/index"

echo "FUZZ: $set: $total mutants, $loaded loaded, $refused refused," \
    "$enabled enabled, $busy busy, $bad bad"
[ "$bad" -eq 0 ]
