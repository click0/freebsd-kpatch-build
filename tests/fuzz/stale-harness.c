/*
 * stale-harness.c — livepatch_stale() of kern_livepatch.c on random stacks
 * (kpatch-build)
 *
 * test_fuzz_stale.py writes livepatch_md_frame_up() and
 * livepatch_md_trappc() of kernel/sys/amd64/amd64/livepatch_machdep.c, or
 * with KPB_ARM64 those of the arm64 file, and livepatch_stale() of
 * kernel/sys/kern/kern_livepatch.c to stale-body.c and compiles this file
 * around them.  A run takes a seed and asks, for
 * many random stacks, whether a word on them is a return address that a
 * call long over left there.  Each stack is a block of its own (with
 * AddressSanitizer a read outside it stops the run), its words a mix of
 * chains of frames (some that loop, leave the stack or end in a value of
 * any kind), return addresses, contexts saved by an interrupt, and
 * noise; the code is made up: a few functions, some of which make their
 * frame before anything else, with calls at known places.  The answer
 * must be the one the rules of docs/DESIGN.md 4.12 give, worked out here
 * on the words by their index; no word that is the return address of a
 * frame in the chain is left over, and kern.patch.unwind=2 calls left
 * over everything 1 does.  A failure prints the seed, the check and the
 * stack, and exits with 1.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef unsigned int u_int;
typedef unsigned long u_long;

/* -- the made-up code --------------------------------------------------- */

/* NF functions of FSIZE bytes; as in the kernel, above every stack. */
#ifdef KPB_ARM64
#define	KERNBASE	0xffff000000000000UL
#define	VM_MIN_KERNEL_ADDRESS	KERNBASE
#else
#define	KERNBASE	0xffffffff80000000UL
#endif
#define	NF		12
#define	FSIZE		0x100UL
#define	CODE_END	(KERNBASE + NF * FSIZE)
/* Calls in each function, of CALL_LEN bytes, return at CALL0 + 0x10 * k. */
#define	NCALLS		4
#define	CALL0		0x15UL
#define	CALL_LEN	5

#ifdef KPB_ARM64
/* What livepatch_md_trappc() compares with (arm64/include/armreg.h). */
#define	PSR_M_EL1t	0x00000004UL
#define	PSR_M_EL1h	0x00000005UL
#define	PSR_M_EL2t	0x00000008UL
#define	PSR_M_EL2h	0x00000009UL
#define	PSR_M_32	0x00000010UL
#define	PSR_M_MASK	0x0000000fUL
#define	PSR_T		0x00000020UL
#define	STACKALIGNBYTES	(16 - 1)
#define	PAGE_SIZE	4096
#define	PAGE_MASK	(PAGE_SIZE - 1)

/* arm64/include/frame.h */
struct trapframe {
	uint64_t	tf_sp;
	uint64_t	tf_lr;
	uint64_t	tf_elr;
	uint64_t	tf_spsr;
	uint64_t	tf_esr;
	uint64_t	tf_far;
	uint64_t	tf_x[30];
};
#define	TF_WORDS	((long)(sizeof(struct trapframe) / 8))
#define	TF_ELR		2
/* Of a hundred frames, those with room for a trap frame below them. */
#define	FAR_APART	25

/* The bits of a signature, as ADDR_MAKE_CANONICAL() puts them back. */
#define	SIGNATURE	0xff7f000000000000UL
#define	LIVEPATCH_ADDR(v)	(((v) & (1UL << 55)) != 0 ?		\
    ((uintptr_t)(v) | SIGNATURE) : ((uintptr_t)(v) & ~SIGNATURE))
#else
/* What livepatch_md_trappc() compares with (x86/include). */
#define	GSEL(s, r)	(((s) << 3) | (r))
#define	GCODE_SEL	4
#define	SEL_KPL		0
#define	PSL_RESERVED_DEFAULT	0x00000002
#define	PSL_ID		0x00200000

/* No signed addresses there (sys/livepatch.h). */
#define	LIVEPATCH_ADDR(v)	((uintptr_t)(v))
#define	FAR_APART	0
#endif

struct livepatch_range {
	uintptr_t	lo, hi;
};
static int livepatch_unwind;

