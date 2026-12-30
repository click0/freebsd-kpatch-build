/*
 * shadow-harness.c — the shadow variables of kern_livepatch.c under random
 * operations, checked against a model (kpatch-build)
 *
 * test_fuzz_shadow.py writes the code of the shadow variables of
 * kernel/sys/kern/kern_livepatch.c, with smaller tables, to shadow-body.c
 * and compiles this file around it.  A run takes a seed and makes all the
 * rest of it: the objects, the ids that are followed and their
 * destructors, the operations (among them variables put inside another
 * object, whose free then takes them along), which allocations fail when
 * they may not wait, and what another CPU does whenever the mutex is let
 * go: an
 * operation of its own, or a free stopped between its two reads without
 * the mutex.  The same for the members that patches add to structures
 * (livepatch_member_ref()): objects anywhere in larger pieces of memory,
 * of which any part is freed, and patches that want members, replace each
 * other and are unloaded.  After every operation the tables, the counters
 * and the memory are compared with the model.  A failure prints the seed,
 * the check and the last operations, and exits with 1.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.4.2
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <errno.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/queue.h>

typedef unsigned int u_int;
typedef unsigned long u_long;

#ifndef LIST_FOREACH_SAFE
#define	LIST_FOREACH_SAFE(var, head, field, tvar)			\
	for ((var) = LIST_FIRST((head));				\
	    (var) && ((tvar) = LIST_NEXT((var), field), 1);		\
	    (var) = (tvar))
#endif
#ifndef LIST_SWAP
#define	LIST_SWAP(head1, head2, type, field) do {			\
	struct type *swap_tmp = LIST_FIRST((head1));			\
	LIST_FIRST((head1)) = LIST_FIRST((head2));			\
	LIST_FIRST((head2)) = swap_tmp;					\
	if ((swap_tmp = LIST_FIRST((head1))) != NULL)			\
		swap_tmp->field.le_prev = &LIST_FIRST((head1));		\
	if ((swap_tmp = LIST_FIRST((head2))) != NULL)			\
		swap_tmp->field.le_prev = &LIST_FIRST((head2));		\
} while (0)
#endif

/* -- what failed, and what was done before ------------------------------ */

static unsigned long long seed;
static u_long opno, nlog;
#define	LOGN	32
static char oplog[LOGN][120];

static void fail(const char *what, int line) __attribute__((noreturn));
static void
fail(const char *what, int line)
{
	u_long i;

	fprintf(stderr, "seed %llu, operation %lu: line %d: %s\n", seed, opno,
	    line, what);
	fprintf(stderr, "the last operations:\n");
	for (i = nlog > LOGN ? nlog - LOGN : 0; i < nlog; i++)
		fprintf(stderr, "  %s\n", oplog[i % LOGN]);
	exit(1);
}
#define	MUST(c)	((c) ? (void)0 : fail(#c, __LINE__))

