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
 * A writer that asks with text_claimed_write() says what it would have
 * written.  The last such write for a place is noted, and the owner of
 * the claim makes it when the claim is gone (text_deferred_run()): the
 * probe that was enabled meanwhile is in the code that runs again, and
 * one that was enabled and disabled leaves nothing.
 *
 * The claims change while every CPU is stopped (text_claims_set()), or
 * new ones are added while the CPUs run, and their owner then waits for
 * every CPU to take an interrupt before it relies on them.  Neither can
 * happen while a CPU has interrupts disabled, so an answer holds until
 * the write that follows it, and no lock is needed: the question can be
 * asked in any context, a breakpoint handler included.  Asked with
 * interrupts enabled, it is answered for the moment only: good enough to
 * decide whether to make probes for a function whose entry is not its
 * own code right now.
 */
struct text_claim {
	uintptr_t	lo;
	uintptr_t	hi;		/* the byte after the last */
};

/* The most bytes of one write that is noted. */
#define	TEXT_DEFERRED_LEN	8

bool	text_claimed(uintptr_t addr, size_t len);
/* The same question before a write of the len bytes at bytes. */
bool	text_claimed_write(uintptr_t addr, const void *bytes, size_t len);
/*
 * Replace the claims by the n at v, which has room for one more and stays
 * the caller's to keep.  Returns the ones that were in force, for the
 * caller to free once every CPU has taken an interrupt (after a stop, or
 * a rendezvous).  With every CPU stopped, or for claims that only add to
 * those in force.
 */
const struct text_claim *text_claims_set(struct text_claim *v, size_t n);

/*
 * For the owner of the claims, with every CPU stopped and after
 * text_claims_set(): make the noted writes whose places are no longer
 * claimed, with write(), and forget them.
 */
void	text_deferred_run(void (*write)(uintptr_t, const uint8_t *, size_t));
/*
 * With every CPU stopped: the first byte of the write noted for addr, or
 * -1 when there is none.
 */
int	text_deferred_byte(uintptr_t addr);
/* Forget the writes noted for [lo, hi): text that is going away. */
void	text_deferred_forget(uintptr_t lo, uintptr_t hi);

#endif /* _KERNEL */
#endif /* !_SYS_TEXTOWN_H_ */
