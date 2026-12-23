/*
 * kpbmod_stale.c — test module, a return address left over on a stack
 * (kpatch-build)
 *
 * For tests/realkernel/stale.vm.  A write of a non-zero value to
 * debug.kpbmod.stale calls kpbmod_stale_work(), which calls
 * kpbmod_stale_leaf() from under a small buffer of its own, and then
 * sleeps in kpbmod_stale_wait(), whose large buffer, never written, lies
 * over the place of that call's return address.  So the sleeper has an
 * address inside kpbmod_stale_work() on its stack and is not in that
 * function.  A write of 0 wakes the sleepers; a read gives their number.
 * debug.kpbmod.stale_last is what kpbmod_stale_work() returned last:
 *
 *	debug.kpbmod.stale=N	stale_last = 3 * N + 1
 *
 * What the stack held before is cleared first, so that the buffer keeps
 * that one address and nothing an interrupt left there, and the sleeper
 * is made again if one came after (debug.kpbmod.stale_again).  The next
 * sleeper can be made harder to tell (debug.kpbmod.stale_mode): with 1
 * its buffer holds what reads as a context saved by an interrupt, with 2
 * the call was made through a pointer.  With 4 it calls
 * kpbmod_stale_kern() instead, and that priv_check_cred() of the kernel:
 * the address left over is one of the kernel then, and this module is
 * one that the patch for it does not change.  With 8 it sleeps under a
 * frame pointer of -8, as a program's %rbp may be (kpbmod_stale_badfp()).
 *
 * A file of its own, like kpbmod_nmi.c.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.3.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/priv.h>
#include <sys/proc.h>
#include <sys/sysctl.h>

#include <machine/atomic.h>
#ifdef __aarch64__
#include <machine/armreg.h>
#include <machine/cpufunc.h>
#include <machine/vmparam.h>
#else
#include <machine/psl.h>
#include <machine/segments.h>
#endif

#include "kpbmod.h"

#define	KPBMOD_STALE_PAD	64	/* above the call in _work() */
#define	KPBMOD_STALE_BUF	512	/* over its place in _wait() */
#define	KPBMOD_STALE_DEEP	1024	/* cleared below the handler */
#define	KPBMOD_STALE_SAVED	1	/* stale_mode: a saved context */
#define	KPBMOD_STALE_PTR	2	/* stale_mode: a call by pointer */
#define	KPBMOD_STALE_KERN	4	/* stale_mode: of the kernel's code */
#define	KPBMOD_STALE_FP		8	/* stale_mode: a program's %rbp */
#define	KPBMOD_STALE_AGAIN	(-64)	/* from _wait(): make the sleeper again */
#define	KPBMOD_STALE_TRIES	100
/* The compiler keeps a buffer as large as it is declared, and unwritten. */
#define	KPBMOD_KEEP(buf)	__asm __volatile("" : : "r" (buf) : "memory")
/* A return address on a stack may be signed on arm64. */
#ifdef __aarch64__
#define	KPBMOD_ADDR(v)	ADDR_MAKE_CANONICAL((uintptr_t)(v))
#else
#define	KPBMOD_ADDR(v)	((uintptr_t)(v))
#endif

static int kpbmod_stale_n;	/* threads asleep in kpbmod_stale_wait() */
static int kpbmod_stale_gen;	/* a write of 0 moves it on */
static int kpbmod_stale_last;
static int kpbmod_stale_mode;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, stale_mode, CTLFLAG_RW,
    &kpbmod_stale_mode, 0,
    "the next sleeper: 1 with a saved context in its buffer, 2 after a "
    "call through a pointer, 4 of a function of the kernel, 8 under a "
    "frame with a frame pointer of -8");
SYSCTL_INT(_debug_kpbmod, OID_AUTO, stale_last, CTLFLAG_RD,
    &kpbmod_stale_last, 0, "what kpbmod_stale_work() returned last");
static int kpbmod_stale_again;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, stale_again, CTLFLAG_RD,
    &kpbmod_stale_again, 0,
    "sleepers made again: an interrupt had written where they would sleep");

static uintptr_t kpbmod_stale_ret;	/* where the leaf returns to */
static uintptr_t kpbmod_stale_low;	/* and its frame */

