/*
 * veto-hooks.c — modules in a patch that refuse its unload (kpatch-build)
 *
 * Built into the patch modules of the sets veto_tag (veto.vm) and
 * priv_veto (dtrace.vm).  The kernel asks the modules of a file after it
 * has asked the handlers of kld_unload_try, where kernel/ has agreed
 * already.  Who refuses, by debug.kpbveto:
 *
 *	0	nobody
 *	1	the first module, asked whether it can go (MOD_QUIESCE)
 *	2	the first module, told to go (MOD_UNLOAD)
 *	3	the second module, told to go, when the first is gone
 *
 * The modules of a file go in the reverse order of their start, so the
 * first to go is the one with the later SI_ORDER_*.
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

static int kpbveto = 1;
SYSCTL_INT(_debug, OID_AUTO, kpbveto, CTLFLAG_RW, &kpbveto, 0,
    "Who refuses the unload of the patch");

static int
kpbveto_modevent(module_t mod __unused, int type, void *arg __unused)
{
	switch (type) {
	case MOD_LOAD:
		return (0);
	case MOD_QUIESCE:
		return (kpbveto == 1 ? EBUSY : 0);
	case MOD_UNLOAD:
		return (kpbveto == 2 ? EBUSY : 0);
	default:
		return (EOPNOTSUPP);
	}
}

static int
kpbveto_last_modevent(module_t mod __unused, int type, void *arg __unused)
{
	switch (type) {
	case MOD_LOAD:
	case MOD_QUIESCE:
		return (0);
	case MOD_UNLOAD:
		return (kpbveto == 3 ? EBUSY : 0);
	default:
		return (EOPNOTSUPP);
	}
}

static moduledata_t kpbveto_mod = {
	"kpbveto",
	kpbveto_modevent,
	NULL
};

static moduledata_t kpbveto_last_mod = {
	"kpbveto_last",
	kpbveto_last_modevent,
	NULL
};

DECLARE_MODULE(kpbveto, kpbveto_mod, SI_SUB_DRIVERS, SI_ORDER_ANY);
MODULE_VERSION(kpbveto, 1);
DECLARE_MODULE(kpbveto_last, kpbveto_last_mod, SI_SUB_DRIVERS,
    SI_ORDER_FIRST);