static void note(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void
note(const char *fmt, ...)
{
	va_list ap;

	va_start(ap, fmt);
	vsnprintf(oplog[nlog++ % LOGN], sizeof(oplog[0]), fmt, ap);
	va_end(ap);
}

/* splitmix64: the same seed, the same run. */
static uint64_t rstate;
static uint64_t
rnd(void)
{
	uint64_t z;

	z = (rstate += 0x9e3779b97f4a7c15ULL);
	z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
	z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
	return (z ^ (z >> 31));
}

static u_long
below(u_long n)
{
	return (rnd() % n);
}

static bool
chance(u_int percent)
{
	return (below(100) < percent);
}

/* -- the kernel around the code ----------------------------------------- */

#define	MALLOC_DEFINE(type, name, desc)	int type
#define	MTX_SYSINIT(a, b, c, d)	struct mtx_sysinit_ ## a
#define	SYSCTL_UINT(...)	struct sysctl_none
#define	SYSCTL_ULONG(...)	struct sysctl_none
#define	__read_mostly
#define	__aligned(n)	__attribute__((aligned(n)))
#define	__DECONST(type, var)	((type)(uintptr_t)(const void *)(var))
#ifndef __always_inline
#define	__always_inline	inline __attribute__((always_inline))
#endif
#define	MIN(a, b)	((a) < (b) ? (a) : (b))
#ifndef howmany
#define	howmany(x, y)	(((x) + ((y) - 1)) / (y))
#endif
#define	MAX(a, b)	((a) > (b) ? (a) : (b))
#define	M_NOWAIT	0x1
#define	M_WAITOK	0x2
#define	M_ZERO		0x100
#define	MA_OWNED	1

struct mtx {
	int	held;
};
static void mtx_lock_spin(struct mtx *m);
static void mtx_unlock_spin(struct mtx *m);
#define	mtx_assert(m, what)	MUST((m)->held)
#define	atomic_load_ptr(p)	(*(p))
#define	atomic_load_int(p)	(*(p))
/*
 * Whether the thread that frees holds the lock of kernel_object, as when
 * a page of kmem_malloc(9) is freed: no record may be given back then.
 */
static int kernel_object_owned;
/*
 * The stores that frees on other CPUs may see half done: such a free may
 * read the head, or the table, just before each.
 */
static void midway(void);
#define	atomic_store_ptr(p, v)	(midway(), *(p) = (v))
#define	atomic_store_rel_ptr(p, v)	(midway(), *(p) = (v))
/* Only while a destructor runs, which nothing here overlaps. */
#define	pause(wmesg, t)	fail("pause() for a destructor", __LINE__)
static int critnest;
#define	critical_enter()	(critnest++)
#define	critical_exit()	(MUST(critnest > 0), critnest--)
#define	atomic_thread_fence_rel()	do { } while (0)
static void cpus_fence_seq_cst(void);
static void quiesce_all_critical(void);
typedef void livepatch_shadow_dtor_t(void *obj, void *data);
static void *kmalloc(size_t size, int *type, int flags);
static void kfree(void *p, int *type);
#define	malloc(size, type, flags)	kmalloc(size, &(type), flags)
#define	free(p, type)	kfree(p, &(type))

/* What the code of the members needs besides. */
#define	M_USE_RESERVE	0x400
#define	PAGE_SIZE	4096
#define	UMA_PCPU_ALLOC_SIZE	4096
#define	NCPU		3
#define	CPU_FOREACH(cpu)	for ((cpu) = 0; (cpu) < NCPU; (cpu)++)
#define	SCHEDULER_STOPPED()	0
#define	SA_XLOCKED	4
typedef uintptr_t vm_offset_t;
struct thread {
	int	td_critnest;	/* the caller's: a spin lock, an interrupt */
};
static struct thread thread0;
#define	curthread	(&thread0)
struct sx {
	int	held;
};
static struct sx livepatch_lock;
#define	sx_assert(l, what)	MUST((l)->held)
struct linker_file {
	void	*address;
	size_t	size;
};
typedef struct linker_file *linker_file_t;
struct vm_page {
	char	pad[96];
	uintptr_t phys_addr;
};
#define	VM_PAGE_TO_PHYS(m)	((m)->phys_addr)
#define	PHYS_TO_DMAP(pa)	((void *)(pa))
struct livepatch_member {
	const char	*name;
	uintptr_t	id;
	size_t		size;
};
#define	LIVEPATCH_MEMBER_MAX	4096
int livepatch_members_add(const struct livepatch_member *m, size_t n);
void livepatch_members_remove(const struct livepatch_member *m, size_t n);
static const char zeros[LIVEPATCH_MEMBER_MAX];
static const void *zero_region = zeros;
/* The stack of the thread: nothing in it is anybody's object. */
static char stack[256];
static bool
kstack_contains(struct thread *td, vm_offset_t va, size_t len)
{
	MUST(td == curthread);
	return (va >= (uintptr_t)stack &&
	    va + len <= (uintptr_t)stack + sizeof(stack));
}
static u_long told;		/* what the kernel printed */
static int kprintf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static int
kprintf(const char *fmt, ...)
{
	char line[200];
	va_list ap;

	MUST(thread0.td_critnest == 0);
	va_start(ap, fmt);
	vsnprintf(line, sizeof(line), fmt, ap);
	va_end(ap);
	told++;
	return (0);
}
#define	panic(...)	(kprintf(__VA_ARGS__), fail("panic", __LINE__))
static size_t
kstrlcpy(char *dst, const char *src, size_t size)
{
	snprintf(dst, size, "%s", src);
	return (strlen(src));
}
#define	printf	kprintf
#define	strlcpy	kstrlcpy

#include "shadow-body.c"
#undef printf

_Static_assert(sizeof(struct livepatch_shadow_follow) <
    sizeof(struct livepatch_shadow), "the size tells a record from a variable");

/*
 * The members that patches want, by number, with ids that variables have
 * too, and in sizes that no variable of the run has.
 */
#define	NBOTH	8	/* the first objects can have both */
#define	NMIDS	3
static const uintptr_t midval[NMIDS] = { 0x10, 0x1234, 0x99 };
static const size_t msize[NMIDS] = { 12, 56, 200 };

/* -- the run's parameters ----------------------------------------------- */

static u_int p_varfail;		/* % of variables not had without waiting */
static u_int p_tabfail;		/* the same for tables */
static u_int p_nest;		/* % of unlocks where another CPU does one */
static u_int p_nowait;		/* % of calls with M_NOWAIT */
static u_long nobj, nops;
static bool nesting;		/* in an operation of the run */
static bool inject = true;	/* allocations may fail */

/* -- memory: a header before each block --------------------------------- */

enum { K_VAR, K_FOLLOW, K_TABLE, K_GONE, K_LINK, K_MEMBER, K_KEPT, K_OWNER,
    K_SCRATCH, K_NKINDS };
#define	MAGIC	0x6b70626dU
struct kmhdr {
	uint32_t	magic;
	uint32_t	kind;
	uint64_t	size;
};
static long in_use[K_NKINDS];
static int depth;		/* 1 in what another CPU does */
static bool var_failed[2];	/* a variable was not had, by depth */
static bool link_failed[2];	/* the same for a link */
static u_long nfails;

static void table_gone(struct livepatch_shadow_table *t);
static void var_gone(struct livepatch_shadow *sh);
static void member_gone(struct livepatch_shadow *sh);

static int
size_kind(size_t size)
{
	int i;

	/* The variables of the run have data, a link has none. */
	if (size == sizeof(struct livepatch_shadow_follow))
		return (K_FOLLOW);
	if (size == sizeof(struct livepatch_shadow))
		return (K_LINK);
	if (size == sizeof(struct livepatch_member_kept))
		return (K_KEPT);
	if (size == sizeof(struct livepatch_member_owner))
		return (K_OWNER);
	for (i = 0; i < NMIDS; i++) {
		if (size == msize[i])
			return (K_SCRATCH);
		if (size == sizeof(struct livepatch_shadow) + msize[i])
			return (K_MEMBER);
	}
	return (K_VAR);
}

static void *
kmalloc(size_t size, int *type, int flags)
{
	struct kmhdr *h;
	int kind;

	/* Memory is allocated and freed outside the mutex. */
	MUST(!livepatch_shadow_mtx.held);
	MUST(critnest == 0 && thread0.td_critnest == 0);
	MUST((flags & M_ZERO) != 0);
	MUST(((flags & M_WAITOK) != 0) != ((flags & M_NOWAIT) != 0));
	if (type == &M_LIVEPATCH_SHTAB)
		kind = K_TABLE;
	else {
		MUST(type == &M_LIVEPATCH_SHADOW);
		kind = size_kind(size);
	}
	if ((flags & M_NOWAIT) != 0 && inject) {
		if (kind == K_VAR && chance(p_varfail)) {
			var_failed[depth] = true;
			nfails++;
			return (NULL);
		}
		if (kind == K_MEMBER && chance(p_varfail)) {
			nfails++;
			return (NULL);
		}
		if (kind == K_LINK && chance(p_varfail)) {
			link_failed[depth] = true;
			nfails++;
			return (NULL);
		}
		if (kind == K_TABLE && chance(p_tabfail)) {
			nfails++;
			return (NULL);
		}
	}
	MUST(size < (1UL << 24));
	h = calloc(1, sizeof(*h) + size);
	MUST(h != NULL);
	h->magic = MAGIC;
	h->kind = kind;
	h->size = size;
	in_use[kind]++;
	return (h + 1);
}

static void
kfree(void *p, int *type)
{
	struct kmhdr *h;

	if (p == NULL)
		return;
	MUST(!livepatch_shadow_mtx.held);
	MUST(critnest == 0 && thread0.td_critnest == 0);
	MUST(p != &livepatch_shadow_first);
	h = (struct kmhdr *)p - 1;
	MUST(h->magic == MAGIC);
	/* A table freed twice is K_GONE by now. */
	MUST((type == &M_LIVEPATCH_SHTAB) == (h->kind == K_TABLE));
	/*
	 * free(9) of a large record gives its pages back with the lock of
	 * kernel_object, which does not recurse: none is freed under it.
	 */
	MUST(!kernel_object_owned || (h->kind != K_VAR && h->kind != K_LINK &&
	    h->kind != K_MEMBER));
	in_use[h->kind]--;
	if (h->kind == K_TABLE) {
		/* Kept, so that no later table has its address. */
		table_gone(p);
		h->kind = K_GONE;
		in_use[K_GONE]++;
		return;
	}
	if (h->kind == K_VAR)
		var_gone(p);
	if (h->kind == K_MEMBER)
		member_gone(p);
	h->magic = 0;
	(free)(h);
}

static int
table_kind(struct livepatch_shadow_table *t)
{
	struct kmhdr *h;

	if (t == &livepatch_shadow_first)
		return (K_TABLE);
	h = (struct kmhdr *)t - 1;
	MUST(h->magic == MAGIC);
	return (h->kind);
}

/* -- the model ---------------------------------------------------------- */

#define	NIDS	4
static const uintptr_t idval[NIDS] = { 0x10, 0x1234, 0x77, 0xdead0000 };
/* WAITING: its destructor ran, its record is in livepatch_shadow_late. */
enum { ALIVE = 1, DYING, WAITING, DEAD };

struct mobj;
struct mvar {
	struct mobj	*o;
	int		id;
	int		state;
	u_int		allowed;	/* destructors: 1 none, 2 a, 4 b */
	bool		dtor_called;
	void		*data;
	u_long		seen, lseen;
	struct mobj	*within;	/* the object it is inside of, if any */
	struct mvar	*wnext, *wprev;	/* on the list of that object */
};

struct mobj {
	char		*p;
	struct mvar	*v[NIDS];	/* the one of each id in the table */
	u_int		nalive;
	struct mvar	*whead;		/* the variables inside this object */
	u_int		nlinks;
};

static struct mobj *objs;
static struct mvar **vars;	/* by tag, the first word of the data */
static u_long nvars, cvars, alive, dying, waiting, links;
static u_long per_id[NIDS];	/* variables in the table, by id */
static int fdtor[NIDS];		/* -1: not followed; else the destructor */

static void dtor_a(void *obj, void *data);
static void dtor_b(void *obj, void *data);
static livepatch_shadow_dtor_t *const dtorfn[3] = { NULL, dtor_a, dtor_b };

/* What another CPU must not touch while the operation runs. */
static struct mobj *excl_obj, *excl_base;
static int excl_id = -1;
static bool walking;		/* the operation is free_all */

/* Statistics, for the test to see what the runs reached. */
static u_long nested, dtors, rchecked, rkept, grew, shrank, maxchains,
    ngone, begun_walking, prev_chains, nwithin, nlfreed, nlate_most;

/* -- the model of the members ------------------------------------------- */

/* Memory, with objects at any place in it. */
#define	NREGIONS	5
struct region {
	char	*p;
	size_t	size;
};
static struct region regions[NREGIONS];
struct memobj {
	const char *p;
	char	*data[NMIDS];
	unsigned char fill[NMIDS];
	u_int	nalive;
};
static struct memobj *mobjs;
static u_long nmobj, malive;
static struct memobj *excl_mobj;	/* as excl_obj */
static bool *going;		/* its memory is being freed: nobody uses it */
static bool dropping;		/* the operation gives members up */
/* The patches: which members each wants, and whether it does now. */
#define	NPATCHES	4
struct patch {
	struct livepatch_member m[NMIDS];
	size_t	n;
	bool	wants;
};
static struct patch patches[NPATCHES];
static u_long nmade, nmfreed, nmlost, nmspare, nmpeek, nmtold, nmpart,
    nmnobody;

static void lost_member(struct memobj *o);

static int
wanted(int id)
{
	size_t j;
	int i, n;

	for (i = n = 0; i < NPATCHES; i++) {
		for (j = 0; patches[i].wants && j < patches[i].n; j++)
			n += patches[i].m[j].id == midval[id];
	}
	return (n);
}

static void
forget(struct memobj *o, int id)
{
	if (o->data[id] == NULL)
		return;
	o->data[id] = NULL;
	malive--;
	if (--o->nalive == 0)
		lost_member(o);
}

/* The record is given back: it is nobody's member. */
static void
member_gone(struct livepatch_shadow *sh)
{
	u_long i;
	int id;

	for (i = 0; i < nmobj; i++) {
		for (id = 0; id < NMIDS; id++)
			MUST(mobjs[i].data[id] != sh->data);
	}
}

/* -- readers: frees on other CPUs, stopped between their two reads ------ */

#define	NREADERS	4
struct reader {
	bool		in;
	struct mobj	*o;
	struct memobj	*mo;	/* or this, whose memory is freed */
	struct livepatch_shadow_table *t;
	bool		kept;	/* the object had a variable all along */
};
static struct reader readers[NREADERS];

static void
reader_begin(struct mobj *o)
{
	int i;

	for (i = 0; i < NREADERS; i++) {
		if (!readers[i].in)
			break;
	}
	if (i == NREADERS)
		return;
	note("%*sreader %d begins, obj %ld (%u variables)", depth * 2, "",
	    i, (long)(o - objs), o->nalive);
	readers[i].in = true;
	readers[i].mo = NULL;
	readers[i].o = o;
	/* What the free reads first, in its critical section. */
	readers[i].t = livepatch_shadow_tab;
	readers[i].kept = o->nalive + o->nlinks > 0;
}

static void
reader_begin_member(struct memobj *o)
{
	int i;

	for (i = 0; i < NREADERS; i++) {
		if (!readers[i].in)
			break;
	}
	if (i == NREADERS)
		return;
	note("%*sreader %d begins, member object %ld (%u)", depth * 2, "",
	    i, (long)(o - mobjs), o->nalive);
	readers[i].in = true;
	readers[i].o = NULL;
	readers[i].mo = o;
	readers[i].t = livepatch_shadow_tab;
	readers[i].kept = o->nalive > 0;
}

static void
reader_end(struct reader *r)
{
	const void *place;
	struct livepatch_shadow *sh;

	if (!r->in)
		return;
	r->in = false;
	/* No free reads a table that was freed. */
	MUST(table_kind(r->t) == K_TABLE);
	place = r->mo != NULL ? (const void *)((uintptr_t)r->mo->p &
	    ~(uintptr_t)1023) : r->o->p;
	sh = LIST_FIRST(&r->t->heads[livepatch_shadow_hash(place) &
	    r->t->mask]);
	/* Nor finds the head empty while its object has a variable. */
	if (r->kept) {
		MUST(sh != NULL);
		rkept++;
	}
	rchecked++;
}

static struct mobj *pick_live(void);
static void op_reader_end(void);

/* In the middle of moving a chain, or of putting the next table in. */
static void
midway(void)
{
	if (!nesting || !chance(20))
		return;
	if (chance(50))
		op_reader_end();
	else if (chance(70))
		reader_begin(pick_live());
	else
		reader_begin_member(&mobjs[below(nmobj)]);
}

static void
lost(struct mobj *o)
{
	int i;

	for (i = 0; i < NREADERS; i++) {
		if (readers[i].in && readers[i].o == o)
			readers[i].kept = false;
	}
}

static void
lost_member(struct memobj *o)
{
	int i;

	for (i = 0; i < NREADERS; i++) {
		if (readers[i].in && readers[i].mo == o)
			readers[i].kept = false;
	}
}

/* -- the kernel's surroundings that the model watches ------------------ */

static void another(void);

static void
mtx_lock_spin(struct mtx *m)
{
	MUST(m == &livepatch_shadow_mtx);
	MUST(!m->held);
	MUST(critnest == 0);
	m->held = 1;
}

static void
mtx_unlock_spin(struct mtx *m)
{
	int nest, owned;

	MUST(m->held);
	m->held = 0;
	/*
	 * Between two pieces of a walk, often: the walk must begin again.
	 * On another CPU, whose thread holds no lock of this one's.
	 */
	if (depth == 0 && nesting && chance(walking && p_nest != 0 ? 50 :
	    p_nest)) {
		owned = kernel_object_owned;
		kernel_object_owned = 0;
		nest = thread0.td_critnest;
		thread0.td_critnest = 0;
		another();
		thread0.td_critnest = nest;
		kernel_object_owned = owned;
	}
}

static u_long fences, quiesces;

static void
cpus_fence_seq_cst(void)
{
	MUST(!livepatch_shadow_mtx.held);
	fences++;
}

/* The critical sections under way end: every reader goes on now. */
static void
quiesce_all_critical(void)
{
	int i;

	MUST(!livepatch_shadow_mtx.held);
	MUST(critnest == 0);
	MUST(fences > quiesces);
	quiesces = fences;
	for (i = 0; i < NREADERS; i++)
		reader_end(&readers[i]);
}

static void
table_gone(struct livepatch_shadow_table *t)
{
	struct livepatch_shadow_table *d;
	int i;

	MUST(t != livepatch_shadow_tab && t != livepatch_shadow_next);
	for (d = livepatch_shadow_done; d != NULL; d = d->older)
		MUST(d != t);
	/* Never while a free may still read it. */
	for (i = 0; i < NREADERS; i++)
		MUST(!readers[i].in || readers[i].t != t);
	memset(t->heads, 0, (t->mask + 1) * sizeof(t->heads[0]));
	ngone++;
}

static struct mvar *
var_of(void *data)
{
	uint64_t tag;

	memcpy(&tag, data, sizeof(tag));
	if (tag == 0)
		return (NULL);
	MUST(tag <= nvars);
	MUST(vars[tag]->data == data);
	return (vars[tag]);
}

static void
var_gone(struct livepatch_shadow *sh)
{
	struct mvar *v;

	/* None: a variable made for nothing, as one was there already. */
	if ((v = var_of(sh->data)) == NULL)
		return;
	MUST(v->state == DYING || v->state == WAITING);
	MUST(v->dtor_called || (v->allowed & 1) != 0);
	if (v->state == WAITING)
		waiting--;
	else
		dying--;
	v->state = DEAD;
}

static void another_from_dtor(void);

static void
dtor_called(int which, void *obj, void *data)
{
	struct mvar *v;

	MUST(!livepatch_shadow_mtx.held);
	MUST(critnest == 0);
	v = var_of(data);
	MUST(v != NULL);
	MUST(v->state == DYING);
	MUST(v->o->p == obj);
	MUST((v->allowed & (1u << which)) != 0);
	MUST(!v->dtor_called);
	v->dtor_called = true;
	dtors++;
	another_from_dtor();
}

static void
dtor_a(void *obj, void *data)
{
	dtor_called(1, obj, data);
}

static void
dtor_b(void *obj, void *data)
{
	dtor_called(2, obj, data);
}

/* The variable is inside b from now on (NULL: inside nothing). */
static void
set_within(struct mvar *v, struct mobj *b)
{
	struct mobj *w;

	if ((w = v->within) != NULL) {
		if (v->wprev != NULL)
			v->wprev->wnext = v->wnext;
		else
			w->whead = v->wnext;
		if (v->wnext != NULL)
			v->wnext->wprev = v->wprev;
		v->wnext = v->wprev = NULL;
		links--;
		if (--w->nlinks + w->nalive == 0)
			lost(w);
	}
	v->within = b;
	if (b != NULL) {
		v->wnext = b->whead;
		if (b->whead != NULL)
			b->whead->wprev = v;
		b->whead = v;
		b->nlinks++;
		links++;
	}
}

static void
dying_now(struct mvar *v, u_int allowed)
{
	MUST(v->state == ALIVE);
	v->state = DYING;
	v->allowed = allowed;
	v->o->v[v->id] = NULL;
	alive--;
	per_id[v->id]--;
	dying++;
	set_within(v, NULL);
	if (--v->o->nalive + v->o->nlinks == 0)
		lost(v->o);
}

static int
pick_dtor(void)
{
	return ((int)below(3));
}

/*
 * Another CPU leaves alone the object of the operation, the one it puts a
 * variable inside of, and every object that a variable of the first is
 * inside of (the one it was inside of included): a free of those would
 * take the variable along in the middle of the operation.
 */
static bool
left_alone(struct mobj *o)
{
	struct mvar *v;

	if (o == excl_obj || o == excl_base)
		return (true);
	for (v = o->whead; v != NULL; v = v->wnext) {
		if (v->o == excl_obj)
			return (true);
	}
	return (false);
}

static struct mobj *
pick_obj(void)
{
	struct mobj *o;

	do
		o = &objs[below(chance(10) ? MIN(nobj, NBOTH) : nobj)];
	while (depth != 0 && left_alone(o));
	return (o);
}

static bool
none_left(void)
{
	u_long i;

	for (i = 0; i < nobj; i++) {
		if (!left_alone(&objs[i]))
			return (false);
	}
	return (true);
}

/* One with a variable, mostly. */
static struct mobj *
pick_live(void)
{
	struct mobj *o;
	int i;

	for (i = 0; i < 8; i++) {
		o = pick_obj();
		if (o->nalive + o->nlinks != 0)
			return (o);
	}
	return (o);
}

static int
pick_id(void)
{
	int id;

	do
		id = (int)below(NIDS);
	while (depth != 0 && id == excl_id);
	return (id);
}

static int
pick_flags(void)
{
	return (chance(p_nowait) ? M_NOWAIT : M_WAITOK);
}

static size_t
pick_size(void)
{
	static const size_t sizes[] = { 8, 8, 16, 24, 40, 64, 100, 1000 };

	return (sizes[below(sizeof(sizes) / sizeof(sizes[0]))]);
}

/*
 * The table fits n variables when it is neither full nor sparse, by the
 * rule of the comment above the code.
 */
static bool
fits(u_long n, u_long chains)
{
	if (n >= chains * LIVEPATCH_SHADOW_LOAD &&
	    chains < LIVEPATCH_SHADOW_HASH_MAX)
		return (false);
	return (chains == LIVEPATCH_SHADOW_HASH ||
	    n * LIVEPATCH_SHADOW_SPARSE >= chains);
}

/* Whether the table must fit after the operation. */
static bool
must_fit(void)
{
	return (p_tabfail == 0 && p_nest == 0);
}

/* -- the operations ----------------------------------------------------- */

static void
op_alloc(struct mobj *o, int id, bool or_get, int flags, size_t size)
{
	struct mvar *v, *nv;
	void *data;
	size_t i;
	bool filling;

	note("%*s%s obj %ld id %d size %zu %s", depth * 2, "",
	    or_get ? "get_or_alloc" : "alloc", (long)(o - objs), id, size,
	    (flags & M_NOWAIT) != 0 ? "nowait" : "waitok");
	v = o->v[id];
	filling = livepatch_shadow_next != NULL;
	var_failed[depth] = false;
	data = or_get ? livepatch_shadow_get_or_alloc(o->p, idval[id], size,
	    flags) : livepatch_shadow_alloc(o->p, idval[id], size, flags);
	MUST(o->v[id] == v);
	if (v != NULL) {
		/* One is there: refused, or handed out. */
		MUST(data == (or_get ? v->data : NULL));
		return;
	}
	if (var_failed[depth]) {
		MUST(data == NULL);
		return;
	}
	MUST(data != NULL);
	MUST(((uintptr_t)data & (2 * sizeof(uintmax_t) - 1)) == 0);
	for (i = 0; i < size; i++)
		MUST(((char *)data)[i] == 0);
	if (nvars + 1 >= cvars) {
		cvars = cvars * 2 + 1024;
		vars = realloc(vars, cvars * sizeof(*vars));
		MUST(vars != NULL);
	}
	nv = calloc(1, sizeof(*nv));
	MUST(nv != NULL);
	vars[++nvars] = nv;
	nv->o = o;
	nv->id = id;
	nv->state = ALIVE;
	nv->data = data;
	memset(data, 0xa5, size);
	memcpy(data, &nvars, sizeof(nvars));
	o->v[id] = nv;
	o->nalive++;
	alive++;
	per_id[id]++;
	/* What was asked for before this one went in. */
	if (depth == 0 && must_fit() && !filling)
		MUST(livepatch_shadow_next != NULL ||
		    fits(alive - 1 + links + malive, livepatch_shadow_chains));
}

static void
op_huge(struct mobj *o, int id, int flags)
{
	long before;
	size_t size;

	size = SIZE_MAX - below(sizeof(struct livepatch_shadow));
	note("%*salloc obj %ld id %d size %#zx", depth * 2, "",
	    (long)(o - objs), id, size);
	before = in_use[K_VAR];
	MUST(livepatch_shadow_alloc(o->p, idval[id], size, flags) == NULL);
	MUST(in_use[K_VAR] == before);
}

static void
op_get(struct mobj *o, int id)
{
	struct mvar *v;

	note("%*sget obj %ld id %d", depth * 2, "", (long)(o - objs), id);
	v = o->v[id];
	MUST(livepatch_shadow_get(o->p, idval[id]) == (v ? v->data : NULL));
}

static void
op_free(struct mobj *o, int id, int d)
{
	struct mvar *v;
	bool filling;

	note("%*sfree obj %ld id %d dtor %d", depth * 2, "", (long)(o - objs),
	    id, d);
	filling = livepatch_shadow_next != NULL;
	if ((v = o->v[id]) != NULL)
		dying_now(v, 1u << d);
	livepatch_shadow_free(o->p, idval[id], dtorfn[d]);
	MUST(v == NULL || v->state == DEAD);
	if (depth == 0 && must_fit() && !filling && v != NULL)
		MUST(livepatch_shadow_next != NULL ||
		    fits(alive + links + malive, livepatch_shadow_chains));
}

static void
op_object_freed(struct mobj *o)
{
	struct mvar **gone, *v, *next;
	u_long n, inside;
	int id, late, saved;

	note("%*sobject_freed obj %ld (%u variables, %u inside)", depth * 2,
	    "", (long)(o - objs), o->nalive, o->nlinks);
	gone = calloc(NIDS + o->nlinks, sizeof(*gone));
	MUST(gone != NULL);
	/* Its variables, and those of the objects inside it. */
	for (id = n = 0; id < NIDS; id++) {
		if (fdtor[id] >= 0 && o->v[id] != NULL) {
			gone[n++] = o->v[id];
			dying_now(o->v[id], 1u << fdtor[id]);
		}
	}
	inside = n;
	for (v = o->whead; v != NULL; v = next) {
		next = v->wnext;
		if (fdtor[v->id] >= 0) {
			gone[n++] = v;
			dying_now(v, 1u << fdtor[v->id]);
		}
	}
	inside = n - inside;
	/*
	 * One in ten as a page (vm_page_free_prep()), half of those by a
	 * thread that holds the lock of kernel_object, as for a page of
	 * kmem_malloc(9): the records wait for a call that may sleep.
	 */
	late = chance(10);
	if (late) {
		saved = kernel_object_owned;
		kernel_object_owned = chance(50);
		livepatch_shadow_page_freed(o->p);
		kernel_object_owned = saved;
	} else
		livepatch_shadow_object_freed(o->p);
	nlfreed += inside;
	while (n > 0) {
		v = gone[--n];
		/*
		 * A call that may sleep on another CPU may have given a
		 * waiting record back already.
		 */
		if (!late || v->state == DEAD) {
			MUST(v->state == DEAD);
			continue;
		}
		MUST(v->state == DYING);
		MUST(v->dtor_called || (v->allowed & 1) != 0);
		v->state = WAITING;
		dying--;
		waiting++;
	}
	(free)(gone);
}

/* The variable of o with this id goes with b from now on (b == o: not). */
static void
op_within(struct mobj *o, int id, struct mobj *b, int flags)
{
	struct mvar *v;
	u_long n;
	int error;
	bool filling;

	note("%*swithin obj %ld id %d base %ld %s", depth * 2, "",
	    (long)(o - objs), id, (long)(b - objs),
	    (flags & M_NOWAIT) != 0 ? "nowait" : "waitok");
	v = o->v[id];
	n = alive + links + malive;
	filling = livepatch_shadow_next != NULL;
	link_failed[depth] = false;
	error = livepatch_shadow_within(o->p, idval[id], b->p, flags);
	MUST(o->v[id] == v);
	if (b != o && link_failed[depth]) {
		/* Nothing changed: a link it had stays where it was. */
		MUST(error == ENOMEM);
		return;
	}
	/* What was there before fits, as for a new variable. */
	if (depth == 0 && must_fit() && !filling)
		MUST(livepatch_shadow_next != NULL ||
		    fits(n, livepatch_shadow_chains));
	if (v == NULL) {
		MUST(error == ENOENT);
		return;
	}
	MUST(error == 0);
	set_within(v, b != o ? b : NULL);
	if (b != o)
		nwithin++;
}

/* An address that is no object's: nothing changes. */
static void
op_not_object(struct mobj *o)
{
	u_long a, d, n;
	char *p;

	p = o->p + (chance(50) ? 8 : 0x4008);
	note("%*sobject_freed obj %ld + %ld", depth * 2, "", (long)(o - objs),
	    (long)(p - o->p));
	a = alive;
	d = dtors;
	n = nested;
	livepatch_shadow_object_freed(p);
	/* Unless another CPU did something meanwhile. */
	MUST(nested != n || (alive == a && dtors == d));
}

static void
op_free_all(int id, int d)
{
	u_int allowed;
	u_long i;

	note("free_all id %d dtor %d (followed: %d)", id, d, fdtor[id]);
	/* An object freed during the walk takes its variable along. */
	allowed = (1u << d) | (fdtor[id] >= 0 ? 1u << fdtor[id] : 0);
	for (i = 0; i < nobj; i++) {
		if (objs[i].v[id] != NULL)
			dying_now(objs[i].v[id], allowed);
	}
	fdtor[id] = -1;
	excl_id = id;
	walking = true;
	livepatch_shadow_free_all(idval[id], dtorfn[d]);
	walking = false;
	MUST(dying == 0);
	/* What is left fits; nothing is being filled or left to free. */
	if (must_fit())
		MUST(livepatch_shadow_next == NULL &&
		    livepatch_shadow_done == NULL &&
		    fits(alive + links + malive, livepatch_shadow_chains));
}

static void
op_follow(int id, int d)
{
	note("follow id %d dtor %d (was %d)", id, d, fdtor[id]);
	fdtor[id] = d;
	livepatch_shadow_follow(idval[id], dtorfn[d]);
	MUST(livepatch_shadow_done == NULL || p_nest != 0);
}

static void
op_unfollow(int id)
{
	note("unfollow id %d (was %d)", id, fdtor[id]);
	fdtor[id] = -1;
	livepatch_shadow_unfollow(idval[id]);
	MUST(livepatch_shadow_done == NULL || p_nest != 0);
}

/* -- members */

static struct memobj *
pick_mobj(void)
{
	struct memobj *o;

	int i;

	for (i = 0; i < 100; i++) {
		o = &mobjs[below(nmobj)];
		if (depth == 0 || (o != excl_mobj && !going[o - mobjs]))
			return (o);
	}
	return (NULL);
}

static struct livepatch_member_kept *
kept(int id)
{
	struct livepatch_member_kept *k;

	LIST_FOREACH(k, &livepatch_members, link) {
		if (k->id == midval[id])
			return (k);
	}
	return (NULL);
}

static void
op_ref(struct memobj *o, int id)
{
	struct livepatch_member_kept *k;
	u_long before;
	size_t i;
	u_int spares;
	char *data;
	bool nest, onstack;

	if (dropping)
		return;
	nest = chance(30);
	onstack = depth == 0 && chance(3);
	note("%*sref member object %ld id %d%s%s", depth * 2, "",
	    (long)(o - mobjs), id, nest ? " in a critical section" : "",
	    onstack ? " on the stack" : "");
	k = kept(id);
	/*
	 * Code of a patch that is disabled may still be called.  (A patch
	 * that is being enabled has the member already.)
	 */
	MUST(k != NULL || wanted(id) == 0);
	if (k != NULL && wanted(id) == 0)
		return;
	spares = k == NULL ? 0 : k->nspares;
	before = livepatch_member_lost;
	thread0.td_critnest = nest;
	data = livepatch_member_ref(onstack ? stack + 8 : o->p, midval[id],
	    msize[id]);
	thread0.td_critnest = 0;
	MUST(data != NULL);
	if (onstack || o->data[id] == NULL) {
		for (i = 0; i < msize[id]; i++)
			MUST(data[i] == 0);
	}
	if (k == NULL) {
		MUST(data == (char *)livepatch_member_nobody);
		MUST(livepatch_member_lost > before);
		/* All share it: another CPU writes there, too, but not now. */
		if (depth == 0)
			memset(data, 1 + below(255), msize[id]);
		nmnobody++;
		return;
	}
	if (data == k->scratch) {
		/* Lost, and only when it had to be. */
		MUST(onstack || (o->data[id] == NULL &&
		    (nest || p_varfail != 0) && (spares == 0 || p_nest != 0)));
		MUST(livepatch_member_lost > before);
		nmlost++;
		return;
	}
	MUST(!onstack);
	if (o->data[id] != NULL) {
		MUST(o->data[id] == data);
		for (i = 0; i < msize[id]; i++)
			MUST((unsigned char)data[i] == o->fill[id]);
		return;
	}
	if (nest)
		nmspare++;
	nmade++;
	o->data[id] = data;
	o->fill[id] = 1 + below(255);
	memset(data, o->fill[id], msize[id]);
	o->nalive++;
	malive++;
}

static void
op_peek(struct memobj *o, int id)
{
	const unsigned char *data;
	size_t i;

	note("%*speek member object %ld id %d", depth * 2, "",
	    (long)(o - mobjs), id);
	data = livepatch_member_peek(o->p, midval[id]);
	nmpeek++;
	if (o->data[id] == NULL || dropping) {
		MUST(data == zero_region || dropping);
		return;
	}
	MUST((const char *)data == o->data[id]);
	for (i = 0; i < msize[id]; i++)
		MUST(data[i] == o->fill[id]);
}

/* The members of the objects in [start, start + size) go. */
static void
forget_in(uintptr_t start, size_t size)
{
	u_long i;
	int id;

	for (i = 0; i < nmobj; i++) {
		if ((uintptr_t)mobjs[i].p - start >= size)
			continue;
		if (depth == 0)
			going[i] = true;
		nmfreed += mobjs[i].nalive;
		for (id = 0; id < NMIDS; id++)
			forget(&mobjs[i], id);
	}
}

static void
op_memory_freed(void)
{
	static const size_t sizes[] = { 1, 8, 64, 100, 1024, 1025, 4096, 9000 };
	struct region *r;
	struct vm_page m, *pm;
	uintptr_t p, x;
	size_t size;
	int cpu, kind;

	r = &regions[below(NREGIONS)];
	kind = (int)below(10);
	if (kind < 3) {
		p = (uintptr_t)r->p;
		size = r->size;
	} else {
		if (chance(60))
			p = (uintptr_t)mobjs[below(nmobj)].p;
		else
			p = (uintptr_t)r->p + below(r->size);
		size = sizes[below(sizeof(sizes) / sizeof(sizes[0]))];
		if (chance(30))
			p -= below(size);
		nmpart++;
	}
	/* Another CPU leaves the object of the operation alone. */
	if (depth != 0 && excl_mobj != NULL) {
		x = (uintptr_t)excl_mobj->p;
		if (x - (p & ~(uintptr_t)4095) < size + 4 * 4096)
			return;
	}
	note("%*smemory freed at %#lx, %zu bytes, kind %d", depth * 2, "",
	    (u_long)p, size, kind);
	if (kind == 9) {
		/* A page: the objects in it, and in its struct vm_page. */
		p &= ~(uintptr_t)(PAGE_SIZE - 1);
		m.phys_addr = p;
		pm = &m;
		forget_in((uintptr_t)pm, sizeof(*pm));
		forget_in(p, PAGE_SIZE);
		kernel_object_owned = chance(50);
		livepatch_shadow_vmpage_freed(pm);
		kernel_object_owned = 0;
	} else if (kind == 8) {
		for (cpu = 0; cpu < NCPU; cpu++)
			forget_in(p + cpu * UMA_PCPU_ALLOC_SIZE, size);
		livepatch_shadow_item_freed((void *)p, size, true, chance(50));
	} else if (kind == 7) {
		forget_in(p, size);
		livepatch_shadow_item_freed((void *)p, size, false, true);
	} else {
		forget_in(p, size);
		livepatch_shadow_memory_freed((void *)p, size);
	}
}

static void
op_patch(void)
{
	struct linker_file lf;
	struct livepatch_member bad;
	struct patch *t;
	u_long i;
	int error, id;

	t = &patches[below(NPATCHES)];
	livepatch_lock.held = 1;
	if (chance(10)) {
		/* One of a size that cannot be, or is not that of the others. */
		id = (int)below(NMIDS);
		bad.name = "bad";
		bad.id = midval[id];
		bad.size = wanted(id) != 0 ? msize[id] + 1 :
		    LIVEPATCH_MEMBER_MAX + 1;
		note("a patch with a member of another size");
		error = livepatch_members_add(&bad, 1);
		MUST(error == (wanted(id) != 0 ? EEXIST : EINVAL));
	} else if (!t->wants || chance(20)) {
		note("patch %ld wants its members", (long)(t - patches));
		error = livepatch_members_add(t->m, t->n);
		MUST(error == 0);
		t->wants = true;
	} else {
		note("patch %ld goes", (long)(t - patches));
		t->wants = false;
		dropping = true;
		for (id = 0; id < NMIDS; id++) {
			for (i = 0; wanted(id) == 0 && i < nmobj; i++)
				forget(&mobjs[i], id);
		}
		if (chance(50))
			livepatch_members_remove(t->m, t->n);
		else {
			lf.address = t;
			lf.size = sizeof(*t);
			livepatch_members_left(&lf);
		}
		dropping = false;
	}
	livepatch_lock.held = 0;
	for (id = 0; id < NMIDS; id++) {
		MUST((kept(id) != NULL) == (wanted(id) != 0));
		if (kept(id) != NULL)
			MUST(kept(id)->size == msize[id]);
	}
}

static void
op_member(void)
{
	struct memobj *o;
	u_long r;
	int id;

	if ((o = pick_mobj()) == NULL)
		return;
	id = (int)below(NMIDS);
	r = below(100);
	if (r < 55) {
		if (depth == 0)
			excl_mobj = o;
		op_ref(o, id);
	} else if (r < 70) {
		if (depth == 0)
			excl_mobj = o;
		op_peek(o, id);
	} else if (r < 92 || depth != 0)
		op_memory_freed();
	else if (r < 96)
		reader_begin_member(o);
	else
		op_patch();
	if (depth == 0) {
		excl_mobj = NULL;
		memset(going, 0, nmobj * sizeof(*going));
	}
}

static void
op_reader_end(void)
{
	int i;

	i = (int)below(NREADERS);
	if (readers[i].in)
		note("%*sreader %d ends", depth * 2, "", i);
	reader_end(&readers[i]);
}

/*
 * What another CPU does whenever the mutex is let go: never on the object
 * the operation is about, nor with the id free_all walks; never follow,
 * unfollow or free_all, which wait for destructors.
 */
static void
one_nested(void)
{
	struct mobj *o;
	u_long gen, i, r;
	int id;

	if (chance(25)) {
		op_member();
		return;
	}
	r = below(100);
	o = r < 80 ? pick_live() : pick_obj();
	if (walking && r < 30) {
		/*
		 * Many at once, until a table is begun, and some more, which
		 * move chains ahead of the walk.
		 */
		gen = livepatch_shadow_gen;
		id = pick_id();
		for (i = 0; i < 64 && livepatch_shadow_gen == gen; i++) {
			op_alloc(o, id, false, pick_flags(), 8);
			o = pick_obj();
		}
		for (i = livepatch_shadow_gen != gen ? below(64) : 0; i > 0;
		    i--) {
			op_alloc(o, id, false, pick_flags(), 8);
			o = pick_obj();
		}
		return;
	}
	if (r < 25)
		op_alloc(o, pick_id(), false, pick_flags(), pick_size());
	else if (r < 35)
		op_alloc(o, pick_id(), true, pick_flags(), pick_size());
	else if (r < 42)
		op_get(o, pick_id());
	else if (r < 50)
		op_within(o, pick_id(), chance(15) ? o : pick_obj(),
		    pick_flags());
	else if (r < 65)
		op_free(o, pick_id(), pick_dtor());
	else if (r < 80)
		op_object_freed(o);
	else if (r < 85)
		op_not_object(o);
	else if (r < 93)
		reader_begin(o);
	else
		op_reader_end();
}

static void
another(void)
{
	u_long gen, d;

	if (none_left())
		return;
	gen = livepatch_shadow_gen;
	d = dying;
	depth = 1;
	nested++;
	one_nested();
	depth = 0;
	/* What it gave its destructors is done; the operation's may wait. */
	MUST(dying <= d);
	if (walking && livepatch_shadow_gen != gen)
		begun_walking++;
}

static void
another_from_dtor(void)
{
	/* A destructor under the lock of kernel_object cannot sleep. */
	if (depth == 0 && nesting && !kernel_object_owned && chance(p_nest))
		another();
}

/* -- the checks after every operation ----------------------------------- */

static u_long epoch;

static void
check_member(struct livepatch_shadow *sh, u_long *nm)
{
	struct memobj *o;
	u_long i;
	size_t j;
	int id;

	MUST(((struct kmhdr *)sh - 1)->kind == K_MEMBER);
	MUST(sh->other == NULL && !sh->islink);
	for (id = 0; id < NMIDS && midval[id] != sh->id; id++)
		;
	MUST(id < NMIDS && wanted(id) != 0);
	for (i = 0; i < nmobj && mobjs[i].p != sh->obj; i++)
		;
	MUST(i < nmobj);
	o = &mobjs[i];
	MUST(o->data[id] == sh->data);
	for (j = 0; j < msize[id]; j++)
		MUST((unsigned char)sh->data[j] == o->fill[id]);
	MUST(++*nm <= malive);
}

static void
check_table(struct livepatch_shadow_table *t, bool old, u_long *n,
    u_long *nl, u_long *nm)
{
	struct livepatch_shadow *sh;
	struct mvar *v;
	struct kmhdr *h;
	u_long i;

	MUST(table_kind(t) == K_TABLE);
	MUST(t->mask + 1 >= LIVEPATCH_SHADOW_HASH);
	MUST(t->mask + 1 <= LIVEPATCH_SHADOW_HASH_MAX);
	MUST(((t->mask + 1) & t->mask) == 0);
	MUST(t != &livepatch_shadow_first ||
	    t->heads == livepatch_shadows);
	MUST(t == &livepatch_shadow_first ||
	    t->heads == (struct livepatch_shadow_head *)(t + 1));
	for (i = 0; i <= t->mask; i++) {
		sh = LIST_FIRST(&t->heads[i]);
		if (sh == LIVEPATCH_SHADOW_MOVED) {
			/* Moved: the chains before the next to move. */
			MUST(old && livepatch_shadow_next != NULL &&
			    i < livepatch_shadow_moved);
			continue;
		}
		MUST(!old || livepatch_shadow_next == NULL ||
		    i >= livepatch_shadow_moved);
		for (; sh != NULL; sh = LIST_NEXT(sh, link)) {
			h = (struct kmhdr *)sh - 1;
			MUST(h->magic == MAGIC);
			MUST(*sh->link.le_prev == sh);
			MUST((livepatch_shadow_hash(sh->member ?
			    (const void *)((uintptr_t)sh->obj &
			    ~(uintptr_t)1023) : sh->obj) & t->mask) == i);
			if (sh->member) {
				check_member(sh, nm);
				continue;
			}
			if (sh->islink) {
				/* In the chain of the object it is inside. */
				MUST(h->kind == K_LINK);
				MUST(sh->other != NULL && !sh->other->islink &&
				    sh->other->other == sh);
				v = var_of(sh->other->data);
				MUST(v != NULL && v->state == ALIVE);
				MUST(v->within != NULL &&
				    v->within->p == sh->obj &&
				    idval[v->id] == sh->id);
				MUST(v->lseen != epoch);
				v->lseen = epoch;
				MUST(++*nl <= links);
				continue;
			}
			MUST(h->kind == K_VAR);
			v = var_of(sh->data);
			MUST(v != NULL);
			MUST(v->state == ALIVE);
			MUST(v->o->p == sh->obj && idval[v->id] == sh->id);
			MUST((sh->other != NULL) == (v->within != NULL));
			MUST(sh->other == NULL || (sh->other->islink &&
			    sh->other->other == sh));
			MUST(v->seen != epoch);
			v->seen = epoch;
			MUST(++*n <= alive);
		}
	}
}

static void
check(void)
{
	struct livepatch_shadow_table *t, *nt, *d;
	struct livepatch_shadow_follow *fl;
	struct livepatch_member_kept *k;
	struct livepatch_member_owner *o;
	struct livepatch_shadow *sh;
	u_long i, n, nl, nm, nml, nk, chains, ndone, nfl;
	int id;

	MUST(!livepatch_shadow_mtx.held);
	MUST(critnest == 0);
	MUST(depth == 0);
	MUST(dying == 0);
	MUST(livepatch_shadow_count == alive + malive);
	MUST(livepatch_shadow_links == links);
	/*
	 * The records of variables that went with a page, with their links,
	 * until a call that may sleep.
	 */
	n = nl = nml = 0;
	LIST_FOREACH(sh, &livepatch_shadow_late, link) {
		MUST(!sh->islink);
		if (sh->member) {
			nml++;
			continue;
		}
		MUST(sh->other == NULL || (sh->other->islink &&
		    sh->other->other == sh));
		n++;
		nl += sh->other != NULL;
	}
	MUST(n + nml == livepatch_shadow_nlate && n == waiting);
	MUST(in_use[K_VAR] == (long)(alive + n));
	MUST(in_use[K_LINK] == (long)(links + nl));
	nlate_most = MAX(nlate_most, n);
	/* The members that patches want, with their owners and spares. */
	nk = nl = 0;
	LIST_FOREACH(k, &livepatch_members, link) {
		for (id = 0; id < NMIDS && midval[id] != k->id; id++)
			;
		MUST(id < NMIDS && k->size == msize[id]);
		n = 0;
		LIST_FOREACH(o, &k->owners, link)
			n++;
		MUST(n != 0 && (int)n == wanted(id));
		nl += n;
		n = 0;
		LIST_FOREACH(sh, &k->spares, link)
			n++;
		MUST(n == k->nspares);
		nml += n;
		nk++;
	}
	MUST(nk == livepatch_members_kept);
	MUST(in_use[K_KEPT] == (long)nk && in_use[K_SCRATCH] == (long)nk &&
	    in_use[K_OWNER] == (long)nl);
	MUST(in_use[K_MEMBER] == (long)(malive + nml));
	t = livepatch_shadow_tab;
	nt = livepatch_shadow_next;
	chains = livepatch_shadow_chains;
	MUST(nt != t);
	MUST(chains == (nt != NULL ? nt->mask : t->mask) + 1);
	MUST(nt != NULL || livepatch_shadow_moved == 0);
	MUST(nt == NULL || livepatch_shadow_moved <= t->mask);
	/* Every variable and link once, in the chain of its hash. */
	epoch++;
	n = nl = nm = 0;
	check_table(t, true, &n, &nl, &nm);
	if (nt != NULL)
		check_table(nt, false, &n, &nl, &nm);
	MUST(n == alive && nl == links && nm == malive);
	/* A free that reads the table now goes on to the mutex. */
	for (i = 0; i < nobj; i++) {
		if (objs[i].nalive + objs[i].nlinks != 0)
			MUST(LIST_FIRST(&t->heads[livepatch_shadow_hash(
			    objs[i].p) & t->mask]) != NULL);
	}
	/* Tables done with: all moved, and the only others allocated. */
	ndone = 0;
	for (d = livepatch_shadow_done; d != NULL; d = d->older) {
		MUST(table_kind(d) == K_TABLE);
		MUST(d != t && d != nt && d != &livepatch_shadow_first);
		for (i = 0; i <= d->mask; i++)
			MUST(LIST_FIRST(&d->heads[i]) ==
			    LIVEPATCH_SHADOW_MOVED);
		MUST(++ndone < 100000);
	}
	MUST(in_use[K_TABLE] == (long)((t != &livepatch_shadow_first) +
	    (nt != NULL) + ndone));
	if (t != &livepatch_shadow_first && nt != &livepatch_shadow_first) {
		for (i = 0; i < LIVEPATCH_SHADOW_HASH; i++)
			MUST(LIST_FIRST(&livepatch_shadows[i]) ==
			    LIVEPATCH_SHADOW_MOVED);
	}
	/* The ids followed, with their destructors. */
	nfl = 0;
	LIST_FOREACH(fl, &livepatch_shadow_follows, link) {
		for (id = 0; id < NIDS && idval[id] != fl->id; id++)
			;
		MUST(id < NIDS);
		MUST(fdtor[id] >= 0 && dtorfn[fdtor[id]] == fl->dtor);
		MUST(fl->running == 0);
		MUST(++nfl <= NIDS);
	}
	for (id = 0, n = 0; id < NIDS; id++)
		n += fdtor[id] >= 0;
	MUST(nfl == n && livepatch_shadow_followed == n);
	MUST(in_use[K_FOLLOW] == (long)n);
	if (chains > prev_chains && prev_chains != 0)
		grew++;
	if (chains < prev_chains)
		shrank++;
	prev_chains = chains;
	if (chains > maxchains)
		maxchains = chains;
}

/* -- the run ------------------------------------------------------------ */

/* A run of allocations or frees of one id over neighbouring objects. */
static u_long burst, burst_at;
static int burst_id, burst_kind, burst_flags, burst_dtor;

static void
one_op(void)
{
	struct mobj *o;
	u_long r;
	int d, id;

	excl_obj = excl_base = NULL;
	excl_id = -1;
	if (burst != 0) {
		burst--;
		o = &objs[burst_at++ % nobj];
		excl_obj = o;
		if (burst_kind == 0)
			op_alloc(o, burst_id, false, burst_flags, 8);
		else if (burst_kind == 1)
			op_free(o, burst_id, burst_dtor);
		else if (burst_kind == 2)
			op_object_freed(o);
		else {
			/* Every variable of the object, one by one. */
			for (id = 0; id < NIDS; id++) {
				if (o->v[id] != NULL)
					op_free(o, id, burst_dtor);
			}
		}
		return;
	}
	if (chance(25)) {
		op_member();
		return;
	}
	r = below(1000);
	o = r < 600 ? pick_live() : pick_obj();
	excl_obj = o;
	id = pick_id();
	if (r < 230)
		op_alloc(o, id, false, pick_flags(), pick_size());
	else if (r < 320)
		op_alloc(o, id, true, pick_flags(), pick_size());
	else if (r < 390)
		op_get(o, id);
	else if (r < 450) {
		/* Another CPU leaves the base alone too. */
		excl_base = chance(15) ? o : pick_obj();
		op_within(o, id, excl_base, pick_flags());
	} else if (r < 570)
		op_free(o, id, pick_dtor());
	else if (r < 680)
		op_object_freed(o);
	else if (r < 720)
		op_not_object(o);
	else if (r < 730)
		op_huge(o, id, pick_flags());
	else if (r < 790)
		reader_begin(o);
	else if (r < 850)
		op_reader_end();
	else if (r < 880) {
		excl_obj = NULL;
		op_follow(id, pick_dtor());
	} else if (r < 900) {
		excl_obj = NULL;
		op_unfollow(id);
	} else if (r < 920) {
		excl_obj = NULL;
		/*
		 * Half of them for the id with the most variables: few are
		 * left at the end of the walk, and another CPU begins a
		 * smaller table then.
		 */
		for (d = 0; d < NIDS && chance(50); d++) {
			if (per_id[d] > per_id[id])
				id = d;
		}
		op_free_all(id, pick_dtor());
	} else if (r < 960) {
		note("burst: alloc id %d", id);
		burst = 1 + below(chance(50) ? 2 * nobj : 64);
		burst_at = (u_long)(o - objs);
		burst_id = id;
		burst_kind = 0;
		burst_flags = pick_flags();
	} else {
		burst_kind = r < 975 ? 1 : r < 990 ? 2 : 3;
		note("burst: %s id %d", burst_kind == 1 ? "free" :
		    burst_kind == 2 ? "object_freed" : "free all ids", id);
		burst = 1 + below(chance(50) ? nobj : 64);
		burst_at = (u_long)(o - objs);
		burst_id = id;
		burst_dtor = pick_dtor();
	}
}

/* The pieces of memory, the objects in them, and what the patches want. */
static void
members_setup(void)
{
	static const size_t sizes[NREGIONS] = { 48, 1500, 4096, 40000, 300000 };
	struct region *r;
	struct patch *t;
	uintptr_t p;
	u_long i, j;
	int id;

	for (i = 0; i < NREGIONS; i++) {
		regions[i].size = sizes[i];
		regions[i].p = (malloc)(sizes[i]);
		MUST(regions[i].p != NULL);
	}
	nmobj = 2 + below(300);
	mobjs = calloc(nmobj, sizeof(*mobjs));
	going = calloc(nmobj, sizeof(*going));
	MUST(mobjs != NULL && going != NULL);
	for (i = 0; i < nmobj; i++) {
		do {
			/* Some of them objects with variables too. */
			if (chance(10))
				p = (uintptr_t)objs[below(MIN(nobj, NBOTH))].p;
			else {
				r = &regions[below(NREGIONS)];
				p = (uintptr_t)r->p + 8 * below(chance(50) ?
				    MIN(r->size / 8, 64) : r->size / 8);
			}
			for (j = 0; j < i && (uintptr_t)mobjs[j].p != p; j++)
				;
		} while (j < i);
		mobjs[i].p = (const char *)p;
	}
	for (i = 0; i < NPATCHES; i++) {
		t = &patches[i];
		for (id = 0; id < NMIDS; id++) {
			if (!chance(60) && (id != NMIDS - 1 || t->n != 0))
				continue;
			t->m[t->n].name = "structure.member";
			t->m[t->n].id = midval[id];
			t->m[t->n].size = msize[id];
			t->n++;
		}
	}
}

int
main(int argc, char **argv)
{
	static const u_long nobjs[] = { 2, 3, 20, 150, 600, 1500 };
	static const u_int fails[] = { 0, 0, 3, 30, 100 };
	static const u_int nests[] = { 0, 2, 10, 40 };
	static const u_int nowaits[] = { 0, 50, 100 };
	u_long i;
	int id, d;

	if (argc != 2) {
		fprintf(stderr, "usage: %s seed\n", argv[0]);
		return (2);
	}
	seed = strtoull(argv[1], NULL, 0);
	rstate = seed;
	nobj = nobjs[below(6)];
	nops = 200 + below(3000);
	p_varfail = fails[below(5)];
	p_tabfail = fails[below(5)];
	p_nest = nests[below(4)];
	p_nowait = nowaits[below(3)];
	note("objects %lu operations %lu fail %u/%u nest %u nowait %u", nobj,
	    nops, p_varfail, p_tabfail, p_nest, p_nowait);
	objs = calloc(nobj, sizeof(*objs));
	MUST(objs != NULL);
	for (i = 0; i < nobj; i++) {
		/*
		 * The first begins a place of its own: its variables and its
		 * members are in one chain.
		 */
		objs[i].p = i == 0 ? aligned_alloc(1024, 1024) : (malloc)(48);
		MUST(objs[i].p != NULL);
	}
	members_setup();
	for (id = 0; id < NIDS; id++)
		fdtor[id] = -1;
	/* Most runs follow an id or two from the start. */
	for (id = 0; id < NIDS; id++) {
		if (chance(40))
			op_follow(id, pick_dtor());
	}
	check();
	for (opno = 1; opno <= nops; opno++) {
		nesting = true;
		one_op();
		nesting = false;
		check();
	}
	/* The end: everything goes, and the smallest table is left. */
	opno = 0;
	note("the end");
	inject = false;
	for (i = 0; i < NREADERS; i++)
		reader_end(&readers[i]);
	for (id = 0; id < NIDS; id++) {
		d = pick_dtor();
		op_free_all(id, d);
		check();
	}
	for (i = 0; i < nmobj; i++) {
		for (id = 0; id < NMIDS; id++)
			forget(&mobjs[i], id);
	}
	livepatch_lock.held = 1;
	for (i = 0; i < NPATCHES; i++)
		livepatch_members_remove(patches[i].m, patches[i].n);
	livepatch_lock.held = 0;
	livepatch_shadow_settle();
	MUST(in_use[K_MEMBER] == 0 && in_use[K_KEPT] == 0 &&
	    in_use[K_OWNER] == 0 && in_use[K_SCRATCH] == 0);
	MUST(livepatch_members_kept == 0);
	nmtold = told;
	MUST(alive == 0 && livepatch_shadow_count == 0);
	MUST(links == 0 && livepatch_shadow_links == 0);
	MUST(in_use[K_VAR] == 0 && in_use[K_FOLLOW] == 0 &&
	    in_use[K_LINK] == 0);
	MUST(livepatch_shadow_nlate == 0 &&
	    LIST_EMPTY(&livepatch_shadow_late));
	MUST(livepatch_shadow_followed == 0);
	MUST(livepatch_shadow_next == NULL && livepatch_shadow_done == NULL);
	MUST(livepatch_shadow_chains == LIVEPATCH_SHADOW_HASH);
	MUST(in_use[K_TABLE] ==
	    (livepatch_shadow_tab != &livepatch_shadow_first));
	printf("ok operations %lu nested %lu dtors %lu readers %lu kept %lu "
	    "grew %lu shrank %lu chains %lu gone %lu walks %lu fails %lu "
	    "within %lu inside %lu late %lu made %lu went %lu part %lu "
	    "lost %lu spare %lu peek %lu told %lu nobody %lu\n",
	    nops, nested, dtors, rchecked, rkept, grew, shrank, maxchains,
	    ngone, begun_walking, nfails, nwithin, nlfreed, nlate_most,
	    nmade, nmfreed, nmpart, nmlost, nmspare, nmpeek, nmtold,
	    nmnobody);
	for (i = 0; i < nobj; i++)
		(free)(objs[i].p);
	return (0);
}
