/*
 * kpbmod_keep.h — test module, a structure that patches extend (kpatch-build)
 *
 * module-keep.patch and module-keep-two.patch add members to struct
 * kpbmod_keep, which is a structure of its own here, a part of another and
 * the item of an array.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.4.2
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#ifndef _KPBMOD_KEEP_H_
#define	_KPBMOD_KEEP_H_

struct kpbmod_keep {
	int			k_id;
	int			k_sum;
};

struct kpbmod_shelf {
	int			s_id;
	struct kpbmod_keep	s_in;
	struct kpbmod_keep	s_all[2];
	int			s_end;
};

static __inline void
kpbmod_keep_one(struct kpbmod_keep *k, int n)
{

	k->k_sum += n;
}

#endif /* !_KPBMOD_KEEP_H_ */
