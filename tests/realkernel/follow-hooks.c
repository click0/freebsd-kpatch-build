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
 * (the list before KPBFOLLOW_KINDS) with a variable of a second id,
 * gives them back, and counts what the destructor of that id saw; and n
 * more that are freed after the id is followed no longer, whose
 * variables must stay (debug.kpbfollow.left).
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
#include <sys/proc.h>
#include <sys/sx.h>
#include <sys/sysctl.h>
#include <sys/livepatch.h>

#include <sys/pcpu.h>

#include <sys/rwlock.h>

#include <vm/vm.h>
#include <vm/vm_param.h>
#include <vm/pmap.h>
#include <vm/vm_extern.h>
#include <vm/vm_object.h>
#include <vm/vm_page.h>
#include <vm/uma.h>

#define	KPBFOLLOW_ID	0x05364f9d	/* the id of shadow.patch */
#define	KPBFOLLOW_OBJ_ID 0x0b1ec7ed	/* the objects made here */
#define	KPBFOLLOW_MAX	1000
#define	KPBFOLLOW_LARGE_SIZE (256 * 1024)	/* past the zones of malloc(9) */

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
 * The ten ways memory goes, each counted in debug.kpbfollow: zfree(9)
 * (zfree), a zone of its own (zone: uma_zfree(9)), a zone with SMR (smr:
 * uma_zfree_smr(9)), a realloc(9) that moves the object (moved), a
 * member of a structure that is freed with the structure (inside) and
 * an item of a per-CPU zone, which the zone frees by its base (pcpu;
 * the two by livepatch_shadow_within()), a page of kmem_malloc(9) given
 * back by kmem_free(9) (kmem), an allocation of malloc(9) larger than
 * its zones, which free(9) and kmem_free(9) both report (large: once
 * each), a page of vm_page_alloc_noobj(9) given back by vm_page_free(9),
 * known by its struct vm_page (page), and the struct vm_page of a page
 * of kmem_malloc(9) with a variable larger than the zones of malloc(9)
 * (kpage): kmem_free(9) frees that page with the lock of kernel_object
 * held, which free(9) of the variable would take again.  The record of a
 * variable that goes with a page waits for a call that may sleep
 * (kern.patch.shadow_late); debug.kpbfollow.locked counts the
 * destructors that ran under that lock.  The last number is of the variables that were left when
 * nothing followed the id.
 */
enum { KPBFOLLOW_ZFREE, KPBFOLLOW_ZONE, KPBFOLLOW_SMR, KPBFOLLOW_MOVED,
    KPBFOLLOW_INSIDE, KPBFOLLOW_PCPU, KPBFOLLOW_KMEM, KPBFOLLOW_LARGE,
    KPBFOLLOW_PAGE, KPBFOLLOW_KPAGE, KPBFOLLOW_LEFT, KPBFOLLOW_KINDS };

/* An object inside another allocation: member is the object. */
struct kpbfollow_outer {
	u_int	head;
	char	pad[52];
	u_int	member;
	uint64_t tail;
};

static struct sx kpbfollow_sx;
SX_SYSINIT(kpbfollow_sx, &kpbfollow_sx, "kpbfollow");
static u_int kpbfollow_seen[KPBFOLLOW_KINDS];
static u_int kpbfollow_kind;
static u_int kpbfollow_wrong;
static u_int kpbfollow_locked;

SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, zfree, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_ZFREE], 0, "variables that went with zfree()");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, zone, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_ZONE], 0, "... with uma_zfree()");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, smr, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_SMR], 0, "... with uma_zfree_smr()");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, moved, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_MOVED], 0, "... with a realloc() that moved");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, inside, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_INSIDE], 0,
    "... with the structure they were members of");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, pcpu, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_PCPU], 0,
    "... with an item of a per-CPU zone, freed by its base");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, kmem, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_KMEM], 0, "... with kmem_free()");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, large, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_LARGE], 0,
    "... with free() of more than the zones of malloc() hold");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, page, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_PAGE], 0,
    "... with a page given back by vm_page_free(), by its struct vm_page");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, kpage, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_KPAGE], 0,
    "... with a page of kmem_malloc(), by its struct vm_page");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, locked, CTLFLAG_RD,
    &kpbfollow_locked, 0,
    "destructors that ran with the lock of kernel_object held");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, left, CTLFLAG_RD,
    &kpbfollow_seen[KPBFOLLOW_LEFT], 0,
    "variables left behind an object when the id was not followed");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, wrong, CTLFLAG_RD, &kpbfollow_wrong,
    0, "variables that did not hold the address of their object");

