/*
 * obj-hooks.c — hooks of a test patch for a module (kpatch-build)
 *
 * For tests/realkernel/objhooks.vm and tests/fuzz/fuzz.vm: the two hooks
 * a set can have for a module it changes (build --obj-coming MODULE.ko=
 * kpbhook_coming --obj-going MODULE.ko=kpbhook_going).  Each counts its
 * calls and says so on the console:
 *
 *	debug.kpbhook.coming	the set's functions in the module came
 *				into effect
 *	debug.kpbhook.going	they went out of effect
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

void	kpbhook_coming(void);
void	kpbhook_going(void);

static int kpbhook_ncoming;
static int kpbhook_ngoing;

SYSCTL_NODE(_debug, OID_AUTO, kpbhook, CTLFLAG_RD | CTLFLAG_MPSAFE, 0,
    "kpatch-build test hooks for a module");
SYSCTL_INT(_debug_kpbhook, OID_AUTO, coming, CTLFLAG_RD, &kpbhook_ncoming, 0,
    "calls of the coming hook");
SYSCTL_INT(_debug_kpbhook, OID_AUTO, going, CTLFLAG_RD, &kpbhook_ngoing, 0,
    "calls of the going hook");

void
kpbhook_coming(void)
{

	kpbhook_ncoming++;
	printf("kpbhook: coming (%d)\n", kpbhook_ncoming);
}

void
kpbhook_going(void)
{

	kpbhook_ngoing++;
	printf("kpbhook: going (%d)\n", kpbhook_ngoing);
}
