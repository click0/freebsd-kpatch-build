/*
 * kpbmod_own.c — test module, names that mean the module (kpatch-build)
 *
 * For tests/realkernel/own.vm.  What the linker of modules fills in for
 * the file it links: __this_linker_file, which is THIS_MODULE of LinuxKPI,
 * and the ends of the module's linker sets.  The kernel has a set of
 * sysctls too, and the one here must not be taken for it.
 *
 * A file of its own, like kpbmod_nmi.c.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.4.2
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/linker.h>
#include <sys/linker_set.h>
#include <sys/sysctl.h>

#include "kpbmod.h"

/*
 *	debug.kpbmod.own	file kpbmod.ko same 1 set 3 sum 111 oids N
 *	  module-own.patch	new file kpbmod.ko same 2 set 3 sum 111 oids N
 *
 * The file is read from a pointer in the data.  "same" counts what agrees
 * with it: the code, and the data of the patch.  On amd64 an instruction
 * has 32 bits for an address and a linker file is not near the code, so in
 * the code it is the lower half that counts (elf_machdep.c; THIS_MODULE in
 * the code of ibcore.ko is no pointer either).
 */
static struct linker_file *volatile kpbmod_own_file =
    (struct linker_file *)&__this_linker_file;
static int kpbmod_own_a = 1;
static int kpbmod_own_b = 10;
static int kpbmod_own_c = 100;
DATA_SET(kpbmod_own_set, kpbmod_own_a);
DATA_SET(kpbmod_own_set, kpbmod_own_b);
DATA_SET(kpbmod_own_set, kpbmod_own_c);
SET_DECLARE(kpbmod_own_set, int);
SET_DECLARE(sysctl_set, struct sysctl_oid);

static int
kpbmod_own_show(SYSCTL_HANDLER_ARGS)
{
	char buf[128];
	struct linker_file *lf;
	uintptr_t code;
	int n, **p, same, sum;

	n = sum = 0;
	SET_FOREACH(p, kpbmod_own_set) {
		n++;
		sum += **p;
	}
	lf = kpbmod_own_file;
	code = (uintptr_t)&__this_linker_file;
	__asm __volatile("" : "+r" (code));
	same = (uint32_t)code == (uint32_t)(uintptr_t)lf;
	snprintf(buf, sizeof(buf), "file %s same %d set %d sum %d oids %d",
	    lf->filename, same, n, sum, (int)SET_COUNT(sysctl_set));
	return (sysctl_handle_string(oidp, buf, sizeof(buf), req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, own,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_own_show,
    "A", "the module's file and linker sets, as its code sees them");