/*
 * Where the kind is written: the first CPU's copy of a per-CPU item; the
 * memory of a page, which the struct vm_page names (its own words are
 * the VM's).
 */
static u_int *
kpbfollow_kindp(void *obj, u_int kind)
{

	if (kind == KPBFOLLOW_PAGE || kind == KPBFOLLOW_KPAGE)
		return ((u_int *)PHYS_TO_DMAP(VM_PAGE_TO_PHYS(
		    (vm_page_t)obj)));
	return (kind == KPBFOLLOW_PCPU ? zpcpu_get_cpu((u_int *)obj, 0) :
	    obj);
}

static void
kpbfollow_obj_dtor(void *obj, void *data)
{

	/* The variable is the one of this object, and the object is whole. */
	if (*(void **)data != obj ||
	    *kpbfollow_kindp(obj, kpbfollow_kind) != kpbfollow_kind)
		atomic_add_int(&kpbfollow_wrong, 1);
	atomic_add_int(&kpbfollow_seen[kpbfollow_kind], 1);
	if (VM_OBJECT_WOWNED(kernel_object))
		atomic_add_int(&kpbfollow_locked, 1);
}

static void
kpbfollow_tag_size(void *obj, u_int kind, size_t size)
{
	void **data;

	*kpbfollow_kindp(obj, kind) = kind;
	kpbfollow_kind = kind;
	data = livepatch_shadow_alloc(obj, KPBFOLLOW_OBJ_ID, size, M_WAITOK);
	if (data == NULL)
		atomic_add_int(&kpbfollow_wrong, 1);
	else
		*data = obj;
}

static void
kpbfollow_tag(void *obj, u_int kind)
{

	kpbfollow_tag_size(obj, kind, sizeof(void *));
}

/* The variable of obj goes with base, or with obj again (base obj). */
static void
kpbfollow_within(void *obj, void *base, int expect)
{

	if (livepatch_shadow_within(obj, KPBFOLLOW_OBJ_ID, base, M_WAITOK) !=
	    expect)
		atomic_add_int(&kpbfollow_wrong, 1);
}

