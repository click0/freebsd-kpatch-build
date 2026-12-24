/*
 * Copyright (c) 2026 Vladyslav V. Prodan
 *
 * SPDX-License-Identifier: BSD-2-Clause
 */

/*
 * subr_textown.c — who writes the kernel's text where (kpatch-build)
 *
 * The claims of sys/textown.h.  Always part of the kernel, so that the
 * DTrace providers can ask whether or not it has 'options LIVEPATCH'.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.3.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/ck.h>
#include <sys/eventhandler.h>
#include <sys/kernel.h>
#include <sys/linker.h>
#include <sys/lock.h>
#include <sys/malloc.h>
#include <sys/mutex.h>
#include <sys/queue.h>
#include <sys/smp.h>
#include <sys/sx.h>
#include <sys/sysctl.h>
#include <sys/textown.h>

#include <machine/cpufunc.h>

/*
 * A write that was kept out of a claimed place: the bytes its writer
 * wanted there, for the time the claim is gone.
 */
#define	TEXT_DEFERRED_MAX	64

struct text_deferred {
	uintptr_t	addr;
	uint8_t		len;
	uint8_t		bytes[TEXT_DEFERRED_LEN];
};

static const struct text_claim *volatile text_claims;
static u_long text_nclaims;
static u_long text_refusals;
static struct text_deferred text_deferrals[TEXT_DEFERRED_MAX];
static u_int text_ndeferrals;
static u_long text_deferrals_lost;
static struct mtx text_deferred_mtx;
MTX_SYSINIT(text_deferred, &text_deferred_mtx, "text deferred", MTX_SPIN);

SYSCTL_ULONG(_kern, OID_AUTO, text_claims, CTLFLAG_RD, &text_nclaims, 0,
    "Ranges of kernel text that their owner keeps other writers out of");
SYSCTL_ULONG(_kern, OID_AUTO, text_refusals, CTLFLAG_RD, &text_refusals, 0,
    "Times another writer of kernel text was kept out of such a range");
SYSCTL_UINT(_kern, OID_AUTO, text_deferred, CTLFLAG_RD, &text_ndeferrals, 0,
    "Writes kept out of such a range that wait for it to be given up");
SYSCTL_ULONG(_kern, OID_AUTO, text_deferred_lost, CTLFLAG_RD,
    &text_deferrals_lost, 0,
    "Writes kept out of such a range that could not be noted");

/*
 * The old claims are freed only after every CPU has taken an interrupt
 * since they were replaced: with interrupts disabled, the ones read stay.
 * They end with an empty range, which one pointer leads to: a CPU that
 * reads them while they are replaced gets the old or the new.
 */
static bool
text_in_claims(uintptr_t addr, size_t len)
{
	const struct text_claim *c;
	register_t intr;
	bool claimed;

	claimed = false;
	intr = intr_disable();
	c = (const struct text_claim *)atomic_load_acq_ptr(
	    (volatile uintptr_t *)&text_claims);
	for (; c != NULL && c->hi != 0 && !claimed; c++)
		claimed = addr < c->hi && addr + len > c->lo;
	intr_restore(intr);
	return (claimed);
}

bool
text_claimed(uintptr_t addr, size_t len)
{

	if (!text_in_claims(addr, len))
		return (false);
	atomic_add_long(&text_refusals, 1);
	return (true);
}

text_write_seen_t *text_write_seen;

/*
 * The last write that was kept out of a place is the one that counts: a
 * probe that was enabled and disabled again leaves its own bytes, which
 * are there already.
 */
bool
text_claimed_write(uintptr_t addr, const void *bytes, size_t len)
{
	struct text_deferred *d;
	u_int i;

	if (text_write_seen != NULL)
		text_write_seen(addr, bytes, len);
	if (!text_claimed(addr, len))
		return (false);
	if (len == 0 || len > TEXT_DEFERRED_LEN) {
		atomic_add_long(&text_deferrals_lost, 1);
		return (true);
	}
	mtx_lock_spin(&text_deferred_mtx);
	for (i = 0; i < text_ndeferrals; i++) {
		if (text_deferrals[i].addr == addr &&
		    text_deferrals[i].len == len)
			break;
	}
	if (i < TEXT_DEFERRED_MAX) {
		d = &text_deferrals[i];
		d->addr = addr;
		d->len = len;
		memcpy(d->bytes, bytes, len);
		if (i == text_ndeferrals)
			text_ndeferrals++;
	} else
		text_deferrals_lost++;
	mtx_unlock_spin(&text_deferred_mtx);
	return (true);
}

/*
 * No CPU holds the mutex while all are stopped: it is held with
 * interrupts disabled, and a CPU stops in an interrupt.
 */
