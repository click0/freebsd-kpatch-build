/*
 * state-hooks.c — a state that one live patch hands over to the next (kpatch-build)
 *
 * The callbacks of the two patches of state.vm.  Both set the limit of
 * processes per user, kern.maxprocperuid, and give the old value back when
 * they are disabled: that is the state "proc_limit".  The first keeps the
 * value alone (version 1), the second also where it has it from (version
 * 2), in a shadow variable of no object: the module of the first may be
 * gone when the second needs it.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/malloc.h>
#include <sys/proc.h>
#include <sys/livepatch.h>

#define	KPBSTATE_ID1	0x6b707301
#define	KPBSTATE_ID2	0x6b707302

struct kpbstate_1 {
	int	limit;		/* what it was before the patches */
};

struct kpbstate_2 {
	int	limit;
	int	from;		/* the version it was taken over from, or 0 */
};

int	kpbstate1_pre_patch(void);
void	kpbstate1_post_patch(int);
void	kpbstate1_post_unpatch(int);
int	kpbstate2_pre_patch(void);
void	kpbstate2_post_patch(int);
void	kpbstate2_post_unpatch(int);

/* What the hook needs memory for, it makes before the switch. */
int
kpbstate1_pre_patch(void)
{
	int prev;

	prev = livepatch_state_prev("proc_limit");
	if (prev < 0)
		return (EINVAL);
	if (prev == 0 && livepatch_shadow_alloc(NULL, KPBSTATE_ID1,
	    sizeof(struct kpbstate_1), M_WAITOK) == NULL)
		return (EEXIST);
	return (0);
}

void
kpbstate1_post_patch(int error)
{
	struct kpbstate_1 *st;

	/* Another patch with this version had it: it is as it has to be. */
	if (livepatch_state_prev("proc_limit") != 0)
		return;
	if (error != 0) {
		livepatch_shadow_free(NULL, KPBSTATE_ID1, NULL);
		return;
	}
	st = livepatch_shadow_get(NULL, KPBSTATE_ID1);
	st->limit = maxprocperuid;
	maxprocperuid = 4001;
}

void
kpbstate1_post_unpatch(int error)
{
	struct kpbstate_1 *st;

	if (error != 0)
		return;
	st = livepatch_shadow_get(NULL, KPBSTATE_ID1);
	maxprocperuid = st->limit;
	livepatch_shadow_free(NULL, KPBSTATE_ID1, NULL);
}

int
kpbstate2_pre_patch(void)
{
	int prev;

	prev = livepatch_state_prev("proc_limit");
	if (prev < 0)
		return (EINVAL);
	if (prev != 2 && livepatch_shadow_alloc(NULL, KPBSTATE_ID2,
	    sizeof(struct kpbstate_2), M_WAITOK) == NULL)
		return (EEXIST);
	return (0);
}

void
kpbstate2_post_patch(int error)
{
	struct kpbstate_1 *old;
	struct kpbstate_2 *st;
	int prev;

	prev = livepatch_state_prev("proc_limit");
	printf("kpbstate: version 2, there was %d, error %d\n", prev, error);
	if (prev == 2)
		return;
	if (error != 0) {
		/* The older patch is still enabled and has its own. */
		livepatch_shadow_free(NULL, KPBSTATE_ID2, NULL);
		return;
	}
	st = livepatch_shadow_get(NULL, KPBSTATE_ID2);
	st->from = prev;
	if (prev == 1) {
		old = livepatch_shadow_get(NULL, KPBSTATE_ID1);
		st->limit = old->limit;
		livepatch_shadow_free(NULL, KPBSTATE_ID1, NULL);
	} else
		st->limit = maxprocperuid;
	maxprocperuid = 4002;
}

void
kpbstate2_post_unpatch(int error)
{
	struct kpbstate_2 *st;

	/* No switch to the patch: nobody asks for a state here. */
	if (livepatch_state_prev("proc_limit") != -1)
		printf("kpbstate: a state while the patch is disabled\n");
	if (error != 0)
		return;
	st = livepatch_shadow_get(NULL, KPBSTATE_ID2);
	printf("kpbstate: back to %d, from version %d\n", st->limit,
	    st->from);
	maxprocperuid = st->limit;
	livepatch_shadow_free(NULL, KPBSTATE_ID2, NULL);
}