static __noinline int
kpbmod_stale_leaf(int v)
{

	kpbmod_stale_ret = KPBMOD_ADDR(__builtin_return_address(0));
	kpbmod_stale_low = (uintptr_t)__builtin_frame_address(0);
	return (2 * v);
}

static int (*volatile kpbmod_stale_fn)(int) = kpbmod_stale_leaf;

static __noinline int
kpbmod_stale_work(int v)
{
	char pad[KPBMOD_STALE_PAD];

	pad[0] = 1;
	KPBMOD_KEEP(pad);
	if ((atomic_load_int(&kpbmod_stale_mode) & KPBMOD_STALE_PTR) != 0)
		return (kpbmod_stale_fn(v) + v + pad[0]);
	return (kpbmod_stale_leaf(v) + v + pad[0]);
}

/* What earlier calls and interrupts left where the next two will be. */
static __noinline void
kpbmod_stale_clear(void)
{
	char deep[KPBMOD_STALE_DEEP];

	explicit_bzero(deep, sizeof(deep));
	KPBMOD_KEEP(deep);
}

/* The words at the low end of its buffer that _wait() may write. */
#ifdef __aarch64__
#define	KPBMOD_STALE_WORDS	6
#else
#define	KPBMOD_STALE_WORDS	3
#endif

/*
 * Whether the buffer of kpbmod_stale_wait() holds what the calls left
 * there and nothing else: the leaf's return address, and nothing below
 * the leaf's frame but the words _wait() writes at the low end.  Not
 * known of a function of the kernel, and not looked at under a frame
 * pointer of -8, whose sleeper keeps its word itself.
 */
static bool
kpbmod_stale_intact(const char *buf)
{
	const uintptr_t *slot, *w;

	if ((atomic_load_int(&kpbmod_stale_mode) &
	    (KPBMOD_STALE_KERN | KPBMOD_STALE_FP)) != 0)
		return (true);
	slot = (const uintptr_t *)kpbmod_stale_low + 1;
	if ((const char *)slot < buf ||
	    (const char *)(slot + 1) > buf + KPBMOD_STALE_BUF)
		return (true);	/* not under the buffer: stale.vm says so */
	if (KPBMOD_ADDR(*slot) != kpbmod_stale_ret)
		return (false);
	for (w = (const uintptr_t *)roundup2((uintptr_t)buf, sizeof(*w)) +
	    KPBMOD_STALE_WORDS; w < slot - 1; w++)
		if (*w != 0)
			return (false);
	return (true);
}

static __noinline int
kpbmod_stale_wait(void)
{
	char buf[KPBMOD_STALE_BUF];
	uintptr_t *saved;
	int error, gen;

	buf[0] = 0;		/* and no other byte of it */
	if ((atomic_load_int(&kpbmod_stale_mode) & KPBMOD_STALE_SAVED) != 0) {
		/*
		 * But for these, at its low end, far from the address:
		 * the words an interrupt of kernel code pushes first
		 * (%rip, %cs, %rflags; on arm64 the stack pointer, x30,
		 * the program counter and the program status).
		 */
#ifdef __aarch64__
		saved = (uintptr_t *)roundup2((uintptr_t)buf + 1,
		    2 * sizeof(uintptr_t));
		saved[0] = (uintptr_t)saved;
		saved[1] = saved[2] = 0;
		saved[3] = PSR_M_EL1h;
#else
		saved = (uintptr_t *)roundup2((uintptr_t)buf,
		    sizeof(uintptr_t));
		saved[0] = 0;
		saved[1] = GSEL(GCODE_SEL, SEL_KPL);
		saved[2] = PSL_KERNEL | PSL_I;
#endif
	}
	KPBMOD_KEEP(buf);
	if (!kpbmod_stale_intact(buf))
		return (KPBMOD_STALE_AGAIN);
	error = buf[0];
	gen = atomic_load_int(&kpbmod_stale_gen);
	atomic_add_int(&kpbmod_stale_n, 1);
	while (error == 0 && atomic_load_int(&kpbmod_stale_gen) == gen) {
		error = tsleep(&kpbmod_stale_gen, PCATCH, "kpbstl", hz / 10);
		if (error == EWOULDBLOCK)
			error = 0;
	}
	atomic_subtract_int(&kpbmod_stale_n, 1);
	return (error);
}

