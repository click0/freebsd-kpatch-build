/*
 * veto-hooks.c — a module in a patch that refuses its unload (kpatch-build)
 *
 * Built into the patch module of the set veto_tag (veto.vm).  The kernel
 * asks the modules of a file after it has told kernel/ that the file is
 * going (kld_unload_try), and tells nobody when one of them refuses:
 * this one does while debug.kpbveto is not 0.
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

static int kpbveto = 1;
SYSCTL_INT(_debug, OID_AUTO, kpbveto, CTLFLAG_RW, &kpbveto, 0,
    "The module of the patch veto_tag refuses to be unloaded");

static int
kpbveto_modevent(module_t mod __unused, int type, void *arg __unused)
{
	switch (type) {
	case MOD_LOAD:
	case MOD_UNLOAD:
		return (0);
	case MOD_QUIESCE:
		return (kpbveto != 0 ? EBUSY : 0);
	default:
		return (EOPNOTSUPP);
	}
}

static moduledata_t kpbveto_mod = {
	"kpbveto",
	kpbveto_modevent,
	NULL
};

DECLARE_MODULE(kpbveto, kpbveto_mod, SI_SUB_DRIVERS, SI_ORDER_ANY);
MODULE_VERSION(kpbveto, 1);
