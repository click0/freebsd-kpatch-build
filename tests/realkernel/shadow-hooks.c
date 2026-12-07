/*
 * shadow-hooks.c — callbacks of the shadow-variable test patches (kpatch-build)
 *
 * For shadow.patch and cumulative.patch (shadow.vm, replace.vm): what
 * 'kpatch-build hooks-template --shadow -n kpbtest' writes, unchanged
 * below this comment (tests/test_units.py checks that), so the template
 * is compiled and run on a real kernel.  Only kpbtest_post_unpatch() is
 * named to the build.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.1.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

/*
 * Callbacks of the live patch 'kpbtest'.
 * Template written by kpatch-build 0.1.0: edit it, then build with
 *
 *	kpatch-build build --hooks THIS_FILE.c \
 *	    --pre-patch kpbtest_pre_patch --post-patch kpbtest_post_patch \
 *	    --pre-unpatch kpbtest_pre_unpatch \
 *	    --post-unpatch kpbtest_post_unpatch ... fix.patch
 *
 * and name only the callbacks you keep.  The file is compiled like any
 * source of a kernel module.  It can call the kernel, but it does not
 * see the static functions and variables of the patched files.
 *
 * The callbacks of a set do not run when a cumulative patch
 * (build --replace) takes its place: the new set takes its state over.
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/malloc.h>
#include <sys/livepatch.h>

/*
 * A shadow variable: data of the patch for an object of the kernel, found
 * by the object's address and this id.  The patched code and this file
 * must use the same id, and so must a cumulative patch that takes the
 * data over.  In the patched function, where 'obj' is the object:
 *
 *	struct kpbtest_shadow *sh;
 *
 *	sh = livepatch_shadow_get_or_alloc(obj, KPBTEST_SHADOW_ID,
 *	    sizeof(*sh), M_NOWAIT);		(or M_WAITOK; zeroed when new)
 *	if (sh != NULL)
 *		sh->count++;
 *
 * and where the object is destroyed:
 *
 *	livepatch_shadow_free(obj, KPBTEST_SHADOW_ID, NULL);
 */
#define	KPBTEST_SHADOW_ID	0x05364f9d

/*
 * Before the functions are switched to the new code.  A value other than
 * 0 (an errno) refuses the switch.  Prepare here what the new code needs.
 */
int
kpbtest_pre_patch(void)
{

	return (0);
}

/*
 * After the attempt: error is 0 when the new code is in effect, else undo
 * what kpbtest_pre_patch() prepared.
 */
void
kpbtest_post_patch(int error)
{

	if (error != 0) {
		/* The switch failed. */
	}
}

/*
 * Before the old code is restored.  A value other than 0 refuses.
 */
int
kpbtest_pre_unpatch(void)
{

	return (0);
}

/*
 * After the attempt: with error 0 the old code is back and no thread runs
 * the new code any more.  Free here what the new code used.
 */
void
kpbtest_post_unpatch(int error)
{

	if (error != 0)
		return;
	livepatch_shadow_free_all(KPBTEST_SHADOW_ID, NULL);
}
