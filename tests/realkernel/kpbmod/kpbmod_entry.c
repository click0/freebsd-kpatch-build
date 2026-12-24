/*
 * kpbmod_entry.c — test module, functions that start with a test, a jump
 * and what else a stub can run (kpatch-build)
 *
 * For tests/realkernel/perthread.vm.  Seven functions written by hand, so
 * that their first instructions are known: the ones a stub runs in the
 * function's place while it is switched thread by thread.
 *
 * A file of its own, like kpbmod_nmi.c.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.3.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

/*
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
 *	kpbmod_entry_loop(int n, int sum)
 *	+0	push	%rbp
 *	+1	mov	%rsp, %rbp
 *	+4	nop of twelve bytes		sixteen with the frame: all
 *	+16	add	$5, %esi		a stub has room for; the loop
 *	+19	dec	%edi			starts right behind them
 *	+21	jne	+16
 *	+23	mov	%esi, %eax; pop %rbp; ret
 *
 *	kpbmod_entry_time(void)
 *	+0	rdtsc
 *	+2	lfence
 *	+5	mov	$6, %eax; ret
 *
 *	kpbmod_entry_push(uint32_t x)
 *	+0	push	$7			what the pop finds, in place
 *	+2	pause
 *	+4	bswap	%edi
 *	+6	pop	%rax; add %edi, %eax; ret
 *
 *	kpbmod_entry_bit(const uint32_t *flags)
 *	+0	btl	$3, (%rdi)		a bit of memory, into the carry
 *	+4	setb	%al			which nothing on the way to the
 *	+7	movzbl	%al, %eax		stub's jump may change
 *	+10	add	$9, %eax; ret
 *
 * The stub's copy of a short jump is four bytes longer, so the global
 * behind it in the third function is somewhere else from there twice
 * over.  debug.kpbmod.entry calls each of them, the first three and the
 * last both ways:
 *
 *	test 1 2 word 3 -1 1234 0 count 4 0 1 loop 15 time 6 push 8 bit 9 10
 *	test 101 102 word 103 -1 1234 0 count 104 0 1 loop 315 time 106
 *	    push 108 bit 109 110		with module-entry.patch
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
int	kpbmod_entry_loop(int, int);
int	kpbmod_entry_time(void);
int	kpbmod_entry_push(uint32_t);
int	kpbmod_entry_bit(const uint32_t *);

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

__asm__(
"	.section	.text.kpbmod_entry_loop,\"ax\",@progbits\n"
"	.globl	kpbmod_entry_loop\n"
"	.type	kpbmod_entry_loop,@function\n"
"kpbmod_entry_loop:\n"
"	push	%rbp\n"
"	mov	%rsp, %rbp\n"
"	.byte	0x66, 0x66, 0x66, 0x2e, 0x0f, 0x1f, 0x84, 0x00\n"
"	.byte	0x00, 0x00, 0x00, 0x00\n"	/* nopw %cs:0(%rax,%rax,1) */
"1:	add	$5, %esi\n"
"	dec	%edi\n"
"	.byte	0x75, 1b - . - 1\n"	/* jne 1b */
"	mov	%esi, %eax\n"
"	pop	%rbp\n"
"	ret\n"
"	.size	kpbmod_entry_loop,.-kpbmod_entry_loop\n"
"	.text\n");

__asm__(
"	.section	.text.kpbmod_entry_time,\"ax\",@progbits\n"
"	.globl	kpbmod_entry_time\n"
"	.type	kpbmod_entry_time,@function\n"
"kpbmod_entry_time:\n"
"	rdtsc\n"
"	lfence\n"
"	mov	$6, %eax\n"
"	ret\n"
"	.size	kpbmod_entry_time,.-kpbmod_entry_time\n"
"	.text\n");

__asm__(
"	.section	.text.kpbmod_entry_push,\"ax\",@progbits\n"
"	.globl	kpbmod_entry_push\n"
"	.type	kpbmod_entry_push,@function\n"
"kpbmod_entry_push:\n"
"	push	$7\n"
"	pause\n"
"	bswap	%edi\n"
"	pop	%rax\n"
"	add	%edi, %eax\n"
"	ret\n"
"	.size	kpbmod_entry_push,.-kpbmod_entry_push\n"
"	.text\n");

__asm__(
"	.section	.text.kpbmod_entry_bit,\"ax\",@progbits\n"
"	.globl	kpbmod_entry_bit\n"
"	.type	kpbmod_entry_bit,@function\n"
"kpbmod_entry_bit:\n"
"	btl	$3, (%rdi)\n"
"	setb	%al\n"
"	movzbl	%al, %eax\n"
"	add	$9, %eax\n"
"	ret\n"
"	.size	kpbmod_entry_bit,.-kpbmod_entry_bit\n"
"	.text\n");

static int
kpbmod_entry_show(SYSCTL_HANDLER_ARGS)
{
	char buf[128];
	uint32_t b[2];
	uint16_t w[2];
	uint8_t f[2];
	u_int calls;
	int c[2], e[2], t[2], x[2];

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
	b[0] = ~(1u << 3);
	b[1] = 1u << 3;
	e[0] = kpbmod_entry_bit(&b[0]);
	e[1] = kpbmod_entry_bit(&b[1]);
	snprintf(buf, sizeof(buf), "test %d %d word %d %d %x %x count %d %d %u "
	    "loop %d time %d push %d bit %d %d", t[0], t[1], x[0], x[1], w[0],
	    w[1], c[0], c[1], calls, kpbmod_entry_loop(3, 0),
	    kpbmod_entry_time(), kpbmod_entry_push(0x01000000), e[0], e[1]);
	return (sysctl_handle_string(oidp, buf, sizeof(buf), req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, entry,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_entry_show,
    "A", "what the functions of kpbmod_entry.c return");
