/*
 * data-harness.c — static data that sets change, enabled and disabled at
 * random (kpatch-build)
 *
 * test_fuzz_data.py writes the functions of kernel/sys/kern/kern_livepatch.c
 * that write static data (livepatch_vop_taken() to livepatch_rv_data()) to
 * data-body.c and compiles this file around them.  It makes up a few objects,
 * tables of vnode operations that take operations from one another and
 * classes of drivers that inherit methods, and patches that change them: the
 * records, as the tool makes them, and what a place has to hold with each.
 * Then it enables, replaces and disables sets, tries what is only to be tried,
 * writes to places as a sysctl does, asks the classes for their methods, and
 * has a module come and go, and compares the memory and what the kernel says
 * with what should be there.
 *
 * Usage: data-harness SEED CASES
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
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

#define	MIN(a, b)	((a) < (b) ? (a) : (b))
#ifndef EFTYPE
#define	EFTYPE		79
#endif
#define	nitems(x)	(sizeof((x)) / sizeof((x)[0]))
#define	__noinline	__attribute__((__noinline__))
#define	__DECONST(t, a)	((t)(uintptr_t)(const void *)(a))
#define	NOPS		5
#define	NVECS		5
#define	NCLS		6
#define	NDESC		6
#define	NSETS		4
#define	MAXREC		32
#define	PLAIN		96

struct vop_vector {
	struct vop_vector *vop_default;
	uintptr_t	vop_bypass;
	uintptr_t	op[NOPS];
	bool		registered;
};

/* sys/kobj.h, with a cache in which methods share a place. */
struct kobj_method {
	const int	*desc;
	uintptr_t	func;
};
typedef struct kobj_method kobj_method_t;
struct kobj_ops {
	kobj_method_t	*cache[4];
	struct kobj_class *cls;
};
struct kobj_class {
	const char	*name;
	const struct kobj_method *methods;
	size_t		size;
	struct kobj_class *const *baseclasses;
	unsigned	refs;
	struct kobj_ops	*ops;
};

typedef void *linker_file_t;

struct livepatch_md_data {
	const char	*set, *sym, *obj;
	int		sympos;
	int		flags;
	size_t		off, size;
	const void	*old_val, *new_val;
};
#define	LIVEPATCH_DATA_VOP	0x2
#define	LIVEPATCH_DATA_BYPASS	0x4
#define	LIVEPATCH_DATA_KOBJ	0x8

struct livepatch_target {
	int		unused;
};

struct livepatch_set;
struct livepatch_data {
	const struct livepatch_md_data *md;
	struct livepatch_set	*set;
	struct livepatch_target	*target;
	uintptr_t		addr;
	bool			on, undone, left;
};

struct livepatch_file {
	linker_file_t		lf;
	struct livepatch_data	*data;
	size_t			ndata;
	bool			given;
};

struct livepatch_set {
	struct livepatch_file	*file;
	const char		*name;
	bool			enabled;
};

struct livepatch_rv {
	struct livepatch_set	*set;
	struct livepatch_set	**replaced;
	size_t			nreplaced;
	bool			enable, dry;
	struct { const char *what; } busy;
};

/* The code of a patch: what livepatch_in_file() says is in one. */
#define	CODE(s)		(0x10000u * ((s) + 1))

static bool
livepatch_in_file(linker_file_t lf, const void *p, size_t n)
{
	uintptr_t lo = CODE((uintptr_t)lf - 1);

	return ((uintptr_t)p >= lo && (uintptr_t)p + n <= lo + 0x10000);
}

static void
livepatch_md_write_data(uintptr_t addr, const void *p, size_t n)
{

	/* Nothing wider than a word, and no word half written. */
	if (n == 0 || addr % sizeof(uintptr_t) + n > sizeof(uintptr_t))
		abort();
	memcpy((void *)addr, p, n);
}

#include "data-body.c"

static uint64_t state;

static uint32_t
rnd(uint32_t n)
{

	state = state * 6364136223846793005ULL + 1442695040888963407ULL;
	return ((uint32_t)(state >> 33) % n);
}

/*
 * The world.  The first tables and classes are the kernel's, the last two and
 * the second half of the bytes a module's, which can be away.
 */
struct world {
	uint8_t		plain[PLAIN];
	struct vop_vector v[NVECS];
	struct kobj_class c[NCLS];
};
#define	KERNVECS	3
#define	KERNCLS		4

