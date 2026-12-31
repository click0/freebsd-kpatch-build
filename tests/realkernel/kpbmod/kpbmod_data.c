/*
 * kpbmod_data.c — test module, static data that a patch changes (kpatch-build)
 *
 * For tests/realkernel/data.vm.  A table of functions, a variable with a
 * first value and a table of constant strings, which module-data.patch
 * changes: the kernel writes the first two (build --change-data), and the
 * third comes with the patch.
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
#include <sys/kernel.h>
#include <sys/sysctl.h>

#include <machine/atomic.h>

#include "kpbmod.h"

/*
 *	debug.kpbmod.data	plain 11 twice 20 state busy
 *				plain 101 twice 300 state at work
 *							module-data.patch
 *				plain 1001 twice 4000 state busy
 *							module-data-two.patch
 *	debug.kpbmod.data_limit	the variable; a write changes it behind the
 *				patch's back
 *	debug.kpbmod.data_hold	a write of 1 reads the second function from
 *				the table and calls it after a write of 0;
 *				a read gives the number of threads asleep
 */
struct kpbmod_data_op {
	const char	*name;
	int		(*get)(int);
};

int	kpbmod_data_plain(int);
int	kpbmod_data_twice(int);

int
kpbmod_data_plain(int v)
{

	return (v + 1);
}

int
kpbmod_data_twice(int v)
{

	return (2 * v);
}

/* Not static, or the compiler sees that nothing here writes to it. */
extern struct kpbmod_data_op kpbmod_data_ops[];
struct kpbmod_data_op kpbmod_data_ops[] = {
	{ "plain", kpbmod_data_plain },
	{ "twice", kpbmod_data_twice },
};

static int kpbmod_data_limit = 10;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, data_limit, CTLFLAG_RW,
    &kpbmod_data_limit, 0, "what the functions of the table are given");

static const char *const kpbmod_data_states[] = { "idle", "busy" };
static u_int kpbmod_data_state = 1;
SYSCTL_UINT(_debug_kpbmod, OID_AUTO, data_state, CTLFLAG_RW,
    &kpbmod_data_state, 0, "the state whose name is shown");

static int
kpbmod_data_show(SYSCTL_HANDLER_ARGS)
{
	char buf[80];
	int limit;

	limit = atomic_load_int(&kpbmod_data_limit);
	snprintf(buf, sizeof(buf), "%s %d %s %d state %s",
	    kpbmod_data_ops[0].name, kpbmod_data_ops[0].get(limit),
	    kpbmod_data_ops[1].name, kpbmod_data_ops[1].get(limit),
	    kpbmod_data_states[kpbmod_data_state % 2]);
	return (sysctl_handle_string(oidp, buf, sizeof(buf), req));
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, data,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0, kpbmod_data_show,
    "A", "what the static data of kpbmod_data.c say");

static int kpbmod_data_held;	/* threads asleep in kpbmod_data_hold() */
static int kpbmod_data_gen;	/* a write of 0 moves it on */

static int
kpbmod_data_hold(SYSCTL_HANDLER_ARGS)
{
	int (*get)(int);
	int error, gen, v;

	v = atomic_load_int(&kpbmod_data_held);
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (v == 0) {
		atomic_add_int(&kpbmod_data_gen, 1);
		wakeup(&kpbmod_data_gen);
		return (0);
	}
	get = kpbmod_data_ops[1].get;
	gen = atomic_load_int(&kpbmod_data_gen);
	atomic_add_int(&kpbmod_data_held, 1);
	error = 0;
	while (atomic_load_int(&kpbmod_data_gen) == gen &&
	    (error == 0 || error == EWOULDBLOCK))
		error = tsleep(&kpbmod_data_gen, PCATCH, "kpbdata", hz / 10);
	atomic_subtract_int(&kpbmod_data_held, 1);
	printf("kpbmod: data_hold calls %d\n", get(7));
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, data_hold,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_data_hold,
    "I", "a write of 1 takes a function from the table and sleeps before "
    "the call, until 0 is written");
