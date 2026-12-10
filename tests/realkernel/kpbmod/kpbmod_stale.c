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
 * A file of its own, like kpbmod_nmi.c.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.2.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/sysctl.h>

#include <machine/atomic.h>

#include "kpbmod.h"

#define	KPBMOD_STALE_PAD	64	/* above the call in _work() */
#define	KPBMOD_STALE_BUF	512	/* over its place in _wait() */
/* The compiler keeps a buffer as large as it is declared, and unwritten. */
#define	KPBMOD_KEEP(buf)	__asm __volatile("" : : "r" (buf) : "memory")

static int kpbmod_stale_n;	/* threads asleep in kpbmod_stale_wait() */
static int kpbmod_stale_gen;	/* a write of 0 moves it on */
static int kpbmod_stale_last;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, stale_last, CTLFLAG_RD,
    &kpbmod_stale_last, 0, "what kpbmod_stale_work() returned last");

static __noinline int
kpbmod_stale_leaf(int v)
{

	return (2 * v);
}

static __noinline int
kpbmod_stale_work(int v)
{
	char pad[KPBMOD_STALE_PAD];

	pad[0] = 1;
	KPBMOD_KEEP(pad);
	return (kpbmod_stale_leaf(v) + v + pad[0]);
}

static __noinline int
kpbmod_stale_wait(void)
{
	char buf[KPBMOD_STALE_BUF];
	int error, gen;

	buf[0] = 0;		/* and no other byte of it */
	KPBMOD_KEEP(buf);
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

static int
kpbmod_stale(SYSCTL_HANDLER_ARGS)
{
	int error, v;

	v = atomic_load_int(&kpbmod_stale_n);
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (v == 0) {
		atomic_add_int(&kpbmod_stale_gen, 1);
		wakeup(&kpbmod_stale_gen);
		return (0);
	}
	atomic_store_int(&kpbmod_stale_last, kpbmod_stale_work(v));
	return (kpbmod_stale_wait());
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