static struct world src;	/* what the sources say */
static _Alignas(16) struct world mem;		/* what is there */
static _Alignas(16) struct world want;
static struct livepatch_target target;
static bool there;		/* the module is */

/* As vfs_vector_op_register(), over all, for tables from src or changed. */
static void
registered(struct world *w, int from, int to)
{
	struct vop_vector *v, *dv;
	int i, j;

	for (i = from; i < to; i++) {
		v = &w->v[i];
		for (j = 0; j < NOPS; j++) {
			dv = v;
			while (dv != NULL && dv->op[j] == 0 &&
			    dv->vop_bypass == 0)
				dv = dv->vop_default;
			if (dv != NULL)
				v->op[j] = dv->op[j];
		}
		dv = v;
		while (dv != NULL && dv->vop_bypass == 0)
			dv = dv->vop_default;
		if (dv != NULL)
			v->vop_bypass = dv->vop_bypass;
		for (j = 0; j < NOPS; j++) {
			if (v->op[j] == 0)
				v->op[j] = v->vop_bypass;
		}
		v->registered = true;
	}
}

static void
place(struct world *w, const struct world *s, int from, int to)
{
	int i;

	for (i = from; i < to; i++) {
		w->v[i] = s->v[i];
		if (s->v[i].vop_default != NULL)
			w->v[i].vop_default = &w->v[s->v[i].vop_default -
			    s->v];
	}
}

/* The methods of the classes, and what a class keeps of them. */
static const int desc[NDESC];
static kobj_method_t deflt[NDESC], nothing;
static kobj_method_t tables[NCLS][NDESC + 1];
static struct kobj_ops ops[NCLS];
static int inherits[NCLS];	/* the class it does from, or -1 */

struct patch {
	struct livepatch_file	file;
	struct livepatch_set	set;
	struct livepatch_md_data md[MAXREC];
	struct livepatch_data	data[MAXREC];
	_Alignas(16) uint8_t	old[MAXREC][24], new[MAXREC][24];
	kobj_method_t		tables[NCLS][NDESC + 1];
	struct world		src;		/* the patched sources */
};
static struct patch patches[NSETS];
/* Places that something else has written to, and what: one at a time. */
static int nchecks;

static size_t
where(const struct livepatch_md_data *md)
{

	return ((size_t)md->sympos + md->off);
}

static bool
in_module(size_t at)
{

	return (at < PLAIN ? at >= PLAIN / 2 : at < offsetof(struct world,
	    c[0]) ? at >= offsetof(struct world, v[KERNVECS]) :
	    at >= offsetof(struct world, c[KERNCLS]));
}

/* The methods of a class: some, in any order. */
static void
make_table(kobj_method_t *m, uintptr_t func)
{
	int i, n, start;

	start = rnd(NDESC);
	for (i = n = 0; i < NDESC; i++) {
		if (rnd(3) == 0)
			m[n++] = (kobj_method_t){
			    &desc[(start + i) % NDESC], func + rnd(1000) };
	}
	m[n] = (kobj_method_t){ NULL, 0 };
}

static kobj_method_t *
in_table(const kobj_method_t *m, const int *what)
{

	for (; m->desc != NULL; m++) {
		if (m->desc == what)
			return (__DECONST(kobj_method_t *, m));
	}
	return (NULL);
}

/* kobj_lookup_method(), for the class i of w. */
static kobj_method_t *
look(const struct world *w, int i, const int *what)
{
	kobj_method_t *ce;

	for (; i >= 0; i = inherits[i]) {
		ce = in_table(w->c[i].methods, what);
		if (ce != NULL)
			return (ce);
	}
	return (&deflt[what - desc]);
}

/* KOBJOPLOOKUP(), for a few methods of each class that has an object. */
static bool
methods_ok(void)
{
	kobj_method_t *ce, **cep;
	int i, j;

	for (i = 0; i < NCLS; i++) {
		if (mem.c[i].ops == NULL || (!there && i >= KERNCLS))
			continue;
		for (j = 0; j < NDESC; j++) {
			if (rnd(2) == 0)
				continue;
			cep = &mem.c[i].ops->cache[j % nitems(ops[i].cache)];
			ce = *cep;
			if (ce->desc != &desc[j])
				ce = *cep = look(&mem, i, &desc[j]);
			if (ce != look(&mem, i, &desc[j]))
				return (false);
		}
	}
	return (true);
}

