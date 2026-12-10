/*
 * kpbext_a.c — test module built outside the kernel build, first file
 * (kpatch-build)
 *
 * A module of two source files for tests/realkernel/extmod.vm, built
 * the way a port builds one.  Both files have a variable kpbext_value,
 * a function kpbext_add() and a sysctl handler kpbext_show(), all
 * static.  The module has no debug information and its symbol table
 * no file names: which of two symbols of a name belongs to which
 * source file only the objects next to the module tell.
 *
 *	debug.kpbext.a		1 + a_value		(11)
 *	debug.kpbext.b		2 + b_value + 30	(52)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.2.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/module.h>
#include <sys/sysctl.h>

#include "kpbext.h"

SYSCTL_NODE(_debug, OID_AUTO, kpbext, CTLFLAG_RD | CTLFLAG_MPSAFE, 0,
    "kpatch-build test module, built outside the kernel build");

static int kpbext_value = 10;
SYSCTL_INT(_debug_kpbext, OID_AUTO, a_value, CTLFLAG_RW, &kpbext_value, 0,
    "kpbext_value of the first file");

int
kpbext_scale(int v)
{

	return (v * 10);
}

static __noinline int
kpbext_add(int v)
{

	return (v + kpbext_value);
}

static int
kpbext_show(SYSCTL_HANDLER_ARGS)
{
	int v;

	v = kpbext_add(1);
	return (sysctl_handle_int(oidp, &v, 0, req));
}
SYSCTL_PROC(_debug_kpbext, OID_AUTO, a,
    CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbext_show, "I",
    "what the first file computes");

static int
kpbext_modevent(module_t mod, int what, void *arg)
{

	switch (what) {
	case MOD_LOAD:
	case MOD_QUIESCE:
	case MOD_UNLOAD:
		return (0);
	default:
		return (EOPNOTSUPP);
	}
}

static moduledata_t kpbext_mod = {
	"kpbext",
	kpbext_modevent,
	NULL
};
DECLARE_MODULE(kpbext, kpbext_mod, SI_SUB_DRIVERS, SI_ORDER_ANY);
MODULE_VERSION(kpbext, 1);
