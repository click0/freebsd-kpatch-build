/*
 * kpbmod_cold.c — test module, a function in two parts (kpatch-build)
 *
 * For tests/realkernel/cold.vm.  gcc moves what it takes for seldom run out
 * of a function: kpbmod_cold.cold is a function of its own for the symbol
 * table, but kpbmod_cold() jumps there and it jumps back into the middle.
 * clang, which builds the module here, does not do that, so the two are
 * written by hand.
 *
 *	kpbmod_cold(int hold)
 *		makes its frame
 *		hold is not 0: jumps to kpbmod_cold.cold
 *		0
 *	back:	adds 50 and returns
 *
 *	kpbmod_cold.cold
 *		calls kpbmod_cold_wait(), which returns 1
 *		jumps to back
 *
 * A thread that sleeps in kpbmod_cold_wait() has one address of the two on
 * its stack, in the second.
 *
 *	debug.kpbmod.cold	50		150	module-cold.patch
 *	debug.kpbmod.cold_hold	a write of 1 sleeps under the second part
 *				until 0 is written; a read gives the number
 *				of threads asleep
 *	debug.kpbmod.cold_got	what the last such call returned: 51, or 151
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
#include <sys/sysctl.h>

#include <machine/atomic.h>

#include "kpbmod.h"

int	kpbmod_cold(int);
int	kpbmod_cold_wait(int);

static int kpbmod_cold_held;	/* threads asleep in kpbmod_cold_wait() */
static int kpbmod_cold_gen;	/* a write of 0 moves it on */
static int kpbmod_cold_got;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, cold_got, CTLFLAG_RD, &kpbmod_cold_got,
    0, "what kpbmod_cold() returned to the last writer of cold_hold");

int
kpbmod_cold_wait(int hold __unused)
{
	int error, gen;

	gen = atomic_load_int(&kpbmod_cold_gen);
	atomic_add_int(&kpbmod_cold_held, 1);
	error = 0;
	while (atomic_load_int(&kpbmod_cold_gen) == gen &&
	    (error == 0 || error == EWOULDBLOCK))
		error = tsleep(&kpbmod_cold_gen, PCATCH, "kpbcold", hz / 10);
	atomic_subtract_int(&kpbmod_cold_held, 1);
	return (1);
}

#ifdef __aarch64__
__asm__(
"	.section	.text.unlikely.kpbmod_cold,\"ax\",@progbits\n"
"	.p2align	2\n"
"	.type	kpbmod_cold.cold,@function\n"
"kpbmod_cold.cold:\n"
"	bl	kpbmod_cold_wait\n"
"	b	.Lkpbmod_cold_back\n"
"	.size	kpbmod_cold.cold,.-kpbmod_cold.cold\n"
"	.section	.text.kpbmod_cold,\"ax\",@progbits\n"
"	.p2align	2\n"
"	.globl	kpbmod_cold\n"
"	.type	kpbmod_cold,@function\n"
"kpbmod_cold:\n"
"	stp	x29, x30, [sp, #-16]!\n"
"	mov	x29, sp\n"
"	cbz	w0, 1f\n"
"	b	kpbmod_cold.cold\n"
"1:	mov	w0, #0\n"
".Lkpbmod_cold_back:\n"
"	add	w0, w0, #50\n"
"	ldp	x29, x30, [sp], #16\n"
"	ret\n"
"	.size	kpbmod_cold,.-kpbmod_cold\n"
"	.text\n");
#else
__asm__(
"	.section	.text.unlikely.kpbmod_cold,\"ax\",@progbits\n"
"	.type	kpbmod_cold.cold,@function\n"
"kpbmod_cold.cold:\n"
"	call	kpbmod_cold_wait\n"
"	jmp	.Lkpbmod_cold_back\n"
"	.size	kpbmod_cold.cold,.-kpbmod_cold.cold\n"
"	.section	.text.kpbmod_cold,\"ax\",@progbits\n"
"	.globl	kpbmod_cold\n"
"	.type	kpbmod_cold,@function\n"
"kpbmod_cold:\n"
"	push	%rbp\n"
"	mov	%rsp, %rbp\n"
"	test	%edi, %edi\n"
"	jne	kpbmod_cold.cold\n"
"	xor	%eax, %eax\n"
".Lkpbmod_cold_back:\n"
"	add	$50, %eax\n"
"	pop	%rbp\n"
"	ret\n"
"	.size	kpbmod_cold,.-kpbmod_cold\n"
"	.text\n");
#endif

static int
kpbmod_cold_show(SYSCTL_HANDLER_ARGS)
{
	int v;

	v = kpbmod_cold(0);
	return (sysctl_handle_int(oidp, &v, 0, req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, cold,
    CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_cold_show,
    "I", "what kpbmod_cold() returns without its second part");

static int
kpbmod_cold_hold(SYSCTL_HANDLER_ARGS)
{
	int error, v;

	v = atomic_load_int(&kpbmod_cold_held);
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (v == 0) {
		atomic_add_int(&kpbmod_cold_gen, 1);
		wakeup(&kpbmod_cold_gen);
	} else
		kpbmod_cold_got = kpbmod_cold(1);
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, cold_hold,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_cold_hold,
    "I", "a write keeps the writer asleep under the second part of "
    "kpbmod_cold() until 0 is written");