void
text_deferred_run(void (*write)(uintptr_t, const uint8_t *, size_t))
{
	struct text_deferred *d;
	u_int i;

	for (i = 0; i < text_ndeferrals;) {
		d = &text_deferrals[i];
		if (text_in_claims(d->addr, d->len)) {
			i++;
			continue;
		}
		if (memcmp((const void *)d->addr, d->bytes, d->len) != 0)
			write(d->addr, d->bytes, d->len);
		*d = text_deferrals[--text_ndeferrals];
	}
}

size_t
text_deferred_bytes(uintptr_t addr, uint8_t bytes[TEXT_DEFERRED_LEN])
{
	const struct text_deferred *d;
	u_int i;

	for (i = 0; i < text_ndeferrals; i++) {
		d = &text_deferrals[i];
		if (d->addr == addr) {
			memcpy(bytes, d->bytes, d->len);
			return (d->len);
		}
	}
	return (0);
}

void
text_deferred_forget(uintptr_t lo, uintptr_t hi)
{
	u_int i;

	mtx_lock_spin(&text_deferred_mtx);
	for (i = 0; i < text_ndeferrals;) {
		if (text_deferrals[i].addr >= lo && text_deferrals[i].addr < hi)
			text_deferrals[i] = text_deferrals[--text_ndeferrals];
		else
			i++;
	}
	mtx_unlock_spin(&text_deferred_mtx);
}

const struct text_claim *
text_claims_set(struct text_claim *v, size_t n)
{
	const struct text_claim *old;

	if (v != NULL) {
		v[n].lo = 0;
		v[n].hi = 0;
	}
	old = text_claims;
	atomic_store_rel_ptr((volatile uintptr_t *)&text_claims,
	    (uintptr_t)v);
	text_nclaims = n;
	return (old);
}

/*
 * A function that a provider made no probes for because its entry was
 * claimed, and the provider's function that makes them.  The notes are
 * changed only under text_left_sx, which also keeps a provider's walk of
 * a file (text_provide_file()) and its walk of the notes
 * (text_provide_left()) apart: the second may come from another thread,
 * and the provider must make a function's probes only once.
 */
struct text_left {
	LIST_ENTRY(text_left) link;
	text_provide_t	*provide;
	struct linker_file *lf;
	int		symindx;
	linker_symval_t	symval;
};

static MALLOC_DEFINE(M_TEXTOWN, "textown",
    "What the providers of probes have noted");
static LIST_HEAD(, text_left) text_lefts =
    LIST_HEAD_INITIALIZER(text_lefts);
static u_int text_nleft;
static text_provide_t *text_walker;
static struct sx text_left_sx;
SX_SYSINIT(text_left, &text_left_sx, "text left");

SYSCTL_UINT(_kern, OID_AUTO, text_left, CTLFLAG_RD, &text_nleft, 0,
    "Functions a provider made no probes for while their entry was "
    "claimed");

static void
text_left_free(struct text_left *t)
{

	LIST_REMOVE(t, link);
	text_nleft--;
	free(t, M_TEXTOWN);
}

int
text_provide_file(struct linker_file *lf, text_provide_t *provide,
    void *arg)
{
	int error;

	sx_xlock(&text_left_sx);
	text_walker = provide;
	error = linker_file_function_listall(lf, provide, arg);
	text_walker = NULL;
	sx_xunlock(&text_left_sx);
	return (error);
}

bool
text_claimed_func(struct linker_file *lf, int symindx,
    struct linker_symval *symval)
{
	struct text_left *t;
	bool claimed;

	sx_assert(&text_left_sx, SA_XLOCKED);
	claimed = text_claimed((uintptr_t)symval->value, 1);
	if (!claimed && text_nleft == 0)
		return (false);
	LIST_FOREACH(t, &text_lefts, link) {
		if (t->lf == lf && t->symindx == symindx &&
		    t->provide == text_walker)
			break;
	}
	if (!claimed) {
		if (t != NULL)
			text_left_free(t);
		return (false);
	}
	if (t == NULL) {
		t = malloc(sizeof(*t), M_TEXTOWN, M_WAITOK);
		t->provide = text_walker;
		t->lf = lf;
		t->symindx = symindx;
		LIST_INSERT_HEAD(&text_lefts, t, link);
		text_nleft++;
	}
	t->symval = *symval;
	return (true);
}

/*
 * The provider gets the name DTrace gives the file's probes: its file
 * name without ".ko", as for the probes it made when it walked the file.
 */