/*
 * fn() called with -8 in %rbp: so the code that enters the kernel from
 * user mode calls the first function, with the %rbp of the program,
 * which may be anything.  fn() keeps that as the frame of its caller,
 * and the word w lies just above fn's frame, where the frame pointers
 * reach no further.
 */
int	kpbmod_stale_badfp(int (*fn)(void), uintptr_t w);
#ifdef __aarch64__
__asm__(
"	.text\n"
"	.globl	kpbmod_stale_badfp\n"
"	.type	kpbmod_stale_badfp,%function\n"
"	.p2align 2\n"
"kpbmod_stale_badfp:\n"
"	sub	sp, sp, #32\n"
"	stp	x19, x30, [sp, #16]\n"
"	str	x1, [sp]\n"
"	mov	x19, x29\n"
"	mov	x29, #-8\n"
"	blr	x0\n"
"	mov	x29, x19\n"
"	ldp	x19, x30, [sp, #16]\n"
"	add	sp, sp, #32\n"
"	ret\n"
"	.size	kpbmod_stale_badfp,.-kpbmod_stale_badfp\n");
#else
__asm__(
"	.text\n"
"	.globl	kpbmod_stale_badfp\n"
"	.type	kpbmod_stale_badfp,@function\n"
"	.p2align 4\n"
"kpbmod_stale_badfp:\n"
"	pushq	%rbp\n"
"	movq	%rsp,%rbp\n"
"	pushq	%rbx\n"
"	pushq	%rsi\n"
"	movq	%rbp,%rbx\n"
"	movq	$-8,%rbp\n"
"	callq	*%rdi\n"
"	movq	%rbx,%rbp\n"
"	addq	$8,%rsp\n"
"	popq	%rbx\n"
"	popq	%rbp\n"
"	retq\n"
"	.size	kpbmod_stale_badfp,.-kpbmod_stale_badfp\n");
#endif

/*
 * In the place of kpbmod_stale_work(), with the same answer: a function
 * of the kernel, which calls others from under this one's small buffer.
 */
static __noinline int
kpbmod_stale_kern(int v)
{
	char pad[KPBMOD_STALE_PAD];

	pad[0] = 1;
	KPBMOD_KEEP(pad);
	return (priv_check(curthread, PRIV_MSGBUF) + 3 * v + pad[0]);
}

static int
kpbmod_stale(SYSCTL_HANDLER_ARGS)
{
	int error, tries, v, w;

	v = atomic_load_int(&kpbmod_stale_n);
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (v == 0) {
		atomic_add_int(&kpbmod_stale_gen, 1);
		wakeup(&kpbmod_stale_gen);
		return (0);
	}
	for (tries = 0;; tries++) {
		kpbmod_stale_clear();
		if ((atomic_load_int(&kpbmod_stale_mode) &
		    KPBMOD_STALE_KERN) != 0)
			w = kpbmod_stale_kern(v);
		else
			w = kpbmod_stale_work(v);
		atomic_store_int(&kpbmod_stale_last, w);
		if ((atomic_load_int(&kpbmod_stale_mode) &
		    KPBMOD_STALE_FP) != 0)
			return (kpbmod_stale_badfp(kpbmod_stale_wait,
			    kpbmod_stale_ret));
		error = kpbmod_stale_wait();
		if (error != KPBMOD_STALE_AGAIN)
			return (error);
		atomic_add_int(&kpbmod_stale_again, 1);
		if (tries == KPBMOD_STALE_TRIES)
			return (EAGAIN);
	}
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, stale,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_stale, "I",
    "a write sleeps with an address of a function it has left on its stack");

/* The module does not go from under its sleepers. */
static void
kpbmod_stale_fini(void *arg __unused)
{

	atomic_add_int(&kpbmod_stale_gen, 1);
	wakeup(&kpbmod_stale_gen);
	while (atomic_load_int(&kpbmod_stale_n) != 0)
		pause("kpbstl", 1);
}
SYSUNINIT(kpbmod_stale, SI_SUB_DRIVERS, SI_ORDER_ANY, kpbmod_stale_fini,
    NULL);
