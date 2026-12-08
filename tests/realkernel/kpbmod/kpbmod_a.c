/*
 * kpbmod_a.c — test module, first file (kpatch-build)
 *
 * A module of two source files for tests/realkernel/twomodules.vm.  Both
 * files have a variable kpbmod_value, a function kpbmod_add() and a
 * sysctl handler kpbmod_show(), all static: in the linked module each
 * name is there twice, and a live patch has to reach the right one by
 * its position.  kpbmod_scale() is a global of this object that the
 * build makes local, as it does with every symbol a module does not
 * export.
 *
 *	debug.kpbmod.a		1 + a_value		(101)
 *	debug.kpbmod.b		2 + b_value + 30	(232)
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

#include "kpbmod.h"

SYSCTL_NODE(_debug, OID_AUTO, kpbmod, CTLFLAG_RD | CTLFLAG_MPSAFE, 0,
    "kpatch-build test module");

static int kpbmod_value = 100;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, a_value, CTLFLAG_RW, &kpbmod_value, 0,
    "kpbmod_value of the first file");

int
kpbmod_scale(int v)
{

	return (v * 10);
}

static __noinline int
kpbmod_add(int v)
{

	return (v + kpbmod_value);
}

static int
kpbmod_show(SYSCTL_HANDLER_ARGS)
{
	int v;

	v = kpbmod_add(1);
	return (sysctl_handle_int(oidp, &v, 0, req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, a,
    CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_show, "I",
    "what the first file computes");

static int
kpbmod_modevent(module_t mod, int what, void *arg)
{

	switch (what) {
	case MOD_LOAD:
	case MOD_UNLOAD:
		return (0);
	default:
		return (EOPNOTSUPP);
	}
}

static moduledata_t kpbmod_mod = {
	"kpbmod",
	kpbmod_modevent,
	NULL
};
DECLARE_MODULE(kpbmod, kpbmod_mod, SI_SUB_DRIVERS, SI_ORDER_ANY);
MODULE_VERSION(kpbmod, 1);
