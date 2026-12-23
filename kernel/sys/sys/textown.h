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
 * Version: 0.3.0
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
 * With every CPU stopped: the write noted for addr; its length, or 0 when
 * there is none.
 */
size_t	text_deferred_bytes(uintptr_t addr, uint8_t bytes[TEXT_DEFERRED_LEN]);
/* Forget the writes noted for [lo, hi): text that is going away. */
void	text_deferred_forget(uintptr_t lo, uintptr_t hi);

/*
 * What text_claimed_write() is asked about, claimed or not, is told to
 * this function first (NULL: to nobody).  The owner of the claims sets it
 * once, before anybody writes, for places it keeps a copy of: a function
 * that a live patch replaces may have a tracepoint of DTrace's sdt, whose
 * twin in the new code has to become a jump with it.
 */
typedef void text_write_seen_t(uintptr_t addr, const void *bytes, size_t len);
extern text_write_seen_t *text_write_seen;

/*
 * A provider that makes its probes for a file when the file is loaded
 * (DTrace's fbt) makes none for a function whose entry is claimed: what
 * it would read there is not the function's code.  It walks the file's
 * functions with text_provide_file(), which calls provide() for each as
 * linker_file_function_listall() does, and provide() asks
 * text_claimed_func() first: a claimed function is noted and left out.
 * text_provide_left() calls provide() again for the noted functions
 * whose entries are no longer claimed, with the file's name for DTrace
 * as the last argument; the provider calls it whenever DTrace asks it
 * for probes (dtps_provide), and the note is forgotten.  A note is also
 * forgotten when its function is walked again and not claimed, when its
 * file is unloaded (before DTrace takes the file's probes away), and
 * when the provider goes (text_provide_forget()).  These may sleep.
 */
struct linker_file;
struct linker_symval;
typedef int text_provide_t(struct linker_file *, int, struct linker_symval *,
    void *);

int	text_provide_file(struct linker_file *lf, text_provide_t *provide,
	    void *arg);
bool	text_claimed_func(struct linker_file *lf, int symindx,
	    struct linker_symval *symval);
void	text_provide_left(text_provide_t *provide);
void	text_provide_forget(text_provide_t *provide);

/*
 * A provider whose breakpoint takes the place of an instruction may have
 * a copy of that instruction run in memory of its own and go back into
 * the function behind it (DTrace's kinst).  A thread that is stopped in
 * the copy, or asleep in a page fault that it caused, has nothing on its
 * stack that names the function.  The provider says which memory holds
 * its copies: text_copies_add() before it uses the memory, and
 * text_copies_gone() before it gives it back, which returns when nobody
 * reads there any more.  Both may sleep.
 *
 * text_copies_end(): where the memory for copies that addr lies in ends;
 * 0 when it lies in none.  Asked with interrupts disabled, the memory
 * can be read for as long as they stay so.  text_copies_any(): whether
 * there is any, a quick question to ask first.
 */
void	text_copies_add(uintptr_t addr, size_t len);
void	text_copies_gone(uintptr_t addr);
uintptr_t text_copies_end(uintptr_t addr);
bool	text_copies_any(void);

#endif /* _KERNEL */
#endif /* !_SYS_TEXTOWN_H_ */