static bool framed[NF];		/* makes its frame before anything else */
static int target[NF][NCALLS];	/* what a call names; -1: a pointer */

/* The call that returns at v, or -1. */
static int
call_at(uintptr_t v)
{
	uintptr_t off;

	if (v < KERNBASE || v >= CODE_END)
		return (-1);
	off = (v - KERNBASE) % FSIZE;
	if (off < CALL0 || (off - CALL0) % 0x10 != 0 ||
	    (off - CALL0) / 0x10 >= NCALLS)
		return (-1);
	return ((int)((off - CALL0) / 0x10));
}

static bool
livepatch_md_retaddr(uintptr_t v, uintptr_t lo)
{
	return (call_at(v) >= 0 && v - CALL_LEN >= lo);
}

static uintptr_t
livepatch_call_target(const struct livepatch_range *r, uintptr_t v)
{
	int f, k;

	if ((k = call_at(v)) < 0 || v - CALL_LEN < r->lo)
		return (0);
	f = (int)((v - KERNBASE) / FSIZE);
	return (target[f][k] < 0 ? 0 : KERNBASE + target[f][k] * FSIZE);
}

static uintptr_t
livepatch_func_of(uintptr_t a, size_t *size)
{
	if (size != NULL)
		*size = FSIZE;
	if (a < KERNBASE || a >= CODE_END)
		return (0);
	return (KERNBASE + (a - KERNBASE) / FSIZE * FSIZE);
}

static bool
livepatch_entry_framed(uintptr_t t)
{
	return (t >= KERNBASE && t < CODE_END && (t - KERNBASE) % FSIZE == 0 &&
	    framed[(t - KERNBASE) / FSIZE]);
}

uintptr_t livepatch_md_frame_up(uintptr_t fp, uintptr_t top);
bool livepatch_md_trappc(const uintptr_t *w, uintptr_t top);

#include "stale-body.c"

/* -- what failed --------------------------------------------------------- */

static unsigned long long seed;
static u_long ncase;
static uintptr_t *st;		/* the stack: words lo to hi */
static long nw;
static long wi;			/* the word asked about */
static uintptr_t fp;
/*
 * What the switch returns to, and where the words of the function there
 * start: behind the return address on amd64, which lies at inner, and at
 * inner on arm64, where it is not on the stack.
 */
static uintptr_t inner, swret, own;
static struct livepatch_range range;

#define	ADDR(i)	((uintptr_t)&st[i])

static void
dump(void)
{
	long i;

	fprintf(stderr, "stack %#lx-%#lx, fp %#lx, inner %#lx, switch to "
	    "%#lx, code %#lx-%#lx (patched %#lx-%#lx)\n", (u_long)ADDR(0),
	    (u_long)ADDR(nw), (u_long)fp, (u_long)inner, (u_long)swret,
	    KERNBASE, CODE_END, (u_long)range.lo, (u_long)range.hi);
	for (i = 0; i < nw; i++)
		fprintf(stderr, "  %3ld %#lx: %#018lx%s%s%s\n", i,
		    (u_long)ADDR(i), (u_long)st[i], ADDR(i) == fp ? " <- fp" :
		    "", ADDR(i) == inner ? " <- inner" : "", i == wi ?
		    " <- asked" : "");
	fprintf(stderr, "framed:");
	for (i = 0; i < NF; i++)
		fprintf(stderr, " %d", framed[i]);
	fprintf(stderr, "\n");
}

static void fail(const char *what, int line) __attribute__((noreturn));
static void
fail(const char *what, int line)
{
	fprintf(stderr, "seed %llu, case %lu, unwind %d: line %d: %s\n", seed,
	    ncase, livepatch_unwind, line, what);
	dump();
	exit(1);
}
#define	MUST(c)	((c) ? (void)0 : fail(#c, __LINE__))

static uint64_t rstate;
static uint64_t
rnd(void)
{
	uint64_t z;

	z = (rstate += 0x9e3779b97f4a7c15ULL);
	z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
	z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
	return (z ^ (z >> 31));
}

static u_long
below(u_long n)
{
	return (rnd() % n);
}

static bool
chance(u_int percent)
{
	return (below(100) < percent);
}

