/*
 * follow-hooks.c — a destructor for followed shadow variables (kpatch-build)
 *
 * Hooks of the set shadow_dtor (follow.vm), built from shadow.patch: its
 * pre_patch callback has the variables of that patch freed with their
 * prisons, and the destructor counts what it sees in debug.kpbfollow and
 * names the prison, which it can still read.  The set has no other
 * callback: it leaves by being replaced, and its module is unloaded while
 * the destructor is still the one of the id.
 *
 * A prison is given back with free(9).  For the other ways memory goes,
 * a write of n to debug.kpbfollow.objects makes n objects of each kind
 * with a variable of a second id, gives them back, and counts what the
 * destructor of that id saw (debug.kpbfollow.zfree, zone, smr, moved):
 * zfree(9), a zone of its own (uma_zfree(9)), a zone with SMR
 * (uma_zfree_smr(9)), a realloc(9) that moves the object; and n more
 * that are freed after the id is followed no longer, whose variables
 * must stay (debug.kpbfollow.left).
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.2.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/jail.h>
#include <sys/lock.h>
#include <sys/malloc.h>
#include <sys/sx.h>
#include <sys/sysctl.h>
#include <sys/livepatch.h>

#include <vm/uma.h>

#define	KPBFOLLOW_ID	0x05364f9d	/* the id of shadow.patch */
#define	KPBFOLLOW_OBJ_ID 0x0b1ec7ed	/* the objects made here */
#define	KPBFOLLOW_MAX	1000

int	kpbfollow_pre_patch(void);

static u_int kpbfollow_gone;
static u_int kpbfollow_reads;

SYSCTL_NODE(_debug, OID_AUTO, kpbfollow, CTLFLAG_RD | CTLFLAG_MPSAFE, 0,
    "kpatch-build test of followed shadow variables");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, gone, CTLFLAG_RD, &kpbfollow_gone, 0,
    "variables the destructor saw");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, reads, CTLFLAG_RD, &kpbfollow_reads,
    0, "sum of the counts in them");

static void
kpbfollow_dtor(void *obj, void *data)
{
	struct prison *pr;
	u_int reads;

	pr = obj;
	reads = *(u_int *)data;
	atomic_add_int(&kpbfollow_gone, 1);
	atomic_add_int(&kpbfollow_reads, reads);
	printf("kpbfollow: prison %s is freed after %u reads\n", pr->pr_name,
	    reads);
}

/*
 * The four ways memory goes; the fifth number is of the variables that
 * were left when nothing followed the id.
 */
enum { KPBFOLLOW_ZFREE, KPBFOLLOW_ZONE, KPBFOLLOW_SMR, KPBFOLLOW_MOVED,
    KPBFOLLOW_LEFT, KPBFOLLOW_KINDS };

static struct sx kpbfollow_sx;
SX_SYSINIT(kpbfollow_sx, &kpbfollow_sx, "kpbfollow");
static u_int kpbfollow_seen[KPBFOLLOW_KINDS];
static u_int kpbfollow_kind;
static u_int kpbfollow_wrong;

SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, zfree, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_ZFREE], 0, "variables that went with zfree()");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, zone, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_ZONE], 0, "... with uma_zfree()");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, smr, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_SMR], 0, "... with uma_zfree_smr()");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, moved, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_MOVED], 0, "... with a realloc() that moved");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, left, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_LEFT], 0,
    "variables left behind an object when the id was not followed");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, wrong, CTLFLAG_RD, &kpbfollow_wrong,
    0, "variables that did not hold the address of their object");

static void
kpbfollow_obj_dtor(void *obj, void *data)
{

	/* The variable is the one of this object, and the object is whole. */
	if (*(void **)data != obj || *(u_int *)obj != kpbfollow_kind)
		atomic_add_int(&kpbfollow_wrong, 1);
	atomic_add_int(&kpbfollow_seen[kpbfollow_kind], 1);
}

static void
kpbfollow_tag(void *obj, u_int kind)
{
	void **data;

	*(u_int *)obj = kind;
	kpbfollow_kind = kind;
	data = livepatch_shadow_alloc(obj, KPBFOLLOW_OBJ_ID, sizeof(*data),
	    M_WAITOK);
	if (data == NULL)
		atomic_add_int(&kpbfollow_wrong, 1);
	else
		*data = obj;
}

static int
kpbfollow_objects(SYSCTL_HANDLER_ARGS)
{
	uma_zone_t zone;
	void *obj, *moved;
	u_int before, i, n;
	int error;

	n = 0;
	error = sysctl_handle_int(oidp, &n, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (n == 0 || n > KPBFOLLOW_MAX)
		return (EINVAL);
	sx_xlock(&kpbfollow_sx);
	livepatch_shadow_follow(KPBFOLLOW_OBJ_ID, kpbfollow_obj_dtor);

	for (i = 0; i < n; i++) {
		obj = malloc(48, M_TEMP, M_WAITOK);
		kpbfollow_tag(obj, KPBFOLLOW_ZFREE);
		zfree(obj, M_TEMP);
	}

	zone = uma_zcreate("kpbfollow", 96, NULL, NULL, NULL, NULL,
	    UMA_ALIGN_PTR, 0);
	for (i = 0; i < n; i++) {
		obj = uma_zalloc(zone, M_WAITOK);
		kpbfollow_tag(obj, KPBFOLLOW_ZONE);
		uma_zfree(zone, obj);
	}
	uma_zdestroy(zone);

	zone = uma_zcreate("kpbfollow_smr", 96, NULL, NULL, NULL, NULL,
	    UMA_ALIGN_PTR, UMA_ZONE_SMR);
	for (i = 0; i < n; i++) {
		obj = uma_zalloc_smr(zone, M_WAITOK);
		kpbfollow_tag(obj, KPBFOLLOW_SMR);
		uma_zfree_smr(zone, obj);
	}
	uma_zdestroy(zone);

	for (i = 0; i < n; i++) {
		obj = malloc(16, M_TEMP, M_WAITOK);
		kpbfollow_tag(obj, KPBFOLLOW_MOVED);
		before = kpbfollow_seen[KPBFOLLOW_MOVED];
		moved = realloc(obj, 8192, M_TEMP, M_WAITOK);
		/* The variable went when the old memory did, not later. */
		if (moved == obj ||
		    kpbfollow_seen[KPBFOLLOW_MOVED] != before + 1)
			atomic_add_int(&kpbfollow_wrong, 1);
		free(moved, M_TEMP);
	}

	/* Followed no longer: these variables stay behind their objects. */
	livepatch_shadow_unfollow(KPBFOLLOW_OBJ_ID);
	for (i = 0; i < n; i++) {
		obj = malloc(48, M_TEMP, M_WAITOK);
		kpbfollow_tag(obj, KPBFOLLOW_LEFT);
		free(obj, M_TEMP);
		if (livepatch_shadow_get(obj, KPBFOLLOW_OBJ_ID) != NULL) {
			kpbfollow_seen[KPBFOLLOW_LEFT]++;
			livepatch_shadow_free(obj, KPBFOLLOW_OBJ_ID, NULL);
		}
	}
	sx_xunlock(&kpbfollow_sx);
	return (0);
}
SYSCTL_PROC(_debug_kpbfollow, OID_AUTO, objects,
    CTLTYPE_UINT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbfollow_objects,
    "IU", "make and free this many objects of each kind");

int
kpbfollow_pre_patch(void)
{

	livepatch_shadow_follow(KPBFOLLOW_ID, kpbfollow_dtor);
	return (0);
}
