#!/bin/sh
# fuzz-guest.sh — load damaged live-patch modules in the VM (kpatch-build)
#
# Runs in the FreeBSD guest, from the transfer disk (run-cycle.sh puts it
# there for a script with @fuzz lines; see fuzz.vm in this directory):
#
#   sh fuzz-guest.sh DIR SET [CHECK [MODULE]]
#
# DIR holds the mutants of one module and their 'index', as written by
# fuzzmod.py.  Every mutant is given to kldload(8).  The
# kernel side may refuse it; one that loads has its sysctls read and is
# unloaded again.  Mutants of kind 'e' differ from the module only in
# fields the kernel side ignores: when they load, the set SET is enabled,
# the shell command CHECK (default: none) must succeed, and the set is
# disabled.  An enable that fails (a thread in the patched function) is
# counted as busy, not as an error.  A set that is switched thread by
# thread is given up to 10 s (FUZZ_SETTLE tenths) to complete each switch
# (kern.patch.transition reads empty then).  Mutants of kind 'r' must be
# refused, and so must those of kind 'k' without MODULE: a hook of theirs
# takes its address from something of a module, or of the kernel.
#
# With MODULE, the kernel module that the patch changes and that is not
# loaded, each mutant is loaded first and the module after it (for kind
# 'e' with the set enabled already): the kernel side binds the records
# then, or keeps the module out.  The module is unloaded again before the
# set is disabled and the mutant unloaded.  One of kind 'e' must let the
# module in, and one of kind 'k' that was loaded must keep it out.
#
# Prints one line 'FUZZ: SET: ...' with the counts; exits 1 when a mutant
# misbehaves (one of kind 'r' that loads; a failed CHECK, disable or
# unload; a switch that stays open; a module kept out by a mutant of
# kind 'e', or let in by one of kind 'k'), with a 'FUZZ:' line for each.
# A panic is the VM driver's to notice.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.2.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

dir=$1
set=$2
check=${3:-true}
module=${4:-}
total=0 loaded=0 refused=0 enabled=0 busy=0 bad=0 kept=0

# Wait for a switch thread by thread to complete; 1 when it stays open.
settle() {
	n=0
	while [ -n "$(sysctl -n kern.patch.transition 2> /dev/null)" ]; do
		[ "$n" -lt "${FUZZ_SETTLE:-100}" ] || return 1
		sleep 0.1
		n=$((n + 1))
	done
	return 0
}

while read -r file kind what; do
	total=$((total + 1))
	if ! kldload "$dir/$file" 2> /dev/null; then
		refused=$((refused + 1))
		continue
	fi
	loaded=$((loaded + 1))
	sysctl kern.patch > /dev/null 2>&1
	if [ "$kind" = r ] || { [ "$kind" = k ] && [ -z "$module" ]; }; then
		echo "FUZZ: $file: loaded, should be refused ($what)"
		bad=$((bad + 1))
	fi
	on=0
	if [ "$kind" = e ]; then
		if sysctl "kern.patch.$set.enable=1" > /dev/null 2>&1; then
			enabled=$((enabled + 1))
			on=1
			settle
		else
			busy=$((busy + 1))
		fi
	fi
	came=0
	if [ -n "$module" ]; then
		if kldload "$module" 2> /dev/null; then
			came=1
			if [ "$kind" = k ]; then
				echo "FUZZ: $file: $module let in ($what)"
				bad=$((bad + 1))
			fi
		else
			kept=$((kept + 1))
			if [ "$kind" = e ]; then
				echo "FUZZ: $file: $module kept out ($what)"
				bad=$((bad + 1))
			fi
		fi
	fi
	if [ "$on" = 1 ] && { [ -z "$module" ] || [ "$came" = 1 ]; } &&
	    ! eval "$check" > /dev/null 2>&1; then
		echo "FUZZ: $file: check failed ($what)"
		bad=$((bad + 1))
	fi
	if [ "$came" = 1 ] && ! kldunload "$module" 2> /dev/null; then
		echo "FUZZ: $file: cannot unload $module ($what)"
		bad=$((bad + 1))
	fi
	if [ "$on" = 1 ]; then
		if ! sysctl "kern.patch.$set.enable=0" > /dev/null 2>&1; then
			echo "FUZZ: $file: cannot disable ($what)"
			bad=$((bad + 1))
		elif ! settle; then
			echo "FUZZ: $file: the switch stays open ($what)"
			bad=$((bad + 1))
		fi
	fi
	if ! kldunload "$file" 2> /dev/null; then
		echo "FUZZ: $file: cannot unload ($what)"
		bad=$((bad + 1))
	fi
done < "$dir/index"

if [ -n "$module" ]; then
	echo "FUZZ: $set: $total mutants, $loaded loaded, $refused refused," \
	    "$enabled enabled, $busy busy, $kept times $module kept out," \
	    "$bad bad"
else
	echo "FUZZ: $set: $total mutants, $loaded loaded, $refused refused," \
	    "$enabled enabled, $busy busy, $bad bad"
fi
[ "$bad" -eq 0 ]
