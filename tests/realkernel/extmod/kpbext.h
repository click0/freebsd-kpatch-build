/*
 * kpbext.h — what the two files of the test module share (kpatch-build)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.2.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#ifndef _KPBEXT_H_
#define	_KPBEXT_H_

SYSCTL_DECL(_debug_kpbext);

/* A global of the objects that the module's build makes local. */
int	kpbext_scale(int);

#endif /* !_KPBEXT_H_ */
