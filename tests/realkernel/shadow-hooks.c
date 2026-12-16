/*
 * shadow-hooks.c — callbacks of the shadow-variable test patches (kpatch-build)
 *
 * For shadow.patch and cumulative.patch: what 'kpatch-build
 * hooks-template --shadow -n kpbtest' writes, unchanged below this
 * comment (tests/test_units.py checks that), so the template is compiled
 * and run on a real kernel.  shadow.vm and replace.vm name only
 * kpbtest_post_unpatch() to the build; follow.vm also names
 * kpbtest_pre_patch() and kpbtest_post_patch(), which have the variables
 * freed with their objects.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.2.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

/*
 * Callbacks of the live patch 'kpbtest'.
 * Template written by kpatch-build 0.2.0: edit it, then build with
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
 *
 * A patch that does not change that place needs no such line when
 * kpbtest_pre_patch() below is one of its callbacks: it has the kernel
 * free the variable when the memory of its object is freed.
 */
#define	KPBTEST_SHADOW_ID	0x05364f9d

/*
 * Before the functions are switched to the new code.  A value other than
 * 0 (an errno) refuses the switch.  Prepare here what the new code needs.
 */
int
kpbtest_pre_patch(void)
{

	/*
	 * From now on a variable goes when the memory of its object is
	 * freed with free(9) or uma_zfree(9).  In place of NULL a function
	 * 'void f(void *obj, void *data)' sees it first: in the thread that
	 * frees, which cannot sleep there.  Leave the call out when the
	 * patched code frees the variables itself.
	 */
	livepatch_shadow_follow(KPBTEST_SHADOW_ID, NULL);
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
		/*
		 * The switch failed.  (Leave this call out of a cumulative
		 * patch that takes the variables of a set over: that set
		 * is still enabled and has them.)
		 */
		livepatch_shadow_unfollow(KPBTEST_SHADOW_ID);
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
	/* Every variable that is left; they are followed no longer. */
	livepatch_shadow_free_all(KPBTEST_SHADOW_ID, NULL);
}
