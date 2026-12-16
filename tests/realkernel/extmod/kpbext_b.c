/*
 * kpbext_b.c — test module built outside the kernel build, second file
 * (kpatch-build)
 *
 * The same static names as in kpbext_a.c, with other values; see there.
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

#include "kpbext.h"

static int kpbext_value = 20;
SYSCTL_INT(_debug_kpbext, OID_AUTO, b_value, CTLFLAG_RW, &kpbext_value, 0,
    "kpbext_value of the second file");

static __noinline int
kpbext_add(int v)
{

	return (v + kpbext_value);
}

static int
kpbext_show(SYSCTL_HANDLER_ARGS)
{
	int v;

	v = kpbext_add(2) + kpbext_scale(3);
	return (sysctl_handle_int(oidp, &v, 0, req));
}
SYSCTL_PROC(_debug_kpbext, OID_AUTO, b,
    CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbext_show, "I",
    "what the second file computes");
