/*
 * follow-hooks.c — a destructor for followed shadow variables (kpatch-build)
 *
 * Hooks of the set shadow_dtor (follow.vm), built from shadow.patch: its
 * pre_patch callback has the variables of that patch freed with their
 * prisons, and the destructor counts what it sees in debug.kpbfollow and
 * names the prison, which it can still read.  The set has no other
 * callback: it leaves by being replaced, and its module is unloaded while
 * the destructor is still the one of the id.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.2.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/jail.h>
#include <sys/malloc.h>
#include <sys/sysctl.h>
#include <sys/livepatch.h>

#define	KPBFOLLOW_ID	0x05364f9d	/* the id of shadow.patch */

int	kpbfollow_pre_patch(void);

static u_int kpbfollow_gone;
static u_int kpbfollow_reads;

SYSCTL_NODE(_debug, OID_AUTO, kpbfollow, CTLFLAG_RD | CTLFLAG_MPSAFE, 0,
    "kpatch-build test of followed shadow variables");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, gone, CTLFLAG_RD, &kpbfollow_gone, 0,
    "variables the destructor saw");
SYSCTL_UINT(_debug_kpbfollow, OID_AUTO, reads, CTLFLAG_RD, &kpbfollow_reads,
    0, "sum of the counts in them");

static void
kpbfollow_dtor(void *obj, void *data)
{
	struct prison *pr;
	u_int reads;

	pr = obj;
	reads = *(u_int *)data;
	atomic_add_int(&kpbfollow_gone, 1);
	atomic_add_int(&kpbfollow_reads, reads);
	printf("kpbfollow: prison %s is freed after %u reads\n", pr->pr_name,
	    reads);
}

int
kpbfollow_pre_patch(void)
{

	livepatch_shadow_follow(KPBFOLLOW_ID, kpbfollow_dtor);
	return (0);
}