static int
kpbfollow_objects(SYSCTL_HANDLER_ARGS)
{
	struct kpbfollow_outer *s, *t;
	uma_zone_t zone;
	vm_page_t m;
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

	/*
	 * A member of a structure: its variable is put inside another
	 * allocation first, then inside the structure, and goes with the
	 * structure, not with the other one.  The start of the structure has
	 * no variable to put anywhere.
	 */
	for (i = 0; i < n; i++) {
		s = malloc(sizeof(*s), M_TEMP, M_WAITOK | M_ZERO);
		t = malloc(sizeof(*t), M_TEMP, M_WAITOK);
		obj = &s->member;
		kpbfollow_tag(obj, KPBFOLLOW_INSIDE);
		before = kpbfollow_seen[KPBFOLLOW_INSIDE];
		kpbfollow_within(obj, t, 0);
		kpbfollow_within(obj, s, 0);
		kpbfollow_within(&s->head, s, ENOENT);
		free(t, M_TEMP);
		if (kpbfollow_seen[KPBFOLLOW_INSIDE] != before)
			atomic_add_int(&kpbfollow_wrong, 1);
		free(s, M_TEMP);
		if (kpbfollow_seen[KPBFOLLOW_INSIDE] != before + 1 ||
		    livepatch_shadow_get(obj, KPBFOLLOW_OBJ_ID) != NULL)
			atomic_add_int(&kpbfollow_wrong, 1);
	}
	/*
	 * Taken back: with the member as its base again, the variable stays
	 * when the structure goes (a destructor called would show in
	 * debug.kpbfollow.inside), and a variable that is freed takes its
	 * link along.
	 */
	s = malloc(sizeof(*s), M_TEMP, M_WAITOK | M_ZERO);
	obj = &s->member;
	kpbfollow_tag(obj, KPBFOLLOW_INSIDE);
	kpbfollow_within(obj, s, 0);
	kpbfollow_within(obj, obj, 0);
	free(s, M_TEMP);
	if (livepatch_shadow_get(obj, KPBFOLLOW_OBJ_ID) == NULL)
		atomic_add_int(&kpbfollow_wrong, 1);
	livepatch_shadow_free(obj, KPBFOLLOW_OBJ_ID, NULL);
	s = malloc(sizeof(*s), M_TEMP, M_WAITOK | M_ZERO);
	obj = &s->member;
	kpbfollow_tag(obj, KPBFOLLOW_INSIDE);
	kpbfollow_within(obj, s, 0);
	livepatch_shadow_free(obj, KPBFOLLOW_OBJ_ID, NULL);
	free(s, M_TEMP);

	/*
	 * An item of a per-CPU zone is known by its offset, and the zone
	 * frees its base.
	 */
	zone = uma_zcreate("kpbfollow_pcpu", sizeof(uint64_t), NULL, NULL,
	    NULL, NULL, UMA_ALIGN_PTR, UMA_ZONE_PCPU);
	for (i = 0; i < n; i++) {
		obj = uma_zalloc_pcpu(zone, M_WAITOK | M_ZERO);
		kpbfollow_tag(obj, KPBFOLLOW_PCPU);
		kpbfollow_within(obj, zpcpu_offset_to_base(obj), 0);
		before = kpbfollow_seen[KPBFOLLOW_PCPU];
		uma_zfree_pcpu(zone, obj);
		if (kpbfollow_seen[KPBFOLLOW_PCPU] != before + 1)
			atomic_add_int(&kpbfollow_wrong, 1);
	}
	uma_zdestroy(zone);

	/* Memory of the kernel's map, given back by kmem_free(9). */
	for (i = 0; i < n; i++) {
		obj = kmem_malloc(PAGE_SIZE, M_WAITOK);
		kpbfollow_tag(obj, KPBFOLLOW_KMEM);
		before = kpbfollow_seen[KPBFOLLOW_KMEM];
		kmem_free(obj, PAGE_SIZE);
		if (kpbfollow_seen[KPBFOLLOW_KMEM] != before + 1)
			atomic_add_int(&kpbfollow_wrong, 1);
	}

	/*
	 * More than the zones of malloc(9) hold: free(9) reports it, and
	 * kmem_free(9) again when it gives the pages back, which finds
	 * nothing then.
	 */
	for (i = 0; i < n; i++) {
		obj = malloc(KPBFOLLOW_LARGE_SIZE, M_TEMP, M_WAITOK);
		kpbfollow_tag(obj, KPBFOLLOW_LARGE);
		before = kpbfollow_seen[KPBFOLLOW_LARGE];
		free(obj, M_TEMP);
		if (kpbfollow_seen[KPBFOLLOW_LARGE] != before + 1)
			atomic_add_int(&kpbfollow_wrong, 1);
	}

	/*
	 * A page of vm_page_alloc_noobj(9), known by its struct vm_page,
	 * which vm_page_free(9) gives back.  The record of its variable
	 * waits for a call that may sleep: the next livepatch_shadow_alloc().
	 */
	for (i = 0; i < n; i++) {
		m = vm_page_alloc_noobj(VM_ALLOC_WIRED | VM_ALLOC_WAITOK);
		kpbfollow_tag(m, KPBFOLLOW_PAGE);
		before = kpbfollow_seen[KPBFOLLOW_PAGE];
		vm_page_unwire_noq(m);
		vm_page_free(m);
		if (kpbfollow_seen[KPBFOLLOW_PAGE] != before + 1 ||
		    livepatch_shadow_get(m, KPBFOLLOW_OBJ_ID) != NULL)
			atomic_add_int(&kpbfollow_wrong, 1);
	}

	/*
	 * The struct vm_page of a page of kmem_malloc(9), with a variable
	 * larger than the zones of malloc(9): kmem_free(9) frees the page
	 * with the lock of kernel_object held, and free(9) of the variable
	 * would take that lock again.  The destructor runs under it, and
	 * the record waits as the one of a page above.
	 */
	for (i = 0; i < n; i++) {
		obj = kmem_malloc(PAGE_SIZE, M_WAITOK);
		m = PHYS_TO_VM_PAGE(pmap_kextract((vm_offset_t)obj));
		kpbfollow_tag_size(m, KPBFOLLOW_KPAGE, KPBFOLLOW_LARGE_SIZE);
		before = kpbfollow_seen[KPBFOLLOW_KPAGE];
		kmem_free(obj, PAGE_SIZE);
		if (kpbfollow_seen[KPBFOLLOW_KPAGE] != before + 1 ||
		    livepatch_shadow_get(m, KPBFOLLOW_OBJ_ID) != NULL)
			atomic_add_int(&kpbfollow_wrong, 1);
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

/*
 * Many objects at a time, each with a variable: with enough of them the
 * table of the variables gets more chains while they are made.  Every
 * other one then goes with its object, the rest with
 * livepatch_shadow_free_all().  Several callers at once each have an id
 * of their own; many_hold keeps them back until all of them are there,
 * and many_peak tells how many objects they had between them.
 * many_chains is the most chains the table had when a caller had made
 * all of its variables: the table gets fewer again when they are gone.
 */
#define	KPBFOLLOW_MANY_ID 0x0a77e5ed
#define	KPBFOLLOW_MANY_MAX 200000

static u_int kpbfollow_many_hold;
static u_int kpbfollow_many_ready;
static u_int kpbfollow_many_live;
static u_int kpbfollow_many_peak;
static u_long kpbfollow_many_chains;
static u_int kpbfollow_many_gone;
static u_int kpbfollow_many_wrong;
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, many_hold, CTLFLAG_RW,
    &kpbfollow_many_hold, 0, "writers of \"many\" wait while this is not 0");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, many_ready, CTLFLAG_RD,
    &kpbfollow_many_ready, 0, "writers of \"many\" that wait");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, many_peak, CTLFLAG_RD,
    &kpbfollow_many_peak, 0,
    "the most objects the writers of \"many\" had at a time");
