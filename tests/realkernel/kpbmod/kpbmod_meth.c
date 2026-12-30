/*
 * kpbmod_meth.c — test module, classes of kobj(9) that a patch gives other
 * methods (kpatch-build)
 *
 * For tests/realkernel/methods.vm.  Two classes with the methods of
 * kpbmod_if.m, of which the second inherits from the first, and an object of
 * each.  A class keeps where it has found a method, so the sysctls ask for
 * every one of them before and after a switch.
 *
 * A file of its own, like kpbmod_nmi.c.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.4.2
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/kobj.h>
#include <sys/lock.h>
#include <sys/malloc.h>
#include <sys/mutex.h>
#include <sys/proc.h>
#include <sys/sysctl.h>

#include <machine/atomic.h>

#include "kpbmod.h"
#include "kpbmod_if.h"

/*
 *	debug.kpbmod.methods
 *				base 11 20 -10 sub 12 20 -10
 *	  module-methods.patch	base 11 -10 1000 sub 12 -10 1000
 *	  module-methods-two.patch
 *				methods base 110 20 1000 sub 12 20 1000
 *	debug.kpbmod.methods_run
 *				a write of N looks for a method in both
 *				classes N times, past what they keep
 *	debug.kpbmod.methods_hold
 *				a write of 1 looks for the third method and
 *				calls it after a write of 0; a read gives the
 *				number of threads asleep
 */
static int
kpbmod_meth_plain(kobj_t obj __unused, int v)
{

	return (v + 1);
}

static int
kpbmod_meth_other(kobj_t obj __unused, int v)
{

	return (v + 2);
}

static int
kpbmod_meth_twice(kobj_t obj __unused, int v)
{

	return (2 * v);
}

static kobj_method_t kpbmod_base_methods[] = {
	KOBJMETHOD(kpbmod_plain,	kpbmod_meth_plain),
	KOBJMETHOD(kpbmod_twice,	kpbmod_meth_twice),
	KOBJMETHOD_END
};
DEFINE_CLASS_0(kpbmod_base, kpbmod_base_class, kpbmod_base_methods,
    sizeof(struct kobj));

static kobj_method_t kpbmod_sub_methods[] = {
	KOBJMETHOD(kpbmod_plain,	kpbmod_meth_other),
	KOBJMETHOD_END
};
DEFINE_CLASS_1(kpbmod_sub, kpbmod_sub_class, kpbmod_sub_methods,
    sizeof(struct kobj), kpbmod_base_class);

static kobj_t kpbmod_objs[2];
static struct mtx kpbmod_meth_mtx;
MTX_SYSINIT(kpbmod_meth, &kpbmod_meth_mtx, "kpbmod methods", MTX_DEF);

static void
kpbmod_meth_init(void *arg __unused)
{

	kpbmod_objs[0] = kobj_create(&kpbmod_base_class, M_TEMP, M_WAITOK);
	kpbmod_objs[1] = kobj_create(&kpbmod_sub_class, M_TEMP, M_WAITOK);
}
SYSINIT(kpbmod_meth, SI_SUB_KLD, SI_ORDER_ANY, kpbmod_meth_init, NULL);

static void
kpbmod_meth_fini(void *arg __unused)
{

	kobj_delete(kpbmod_objs[0], M_TEMP);
	kobj_delete(kpbmod_objs[1], M_TEMP);
}
SYSUNINIT(kpbmod_meth, SI_SUB_KLD, SI_ORDER_ANY, kpbmod_meth_fini, NULL);

static int
kpbmod_meth_show(SYSCTL_HANDLER_ARGS)
{
	char buf[80];
	kobj_t b, s;

	b = kpbmod_objs[0];
	s = kpbmod_objs[1];
	snprintf(buf, sizeof(buf), "base %d %d %d sub %d %d %d",
	    KPBMOD_PLAIN(b, 10), KPBMOD_TWICE(b, 10), KPBMOD_BIG(b, 10),
	    KPBMOD_PLAIN(s, 10), KPBMOD_TWICE(s, 10), KPBMOD_BIG(s, 10));
	return (sysctl_handle_string(oidp, buf, sizeof(buf), req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, methods,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_meth_show,
    "A", "what the methods of kpbmod_meth.c make of 10");

static int
kpbmod_meth_run(SYSCTL_HANDLER_ARGS)
{
	static const struct {
		kobjop_desc_t	desc;
		int		some[3];	/* what it may make of 10 */
	} m[] = {
		{ &kpbmod_plain_desc, { 11, 12, 110 } },
		{ &kpbmod_twice_desc, { 20, -10, 20 } },
		{ &kpbmod_big_desc, { -10, 1000, 1000 } },
	};
	kobj_method_t *ce, **cep;
	struct kobj_ops *ops;
	int error, i, n, v;

	n = 0;
	error = sysctl_handle_int(oidp, &n, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	for (i = 0; i < n; i++) {
		/* As KOBJOPLOOKUP() does when the class has forgotten. */
		ops = kpbmod_objs[i % 2]->ops;
		cep = &ops->cache[m[i % 3].desc->id & (KOBJ_CACHE_SIZE - 1)];
		ce = kobj_lookup_method(ops->cls, cep, m[i % 3].desc);
		v = ((kpbmod_plain_t *)ce->func)(kpbmod_objs[i % 2], 10);
		if (v != m[i % 3].some[0] && v != m[i % 3].some[1] &&
		    v != m[i % 3].some[2]) {
			printf("kpbmod: method %d gives %d\n", i % 3, v);
			return (EDOOFUS);
		}
		if (i % 1024 == 1023)
			maybe_yield();
	}
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, methods_run,
    CTLTYPE_INT | CTLFLAG_WR | CTLFLAG_MPSAFE, NULL, 0, kpbmod_meth_run,
    "I", "a write of N looks for the methods N times");

static int kpbmod_meth_held;	/* threads asleep in kpbmod_meth_hold() */
static int kpbmod_meth_gen;	/* a write of 0 moves it on */

static int
kpbmod_meth_hold(SYSCTL_HANDLER_ARGS)
{
	kobj_method_t *ce;
	int error, gen, v;

	v = atomic_load_int(&kpbmod_meth_held);
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (v == 0) {
		atomic_add_int(&kpbmod_meth_gen, 1);
		wakeup(&kpbmod_meth_gen);
		return (0);
	}
	ce = kobj_lookup_method(kpbmod_objs[1]->ops->cls, NULL,
	    &kpbmod_big_desc);
	mtx_lock(&kpbmod_meth_mtx);
	gen = kpbmod_meth_gen;
	atomic_add_int(&kpbmod_meth_held, 1);
	error = 0;
	while (atomic_load_int(&kpbmod_meth_gen) == gen &&
	    (error == 0 || error == EWOULDBLOCK))
		error = mtx_sleep(&kpbmod_meth_gen, &kpbmod_meth_mtx, PCATCH,
		    "kpbmeth", hz / 10);
	atomic_subtract_int(&kpbmod_meth_held, 1);
	mtx_unlock(&kpbmod_meth_mtx);
	printf("kpbmod: methods_hold calls %d\n",
	    ((kpbmod_big_t *)ce->func)(kpbmod_objs[1], 7));
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, methods_hold,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_meth_hold,
    "I", "a write of 1 looks for a method and sleeps before the call, until "
    "0 is written");
