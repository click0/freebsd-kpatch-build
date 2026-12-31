/*
 * obj-hooks.c — hooks of a test patch for its modules (kpatch-build)
 *
 * For tests/realkernel/objhooks.vm and tests/fuzz/fuzz.vm: the four hooks
 * a set can have for a module it changes (build --obj-check MODULE.ko=
 * kpbhook_check and so on).  Each counts its calls and says on the console
 * which module it was given:
 *
 *	debug.kpbhook.checks	the set's functions in a module are about
 *				to come into effect
 *	debug.kpbhook.cancels	they do not, after a check that said yes
 *	debug.kpbhook.coming	they have come into effect
 *	debug.kpbhook.going	they went out of effect
 *	debug.kpbhook.refuse	the file name of a module whose check
 *				refuses (ENXIO)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/linker.h>
#include <sys/sysctl.h>

int	kpbhook_check(struct linker_file *);
void	kpbhook_cancel(struct linker_file *);
void	kpbhook_coming(struct linker_file *);
void	kpbhook_going(struct linker_file *);

static int kpbhook_nchecks;
static int kpbhook_ncancels;
static int kpbhook_ncoming;
static int kpbhook_ngoing;
static char kpbhook_refuse[32];

SYSCTL_NODE(_debug, OID_AUTO, kpbhook, CTLFLAG_RD | CTLFLAG_MPSAFE, 0,
    "kpatch-build test hooks for a module");
SYSCTL_INT(_debug_kpbhook, OID_AUTO, checks, CTLFLAG_RD, &kpbhook_nchecks, 0,
    "calls of the check hook");
SYSCTL_INT(_debug_kpbhook, OID_AUTO, cancels, CTLFLAG_RD, &kpbhook_ncancels,
    0, "calls of the cancel hook");
SYSCTL_INT(_debug_kpbhook, OID_AUTO, coming, CTLFLAG_RD, &kpbhook_ncoming, 0,
    "calls of the coming hook");
SYSCTL_INT(_debug_kpbhook, OID_AUTO, going, CTLFLAG_RD, &kpbhook_ngoing, 0,
    "calls of the going hook");
SYSCTL_STRING(_debug_kpbhook, OID_AUTO, refuse, CTLFLAG_RW, kpbhook_refuse,
    sizeof(kpbhook_refuse), "the module that the check hook refuses");

int
kpbhook_check(struct linker_file *lf)
{

	kpbhook_nchecks++;
	printf("kpbhook: %s: check (%d)\n", lf->filename, kpbhook_nchecks);
	return (strcmp(lf->filename, kpbhook_refuse) == 0 ? ENXIO : 0);
}

void
kpbhook_cancel(struct linker_file *lf)
{

	kpbhook_ncancels++;
	printf("kpbhook: %s: cancel (%d)\n", lf->filename, kpbhook_ncancels);
}

void
kpbhook_coming(struct linker_file *lf)
{

	kpbhook_ncoming++;
	printf("kpbhook: %s: coming (%d)\n", lf->filename, kpbhook_ncoming);
}

void
kpbhook_going(struct linker_file *lf)
{

	kpbhook_ngoing++;
	printf("kpbhook: %s: going (%d)\n", lf->filename, kpbhook_ngoing);
}
