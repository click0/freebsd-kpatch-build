# Makefile — test module kpbext, built outside the kernel build (kpatch-build)
#
# As a port builds its module: in a directory of its own, with SYSDIR
# for the kernel's sources and no debug information, so there is no
# kpbext.ko.full.  tools/vmtest/run-cycle.sh builds a copy of this
# directory for a script whose @module names it with --module-dir.
# For tests/realkernel/extmod.vm.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.2.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

KMOD=	kpbext
SRCS=	kpbext_a.c kpbext_b.c

.include <bsd.kmod.mk>
