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
#include <sys/sysctl.h>
#include <sys/textown.h>

#include <machine/cpufunc.h>

static const struct text_claim *text_claims;
static u_long text_nclaims;
static u_long text_refusals;

SYSCTL_ULONG(_kern, OID_AUTO, text_claims, CTLFLAG_RD, &text_nclaims, 0,
    "Ranges of kernel text that their owner keeps other writers out of");
SYSCTL_ULONG(_kern, OID_AUTO, text_refusals, CTLFLAG_RD, &text_refusals, 0,
    "Times another writer of kernel text was kept out of such a range");

/*
 * The claims are replaced only with every CPU stopped, and the old ones
 * freed after that: with interrupts disabled, nothing changes under the
 * loop.
 */
bool
text_claimed(uintptr_t addr, size_t len)
{
	const struct text_claim *c;
	register_t intr;
	u_long i;
	bool claimed;

	claimed = false;
	intr = intr_disable();
	c = text_claims;
	for (i = 0; i < text_nclaims && !claimed; i++)
		claimed = addr < c[i].hi && addr + len > c[i].lo;
	intr_restore(intr);
	if (claimed)
		atomic_add_long(&text_refusals, 1);
	return (claimed);
}

const struct text_claim *
text_claims_set(const struct text_claim *v, size_t n)
{
	const struct text_claim *old;

	old = text_claims;
	text_claims = v;
	text_nclaims = n;
	return (old);
}
