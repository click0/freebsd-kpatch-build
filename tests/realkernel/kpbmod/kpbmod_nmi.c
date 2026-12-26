/*
 * kpbmod_nmi.c — test module, a handler of NMIs (kpatch-build)
 *
 * For tests/realkernel/nmi.vm: a write of 1 to debug.kpbmod.nmi makes
 * the module take every NMI that nobody before it took, a write of 0
 * ends that.  The handler calls kpbmod_nmi_step(), which a live patch
 * can change, and that counts into debug.kpbmod.nmis.  With it the
 * NMIs of the test do not get to the kernel's own last resort, which
 * writes a line to the log for each.
 *
 * FreeBSD 14 has no list of handlers.  There it is hwpmc(4)'s place that
 * the module takes, for the time without it: every NMI that does not stop
 * the CPU for another one goes there.
 *
 * A file of its own, so that the lines of the other two, which the
 * patches for them name, stay where they are.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.3.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/sysctl.h>
#if __FreeBSD_version < 1500000
#include <sys/smp.h>
#include <sys/pmckern.h>
#endif

#include <machine/atomic.h>
#include <machine/frame.h>
#include <x86/x86_var.h>

#include "kpbmod.h"

static u_long kpbmod_nmis;	/* what kpbmod_nmi_step() counted */
SYSCTL_ULONG(_debug_kpbmod, OID_AUTO, nmis, CTLFLAG_RD, &kpbmod_nmis, 0,
    "what the handler of NMIs counted");

static int kpbmod_nmi_on;	/* the handler is registered */

static __noinline void
kpbmod_nmi_step(void)
{

	atomic_add_long(&kpbmod_nmis, 1);
}

static int
kpbmod_nmi(struct trapframe *frame __unused)
{

	kpbmod_nmi_step();
	return (1);
}

static void
kpbmod_nmi_take(bool on)
{

#if __FreeBSD_version >= 1500000
	if (on)
		nmi_register_handler(kpbmod_nmi);
	else
		nmi_remove_handler(kpbmod_nmi);
#else
	atomic_store_rel_ptr((uintptr_t *)&pmc_intr,
	    (uintptr_t)(on ? kpbmod_nmi : NULL));
	/* No CPU is in the handler once it has been here. */
	smp_rendezvous(smp_no_rendezvous_barrier, NULL,
	    smp_no_rendezvous_barrier, NULL);
#endif
}

static int
kpbmod_nmi_set(SYSCTL_HANDLER_ARGS)
{
	int error, v;

	v = kpbmod_nmi_on;
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	v = (v != 0);
	if (v != kpbmod_nmi_on) {
		kpbmod_nmi_take(v != 0);
		kpbmod_nmi_on = v;
	}
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, nmi,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_NEEDGIANT, NULL, 0, kpbmod_nmi_set,
    "I", "1: the module takes the NMIs that nobody else took");

/* The module does not go with its handler registered. */
static void
kpbmod_nmi_fini(void *arg __unused)
{

	if (kpbmod_nmi_on != 0) {
		kpbmod_nmi_take(false);
		kpbmod_nmi_on = 0;
	}
}
SYSUNINIT(kpbmod_nmi, SI_SUB_DRIVERS, SI_ORDER_ANY, kpbmod_nmi_fini, NULL);
