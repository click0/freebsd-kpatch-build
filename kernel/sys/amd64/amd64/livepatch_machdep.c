/*
 * Copyright (c) 2026 Vladyslav V. Prodan
 *
 * SPDX-License-Identifier: BSD-2-Clause
 */

/*
 * livepatch_machdep.c — kernel live patching: amd64 text redirection (kpatch-build)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.2.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

/*
 * A patched function starts with 'jmp rel32' (5 bytes) to its
 * replacement.  The bytes are written by one CPU while every other CPU
 * spins in a rendezvous with interrupts disabled (sys/kern/kern_livepatch.c),
 * so no CPU can execute them half written; each CPU then executes a
 * serializing instruction before it returns to other code.  No frame
 * layout is assumed: any function of at least 5 bytes qualifies.
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/endian.h>
#include <sys/errno.h>
#include <sys/proc.h>
#include <sys/livepatch.h>

#include <machine/cpufunc.h>
#include <machine/pcb.h>
#include <machine/psl.h>
#include <machine/segments.h>
#include <machine/specialreg.h>

#define	LIVEPATCH_JMP		0xe9
#define	LIVEPATCH_JMP_LEN	5
#define	LIVEPATCH_INT3		0xcc
#define	LIVEPATCH_CALL		0xe8	/* call rel32 */
#define	LIVEPATCH_CALL_LEN	5
#define	LIVEPATCH_GRP5		0xff	/* call *r/m is ff /2 */

int
livepatch_md_check(uintptr_t addr, size_t size, const char **why)
{
	if (size < LIVEPATCH_JMP_LEN) {
		*why = "function shorter than 5 bytes";
		return (EINVAL);
	}
	if (*(const volatile uint8_t *)addr == LIVEPATCH_INT3) {
		*why = "breakpoint at the entry (DTrace FBT probe?)";
		return (EBUSY);
	}
	return (0);
}

size_t
livepatch_md_redirect(uint8_t *insn, uintptr_t from, uintptr_t to)
{
	int64_t rel;

	rel = (int64_t)(to - (from + LIVEPATCH_JMP_LEN));
	if (rel < INT32_MIN || rel > INT32_MAX)
		return (0);
	insn[0] = LIVEPATCH_JMP;
	le32enc(insn + 1, (uint32_t)(int32_t)rel);
	return (LIVEPATCH_JMP_LEN);
}

/*
 * Kernel text is mapped read-only; with CR0.WP clear the CPU ignores that
 * for supervisor writes.  Interrupts are disabled here.  When the bytes fit
 * in one aligned quadword, they are written with a single store.
 */
void
livepatch_md_write(uintptr_t addr, const uint8_t *bytes, size_t len)
{
	volatile uint64_t *q;
	uintptr_t base;
	uint64_t v;
	u_long cr0;
	u_int shift;
	size_t i;

	cr0 = rcr0();
	load_cr0(cr0 & ~CR0_WP);
	base = addr & ~(uintptr_t)7;
	if (addr + len <= base + 8) {
		q = (volatile uint64_t *)base;
		v = *q;
		for (i = 0; i < len; i++) {
			shift = (addr - base + i) * 8;
			v &= ~((uint64_t)0xff << shift);
			v |= (uint64_t)bytes[i] << shift;
		}
		*q = v;
	} else {
		for (i = 0; i < len; i++)
			((volatile uint8_t *)addr)[i] = bytes[i];
	}
	load_cr0(cr0);
}

void
livepatch_md_sync(void)
{
	u_int regs[4];

	do_cpuid(0, regs);
}

uintptr_t
livepatch_md_sp(void)
{
	uintptr_t sp;

	__asm __volatile("movq %%rsp, %0" : "=r" (sp));
	return (sp);
}

void
livepatch_md_stack(struct thread *td, uintptr_t running_sp, uintptr_t *lo,
    uintptr_t *hi)
{
	uintptr_t base, top, sp;

	base = (uintptr_t)td->td_kstack;
	top = (uintptr_t)td_kstack_top(td);
	if (td->td_md.md_stack_base != NULL &&
	    (uintptr_t)td->td_md.md_stack_base > base &&
	    (uintptr_t)td->td_md.md_stack_base <= top)
		top = (uintptr_t)td->td_md.md_stack_base;
	sp = running_sp != 0 ? running_sp : td->td_pcb->pcb_rsp;
	/* Outside the stack (thread never ran, IST stack): all of it. */
	if (sp < base || sp >= top)
		sp = base;
	*lo = sp;
	*hi = top;
}

/*
 * Whether v is a return address: the bytes before it are a call, 'call
 * rel32' (e8) or 'call *r/m' (ff /2, 2 to 7 bytes, with or without a
 * prefix), and the call lies in [lo, v).  Only bytes of that range are
 * read.
 */
bool
livepatch_md_retaddr(uintptr_t v, uintptr_t lo)
{
	const uint8_t *p;
	u_int k, len, mod, rm;

	if (v >= lo + LIVEPATCH_CALL_LEN &&
	    *(const uint8_t *)(v - LIVEPATCH_CALL_LEN) == LIVEPATCH_CALL)
		return (true);
	for (k = 2; k <= 7 && v >= lo + k; k++) {
		p = (const uint8_t *)(v - k);
		if (p[0] != LIVEPATCH_GRP5 || ((p[1] >> 3) & 7) != 2)
			continue;
		mod = p[1] >> 6;
		rm = p[1] & 7;
		len = 2;
		if (mod != 3 && rm == 4) {		/* SIB byte */
			if (k < 3)
				continue;
			len++;
			if (mod == 0 && (p[2] & 7) == 5)
				len += 4;		/* no base: disp32 */
		}
		if (mod == 0 && rm == 5)		/* %rip-relative */
			len += 4;
		else if (mod == 1)
			len += 1;
		else if (mod == 2)
			len += 4;
		if (len == k)
			return (true);
	}
	return (false);
}

/*
 * Whether the word at w is the %rip of a context interrupted in the
 * kernel: the hardware part of a trap frame follows it (%cs with the
 * kernel code selector, then %rflags with bit 1 set and nothing above the
 * ID bit).  An interrupt, an exception or the rendezvous IPI leaves such a
 * frame on the stack of the thread it stopped.  top is the end of the
 * stack; nothing at or above it is read.
 */
bool
livepatch_md_trappc(const uintptr_t *w, uintptr_t top)
{
	uintptr_t cs, rflags;

	if ((uintptr_t)(w + 3) > top)
		return (false);
	cs = w[1] & 0xffff;		/* FRED keeps event data above it */
	rflags = w[2];
	return (cs == GSEL(GCODE_SEL, SEL_KPL) &&
	    (rflags & PSL_RESERVED_DEFAULT) != 0 &&
	    (rflags & ~(uintptr_t)(PSL_ID | (PSL_ID - 1))) == 0);
}
