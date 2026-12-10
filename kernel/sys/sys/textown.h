/*
 * Copyright (c) 2026 Vladyslav V. Prodan
 *
 * SPDX-License-Identifier: BSD-2-Clause
 */

/*
 * textown.h — who writes the kernel's text where (kpatch-build)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.2.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#ifndef _SYS_TEXTOWN_H_
#define	_SYS_TEXTOWN_H_

#ifdef _KERNEL

/*
 * Several parts of the kernel change its code while it runs: a live patch
 * puts a jump at the entry of a function, DTrace's fbt and kinst put a
 * breakpoint over an instruction, its sdt a jump over the nops of a
 * tracepoint.  Each saves or knows the bytes it replaces and puts them
 * back later, and each takes for granted that nobody else has written
 * there in between.  Two of them at one place break that: a breakpoint
 * over the first byte of a jump, with the provider then doing the work of
 * the instruction it saved, or old bytes written back over a jump.
 *
 * A claim is a range of text that its owner has changed and will restore
 * itself.  Whoever else writes text asks text_claimed() first and leaves a
 * claimed place alone, for setting its instruction and for restoring it
 * alike (what it would restore it never wrote).  Interrupts must be
 * disabled from the question to the write.  A probe that is enabled over
 * a claimed place does not fire, which is what it would do anyway: the
 * code there no longer runs.
 *
 * The claims change only while every CPU is stopped
 * (text_claims_set()).  That cannot happen while a CPU has interrupts
 * disabled, so an answer holds until the write that follows it, and no
 * lock is needed: the question can be asked in any context, a breakpoint
 * handler included.  Asked with interrupts enabled, it is answered for
 * the moment only: good enough to decide whether to make probes for a
 * function whose entry is not its own code right now.
 */
struct text_claim {
	uintptr_t	lo;
	uintptr_t	hi;		/* the byte after the last */
};

bool	text_claimed(uintptr_t addr, size_t len);
/*
 * Replace the claims by the n at v, which stay the caller's to keep.
 * Returns the ones that were in force, for the caller to free once the
 * CPUs run again.  With every CPU stopped.
 */
const struct text_claim *text_claims_set(const struct text_claim *v,
	    size_t n);

#endif /* _KERNEL */
#endif /* !_SYS_TEXTOWN_H_ */
