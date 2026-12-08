/*
 * kpbmod_b.c — test module, second file (kpatch-build)
 *
 * The same static names as in kpbmod_a.c, with other values; see there.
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

#include "kpbmod.h"

static int kpbmod_value = 200;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, b_value, CTLFLAG_RW, &kpbmod_value, 0,
    "kpbmod_value of the second file");

static __noinline int
kpbmod_add(int v)
{

	return (v + kpbmod_value);
}

static int
kpbmod_show(SYSCTL_HANDLER_ARGS)
{
	int v;

	v = kpbmod_add(2) + kpbmod_scale(3);
	return (sysctl_handle_int(oidp, &v, 0, req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, b,
    CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_show, "I",
    "what the second file computes");
