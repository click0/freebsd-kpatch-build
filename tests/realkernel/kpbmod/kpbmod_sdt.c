/*
 * kpbmod_sdt.c — test module, DTrace SDT probes of its own (kpatch-build)
 *
 * For tests/realkernel/dtrace.vm.  The module defines two probes, which
 * come and go with it:
 *
 *	kpbmod:::enter	at the start of kpbmod_sdt_enter(), in the bytes
 *			where a patch puts its jump, and nowhere else
 *	kpbmod:::odd	in kpbmod_sdt_step() for an odd number, and in
 *			kpbmod_sdt_other() for every one
 *
 * A write of N to debug.kpbmod.sdt calls the three functions, so it fires
 * enter once and odd twice for an odd N, once for an even one.
 * debug.kpbmod.sdt_calls counts the calls of kpbmod_sdt_enter(), and
 * debug.kpbmod.sdt_last is what kpbmod_sdt_step() returned, N + 1.  The
 * patch module-sdt.patch changes these two: it counts 1000 for a call and
 * returns N + 1001.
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
#include <sys/sdt.h>
#include <sys/sysctl.h>

#include "kpbmod.h"

SDT_PROVIDER_DEFINE(kpbmod);
SDT_PROBE_DEFINE0(kpbmod, , , enter);
SDT_PROBE_DEFINE1(kpbmod, , , odd, "int");

static int kpbmod_sdt_last;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, sdt_last, CTLFLAG_RD, &kpbmod_sdt_last,
    0, "what kpbmod_sdt_step() returned last");
static int kpbmod_sdt_calls;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, sdt_calls, CTLFLAG_RD, &kpbmod_sdt_calls,
    0, "calls of kpbmod_sdt_enter()");
static int kpbmod_sdt_sum;

/* Nothing before the probe, and nothing that is kept over its call. */
static __noinline void
kpbmod_sdt_enter(void)
{

	SDT_PROBE0(kpbmod, , , enter);
	kpbmod_sdt_calls += 1;
}

static __noinline int
kpbmod_sdt_step(int v)
{

	kpbmod_sdt_sum += v;
	if ((v & 1) != 0)
		SDT_PROBE1(kpbmod, , , odd, v);
	return (v + 1);
}

static __noinline void
kpbmod_sdt_other(int v)
{

	kpbmod_sdt_sum -= v;
	SDT_PROBE1(kpbmod, , , odd, v);
}

static int
kpbmod_sdt_sysctl(SYSCTL_HANDLER_ARGS)
{
	int error, v;

	v = kpbmod_sdt_sum;
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	kpbmod_sdt_enter();
	kpbmod_sdt_last = kpbmod_sdt_step(v);
	kpbmod_sdt_other(v);
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, sdt,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_sdt_sysctl,
    "I", "pass the two probes with this number");
