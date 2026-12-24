/*
 * kpbuse.c — test module that depends on another one (kpatch-build)
 *
 * It takes kpbmod_scale() from kpbmod.ko, as alias_smedia.ko takes
 * functions from libalias.ko: the kernel loads kpbmod.ko with it.  The
 * patch of tests/realkernel/twomodules.vm (module-use.patch) makes it
 * read a variable of kpbmod.ko, too, which it had nothing to do with.
 *
 *	debug.kpbuse		3 + 10 * 4		(43)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.3.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/module.h>
#include <sys/sysctl.h>

#include "kpbmod.h"

static int
kpbuse_show(SYSCTL_HANDLER_ARGS)
{
	int v;

	v = 3 + kpbmod_scale(4);
	return (sysctl_handle_int(oidp, &v, 0, req));
}
SYSCTL_PROC(_debug, OID_AUTO, kpbuse,
    CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbuse_show, "I",
    "what the module computes with a function of kpbmod.ko");

static int
kpbuse_modevent(module_t mod, int what, void *arg)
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

static moduledata_t kpbuse_mod = {
	"kpbuse",
	kpbuse_modevent,
	NULL
};
DECLARE_MODULE(kpbuse, kpbuse_mod, SI_SUB_DRIVERS, SI_ORDER_ANY);
MODULE_DEPEND(kpbuse, kpbmod, 1, 1, 1);
MODULE_VERSION(kpbuse, 1);
