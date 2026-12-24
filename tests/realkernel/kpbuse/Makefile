# Makefile — test module kpbuse, built with the kernel (kpatch-build)
#
# tools/vmtest/run-cycle.sh copies this directory to sys/modules/kpbuse
# of a tree with kernel/, next to kpbmod, which it takes a function from.
# For tests/realkernel/twomodules.vm.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.3.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

KMOD=	kpbuse
SRCS=	kpbuse.c
CFLAGS+=	-I${.CURDIR}/../kpbmod

.include <bsd.kmod.mk>
