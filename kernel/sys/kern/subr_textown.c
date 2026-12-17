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
 * Version: 0.2.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/lock.h>
#include <sys/mutex.h>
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

int
text_deferred_byte(uintptr_t addr)
{
	u_int i;

	for (i = 0; i < text_ndeferrals; i++) {
		if (text_deferrals[i].addr == addr)
			return (text_deferrals[i].bytes[0]);
	}
	return (-1);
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