void
text_provide_left(text_provide_t *provide)
{
	LIST_HEAD(, text_left) now;
	struct text_left *t, *next;
	char *name;
	size_t len;

	if (atomic_load_int(&text_nleft) == 0)
		return;
	LIST_INIT(&now);
	name = malloc(MAXPATHLEN, M_TEXTOWN, M_WAITOK);
	sx_xlock(&text_left_sx);
	LIST_FOREACH_SAFE(t, &text_lefts, link, next) {
		if (t->provide != provide ||
		    text_in_claims((uintptr_t)t->symval.value, 1))
			continue;
		LIST_REMOVE(t, link);
		text_nleft--;
		LIST_INSERT_HEAD(&now, t, link);
	}
	text_walker = provide;
	while ((t = LIST_FIRST(&now)) != NULL) {
		LIST_REMOVE(t, link);
		strlcpy(name, t->lf->filename, MAXPATHLEN);
		len = strlen(name);
		if (len > 3 && strcmp(name + len - 3, ".ko") == 0)
			name[len - 3] = '\0';
		(void)provide(t->lf, t->symindx, &t->symval, name);
		free(t, M_TEXTOWN);
	}
	text_walker = NULL;
	sx_xunlock(&text_left_sx);
	free(name, M_TEXTOWN);
}

void
text_provide_forget(text_provide_t *provide)
{
	struct text_left *t, *next;

	sx_xlock(&text_left_sx);
	LIST_FOREACH_SAFE(t, &text_lefts, link, next) {
		if (t->provide == provide)
			text_left_free(t);
	}
	sx_xunlock(&text_left_sx);
}

/*
 * Memory where a provider keeps copies of instructions.  The list is
 * read without a lock, with interrupts disabled or every CPU stopped,
 * also while it changes: a piece taken out of it, and the memory it
 * names, is given back only after every CPU has taken an interrupt.
 */
struct text_copies {
	CK_SLIST_ENTRY(text_copies) link;
	uintptr_t	lo;
	uintptr_t	hi;
};

static CK_SLIST_HEAD(, text_copies) text_copies =
    CK_SLIST_HEAD_INITIALIZER(text_copies);
static u_int text_ncopies;
static struct sx text_copies_sx;
SX_SYSINIT(text_copies, &text_copies_sx, "text copies");

SYSCTL_UINT(_kern, OID_AUTO, text_copies, CTLFLAG_RD, &text_ncopies, 0,
    "Pieces of memory where instructions with a probe on them are run");

void
text_copies_add(uintptr_t addr, size_t len)
{
	struct text_copies *c;

	c = malloc(sizeof(*c), M_TEXTOWN, M_WAITOK);
	c->lo = addr;
	c->hi = addr + len;
	sx_xlock(&text_copies_sx);
	CK_SLIST_INSERT_HEAD(&text_copies, c, link);
	text_ncopies++;
	sx_xunlock(&text_copies_sx);
}

static void
text_copies_round(void *arg __unused)
{
}

void
text_copies_gone(uintptr_t addr)
{
	struct text_copies *c;

	sx_xlock(&text_copies_sx);
	CK_SLIST_FOREACH(c, &text_copies, link) {
		if (c->lo == addr)
			break;
	}
	if (c != NULL) {
		CK_SLIST_REMOVE(&text_copies, c, text_copies, link);
		text_ncopies--;
	}
	sx_xunlock(&text_copies_sx);
	if (c == NULL)
		return;
	smp_rendezvous(smp_no_rendezvous_barrier, text_copies_round,
	    smp_no_rendezvous_barrier, NULL);
	free(c, M_TEXTOWN);
}

uintptr_t
text_copies_end(uintptr_t addr)
{
	const struct text_copies *c;

	CK_SLIST_FOREACH(c, &text_copies, link) {
		if (addr >= c->lo && addr < c->hi)
			return (c->hi);
	}
	return (0);
}

bool
text_copies_any(void)
{

	return (!CK_SLIST_EMPTY(&text_copies));
}

/*
 * Before DTrace takes the probes of a file that is unloaded away: from
 * then on no provider is given a function of it.  An unload that is
 * refused later leaves the file without its notes, and the functions
 * without probes until the provider is loaded again.  The live-patching
 * code, which may refuse, is asked before.
 */
static void
text_left_unload(void *arg __unused, struct linker_file *lf, int *error)
{
	struct text_left *t, *next;

	if (*error != 0)
		return;
	sx_xlock(&text_left_sx);
	LIST_FOREACH_SAFE(t, &text_lefts, link, next) {
		if (t->lf == lf)
			text_left_free(t);
	}
	sx_xunlock(&text_left_sx);
}

static void
text_left_init(void *arg __unused)
{

	EVENTHANDLER_REGISTER(kld_unload_try, text_left_unload, NULL,
	    EVENTHANDLER_PRI_FIRST + 1);
}
SYSINIT(text_left, SI_SUB_KLD, SI_ORDER_ANY, text_left_init, NULL);
