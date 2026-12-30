# Makefile — test module kpbmod, built with the kernel (kpatch-build)
#
# tools/vmtest/run-cycle.sh copies this directory to sys/modules/kpbmod
# of a tree with kernel/; the LIVEPATCH-* configs name it in
# MODULES_OVERRIDE.  For tests/realkernel/twomodules.vm, busy.vm,
# nmi.vm, stale.vm, perthread.vm, dtrace.vm, data.vm, vars.vm, own.vm,
# keep.vm, methods.vm and cold.vm.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.4.2
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

KMOD=	kpbmod
SRCS=	kpbmod_a.c kpbmod_b.c kpbmod_stale.c kpbmod_sdt.c kpbmod_fault.c
SRCS+=	kpbmod_data.c kpbmod_vars.c kpbmod_own.c kpbmod_keep.c
SRCS+=	kpbmod_meth.c kpbmod_if.c kpbmod_if.h
SRCS+=	kpbmod_cold.c
.if ${MACHINE_CPUARCH} == "amd64"
# NMIs, and functions written by hand.
SRCS+=	kpbmod_nmi.c kpbmod_back.c kpbmod_entry.c kpbmod_call.c
.endif

.include <bsd.kmod.mk>