static struct livepatch_md_data *
record(struct patch *p, size_t obj, size_t off, size_t size, int flags)
{
	struct livepatch_md_data *md;
	struct livepatch_data *d;
	size_t n;

	n = p->file.ndata++;
	if (n == MAXREC)
		abort();
	md = &p->md[n];
	d = &p->data[n];
	memset(d, 0, sizeof(*d));
	*md = (struct livepatch_md_data){ .sym = "place", .sympos = (int)obj,
	    .flags = flags, .off = off, .size = size, .old_val = p->old[n],
	    .new_val = p->new[n] };
	memset(p->old[n], 0, sizeof(p->old[n]));
	memset(p->new[n], 0, sizeof(p->new[n]));
	d->md = md;
	d->set = &p->set;
	d->target = in_module(obj + off) ? &target : NULL;
	d->addr = d->target == NULL || there ?
	    (uintptr_t)&mem + obj + off : 0;
	return (md);
}

static void
make_patch(int k)
{
	struct patch *p = &patches[k];
	struct livepatch_md_data *md;
	size_t at, n;
	int follows[NVECS], nf, i, j, r, o;
	uintptr_t val;
	bool seen[NVECS], changed[NCLS];

	memset(p, 0, sizeof(*p));
	p->file.lf = (linker_file_t)(uintptr_t)(k + 1);
	p->file.data = p->data;
	p->set.file = &p->file;
	p->set.name = "set";
	p->src = src;
	place(&p->src, &src, 0, NVECS);
	/* Bytes: a few places, which do not overlap. */
	for (at = rnd(12); at < PLAIN - 24; at += n + 1 + rnd(40)) {
		n = 1 + rnd(24);
		if (at < PLAIN / 2 && at + n > PLAIN / 2)
			n = PLAIN / 2 - at;
		md = record(p, at < PLAIN / 2 ? 0 : PLAIN / 2,
		    at < PLAIN / 2 ? at : at - PLAIN / 2, n, 1);
		memcpy(p->old[p->file.ndata - 1], src.plain + at, n);
		for (i = 0; i < (int)n; i++)
			p->src.plain[at + i] ^= 1 + rnd(255);
		memcpy(p->new[p->file.ndata - 1], p->src.plain + at, n);
		(void)md;
	}
	/* Operations of up to two tables; what takes them follows. */
	for (r = rnd(3); r > 0; r--) {
		i = rnd(NVECS);
		o = rnd(NOPS);
		for (j = 0; j < NVECS; j++) {
			if (p->src.v[j].op[o] != src.v[j].op[o])
				break;
		}
		if (j != NVECS)
			continue;	/* that operation is changed already */
		val = rnd(3) == 0 ? 0 : CODE(k) + rnd(0x1000);
		if (val == src.v[i].op[o])
			continue;
		p->src.v[i].op[o] = val;
		record(p, offsetof(struct world, v[i]),
		    offsetof(struct vop_vector, op[o]), sizeof(val),
		    1 | LIVEPATCH_DATA_VOP | (src.v[i].vop_bypass != 0 ?
		    LIVEPATCH_DATA_BYPASS : 0));
		memcpy(p->old[p->file.ndata - 1], &src.v[i].op[o],
		    sizeof(val));
		memcpy(p->new[p->file.ndata - 1], &val, sizeof(val));
		memset(seen, 0, sizeof(seen));
		follows[0] = i;
		nf = 1;
		seen[i] = true;
		for (i = 0; i < nf; i++) {
			for (j = 0; j < NVECS; j++) {
				if (seen[j] || src.v[j].vop_default !=
				    &src.v[follows[i]] ||
				    src.v[j].vop_bypass != 0 ||
				    src.v[j].op[o] != 0)
					continue;
				seen[j] = true;
				follows[nf++] = j;
				record(p, offsetof(struct world, v[j]),
				    offsetof(struct vop_vector, op[o]),
				    sizeof(val), 1 | LIVEPATCH_DATA_VOP);
			}
		}
	}
	/* Other methods for up to two classes; those that inherit follow. */
	memset(changed, 0, sizeof(changed));
	for (r = rnd(3); r > 0; r--) {
		i = rnd(NCLS);
		if (changed[i])
			continue;
		changed[i] = true;
		make_table(p->tables[i], CODE(k) + rnd(0x1000));
		p->src.c[i].methods = p->tables[i];
		record(p, offsetof(struct world, c[i]),
		    offsetof(struct kobj_class, methods), sizeof(val),
		    1 | LIVEPATCH_DATA_KOBJ);
		memcpy(p->old[p->file.ndata - 1], &src.c[i].methods,
		    sizeof(val));
		memcpy(p->new[p->file.ndata - 1], &p->src.c[i].methods,
		    sizeof(val));
	}
	for (i = 0; i < NCLS; i++) {
		if (changed[i])
			continue;
		for (j = inherits[i]; j >= 0 && !changed[j];)
			j = inherits[j];
		if (j < 0)
			continue;
		md = record(p, offsetof(struct world, c[i]),
		    offsetof(struct kobj_class, methods), sizeof(val),
		    1 | LIVEPATCH_DATA_KOBJ);
		md->new_val = md->old_val;
	}
}

