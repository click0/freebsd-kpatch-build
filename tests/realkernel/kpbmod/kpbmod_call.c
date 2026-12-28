/*
 * kpbmod_call.c — test module, functions that start with a call, a return
 * or a jump (kpatch-build)
 *
 * For tests/realkernel/perthread.vm.  Two functions written by hand, whose
 * call lies under the jump that the entry gets while they are switched
 * thread by thread.  The stub makes the call in the function's place: it
 * pushes the address behind it and jumps.
 *
 * A file of its own, like kpbmod_nmi.c.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.4.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/sysctl.h>

#include <machine/atomic.h>

#include "kpbmod.h"

/*
 *	kpbmod_call_frame(int hold)
 *	+0	push	%rbp
 *	+1	mov	%rsp, %rbp
 *	+4	call	kpbmod_call_wait
 *	+9	add	$20, %eax; pop %rbp; ret
 *
 *	kpbmod_call_alone(int hold)
 *	+0	call	kpbmod_call_wait
 *	+5	add	$30, %eax; ret
 *
 * kpbmod_call_wait() returns 1, at once or, when it is asked to hold the
 * thread, after a write of 0 to debug.kpbmod.call_hold.  The thread that
 * sleeps in it has the address behind the call on its stack, and what
 * stands before that address in memory is no call while the entry leads
 * to a stub: a switch must see the thread all the same.
 *
 * And two that a stub leaves in the middle, as the callbacks of
 * bus_dmamap_load(9) start and as a loop does whose condition is behind it:
 *
 *	kpbmod_call_ret(int error, int *p)
 *	+0	test	%edi, %edi
 *	+2	je	+5
 *	+4	ret
 *	+5	movl	$40, (%rsi); ret
 *
 *	kpbmod_call_jump(int n, int v)
 *	+0	push	%rbp
 *	+1	mov	%rsp, %rbp
 *	+4	jmp	+11
 *	+6	add	$10, %esi; dec %edi
 *	+11	test	%edi, %edi
 *	+13	jne	+6
 *	+15	mov	%esi, %eax; pop %rbp; ret
 *
 *	debug.kpbmod.call	frame 21 alone 31 ret 7 40 jump 50
 *				frame 121 alone 131 ret 7 140 jump 140
 *							module-call.patch
 *	debug.kpbmod.call_hold	a write of 1 sleeps under the first, one of
 *				2 under the second; a read gives the number
 *				of threads asleep
 */

int	kpbmod_call_frame(int);
int	kpbmod_call_alone(int);
int	kpbmod_call_wait(int);
void	kpbmod_call_ret(int, int *);
int	kpbmod_call_jump(int, int);

static int kpbmod_call_held;	/* threads asleep in kpbmod_call_wait() */
static int kpbmod_call_gen;	/* a write of 0 moves it on */

int
kpbmod_call_wait(int hold)
{
	int error, gen;

	if (hold == 0)
		return (1);
	gen = atomic_load_int(&kpbmod_call_gen);
	atomic_add_int(&kpbmod_call_held, 1);
	error = 0;
	while (atomic_load_int(&kpbmod_call_gen) == gen &&
	    (error == 0 || error == EWOULDBLOCK))
		error = tsleep(&kpbmod_call_gen, PCATCH, "kpbcall", hz / 10);
	atomic_subtract_int(&kpbmod_call_held, 1);
	return (1);
}

__asm__(
"	.section	.text.kpbmod_call_frame,\"ax\",@progbits\n"
"	.globl	kpbmod_call_frame\n"
"	.type	kpbmod_call_frame,@function\n"
"kpbmod_call_frame:\n"
"	push	%rbp\n"
"	mov	%rsp, %rbp\n"
"	call	kpbmod_call_wait\n"
"	add	$20, %eax\n"
"	pop	%rbp\n"
"	ret\n"
"	.size	kpbmod_call_frame,.-kpbmod_call_frame\n"
"	.text\n");

__asm__(
"	.section	.text.kpbmod_call_alone,\"ax\",@progbits\n"
"	.globl	kpbmod_call_alone\n"
"	.type	kpbmod_call_alone,@function\n"
"kpbmod_call_alone:\n"
"	call	kpbmod_call_wait\n"
"	add	$30, %eax\n"
"	ret\n"
"	.size	kpbmod_call_alone,.-kpbmod_call_alone\n"
"	.text\n");

__asm__(
"	.section	.text.kpbmod_call_ret,\"ax\",@progbits\n"
"	.globl	kpbmod_call_ret\n"
"	.type	kpbmod_call_ret,@function\n"
"kpbmod_call_ret:\n"
"	test	%edi, %edi\n"
"	je	1f\n"
"	ret\n"
"1:	movl	$40, (%rsi)\n"
"	ret\n"
"	.size	kpbmod_call_ret,.-kpbmod_call_ret\n"
"	.text\n");

__asm__(
"	.section	.text.kpbmod_call_jump,\"ax\",@progbits\n"
"	.globl	kpbmod_call_jump\n"
"	.type	kpbmod_call_jump,@function\n"
"kpbmod_call_jump:\n"
"	push	%rbp\n"
"	mov	%rsp, %rbp\n"
"	jmp	2f\n"
"1:	add	$10, %esi\n"
"	dec	%edi\n"
"2:	test	%edi, %edi\n"
"	jne	1b\n"
"	mov	%esi, %eax\n"
"	pop	%rbp\n"
"	ret\n"
"	.size	kpbmod_call_jump,.-kpbmod_call_jump\n"
"	.text\n");

static int
kpbmod_call_show(SYSCTL_HANDLER_ARGS)
{
	char buf[64];
	int with, without;

	with = without = 7;
	kpbmod_call_ret(EIO, &with);
	kpbmod_call_ret(0, &without);
	snprintf(buf, sizeof(buf), "frame %d alone %d ret %d %d jump %d",
	    kpbmod_call_frame(0), kpbmod_call_alone(0), with, without,
	    kpbmod_call_jump(3, 20));
	return (sysctl_handle_string(oidp, buf, sizeof(buf), req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, call,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_call_show,
    "A", "what the functions of kpbmod_call.c return");

static int
kpbmod_call_hold(SYSCTL_HANDLER_ARGS)
{
	int error, v;

	v = atomic_load_int(&kpbmod_call_held);
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	switch (v) {
	case 0:
		atomic_add_int(&kpbmod_call_gen, 1);
		wakeup(&kpbmod_call_gen);
		return (0);
	case 1:
		v = kpbmod_call_frame(1);
		break;
	case 2:
		v = kpbmod_call_alone(1);
		break;
	default:
		return (EINVAL);
	}
	printf("kpbmod: call_hold returned %d\n", v);
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, call_hold,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_call_hold,
    "I", "a write keeps the writer asleep under a function of kpbmod_call.c "
    "until 0 is written");