/* -- the rules, worked out on the words by index ------------------------- */

/* The index of an address that is a word of the stack, else -1. */
static long
index_of(uintptr_t a)
{
	if (a < ADDR(0) || a >= ADDR(nw) || (a - ADDR(0)) % sizeof(*st) != 0)
		return (-1);
	return ((long)((a - ADDR(0)) / sizeof(*st)));
}

/*
 * The frame above the frame at index c, by the frame pointer it keeps:
 * higher on the stack, with its own return address there too, which is
 * code.  -1 when there is none.
 */
static bool saved_context(long i);
static long
frame_above(long c)
{
	long up;

	up = index_of(st[c]);
	if (up <= c || up + 1 >= nw || LIVEPATCH_ADDR(st[up + 1]) < KERNBASE)
		return (-1);
#ifdef KPB_ARM64
	/* Not a frame but the end of the context an interrupt saved. */
	if (up - TF_WORDS > c && saved_context(up - TF_WORDS + TF_ELR))
		return (-1);
#endif
	return (up);
}

/*
 * What an interrupt saves: %rip, %cs of the kernel, %rflags; on arm64 the
 * stack pointer, two words behind it the program counter, at a multiple of
 * 16, and the program status, of the kernel's mode.  The stack pointer is
 * one of this stack, or below the context, where a probe has moved it to;
 * it is not known where the context would lie in the page before.
 */
static bool
saved_context(long i)
{
#ifdef KPB_ARM64
	if (ADDR(i) % 16 != 0)
		return (false);
	if (ADDR(i) % 4096 != 0 && (st[i - 2] % 16 != 0 ||
	    st[i - 2] > ADDR(nw) || st[i - 2] < ADDR(i) - 4096))
		return (false);
	return (i + 1 < nw && ((st[i + 1] & 0xf) == 4 ||
	    (st[i + 1] & 0xf) == 5 || (st[i + 1] & 0xf) == 8 ||
	    (st[i + 1] & 0xf) == 9) && (st[i + 1] >> 37) == 0 &&
	    (st[i + 1] & 0x0c0fc030) == 0);
#else
	return (i + 2 < nw && (st[i + 1] & 0xffff) == 0x20 &&
	    (st[i + 2] & 0x2) != 0 && st[i + 2] < 0x400000);
#endif
}

/* The function that called v, and whether it makes its frame first. */
static bool
framed_at(uintptr_t a)
{
	return (a >= KERNBASE && a < CODE_END &&
	    framed[(a - KERNBASE) / FSIZE]);
}

enum { NONE, FIRST, SECOND, THIRD, NREASONS };
static u_long reasons[NREASONS], slots, traps;

/* Why the word at index wi is left over (FIRST to THIRD), or NONE. */
static int
reason(int unwind)
{
	uintptr_t v, ret;
	long f, lower, upper, i;
	int k;
	bool trap;

	f = index_of(fp);
	if (unwind == 0 || f < 0)
		return (NONE);
	v = LIVEPATCH_ADDR(st[wi]);
	if (wi < f) {
		/*
		 * Below the innermost frame of a thread that is switched out:
		 * the switch returns into a function that makes its frame
		 * first, and the word lies above inner and below fp.
		 */
		k = (int)index_of(inner);
		if (unwind < 2 || inner == 0 || k < 0 || ADDR(wi) < own)
			return (NONE);
		ret = swret;
		if (call_at(ret) < 0 || !framed_at(ret - 1) ||
		    livepatch_func_of(ret - 1, NULL) > ret - CALL_LEN)
			return (NONE);
		return (THIRD);
	}
	/* The frames around the word; never a frame's own two words. */
	if (wi <= f + 1)
		return (NONE);
	lower = f;
	for (;;) {
		upper = frame_above(lower);
		if (upper < 0)
			return (NONE);		/* the chain ends below it */
		if (wi == upper + 1) {
			slots++;
			return (NONE);		/* a frame's return address */
		}
		if (wi < upper)
			break;
		lower = upper;
	}
	/* Between the two: a saved context, from the lower return address. */
	trap = false;
	for (i = lower + 1; i < upper; i++) {
		if (saved_context(i))
			trap = true;
	}
	if (trap)
		traps++;
	/* The call before the word names a function that makes its frame. */
	k = call_at(v);
	if (!trap && k >= 0 && v - CALL_LEN >= range.lo &&
	    target[(v - KERNBASE) / FSIZE][k] >= 0 &&
	    framed[target[(v - KERNBASE) / FSIZE][k]])
		return (FIRST);
	/* The lower frame was called from inside such a function. */
	if (unwind < 2)
		return (NONE);
	ret = LIVEPATCH_ADDR(st[lower + 1]);
	return (ret - 1 >= KERNBASE && ret - 1 < CODE_END &&
	    framed_at(ret - 1) ? SECOND : NONE);
}

