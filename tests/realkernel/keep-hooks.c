/*
 * keep-hooks.c — a callback that sets a new member of an object that is there (kpatch-build)
 *
 * For loginclass.patch, built with --keep-layout loginclass: an object that
 * was made before the patch begins with zeros in the member that the patch
 * adds.  kpb_members.h, which the build writes, has the member's number.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.4.2
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/proc.h>
#include <sys/ucred.h>
#include <sys/livepatch.h>

#include "kpb_members.h"

void	kpbkeep_post_patch(int);

/* The login class of who enables the patch has been looked for 100 times. */
void
kpbkeep_post_patch(int error)
{

	if (error == 0)
		*(u_int *)livepatch_member_ref(
		    curthread->td_ucred->cr_loginclass,
		    KPB_ID_loginclass__lc_finds, sizeof(u_int)) = 100;
}
