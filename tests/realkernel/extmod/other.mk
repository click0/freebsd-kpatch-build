# other.mk — another build of the test module kpbext (kpatch-build)
#
# Its functions have the names and the sizes of those of kpbext.ko; a
# structure has its fields in another order (KPBEXT_OTHER).
# tools/vmtest/run-cycle.sh builds it in a directory of its own, with this
# file as the Makefile.  tests/realkernel/extmod.vm copies it to kpbext.ko.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.4.2
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

KMOD=	kpbext_other
SRCS=	kpbext_a.c kpbext_b.c
CFLAGS+=	-DKPBEXT_OTHER

.include <bsd.kmod.mk>