/* -- the stacks ---------------------------------------------------------- */

static const uintptr_t odd[] = {
	0, 1, 8, 16, 0x7fffffffffffffffUL, 0x8000000000000000UL,
	(uintptr_t)-1, (uintptr_t)-8, (uintptr_t)-16, (uintptr_t)-24,
	(uintptr_t)-32, KERNBASE - 8, KERNBASE, CODE_END, 0x20, 0x246,
};

static uintptr_t
code_word(void)
{
	uintptr_t f;

	f = KERNBASE + below(NF) * FSIZE;
	if (chance(75))
		return (f + CALL0 + 0x10 * below(NCALLS));
	return (f + below(FSIZE));
}

static uintptr_t
stack_word(void)
{
	uintptr_t a;

	a = ADDR(0) + (below(nw + 4) - 2) * sizeof(*st);
	return (chance(85) ? a : a + 1 + below(7));
}

static uintptr_t
noise(void)
{
	switch (below(7)) {
	case 0:
		return (0);
	case 1:
	case 2:
		return (code_word());
	case 3:
		return (stack_word());
	case 4:
		return (odd[below(sizeof(odd) / sizeof(odd[0]))]);
	case 5:
		return (rnd());
	default:
		return (below(4096));
	}
}

static void
make_stack(void)
{
#ifdef KPB_ARM64
	static const uintptr_t flags[] = { 0x5, 0x4, 0x9, 0x60400005,
	    0x1f00c03c5UL, 0x600003c5, 0x0, 0x10, 0x25, 0x4000005,
	    0x2000000005UL };
#else
	static const uintptr_t flags[] = { 0x2, 0x202, 0x246, 0x200246,
	    0x400002, 0x200, 0x3fffff };
#endif
	long frames[16], nf, i, j;
	bool odd_too;

	nw = 2 + (long)below(chance(80) ? 24 : 120);
	/* A stack begins with a page. */
	if (posix_memalign((void **)&st, 4096, nw * sizeof(*st)) != 0)
		st = NULL;
	MUST(st != NULL);
	for (i = 0; i < nw; i++)
		st[i] = noise();
	/* Contexts saved by interrupts, some of them not quite. */
	for (j = below(3); j > 0; j--) {
		i = (long)below(nw);
		st[i] = code_word();
#ifdef KPB_ARM64
		if (i + 1 < nw)
			st[i + 1] = flags[below(sizeof(flags) /
			    sizeof(flags[0]))];
		if (i >= 2 && chance(85))
			st[i - 2] = stack_word() & ~(uintptr_t)(chance(90) ?
			    15 : 0);
#else
		if (i + 1 < nw)
			st[i + 1] = chance(80) ? 0x20 | (chance(30) ?
			    rnd() << 16 : 0) : 0x8;
		if (i + 2 < nw)
			st[i + 2] = flags[below(sizeof(flags) /
			    sizeof(flags[0]))];
#endif
	}
	/* A chain of frames upward, each a frame pointer and code above it. */
	nf = 0;
	odd_too = chance(30);
	for (i = (long)below(chance(50) ? nw : 4); i + 1 < nw && nf < 16;
	    i += 2 + (long)below(chance(50) ? 4 : 16) +
	    (chance(FAR_APART) ? 36 : 0)) {
		if (!odd_too)
			i &= ~1L;
		frames[nf++] = i;
	}
	for (j = 0; j < nf; j++) {
		if (j + 1 < nf)
			st[frames[j]] = ADDR(frames[j + 1]);
		else if (chance(50))
			st[frames[j]] = chance(50) ? ADDR(frames[below(nf)]) :
			    odd[below(sizeof(odd) / sizeof(odd[0]))];
		st[frames[j] + 1] = chance(95) ? code_word() : noise();
	}
#ifdef KPB_ARM64
	/*
	 * An interrupt: its handler's frame leads behind the context that is
	 * saved below the interrupted function's words, to what was there.
	 */
	for (j = 1; j < nf; j++) {
		i = frames[j] - TF_WORDS;
		if (i <= frames[j - 1] + 1 || !chance(30))
			continue;
		st[i + TF_ELR - 2] = chance(90) ? ADDR(frames[j] + 16 < nw ?
		    frames[j] + 16 : nw & ~1L) : noise();
		st[i + TF_ELR - 1] = code_word();
		st[i + TF_ELR] = code_word();
		st[i + TF_ELR + 1] = chance(90) ? 0x60400005 : 0;
	}
	/* Return addresses as the processor signs them. */
	for (i = 0; i < nw; i++) {
		if (st[i] >= KERNBASE && st[i] < CODE_END && chance(30))
			st[i] ^= rnd() & SIGNATURE;
	}
#endif
	if (chance(60))
		st[0] = code_word();
	fp = nf > 0 && chance(75) ? ADDR(frames[below(chance(70) ? 1 : nf)]) :
	    chance(50) ? stack_word() : noise();
	inner = chance(70) ? ADDR(0) : chance(50) ? 0 : ADDR(below(nw));
	swret = own = 0;
	if (inner != 0) {
#ifdef KPB_ARM64
		swret = chance(90) ? code_word() : LIVEPATCH_ADDR(noise());
		own = inner;
#else
		swret = st[index_of(inner)];
		own = inner + sizeof(*st);
#endif
	}
	/* The word: one near a frame, or any. */
	if (nf > 0 && chance(50))
		wi = frames[below(nf)] + (long)below(4);
	else
		wi = (long)below(nw);
	if (wi >= nw)
		wi = nw - 1;
	for (i = 0; i < NF; i++) {
		framed[i] = chance(60);
		for (j = 0; j < NCALLS; j++)
			target[i][j] = chance(30) ? -1 : (int)below(NF);
	}
	i = (long)below(NF);
	range.lo = chance(80) ? KERNBASE + i * FSIZE : KERNBASE;
	range.hi = chance(80) ? range.lo + FSIZE : CODE_END;
}

