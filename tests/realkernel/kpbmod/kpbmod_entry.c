/*
 * kpbmod_entry.c — test module, functions that start with a test, a jump
 * and what else a stub can run (kpatch-build)
 *
 * For tests/realkernel/perthread.vm.  Three functions written by hand, so
 * that their first instructions are known: the ones a stub runs in the
 * function's place while it is switched thread by thread.
 *
 *	kpbmod_entry_test(const uint8_t *flags)
 *	+0	testb	$1, (%rdi)		a test of a byte
 *	+3	jne	+15			a jump with 32 bits of distance
 *	+9	mov	$1, %eax; ret
 *	+15	mov	$2, %eax; ret
 *
 *	kpbmod_entry_word(uint16_t *p, int x)
 *	+0	test	%esi, %esi
 *	+2	js	+15			a short jump
 *	+4	movw	$0x1234, (%rdi)		16 bits
 *	+9	mov	$3, %eax; ret
 *	+15	mov	$-1, %eax; ret
 *
 *	kpbmod_entry_count(int x)
 *	+0	test	%edi, %edi
 *	+2	je	+17			a short jump
 *	+4	lock incl kpbmod_entry_calls(%rip)
 *	+11	mov	$4, %eax; ret
 *	+17	xor	%eax, %eax; ret
 *
 * The stub's copy of a short jump is four bytes longer, so the global
 * behind it in the third function is somewhere else from there twice
 * over.  debug.kpbmod.entry calls each of them both ways:
 *
 *	test 1 2 word 3 -1 1234 0 count 4 0 1		as built
 *	test 101 102 word 103 -1 1234 0 count 104 0 1	module-entry.patch
 *
 * A file of its own, like kpbmod_nmi.c.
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

#include <machine/atomic.h>

#include "kpbmod.h"

int	kpbmod_entry_test(const uint8_t *);
int	kpbmod_entry_word(uint16_t *, int);
int	kpbmod_entry_count(int);

u_int	kpbmod_entry_calls;	/* what kpbmod_entry_count() counts */

__asm__(
"	.section	.text.kpbmod_entry_test,\"ax\",@progbits\n"
"	.globl	kpbmod_entry_test\n"
"	.type	kpbmod_entry_test,@function\n"
"kpbmod_entry_test:\n"
"	testb	$1, (%rdi)\n"
"	.byte	0x0f, 0x85\n"		/* jne 1f, in its long form */
"	.long	1f - . - 4\n"
"	mov	$1, %eax\n"
"	ret\n"
"1:	mov	$2, %eax\n"
"	ret\n"
"	.size	kpbmod_entry_test,.-kpbmod_entry_test\n"
"	.text\n");

__asm__(
"	.section	.text.kpbmod_entry_word,\"ax\",@progbits\n"
"	.globl	kpbmod_entry_word\n"
"	.type	kpbmod_entry_word,@function\n"
"kpbmod_entry_word:\n"
"	test	%esi, %esi\n"
"	.byte	0x78, 1f - . - 1\n"	/* js 1f, in its short form */
"	movw	$0x1234, (%rdi)\n"
"	mov	$3, %eax\n"
"	ret\n"
"1:	mov	$-1, %eax\n"
"	ret\n"
"	.size	kpbmod_entry_word,.-kpbmod_entry_word\n"
"	.text\n");

__asm__(
"	.section	.text.kpbmod_entry_count,\"ax\",@progbits\n"
"	.globl	kpbmod_entry_count\n"
"	.type	kpbmod_entry_count,@function\n"
"kpbmod_entry_count:\n"
"	test	%edi, %edi\n"
"	.byte	0x74, 1f - . - 1\n"	/* je 1f, in its short form */
"	lock incl kpbmod_entry_calls(%rip)\n"
"	mov	$4, %eax\n"
"	ret\n"
"1:	xor	%eax, %eax\n"
"	ret\n"
"	.size	kpbmod_entry_count,.-kpbmod_entry_count\n"
"	.text\n");

static int
kpbmod_entry_show(SYSCTL_HANDLER_ARGS)
{
	char buf[96];
	uint16_t w[2];
	uint8_t f[2];
	u_int calls;
	int c[2], t[2], x[2];

	f[0] = 0;
	f[1] = 1;
	t[0] = kpbmod_entry_test(&f[0]);
	t[1] = kpbmod_entry_test(&f[1]);
	w[0] = w[1] = 0;
	x[0] = kpbmod_entry_word(&w[0], 1);
	x[1] = kpbmod_entry_word(&w[1], -1);
	calls = atomic_load_int(&kpbmod_entry_calls);
	c[0] = kpbmod_entry_count(1);
	c[1] = kpbmod_entry_count(0);
	calls = atomic_load_int(&kpbmod_entry_calls) - calls;
	snprintf(buf, sizeof(buf), "test %d %d word %d %d %x %x count %d %d %u",
	    t[0], t[1], x[0], x[1], w[0], w[1], c[0], c[1], calls);
	return (sysctl_handle_string(oidp, buf, sizeof(buf), req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, entry,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_entry_show,
    "A", "what the functions of kpbmod_entry.c return");