SYSCTL_ULONG(_debug_kpbfollow, OID_AUTO, many_chains, CTLFLAG_RD,
    &kpbfollow_many_chains, 0,
    "the most chains of the table when a writer of \"many\" had all its "
    "variables");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, many_gone, CTLFLAG_RD,
    &kpbfollow_many_gone, 0, "variables of \"many\" its destructor saw");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, many_wrong, CTLFLAG_RD,
    &kpbfollow_many_wrong, 0,
    "... that were not found, not the object's, or found too long");

static void
kpbfollow_many_dtor(void *obj, void *data)
{
	if (*(void **)data != obj)
		atomic_add_int(&kpbfollow_many_wrong, 1);
	atomic_add_int(&kpbfollow_many_gone, 1);
}

static int
kpbfollow_many(SYSCTL_HANDLER_ARGS)
{
	void **data, **objs;
	uintptr_t id;
	u_long chains, seen;
	size_t len;
	u_int i, live, n, peak, wrong;
	int error;

	n = 0;
	error = sysctl_handle_int(oidp, &n, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (n == 0 || n > KPBFOLLOW_MANY_MAX)
		return (EINVAL);
	atomic_add_int(&kpbfollow_many_ready, 1);
	while (atomic_load_int(&kpbfollow_many_hold) != 0)
		pause("kpbmny", 1);
	atomic_subtract_int(&kpbfollow_many_ready, 1);
	id = ((uintptr_t)curthread->td_tid << 32) | KPBFOLLOW_MANY_ID;
	wrong = 0;
	objs = malloc(n * sizeof(*objs), M_TEMP, M_WAITOK | M_ZERO);
	livepatch_shadow_follow(id, kpbfollow_many_dtor);
	for (i = 0; i < n; i++) {
		objs[i] = malloc(32, M_TEMP, M_WAITOK);
		data = livepatch_shadow_alloc(objs[i], id, sizeof(*data),
		    M_WAITOK);
		if (data == NULL)
			wrong++;
		else
			*data = objs[i];
		live = atomic_fetchadd_int(&kpbfollow_many_live, 1) + 1;
		do {
			peak = atomic_load_int(&kpbfollow_many_peak);
		} while (live > peak && atomic_cmpset_int(
		    &kpbfollow_many_peak, peak, live) == 0);
	}
	len = sizeof(chains);
	if (kernel_sysctlbyname(curthread,
	    __DECONST(char *, "kern.patch.shadow_chains"), &chains, &len,
	    NULL, 0, NULL, 0) != 0)
		wrong++;
	else {
		do {
			seen = atomic_load_long(&kpbfollow_many_chains);
		} while (chains > seen && atomic_cmpset_long(
		    &kpbfollow_many_chains, seen, chains) == 0);
	}
	/* Each is found, in whatever table it is by now. */
	for (i = 0; i < n; i++) {
		data = livepatch_shadow_get(objs[i], id);
		if (data == NULL || *data != objs[i])
			wrong++;
	}
	for (i = 0; i < n; i += 2) {
		free(objs[i], M_TEMP);
		if (livepatch_shadow_get(objs[i], id) != NULL)
			wrong++;
	}
	/* The id is followed no longer after this. */
	livepatch_shadow_free_all(id, kpbfollow_many_dtor);
	for (i = 1; i < n; i += 2) {
		if (livepatch_shadow_get(objs[i], id) != NULL)
			wrong++;
		free(objs[i], M_TEMP);
	}
	free(objs, M_TEMP);
	atomic_subtract_int(&kpbfollow_many_live, n);
	atomic_add_int(&kpbfollow_many_wrong, wrong);
	return (0);
}
SYSCTL_PROC(_debug_kpbfollow, OID_AUTO, many,
    CTLTYPE_UINT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbfollow_many,
    "IU", "keep this many objects with a variable each, then free them");

int
kpbfollow_pre_patch(void)
{

	livepatch_shadow_follow(KPBFOLLOW_ID, kpbfollow_dtor);
	return (0);
}
