/*
 * kpbmod_vars.c — test module, per-CPU and per-vnet variables (kpatch-build)
 *
 * For tests/realkernel/vars.vm.  A variable of which every CPU has a copy
 * and one of which every network stack has one; module-vars.patch adds one
 * more of each kind.
 *
 * A file of its own, like kpbmod_nmi.c.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/jail.h>
#include <sys/kernel.h>
#include <sys/pcpu.h>
#include <sys/proc.h>
#include <sys/sysctl.h>

#include <net/vnet.h>

#include <machine/atomic.h>

#include "kpbmod.h"

/*
 *	debug.kpbmod.vars	cpu 101 net 201		and one more of each
 *				with every read: the first by the reads on
 *				this CPU, the second by those in this
 *				network stack
 *	  module-vars.patch	cpu 101 net 201 slot 1001 seen 5001
 */
DPCPU_DEFINE_STATIC(u_int, kpbmod_vars_cpu) = 100;
VNET_DEFINE_STATIC(u_int, kpbmod_vars_net) = 200;
#define	V_kpbmod_vars_net	VNET(kpbmod_vars_net)

static int
kpbmod_vars_show(SYSCTL_HANDLER_ARGS)
{
	char buf[80];
	u_int cpu, net;

	/* sysctl(8) asks for the length first. */
	if (req->oldptr == NULL)
		return (SYSCTL_OUT(req, NULL, sizeof(buf)));
	critical_enter();
	cpu = ++*DPCPU_PTR(kpbmod_vars_cpu);
	critical_exit();
	net = atomic_fetchadd_int(&V_kpbmod_vars_net, 1) + 1;
	snprintf(buf, sizeof(buf), "cpu %u net %u", cpu, net);
	return (sysctl_handle_string(oidp, buf, sizeof(buf), req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, vars,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_vars_show,
    "A", "reads on this CPU and in this network stack");
