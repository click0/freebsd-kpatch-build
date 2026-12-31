/*
 * kpbmod_keep.c — test module, objects whose structure a patch extends (kpatch-build)
 *
 * For tests/realkernel/keep.vm.  Five objects of struct kpbmod_keep: one in
 * the module's data, one inside a structure from malloc(9), two in an array
 * there, and one from a UMA zone.  The patches are built with
 * --keep-layout kpbmod_keep.
 *
 * A file of its own, like kpbmod_nmi.c.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/lock.h>
#include <sys/malloc.h>
#include <sys/sbuf.h>
#include <sys/sx.h>
#include <sys/sysctl.h>

#include <vm/uma.h>

#include "kpbmod.h"
#include "kpbmod_keep.h"

/*
 *	debug.kpbmod.keep	8 8 8 8 8	what was added to each object
 *				8/1=3 ... all 4	module-keep.patch: how often,
 *				and what last; the sum of four objects
 *				8/1=3<3 ...	module-keep-two.patch: and
 *				the most at once
 *	debug.kpbmod.keep_add	a write of N adds N to every object
 *	debug.kpbmod.keep_renew	a write frees the four objects that are not
 *				in the module's data, and makes them again
 */
#define	KPBMOD_KEEP_ALL	5

static MALLOC_DEFINE(M_KPBMODKEEP, "kpbmodkeep", "objects of kpbmod_keep.c");
static uma_zone_t kpbmod_keep_zone;
static struct sx kpbmod_keep_lock;
SX_SYSINIT(kpbmod_keep, &kpbmod_keep_lock, "kpbmod keep");

/* Not static: clang would make two variables of it, one for each member. */
struct kpbmod_keep kpbmod_keep_fixed;
static struct kpbmod_shelf *kpbmod_keep_shelf;
static struct kpbmod_keep *kpbmod_keep_item;

static struct kpbmod_keep *
kpbmod_keep_get(int i)
{

	switch (i) {
	case 0:
		return (&kpbmod_keep_fixed);
	case 1:
		return (&kpbmod_keep_shelf->s_in);
	case 2:
	case 3:
		return (&kpbmod_keep_shelf->s_all[i - 2]);
	default:
		return (kpbmod_keep_item);
	}
}

static void
kpbmod_keep_make(void)
{
	int i;

	kpbmod_keep_shelf = malloc(sizeof(*kpbmod_keep_shelf), M_KPBMODKEEP,
	    M_WAITOK | M_ZERO);
	kpbmod_keep_item = uma_zalloc(kpbmod_keep_zone, M_WAITOK | M_ZERO);
	for (i = 0; i < KPBMOD_KEEP_ALL; i++)
		kpbmod_keep_get(i)->k_id = i;
}

static void
kpbmod_keep_free(void)
{

	free(kpbmod_keep_shelf, M_KPBMODKEEP);
	uma_zfree(kpbmod_keep_zone, kpbmod_keep_item);
}

static void
kpbmod_keep_init(void *arg __unused)
{

	kpbmod_keep_zone = uma_zcreate("kpbmod keep",
	    sizeof(struct kpbmod_keep), NULL, NULL, NULL, NULL,
	    UMA_ALIGN_PTR, 0);
	kpbmod_keep_make();
}
SYSINIT(kpbmod_keep, SI_SUB_DRIVERS, SI_ORDER_ANY, kpbmod_keep_init, NULL);

static void
kpbmod_keep_fini(void *arg __unused)
{

	kpbmod_keep_free();
	uma_zdestroy(kpbmod_keep_zone);
}
SYSUNINIT(kpbmod_keep, SI_SUB_DRIVERS, SI_ORDER_ANY, kpbmod_keep_fini, NULL);

static int
kpbmod_keep_show(SYSCTL_HANDLER_ARGS)
{
	struct kpbmod_keep *k;
	struct sbuf sb;
	char buf[160];
	int i;

	sbuf_new(&sb, buf, sizeof(buf), SBUF_FIXEDLEN);
	sx_slock(&kpbmod_keep_lock);
	for (i = 0; i < KPBMOD_KEEP_ALL; i++) {
		k = kpbmod_keep_get(i);
		sbuf_printf(&sb, "%s%d", i == 0 ? "" : " ", k->k_sum);
	}
	sx_sunlock(&kpbmod_keep_lock);
	sbuf_finish(&sb);
	return (sysctl_handle_string(oidp, buf, sizeof(buf), req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, keep,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_keep_show,
    "A", "what the objects of kpbmod_keep.c hold");

static int
kpbmod_keep_add(SYSCTL_HANDLER_ARGS)
{
	int error, i, v;

	v = 0;
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	sx_xlock(&kpbmod_keep_lock);
	for (i = 0; i < KPBMOD_KEEP_ALL; i++)
		kpbmod_keep_one(kpbmod_keep_get(i), v);
	sx_xunlock(&kpbmod_keep_lock);
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, keep_add,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_keep_add,
    "I", "a write adds to every object");

static int
kpbmod_keep_renew(SYSCTL_HANDLER_ARGS)
{
	int error, v;

	v = 0;
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	sx_xlock(&kpbmod_keep_lock);
	kpbmod_keep_free();
	kpbmod_keep_make();
	sx_xunlock(&kpbmod_keep_lock);
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, keep_renew,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_keep_renew,
    "I", "a write frees the objects and makes them again");