int
main(int argc, char **argv)
{
	u_long cases;
	int unwind, why[3];
	bool got[3];

	if (argc != 3) {
		fprintf(stderr, "usage: %s seed cases\n", argv[0]);
		return (2);
	}
	seed = strtoull(argv[1], NULL, 0);
	cases = strtoul(argv[2], NULL, 0);
	rstate = seed;
	/* A walk up a chain that never ends is a failure too. */
	alarm(20);
	for (ncase = 1; ncase <= cases; ncase++) {
		make_stack();
		for (unwind = 0; unwind <= 2; unwind++) {
			livepatch_unwind = unwind;
			got[unwind] = livepatch_stale(&range, ADDR(wi),
			    LIVEPATCH_ADDR(st[wi]), fp, swret, own, ADDR(0),
			    ADDR(nw));
			why[unwind] = reason(unwind);
			if (got[unwind] && why[unwind] == NONE)
				fail("left over, but by none of the three ways",
				    __LINE__);
			if (!got[unwind] && why[unwind] != NONE)
				fail(why[unwind] == FIRST ? "not left over, "
				    "though the call names a framed function" :
				    why[unwind] == SECOND ? "not left over, "
				    "though the lower frame was called from a "
				    "framed function" : "not left over, though "
				    "the switch returns into a framed function",
				    __LINE__);
		}
		MUST(!got[0]);
		MUST(!got[1] || got[2]);
		reasons[why[2]]++;
		free(st);
	}
	printf("ok cases %lu none %lu first %lu second %lu third %lu "
	    "slots %lu traps %lu\n", cases, reasons[NONE], reasons[FIRST],
	    reasons[SECOND], reasons[THIRD], slots, traps);
	return (0);
}