/* Memory with one patch, or none, in it: want. */
static void
fresh(const struct world *s)
{

	memset(&want, 0, sizeof(want));
	memcpy(want.plain, s->plain, PLAIN);
	memcpy(want.c, s->c, sizeof(want.c));
	place(&want, s, 0, NVECS);
	registered(&want, 0, KERNVECS);
	registered(&want, KERNVECS, NVECS);
}

static int
bad(long c, int step, const char *what)
{

	printf("case %ld, step %d: %s\n", c, step, what);
	return (1);
}

static bool
same(size_t at, const struct world *a, const struct world *b, size_t n)
{

	/* The module's memory counts only while the module is there. */
	return ((!there && in_module(at)) || memcmp((const uint8_t *)a + at,
	    (const uint8_t *)b + at, n) == 0);
}

/* Is every place of a table and every byte in mem what w has? */
static bool
compare(const struct world *w)
{
	size_t at;
	int i;

	for (at = 0; at < PLAIN; at++) {
		if (!same(at, &mem, w, 1))
			return (false);
	}
	for (i = 0; i < NVECS; i++) {
		if (!same(offsetof(struct world, v[i].op), &mem, w,
		    sizeof(w->v[i].op)))
			return (false);
	}
	for (i = 0; i < NCLS; i++) {
		if (!same(offsetof(struct world, c[i].methods), &mem, w,
		    sizeof(w->c[i].methods)))
			return (false);
	}
	return (true);
}

static struct patch *
enabled_patch(void)
{
	int i;

	for (i = 0; i < NSETS; i++) {
		if (patches[i].set.enabled)
			return (&patches[i]);
	}
	return (NULL);
}

/*
 * What should be there: the memory of the enabled patch, or of none, with
 * the bytes that something else has written over it.  A byte that a sysctl
 * has changed in a place is that sysctl's, and with it the whole place.
 */
static struct world model;

