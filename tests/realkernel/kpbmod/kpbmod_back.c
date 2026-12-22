/*
 * kpbmod_back.c — test module, a jump into the first instructions of a
 * function (kpatch-build)
 *
 * For tests/realkernel/perthread.vm.  kpbmod_back() is written by hand,
 * so that its bytes are known:
 *
 *	+0	push	%rbp
 *	+1	mov	%rsp, %rbp
 *	+4	xor	%eax, %eax
 *	+6	test	%edi, %edi
 *	+8	js	+15		(never taken: nobody passes less than 0)
 *	+10	mov	$17, %eax
 *	+15	pop	%rbp
 *	+16	ret
 *
 * The first six bytes are what a stub runs in the function's place while
 * it is switched thread by thread.  A write of 1 to debug.kpbmod.back_jump
 * makes the jump at +8 aim at +4, into them, and a write of 0 at +15
 * again; a read gives where it aims.  No compiler writes such a function,
 * and kpatch-build would not build a patch to be switched so for it: the
 * kernel has to see it by itself.  debug.kpbmod.back is what the function
 * returns:
 *
 *	debug.kpbmod.back	17		71 module-back.patch
 *
 * A file of its own, like kpbmod_nmi.c.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.3.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/sysctl.h>

#include <vm/vm.h>
#include <vm/pmap.h>

#include <machine/vmparam.h>

#include "kpbmod.h"

#define	KPBMOD_BACK_JS		8	/* where the jump is */
#define	KPBMOD_BACK_OUT		15	/* where it aims */
#define	KPBMOD_BACK_IN		4	/* and where it must not */

int	kpbmod_back(int);

__asm__(
"	.section	.text.kpbmod_back,\"ax\",@progbits\n"
"	.globl	kpbmod_back\n"
"	.type	kpbmod_back,@function\n"
"kpbmod_back:\n"
"	push	%rbp\n"
"	mov	%rsp, %rbp\n"
"	xor	%eax, %eax\n"
"	test	%edi, %edi\n"
"	.byte	0x78, 1f - . - 1\n"	/* js 1f, in its short form */
"	mov	$17, %eax\n"
"1:	pop	%rbp\n"
"	ret\n"
"	.size	kpbmod_back,.-kpbmod_back\n"
"	.text\n");

static int
kpbmod_back_show(SYSCTL_HANDLER_ARGS)
{
	int v;

	v = kpbmod_back(1);
	return (sysctl_handle_int(oidp, &v, 0, req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, back,
    CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_back_show,
    "I", "what kpbmod_back() returns");

/* Where the jump of kpbmod_back() aims: 1 for its first instructions. */
static int
kpbmod_back_jump(SYSCTL_HANDLER_ARGS)
{
	uint8_t *js;
	int error, v;

	js = (uint8_t *)(uintptr_t)kpbmod_back + KPBMOD_BACK_JS;
	if (js[0] != 0x78)
		return (ENXIO);
	v = KPBMOD_BACK_JS + 2 + (int8_t)js[1] == KPBMOD_BACK_IN;
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	/* The text is read-only where it runs; every page is writable here. */
	*(volatile uint8_t *)PHYS_TO_DMAP(pmap_kextract((vm_offset_t)&js[1])) =
	    (v != 0 ? KPBMOD_BACK_IN : KPBMOD_BACK_OUT) -
	    (KPBMOD_BACK_JS + 2);
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, back_jump,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_back_jump,
    "I", "1: a jump of kpbmod_back() aims into its first instructions");
