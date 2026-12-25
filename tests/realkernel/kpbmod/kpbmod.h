/*
 * kpbmod.h — what the two files of the test module share (kpatch-build)
 *
 * kpbuse.ko (tests/realkernel/kpbuse) uses these, too.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.3.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#ifndef _KPBMOD_H_
#define	_KPBMOD_H_

SYSCTL_DECL(_debug_kpbmod);

/* Globals of the objects that the module's build makes local. */
int	kpbmod_scale(int);
extern int kpbmod_base;

#endif /* !_KPBMOD_H_ */