static int
one_case(long c)
{
	struct livepatch_set *rep[1];
	struct livepatch_rv rv;
	struct livepatch_data *d;
	struct patch *p, *now;
	struct world before, after;
	size_t at, i;
	int error, step, k, what;
	bool blocked, was_on[NSETS][MAXREC];

	memset(&src, 0, sizeof(src));
	memset(&mem, 0, sizeof(mem));
	for (i = 0; i < PLAIN; i++)
		src.plain[i] = rnd(256);
	for (k = 0; k < NVECS; k++) {
		if (k > 0 && rnd(5) != 0)
			src.v[k].vop_default = &src.v[rnd(k)];
		/* Few bypasses: some are those of the defaults. */
		if (k == 0 || rnd(3) == 0)
			src.v[k].vop_bypass = 0x100 + rnd(2);
		for (i = 0; i < NOPS; i++)
			src.v[k].op[i] = rnd(2) == 0 ? 0 : 0x200 + rnd(1000);
	}
	/* One without a table to take from has a bypass. */
	for (k = 0; k < NVECS; k++) {
		if (src.v[k].vop_default == NULL && src.v[k].vop_bypass == 0)
			src.v[k].vop_bypass = 0x102;
	}
	for (k = 0; k < NDESC; k++)
		deflt[k] = (kobj_method_t){ &desc[k], 0x300 + k };
	for (k = 0; k < NCLS; k++) {
		inherits[k] = k > 0 && rnd(3) != 0 ? (int)rnd(k) : -1;
		make_table(tables[k], 0x1000 * (k + 1));
		src.c[k].methods = tables[k];
		ops[k].cls = &mem.c[k];
		for (i = 0; i < nitems(ops[k].cache); i++)
			ops[k].cache[i] = &nothing;
	}
	there = rnd(4) != 0;
	memcpy(mem.plain, src.plain, PLAIN);
	memcpy(mem.c, src.c, sizeof(mem.c));
	for (k = 0; k < NCLS; k++)
		mem.c[k].ops = rnd(5) != 0 ? &ops[k] : NULL;
	place(&mem, &src, 0, NVECS);
	registered(&mem, 0, KERNVECS);
	registered(&mem, KERNVECS, NVECS);
	for (k = 0; k < NSETS; k++)
		make_patch(k);
	model = mem;

	for (step = 0; step < 40; step++) {
		now = enabled_patch();
		p = &patches[rnd(NSETS)];
		what = rnd(12);
		before = mem;
		for (k = 0; k < NSETS; k++) {
			for (i = 0; i < patches[k].file.ndata; i++)
				was_on[k][i] = patches[k].data[i].on;
		}
		memset(&rv, 0, sizeof(rv));
		if (what < 6 && p != now) {
			/* Enable p, for the one that is enabled. */
			rv.set = &p->set;
			rv.enable = true;
			rv.dry = what == 0;
			rep[0] = now != NULL ? &now->set : NULL;
			rv.replaced = rep;
			rv.nreplaced = now != NULL;
			error = livepatch_rv_data(&rv);
			/*
			 * What should happen: the places of now go back where
			 * they still have its values, and then p needs those
			 * of the build.
			 */
			fresh(&src);
			after = model;
			if (now != NULL) {
				for (i = 0; i < now->file.ndata; i++) {
					at = where(&now->md[i]);
					fresh(&now->src);
					if (memcmp((uint8_t *)&model + at,
					    (uint8_t *)&want + at,
					    now->md[i].size) != 0)
						continue;
					fresh(&src);
					memcpy((uint8_t *)&after + at,
					    (uint8_t *)&want + at,
					    now->md[i].size);
				}
			}
			fresh(&src);
			blocked = false;
			for (i = 0; i < p->file.ndata; i++) {
				at = where(&p->md[i]);
				if (!same(at, &after, &want, p->md[i].size))
					blocked = true;
			}
			if ((error != 0) != blocked)
				return (bad(c, step, blocked ?
				    "enabled over a value of something else" :
				    "refused for nothing"));
			if ((error != 0) != (rv.busy.what != NULL))
				return (bad(c, step, "no word of the place"));
			if (error == 0 && !rv.dry) {
				fresh(&p->src);
				for (i = 0; i < p->file.ndata; i++) {
					at = where(&p->md[i]);
					memcpy((uint8_t *)&after + at,
					    (uint8_t *)&want + at,
					    p->md[i].size);
				}
				model = after;
				p->set.enabled = true;
				if (now != NULL)
					now->set.enabled = false;
			} else {
				if (memcmp(&before, &mem, sizeof(mem)) != 0)
					return (bad(c, step, "something is "
					    "changed though the set is not"));
				for (k = 0; k < NSETS; k++) {
					for (i = 0; i < patches[k].file.ndata;
					    i++) {
						d = &patches[k].data[i];
						if (d->on != was_on[k][i])
							return (bad(c, step,
							    "a place forgotten"
							    ));
					}
				}
			}
		} else if (what < 8 && now != NULL) {
			rv.set = &now->set;
			error = livepatch_rv_data(&rv);
			if (error != 0)
				return (bad(c, step, "disable refused"));
			for (i = 0; i < now->file.ndata; i++) {
				at = where(&now->md[i]);
				fresh(&now->src);
				if (memcmp((uint8_t *)&model + at,
				    (uint8_t *)&want + at,
				    now->md[i].size) != 0) {
					if (now->data[i].addr != 0 &&
					    !now->data[i].left)
						return (bad(c, step, "nothing "
						    "said of a place left"));
					continue;
				}
				if (now->data[i].left)
					return (bad(c, step, "a place said to "
					    "be left"));
				fresh(&src);
				memcpy((uint8_t *)&model + at,
				    (uint8_t *)&want + at, now->md[i].size);
			}
			now->set.enabled = false;
		} else if (what == 8) {
			/* A sysctl, on one byte of the data. */
			at = rnd(PLAIN);
			if (there || !in_module(at)) {
				((uint8_t *)&mem)[at] ^= 1 + rnd(255);
				((uint8_t *)&model)[at] =
				    ((uint8_t *)&mem)[at];
			}
		} else if (what == 9) {
			/* And what it wrote is taken back. */
			fresh(now != NULL ? &now->src : &src);
			for (at = 0; at < PLAIN; at++) {
				if (!same(at, &mem, &want, 1)) {
					mem.plain[at] = want.plain[at];
					model.plain[at] = want.plain[at];
				}
			}
		} else if (what == 10 && there) {
			/* The module goes: livepatch_unbind(). */
			there = false;
			for (k = 0; k < NSETS; k++) {
				for (i = 0; i < patches[k].file.ndata; i++) {
					d = &patches[k].data[i];
					if (d->target == NULL)
						continue;
					d->addr = 0;
					d->on = d->left = false;
				}
			}
			memset(mem.plain + PLAIN / 2, 0xee, PLAIN / 2);
			memset(&mem.v[KERNVECS], 0xee, sizeof(mem.v[0]) *
			    (NVECS - KERNVECS));
			memset(&mem.c[KERNCLS], 0xee, sizeof(mem.c[0]) *
			    (NCLS - KERNCLS));
		} else if (what == 11 && !there) {
			/* It comes, and its tables are registered later. */
			there = true;
			memcpy(mem.plain + PLAIN / 2, src.plain + PLAIN / 2,
			    PLAIN / 2);
			place(&mem, &src, KERNVECS, NVECS);
			memcpy(&mem.c[KERNCLS], &src.c[KERNCLS],
			    sizeof(mem.c[0]) * (NCLS - KERNCLS));
			for (k = 0; k < NSETS; k++) {
				for (i = 0; i < patches[k].file.ndata; i++) {
					d = &patches[k].data[i];
					if (d->target == NULL)
						continue;
					d->addr = (uintptr_t)&mem +
					    where(d->md);
				}
			}
			if (now != NULL) {
				if (livepatch_data_blocked(&now->set,
				    &target) != NULL)
					return (bad(c, step, "a module kept "
					    "out"));
				livepatch_data_on(&now->set, &target, false);
			}
			registered(&mem, KERNVECS, NVECS);
			for (k = KERNCLS; k < NCLS; k++) {
				for (i = 0; i < nitems(ops[k].cache); i++)
					ops[k].cache[i] = &nothing;
				mem.c[k].ops = &ops[k];
			}
			fresh(now != NULL ? &now->src : &src);
			memcpy(model.plain + PLAIN / 2, want.plain +
			    PLAIN / 2, PLAIN / 2);
			memcpy(&model.c[KERNCLS], &want.c[KERNCLS],
			    sizeof(mem.c[0]) * (NCLS - KERNCLS));
			/* The tables of the kernel cannot have changed. */
			memcpy(&model.v[KERNVECS], &want.v[KERNVECS],
			    sizeof(mem.v[0]) * (NVECS - KERNVECS));
		} else
			continue;
		nchecks++;
		if (!compare(&model))
			return (bad(c, step, "the memory is not what it "
			    "should be"));
		if (!methods_ok())
			return (bad(c, step, "a class goes on with a method "
			    "it had before"));
		now = enabled_patch();
		for (k = 0; k < NSETS; k++) {
			for (i = 0; i < patches[k].file.ndata; i++) {
				d = &patches[k].data[i];
				if (d->undone && d->on)
					return (bad(c, step, "a place both "
					    "ways"));
				if (d->on != (&patches[k] == now &&
				    d->addr != 0))
					return (bad(c, step, "the wrong set "
					    "has a place"));
			}
		}
	}
	return (0);
}

int
main(int argc, char **argv)
{
	long c, n;

	state = strtoull(argc > 1 ? argv[1] : "1", NULL, 0) * 2 + 1;
	n = argc > 2 ? strtol(argv[2], NULL, 0) : 1000;
	for (c = 0; c < n; c++) {
		if (one_case(c) != 0)
			return (1);
	}
	printf("%ld cases, %d steps\n", n, nchecks);
	return (0);
}
