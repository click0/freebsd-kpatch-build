/*
 * Copyright (c) 2026 Vladyslav V. Prodan
 *
 * SPDX-License-Identifier: BSD-2-Clause
 */

/*
 * kern_livepatch.c — kernel live patching: patch sets, transitions, sysctls (kpatch-build)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

/*
 * A live patch is a kernel module with the records of <sys/livepatch.h>.
 * Each set of replacement functions shows up as kern.patch.<set>; writing
 * 1 to kern.patch.<set>.enable redirects the old functions to the new ones
 * with a jump at their entry, writing 0 restores the original bytes.
 *
 * Consistency: a set is switched only when no thread is inside a function
 * the switch affects.  Every CPU is stopped in smp_rendezvous(); one CPU
 * then scans the live part of every kernel stack for a return address or
 * an interrupted program counter inside those functions (the old functions
 * when enabling, every function of the module when disabling) and writes
 * the text only if none is found.  Otherwise the attempt is retried a few
 * times (kern.patch.transition_tries) and fails with EBUSY, naming the
 * thread.  A module cannot be unloaded while one of its sets is enabled.
 *
 * A set with LIVEPATCH_SET_REPLACE is a cumulative patch: enabling it
 * disables every other enabled set in the same transition (the code of
 * their modules is checked as for a disable), so there is no moment with
 * neither or both in effect.  A patch can name the sets it replaces
 * (LIVEPATCH_REPLACES_SYMBOL); the others then stay as they are.  Shadow variables (the end of this file) let
 * a patch keep data of its own for an existing object.
 *
 * The functions of a module can be patched too (old_obj names its file).
 * The patch lists such modules with what identifies their build
 * (LIVEPATCH_OBJS_SYMBOL).  A module may come and go while the patch is
 * loaded: its records are bound when the module is linked, before any of
 * its code runs (the functions of an enabled set are redirected then),
 * and unbound when it is unloaded.
 *
 * A set with LIVEPATCH_SET_PERTHREAD is switched thread by thread, for a
 * function that some thread is always inside (see "Switching a set thread
 * by thread" below): the entries lead to stubs that send each thread to
 * the old or the new code, a thread moves over when a scan finds it
 * outside the code that is left, and the switch is complete when every
 * thread has.  The write to kern.patch.<set>.enable then returns before
 * the switch is complete (kern.patch.transition tells how far it is), and
 * writing the opposite value turns it round.
 *
 * Other writers of kernel text and a patch keep out of each other's
 * bytes (sys/textown.h).  The stacks of NMIs are not scanned: an NMI that
 * comes while the CPUs are stopped is put off until the switch is over
 * (livepatch_md_nmi_hold()), and so is a machine check that the kernel
 * can go on after (livepatch_md_mc_enter()).  See docs/DESIGN.md in the
 * kpatch-build repository.
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/endian.h>
#include <sys/errno.h>
#include <sys/eventhandler.h>
#include <sys/fail.h>
#include <sys/gsb_crc32.h>
#include <sys/kernel.h>
#include <sys/kobj.h>
#include <sys/kthread.h>
#include <sys/limits.h>
#include <sys/linker.h>
#include <sys/lock.h>
#include <sys/malloc.h>
#include <sys/module.h>
#include <sys/mutex.h>
#include <sys/pcpu.h>
#include <sys/proc.h>
#include <sys/queue.h>
#include <sys/sbuf.h>
#include <sys/sched.h>
#include <sys/sdt.h>
#include <sys/sleepqueue.h>
#include <sys/smp.h>
#include <sys/sx.h>
#include <sys/sysctl.h>
#include <sys/textown.h>
#include <sys/vnode.h>
#include <sys/livepatch.h>

#include <vm/vm.h>
#include <vm/vm_param.h>
#include <vm/pmap.h>
#include <vm/vm_map.h>
#include <vm/vm_kern.h>
#include <vm/vm_page.h>

#include <machine/cpu.h>
#include <machine/elf.h>
#include <machine/stack.h>

#include "linker_if.h"

#ifdef __LP64__
_Static_assert(sizeof(struct livepatch_md) == 80, "livepatch_md layout");
_Static_assert(sizeof(struct livepatch_md_set) == 64, "livepatch_md_set");
_Static_assert(sizeof(struct livepatch_md_func) == 32, "livepatch_md_func");
_Static_assert(sizeof(struct livepatch_md_reloc) == 24, "livepatch_md_reloc");
_Static_assert(sizeof(struct livepatch_md_obj) == 16, "livepatch_md_obj");
_Static_assert(sizeof(struct livepatch_md_replace) == 16,
    "livepatch_md_replace");
_Static_assert(sizeof(struct livepatch_md_state) == 24,
    "livepatch_md_state");
_Static_assert(sizeof(struct livepatch_md_objhook) == 32,
    "livepatch_md_objhook");
_Static_assert(sizeof(struct livepatch_md_objcheck) == 32,
    "livepatch_md_objcheck");
_Static_assert(sizeof(struct livepatch_md_data) == 64, "livepatch_md_data");
#endif

#define	LIVEPATCH_MAX_SETS	32
#define	LIVEPATCH_MAX_FUNCS	1024
#define	LIVEPATCH_MAX_RELOCS	4096
#define	LIVEPATCH_MAX_OBJS	64	/* modules a patch changes */
#define	LIVEPATCH_MAX_REPLACES	64	/* sets a patch names to replace */
#define	LIVEPATCH_MAX_STATES	64	/* states of the sets of a patch */
#define	LIVEPATCH_MAX_OBJHOOKS	64	/* hooks of sets for modules */
#define	LIVEPATCH_MAX_DATA	1024	/* places of static data */
#define	LIVEPATCH_MAX_DATUM	65536	/* bytes of one */
#define	LIVEPATCH_MAX_SYM	256	/* longest symbol name */
#define	LIVEPATCH_MAX_NAME	64	/* longest set name */
#define	LIVEPATCH_PREFIX	"livepatch_"

/* Build-id note: 16 bytes of header, then the hash. */
#define	LIVEPATCH_NOTE_HDR	16

extern char __build_id_start[];
extern char __build_id_end[];

static MALLOC_DEFINE(M_LIVEPATCH, "livepatch", "Kernel live patches");
static MALLOC_DEFINE(M_LIVEPATCH_MOD, "livepatch_mod",
    "modules known to live patching");

struct livepatch_file;

/*
 * A module that a patch changes.  While it is not loaded (lf is NULL),
 * the records that name it are unbound: they have no addresses, and the
 * code of the patch that refers to it cannot be reached.
 */
struct livepatch_target {
	linker_file_t	lf;
	const char	*name;		/* file name (patch module memory) */
	uint32_t	funcs;		/* the build the patch was made for */
	uint32_t	id;
};

struct livepatch_func {
	const char	*name;		/* old_sym (module memory) */
	struct livepatch_target *target;	/* NULL: the kernel */
	int		sympos;
	bool		usepos;
	uintptr_t	old_addr;	/* 0: not bound */
	size_t		old_size;
	const char	*cold_name;	/* gcc's other part of it, */
	uintptr_t	cold;		/* elsewhere (livepatch_cold_part()); */
	size_t		cold_size;	/* 0: none */
	uintptr_t	new_addr;
	uintptr_t	stub;		/* its room for a stub; 0: none */
	uintptr_t	veneer;		/* the way to new_addr; 0: direct */
	uintptr_t	stub_veneer;	/* and the way to stub */
	size_t		len;		/* bytes replaced */
	uint8_t		insn[LIVEPATCH_TEXT_MAX];
	uint8_t		saved[LIVEPATCH_TEXT_MAX];
	uint8_t		ntps;		/* DTrace SDT tracepoints in its */
	uint8_t		tps[3];		/* first bytes: where */
};

/* A place in static data that a set changes (struct livepatch_md_data). */
struct livepatch_data {
	const struct livepatch_md_data *md;	/* module memory */
	struct livepatch_set	*set;
	struct livepatch_target	*target;	/* NULL: the kernel */
	uintptr_t		addr;		/* 0: not bound */
	bool			on;		/* holds the new value */
	bool			undone;		/* the old one, for a moment */
	bool			left;		/* somebody else's, not ours */
	const struct kobj_method *table;	/* methods the patch brings, */
	size_t			ntable;		/* with the entry at the end */
};

/*
 * A state of a set (struct livepatch_md_state).  prev: the version in which
 * a set that this one replaces had it when this one was last enabled, or 0
 * (livepatch_state_prev()).
 */
struct livepatch_state {
	const struct livepatch_md_state *md;	/* module memory */
	struct livepatch_set	*set;
	u_int			prev;
};

struct livepatch_set {
	struct livepatch_file	*file;
	struct livepatch_md_set	*md;
	const char		*name;
	struct livepatch_func	*funcs;
	size_t			nfuncs;
	bool			enabled;
	int			replace;	/* LIVEPATCH_SET_REPLACE (sysctl) */
	int			perthread;	/* LIVEPATCH_SET_PERTHREAD (sysctl) */
	size_t			nreplaces;	/* sets named; 0: every one */
};

struct livepatch_file {
	TAILQ_ENTRY(livepatch_file) link;
	linker_file_t		lf;
	struct livepatch_md	*md;
	uintptr_t		*reloc_addr;	/* resolved relocs; 0: not bound */
	struct livepatch_target	**reloc_target;	/* NULL: the kernel */
	uintptr_t		code_lo;	/* the module's functions, */
	uintptr_t		code_hi;	/* [code_lo, code_hi) */
	struct livepatch_set	*sets;
	size_t			nsets;
	struct livepatch_target	targets[LIVEPATCH_MAX_OBJS];
	size_t			ntargets;
	const struct livepatch_md_replace *replaces;	/* module memory */
	size_t			nreplaces;
	const struct livepatch_md_objhook *objhooks;	/* module memory */
	size_t			nobjhooks;
	const struct livepatch_md_objcheck *objchecks;	/* module memory */
	size_t			nobjchecks;
	struct livepatch_state	*states;
	size_t			nstates;
	struct livepatch_data	*data;
	size_t			ndata;
	bool			given;		/* data has led into the patch */
	uintptr_t		stubs;		/* room for stubs; 0: none */
	size_t			nstubs;
	const void		*sites;		/* DTrace SDT tracepoints of */
	const void		*sites_end;	/* the module's own code */
	const void		*modsites;	/* those whose probe a module */
	uintptr_t		*modsite_own;	/* it changes defines, a site */
	size_t			nmodsites;	/* of each probe there, or 0 */
	bool			linked;		/* livepatch_link_finish() passed */
	bool			registered;	/* sysctls exist */
	bool			dying;		/* unload under way */
	u_int			nmodules;	/* in it when that began */
	struct sysctl_ctx_list	ctx;
};

static TAILQ_HEAD(, livepatch_file) livepatch_files =
    TAILQ_HEAD_INITIALIZER(livepatch_files);

/*
 * Every module this linker has loaded, patch or not: where the functions
 * of one are is what tells a return address that is left over on a stack
 * (livepatch_func_of()).  From livepatch_link_finish() to
 * livepatch_link_unload(), under the lock.  A malloc type of its own:
 * what "livepatch" holds is what the patches take.
 */
struct livepatch_mod {
	TAILQ_ENTRY(livepatch_mod) link;
	linker_file_t	lf;
	uint32_t	funcs;		/* its build: livepatch_obj_id() */
	uint32_t	id;
};

static TAILQ_HEAD(, livepatch_mod) livepatch_mods =
    TAILQ_HEAD_INITIALIZER(livepatch_mods);
static struct sx livepatch_lock;
SX_SYSINIT(livepatch, &livepatch_lock, "livepatch");
/* The set whose hooks run while it is enabled: livepatch_state_prev(). */
static struct livepatch_set *livepatch_enabling;

static int livepatch_tries = 20;
static int livepatch_period = 1000;

SYSCTL_NODE(_kern, OID_AUTO, patch, CTLFLAG_RD | CTLFLAG_MPSAFE, 0,
    "Kernel live patches");
SYSCTL_INT(_kern_patch, OID_AUTO, transition_tries, CTLFLAG_RWTUN,
    &livepatch_tries, 0,
    "Attempts (100 ms apart) to find every thread outside the patched code");
SYSCTL_INT(_kern_patch, OID_AUTO, transition_period, CTLFLAG_RWTUN,
    &livepatch_period, 0,
    "Milliseconds between two scans of a switch thread by thread");
static int livepatch_poke = LIVEPATCH_MD_POKE;
SYSCTL_INT(_kern_patch, OID_AUTO, transition_poke, CTLFLAG_RWTUN,
    &livepatch_poke, 0,
    "Start a switch thread by thread that reads no stack without stopping "
    "the CPUs: its entries are written a breakpoint first (not on arm64)");
/* What the switches have cost the rest of the system. */
static u_long livepatch_stops;
static u_long livepatch_stop_stacks;
static u_long livepatch_stop_time;
SYSCTL_ULONG(_kern_patch, OID_AUTO, stops, CTLFLAG_RD, &livepatch_stops, 0,
    "Times that every CPU was stopped");
SYSCTL_ULONG(_kern_patch, OID_AUTO, stop_stacks, CTLFLAG_RD,
    &livepatch_stop_stacks, 0,
    "Stacks that were read while every CPU was stopped");
SYSCTL_ULONG(_kern_patch, OID_AUTO, stop_time, CTLFLAG_RD,
    &livepatch_stop_time, 0,
    "Microseconds that every CPU has been stopped for, in all");
static int livepatch_ahead_wait;
SYSCTL_INT(_kern_patch, OID_AUTO, ahead_wait, CTLFLAG_RW,
    &livepatch_ahead_wait, 0,
    "Milliseconds between reading the stacks ahead and stopping the CPUs "
    "(for tests)");
/* Threads that a switch thread by thread did not have to wait for. */
static u_long livepatch_crossed;
static u_long livepatch_woken;
SYSCTL_ULONG(_kern_patch, OID_AUTO, crossed, CTLFLAG_RD, &livepatch_crossed,
    0, "Threads that changed sides on their way to user mode");
SYSCTL_ULONG(_kern_patch, OID_AUTO, woken, CTLFLAG_RD, &livepatch_woken, 0,
    "Sleeping threads that kern.patch.transition_wake sent there");
/* Return addresses that calls long over have left (livepatch_stale()). */
static int livepatch_unwind = 2;
static u_long livepatch_sites_written;
SYSCTL_ULONG(_kern_patch, OID_AUTO, probe_sites, CTLFLAG_RD,
    &livepatch_sites_written, 0,
    "DTrace SDT probe sites in the code of patches that were written for "
    "a probe enabled before them");
static u_long livepatch_sites_followed;
SYSCTL_ULONG(_kern_patch, OID_AUTO, probe_follows, CTLFLAG_RD,
    &livepatch_sites_followed, 0,
    "Writes of such sites that followed one in the module that defines the "
    "probe");
static u_long livepatch_stale_seen;
SYSCTL_INT(_kern_patch, OID_AUTO, unwind, CTLFLAG_RWTUN, &livepatch_unwind, 0,
    "Tell a return address left over on a stack from a live one: 1 by "
    "the frame pointers, 2 also by the symbols of the code that called");
SYSCTL_ULONG(_kern_patch, OID_AUTO, stale, CTLFLAG_RD, &livepatch_stale_seen,
    0, "Return addresses on stacks that were found to be left over");

/*
 * Rendezvous state.  Arrays are indexed by CPU id.
 */
struct livepatch_range {
	uintptr_t	lo;		/* code, [lo, hi) */
	uintptr_t	hi;
	const char	*name;
	bool		module;		/* the code of a module being left */
	/*
	 * The first bytes of a function as it has them, from lo on, while
	 * its entry leads to a stub.
	 */
	const uint8_t	*own;
	size_t		nown;
};

struct livepatch_tr;

/* A thread in the way of a switch. */
struct livepatch_busy {
	lwpid_t			tid;
	pid_t			pid;
	char			comm[MAXCOMLEN + 1];
	const char		*what;
	uintptr_t		addr;
};

/*
 * What was read of a thread with nothing stopped (livepatch_live()): it
 * holds until the thread has run, which counts td_generation up.
 */
struct livepatch_note {
	u_int			gen;
	bool			out;	/* outside the code; it has
					   TDF_LIVEPATCH then */
	const char		*what;	/* or where it was, */
	uintptr_t		addr;	/* and by which address */
};

struct livepatch_notes {
	struct livepatch_note	*v;	/* by thread number */
	u_int			n;
};

struct livepatch_rv {
	int			(*work)(struct livepatch_rv *);
	bool			live;		/* nothing is stopped */
	struct livepatch_set	*set;
	bool			enable;
	struct livepatch_set	**replaced;	/* enabled sets it replaces */
	size_t			nreplaced;
	struct livepatch_tr	*tr;		/* a switch thread by thread */
	struct livepatch_file	*file;		/* a patch and a module */
	struct livepatch_target	*target;	/* it changes, just linked */
	size_t			count;
	bool			dry;		/* livepatch_rv_data(): look */
	const struct livepatch_file *given;	/* a patch whose addresses */
						/* data has held */
	struct thread		*self_td;	/* requester */
	u_int			master;
	u_int			ncpus;
	volatile u_int		arrived;
	volatile u_int		done;
	uintptr_t		self_sp;	/* requester, above our frames */
	struct livepatch_range	*ranges;
	size_t			nranges;
	/* What was read before the stop (livepatch_ahead()). */
	struct livepatch_notes	ahead;
	bool			ahead_stuck;	/* asleep in the way since */
	bool			nomark;		/* TDF_LIVEPATCH is in use */
	u_int			unread;		/* of the last walk */
	u_int			*left;		/* what it counts, if so */
	int			error;
	sbintime_t		time;		/* that the stop took */
	/* What blocked the attempt, and an earlier one. */
	struct livepatch_busy	busy;
	struct livepatch_busy	seen;
	struct thread		*cpu_td[MAXCPU];
	uintptr_t		cpu_fp[MAXCPU];	/* frame of the action */
	/* Room for the claims on the text after the stop, and the old. */
	struct text_claim	*claims;
	size_t			claims_max;
	bool			claims_kept;
	const struct text_claim	*claims_old;
};

/*
 * Checks of the records.  Everything a record points to must lie inside
 * the module.
 */
static bool
livepatch_in_file(linker_file_t lf, const void *p, size_t len)
{
	uintptr_t a, lo, hi;

	a = (uintptr_t)p;
	lo = (uintptr_t)lf->address;
	hi = lo + lf->size;
	return (a >= lo && a < hi && len <= hi - a);
}

/*
 * What the values of the file's symbols are relative to: 0 where the
 * linker has made them addresses (a relocatable object, amd64), the place
 * it was loaded at for a shared object (arm64).
 */
static bool
livepatch_sym_base(linker_file_t lf, const Elf_Sym *es, uintptr_t *base)
{
	linker_symval_t val;

	if (LINKER_DEBUG_SYMBOL_VALUES(lf, (c_linker_sym_t)es, &val) != 0)
		return (false);
	*base = (uintptr_t)val.value - es->st_value;
	return (true);
}

/*
 * Is addr the start of a function of the module?  A replacement or a hook
 * that points anywhere else in the module (into a function, at data) is a
 * damaged record: enabling it would run whatever is there.
 */
static bool
livepatch_func_ok(linker_file_t lf, uintptr_t addr)
{
	const Elf_Sym *symtab, *es;
	uintptr_t base;
	long nsyms, i;
	bool based;

	if (!livepatch_in_file(lf, (const void *)addr, 1))
		return (false);
	nsyms = LINKER_SYMTAB_GET(lf, &symtab);
	based = false;
	for (i = 0; i < nsyms; i++) {
		es = &symtab[i];
		if (ELF_ST_TYPE(es->st_info) != STT_FUNC ||
		    es->st_shndx == SHN_UNDEF || es->st_shndx >= SHN_LORESERVE)
			continue;
		if (!based && !(based = livepatch_sym_base(lf, es, &base)))
			continue;
		if (base + es->st_value == addr)
			return (true);
	}
	return (false);
}

/*
 * A name in the records (a symbol, an object, a set): inside the module,
 * not empty, at most max bytes, and printable ASCII without spaces, as
 * it is looked up in a symbol table and goes into messages.
 */
static bool
livepatch_str_ok(linker_file_t lf, const char *s, size_t max)
{
	size_t room, n, i;

	if (s == NULL || !livepatch_in_file(lf, s, 1))
		return (false);
	room = (uintptr_t)lf->address + lf->size - (uintptr_t)s;
	n = strnlen(s, MIN(room, max + 1));
	if (n == 0 || n > max || n >= room)
		return (false);
	for (i = 0; i < n; i++) {
		if (s[i] <= ' ' || s[i] > '~')
			return (false);
	}
	return (true);
}

static bool
livepatch_set_name_ok(linker_file_t lf, const char *s)
{
	const char *c;

	if (!livepatch_str_ok(lf, s, LIVEPATCH_MAX_NAME))
		return (false);
	for (c = s; *c != '\0'; c++) {
		if (!(*c == '_' || (*c >= '0' && *c <= '9') ||
		    (*c >= 'a' && *c <= 'z') || (*c >= 'A' && *c <= 'Z')))
			return (false);
	}
	return (true);
}

static bool
livepatch_obj_ok(linker_file_t lf, const char *obj)
{
	return (obj == NULL || livepatch_str_ok(lf, obj, LIVEPATCH_MAX_SYM));
}

static bool
livepatch_obj_kernel(const char *obj)
{
	return (obj == NULL || strcmp(obj, "kernel") == 0);
}

/* A symbol that its object defines (a relocatable one can have it at 0). */
static bool
livepatch_sym_defined(const Elf_Sym *s)
{
	return (s->st_shndx != SHN_UNDEF && s->st_shndx < SHN_LORESERVE);
}

/*
 * The symbol 'name' of the running kernel or of a loaded module.  With
 * usepos, the sympos-th (from 0) of the symbols with that name, in symbol
 * table order (the rule kpatch-build and buildpatch(8) follow); without,
 * the name must be unique.  type: of what type the symbol must be, or
 * STT_NOTYPE.  The kernel's symbols count when they have a
 * value, a module's when the module defines them.
 */
static int
livepatch_sym(linker_file_t t, const char *name, int sympos, bool usepos,
    int type, uintptr_t *addr, size_t *size)
{
	const Elf_Sym *symtab, *s, *found;
	linker_symval_t val;
	caddr_t strtab;
	long nsyms, nstr, i;
	int n;

	nsyms = LINKER_SYMTAB_GET(t, &symtab);
	nstr = LINKER_STRTAB_GET(t, &strtab);
	if (nsyms <= 0 || nstr <= 0)
		return (ENOENT);
	found = NULL;
	n = 0;
	for (i = 0; i < nsyms; i++) {
		s = &symtab[i];
		if (s->st_name >= (u_long)nstr)
			continue;
		if (t == linker_kernel_file ? s->st_value == 0 :
		    !livepatch_sym_defined(s))
			continue;
		if (strcmp(strtab + s->st_name, name) != 0)
			continue;
		if (usepos) {
			if (n++ == sympos) {
				found = s;
				break;
			}
		} else {
			if (found != NULL)
				return (EEXIST);
			found = s;
		}
	}
	if (found == NULL)
		return (ENOENT);
	if (type != STT_NOTYPE && ELF_ST_TYPE(found->st_info) != type)
		return (EFTYPE);
	if (LINKER_DEBUG_SYMBOL_VALUES(t, (c_linker_sym_t)found, &val) != 0)
		return (ENOENT);
	*addr = (uintptr_t)val.value;
	if (size != NULL)
		*size = val.size;
	return (0);
}

/* Is that what gcc has put behind the name of a function: .cold, .cold.7? */
static bool
livepatch_cold_suffix(const char *s)
{

	if (strncmp(s, ".cold", 5) != 0)
		return (false);
	s += 5;
	if (*s == '\0')
		return (true);
	if (*s++ != '.' || *s == '\0')
		return (false);
	while (*s >= '0' && *s <= '9')
		s++;
	return (*s == '\0');
}

/*
 * Does a jump in the n bytes of code at from lead into the size bytes at to?
 * Asked at every byte, not at every instruction: the first ones may be a
 * jump of ours, or have a breakpoint of DTrace.  What is no jump leads there
 * by chance only.
 */
static bool
livepatch_jumps_into(uintptr_t from, size_t n, uintptr_t to, size_t size)
{
	enum livepatch_step step;
	size_t at, len, off;

	for (at = 0; at < n; at++) {
		step = livepatch_md_step((const uint8_t *)from, n, at, &len,
		    &off);
		if ((step == LIVEPATCH_STEP_JUMP ||
		    step == LIVEPATCH_STEP_COND) && from + off - to < size)
			return (true);
	}
	return (false);
}

/*
 * gcc makes two functions of one: what it takes for seldom run of foo() is
 * foo.cold, elsewhere, where a jump of foo() leads and which jumps back into
 * the middle of foo().  A thread there is in the code of foo() like any
 * other.  Several files can have a foo(), so the jumps tell which part is
 * whose.  The tool looks for this function: it warns of such a part where
 * the kernel does not know it.
 */
static void __noinline
livepatch_cold_part(linker_file_t t, struct livepatch_func *fn)
{
	const Elf_Sym *symtab, *s;
	const char *name;
	linker_symval_t val;
	caddr_t strtab;
	uintptr_t addr;
	size_t len;
	long nsyms, nstr, i;

	fn->cold = 0;
	nsyms = LINKER_SYMTAB_GET(t, &symtab);
	nstr = LINKER_STRTAB_GET(t, &strtab);
	if (nsyms <= 0 || nstr <= 0)
		return;
	len = strlen(fn->name);
	for (i = 0; i < nsyms; i++) {
		s = &symtab[i];
		if (s->st_name >= (u_long)nstr || s->st_size == 0 ||
		    ELF_ST_TYPE(s->st_info) != STT_FUNC ||
		    !livepatch_sym_defined(s))
			continue;
		name = strtab + s->st_name;
		if (strncmp(name, fn->name, len) != 0 ||
		    !livepatch_cold_suffix(name + len) ||
		    LINKER_DEBUG_SYMBOL_VALUES(t, (c_linker_sym_t)s, &val) != 0)
			continue;
		addr = (uintptr_t)val.value;
		if (livepatch_jumps_into(fn->old_addr, fn->old_size, addr,
		    val.size) || livepatch_jumps_into(addr, val.size,
		    fn->old_addr, fn->old_size)) {
			fn->cold_name = name;
			fn->cold = addr;
			fn->cold_size = val.size;
			return;
		}
	}
}

uint32_t
livepatch_crc(const void *buf, size_t size, uint32_t crc)
{
	return (crc32_raw(buf, size, crc));
}

/*
 * What tells one build of a module from another (struct
 * livepatch_md_obj): the functions and the variables it defines, by name
 * and size, and what they hold.  Asked when the module is linked and
 * nothing but its relocations has been written there: later the jumps of
 * the sets and the probes of DTrace are in its code, and its data is in
 * use.
 */
static void
livepatch_obj_id(struct livepatch_mod *m)
{
	const Elf_Sym *symtab, *s;
	const char *name;
	caddr_t strtab;
	uint64_t size;
	uint32_t crc;
	long nsyms, nstr, i;
	int type;

	nsyms = LINKER_SYMTAB_GET(m->lf, &symtab);
	nstr = LINKER_STRTAB_GET(m->lf, &strtab);
	m->funcs = 0;
	crc = ~0U;
	for (i = 0; i < nsyms && nstr > 0; i++) {
		s = &symtab[i];
		type = ELF_ST_TYPE(s->st_info);
		if ((type != STT_FUNC && type != STT_OBJECT) ||
		    !livepatch_sym_defined(s) || s->st_name >= (u_long)nstr)
			continue;
		name = strtab + s->st_name;
		crc = livepatch_crc(name, strnlen(name, nstr - s->st_name) + 1,
		    crc);
		size = htole64(s->st_size);
		crc = livepatch_crc(&size, sizeof(size), crc);
		if (type == STT_FUNC)
			m->funcs++;
	}
	m->id = livepatch_md_module_sum(m->lf, crc) ^ ~0U;
}

static struct livepatch_mod *
livepatch_mod_find(linker_file_t lf)
{
	struct livepatch_mod *m;

	TAILQ_FOREACH(m, &livepatch_mods, link) {
		if (m->lf == lf)
			break;
	}
	return (m);
}

/*
 * A loaded module by its file name.  The linker's list of files starts
 * with the kernel; our callers are the module linker's, which hold its
 * lock (at boot the system is still single-threaded).
 */
static linker_file_t
livepatch_loaded(const char *name)
{
	linker_file_t lf;

	for (lf = TAILQ_NEXT(linker_kernel_file, link); lf != NULL;
	    lf = TAILQ_NEXT(lf, link)) {
		if ((lf->flags & LINKER_FILE_LINKED) != 0 &&
		    strcmp(lf->filename, name) == 0)
			return (lf);
	}
	return (NULL);
}

/* Is m the build of t that the patch lf was made for? */
static bool
livepatch_obj_same(linker_file_t lf, const struct livepatch_target *t,
    const struct livepatch_mod *m)
{
	if (m->funcs == t->funcs && m->id == t->id)
		return (true);
	printf("livepatch: %s: built for another %s (%u functions, id %08x; "
	    "this one: %u, %08x)\n", lf->filename, t->name, t->funcs, t->id,
	    m->funcs, m->id);
	return (false);
}

static bool
livepatch_build_id_ok(const struct livepatch_md *md)
{
	size_t len;

	len = __build_id_end - __build_id_start;
	if (len <= LIVEPATCH_NOTE_HDR)
		return (false);
	len -= LIVEPATCH_NOTE_HDR;
	if (md->build_id_len == 0 || md->build_id_len > LIVEPATCH_BUILD_ID_MAX)
		return (false);
	/* The note is padded to 4 bytes; compare the hash itself. */
	if (md->build_id_len > len || len - md->build_id_len >= 4)
		return (false);
	return (memcmp(md->build_id, __build_id_start + LIVEPATCH_NOTE_HDR,
	    md->build_id_len) == 0);
}

static struct livepatch_file *
livepatch_file_find(linker_file_t lf)
{
	struct livepatch_file *f;

	sx_assert(&livepatch_lock, SA_LOCKED);
	TAILQ_FOREACH(f, &livepatch_files, link) {
		if (f->lf == lf)
			return (f);
	}
	return (NULL);
}

static bool
livepatch_set_name_taken(const char *name, const struct livepatch_file *self,
    size_t nself)
{
	struct livepatch_file *f;
	size_t i;

	for (i = 0; i < nself; i++) {
		if (strcmp(self->sets[i].name, name) == 0)
			return (true);
	}
	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->nsets; i++) {
			if (strcmp(f->sets[i].name, name) == 0)
				return (true);
		}
	}
	return (false);
}

/*
 * No jump leads to the function's veneer any more, and no thread is in it:
 * its set is disabled, or its old function is gone.
 */
static void
livepatch_veneer_free(struct livepatch_func *fn)
{
	if (fn->veneer != 0)
		livepatch_md_veneer_free(fn->veneer);
	fn->veneer = 0;
	if (fn->stub_veneer != 0)
		livepatch_md_veneer_free(fn->stub_veneer);
	fn->stub_veneer = 0;
}

static void
livepatch_file_free(struct livepatch_file *f)
{
	size_t i, j;

	if (f->sets != NULL) {
		/* The veneers are shared by all patches. */
		sx_xlock(&livepatch_lock);
		for (i = 0; i < f->nsets; i++) {
			for (j = 0; j < f->sets[i].nfuncs; j++)
				livepatch_veneer_free(&f->sets[i].funcs[j]);
		}
		sx_xunlock(&livepatch_lock);
		for (i = 0; i < f->nsets; i++)
			free(f->sets[i].funcs, M_LIVEPATCH);
		free(f->sets, M_LIVEPATCH);
	}
	free(f->states, M_LIVEPATCH);
	free(f->data, M_LIVEPATCH);
	free(f->reloc_addr, M_LIVEPATCH);
	free(f->reloc_target, M_LIVEPATCH);
	free(f->modsite_own, M_LIVEPATCH);
	free(f, M_LIVEPATCH);
}

/*
 * The modules a patch names (LIVEPATCH_OBJS_SYMBOL).  One that is loaded
 * must be the build the patch was made for; the others are bound when
 * they are loaded (livepatch_coming()).
 */
static int
livepatch_read_objs(struct livepatch_file *f)
{
	const struct livepatch_md_obj *mo;
	struct livepatch_target *t;
	struct livepatch_mod *m;
	c_linker_sym_t sym;
	linker_symval_t val;
	linker_file_t lf, tlf;
	size_t i, j;

	lf = f->lf;
	if (LINKER_LOOKUP_SYMBOL(lf, LIVEPATCH_OBJS_SYMBOL, &sym) != 0 ||
	    LINKER_DEBUG_SYMBOL_VALUES(lf, sym, &val) != 0)
		return (0);		/* the kernel alone */
	mo = (const struct livepatch_md_obj *)val.value;
	for (i = 0;; i++) {
		if (i > LIVEPATCH_MAX_OBJS ||
		    !livepatch_in_file(lf, &mo[i], sizeof(*mo))) {
			printf("livepatch: %s: bad list of modules\n",
			    lf->filename);
			return (EINVAL);
		}
		if (mo[i].name == NULL)
			break;
		if (i == LIVEPATCH_MAX_OBJS ||
		    !livepatch_str_ok(lf, mo[i].name, LIVEPATCH_MAX_SYM) ||
		    livepatch_obj_kernel(mo[i].name)) {
			printf("livepatch: %s: bad module record %zu\n",
			    lf->filename, i);
			return (EINVAL);
		}
		for (j = 0; j < i; j++) {
			if (strcmp(f->targets[j].name, mo[i].name) == 0) {
				printf("livepatch: %s: %s listed twice\n",
				    lf->filename, mo[i].name);
				return (EINVAL);
			}
		}
		t = &f->targets[i];
		t->name = mo[i].name;
		t->funcs = mo[i].funcs;
		t->id = mo[i].id;
		f->ntargets = i + 1;
		tlf = livepatch_loaded(t->name);
		if (tlf == NULL)
			continue;
		if (tlf == lf || livepatch_file_find(tlf) != NULL) {
			printf("livepatch: %s: %s is a live patch and cannot "
			    "be patched\n", lf->filename, t->name);
			return (EINVAL);
		}
		m = livepatch_mod_find(tlf);
		if (m == NULL || !livepatch_obj_same(lf, t, m))
			return (EFTYPE);
		t->lf = tlf;
	}
	return (0);
}

/*
 * The sets that the cumulative sets of a patch replace
 * (LIVEPATCH_REPLACES_SYMBOL), read after the sets.  The sets named need
 * not be loaded, now or ever.
 */
static int
livepatch_read_replaces(struct livepatch_file *f)
{
	const struct livepatch_md_replace *mr;
	struct livepatch_set *s;
	c_linker_sym_t sym;
	linker_symval_t val;
	linker_file_t lf;
	size_t i, j;

	lf = f->lf;
	if (LINKER_LOOKUP_SYMBOL(lf, LIVEPATCH_REPLACES_SYMBOL, &sym) != 0 ||
	    LINKER_DEBUG_SYMBOL_VALUES(lf, sym, &val) != 0)
		return (0);
	mr = (const struct livepatch_md_replace *)val.value;
	for (i = 0;; i++) {
		if (i > LIVEPATCH_MAX_REPLACES ||
		    !livepatch_in_file(lf, &mr[i], sizeof(*mr))) {
			printf("livepatch: %s: bad list of replaced sets\n",
			    lf->filename);
			return (EINVAL);
		}
		if (mr[i].set == NULL)
			break;
		s = NULL;
		if (i < LIVEPATCH_MAX_REPLACES &&
		    livepatch_set_name_ok(lf, mr[i].set) &&
		    livepatch_set_name_ok(lf, mr[i].old)) {
			for (j = 0; j < f->nsets; j++) {
				if (strcmp(f->sets[j].name, mr[i].set) == 0)
					s = &f->sets[j];
			}
		}
		if (s == NULL || s->replace == 0 ||
		    strcmp(mr[i].set, mr[i].old) == 0) {
			printf("livepatch: %s: bad replace record %zu\n",
			    lf->filename, i);
			return (EINVAL);
		}
		for (j = 0; j < i; j++) {
			if (strcmp(mr[j].set, mr[i].set) == 0 &&
			    strcmp(mr[j].old, mr[i].old) == 0) {
				printf("livepatch: %s: set %s: %s listed "
				    "twice\n", lf->filename, mr[i].set,
				    mr[i].old);
				return (EINVAL);
			}
		}
		s->nreplaces++;
	}
	f->replaces = mr;
	f->nreplaces = i;
	return (0);
}

/* The states of the sets (LIVEPATCH_STATES_SYMBOL), read after the sets. */
static int
livepatch_read_states(struct livepatch_file *f)
{
	const struct livepatch_md_state *mt;
	c_linker_sym_t sym;
	linker_symval_t val;
	linker_file_t lf;
	size_t i, j, n;
	bool ok;

	lf = f->lf;
	if (LINKER_LOOKUP_SYMBOL(lf, LIVEPATCH_STATES_SYMBOL, &sym) != 0 ||
	    LINKER_DEBUG_SYMBOL_VALUES(lf, sym, &val) != 0)
		return (0);
	mt = (const struct livepatch_md_state *)val.value;
	for (n = 0;; n++) {
		if (n > LIVEPATCH_MAX_STATES ||
		    !livepatch_in_file(lf, &mt[n], sizeof(*mt))) {
			printf("livepatch: %s: bad list of states\n",
			    lf->filename);
			return (EINVAL);
		}
		if (mt[n].set == NULL)
			break;
	}
	if (n == 0)
		return (0);
	f->states = mallocarray(n, sizeof(*f->states), M_LIVEPATCH,
	    M_WAITOK | M_ZERO);
	f->nstates = n;
	for (i = 0; i < n; i++) {
		ok = livepatch_set_name_ok(lf, mt[i].set) &&
		    livepatch_set_name_ok(lf, mt[i].name) &&
		    mt[i].version > 0 && mt[i].version <= INT_MAX &&
		    mt[i].flags == 0;
		for (j = 0; ok && j < f->nsets; j++) {
			if (strcmp(f->sets[j].name, mt[i].set) == 0)
				break;
		}
		if (!ok || j == f->nsets) {
			printf("livepatch: %s: bad state record %zu\n",
			    lf->filename, i);
			return (EINVAL);
		}
		f->states[i].md = &mt[i];
		f->states[i].set = &f->sets[j];
		for (j = 0; j < i; j++) {
			if (f->states[j].set == f->states[i].set &&
			    strcmp(mt[j].name, mt[i].name) == 0) {
				printf("livepatch: %s: set %s: state %s "
				    "listed twice\n", lf->filename,
				    mt[i].set, mt[i].name);
				return (EINVAL);
			}
		}
	}
	return (0);
}

/*
 * The hooks of the sets for the modules the patch changes
 * (LIVEPATCH_OBJHOOKS_SYMBOL, LIVEPATCH_OBJCHECKS_SYMBOL), read after the
 * sets and the modules.  The records of the two lists have the same form.
 * That the hooks are functions of the patch is checked once its relocations
 * are applied (livepatch_link_finish()).
 */
static int
livepatch_read_objhooks(struct livepatch_file *f, const char *symbol,
    const struct livepatch_md_objhook **list, size_t *count)
{
	const struct livepatch_md_objhook *mh;
	c_linker_sym_t sym;
	linker_symval_t val;
	linker_file_t lf;
	size_t i, j;
	bool ok;

	lf = f->lf;
	if (LINKER_LOOKUP_SYMBOL(lf, symbol, &sym) != 0 ||
	    LINKER_DEBUG_SYMBOL_VALUES(lf, sym, &val) != 0)
		return (0);
	mh = (const struct livepatch_md_objhook *)val.value;
	for (i = 0;; i++) {
		if (i > LIVEPATCH_MAX_OBJHOOKS ||
		    !livepatch_in_file(lf, &mh[i], sizeof(*mh))) {
			printf("livepatch: %s: bad list of module hooks\n",
			    lf->filename);
			return (EINVAL);
		}
		if (mh[i].set == NULL)
			break;
		ok = i < LIVEPATCH_MAX_OBJHOOKS &&
		    livepatch_set_name_ok(lf, mh[i].set) &&
		    livepatch_str_ok(lf, mh[i].obj, LIVEPATCH_MAX_SYM) &&
		    (mh[i].coming != NULL || mh[i].going != NULL);
		for (j = 0; ok && j < f->nsets; j++) {
			if (strcmp(f->sets[j].name, mh[i].set) == 0)
				break;
		}
		ok = ok && j < f->nsets;
		for (j = 0; ok && j < f->ntargets; j++) {
			if (strcmp(f->targets[j].name, mh[i].obj) == 0)
				break;
		}
		if (!ok || j == f->ntargets) {
			printf("livepatch: %s: bad module hook record %zu\n",
			    lf->filename, i);
			return (EINVAL);
		}
		for (j = 0; j < i; j++) {
			if (strcmp(mh[j].set, mh[i].set) == 0 &&
			    strcmp(mh[j].obj, mh[i].obj) == 0) {
				printf("livepatch: %s: set %s: hooks for %s "
				    "listed twice\n", lf->filename, mh[i].set,
				    mh[i].obj);
				return (EINVAL);
			}
		}
	}
	*list = mh;
	*count = i;
	return (0);
}

/*
 * The static data that the sets change (LIVEPATCH_DATA_SYMBOL), read after
 * the sets and the modules.  Where the places are is seen when their
 * objects are bound (livepatch_data_bind()).  The tool goes by the name of
 * this function: a kernel that has it takes such a list.
 */
static struct livepatch_target *livepatch_target_find(struct livepatch_file *f,
    const char *obj);

static int __noinline
livepatch_read_data(struct livepatch_file *f)
{
	const struct livepatch_md_data *md;
	struct livepatch_data *d;
	c_linker_sym_t sym;
	linker_symval_t val;
	linker_file_t lf;
	size_t i, j, n;
	int kind;
	bool ok, vop;

	lf = f->lf;
	if (LINKER_LOOKUP_SYMBOL(lf, LIVEPATCH_DATA_SYMBOL, &sym) != 0 ||
	    LINKER_DEBUG_SYMBOL_VALUES(lf, sym, &val) != 0)
		return (0);
	md = (const struct livepatch_md_data *)val.value;
	for (n = 0;; n++) {
		if (n > LIVEPATCH_MAX_DATA ||
		    !livepatch_in_file(lf, &md[n], sizeof(*md))) {
			printf("livepatch: %s: bad list of static data\n",
			    lf->filename);
			return (EINVAL);
		}
		if (md[n].set == NULL)
			break;
	}
	if (n == 0)
		return (0);
	f->data = mallocarray(n, sizeof(*f->data), M_LIVEPATCH,
	    M_WAITOK | M_ZERO);
	f->ndata = n;
	for (i = 0; i < n; i++) {
		d = &f->data[i];
		d->md = &md[i];
		vop = (md[i].flags & LIVEPATCH_DATA_VOP) != 0;
		kind = vop ? LIVEPATCH_DATA_VOP | LIVEPATCH_DATA_BYPASS :
		    md[i].flags & LIVEPATCH_DATA_KOBJ;
		ok = livepatch_set_name_ok(lf, md[i].set) &&
		    livepatch_str_ok(lf, md[i].sym, LIVEPATCH_MAX_SYM) &&
		    livepatch_obj_ok(lf, md[i].obj) &&
		    (md[i].flags & ~(LIVEPATCH_USING_SYMPOS | kind)) == 0 &&
		    md[i].size > 0 && md[i].size <= LIVEPATCH_MAX_DATUM &&
		    md[i].off <= SIZE_MAX - LIVEPATCH_MAX_DATUM &&
		    (kind == 0 || md[i].size == sizeof(uintptr_t)) &&
		    livepatch_in_file(lf, md[i].old_val, md[i].size) &&
		    livepatch_in_file(lf, md[i].new_val, md[i].size);
		for (j = 0; ok && j < f->nsets; j++) {
			if (strcmp(f->sets[j].name, md[i].set) == 0)
				break;
		}
		if (!ok || j == f->nsets) {
			printf("livepatch: %s: bad static data record %zu\n",
			    lf->filename, i);
			return (EINVAL);
		}
		d->set = &f->sets[j];
		if (livepatch_obj_kernel(md[i].obj))
			continue;
		d->target = livepatch_target_find(f, md[i].obj);
		if (d->target == NULL) {
			printf("livepatch: %s: %s is not in the patch's list "
			    "of modules\n", lf->filename, md[i].obj);
			return (EINVAL);
		}
	}
	return (0);
}

/*
 * Can the record change an operation of the vector at addr?  The two that
 * the name cache calls without a lock are never taken from another vector:
 * cache_vop_vector_register() gives them a value of its own.
 */
static bool
livepatch_vop_place(const struct livepatch_md_data *md, uintptr_t addr)
{
	uintptr_t v[2];

	if ((addr + md->off) % sizeof(uintptr_t) != 0 ||
	    md->off <= offsetof(struct vop_vector, vop_bypass) ||
	    md->off >= offsetof(struct vop_vector, registered))
		return (false);
	memcpy(&v[0], md->old_val, sizeof(v[0]));
	memcpy(&v[1], md->new_val, sizeof(v[1]));
	return ((v[0] != 0 && v[1] != 0) ||
	    (md->off != offsetof(struct vop_vector, vop_fplookup_vexec) &&
	    md->off != offsetof(struct vop_vector, vop_fplookup_symlink)));
}

/* Can the record change the methods of the class at addr? */
static bool
livepatch_kobj_place(const struct livepatch_file *f,
    const struct livepatch_md_data *md, uintptr_t addr)
{
	uintptr_t v;

	if (addr % sizeof(uintptr_t) != 0 ||
	    md->off != offsetof(struct kobj_class, methods))
		return (false);
	if (md->old_val == md->new_val)
		return (true);
	memcpy(&v, md->new_val, sizeof(v));
	return (v % sizeof(uintptr_t) == 0 && livepatch_in_file(f->lf,
	    (const void *)v, sizeof(struct kobj_method)));
}

/*
 * The table of methods that a record brings: it ends inside the patch.
 * Asked when the relocations have been applied: before that every entry
 * looks like the end.
 */
static bool
livepatch_kobj_table(const struct livepatch_file *f, struct livepatch_data *d)
{
	const struct kobj_method *m;
	size_t n;

	if ((d->md->flags & LIVEPATCH_DATA_KOBJ) == 0 || d->addr == 0 ||
	    d->md->old_val == d->md->new_val)
		return (true);
	memcpy(&m, d->md->new_val, sizeof(m));
	for (n = 0; livepatch_in_file(f->lf, &m[n], sizeof(*m)); n++) {
		if (m[n].desc == NULL) {
			d->table = m;
			d->ntable = n + 1;
			return (true);
		}
	}
	return (false);
}

/*
 * Find the places of the data records that name t (NULL: the kernel) in
 * tlf.  They lie inside their objects, and no two of a set overlap.
 */
static int
livepatch_data_bind(struct livepatch_file *f, struct livepatch_target *t,
    linker_file_t tlf)
{
	const struct livepatch_md_data *md;
	struct livepatch_data *d, *o;
	uintptr_t addr;
	size_t i, j, size;
	int error;
	bool ok;

	for (i = 0; i < f->ndata; i++) {
		d = &f->data[i];
		if (d->target != t)
			continue;
		md = d->md;
		error = livepatch_sym(tlf, md->sym, md->sympos,
		    (md->flags & LIVEPATCH_USING_SYMPOS) != 0, STT_OBJECT,
		    &addr, &size);
		if (error != 0) {
			printf("livepatch: %s: set %s: no static data %s "
			    "(sympos %d) in %s: error %d\n",
			    f->lf->filename, d->set->name, md->sym,
			    md->sympos, t != NULL ? t->name : "the kernel",
			    error);
			return (error == ENOENT ? ENOENT : EINVAL);
		}
		ok = md->off <= size && md->size <= size - md->off;
		if ((md->flags & LIVEPATCH_DATA_VOP) != 0)
			ok = ok && size == sizeof(struct vop_vector) &&
			    livepatch_vop_place(md, addr);
		if ((md->flags & LIVEPATCH_DATA_KOBJ) != 0)
			ok = ok && size >= sizeof(struct kobj_class) &&
			    livepatch_kobj_place(f, md, addr);
		addr += md->off;
		for (j = 0; ok && j < i; j++) {
			o = &f->data[j];
			ok = o->set != d->set || o->addr == 0 ||
			    addr >= o->addr + o->md->size ||
			    o->addr >= addr + md->size;
		}
		if (!ok) {
			printf("livepatch: %s: set %s: bad place in the static "
			    "data %s (%zu bytes at %zu)\n", f->lf->filename,
			    d->set->name, md->sym, md->size, md->off);
			return (EINVAL);
		}
		d->addr = addr;
		d->on = false;
	}
	return (0);
}

/*
 * What vfs_vector_op_register() puts where the vector v leaves the
 * operation at off out; NULL before it is registered.  bypass: v has a
 * vop_bypass of its own, else that was taken from its defaults, too.
 */
static uintptr_t
livepatch_vop_taken(const struct vop_vector *v, size_t off, bool bypass)
{
	uintptr_t op;

	if (!v->registered)
		return (0);
	op = 0;
	if (!bypass && v->vop_default != NULL)
		op = *(const uintptr_t *)((const char *)v->vop_default + off);
	return (op != 0 ? op : (uintptr_t)v->vop_bypass);
}

/*
 * A class of kobj(9) keeps, for each method it has been asked for, where it
 * has found it: an entry of its table, of one that it inherits, or the
 * default.  Have it look again.  This runs with every other CPU stopped,
 * and nobody holds a lock of kobj(9) for reading that.  The tool goes by the
 * name of this function: a kernel that has it takes other tables.
 */
static void __noinline
livepatch_kobj_forget(const struct livepatch_data *d)
{
	static const struct kobj_method none;
	const struct kobj_class *cls;
	struct kobj_ops *ops;
	size_t i;

	if ((d->md->flags & LIVEPATCH_DATA_KOBJ) == 0 || d->addr == 0)
		return;
	cls = (const struct kobj_class *)(d->addr - d->md->off);
	ops = cls->ops;
	if (ops == NULL || ops->cls != cls)
		return;
	for (i = 0; i < nitems(ops->cache); i++)
		ops->cache[i] = __DECONST(kobj_method_t *, &none);
}

/* A class whose table stays, and which only has to look again? */
static bool
livepatch_kobj_heir(const struct livepatch_data *d)
{

	return ((d->md->flags & LIVEPATCH_DATA_KOBJ) != 0 &&
	    d->md->old_val == d->md->new_val);
}

/* What the value val of the record (its old or its new one) is there. */
static const uint8_t *
livepatch_data_value(const struct livepatch_data *d, const void *val,
    uintptr_t *vop)
{

	if ((d->md->flags & LIVEPATCH_DATA_VOP) != 0) {
		memcpy(vop, val, sizeof(*vop));
		if (*vop == 0)
			*vop = livepatch_vop_taken((const struct vop_vector *)
			    (d->addr - d->md->off), d->md->off,
			    (d->md->flags & LIVEPATCH_DATA_BYPASS) != 0);
		return ((const uint8_t *)vop);
	}
	return (val);
}

static bool
livepatch_data_is(const struct livepatch_data *d, const void *val)
{
	uintptr_t vop;

	return (livepatch_kobj_heir(d) || memcmp((const void *)d->addr,
	    livepatch_data_value(d, val, &vop), d->md->size) == 0);
}

static void
livepatch_data_write(const struct livepatch_data *d, const void *val)
{
	const uint8_t *p;
	uintptr_t vop;
	size_t i, n;

	p = livepatch_data_value(d, val, &vop);
	for (i = 0; i < d->md->size && !livepatch_kobj_heir(d); i += n) {
		n = MIN(sizeof(uintptr_t) - (d->addr + i) % sizeof(uintptr_t),
		    d->md->size - i);
		livepatch_md_write_data(d->addr + i, p + i, n);
	}
	livepatch_kobj_forget(d);
}

/* Is the record one of s, bound, and (t not NULL) of the module t? */
static bool
livepatch_data_mine(const struct livepatch_data *d,
    const struct livepatch_set *s, const struct livepatch_target *t)
{
	return (d->set == s && d->addr != 0 && (t == NULL || d->target == t));
}

/*
 * These run with every other CPU stopped.  The record of a vector that
 * takes an operation from another one comes after the one of that: it is
 * looked at while both have their old values, and written when the other
 * has been.
 */
/* What keeps the data of s from being changed: an object, or NULL. */
static const char *
livepatch_data_blocked(const struct livepatch_set *s,
    const struct livepatch_target *t)
{
	const struct livepatch_file *f;
	size_t i;

	f = s->file;
	for (i = 0; i < f->ndata; i++) {
		if (livepatch_data_mine(&f->data[i], s, t) &&
		    !livepatch_data_is(&f->data[i], f->data[i].md->old_val))
			return (f->data[i].md->sym);
	}
	return (NULL);
}

/*
 * The new values; again: undo what livepatch_data_off() has just done, for a
 * set that stays enabled.
 */
static void
livepatch_data_on(struct livepatch_set *s, const struct livepatch_target *t,
    bool again)
{
	struct livepatch_file *f;
	struct livepatch_data *d;
	const uint8_t *p;
	uintptr_t v;
	size_t i, j;

	f = s->file;
	for (i = 0; i < f->ndata; i++) {
		d = &f->data[i];
		if (!livepatch_data_mine(d, s, t))
			continue;
		if (again && !d->undone) {
			/* Somebody else's value stays, in a place of ours. */
			d->on = d->on || d->left;
			d->left = false;
			continue;
		}
		livepatch_data_write(d, d->md->new_val);
		d->on = true;
		d->undone = d->left = false;
		p = d->md->new_val;
		for (j = 0; j + sizeof(v) <= d->md->size; j += sizeof(v)) {
			memcpy(&v, p + j, sizeof(v));
			if (livepatch_in_file(f->lf, (const void *)v, 1))
				f->given = true;
		}
	}
}

/*
 * The old values again.  A place that somebody else has written to since
 * is theirs.
 */
static void
livepatch_data_off(struct livepatch_set *s)
{
	struct livepatch_file *f;
	struct livepatch_data *d;
	size_t i;

	f = s->file;
	for (i = 0; i < f->ndata; i++) {
		d = &f->data[i];
		if (d->set != s)
			continue;
		d->undone = d->left = false;
		if (d->on && !livepatch_data_is(d, d->md->new_val)) {
			d->on = false;
			d->left = true;
		}
	}
	for (i = 0; i < f->ndata; i++) {
		d = &f->data[i];
		if (d->set != s || !d->on)
			continue;
		livepatch_data_write(d, d->md->old_val);
		d->on = false;
		d->undone = true;
	}
}

/*
 * Change the data of rv->set for that of the sets it replaces, all of it
 * or (EFTYPE) none; with rv->dry, only see whether that can be done.
 */
static int
livepatch_data_swap(struct livepatch_rv *rv)
{
	size_t i;

	for (i = 0; i < rv->nreplaced; i++)
		livepatch_data_off(rv->replaced[i]);
	rv->busy.what = livepatch_data_blocked(rv->set, NULL);
	if (rv->busy.what == NULL && !rv->dry) {
		livepatch_data_on(rv->set, NULL, false);
		return (0);
	}
	for (i = 0; i < rv->nreplaced; i++)
		livepatch_data_on(rv->replaced[i], NULL, true);
	return (rv->busy.what == NULL ? 0 : EFTYPE);
}

/* The work of a stop for the data alone (a switch thread by thread). */
static int
livepatch_rv_data(struct livepatch_rv *rv)
{

	if (rv->enable)
		return (livepatch_data_swap(rv));
	livepatch_data_off(rv->set);
	return (0);
}

static bool
livepatch_has_data(const struct livepatch_set *s)
{
	size_t i;

	for (i = 0; i < s->file->ndata; i++) {
		if (s->file->data[i].set == s)
			return (true);
	}
	return (false);
}

/*
 * Is v an address in the patch that the data of one of its sets has held,
 * a function in a table for one?  The object it is in, or NULL.  A thread
 * that read the data before it was changed back may still go there.  From a
 * table of methods it has the address of an entry, or what that names.
 */
static const char *
livepatch_data_given(const struct livepatch_file *f, uintptr_t v)
{
	const struct livepatch_md_data *md;
	const struct livepatch_data *d;
	size_t i, j;

	if (!livepatch_in_file(f->lf, (const void *)v, 1))
		return (NULL);
	for (i = 0; i < f->ndata; i++) {
		d = &f->data[i];
		md = d->md;
		if (v - (uintptr_t)d->table < d->ntable * sizeof(*d->table))
			return (md->sym);
		for (j = 0; j < d->ntable; j++) {
			if (v == (uintptr_t)d->table[j].func)
				return (md->sym);
		}
		for (j = 0; j + sizeof(v) <= md->size; j += sizeof(v)) {
			if (memcmp((const char *)md->new_val + j, &v,
			    sizeof(v)) == 0)
				return (md->sym);
		}
	}
	return (NULL);
}

/* After livepatch_data_off(): tell of what was left as it is. */
static void
livepatch_data_told(const struct livepatch_set *s)
{
	const struct livepatch_data *d;
	size_t i;

	for (i = 0; i < s->file->ndata; i++) {
		d = &s->file->data[i];
		if (d->set == s && d->left)
			printf("livepatch: %s: the static data %s has been "
			    "changed by something else since and stays as it "
			    "is\n", s->name, d->md->sym);
	}
}

/*
 * The room for stubs (LIVEPATCH_STUBS_SYMBOL), read after the sets: one
 * for each function record, in their order.  A set that is switched thread
 * by thread needs it.  That the room can be executed is seen when it is
 * first used: the module's protections are not in place yet.
 */
static int
livepatch_read_stubs(struct livepatch_file *f)
{
	c_linker_sym_t sym;
	linker_symval_t val;
	linker_file_t lf;
	size_t i, j, n;

	lf = f->lf;
	if (LINKER_LOOKUP_SYMBOL(lf, LIVEPATCH_STUBS_SYMBOL, &sym) != 0 ||
	    LINKER_DEBUG_SYMBOL_VALUES(lf, sym, &val) != 0) {
		for (i = 0; i < f->nsets; i++) {
			if (f->sets[i].perthread == 0)
				continue;
			printf("livepatch: %s: set %s is switched thread by "
			    "thread, but the patch has no room for stubs\n",
			    lf->filename, f->sets[i].name);
			return (EINVAL);
		}
		return (0);
	}
	n = 0;
	for (i = 0; i < f->nsets; i++)
		n += f->sets[i].nfuncs;
	if (!livepatch_in_file(lf, val.value, val.size) ||
	    val.size / LIVEPATCH_STUB_ROOM < n) {
		printf("livepatch: %s: bad room for stubs (%zu bytes for %zu "
		    "function(s))\n", lf->filename, val.size, n);
		return (EINVAL);
	}
	f->stubs = (uintptr_t)val.value;
	f->nstubs = n;
	n = 0;
	for (i = 0; i < f->nsets; i++) {
		for (j = 0; j < f->sets[i].nfuncs; j++)
			f->sets[i].funcs[j].stub = f->stubs +
			    n++ * LIVEPATCH_STUB_ROOM;
	}
	return (0);
}

/*
 * Is the room for the stubs of a patch memory that can be executed?  A
 * symbol can point anywhere in the module.
 */
static bool
livepatch_stubs_exec(const struct livepatch_file *f)
{
	vm_map_entry_t entry;
	vm_offset_t a, end;
	bool ok;

	a = f->stubs;
	end = a + f->nstubs * LIVEPATCH_STUB_ROOM;
	ok = f->nstubs != 0;
	vm_map_lock_read(kernel_map);
	while (ok && a < end) {
		ok = vm_map_lookup_entry(kernel_map, a, &entry) &&
		    (entry->protection & VM_PROT_EXECUTE) != 0;
		if (ok)
			a = entry->end;
	}
	vm_map_unlock_read(kernel_map);
	return (ok);
}

/*
 * The module of a hook record of the set s: t, or any that is loaded when t
 * is NULL; else NULL.
 */
static linker_file_t
livepatch_hook_module(const struct livepatch_set *s,
    const struct livepatch_target *t, const char *set, const char *obj)
{
	const struct livepatch_file *f;
	size_t i;

	f = s->file;
	if (strcmp(set, s->name) != 0)
		return (NULL);
	for (i = 0; i < f->ntargets; i++) {
		if (strcmp(f->targets[i].name, obj) == 0)
			return (t == NULL || t == &f->targets[i] ?
			    f->targets[i].lf : NULL);
	}
	return (NULL);
}

/*
 * Tell the first n records of those that livepatch_objhooks_check() asked,
 * the last one first, that the functions do not come into effect.
 */
static void
livepatch_objhooks_cancel(const struct livepatch_set *s,
    const struct livepatch_target *t, size_t n)
{
	const struct livepatch_md_objcheck *mc;
	linker_file_t lf;

	while (n-- > 0) {
		mc = &s->file->objchecks[n];
		lf = livepatch_hook_module(s, t, mc->set, mc->obj);
		if (lf != NULL && mc->cancel != NULL)
			mc->cancel(lf);
	}
}

/*
 * Ask the hooks that can refuse, before the functions of the set s in the
 * module t, or in each of its modules that is loaded, come into effect.  An
 * error is one of theirs, and nobody has to be told then.  The tool looks
 * for this function: a kernel without it does not know the records.
 */
static int __noinline
livepatch_objhooks_check(const struct livepatch_set *s,
    const struct livepatch_target *t)
{
	const struct livepatch_md_objcheck *mc;
	linker_file_t lf;
	size_t i;
	int error;

	for (i = 0; i < s->file->nobjchecks; i++) {
		mc = &s->file->objchecks[i];
		lf = livepatch_hook_module(s, t, mc->set, mc->obj);
		if (lf == NULL || mc->check == NULL ||
		    (error = mc->check(lf)) == 0)
			continue;
		printf("livepatch: %s: the check for %s refused (%d)\n",
		    s->name, mc->obj, error);
		livepatch_objhooks_cancel(s, t, i);
		return (error > 0 && error <= ELAST ? error : ECANCELED);
	}
	return (0);
}

/*
 * Run the hooks of an enabled (or just disabled) set for the module t,
 * or for each of its modules that is loaded when t is NULL.
 */
static void
livepatch_objhooks_run(const struct livepatch_set *s,
    const struct livepatch_target *t, bool coming)
{
	const struct livepatch_md_objhook *mh;
	linker_file_t lf;
	size_t i;

	for (i = 0; i < s->file->nobjhooks; i++) {
		mh = &s->file->objhooks[i];
		lf = livepatch_hook_module(s, t, mh->set, mh->obj);
		if (lf == NULL)
			continue;
		if (coming && mh->coming != NULL)
			mh->coming(lf);
		else if (!coming && mh->going != NULL)
			mh->going(lf);
	}
}

/* Would enabling s, a cumulative set, replace o? */
static bool
livepatch_replaces(const struct livepatch_set *s,
    const struct livepatch_set *o)
{
	const struct livepatch_md_replace *mr;
	size_t i;

	if (s->replace == 0 || o == s)
		return (false);
	if (s->nreplaces == 0)
		return (true);
	for (i = 0; i < s->file->nreplaces; i++) {
		mr = &s->file->replaces[i];
		if (strcmp(mr->set, s->name) == 0 &&
		    strcmp(mr->old, o->name) == 0)
			return (true);
	}
	return (false);
}

static struct livepatch_target *
livepatch_target_find(struct livepatch_file *f, const char *obj)
{
	size_t i;

	for (i = 0; i < f->ntargets; i++) {
		if (strcmp(f->targets[i].name, obj) == 0)
			return (&f->targets[i]);
	}
	return (NULL);
}

/* The object a record names: NULL for the kernel. */
static int
livepatch_target(struct livepatch_file *f, const char *obj,
    struct livepatch_target **tp)
{

	*tp = NULL;
	if (livepatch_obj_kernel(obj))
		return (0);
	*tp = livepatch_target_find(f, obj);
	if (*tp != NULL)
		return (0);
	printf("livepatch: %s: %s is not in the patch's list of modules\n",
	    f->lf->filename, obj);
	return (EINVAL);
}

static const char *
livepatch_target_name(const struct livepatch_target *t)
{
	return (t != NULL ? t->name : "the kernel");
}

/*
 * Do two records name the same function?  Bound ones by its address,
 * unbound ones by its module, name and position.
 */
static bool
livepatch_same_func(const struct livepatch_func *a,
    const struct livepatch_func *b)
{
	if (a->old_addr != 0 || b->old_addr != 0)
		return (a->old_addr == b->old_addr);
	return (a->sympos == b->sympos && a->usepos == b->usepos &&
	    strcmp(a->name, b->name) == 0 &&
	    strcmp(a->target->name, b->target->name) == 0);
}

/* The jump from a bound function to its replacement. */
static int
livepatch_redirect(struct livepatch_set *s, struct livepatch_func *fn)
{
	const char *why;
	uintptr_t room;
	int error;

	/* Where it matters, the module's protections are in place by now. */
	room = 0;
	if (LIVEPATCH_VENEER_SIZE != 0 && fn->stub != 0 &&
	    livepatch_stubs_exec(s->file))
		room = fn->stub + LIVEPATCH_STUB_SIZE;
	livepatch_veneer_free(fn);
	error = livepatch_md_veneer(fn->old_addr, fn->new_addr, room,
	    &fn->veneer, &why);
	if (error == 0 && fn->stub != 0)
		error = livepatch_md_veneer(fn->old_addr, fn->stub,
		    room != 0 ? room + LIVEPATCH_VENEER_SIZE : 0,
		    &fn->stub_veneer, &why);
	if (error == 0) {
		fn->len = livepatch_md_redirect(fn->insn, fn->old_addr,
		    fn->new_addr, fn->veneer);
		if (fn->len == 0 || fn->len > fn->old_size) {
			why = "its replacement is out of reach";
			error = ERANGE;
		}
	}
	if (error != 0)
		printf("livepatch: %s: set %s: cannot redirect %s: %s\n",
		    s->file->lf->filename, s->name, fn->name, why);
	return (error);
}

/*
 * Note the DTrace SDT tracepoints in the first bytes of a bound function:
 * nops that sdt makes a jump while a probe is enabled.  Once the bytes are
 * ours it leaves them alone (sys/textown.h), so they must be nops when we
 * save them: with the jump among them, the probe would come back enabled
 * for good when the patch is disabled.
 */
static void
livepatch_tracepoints(linker_file_t tlf, struct livepatch_func *fn)
{
#if defined(KDTRACE_HOOKS) && defined(_SDT_TRACEPOINT_SET)
	struct sdt_tracepoint *tp, *start, *stop;
#endif

	fn->ntps = 0;
#if defined(KDTRACE_HOOKS) && defined(_SDT_TRACEPOINT_SET)
	if (linker_file_lookup_set(tlf, __XSTRING(_SDT_TRACEPOINT_SET),
	    &start, &stop, NULL) != 0)
		return;
	for (tp = start; tp < stop; tp++) {
		if (tp->patchpoint >= fn->old_addr &&
		    tp->patchpoint - fn->old_addr < LIVEPATCH_TEXT_MAX &&
		    fn->ntps < nitems(fn->tps))
			fn->tps[fn->ntps++] = tp->patchpoint - fn->old_addr;
	}
#endif
}

/*
 * Is one of them a jump now, in the len bytes that would be replaced, the
 * first of which, skip, are not the function's own?
 */
static bool
livepatch_tracepoint_on(const struct livepatch_func *fn, size_t skip,
    size_t len)
{
	u_int i;

	for (i = 0; i < fn->ntps; i++) {
		if (fn->tps[i] >= skip && fn->tps[i] < len &&
		    livepatch_md_tracepoint_on(fn->old_addr + fn->tps[i]))
			return (true);
	}
	return (false);
}

/*
 * Forget the addresses of the records that name t.  What the code of the
 * patch holds of them is no longer used: it is reached only from the
 * functions of t.
 */
static void
livepatch_unbind(struct livepatch_file *f, struct livepatch_target *t)
{
	struct livepatch_func *fn;
	size_t i, j;

	for (i = 0; i < f->md->relocs_count; i++) {
		if (f->reloc_target[i] == t)
			f->reloc_addr[i] = 0;
	}
	for (i = 0; i < f->ndata; i++) {
		if (f->data[i].target == t) {
			f->data[i].addr = 0;
			f->data[i].on = f->data[i].left = false;
		}
	}
	for (i = 0; i < f->nsets; i++) {
		for (j = 0; j < f->sets[i].nfuncs; j++) {
			fn = &f->sets[i].funcs[j];
			if (fn->target == t) {
				livepatch_veneer_free(fn);
				fn->old_addr = 0;
				fn->old_size = 0;
				fn->len = 0;
			}
		}
	}
}

/*
 * What the linker of modules gives a reference to __this_linker_file
 * (kern_linker.c; THIS_MODULE of LinuxKPI): the file it is in.  In the new
 * code of a module's function that is the module, and the linker would take
 * the patch, which is gone one day.  The tool looks for this function to
 * know that a kernel can do that.
 */
static __noinline bool
livepatch_sym_file(linker_file_t lf, const char *name, uintptr_t *addr)
{

	if (lf == linker_kernel_file ||
	    strcmp(name, "__this_linker_file") != 0)
		return (false);
	*addr = (uintptr_t)lf;
	return (true);
}

/*
 * Resolve the records that name t (NULL: the kernel) in tlf, which is t
 * loaded or being loaded.
 */
static int
livepatch_bind(struct livepatch_file *f, struct livepatch_target *t,
    linker_file_t tlf)
{
	struct livepatch_md_reloc *r;
	struct livepatch_set *s;
	struct livepatch_func *fn;
	linker_file_t lf;
	const char *why;
	size_t i, j, k;
	int error;

	lf = f->lf;
	for (i = 0; i < f->md->relocs_count; i++) {
		if (f->reloc_target[i] != t)
			continue;
		r = &f->md->relocs[i];
		if (livepatch_sym_file(tlf, r->sym, &f->reloc_addr[i]))
			continue;
		error = livepatch_sym(tlf, r->sym, r->sympos,
		    (r->flags & LIVEPATCH_USING_SYMPOS) != 0, STT_NOTYPE,
		    &f->reloc_addr[i], NULL);
		if (error != 0) {
			printf("livepatch: %s: cannot resolve %s (sympos %d) "
			    "in %s: error %d\n", lf->filename, r->sym,
			    r->sympos, livepatch_target_name(t), error);
			return (error == EEXIST ? EINVAL : ENOENT);
		}
	}
	for (i = 0; i < f->nsets; i++) {
		s = &f->sets[i];
		for (j = 0; j < s->nfuncs; j++) {
			fn = &s->funcs[j];
			if (fn->target != t)
				continue;
			error = livepatch_sym(tlf, fn->name, fn->sympos,
			    fn->usepos, STT_FUNC, &fn->old_addr,
			    &fn->old_size);
			if (error != 0) {
				fn->old_addr = 0;
				printf("livepatch: %s: set %s: no function %s "
				    "(sympos %d) in %s: error %d\n",
				    lf->filename, s->name, fn->name,
				    fn->sympos, livepatch_target_name(t),
				    error);
				return (error == ENOENT ? ENOENT : EINVAL);
			}
			error = livepatch_md_check(fn->old_addr, fn->old_size,
			    0, &why);
			if (error != 0) {
				printf("livepatch: %s: set %s: %s: %s\n",
				    lf->filename, s->name, fn->name, why);
				return (error);
			}
			livepatch_tracepoints(tlf, fn);
			livepatch_cold_part(tlf, fn);
			for (k = 0; k < j; k++) {
				if (s->funcs[k].old_addr == fn->old_addr) {
					printf("livepatch: %s: set %s: %s "
					    "listed twice\n", lf->filename,
					    s->name, fn->name);
					return (EINVAL);
				}
			}
			/* Before that, livepatch_link_finish() does it. */
			if (f->linked) {
				error = livepatch_redirect(s, fn);
				if (error != 0)
					return (error);
			}
		}
	}
	return (livepatch_data_bind(f, t, tlf));
}

/*
 * Read the records once the module's own relocations are applied: check
 * them, then resolve those that name the kernel or a loaded module.
 * Called with the lock held, before the file is on the list.
 */
static int
livepatch_read(struct livepatch_file *f)
{
	struct livepatch_md *md;
	struct livepatch_md_reloc *r;
	struct livepatch_md_set *ms;
	struct livepatch_md_func *mf;
	struct livepatch_set *s;
	struct livepatch_func *fn;
	linker_file_t lf;
	const char *why;
	size_t i, j, k;
	int error;

	lf = f->lf;
	md = f->md;
	if (md->version != LIVEPATCH_MD_VERSION) {
		printf("livepatch: %s: unsupported format version %d\n",
		    lf->filename, md->version);
		return (EFTYPE);
	}
	if (!livepatch_build_id_ok(md)) {
		printf("livepatch: %s: built for another kernel "
		    "(build-id mismatch)\n", lf->filename);
		return (EFTYPE);
	}
	if (md->sets_count == 0 || md->sets_count > LIVEPATCH_MAX_SETS ||
	    !livepatch_in_file(lf, md->sets,
	    md->sets_count * sizeof(*md->sets)) ||
	    md->relocs_count > LIVEPATCH_MAX_RELOCS ||
	    (md->relocs_count > 0 && !livepatch_in_file(lf, md->relocs,
	    md->relocs_count * sizeof(*md->relocs)))) {
		printf("livepatch: %s: bad records\n", lf->filename);
		return (EINVAL);
	}
	error = livepatch_read_objs(f);
	if (error != 0)
		return (error);

	if (md->relocs_count > 0) {
		f->reloc_addr = mallocarray(md->relocs_count,
		    sizeof(*f->reloc_addr), M_LIVEPATCH, M_WAITOK | M_ZERO);
		f->reloc_target = mallocarray(md->relocs_count,
		    sizeof(*f->reloc_target), M_LIVEPATCH, M_WAITOK | M_ZERO);
	}
	for (i = 0; i < md->relocs_count; i++) {
		r = &md->relocs[i];
		if (!livepatch_str_ok(lf, r->sym, LIVEPATCH_MAX_SYM) ||
		    !livepatch_obj_ok(lf, r->obj)) {
			printf("livepatch: %s: bad reloc record %zu\n",
			    lf->filename, i);
			return (EINVAL);
		}
		error = livepatch_target(f, r->obj, &f->reloc_target[i]);
		if (error != 0)
			return (error);
	}

	f->sets = mallocarray(md->sets_count, sizeof(*f->sets), M_LIVEPATCH,
	    M_WAITOK | M_ZERO);
	for (i = 0; i < md->sets_count; i++) {
		ms = &md->sets[i];
		s = &f->sets[i];
		if (!livepatch_set_name_ok(lf, ms->name)) {
			printf("livepatch: %s: bad set name in set %zu\n",
			    lf->filename, i);
			return (EINVAL);
		}
		if (livepatch_set_name_taken(ms->name, f, i)) {
			printf("livepatch: %s: set %s is already loaded\n",
			    lf->filename, ms->name);
			return (EEXIST);
		}
		if (ms->funcs_count > LIVEPATCH_MAX_FUNCS ||
		    (ms->funcs_count > 0 && !livepatch_in_file(lf, ms->funcs,
		    ms->funcs_count * sizeof(*ms->funcs)))) {
			printf("livepatch: %s: set %s: bad function list\n",
			    lf->filename, ms->name);
			return (EINVAL);
		}
		s->file = f;
		s->md = ms;
		s->name = ms->name;
		s->replace = (ms->flags & LIVEPATCH_SET_REPLACE) != 0;
		/* Data alone is changed for every thread at once. */
		s->perthread = ms->funcs_count > 0 &&
		    (ms->flags & LIVEPATCH_SET_PERTHREAD) != 0;
		s->funcs = mallocarray(MAX(ms->funcs_count, 1),
		    sizeof(*s->funcs), M_LIVEPATCH, M_WAITOK | M_ZERO);
		/* Counted as it fills, for livepatch_file_free(). */
		f->nsets = i + 1;
		s->nfuncs = ms->funcs_count;
		for (j = 0; j < ms->funcs_count; j++) {
			mf = &ms->funcs[j];
			fn = &s->funcs[j];
			if (!livepatch_str_ok(lf, mf->old_sym,
			    LIVEPATCH_MAX_SYM) ||
			    !livepatch_obj_ok(lf, mf->old_obj)) {
				printf("livepatch: %s: set %s: bad function "
				    "record %zu\n", lf->filename, ms->name, j);
				return (EINVAL);
			}
			error = livepatch_target(f, mf->old_obj, &fn->target);
			if (error != 0)
				return (error);
			fn->name = mf->old_sym;
			fn->sympos = mf->sympos;
			fn->usepos = (mf->flags & LIVEPATCH_USING_SYMPOS) != 0;
			if (strncmp(fn->name, LIVEPATCH_PREFIX,
			    sizeof(LIVEPATCH_PREFIX) - 1) == 0) {
				printf("livepatch: %s: set %s: %s cannot be "
				    "patched\n", lf->filename, ms->name,
				    fn->name);
				return (EINVAL);
			}
			if (fn->target == NULL &&
			    (why = livepatch_md_untouchable(fn->name)) !=
			    NULL) {
				printf("livepatch: %s: set %s: %s cannot be "
				    "patched: %s\n", lf->filename, ms->name,
				    fn->name, why);
				return (EINVAL);
			}
			/* Bound, the addresses tell; this is for the rest. */
			for (k = 0; k < j; k++) {
				if (fn->target != NULL &&
				    s->funcs[k].target == fn->target &&
				    livepatch_same_func(&s->funcs[k], fn)) {
					printf("livepatch: %s: set %s: %s "
					    "listed twice\n", lf->filename,
					    ms->name, fn->name);
					return (EINVAL);
				}
			}
		}
	}

	error = livepatch_read_replaces(f);
	if (error != 0)
		return (error);
	error = livepatch_read_states(f);
	if (error != 0)
		return (error);
	error = livepatch_read_objhooks(f, LIVEPATCH_OBJHOOKS_SYMBOL,
	    &f->objhooks, &f->nobjhooks);
	if (error != 0)
		return (error);
	/* Records of the same form: two names, two functions. */
	error = livepatch_read_objhooks(f, LIVEPATCH_OBJCHECKS_SYMBOL,
	    (const struct livepatch_md_objhook **)&f->objchecks,
	    &f->nobjchecks);
	if (error != 0)
		return (error);
	error = livepatch_read_data(f);
	if (error != 0)
		return (error);
	for (i = 0; i < f->nsets; i++) {
		if (f->sets[i].nfuncs == 0 &&
		    !livepatch_has_data(&f->sets[i])) {
			printf("livepatch: %s: set %s changes nothing\n",
			    lf->filename, f->sets[i].name);
			return (EINVAL);
		}
	}
	error = livepatch_read_stubs(f);
	if (error != 0)
		return (error);

	error = livepatch_bind(f, NULL, linker_kernel_file);
	for (i = 0; error == 0 && i < f->ntargets; i++) {
		if (f->targets[i].lf != NULL)
			error = livepatch_bind(f, &f->targets[i],
			    f->targets[i].lf);
		else
			printf("livepatch: %s: %s is not loaded; its functions "
			    "are patched when it is\n", lf->filename,
			    f->targets[i].name);
	}
	return (error);
}

int
livepatch_link_prepare(linker_file_t lf)
{
	struct livepatch_file *f;
	c_linker_sym_t sym;
	linker_symval_t val;
	int error;

	if (LINKER_LOOKUP_SYMBOL(lf, LIVEPATCH_MD_SYMBOL, &sym) != 0 ||
	    LINKER_DEBUG_SYMBOL_VALUES(lf, sym, &val) != 0)
		return (0);		/* not a live patch */
	if (!livepatch_in_file(lf, val.value, sizeof(struct livepatch_md))) {
		printf("livepatch: %s: %s is not in the module\n",
		    lf->filename, LIVEPATCH_MD_SYMBOL);
		return (EINVAL);
	}

	f = malloc(sizeof(*f), M_LIVEPATCH, M_WAITOK | M_ZERO);
	f->lf = lf;
	f->md = (struct livepatch_md *)val.value;
	sx_xlock(&livepatch_lock);
	error = livepatch_read(f);
	if (error == 0) {
		/* For livepatch_write_seen(). */
		spinlock_enter();
		TAILQ_INSERT_TAIL(&livepatch_files, f, link);
		spinlock_exit();
	}
	sx_xunlock(&livepatch_lock);
	if (error != 0)
		livepatch_file_free(f);
	return (error);
}

int
livepatch_link_lookup(linker_file_t lf, Elf_Size index, Elf_Addr *res)
{
	struct livepatch_file *f;
	int error;
	bool locked;

	/*
	 * Under livepatch_coming() the lock is ours already.  An unbound
	 * record gives 0: the code that refers to it is not reached before
	 * the module is there and the relocation is applied again.
	 */
	error = 0;
	locked = sx_xlocked(&livepatch_lock);
	if (!locked)
		sx_slock(&livepatch_lock);
	f = livepatch_file_find(lf);
	if (f == NULL) {
		printf("livepatch: %s: live patch symbol without %s\n",
		    lf->filename, LIVEPATCH_MD_SYMBOL);
		error = ENOENT;
	} else if (index >= f->md->relocs_count) {
		printf("livepatch: %s: reloc index %ju out of range\n",
		    lf->filename, (uintmax_t)index);
		error = EINVAL;
	} else
		*res = f->reloc_addr[index];
	if (!locked)
		sx_sunlock(&livepatch_lock);
	if (error != 0)
		*res = 0;
	return (error);
}

/*
 * The module's code: from its first to the end of its last function.
 * With a replacement outside them (a function symbol without a size), or
 * where a module has code outside its functions, the whole module.
 */
static void
livepatch_code_range(struct livepatch_file *f)
{
	linker_file_t lf;
	const Elf_Sym *symtab, *es;
	uintptr_t lo, hi, a;
	long nsyms, i;
	size_t j, k;

	lf = f->lf;
	lo = UINTPTR_MAX;
	hi = 0;
	symtab = NULL;
	nsyms = LIVEPATCH_CODE_WHOLE ? 0 : LINKER_SYMTAB_GET(lf, &symtab);
	for (i = 0; i < nsyms; i++) {
		es = &symtab[i];
		/* Not undefined, absolute or a live-patch reference. */
		if (ELF_ST_TYPE(es->st_info) != STT_FUNC || es->st_size == 0 ||
		    es->st_shndx == SHN_UNDEF || es->st_shndx >= SHN_LORESERVE)
			continue;
		a = es->st_value;
		if (!livepatch_in_file(lf, (const void *)a, es->st_size))
			continue;
		lo = MIN(lo, a);
		hi = MAX(hi, a + es->st_size);
	}
	for (j = 0; j < f->nsets && lo < hi; j++) {
		for (k = 0; k < f->sets[j].nfuncs; k++) {
			a = f->sets[j].funcs[k].new_addr;
			if (a < lo || a >= hi) {
				lo = hi;
				break;
			}
		}
	}
	if (lo >= hi) {
		lo = (uintptr_t)lf->address;
		hi = lo + lf->size;
	}
	f->code_lo = lo;
	f->code_hi = hi;
}

/*
 * The DTrace SDT probe sites in the code of a patch (the tool carries the
 * records of the functions it replaces).  sdt reads the same set when the
 * module is loaded, and from then on writes the sites as it enables and
 * disables their probes.  A probe that was enabled before that is not
 * written by it; livepatch_sites() is.
 *
 * sdt keeps the sites of a probe in a list of the probe.  When a module
 * defines the probe, the list goes with the module, and sdt lets no module
 * go whose list has a site left: one of a patch, which stays when the
 * module goes, must not be there.  Such sites are in a set of ours
 * (LIVEPATCH_SITES_SET) that sdt does not know.  They follow a site of the
 * same probe in the module's own code: sdt says what it writes there
 * (text_write_seen), and livepatch_write_seen() does the same to them.
 */
#if defined(KDTRACE_HOOKS) && defined(_SDT_TRACEPOINT_SET)
static const struct sdt_tracepoint *livepatch_ksites, *livepatch_ksites_end;

static void
livepatch_sites_find(struct livepatch_file *f)
{
	struct sdt_tracepoint *start, *stop;
	uintptr_t *own;
	size_t n;

	if (livepatch_ksites == NULL && linker_file_lookup_set(
	    linker_kernel_file, __XSTRING(_SDT_TRACEPOINT_SET), &start, &stop,
	    NULL) == 0) {
		livepatch_ksites = start;
		livepatch_ksites_end = stop;
	}
	if (linker_file_lookup_set(f->lf, __XSTRING(_SDT_TRACEPOINT_SET),
	    &start, &stop, NULL) == 0 &&
	    livepatch_in_file(f->lf, start, (uintptr_t)stop -
	    (uintptr_t)start)) {
		f->sites = start;
		f->sites_end = stop;
	}
	if (linker_file_lookup_set(f->lf, LIVEPATCH_SITES_SET, &start, &stop,
	    NULL) == 0 &&
	    livepatch_in_file(f->lf, start, (uintptr_t)stop -
	    (uintptr_t)start)) {
		n = ((uintptr_t)stop - (uintptr_t)start) / sizeof(*start);
		own = mallocarray(n + 1, sizeof(*own), M_LIVEPATCH,
		    M_WAITOK | M_ZERO);
		spinlock_enter();
		f->modsites = start;
		f->modsite_own = own;
		f->nmodsites = n;
		spinlock_exit();
	}
}

/*
 * The module lf, which f changes, has been linked (bind) or goes: find a
 * site in its code for each probe of its own that has one in the code of
 * the patch, or forget them.
 */
static void
livepatch_modsites(struct livepatch_file *f, linker_file_t lf, bool bind)
{
	const struct sdt_tracepoint *ms;
	struct sdt_tracepoint *tp, *start, *stop;
	size_t i;

	ms = f->modsites;
	if (!bind) {
		for (i = 0; i < f->nmodsites; i++) {
			if (livepatch_in_file(lf,
			    (const void *)f->modsite_own[i], 1))
				f->modsite_own[i] = 0;
		}
		return;
	}
	if (f->nmodsites == 0 || linker_file_lookup_set(lf,
	    __XSTRING(_SDT_TRACEPOINT_SET), &start, &stop, NULL) != 0)
		return;
	for (i = 0; i < f->nmodsites; i++) {
		if (!livepatch_in_file(lf, ms[i].probe, sizeof(*ms[i].probe)))
			continue;
		for (tp = start; tp < stop; tp++) {
			/* One that sdt writes. */
			if (tp->probe == ms[i].probe &&
			    sdt_tracepoint_valid(tp->patchpoint, tp->target))
				break;
		}
		if (tp < stop)
			f->modsite_own[i] = tp->patchpoint;
	}
}

/*
 * The jump sdt makes of the site tp when its probe is enabled; its length,
 * or 0 when the record does not lead from the code of the patch into it.
 */
static size_t
livepatch_site_jump(const struct livepatch_file *f,
    const struct sdt_tracepoint *tp, uint8_t *insn)
{
	size_t len;

	if (tp->patchpoint < f->code_lo || tp->patchpoint >= f->code_hi ||
	    tp->target < f->code_lo || tp->target >= f->code_hi)
		return (0);
	len = livepatch_md_site_jump(insn, tp->patchpoint, tp->target);
	return (len <= f->code_hi - tp->patchpoint ? len : 0);
}

/*
 * What is written at addr, in the kernel's text or a module's, before it
 * is: by sdt at a site that some of ours follow?  sdt writes with every
 * other CPU waiting in its rendezvous, so no thread is inside the site,
 * and whoever changes the list of the patches or their sites is at a place
 * where it has its interrupts enabled, before the change or after it.
 *
 * Off, the site becomes the one instruction it was, not the five sdt puts
 * at its own: a thread is still before it or after it when the probe is
 * enabled the next time.
 */
static void
livepatch_write_seen(uintptr_t addr, const void *bytes, size_t len)
{
	const struct sdt_tracepoint *tp;
	struct livepatch_file *f;
	uint8_t jump[LIVEPATCH_TEXT_MAX], nop[LIVEPATCH_TEXT_MAX];
	uintptr_t site;
	size_t i;
	int write;
	bool on;

	/*
	 * A breakpoint of fbt or kinst is none of the two.  But kinst puts
	 * instructions back, too, and on arm64 one of them can be a branch
	 * or a nop as long as sdt's.  It does that with the other CPUs
	 * running, and the sites follow sdt only.
	 */
	write = livepatch_md_tracepoint_write(bytes, len);
	if (write < 0 || len != livepatch_md_tracepoint_nop(nop) ||
	    (smp_started && !mtx_owned(&smp_ipi_mtx)))
		return;
	on = write != 0;
	TAILQ_FOREACH(f, &livepatch_files, link) {
		tp = f->modsites;
		for (i = 0; i < f->nmodsites; i++) {
			if (f->modsite_own[i] != addr ||
			    livepatch_site_jump(f, &tp[i], jump) != len)
				continue;
			site = tp[i].patchpoint;
			if (on ? !livepatch_md_tracepoint_made(site) :
			    memcmp((const void *)site, jump, len) != 0)
				continue;
			livepatch_md_write(site, on ? jump : nop, len);
			livepatch_sites_followed++;
		}
	}
}

/*
 * Is the site a jump, or was it to be one?  One that we keep sdt out of
 * shows it by the write sdt wanted to make there; without such a write it
 * does not tell (-1).
 */
static int
livepatch_site_on(uintptr_t site, const struct text_claim *c, size_t n)
{
	uint8_t bytes[TEXT_DEFERRED_LEN];
	size_t i, len;

	len = text_deferred_bytes(site, bytes);
	if (len != 0)
		return (livepatch_md_tracepoint_write(bytes, len) > 0 ? 1 : -1);
	for (i = 0; i < n; i++) {
		if (site >= c[i].lo && site < c[i].hi)
			return (-1);
	}
	return (livepatch_md_tracepoint_on(site) ? 1 : 0);
}

/*
 * Is the probe enabled?  sdt keeps no such state; its sites in the kernel
 * show it.
 */
static bool
livepatch_probe_on(const struct sdt_probe *probe, const struct text_claim *c,
    size_t n)
{
	const struct sdt_tracepoint *tp;

	for (tp = livepatch_ksites; tp < livepatch_ksites_end; tp++) {
		if (tp->probe == probe &&
		    livepatch_site_on(tp->patchpoint, c, n) > 0)
			return (true);
	}
	return (false);
}

/*
 * With every CPU stopped: a site in the code of a patch that sdt has
 * never written, and whose probe is enabled, becomes the jump sdt would
 * have written.  The site is one instruction until then, so a thread in
 * the new code is before it or after it.  sdt puts nops back itself when
 * the probe is disabled, the record being in its list by then, and
 * livepatch_write_seen() does at a site of a module's probe.
 */
static void
livepatch_sites(const struct text_claim *c, size_t n)
{
	const struct sdt_tracepoint *tp;
	struct livepatch_file *f;
	uint8_t insn[LIVEPATCH_TEXT_MAX];
	size_t i, len;

	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (tp = f->sites; tp < (const struct sdt_tracepoint *)
		    f->sites_end; tp++) {
			len = livepatch_site_jump(f, tp, insn);
			if (len == 0 ||
			    !livepatch_md_tracepoint_made(tp->patchpoint) ||
			    !livepatch_probe_on(tp->probe, c, n))
				continue;
			livepatch_md_write(tp->patchpoint, insn, len);
			livepatch_sites_written++;
		}
		tp = f->modsites;
		for (i = 0; i < f->nmodsites; i++) {
			if (f->modsite_own[i] == 0 ||
			    livepatch_site_on(f->modsite_own[i], c, n) <= 0)
				continue;
			len = livepatch_site_jump(f, &tp[i], insn);
			if (len == 0 ||
			    !livepatch_md_tracepoint_made(tp[i].patchpoint))
				continue;
			livepatch_md_write(tp[i].patchpoint, insn, len);
			livepatch_sites_written++;
		}
	}
}

/*
 * Whether sdt has forgotten the sites in the code of the patch: it takes
 * all of them out of the lists of their probes, or none, when an unload
 * of the file is tried, which may be refused after that.  (While sdt is
 * not loaded there is nothing to forget; it reads the set when it comes.)
 */
static bool
livepatch_sites_forgotten(const struct livepatch_file *f)
{
	const struct sdt_tracepoint *in, *tp;
	uint8_t insn[LIVEPATCH_TEXT_MAX];

	if (sdt_probe_func == sdt_probe_stub)
		return (false);
	for (tp = f->sites; tp < (const struct sdt_tracepoint *)f->sites_end;
	    tp++) {
		/* sdt takes no notice of what is not a site. */
		if (livepatch_site_jump(f, tp, insn) == 0)
			continue;
		STAILQ_FOREACH(in, &tp->probe->tracepoint_list,
		    tracepoint_entry) {
			if (in == tp)
				return (false);
		}
		return (true);
	}
	return (false);
}

/*
 * With every CPU stopped: the sites that sdt has forgotten are turned off,
 * and livepatch_sites() does not write them any more.  Nobody would turn
 * one off when its probe is disabled, and the probe has no number then.
 */
static int
livepatch_rv_silence(struct livepatch_rv *rv)
{
	const struct sdt_tracepoint *tp;
	struct livepatch_file *f;
	uint8_t insn[LIVEPATCH_TEXT_MAX];
	size_t len;

	f = rv->file;
	for (tp = f->sites; tp < (const struct sdt_tracepoint *)f->sites_end;
	    tp++) {
		len = livepatch_site_jump(f, tp, insn);
		if (len == 0 ||
		    memcmp((const void *)tp->patchpoint, insn, len) != 0)
			continue;
		len = livepatch_md_tracepoint_nop(insn);
		livepatch_md_write(tp->patchpoint, insn, len);
	}
	f->sites = f->sites_end = NULL;
	return (0);
}
#else
static void
livepatch_sites_find(struct livepatch_file *f __unused)
{
}

static void
livepatch_modsites(struct livepatch_file *f __unused,
    linker_file_t lf __unused, bool bind __unused)
{
}

static void
livepatch_sites(const struct text_claim *c __unused, size_t n __unused)
{
}

static bool
livepatch_sites_forgotten(const struct livepatch_file *f __unused)
{
	return (false);
}

static int
livepatch_rv_silence(struct livepatch_rv *rv __unused)
{
	return (0);
}
#endif

static bool	livepatch_tr_concerns(const struct livepatch_file *f);

static int	livepatch_rendezvous(struct livepatch_rv *rv);

/*
 * With every CPU stopped: redirect what the enabled sets of rv->file
 * patch in rv->target, a module that has been linked and has not run.
 * Nobody is inside.  The CPUs stop for the other writers of kernel text:
 * none of them writes between the look at the entries and the jumps, and
 * from the end of the stop they are kept out (livepatch_claims()).  And
 * change the static data of the module that those sets change.
 */
static int
livepatch_rv_coming(struct livepatch_rv *rv)
{
	struct livepatch_set *s;
	struct livepatch_func *fn;
	const char *why;
	size_t i, j;
	int pass;

	for (i = 0; i < rv->file->nsets; i++) {
		s = &rv->file->sets[i];
		if (s->enabled && (rv->busy.what = livepatch_data_blocked(s,
		    rv->target)) != NULL)
			return (EFTYPE);
	}
	for (pass = 0; pass < 2; pass++) {
		for (i = 0; i < rv->file->nsets; i++) {
			s = &rv->file->sets[i];
			for (j = 0; s->enabled && j < s->nfuncs; j++) {
				fn = &s->funcs[j];
				if (fn->target != rv->target)
					continue;
				if (pass == 0) {
					if (livepatch_md_check(fn->old_addr,
					    fn->old_size, fn->len, &why) == 0 &&
					    !livepatch_tracepoint_on(fn, 0,
					    fn->len))
						continue;
					rv->busy.what = fn->name;
					return (EIO);
				}
				memcpy(fn->saved, (void *)fn->old_addr, fn->len);
				livepatch_md_write(fn->old_addr, fn->insn,
				    fn->len);
				rv->count++;
			}
			if (s->enabled && pass != 0)
				livepatch_data_on(s, rv->target, false);
		}
	}
	return (0);
}

/* With every CPU stopped: nothing but the claims on the text. */
static int
livepatch_rv_sync(struct livepatch_rv *rv __unused)
{
	return (0);
}

/* Stop the CPUs for the work; ours of f in the module t, if any. */
static int
livepatch_rv_simple(int (*work)(struct livepatch_rv *),
    struct livepatch_file *f, struct livepatch_target *t, size_t *countp,
    const char **whatp)
{
	struct livepatch_rv *rv;
	int error;

	rv = malloc(sizeof(*rv), M_LIVEPATCH, M_WAITOK | M_ZERO);
	rv->work = work;
	rv->file = f;
	rv->target = t;
	rv->self_td = curthread;
	error = livepatch_rendezvous(rv);
	if (countp != NULL)
		*countp = rv->count;
	if (whatp != NULL)
		*whatp = rv->busy.what;
	free(rv, M_LIVEPATCH);
	return (error);
}

/*
 * The pointers to code that the records hold, once the relocations of
 * the file are applied: every replacement the start of a function of the
 * module, every hook that or NULL.  Asked again whenever the relocations
 * are applied again (a module the patch changes has come): a record
 * whose pointer takes its value from a symbol of that module is a
 * damaged one, and had the value 0 until then.  With bound, the
 * replacements must also be the ones the file was linked with.
 */
static int
livepatch_pointers_ok(struct livepatch_file *f, bool bound)
{
	const struct livepatch_md_objcheck *oc;
	const struct livepatch_md_objhook *oh;
	struct livepatch_md_set *ms;
	struct livepatch_set *s;
	linker_file_t lf;
	uintptr_t addr;
	size_t i, j;

	lf = f->lf;
	for (i = 0; i < f->nsets; i++) {
		s = &f->sets[i];
		ms = s->md;
		if ((ms->pre_patch != NULL &&
		    !livepatch_func_ok(lf, (uintptr_t)ms->pre_patch)) ||
		    (ms->post_patch != NULL &&
		    !livepatch_func_ok(lf, (uintptr_t)ms->post_patch)) ||
		    (ms->pre_unpatch != NULL &&
		    !livepatch_func_ok(lf, (uintptr_t)ms->pre_unpatch)) ||
		    (ms->post_unpatch != NULL &&
		    !livepatch_func_ok(lf, (uintptr_t)ms->post_unpatch))) {
			printf("livepatch: %s: set %s: hook is not a function "
			    "of the module\n", lf->filename, s->name);
			return (EINVAL);
		}
		for (j = 0; j < s->nfuncs; j++) {
			addr = (uintptr_t)ms->funcs[j].new_addr;
			if (!livepatch_func_ok(lf, addr) ||
			    (bound && addr != s->funcs[j].new_addr)) {
				printf("livepatch: %s: set %s: replacement of "
				    "%s is not a function of the module\n",
				    lf->filename, s->name, s->funcs[j].name);
				return (EINVAL);
			}
		}
	}
	for (i = 0; i < f->nobjhooks; i++) {
		oh = &f->objhooks[i];
		if ((oh->coming != NULL &&
		    !livepatch_func_ok(lf, (uintptr_t)oh->coming)) ||
		    (oh->going != NULL &&
		    !livepatch_func_ok(lf, (uintptr_t)oh->going))) {
			printf("livepatch: %s: set %s: hook for %s is not a "
			    "function of the module\n", lf->filename, oh->set,
			    oh->obj);
			return (EINVAL);
		}
	}
	for (i = 0; i < f->nobjchecks; i++) {
		oc = &f->objchecks[i];
		if ((oc->check != NULL &&
		    !livepatch_func_ok(lf, (uintptr_t)oc->check)) ||
		    (oc->cancel != NULL &&
		    !livepatch_func_ok(lf, (uintptr_t)oc->cancel))) {
			printf("livepatch: %s: set %s: check for %s is not a "
			    "function of the module\n", lf->filename, oc->set,
			    oc->obj);
			return (EINVAL);
		}
	}
	for (i = 0; i < f->ndata; i++) {
		if (!livepatch_kobj_table(f, &f->data[i])) {
			printf("livepatch: %s: set %s: the methods for %s have "
			    "no end\n", lf->filename, f->data[i].set->name,
			    f->data[i].md->sym);
			return (EINVAL);
		}
	}
	return (0);
}

/* The module t does not come: tell the first n sets, if they are enabled. */
static void
livepatch_uncheck(struct livepatch_file *f, struct livepatch_target *t,
    size_t n)
{

	while (n-- > 0) {
		if (f->sets[n].enabled)
			livepatch_objhooks_cancel(&f->sets[n], t,
			    f->nobjchecks);
	}
}

/*
 * A module has been linked and none of its code has run yet: bind the
 * records of every loaded patch that names it, and give the code of the
 * patch the addresses.  What an enabled set patches is redirected here,
 * so the module never runs it unpatched.  A module that is not the build
 * a patch was made for is not loaded.
 */
static int
livepatch_coming(const struct livepatch_mod *m)
{
	struct livepatch_file *f;
	struct livepatch_target *t;
	linker_file_t lf;
	const char *what;
	size_t i, n;
	int error;
	bool again, enabled;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	lf = m->lf;
	TAILQ_FOREACH(f, &livepatch_files, link) {
		t = NULL;
		for (i = 0; i < f->ntargets; i++) {
			if (f->targets[i].lf == NULL &&
			    strcmp(f->targets[i].name, lf->filename) == 0)
				t = &f->targets[i];
		}
		if (t == NULL || f->dying)
			continue;
		/*
		 * Its functions would be neither part of the switch nor
		 * outside it.
		 */
		if (livepatch_tr_concerns(f)) {
			printf("livepatch: %s is not loaded while a set of "
			    "the patch %s is being switched\n", lf->filename,
			    f->lf->filename);
			return (EBUSY);
		}
		if (!livepatch_obj_same(f->lf, t, m))
			error = EFTYPE;
		else
			error = livepatch_bind(f, t, lf);
		/*
		 * A patch that is being loaded itself is relocated later.
		 * What the relocations wrote must not have changed where
		 * the records lead; if it has, they are applied once more
		 * without the module, which leaves those places as they
		 * were.
		 */
		again = false;
		if (error == 0 && f->linked) {
			again = true;
			error = livepatch_md_relocate(f->lf);
			if (error == 0)
				error = livepatch_pointers_ok(f, true);
		}
		if (error != 0) {
			livepatch_unbind(f, t);
			if (again)
				(void)livepatch_md_relocate(f->lf);
			printf("livepatch: %s does not fit the loaded patch %s "
			    "and is not loaded; unload the patch first\n",
			    lf->filename, f->lf->filename);
			return (error);
		}
		/* The hooks look the module up by this. */
		t->lf = lf;
		enabled = false;
		for (i = 0; error == 0 && i < f->nsets; i++) {
			if (!f->sets[i].enabled)
				continue;
			enabled = true;
			error = livepatch_objhooks_check(&f->sets[i], t);
		}
		if (error != 0) {
			livepatch_uncheck(f, t, i - 1);
			livepatch_unbind(f, t);
			t->lf = NULL;
			printf("livepatch: %s: %s is not loaded\n",
			    f->lf->filename, lf->filename);
			return (error);
		}
		n = 0;
		what = NULL;
		if (enabled)
			error = livepatch_rv_simple(livepatch_rv_coming, f, t,
			    &n, &what);
		if (error != 0) {
			livepatch_uncheck(f, t, f->nsets);
			t->lf = NULL;
		}
		if (error == EFTYPE) {
			livepatch_unbind(f, t);
			printf("livepatch: %s: the static data %s of %s is not "
			    "what the patch was made for; %s is not loaded\n",
			    f->lf->filename, what, lf->filename, lf->filename);
			return (error);
		} else if (error != 0) {
			livepatch_unbind(f, t);
			printf("livepatch: %s: %s of %s has a DTrace probe "
			    "where the enabled patch redirects it; %s is "
			    "not loaded\n",
			    f->lf->filename, what, lf->filename,
			    lf->filename);
			return (EBUSY);
		}
		if (f->linked)
			livepatch_modsites(f, lf, true);
		printf("livepatch: %s: %s is loaded, %zu function(s) "
		    "redirected\n", f->lf->filename, lf->filename, n);
		for (i = 0; i < f->nsets; i++) {
			if (f->sets[i].enabled)
				livepatch_objhooks_run(&f->sets[i], t, true);
		}
	}
	return (0);
}

/*
 * A module is unloaded and none of its code runs any more: its records
 * wait for the next load.  The jumps go with its text, and the claims on
 * them now: the addresses may be another module's soon.
 */
static void
livepatch_going(linker_file_t lf)
{
	struct livepatch_file *f;
	size_t i, j;
	bool claims;

	claims = false;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->ntargets; i++) {
			if (f->targets[i].lf != lf)
				continue;
			for (j = 0; j < f->nsets; j++) {
				if (f->sets[j].enabled)
					livepatch_objhooks_run(&f->sets[j],
					    &f->targets[i], false);
			}
			livepatch_unbind(f, &f->targets[i]);
			livepatch_modsites(f, lf, false);
			f->targets[i].lf = NULL;
			claims = true;
			printf("livepatch: %s: %s is unloaded\n",
			    f->lf->filename, lf->filename);
		}
	}
	if (claims)
		(void)livepatch_rv_simple(livepatch_rv_sync, NULL, NULL, NULL,
		    NULL);
}

int
livepatch_link_finish(linker_file_t lf)
{
	struct livepatch_file *f;
	struct livepatch_mod *m;
	struct livepatch_set *s;
	struct livepatch_func *fn;
	size_t i, j;
	int error;

	error = 0;
	m = malloc(sizeof(*m), M_LIVEPATCH_MOD, M_WAITOK | M_ZERO);
	m->lf = lf;
	livepatch_obj_id(m);
	sx_xlock(&livepatch_lock);
	f = livepatch_file_find(lf);
	if (f != NULL)
		error = livepatch_pointers_ok(f, false);
	for (i = 0; f != NULL && i < f->nsets && error == 0; i++) {
		s = &f->sets[i];
		for (j = 0; j < s->nfuncs; j++) {
			fn = &s->funcs[j];
			fn->new_addr = (uintptr_t)s->md->funcs[j].new_addr;
			if (fn->old_addr == 0)
				continue;
			error = livepatch_redirect(s, fn);
			if (error != 0)
				break;
		}
	}
	if (f != NULL && error == 0) {
		livepatch_code_range(f);
		livepatch_sites_find(f);
		for (i = 0; i < f->ntargets; i++) {
			if (f->targets[i].lf != NULL)
				livepatch_modsites(f, f->targets[i].lf, true);
		}
		f->linked = true;
	}
	if (f == NULL)
		error = livepatch_coming(m);
	/* Its code is complete from here on, and its symbols can be read. */
	if (error == 0 && livepatch_mod_find(lf) == NULL) {
		TAILQ_INSERT_TAIL(&livepatch_mods, m, link);
		m = NULL;
	}
	sx_xunlock(&livepatch_lock);
	free(m, M_LIVEPATCH_MOD);
	return (error);
}

/*
 * Is v, in the range, a return address: does a call stand before it?  One
 * of the first instructions of a function may be a call, which the jump at
 * the entry has written over while the function is switched thread by
 * thread.  A thread that made it before returns behind the jump, and so
 * does one that a stub made it for (livepatch_md_stub()): the bytes that
 * the function has of its own tell.
 */
static bool
livepatch_retaddr(const struct livepatch_range *r, uintptr_t v)
{
	uintptr_t own;

	if (livepatch_md_retaddr(v, r->lo))
		return (true);
	own = (uintptr_t)r->own;
	return (v - r->lo <= r->nown &&
	    livepatch_md_retaddr(own + (v - r->lo), own));
}

/*
 * Transitions.
 *
 * Does the word at w, on a stack ending at top, place its thread in one of
 * the ranges?  Only a return address after a call in the range, or the
 * program counter of a context interrupted in it, does: stale data and
 * function pointers on a stack are not a thread inside the code, and an
 * idle kernel thread keeps them for good.  A stale return address still
 * counts here (livepatch_stale() tells some of them).  own: the word lies
 * in the frames of the transition itself, which are not in a module that
 * is left but may hold what its hooks left there.  *ret: as a return
 * address, not as the program counter of an interrupted context.
 */
static const struct livepatch_range *
livepatch_hit(const struct livepatch_rv *rv, const uintptr_t *w, uintptr_t top,
    bool own, bool *ret)
{
	const struct livepatch_range *r;
	uintptr_t v;
	size_t i;

	v = LIVEPATCH_ADDR(*w);
	for (i = 0; i < rv->nranges; i++) {
		r = &rv->ranges[i];
		if (v < r->lo || v > r->hi || (own && r->module))
			continue;
		/*
		 * Interrupted in the range.  A thread stopped at the entry of
		 * an old function runs the jump on return.
		 */
		if (v < r->hi && (v > r->lo || r->module) &&
		    livepatch_md_trappc(w, top)) {
			*ret = false;
			return (r);
		}
		/* A call at the end of the range returns to hi. */
		if (v > r->lo && livepatch_retaddr(r, v)) {
			*ret = true;
			return (r);
		}
	}
	return (NULL);
}

/*
 * Is the word at w the program counter of a context that was interrupted
 * in a copy of an instruction of one of the ranges?  DTrace's kinst runs
 * the instruction under its breakpoint in memory of its own
 * (sys/textown.h).  *v: where the context goes on.  kinst may give that
 * memory back while a stack is read with the other CPUs running; with
 * interrupts disabled here it waits until it has been read.
 */
static const struct livepatch_range *
livepatch_hit_copy(const struct livepatch_rv *rv, const uintptr_t *w,
    uintptr_t top, bool own, uintptr_t *v)
{
	const struct livepatch_range *hit, *r;
	register_t intr;
	uintptr_t end, pc, to;
	size_t i;

	if (!livepatch_md_trappc(w, top))
		return (NULL);
	hit = NULL;
	pc = *w;
	intr = intr_disable();
	end = text_copies_end(pc);
	for (i = 0; end != 0 && i < rv->nranges && hit == NULL; i++) {
		r = &rv->ranges[i];
		if (own && r->module)
			continue;
		to = livepatch_md_copy(pc, end, r->lo, r->hi);
		if (to != 0) {
			*v = to;
			hit = r;
		}
	}
	intr_restore(intr);
	return (hit);
}

/*
 * Whether len bytes at addr are code that this file knows to be there: of
 * the kernel, of a patch or of a module that is loaded.
 */
static bool
livepatch_code_ok(uintptr_t addr, size_t len)
{
	struct livepatch_file *f;
	struct livepatch_mod *m;

	if (livepatch_md_text(addr, len))
		return (true);
	TAILQ_FOREACH(f, &livepatch_files, link) {
		if (livepatch_in_file(f->lf, (const void *)addr, len))
			return (true);
	}
	TAILQ_FOREACH(m, &livepatch_mods, link) {
		if (livepatch_in_file(m->lf, (const void *)addr, len))
			return (true);
	}
	return (false);
}

/*
 * Is the word at w the program counter of a context that was interrupted
 * in an instruction of one of the ranges that the linker has put behind
 * all functions, or in the branch that leads back from there?  *v: where
 * the context goes on.  Nothing else outside a function branches into the
 * middle of it.  Not asked about a module that is left: what the linker
 * has moved out of its functions is still in the module, and the branch
 * at the entry of a patched function leads there, which a thread stopped
 * before it finds gone.
 */
static const struct livepatch_range *
livepatch_hit_moved(const struct livepatch_rv *rv, const uintptr_t *w,
    uintptr_t top, uintptr_t *v)
{
	const struct livepatch_range *r;
	uintptr_t at, to;
	size_t i;

	if (!livepatch_md_trappc(w, top))
		return (NULL);
	at = *w;
	if (!livepatch_code_ok(at, LIVEPATCH_BRANCH_LEN))
		return (NULL);
	to = livepatch_md_branch(at);
	if (to == 0) {
		at += LIVEPATCH_BRANCH_LEN;
		if (livepatch_code_ok(at, LIVEPATCH_BRANCH_LEN))
			to = livepatch_md_branch(at);
	}
	for (i = 0; to != 0 && i < rv->nranges; i++) {
		r = &rv->ranges[i];
		if (!r->module && to > r->lo && to < r->hi) {
			*v = to;
			return (r);
		}
	}
	return (NULL);
}

static bool	livepatch_on_cpu(const struct livepatch_rv *rv,
		    const struct thread *td);

/*
 * Where a call or a jump to t ends up.  A module that is a shared object
 * (arm64) reaches functions of other files through its procedure linkage
 * table; 0 when an entry of that names nothing that can be read.
 */
static uintptr_t
livepatch_through_plt(uintptr_t t)
{
	uintptr_t slot;

	if (t == 0 || !livepatch_code_ok(t, LIVEPATCH_PLT_LEN))
		return (t);
	slot = livepatch_md_plt(t);
	if (slot == 0)
		return (t);
	if ((slot & (sizeof(slot) - 1)) != 0 ||
	    !livepatch_code_ok(slot, sizeof(slot)))
		return (0);
	return (*(const uintptr_t *)slot);
}

/*
 * The function that the call before v calls, in the range, or 0.  A call
 * among the first instructions of a function is read where its own bytes
 * are kept, and its distance counts from its place in the function.
 */
static uintptr_t
livepatch_call_target(const struct livepatch_range *r, uintptr_t v)
{
	uintptr_t own, t;

	if (v - r->lo <= r->nown) {
		own = (uintptr_t)r->own;
		t = livepatch_md_call_target(own + (v - r->lo), own);
		if (t != 0)
			t += r->lo - own;
	} else
		t = livepatch_md_call_target(v, r->lo);
	return (livepatch_through_plt(t));
}

/*
 * The function of lf that holds the address a: where it starts, and its
 * size.  From the symbol table of the file, which has the static functions
 * too when the boot loader or the linker kept it; a symbol without a size,
 * as the entry code of interrupts has them, holds nothing.
 */
static bool
livepatch_file_func(linker_file_t lf, uintptr_t a, uintptr_t *start,
    size_t *size)
{
	const Elf_Sym *symtab, *es;
	uintptr_t base, at;
	long nsyms, i;
	bool based;

	nsyms = LINKER_SYMTAB_GET(lf, &symtab);
	base = 0;
	based = false;
	for (i = 0; i < nsyms; i++) {
		es = &symtab[i];
		if (ELF_ST_TYPE(es->st_info) != STT_FUNC || es->st_size == 0 ||
		    !livepatch_sym_defined(es))
			continue;
		/* Where the file's values are from: asked once. */
		if (!based && !(based = livepatch_sym_base(lf, es, &base)))
			continue;
		at = base + es->st_value;
		if (a >= at && a - at < es->st_size) {
			*start = at;
			*size = es->st_size;
			return (true);
		}
	}
	return (false);
}

/*
 * The same for the kernel and every module that is loaded, the patches
 * among them.  0 for an address of anything else.
 */
static uintptr_t
livepatch_func_of(uintptr_t a, size_t *size)
{
	struct livepatch_mod *m;
	linker_file_t lf;
	uintptr_t start;
	size_t len;

	lf = NULL;
	if (livepatch_md_text(a, 1))
		lf = linker_kernel_file;
	else {
		TAILQ_FOREACH(m, &livepatch_mods, link) {
			if (livepatch_in_file(m->lf, (const void *)a, 1)) {
				lf = m->lf;
				break;
			}
		}
	}
	if (lf == NULL || !livepatch_file_func(lf, a, &start, &len))
		return (0);
	if (size != NULL)
		*size = len;
	return (start);
}

/*
 * What is known of a function and of those it goes on in: a jump out of a
 * function, with the stack as its caller left it, makes another one of
 * them answer the call.  framed: one of them makes its frame.
 */
#define	LIVEPATCH_FRAME_STEPS	256
#define	LIVEPATCH_FRAME_PLACES	16
#define	LIVEPATCH_FRAME_FUNCS	8

struct livepatch_ways {
	uintptr_t	func[LIVEPATCH_FRAME_FUNCS];
	size_t		nfuncs;
	bool		framed;
};

/* One more function to look at; false when there are too many. */
static bool
livepatch_way_out(struct livepatch_ways *ways, uintptr_t to)
{
	size_t i;

	for (i = 0; i < ways->nfuncs; i++) {
		if (ways->func[i] == to)
			return (true);
	}
	if (i == LIVEPATCH_FRAME_FUNCS)
		return (false);
	ways->func[ways->nfuncs++] = to;
	return (true);
}

/*
 * Follow the ways through a function whose code is the n bytes at p, from
 * its start to where its frame is made or it returns.  False when a call
 * comes before that, or a jump through a pointer, or anything else that
 * cannot be told.  A compiler that makes the frame only where it is needed
 * lays a test and an early return before it, or a jump to the function
 * that does the rest: a jump that leaves the n bytes goes into *ways.  The
 * ways are followed for so many instructions and to so many places; most
 * functions make their frame first, and few of the others need more.
 */
static bool
livepatch_follow(const uint8_t *p, size_t n, struct livepatch_ways *ways)
{
	size_t at, i, k, len, nplaces, place[LIVEPATCH_FRAME_PLACES], to;
	enum livepatch_step step;
	int steps;

	steps = 0;
	place[0] = 0;
	nplaces = 1;
	for (k = 0; k < nplaces; k++) {
		at = place[k];
		do {
			if (++steps > LIVEPATCH_FRAME_STEPS)
				return (false);
			len = to = 0;
			step = livepatch_md_step(p, n, at, &len, &to);
			if (step == LIVEPATCH_STEP_DOUBT)
				return (false);
			if (step == LIVEPATCH_STEP_FRAME)
				ways->framed = true;
			at += len;
			if (step != LIVEPATCH_STEP_JUMP &&
			    step != LIVEPATCH_STEP_COND)
				continue;
			if (to >= n) {
				/* Modulo 2^64, so also for one before p. */
				if (!livepatch_way_out(ways,
				    (uintptr_t)p + to))
					return (false);
				continue;
			}
			for (i = 0; i < nplaces && place[i] != to; i++)
				;
			if (i == LIVEPATCH_FRAME_PLACES)
				return (false);
			place[i] = to;
			nplaces = MAX(nplaces, i + 1);
		} while (step == LIVEPATCH_STEP_ON ||
		    step == LIVEPATCH_STEP_COND);
	}
	return (true);
}

/*
 * Whether the n bytes at p show that a function makes its frame before it
 * calls, on every way and without another function.
 */
static bool
livepatch_framed(const uint8_t *p, size_t n)
{
	struct livepatch_ways ways;

	ways.nfuncs = 0;
	ways.framed = false;
	return (livepatch_follow(p, n, &ways) && ways.nfuncs == 0 &&
	    ways.framed);
}

/*
 * The same of the function at t: seen in its first bytes, or else in all
 * of it, as long as the symbols say it is.  Where an enabled patch has put
 * its jump, what the jump replaced must show it in its first bytes, and
 * the code it leads to is one more function to look at.
 */
static bool
livepatch_follow_func(uintptr_t t, struct livepatch_ways *ways)
{
	struct livepatch_file *f;
	struct livepatch_func *fn;
	uint8_t entry[LIVEPATCH_FRAME_MAX];
	size_t i, j, size;

	if (!livepatch_code_ok(t, sizeof(entry)))
		return (false);
	memcpy(entry, (const void *)t, sizeof(entry));
	if (livepatch_framed(entry, sizeof(entry))) {
		ways->framed = true;
		return (true);
	}
	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->nsets; i++) {
			for (j = 0; j < f->sets[i].nfuncs; j++) {
				fn = &f->sets[i].funcs[j];
				if (fn->old_addr != t || fn->len == 0 ||
				    memcmp(entry, fn->insn, fn->len) != 0)
					continue;
				memcpy(entry, fn->saved, fn->len);
				if (!livepatch_framed(entry, sizeof(entry)))
					return (false);
				ways->framed = true;
				return (livepatch_way_out(ways, fn->new_addr));
			}
		}
	}
	return (livepatch_func_of(t, &size) == t &&
	    livepatch_code_ok(t, size) &&
	    livepatch_follow((const uint8_t *)t, size, ways));
}

/*
 * Whether a call of the function at t has a frame in the chain while it is
 * under way, wherever it has called on: t makes its frame before it calls,
 * and so does every function that it jumps to before that.
 */
static bool
livepatch_entry_framed(uintptr_t t)
{
	struct livepatch_ways ways;
	size_t i;

	ways.func[0] = t;
	ways.nfuncs = 1;
	ways.framed = false;
	for (i = 0; i < ways.nfuncs; i++) {
		t = livepatch_through_plt(ways.func[i]);
		if (t == 0 || !livepatch_follow_func(t, &ways))
			return (false);
	}
	return (ways.framed);
}

/*
 * A return address into the code that is left is on a stack for one of
 * two reasons: a function there has called and has not got the answer
 * yet, or it had it long ago and nothing was written over the word since
 * (the buffer of a later function, never filled, lies over it).  The
 * second kind keeps a switch waiting for as long as its thread sleeps.
 * The frame pointers tell many of them.  v, at w on a stack [lo, hi)
 * whose innermost frame is at fp, was left over when the chain of frames
 * from fp reaches past w and w is not the place of a return address in
 * it (so the function that was called from v has no frame in the chain),
 * and one of two things shows that it would have one; or when w is below
 * fp, by the third:
 *
 * - The call before v names its function, and that function makes its
 *   frame before it calls, or the one that it goes on in by a jump does
 *   (livepatch_entry_framed()); and no context that an interrupt or a
 *   trap has saved lies between the two frames around w (what was
 *   interrupted may be the first or the last instructions of a function,
 *   which has no frame there).  Were the call not over, the frame would
 *   be in the chain.
 * - The function of the frame below w was called from inside a function
 *   that makes its frame before it calls (kern.patch.unwind=2).
 *   Then the frame above w is that function's, and w is in its own
 *   storage: no call of it is under way there.  A context saved between
 *   the two frames would have had its handler called by entry code, which
 *   is no such function; so what looks like one was left over as well.
 * - The same below the innermost frame of a thread that is switched out
 *   (kern.patch.unwind=2), where the call of the switch is the link
 *   below: it returns to swret and has no frame of its own.  When the
 *   function there made its frame before it called, fp is that frame,
 *   and the words from own, where that function's part of the
 *   stack starts, to fp are its storage, whose one call under way is
 *   the switch.  A context that an interrupt saved lies above the frames
 *   of its handler, so above fp.
 *
 * Everything else counts as before: a call through a pointer or of a
 * function without a frame (assembly: it may call on, and what it calls
 * is all the chain shows) when the code that called the frame below is
 * not known to be such a function, the innermost function of a thread
 * on a CPU, a stack without a chain.  Two things are taken on trust: that
 * a function with a frame does not end in a jump to one without that calls
 * on, and that it does not call any more once it has given its frame up.
 *
 * On arm64 a frame is a record of two words that may lie anywhere in the
 * storage of its function, so what lies between two links belongs to the
 * functions of both; the argument is the same (docs/DESIGN.md 4.13).
 */
static bool
livepatch_stale(const struct livepatch_range *r, uintptr_t w, uintptr_t v,
    uintptr_t fp, uintptr_t swret, uintptr_t own, uintptr_t lo, uintptr_t hi)
{
	uintptr_t a, below, t, up;
	bool trap;

	if (livepatch_unwind == 0 || fp < lo || fp >= hi ||
	    (fp & (sizeof(uintptr_t) - 1)) != 0)
		return (false);
	if (w < fp) {
		if (livepatch_unwind < 2 || swret == 0 || w < own)
			return (false);
		t = livepatch_func_of(swret - 1, NULL);
		return (t != 0 && livepatch_md_retaddr(swret, t) &&
		    livepatch_entry_framed(t));
	}
	if (w <= fp + sizeof(uintptr_t))
		return (false);
	for (below = fp;; below = up) {
		up = livepatch_md_frame_up(below, hi);
		if (up == 0 || w == up + sizeof(uintptr_t))
			return (false);
		if (w < up)
			break;
	}
	trap = false;
	for (a = below + sizeof(uintptr_t); a < up; a += sizeof(uintptr_t)) {
		if (livepatch_md_trappc((const uintptr_t *)a, hi)) {
			trap = true;
			break;
		}
	}
	if (!trap) {
		t = livepatch_call_target(r, v);
		if (t != 0 && livepatch_entry_framed(t))
			return (true);
	}
	/*
	 * What looks like a saved context may be left over itself, and a
	 * call through a pointer does not name its function.  The code that
	 * called the function of the lower link decides then: inside a
	 * function that made its frame first, that frame is the upper link,
	 * and the words between the two are the function's own.  The entry
	 * code of an interrupt or a trap, and assembly that calls on without
	 * a frame, are not such a function.
	 */
	if (livepatch_unwind < 2)
		return (false);
	t = livepatch_func_of(LIVEPATCH_ADDR(*(const uintptr_t *)(below +
	    sizeof(uintptr_t))) - 1, NULL);
	return (t != 0 && livepatch_entry_framed(t));
}

/*
 * The thread is in what, by the address v; or it has v, which the static
 * data what has held.
 */
static int
livepatch_busy(struct livepatch_rv *rv, const struct thread *td,
    const char *what, uintptr_t v)
{
	rv->busy.tid = td->td_tid;
	rv->busy.pid = td->td_proc->p_pid;
	strlcpy(rv->busy.comm, td->td_name, sizeof(rv->busy.comm));
	rv->busy.what = what;
	rv->busy.addr = v;
	return (EBUSY);
}

/*
 * FreeBSD 14 may take the kernel stacks of a process that sleeps out of
 * memory: there is nothing to read then where they were.  Said of a
 * thread under its lock, or with every CPU stopped.
 */
#ifdef TD_IS_SWAPPED
#define	LIVEPATCH_SWAPPED(td)	(TD_IS_SWAPPED(td) != 0)
#else
#define	LIVEPATCH_SWAPPED(td)	false
#endif

/*
 * The frames of the switch itself, on the stack of the thread that makes
 * it: from fp, where the innermost is, up to where its caller's begin.
 * All their functions keep a frame pointer, and nothing is interrupted
 * there: so the addresses that are returned to are those behind the links
 * of the chain, and any other word is a variable of ours or a register
 * that one of the functions saved.  It may hold the end of a range, which
 * looks like a return address when the function there ends in a call, or
 * what reading other stacks has left (livepatch_ahead()).
 *
 * Is w, not below the word asked about before, one of those addresses?
 * True also where the chain is lost.
 */
static bool
livepatch_own_ret(uintptr_t w, uintptr_t *fp, uintptr_t hi)
{
	while (*fp != 0 && w > *fp + sizeof(uintptr_t))
		*fp = livepatch_md_frame_up(*fp, hi);
	return (*fp == 0 || w == *fp + sizeof(uintptr_t));
}

/*
 * Is the thread outside the ranges?  0, EBUSY, or EAGAIN when its stack is
 * not there to be read; rv->busy then tells of the thread.
 */
static int
livepatch_scan(struct livepatch_rv *rv, struct thread *td, uintptr_t sp,
    uintptr_t own_below)
{
	const struct livepatch_range *r;
	const uintptr_t *regs;
	const char *what;
	uintptr_t fp, link, lo, hi, own, swret, w, v;
	size_t i, n;
	bool copies, ret;

	if (rv->nranges == 0 && rv->given == NULL)
		return (0);
	if (sp == 0 && LIVEPATCH_SWAPPED(td)) {
		(void)livepatch_busy(rv, td,
		    "a kernel stack that is swapped out", 0);
		return (EAGAIN);
	}

	/* Where a thread that is switched out goes on, if not on its stack. */
	if (sp == 0 && (v = livepatch_md_switch_pc(td)) != 0) {
		r = livepatch_hit(rv, &v, (uintptr_t)(&v + 1), false, &ret);
		if (r != NULL)
			return (livepatch_busy(rv, td, r->name, v));
	}
	if (sp == 0 && rv->given != NULL) {
		regs = livepatch_md_switch_regs(td, &n);
		for (i = 0; i < n; i++) {
			what = livepatch_data_given(rv->given, regs[i]);
			if (what != NULL)
				return (livepatch_busy(rv, td, what,
				    regs[i]));
		}
	}

	if (!rv->live)
		livepatch_stop_stacks++;
	livepatch_md_stack(td, sp, &lo, &hi);
	lo = roundup2(lo, sizeof(uintptr_t));
	/*
	 * A thread that is switched out: the frame and the return address
	 * that its switch saved.  A thread on a CPU: the frame its CPU noted
	 * when it was stopped.
	 */
	swret = own = 0;
	if (sp == 0) {
		fp = livepatch_md_frame(td);
		swret = livepatch_md_switch_ret(td, lo, hi, &own);
	} else if (livepatch_on_cpu(rv, td))
		fp = rv->cpu_fp[td->td_oncpu];
	else
		fp = 0;
	link = fp;
	copies = text_copies_any();
	for (w = lo; w + sizeof(uintptr_t) <= hi; w += sizeof(uintptr_t)) {
		if (w < own_below && !livepatch_own_ret(w, &link, hi))
			continue;
		v = LIVEPATCH_ADDR(*(const uintptr_t *)w);
		if (rv->given != NULL && w >= own_below &&
		    (what = livepatch_data_given(rv->given, v)) != NULL)
			return (livepatch_busy(rv, td, what, v));
		r = livepatch_hit(rv, (const uintptr_t *)w, hi, w < own_below,
		    &ret);
		if (r == NULL && copies) {
			ret = false;
			r = livepatch_hit_copy(rv, (const uintptr_t *)w, hi,
			    w < own_below, &v);
		}
		if (r == NULL && LIVEPATCH_BRANCH_LEN != 0) {
			ret = false;
			r = livepatch_hit_moved(rv, (const uintptr_t *)w, hi,
			    &v);
		}
		if (r == NULL)
			continue;
		if (ret && livepatch_stale(r, w, v, fp, swret, own, lo,
		    hi)) {
			livepatch_stale_seen++;
			continue;
		}
		return (livepatch_busy(rv, td, r->name, v));
	}
	return (0);
}

static struct livepatch_func *
livepatch_set_func(struct livepatch_set *s, uintptr_t old_addr)
{
	size_t i;

	for (i = 0; i < s->nfuncs; i++) {
		if (s->funcs[i].old_addr == old_addr)
			return (&s->funcs[i]);
	}
	return (NULL);
}

static void	livepatch_members_left(linker_file_t lf);

/* The function of one of the sets that are being replaced, by its old one. */
static struct livepatch_func *
livepatch_replaced_func(struct livepatch_set **replaced, size_t nreplaced,
    uintptr_t old_addr)
{
	struct livepatch_func *fn;
	size_t i;

	for (i = 0; i < nreplaced; i++) {
		fn = livepatch_set_func(replaced[i], old_addr);
		if (fn != NULL)
			return (fn);
	}
	return (NULL);
}

static bool
livepatch_text_is(const struct livepatch_func *fn, const uint8_t *bytes)
{
	return (memcmp((const void *)fn->old_addr, bytes, fn->len) == 0);
}

static bool
livepatch_on_cpu(const struct livepatch_rv *rv, const struct thread *td)
{
	int cpu;

	cpu = td->td_oncpu;
	return (cpu != NOCPU && cpu >= 0 && cpu <= (int)mp_maxid &&
	    rv->cpu_td[cpu] == td);
}

/*
 * Call fn once for every thread that can have kernel code on its stack,
 * with every other CPU stopped: the threads on a CPU with the frame that
 * they were stopped in, then the others (sp 0), which include
 * threads that never ran or are done (TDS_INACTIVE).  The requester comes
 * first: what it is in, another try finds it in again.  own, for it: its
 * own frames, below the sysctl handler's, hold pointers to the hooks it
 * ran and what they left.  EAGAIN, before any call, when a process lock is
 * owned: the list of its threads may be half updated.
 */
typedef int livepatch_td_fn(struct livepatch_rv *, struct thread *, uintptr_t,
    uintptr_t);

static int
livepatch_threads(struct livepatch_rv *rv, livepatch_td_fn *fn)
{
	struct thread *td, *owner;
	struct proc *p;
	u_int cpu;
	int error;

	FOREACH_PROC_IN_SYSTEM(p) {
		if (p->p_state == PRS_NEW)
			continue;
		owner = mtx_owner(&p->p_mtx);
		if (owner != NULL) {
			rv->busy.tid = owner->td_tid;
			rv->busy.pid = p->p_pid;
			strlcpy(rv->busy.comm, p->p_comm,
			    sizeof(rv->busy.comm));
			rv->busy.what = "the process lock";
			rv->busy.addr = 0;
			return (EAGAIN);
		}
	}
	error = fn(rv, rv->self_td, rv->cpu_fp[rv->master], rv->self_sp);
	if (error != 0)
		return (error);
	CPU_FOREACH(cpu) {
		td = rv->cpu_td[cpu];
		if (td == NULL || td == rv->self_td)
			continue;
		error = fn(rv, td, rv->cpu_fp[cpu], 0);
		if (error != 0)
			return (error);
	}
	/*
	 * A process that is being created has run no code.  One that has
	 * exited keeps its last thread, which may still be on its way out.
	 */
	FOREACH_PROC_IN_SYSTEM(p) {
		if (p->p_state == PRS_NEW)
			continue;
		FOREACH_THREAD_IN_PROC(p, td) {
			if (livepatch_on_cpu(rv, td))
				continue;
			error = fn(rv, td, 0, 0);
			if (error != 0)
				return (error);
		}
	}
	return (0);
}

/* The thread's note, if there is room for one. */
static struct livepatch_note *
livepatch_note(const struct livepatch_notes *ns, const struct thread *td)
{
	u_int i;

	i = (u_int)(td->td_tid - NO_PID);
	return (i < ns->n ? &ns->v[i] : NULL);
}

/*
 * The note of a thread that is off the CPUs, if it says where the thread
 * is: it has not run since.  mi_switch() counts td_generation up each time
 * a thread leaves a CPU.  The note may be one of a thread that is gone and
 * had this one's number.  "Outside" is not taken from that: the thread was
 * created without the flag.  "In the way" may be, until the thread runs.
 */
static const struct livepatch_note *
livepatch_noted(const struct livepatch_notes *ns, const struct thread *td)
{
	const struct livepatch_note *n;

	n = livepatch_note(ns, td);
	if (n == NULL || n->gen != td->td_generation ||
	    (n->out ? (td->td_flags & TDF_LIVEPATCH) == 0 : n->what == NULL))
		return (NULL);
	return (n);
}

/* Make room for a note of every thread there is now. */
static void
livepatch_notes_room(struct livepatch_notes *ns)
{
	struct livepatch_note *v;
	struct thread *td;
	struct proc *p;
	u_int n;

	n = 0;
	sx_slock(&allproc_lock);
	FOREACH_PROC_IN_SYSTEM(p) {
		PROC_LOCK(p);
		FOREACH_THREAD_IN_PROC(p, td)
			n = MAX(n, (u_int)(td->td_tid - NO_PID) + 1);
		PROC_UNLOCK(p);
	}
	sx_sunlock(&allproc_lock);
	if (n <= ns->n)
		return;
	v = mallocarray(n, sizeof(*v), M_LIVEPATCH, M_WAITOK | M_ZERO);
	if (ns->n != 0)
		memcpy(v, ns->v, ns->n * sizeof(*v));
	free(ns->v, M_LIVEPATCH);
	ns->v = v;
	ns->n = n;
}

/* Is the thread outside the ranges? */
static int
livepatch_check_td(struct livepatch_rv *rv, struct thread *td, uintptr_t sp,
    uintptr_t own)
{
	const struct livepatch_note *n;

	if (sp == 0 && TD_GET_STATE(td) == TDS_INACTIVE)
		return (0);
	/* It was, and sleeps on since then (livepatch_ahead()). */
	if (sp == 0 && !rv->live &&
	    (n = livepatch_noted(&rv->ahead, td)) != NULL && n->out)
		return (0);
	return (livepatch_scan(rv, td, sp, own));
}

/*
 * A walk over the threads with nothing stopped.  A thread that is off the
 * CPUs stays where it is while its lock is held, and what it saved when it
 * left the CPU is complete.  fn gets each with its lock held, and says
 * whether it has given it back (LIVEPATCH_LIVE_UNLOCKED), or that it needs
 * the stack of a thread that has none in memory (LIVEPATCH_LIVE_SWAPPED):
 * the stacks of the process are brought back then, stay while its lock is
 * held, and fn is called for its threads once more.  Where that cannot be
 * done now the process is counted in rv->unread.
 *
 * A stack must not be asked for again while its thread has not run
 * (struct livepatch_note): it would go in and out of memory all the time.
 * And FreeBSD 14 brings no other process back for ten seconds after one
 * has been brought back by someone else than its swapper, so scans that do
 * it every second would keep all others out.
 */
enum livepatch_live {
	LIVEPATCH_LIVE_DONE,
	LIVEPATCH_LIVE_UNLOCKED,
	LIVEPATCH_LIVE_SWAPPED,
};

typedef enum livepatch_live livepatch_live_fn(struct livepatch_rv *,
    struct thread *);

/* The threads of one process; false when a stack is needed that is out. */
static bool
livepatch_live_proc(struct livepatch_rv *rv, struct proc *p,
    livepatch_live_fn *fn)
{
	enum livepatch_live got;
	struct thread *td;
	u_int left;

	PROC_LOCK_ASSERT(p, MA_OWNED);
	left = rv->left != NULL ? *rv->left : 0;
	FOREACH_THREAD_IN_PROC(p, td) {
		thread_lock(td);
		got = fn(rv, td);
		if (got != LIVEPATCH_LIVE_UNLOCKED)
			thread_unlock(td);
		if (got == LIVEPATCH_LIVE_SWAPPED) {
			/* They are all looked at once more. */
			if (rv->left != NULL)
				*rv->left = left;
			return (false);
		}
	}
	return (true);
}

/*
 * Bring the kernel stacks of the process back.  Its lock, and the one of
 * the list of processes, are held; the latter is given up meanwhile, since
 * faultin() takes it.  The process does not go away: it is held, and its
 * threads cannot run.
 */
static bool
livepatch_live_swapin(struct livepatch_rv *rv, struct proc *p,
    livepatch_live_fn *fn)
{
#ifdef TD_IS_SWAPPED
	bool seen;

	if (p->p_state != PRS_NORMAL || (p->p_flag & (P_WEXIT | P_INMEM |
	    P_SWAPPINGOUT | P_SWAPPINGIN)) != 0)
		return (false);
	_PHOLD_LITE(p);
	sx_sunlock(&allproc_lock);
	faultin(p);
	seen = livepatch_live_proc(rv, p, fn);
	PROC_UNLOCK(p);
	sx_slock(&allproc_lock);
	PROC_LOCK(p);
	_PRELE(p);
	return (seen);
#else
	return (false);
#endif
}

static void
livepatch_live(struct livepatch_rv *rv, livepatch_live_fn *fn)
{
	struct proc *p;

	rv->live = true;
	rv->unread = 0;
	sx_slock(&allproc_lock);
	FOREACH_PROC_IN_SYSTEM(p) {
		PROC_LOCK(p);
		/* One that is being created has run no code. */
		if (p->p_state != PRS_NEW &&
		    !livepatch_live_proc(rv, p, fn) &&
		    !livepatch_live_swapin(rv, p, fn))
			rv->unread++;
		PROC_UNLOCK(p);
	}
	sx_sunlock(&allproc_lock);
	rv->live = false;
}

/*
 * Reading ahead.  A switch with all threads at once has to see every
 * thread outside the code at one moment, with the CPUs stopped.  Most
 * threads sleep, and have done so for long: their stacks are read before
 * the stop, and in the stop only those of the threads that have run since
 * (and of those on the CPUs).
 *
 * A thread that was outside the ranges gets TDF_LIVEPATCH, which is free
 * while no switch thread by thread is under way, and a note.  Both must be
 * there in the stop (livepatch_noted()).
 *
 * It is done again before every attempt, for what has changed.  A thread
 * that was in the way at the last one and has not run since is still
 * there, so the attempt would fail: the CPUs need not stop for it.
 *
 * A patch can also be unloaded while another one is switched thread by
 * thread, which needs the flag (livepatch_left()).  All stacks are read in
 * the stop then, but brought into memory before.
 */
static enum livepatch_live
livepatch_ahead_swapin(struct livepatch_rv *rv __unused, struct thread *td)
{
	return (LIVEPATCH_SWAPPED(td) ? LIVEPATCH_LIVE_SWAPPED :
	    LIVEPATCH_LIVE_DONE);
}

static enum livepatch_live
livepatch_ahead_td(struct livepatch_rv *rv, struct thread *td)
{
	const struct livepatch_note *old;
	struct livepatch_note *n;

	old = livepatch_noted(&rv->ahead, td);
	if (old != NULL && !TD_IS_RUNNING(td)) {
		if (!old->out) {
			(void)livepatch_busy(rv, td, old->what, old->addr);
			rv->ahead_stuck = true;
		}
		return (LIVEPATCH_LIVE_DONE);
	}
	td->td_flags &= ~TDF_LIVEPATCH;
	n = livepatch_note(&rv->ahead, td);
	if (n == NULL || TD_IS_RUNNING(td))
		return (LIVEPATCH_LIVE_DONE);
	if (LIVEPATCH_SWAPPED(td))
		return (LIVEPATCH_LIVE_SWAPPED);
	n->gen = td->td_generation;
	n->out = livepatch_check_td(rv, td, 0, 0) == 0;
	if (n->out)
		td->td_flags |= TDF_LIVEPATCH;
	else {
		n->what = rv->busy.what;
		n->addr = rv->busy.addr;
	}
	return (LIVEPATCH_LIVE_DONE);
}

/* EBUSY when the attempt that follows cannot but fail. */
static int
livepatch_ahead(struct livepatch_rv *rv)
{

	/* The work reads no stack. */
	if (rv->nranges == 0 && rv->given == NULL)
		return (0);
	if (rv->nomark) {
		livepatch_live(rv, livepatch_ahead_swapin);
		return (0);
	}
	livepatch_notes_room(&rv->ahead);
	rv->ahead_stuck = false;
	livepatch_live(rv, livepatch_ahead_td);
	return (rv->ahead_stuck ? EBUSY : 0);
}

/*
 * Runs on one CPU while every other CPU spins in livepatch_rv_action()
 * with interrupts disabled.
 */
static int
livepatch_rv_master(struct livepatch_rv *rv)
{
	struct livepatch_set *s;
	struct livepatch_func *fn, *o;
	const char *why;
	size_t i, j;
	int error;
	bool ok;

	error = livepatch_threads(rv, livepatch_check_td);
	if (error != 0)
		return (error);

	/*
	 * Nobody is inside: check the text and the data, then write them,
	 * the data first: it is changed as a whole or not at all, and the
	 * text has been found good by then.  A function that
	 * a replaced set redirects must hold that set's jump, any other
	 * function of the new set its own code.
	 */
	s = rv->set;
	for (i = 0; i < s->nfuncs; i++) {
		fn = &s->funcs[i];
		if (fn->old_addr == 0)
			continue;
		if (!rv->enable)
			ok = livepatch_text_is(fn, fn->insn);
		else if ((o = livepatch_replaced_func(rv->replaced,
		    rv->nreplaced, fn->old_addr)) != NULL)
			ok = livepatch_text_is(o, o->insn) &&
			    (fn->len <= o->len ||
			    (livepatch_md_check(fn->old_addr, fn->old_size,
			    fn->len, &why) == 0 &&
			    !livepatch_tracepoint_on(fn, o->len, fn->len)));
		else
			ok = livepatch_md_check(fn->old_addr, fn->old_size,
			    fn->len, &why) == 0 &&
			    !livepatch_tracepoint_on(fn, 0, fn->len);
		if (!ok) {
			rv->busy.what = fn->name;
			return (EIO);
		}
	}
	for (j = 0; j < rv->nreplaced; j++) {
		for (i = 0; i < rv->replaced[j]->nfuncs; i++) {
			fn = &rv->replaced[j]->funcs[i];
			if (fn->old_addr != 0 &&
			    !livepatch_text_is(fn, fn->insn)) {
				rv->busy.what = fn->name;
				return (EIO);
			}
		}
	}
	error = livepatch_rv_data(rv);
	if (error != 0)
		return (error);

	for (i = 0; i < s->nfuncs; i++) {
		fn = &s->funcs[i];
		if (fn->old_addr == 0)
			continue;
		if (!rv->enable) {
			livepatch_md_write(fn->old_addr, fn->saved, fn->len);
			continue;
		}
		/*
		 * The original bytes: the replaced set has them.  They go back
		 * first when the two redirections are not of one length.
		 */
		o = livepatch_replaced_func(rv->replaced, rv->nreplaced,
		    fn->old_addr);
		if (o != NULL && o->len != fn->len) {
			livepatch_md_write(o->old_addr, o->saved, o->len);
			o = NULL;
		}
		memcpy(fn->saved, o != NULL ? (void *)o->saved :
		    (void *)fn->old_addr, fn->len);
		livepatch_md_write(fn->old_addr, fn->insn, fn->len);
	}
	/* What only a replaced set patched gets its own code back. */
	for (j = 0; j < rv->nreplaced; j++) {
		for (i = 0; i < rv->replaced[j]->nfuncs; i++) {
			fn = &rv->replaced[j]->funcs[i];
			if (fn->old_addr != 0 &&
			    livepatch_set_func(s, fn->old_addr) == NULL)
				livepatch_md_write(fn->old_addr, fn->saved,
				    fn->len);
		}
	}
	return (0);
}

/*
 * With every CPU stopped: tell the other writers of kernel text (DTrace's
 * fbt and kinst, sys/textown.h) what to keep out of from now on.  That is
 * every entry that holds a jump of ours: to the replacement of a function
 * record, or to a stub of the switch that is under way.  Worked out from
 * the text itself each time the CPUs are stopped, whatever they were
 * stopped for and however that went.
 */
static size_t	livepatch_tr_claims(const struct livepatch_rv *rv,
		    struct text_claim *c, size_t n);

/*
 * Room for them: each function record may hold one entry, and a switch as
 * many.
 */
static void
livepatch_claims_alloc(struct livepatch_rv *rv)
{
	struct livepatch_file *f;
	size_t i;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	rv->claims_max = 0;
	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->nsets; i++)
			rv->claims_max += 2 * f->sets[i].nfuncs;
	}
	/* And one more for text_claims_set(). */
	rv->claims = mallocarray(rv->claims_max + 1, sizeof(*rv->claims),
	    M_LIVEPATCH, M_WAITOK);
}

/*
 * The claims as the text has them now, at rv->claims, and how many; then
 * in force, and the old ones in rv->claims_old.  Without a claim nothing
 * is kept (and nothing stays allocated).
 */
static size_t
livepatch_claims_set(struct livepatch_rv *rv)
{
	struct livepatch_file *f;
	struct livepatch_func *fn;
	struct text_claim *c;
	size_t i, j, n;

	c = rv->claims;
	n = 0;
	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->nsets; i++) {
			for (j = 0; j < f->sets[i].nfuncs; j++) {
				fn = &f->sets[i].funcs[j];
				if (fn->old_addr == 0 || fn->len == 0 ||
				    n == rv->claims_max ||
				    !livepatch_text_is(fn, fn->insn))
					continue;
				c[n].lo = fn->old_addr;
				c[n].hi = fn->old_addr + fn->len;
				n++;
			}
		}
	}
	n = livepatch_tr_claims(rv, c, n);
	rv->claims_old = text_claims_set(n != 0 ? c : NULL, n);
	rv->claims_kept = n != 0;
	return (n);
}

static void
livepatch_claims(struct livepatch_rv *rv)
{
	size_t n;

	n = livepatch_claims_set(rv);
	/*
	 * What the others were kept from writing where there is no claim
	 * any more: the entry of a function is its own code again, and a
	 * probe that was enabled meanwhile belongs there now.
	 */
	text_deferred_run(livepatch_md_write);
	livepatch_sites(rv->claims, n);
}

static void
livepatch_rv_action(void *arg)
{
	struct livepatch_rv *rv;
	u_int cpu;

	rv = arg;
	cpu = curcpu;
	rv->cpu_td[cpu] = curthread;
	/*
	 * The scan of this stack begins at the frame of this function, whose
	 * return address is the first that is under way.  The words below
	 * are variables of this function: one it has not set yet holds what
	 * an interrupt after the last stop may have saved there, a register
	 * with a return address that the last scan had found, for one.
	 */
	rv->cpu_fp[cpu] = (uintptr_t)__builtin_frame_address(0);
	if (cpu != rv->master) {
		atomic_add_rel_int(&rv->arrived, 1);
		while (atomic_load_acq_int(&rv->done) == 0)
			cpu_spinwait();
		livepatch_md_sync();
		livepatch_md_nmi_resend();
		return;
	}
	while (atomic_load_acq_int(&rv->arrived) < rv->ncpus - 1)
		cpu_spinwait();
	/*
	 * No handler of an NMI or of a machine check runs while stacks are
	 * read and text is written.
	 */
	rv->time = sbinuptime();
	livepatch_md_nmi_hold();
	rv->error = rv->work(rv);
	livepatch_claims(rv);
	livepatch_md_sync();
	livepatch_md_nmi_release();
	rv->time = sbinuptime() - rv->time;
	atomic_store_rel_int(&rv->done, 1);
	livepatch_md_nmi_resend();
}

/*
 * The machine checks that were put off during a stop: their handler runs
 * on the CPU of each, in this thread.  (Not in the stop: the handler may
 * make a thread runnable, which the action of a rendezvous must not.)
 */
static void
livepatch_mc_again(void)
{
	struct thread *td;
	u_int cpu, home;
	bool any, bound;

	if (!smp_started) {
		livepatch_md_mc_again();
		return;
	}
	any = false;
	CPU_FOREACH(cpu)
		any = any || livepatch_md_mc_late(cpu);
	if (!any)
		return;
	td = curthread;
	thread_lock(td);
	bound = sched_is_bound(td);
	home = td->td_oncpu;
	thread_unlock(td);
	CPU_FOREACH(cpu) {
		if (!livepatch_md_mc_late(cpu))
			continue;
		thread_lock(td);
		sched_bind(td, cpu);
		thread_unlock(td);
		livepatch_md_mc_again();
	}
	thread_lock(td);
	if (bound)
		sched_bind(td, home);
	else
		sched_unbind(td);
	thread_unlock(td);
}

/* Stop every CPU and run rv->work on this one. */
static int
livepatch_rendezvous(struct livepatch_rv *rv)
{
	livepatch_claims_alloc(rv);
	sx_slock(&allproc_lock);
	sched_pin();
	rv->master = curcpu;
	rv->ncpus = smp_started ? mp_ncpus : 1;
	rv->arrived = 0;
	rv->done = 0;
	rv->error = 0;
	memset(rv->cpu_td, 0, sizeof(rv->cpu_td));
	livepatch_stops++;
	smp_rendezvous(NULL, livepatch_rv_action, NULL, rv);
	sched_unpin();
	sx_sunlock(&allproc_lock);
	livepatch_stop_time += sbttous(rv->time);
	livepatch_mc_again();
	/* Nobody reads the old claims any more: that takes interrupts off. */
	free(__DECONST(void *, rv->claims_old), M_LIVEPATCH);
	if (!rv->claims_kept)
		free(rv->claims, M_LIVEPATCH);
	return (rv->error);
}

/*
 * The same, again while a thread is in the way, as often as the tunable,
 * and each time after the stacks have been read ahead.  A process lock
 * that the last try found held says less than a thread that an earlier one
 * found in the code: that one is reported.  Where the requester itself is
 * in the way there is nothing to wait for.
 */
static int
livepatch_rendezvous_tries(struct livepatch_rv *rv)
{
	int error, try, tries;
	bool seen;

	seen = false;
	tries = MAX(livepatch_tries, 1);
	for (try = 1;; try++) {
		error = livepatch_ahead(rv);
		if (error == 0 && livepatch_ahead_wait > 0)
			pause_sbt("lpahead", SBT_1MS * livepatch_ahead_wait,
			    0, 0);
		if (error == 0)
			error = livepatch_rendezvous(rv);
		if (error == EBUSY) {
			/*
			 * Not kept on this stack: the scan of the next try
			 * reads it, and looks for this very address.
			 */
			rv->seen = rv->busy;
			seen = true;
		}
		if ((error != EBUSY && error != EAGAIN) || try >= tries ||
		    (error == EBUSY && rv->busy.tid == curthread->td_tid))
			break;
		pause("lpatch", MAX(hz / 10, 1));
	}
	if (error == EAGAIN && seen) {
		rv->busy = rv->seen;
		error = EBUSY;
	}
	free(rv->ahead.v, M_LIVEPATCH);
	memset(&rv->ahead, 0, sizeof(rv->ahead));
	return (error);
}

/* Say why a switch of the set did not happen; the error for the caller. */
static int
livepatch_report(const struct livepatch_set *s, const struct livepatch_rv *rv,
    int error)
{
	if (error == EBUSY && rv->busy.tid == curthread->td_tid)
		/* One that could not is told of before this. */
		printf("livepatch: %s: the thread that asks for this is in %s "
		    "itself (%#jx); %s gets past that\n", s->name,
		    rv->busy.what, (uintmax_t)rv->busy.addr,
		    s->perthread == 0 ? "a patch built with --per-thread" :
		    "only a switch thread by thread");
	else if (error == EBUSY)
		printf("livepatch: %s: thread %d (pid %d, %s) is in %s "
		    "(%#jx); try again later\n", s->name, rv->busy.tid,
		    rv->busy.pid, rv->busy.comm, rv->busy.what,
		    (uintmax_t)rv->busy.addr);
	else if (error == EAGAIN) {
		printf("livepatch: %s: process %d (%s) kept %s\n", s->name,
		    rv->busy.pid, rv->busy.comm, rv->busy.what);
		error = EBUSY;
	} else if (error == EIO)
		printf("livepatch: %s: the text of %s is not as expected "
		    "(DTrace probe?)\n", s->name, rv->busy.what);
	else if (error == EFTYPE)
		printf("livepatch: %s: the static data %s no longer holds "
		    "what it was built with (a sysctl, another patch?)\n",
		    s->name, rv->busy.what);
	return (error);
}

/*
 * The enabled sets that enabling s would replace; NULL when there are
 * none.
 */
static struct livepatch_set **
livepatch_replaced(struct livepatch_set *s, size_t *np)
{
	struct livepatch_file *f;
	struct livepatch_set **v;
	size_t i, n;

	n = 0;
	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->nsets; i++)
			n += (f->sets[i].enabled &&
			    livepatch_replaces(s, &f->sets[i]));
	}
	*np = n;
	if (n == 0)
		return (NULL);
	v = mallocarray(n, sizeof(*v), M_LIVEPATCH, M_WAITOK);
	n = 0;
	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->nsets; i++) {
			if (f->sets[i].enabled &&
			    livepatch_replaces(s, &f->sets[i]))
				v[n++] = &f->sets[i];
		}
	}
	return (v);
}

static void
livepatch_range_add(struct livepatch_range *ranges, size_t *n, uintptr_t lo,
    uintptr_t hi, const char *name, bool module)
{
	struct livepatch_range *r;
	size_t i;

	for (i = 0; i < *n; i++) {
		if (ranges[i].module == module && ranges[i].lo == lo)
			return;
	}
	r = &ranges[(*n)++];
	r->lo = lo;
	r->hi = hi;
	r->name = name;
	r->module = module;
}

/* A thread on its way to a patch or to a stub, whichever of them it is. */
static void
livepatch_range_veneers(struct livepatch_range *ranges, size_t *n)
{
	uintptr_t lo, hi;

	livepatch_md_veneers(&lo, &hi);
	if (lo < hi)
		livepatch_range_add(ranges, n, lo, hi, "the way to a patch",
		    true);
}

/*
 * The code of a module that a transition leaves, once per module, and its
 * room for stubs: a thread stopped in a stub is on its way into that code
 * or out of it.
 */
static void
livepatch_range_stubs(struct livepatch_range *ranges, size_t *n,
    const struct livepatch_file *f)
{
	if (f->nstubs == 0)
		return;
	livepatch_range_add(ranges, n, f->stubs, f->stubs +
	    f->nstubs * LIVEPATCH_STUB_ROOM, f->lf->filename, true);
	livepatch_range_veneers(ranges, n);
}

static void
livepatch_range_module(struct livepatch_range *ranges, size_t *n,
    const struct livepatch_file *f)
{

	livepatch_range_add(ranges, n, f->code_lo, f->code_hi,
	    f->lf->filename, true);
	livepatch_range_stubs(ranges, n, f);
	livepatch_range_veneers(ranges, n);
}

/* The most ranges livepatch_range_module() adds for n modules. */
#define	LIVEPATCH_RANGES(n)	(2 * (n) + 1)

/* The code of a function of its own that a transition leaves. */
static void
livepatch_range_func(struct livepatch_range *ranges, size_t *n,
    uintptr_t addr, size_t size, const char *name)
{
	livepatch_range_add(ranges, n, addr + livepatch_md_head(addr),
	    addr + size, name, false);
}

/* And the part of it that is elsewhere. */
static void
livepatch_range_cold(struct livepatch_range *ranges, size_t *n,
    const struct livepatch_func *fn)
{
	if (fn->cold != 0)
		livepatch_range_add(ranges, n, fn->cold,
		    fn->cold + fn->cold_size, fn->cold_name, false);
}

/*
 * The same for a function whose entry leads to a stub meanwhile: what it
 * starts with, own, is not at its entry then.
 */
static void
livepatch_range_own(struct livepatch_range *ranges, size_t *n,
    uintptr_t addr, size_t size, const char *name, const uint8_t *own,
    size_t nown)
{
	size_t head, k;

	k = *n;
	livepatch_range_func(ranges, n, addr, size, name);
	head = livepatch_md_head(addr);
	if (*n == k || head >= nown)
		return;
	ranges[k].own = own + head;
	ranges[k].nown = nown - head;
}

/*
 * The redirections of a set that a transition leaves, where they are more
 * than one instruction: a thread stopped behind the first of them would go
 * on in the middle of what is written there.
 */
static void
livepatch_range_jumps(struct livepatch_range *ranges, size_t *n,
    const struct livepatch_set *s)
{
	const struct livepatch_func *fn;
	size_t i;

	for (i = 0; i < s->nfuncs; i++) {
		fn = &s->funcs[i];
		if (fn->old_addr != 0 && livepatch_md_long(fn->old_addr,
		    fn->len))
			livepatch_range_func(ranges, n, fn->old_addr, fn->len,
			    fn->name);
	}
}

/* Does s change the methods of a class that is there? */
static bool
livepatch_has_classes(const struct livepatch_set *s)
{
	const struct livepatch_data *d;
	size_t i;

	for (i = 0; i < s->file->ndata; i++) {
		d = &s->file->data[i];
		if (d->set == s && d->addr != 0 &&
		    (d->md->flags & LIVEPATCH_DATA_KOBJ) != 0)
			return (true);
	}
	return (false);
}

/* The work of livepatch_kobj_settle(). */
static int
livepatch_rv_settle(struct livepatch_rv *rv)
{
	const struct livepatch_set *s;
	size_t i, j;
	int error;

	error = livepatch_threads(rv, livepatch_check_td);
	for (i = 0; error == 0 && i <= rv->nreplaced; i++) {
		s = i < rv->nreplaced ? rv->replaced[i] : rv->set;
		for (j = 0; j < s->file->ndata; j++) {
			if (s->file->data[j].set == s)
				livepatch_kobj_forget(&s->file->data[j]);
		}
	}
	return (error);
}

/*
 * The methods of some classes have changed.  A thread that was looking for
 * one just then notes in its class what it has found when it goes on: an
 * entry of the table before.  So the classes forget once more, when no
 * thread is looking; none sleeps there.
 */
static void
livepatch_kobj_settle(struct livepatch_set *s,
    struct livepatch_set **replaced, size_t nreplaced, bool nomark)
{
	struct livepatch_range range;
	struct livepatch_rv *rv;
	uintptr_t addr;
	size_t i, size;
	int error;
	bool any;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	any = livepatch_has_classes(s);
	for (i = 0; i < nreplaced; i++)
		any = any || livepatch_has_classes(replaced[i]);
	if (!any)
		return;
	rv = malloc(sizeof(*rv), M_LIVEPATCH, M_WAITOK | M_ZERO);
	rv->work = livepatch_rv_settle;
	rv->set = s;
	rv->replaced = replaced;
	rv->nreplaced = nreplaced;
	rv->nomark = nomark;
	rv->self_td = curthread;
	rv->self_sp = (uintptr_t)__builtin_frame_address(0);
	memset(&range, 0, sizeof(range));
	rv->ranges = &range;
	error = livepatch_sym(linker_kernel_file, "kobj_lookup_method", 0,
	    false, STT_FUNC, &addr, &size);
	if (error == 0) {
		livepatch_range_add(&range, &rv->nranges, addr, addr + size,
		    "kobj_lookup_method", false);
		error = livepatch_rendezvous_tries(rv);
	}
	if (error != 0)
		printf("livepatch: %s: a class may go on with a method it had "
		    "before (error %d)\n", s->name, error);
	free(rv, M_LIVEPATCH);
}

/*
 * Enable or disable s with all threads at once.  With replace, enabling
 * also disables the enabled sets that s replaces, in the same stop of the
 * CPUs.
 */
static int
livepatch_transition(struct livepatch_set *s, bool enable, bool replace,
    uintptr_t self_sp)
{
	struct livepatch_rv *rv;
	size_t i, n;
	int error;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	rv = malloc(sizeof(*rv), M_LIVEPATCH, M_WAITOK | M_ZERO);
	rv->work = livepatch_rv_master;
	rv->set = s;
	rv->enable = enable;
	rv->self_sp = self_sp;
	rv->self_td = curthread;
	if (enable && replace)
		rv->replaced = livepatch_replaced(s, &rv->nreplaced);
	n = 2 * s->nfuncs + LIVEPATCH_RANGES(rv->nreplaced + 1);
	for (i = 0; i < rv->nreplaced; i++)
		n += rv->replaced[i]->nfuncs;
	rv->ranges = mallocarray(n, sizeof(*rv->ranges), M_LIVEPATCH,
	    M_WAITOK | M_ZERO);
	if (enable) {
		for (i = 0; i < s->nfuncs; i++) {
			if (s->funcs[i].old_addr == 0)
				continue;
			livepatch_range_func(rv->ranges, &rv->nranges,
			    s->funcs[i].old_addr, s->funcs[i].old_size,
			    s->funcs[i].name);
			livepatch_range_cold(rv->ranges, &rv->nranges,
			    &s->funcs[i]);
		}
		for (i = 0; i < rv->nreplaced; i++) {
			livepatch_range_module(rv->ranges, &rv->nranges,
			    rv->replaced[i]->file);
			livepatch_range_jumps(rv->ranges, &rv->nranges,
			    rv->replaced[i]);
		}
	} else {
		livepatch_range_module(rv->ranges, &rv->nranges, s->file);
		livepatch_range_jumps(rv->ranges, &rv->nranges, s);
	}

	error = livepatch_report(s, rv, livepatch_rendezvous_tries(rv));
	for (i = 0; error == 0 && i < rv->nreplaced; i++) {
		rv->replaced[i]->enabled = false;
		printf("livepatch: %s: replaced by %s\n",
		    rv->replaced[i]->name, s->name);
		livepatch_data_told(rv->replaced[i]);
		livepatch_members_left(rv->replaced[i]->file->lf);
	}
	if (error == 0 && !enable)
		livepatch_data_told(s);
	if (error == 0)
		livepatch_kobj_settle(s, rv->replaced, rv->nreplaced, false);
	free(rv->replaced, M_LIVEPATCH);
	free(rv->ranges, M_LIVEPATCH);
	free(rv, M_LIVEPATCH);
	return (error);
}

/*
 * The data of s, in a stop of its own, for a switch thread by thread: new
 * once every thread runs the new code, old before the first one goes back
 * to the old, so that the old code never meets the new values.  With dry,
 * only see whether enabling it is possible.
 */
static int
livepatch_data_switch(struct livepatch_set *s, bool enable, bool dry,
    struct livepatch_set **replaced, size_t nreplaced)
{
	struct livepatch_rv *rv;
	size_t i;
	int error;
	bool any;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	any = livepatch_has_data(s);
	for (i = 0; i < nreplaced; i++)
		any = any || livepatch_has_data(replaced[i]);
	if (!any)
		return (0);
	rv = malloc(sizeof(*rv), M_LIVEPATCH, M_WAITOK | M_ZERO);
	rv->work = livepatch_rv_data;
	rv->set = s;
	rv->enable = enable;
	rv->dry = dry;
	rv->replaced = replaced;
	rv->nreplaced = nreplaced;
	rv->self_td = curthread;
	error = livepatch_report(s, rv, livepatch_rendezvous(rv));
	free(rv, M_LIVEPATCH);
	if (error == 0 && !dry) {
		for (i = 0; i < nreplaced; i++)
			livepatch_data_told(replaced[i]);
		if (!enable)
			livepatch_data_told(s);
		livepatch_kobj_settle(s, replaced, nreplaced, true);
	}
	return (error);
}

/*
 * Switching a set thread by thread (LIVEPATCH_SET_PERTHREAD).
 *
 * A switch with all threads at once needs a moment at which no thread is
 * inside the code it changes.  For a function in which some thread always
 * sleeps there is none.  Here every thread makes the switch on its own, at
 * a moment when it is outside that code itself.
 *
 * A site is the entry of a function whose code the switch changes: what
 * runs there before (the function's own code, or the replacement of a set
 * that is replaced or disabled) and after.  With every CPU stopped, the
 * entry of each site is made a jump to a stub, and every thread is marked
 * (TDF_LIVEPATCH).  The stub sends a marked thread to the old code and any
 * other to the new.  A thread loses the mark when a scan of its stack
 * finds it outside the old code and outside the stubs; from then on it
 * runs the new code of every site, and none of the old.  New threads are
 * not marked.  Scans are repeated (kern.patch.transition_period) until no
 * thread is marked; then, with every CPU stopped, the entries get what
 * they have after the switch.  A first scan that finds nobody does so at
 * once.
 *
 * Until then the switch can be turned round: threads then get the mark
 * back when they are outside the new code, and when all have it the
 * entries get back what they had.  New threads start without it, in the
 * new code, and are moved like the others.
 *
 * A thread may still be inside a stub then, on its way to the code the
 * switch ended on, so the stubs are not free yet.  None enters one any
 * more: the scans go on, in the same way and with the same bit, until
 * every thread has been seen outside them.  That completes the switch.
 *
 * The CPUs are stopped only for what cannot be done otherwise.  A scan
 * reads the stacks of the threads that are off the CPUs one by one, each
 * under its thread lock, with nothing stopped; the CPUs stop for the few
 * threads that were on them, and only when the others are out of the way.
 * While some thread stays in the old code, nothing stops at all.  The
 * start stops the CPUs to write the stubs and the entries; it has to read
 * the stacks only for the entries where the jump replaces more than one
 * instruction, since only there can a thread be stopped inside what is
 * replaced.  A kernel built with -fpatchable-function-entry=5 has no such
 * entry: each function starts with one nop that makes room for the jump.
 *
 * Only one such switch is under way at a time, and no other set is
 * switched meanwhile.  The modules it concerns stay: the patches, and the
 * modules they change, which cannot be loaded either.  The hooks that
 * follow a switch run when it is complete, in the thread that scans.
 */
#define	LIVEPATCH_TR_SHOWN	4	/* threads in the way that are named */

struct livepatch_site {
	const char		*name;
	uintptr_t		addr;		/* the function's entry */
	size_t			size;
	struct livepatch_func	*from;		/* NULL: its own code */
	struct livepatch_func	*to;		/* NULL: its own code */
	uintptr_t		stub;
	size_t			len;		/* bytes replaced */
	bool			single;		/* by one instruction */
	size_t			nown;
	uint8_t			own[LIVEPATCH_TEXT_MAX]; /* its first bytes */
	uint8_t			jmp[LIVEPATCH_TEXT_MAX]; /* to the stub */
	uint8_t			code[LIVEPATCH_STUB_SIZE];
};

struct livepatch_tr {
	struct livepatch_set	*set;
	bool			enable;		/* what was asked for */
	bool			back;		/* turned round */
	bool			started;	/* the entries lead to stubs */
	bool			poking;		/* are made to, the CPUs
						   running (livepatch_tr_poke()) */
	bool			final;		/* and no longer: only the
						   stubs are left to leave */
	struct livepatch_set	**replaced;
	size_t			nreplaced;
	struct livepatch_site	*sites;
	size_t			nsites;
	struct livepatch_range	*old;		/* the code before the switch */
	size_t			nold;
	struct livepatch_range	*new;		/* the code after it */
	size_t			nnew;
	struct livepatch_range	*gate;		/* stubs, then entries */
	size_t			ngate;
	size_t			nstubs;
	u_int			scans;
	u_int			left;		/* threads found in the way */
	u_int			unseen;		/* and on a CPU, not looked at */
	u_int			crossed;	/* gone by themselves since */
	bool			wake;		/* the next scan wakes sleepers */
	bool			hurry;		/* and does not wait for its time */
	struct livepatch_notes	notes;		/* of those with a stack that
						   was out of memory */
	struct livepatch_busy	busy[LIVEPATCH_TR_SHOWN];
};

/* The switch under way, if any; livepatch_lock. */
static struct livepatch_tr *livepatch_tr;
static u_int livepatch_tr_gen;
/* While livepatch_tr_poke() marks the threads (sys/livepatch.h). */
u_int livepatch_marking;

static void
livepatch_tr_free(struct livepatch_tr *tr)
{
	free(tr->replaced, M_LIVEPATCH);
	free(tr->sites, M_LIVEPATCH);
	free(tr->old, M_LIVEPATCH);
	free(tr->new, M_LIVEPATCH);
	free(tr->gate, M_LIVEPATCH);
	free(tr->notes.v, M_LIVEPATCH);
	free(tr, M_LIVEPATCH);
}

/*
 * The entries that lead to the stubs of the switch that is under way,
 * for livepatch_claims(): n claims at c, and how many there are then.
 */
static size_t
livepatch_tr_claims(const struct livepatch_rv *rv, struct text_claim *c,
    size_t n)
{
	const struct livepatch_tr *tr;
	size_t i;

	tr = rv->tr != NULL ? rv->tr : livepatch_tr;
	if (tr == NULL || (!tr->started && !tr->poking) || tr->final)
		return (n);
	for (i = 0; i < tr->nsites && n < rv->claims_max; i++) {
		c[n].lo = tr->sites[i].addr;
		c[n].hi = tr->sites[i].addr + tr->sites[i].len;
		n++;
	}
	return (n);
}

/* Is the patch one of those the switch concerns? */
static bool
livepatch_tr_file(const struct livepatch_tr *tr, const struct livepatch_file *f)
{
	size_t i;

	if (tr->set->file == f)
		return (true);
	for (i = 0; i < tr->nreplaced; i++) {
		if (tr->replaced[i]->file == f)
			return (true);
	}
	return (false);
}

static bool
livepatch_tr_concerns(const struct livepatch_file *f)
{
	return (livepatch_tr != NULL && livepatch_tr_file(livepatch_tr, f));
}

/* The state the set is on its way to. */
static bool
livepatch_tr_heading(const struct livepatch_tr *tr)
{
	return (tr->enable != tr->back);
}

/* Fill in a site whose from and to are set; NULL, or what is in the way. */
static const char *
livepatch_site_init(struct livepatch_site *st, const char *name,
    uintptr_t addr, size_t size)
{
	struct livepatch_func *fn;
	const char *why;
	size_t n;

	st->name = name;
	st->addr = addr;
	st->size = size;
	fn = st->to != NULL ? st->to : st->from;
	st->stub = fn->stub;
	if (st->stub == 0)
		return ("its patch has no room for stubs");
	st->nown = MIN(size, sizeof(st->own));
	memcpy(st->own, (const void *)addr, st->nown);
	if (st->from != NULL)
		memcpy(st->own, st->from->saved, st->from->len);
	st->len = livepatch_md_redirect(st->jmp, addr, st->stub,
	    fn->stub_veneer);
	/*
	 * A thread could be stopped between them, with one of them done,
	 * at any time of the switch.
	 */
	if (livepatch_md_long(addr, st->len))
		return ("more than one instruction leads to its stub");
	if (st->len == 0 || st->len > size)
		return ("its stub is out of reach");
	if ((st->from != NULL && st->from->len != st->len) ||
	    (st->to != NULL && st->to->len != st->len))
		return ("more than one instruction leads to a replacement");
	n = 0;
	if (st->from == NULL || st->to == NULL) {
		n = livepatch_md_entry(st->own, size);
		if (n == 0)
			return ("its first instructions cannot run in a stub");
		why = livepatch_md_entry_jumps((const uint8_t *)addr, size,
		    n);
		if (why != NULL)
			return (why);
		st->single = livepatch_md_entry_single(st->own, st->nown);
	}
	if (livepatch_md_stub(st->code, st->stub,
	    st->from != NULL ? st->from->new_addr : 0,
	    st->to != NULL ? st->to->new_addr : 0, st->own, n, addr + n) != 0)
		return ("its stub is out of reach");
	return (NULL);
}

/*
 * What a switch of s thread by thread takes.  NULL, with a message, when
 * it cannot be done that way.
 */
static struct livepatch_tr *
livepatch_tr_new(struct livepatch_set *s, bool enable)
{
	struct livepatch_tr *tr;
	struct livepatch_site *st;
	struct livepatch_func *fn;
	const char *whom, *why;
	size_t i, j, n;

	tr = malloc(sizeof(*tr), M_LIVEPATCH, M_WAITOK | M_ZERO);
	tr->set = s;
	tr->enable = enable;
	if (enable && s->replace != 0)
		tr->replaced = livepatch_replaced(s, &tr->nreplaced);
	n = s->nfuncs;
	for (i = 0; i < tr->nreplaced; i++)
		n += tr->replaced[i]->nfuncs;
	tr->sites = mallocarray(n, sizeof(*tr->sites), M_LIVEPATCH,
	    M_WAITOK | M_ZERO);
	why = NULL;
	for (i = 0; why == NULL && i < s->nfuncs; i++) {
		fn = &s->funcs[i];
		if (fn->old_addr == 0)
			continue;
		st = &tr->sites[tr->nsites++];
		if (enable) {
			st->from = livepatch_replaced_func(tr->replaced,
			    tr->nreplaced, fn->old_addr);
			st->to = fn;
		} else
			st->from = fn;
		why = livepatch_site_init(st, fn->name, fn->old_addr,
		    fn->old_size);
	}
	/* What only a replaced set patched gets its own code back. */
	for (j = 0; j < tr->nreplaced; j++) {
		for (i = 0; why == NULL && i < tr->replaced[j]->nfuncs; i++) {
			fn = &tr->replaced[j]->funcs[i];
			if (fn->old_addr == 0 ||
			    livepatch_set_func(s, fn->old_addr) != NULL)
				continue;
			st = &tr->sites[tr->nsites++];
			st->from = fn;
			why = livepatch_site_init(st, fn->name, fn->old_addr,
			    fn->old_size);
		}
	}
	whom = why != NULL ? tr->sites[tr->nsites - 1].name : s->name;
	if (why == NULL && !livepatch_stubs_exec(s->file))
		why = "its room for stubs cannot be executed";
	for (j = 0; why == NULL && j < tr->nreplaced; j++) {
		if (tr->replaced[j]->file->nstubs != 0 &&
		    !livepatch_stubs_exec(tr->replaced[j]->file)) {
			whom = tr->replaced[j]->name;
			why = "its room for stubs cannot be executed";
		}
	}
	if (why != NULL) {
		printf("livepatch: %s: not switched thread by thread (%s: %s); "
		    "all threads at once instead\n", s->name, whom, why);
		livepatch_tr_free(tr);
		return (NULL);
	}

	/*
	 * The code a thread must be outside of to leave the old state, and
	 * to leave the new one when the switch is turned round; in both
	 * cases outside the stubs, where it is on neither side yet.
	 */
	n = 2 * tr->nsites + LIVEPATCH_RANGES(tr->nreplaced + 1);
	tr->old = mallocarray(n, sizeof(*tr->old), M_LIVEPATCH,
	    M_WAITOK | M_ZERO);
	tr->new = mallocarray(n, sizeof(*tr->new), M_LIVEPATCH,
	    M_WAITOK | M_ZERO);
	tr->gate = mallocarray(n, sizeof(*tr->gate), M_LIVEPATCH,
	    M_WAITOK | M_ZERO);
	for (i = 0; i < tr->nsites; i++) {
		st = &tr->sites[i];
		if (st->from == NULL) {
			livepatch_range_own(tr->old, &tr->nold, st->addr,
			    st->size, st->name, st->own, st->nown);
			livepatch_range_cold(tr->old, &tr->nold, st->to);
		}
		if (st->to == NULL) {
			livepatch_range_own(tr->new, &tr->nnew, st->addr,
			    st->size, st->name, st->own, st->nown);
			livepatch_range_cold(tr->new, &tr->nnew, st->from);
		}
	}
	livepatch_range_module(enable ? tr->new : tr->old, enable ? &tr->nnew :
	    &tr->nold, s->file);
	livepatch_range_stubs(enable ? tr->old : tr->new, enable ? &tr->nold :
	    &tr->nnew, s->file);
	livepatch_range_stubs(tr->gate, &tr->ngate, s->file);
	for (j = 0; j < tr->nreplaced; j++) {
		livepatch_range_module(tr->old, &tr->nold,
		    tr->replaced[j]->file);
		livepatch_range_stubs(tr->new, &tr->nnew,
		    tr->replaced[j]->file);
		livepatch_range_stubs(tr->gate, &tr->ngate,
		    tr->replaced[j]->file);
	}
	tr->nstubs = tr->ngate;
	/*
	 * And where no thread may be stopped when the switch starts: after
	 * the first of the instructions that the jump to a stub replaces,
	 * when they are more than one.
	 */
	for (i = 0; i < tr->nsites; i++) {
		st = &tr->sites[i];
		if (st->from == NULL && !st->single)
			livepatch_range_add(tr->gate, &tr->ngate, st->addr,
			    st->addr + st->len, st->name, false);
	}
	return (tr);
}

static int
livepatch_tr_mark_td(struct livepatch_rv *rv __unused, struct thread *td,
    uintptr_t sp __unused, uintptr_t own __unused)
{
	td->td_flags |= TDF_LIVEPATCH;
	return (0);
}

static void
livepatch_tr_busy(struct livepatch_tr *tr, const struct livepatch_rv *rv)
{
	if (tr->left < LIVEPATCH_TR_SHOWN)
		tr->busy[tr->left] = rv->busy;
	tr->left++;
}

/*
 * What TDF_LIVEPATCH of a thread is when the scans are done with it.  In
 * the switch, the side it ends on.  Then, when the entries lead to the
 * stubs no longer, the bit goes the other way to tell the threads that
 * were seen outside the stubs, which none enters any more, from the rest.
 * A thread that is created meanwhile has no bit: it has seen no stub.
 */
static bool
livepatch_tr_want(const struct livepatch_tr *tr)
{
	return (tr->final ? !tr->back : tr->back);
}

/*
 * Move the thread to the side the switch ends on, if it can go; then,
 * with the stubs, tell that it is outside them.  Its stack does not
 * change meanwhile: the CPUs are stopped, or it is off them and its lock
 * is held, or it is the thread that asks.  False: it is in the way, and
 * rv tells where.
 */
static bool
livepatch_tr_try_td(struct livepatch_rv *rv, struct thread *td, uintptr_t sp,
    uintptr_t own)
{
	struct livepatch_tr *tr;
	bool want;

	tr = rv->tr;
	want = livepatch_tr_want(tr);
	if (((td->td_flags & TDF_LIVEPATCH) != 0) == want)
		return (true);
	if (sp != 0 || TD_GET_STATE(td) != TDS_INACTIVE) {
		if (tr->final) {
			rv->ranges = tr->gate;
			rv->nranges = tr->nstubs;
		} else {
			rv->ranges = tr->back ? tr->new : tr->old;
			rv->nranges = tr->back ? tr->nnew : tr->nold;
		}
		if (livepatch_scan(rv, td, sp, own) != 0)
			return (false);
	}
	if (want)
		td->td_flags |= TDF_LIVEPATCH;
	else
		td->td_flags &= ~TDF_LIVEPATCH;
	return (true);
}

static int
livepatch_tr_move_td(struct livepatch_rv *rv, struct thread *td, uintptr_t sp,
    uintptr_t own)
{
	if (!livepatch_tr_try_td(rv, td, sp, own))
		livepatch_tr_busy(rv->tr, rv);
	return (0);
}

/*
 * A thread that returns to user mode is outside every function of the
 * kernel.  One that a scan could not move is asked to look for itself
 * there (livepatch_ast()), so that it does not come back into the code
 * that is left before the next scan has seen it outside.  The thread's
 * lock is held.  Threads of the kernel never get there.
 */
static void
livepatch_tr_ask(struct thread *td)
{
	if ((td->td_pflags & TDP_KTHREAD) == 0)
		ast_sched_locked(td, TDA_LIVEPATCH);
}

/*
 * Send a thread that sleeps in the way to that place, if its sleep is one
 * a signal may end: it ends as for a signal whose handler does nothing
 * and has the system call started again (some calls return EINTR
 * instead, as they do then).  The call starts again in the code the
 * switch leads to.  Only on request (kern.patch.transition_wake): a
 * program sees it.  True when the thread was woken; its lock is released
 * then.
 */
static bool
livepatch_tr_wake(struct thread *td)
{
	THREAD_LOCK_ASSERT(td, MA_OWNED);
	if ((td->td_pflags & TDP_KTHREAD) != 0 || !TD_ON_SLEEPQ(td) ||
	    !TD_IS_SLEEPING(td) || (td->td_flags & TDF_SINTR) == 0)
		return (false);
	livepatch_woken++;
	sleepq_abort(td, ERESTART);
	return (true);
}

static enum livepatch_live
livepatch_tr_live_td(struct livepatch_rv *rv, struct thread *td)
{
	const struct livepatch_note *old;
	struct livepatch_note *n;
	struct livepatch_tr *tr;

	tr = rv->tr;
	if (((td->td_flags & TDF_LIVEPATCH) != 0) == livepatch_tr_want(tr))
		return (LIVEPATCH_LIVE_DONE);
	if (LIVEPATCH_SWAPPED(td)) {
		/* To be woken it has to be in memory. */
		old = tr->wake ? NULL : livepatch_noted(&tr->notes, td);
		if (old == NULL)
			return (LIVEPATCH_LIVE_SWAPPED);
		(void)livepatch_busy(rv, td, old->what, old->addr);
		livepatch_tr_busy(tr, rv);
		return (LIVEPATCH_LIVE_DONE);
	}
	livepatch_tr_ask(td);
	if (TD_IS_RUNNING(td)) {
		tr->unseen++;
	} else if (!livepatch_tr_try_td(rv, td, 0, 0)) {
		livepatch_tr_busy(tr, rv);
		n = livepatch_note(&tr->notes, td);
		if (n != NULL) {
			n->gen = td->td_generation;
			n->what = rv->busy.what;
			n->addr = rv->busy.addr;
		}
		if (tr->wake && livepatch_tr_wake(td))
			return (LIVEPATCH_LIVE_UNLOCKED);
	}
	return (LIVEPATCH_LIVE_DONE);
}

/*
 * A scan with nothing stopped, of the threads that are off the CPUs: most
 * threads are so at any time.  The others are counted, for a scan with
 * the CPUs stopped.
 */
static void
livepatch_tr_live(struct livepatch_rv *rv)
{
	struct livepatch_tr *tr;

	tr = rv->tr;
	tr->left = 0;
	tr->unseen = 0;
	tr->crossed = 0;
#ifdef TD_IS_SWAPPED
	livepatch_notes_room(&tr->notes);
#endif
	rv->left = &tr->left;
	livepatch_live(rv, livepatch_tr_live_td);
	rv->left = NULL;
	tr->unseen += rv->unread;
	tr->wake = false;
	tr->scans++;
}

/*
 * A scan with every CPU stopped, of the threads the scan before it left:
 * move those that can go.  When all have gone, the entries get what the
 * switch ends with, so that no thread enters a stub any more; whoever is
 * inside one leaves it for that side.  The scans go on until every thread
 * has been seen outside the stubs: then the switch is complete (0), and
 * the stubs can be written anew.  EINPROGRESS until then.
 */
static int
livepatch_tr_move(struct livepatch_rv *rv)
{
	struct livepatch_tr *tr;
	struct livepatch_site *st;
	struct livepatch_func *fn;
	struct thread *td;
	size_t i;
	u_int cpu, left;
	int error;

	tr = rv->tr;
	left = tr->left;
	tr->left = 0;
	error = livepatch_threads(rv, livepatch_tr_move_td);
	if (error != 0) {
		/* No thread was looked at. */
		tr->left = left;
		return (error);
	}
	tr->scans++;
	tr->unseen = 0;
	if (tr->left != 0)
		return (EINPROGRESS);
	if (tr->final)
		return (0);
	for (i = 0; i < tr->nsites; i++) {
		st = &tr->sites[i];
		fn = tr->back ? st->from : st->to;
		if (!tr->back && fn != NULL)
			memcpy(fn->saved, st->own, st->len);
		livepatch_md_write(st->addr, fn != NULL ? fn->insn : st->own,
		    st->len);
	}
	tr->final = true;
	/*
	 * The threads on the CPUs are few, and here it is known where they
	 * are: so the scan that follows need not stop the CPUs for them.
	 */
	CPU_FOREACH(cpu) {
		td = rv->cpu_td[cpu];
		if (td != NULL)
			(void)livepatch_tr_move_td(rv, td, rv->cpu_fp[cpu],
			    td == rv->self_td ? rv->self_sp : 0);
	}
	return (EINPROGRESS);
}

/* Does every site hold what it should?  If not, EIO, and which. */
static int
livepatch_tr_text(struct livepatch_rv *rv)
{
	struct livepatch_tr *tr;
	struct livepatch_site *st;
	const char *why;
	size_t i;
	bool ok;

	tr = rv->tr;
	for (i = 0; i < tr->nsites; i++) {
		st = &tr->sites[i];
		if (st->from != NULL)
			ok = livepatch_text_is(st->from, st->from->insn);
		else
			ok = memcmp((const void *)st->addr, st->own,
			    st->nown) == 0 && livepatch_md_check(st->addr,
			    st->size, st->len, &why) == 0;
		if (!ok) {
			rv->busy.what = st->name;
			return (EIO);
		}
	}
	return (0);
}

/*
 * The start, with every CPU stopped: nothing changes unless every site
 * holds what it should and no thread is stopped where the text changes.
 * Where one instruction makes room for the jump at every entry, as with
 * -fpatchable-function-entry, there is no such place and no stack is
 * read here: the stubs were left by all before the last switch ended.
 * Such a start does without the stop (livepatch_tr_poke()), unless
 * kern.patch.transition_poke is 0.
 */
static int
livepatch_tr_start(struct livepatch_rv *rv)
{
	struct livepatch_tr *tr;
	size_t i;
	int error;

	tr = rv->tr;
	if (rv->nranges != 0) {
		error = livepatch_threads(rv, livepatch_check_td);
		if (error != 0)
			return (error);
	}
	error = livepatch_tr_text(rv);
	if (error != 0)
		return (error);
	/* Every thread on the side that is left, or none (EAGAIN). */
	error = livepatch_threads(rv, livepatch_tr_mark_td);
	if (error != 0)
		return (error);
	for (i = 0; i < tr->nsites; i++)
		livepatch_md_write(tr->sites[i].stub, tr->sites[i].code,
		    LIVEPATCH_STUB_SIZE);
	for (i = 0; i < tr->nsites; i++)
		livepatch_md_write(tr->sites[i].addr, tr->sites[i].jmp,
		    tr->sites[i].len);
	tr->started = true;
	return (0);
}

/*
 * Every thread on the side that is left, with nothing stopped: each under
 * its locks.  A thread that is created meanwhile marks itself
 * (LIVEPATCH_THREAD_NEW()): that of a process that is being created when
 * it is set up, after the scan has seen the process (kern_fork.c), any
 * other when it is linked to its process (kern_thread.c).  Either holds
 * the lock of the process, as the scan does when it looks at it.
 */
static void
livepatch_tr_mark_all(void)
{
	struct thread *td;
	struct proc *p;

	atomic_store_int(&livepatch_marking, 1);
	sx_slock(&allproc_lock);
	FOREACH_PROC_IN_SYSTEM(p) {
		PROC_LOCK(p);
		if (p->p_state != PRS_NEW) {
			FOREACH_THREAD_IN_PROC(p, td) {
				thread_lock(td);
				td->td_flags |= TDF_LIVEPATCH;
				thread_unlock(td);
			}
		}
		PROC_UNLOCK(p);
	}
	sx_sunlock(&allproc_lock);
}

/* Every CPU takes an interrupt: none is where interrupts are disabled. */
static void
livepatch_round_action(void *arg __unused)
{
	livepatch_md_sync();
}

static void
livepatch_round(void)
{
	smp_rendezvous(smp_no_rendezvous_barrier, livepatch_round_action,
	    smp_no_rendezvous_barrier, NULL);
}

/*
 * The claims as the text has them, with the CPUs running: after a round
 * no CPU is still on its way to write where the old ones kept it out (it
 * asks and writes with interrupts disabled), and they can be freed.
 */
static void
livepatch_claims_now(struct livepatch_rv *rv)
{
	livepatch_claims_alloc(rv);
	(void)livepatch_claims_set(rv);
	livepatch_round();
	free(__DECONST(void *, rv->claims_old), M_LIVEPATCH);
	if (!rv->claims_kept)
		free(rv->claims, M_LIVEPATCH);
}

/*
 * The start where no stack has to be read (livepatch_tr_start()), without
 * a stop.  First the claims on the entries: DTrace keeps out of them, and
 * after a round no CPU is still on its way to write there (it asks and
 * writes with interrupts disabled), so the text that is checked then
 * stays.  Then every thread is marked, the stubs are written (no thread
 * runs them: the switch before ended when all had been seen outside), and
 * the entries, a breakpoint first (livepatch_md_poke()).  A thread that
 * runs an entry meanwhile goes to the stub as it does after.  Then the
 * claims once more, as a stop would leave them: those of the jumps to the
 * replacements are gone.  0, or EIO and nothing changed: a stop gives the
 * claims back.
 */
static int
livepatch_tr_poke(struct livepatch_rv *rv)
{
	struct livepatch_md_poke *v;
	struct livepatch_tr *tr;
	register_t intr;
	size_t i;
	int error;

	tr = rv->tr;
	tr->poking = true;
	livepatch_claims_now(rv);
	error = livepatch_tr_text(rv);
	v = NULL;
	if (error == 0) {
		livepatch_tr_mark_all();
		for (i = 0; i < tr->nsites; i++) {
			intr = intr_disable();
			livepatch_md_write(tr->sites[i].stub, tr->sites[i].code,
			    LIVEPATCH_STUB_SIZE);
			intr_restore(intr);
		}
		v = mallocarray(tr->nsites + 1, sizeof(*v), M_LIVEPATCH,
		    M_WAITOK | M_ZERO);
		for (i = 0; i < tr->nsites; i++) {
			v[i].addr = tr->sites[i].addr;
			v[i].bytes = tr->sites[i].jmp;
			v[i].len = tr->sites[i].len;
		}
		error = livepatch_md_poke(v, tr->nsites);
		atomic_store_int(&livepatch_marking, 0);
		free(v, M_LIVEPATCH);
		livepatch_mc_again();
	}
	if (error == 0)
		tr->started = true;
	tr->poking = false;
	if (error != 0) {
		(void)livepatch_rv_simple(livepatch_rv_sync, NULL, NULL, NULL,
		    NULL);
		return (error);
	}
	/* The entries lead to the stubs now, no longer to replacements. */
	livepatch_claims_now(rv);
	return (0);
}

/*
 * Start the switch, if it has not started, and scan.  0: complete;
 * EINPROGRESS: under way; anything else from the start: nothing changed.
 *
 * A scan first looks at the threads that are off the CPUs, with nothing
 * stopped.  Only when it finds none in the way are the CPUs stopped, for
 * the threads that were on them: few stacks to read.  So it goes twice:
 * until the threads are on the side the switch ends on, and then until
 * they are outside the stubs.
 */
static int
livepatch_tr_run(struct livepatch_tr *tr, uintptr_t self_sp)
{
	struct livepatch_rv *rv;
	int error;
	bool final;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	rv = malloc(sizeof(*rv), M_LIVEPATCH, M_WAITOK | M_ZERO);
	rv->tr = tr;
	rv->set = tr->set;
	rv->self_sp = self_sp;
	rv->self_td = curthread;
	if (!tr->started) {
		if (tr->ngate == tr->nstubs && LIVEPATCH_MD_POKE &&
		    livepatch_poke != 0)
			error = livepatch_tr_poke(rv);
		else {
			rv->work = livepatch_tr_start;
			if (tr->ngate > tr->nstubs) {
				rv->ranges = tr->gate;
				rv->nranges = tr->ngate;
			}
			error = livepatch_rendezvous_tries(rv);
		}
		if (error != 0) {
			error = livepatch_report(tr->set, rv, error);
			free(rv, M_LIVEPATCH);
			return (error);
		}
	}
	for (;;) {
		final = tr->final;
		livepatch_tr_live(rv);
		error = EINPROGRESS;
		if (tr->left != 0)
			break;
		if (final && tr->unseen == 0) {
			error = 0;
			break;
		}
		rv->work = livepatch_tr_move;
		if (livepatch_rendezvous(rv) == 0) {
			error = 0;
			break;
		}
		/* Go on when that was the end of the first part. */
		if (final || !tr->final)
			break;
	}
	free(rv, M_LIVEPATCH);
	return (error);
}

/*
 * The new values at the end of a switch thread by thread.  The functions
 * are switched, so there is no way to refuse any more: the values have been
 * looked at before the switch, and what has changed since is told of.
 */
static void
livepatch_data_late(struct livepatch_set *s, struct livepatch_set **replaced,
    size_t nreplaced)
{

	if (livepatch_data_switch(s, true, false, replaced, nreplaced) != 0)
		printf("livepatch: %s: is enabled without the static data it "
		    "changes\n", s->name);
}

/*
 * The switch is complete, one way or the other.  The hooks of sets that
 * are replaced do not run: the new set takes their state over.
 */
static void
livepatch_tr_finish(struct livepatch_tr *tr)
{
	struct livepatch_md_set *ms;
	struct livepatch_set *s;
	size_t i;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	if (livepatch_tr == tr) {
		livepatch_tr = NULL;
		wakeup(&livepatch_tr_gen);
	}
	s = tr->set;
	ms = s->md;
	livepatch_enabling = tr->enable ? s : NULL;
	if (tr->back) {
		printf("livepatch: %s: turned back, %s\n", s->name,
		    tr->enable ? "not enabled" : "still enabled");
		if (!tr->enable)
			livepatch_data_late(s, NULL, 0);
		else
			livepatch_objhooks_cancel(s, NULL,
			    s->file->nobjchecks);
		if (tr->enable && ms->post_patch != NULL)
			ms->post_patch(ECANCELED);
		else if (!tr->enable && ms->post_unpatch != NULL)
			ms->post_unpatch(ECANCELED);
	} else if (tr->enable) {
		for (i = 0; i < tr->nreplaced; i++) {
			tr->replaced[i]->enabled = false;
			printf("livepatch: %s: replaced by %s\n",
			    tr->replaced[i]->name, s->name);
			livepatch_members_left(tr->replaced[i]->file->lf);
		}
		s->enabled = true;
		printf("livepatch: %s: enabled\n", s->name);
		livepatch_data_late(s, tr->replaced, tr->nreplaced);
		if (ms->post_patch != NULL)
			ms->post_patch(0);
		livepatch_objhooks_run(s, NULL, true);
	} else {
		s->enabled = false;
		printf("livepatch: %s: disabled\n", s->name);
		livepatch_objhooks_run(s, NULL, false);
		if (ms->post_unpatch != NULL)
			ms->post_unpatch(0);
	}
	livepatch_enabling = NULL;
	livepatch_tr_free(tr);
}

/* One more scan of the switch under way; true when that completed it. */
static bool
livepatch_tr_step(uintptr_t self_sp)
{
	struct livepatch_tr *tr;

	tr = livepatch_tr;
	if (livepatch_tr_run(tr, self_sp) != 0)
		return (false);
	livepatch_tr_finish(tr);
	return (true);
}

static int
livepatch_tr_ticks(void)
{
	int ms;

	ms = MIN(MAX(livepatch_period, 10), 3600 * 1000);
	return (MAX((int)((int64_t)ms * hz / 1000), 1));
}

/*
 * The thread that scans until the switch it was started for is complete.
 * It runs the hooks that follow the switch and ends with it, so that its
 * stack, with what they leave there, is not one to scan the next time.
 */
static void
livepatch_tr_thread(void *arg)
{
	u_int gen;
	int gap;

	gen = (u_int)(uintptr_t)arg;
	sx_xlock(&livepatch_lock);
	while (livepatch_tr != NULL && livepatch_tr_gen == gen) {
		/*
		 * A scan may be asked for before its time (hurry), by the
		 * threads that have gone by themselves or by a request to
		 * wake sleepers: not a hundred times a second all the same.
		 */
		gap = MAX(hz / 100, 1);
		(void)sx_sleep(&gen, &livepatch_lock, 0, "lpgap", gap);
		if (livepatch_tr == NULL || livepatch_tr_gen != gen)
			break;
		if (!livepatch_tr->hurry)
			(void)sx_sleep(&livepatch_tr_gen, &livepatch_lock, 0,
			    "lptrans", MAX(livepatch_tr_ticks() - gap, 1));
		if (livepatch_tr == NULL || livepatch_tr_gen != gen)
			break;
		livepatch_tr->hurry = false;
		if (livepatch_tr_step((uintptr_t)__builtin_frame_address(0)))
			break;
	}
	sx_xunlock(&livepatch_lock);
	kthread_exit();
}

/*
 * A thread on its way to user mode that a scan of the switch under way
 * could not move (livepatch_tr_ask()).  It is outside the code of every
 * system call here, and stays where it is while it looks at its own
 * stack: what is left on it are the frames that brought it here.  When
 * as many threads have gone this way as the last scan found in the way,
 * the next scan need not wait for its time.
 */
static void
livepatch_ast(struct thread *td, int asts __unused)
{
	struct livepatch_tr *tr;
	struct livepatch_rv *rv;
	uintptr_t fp;
	bool moved;

	if (livepatch_tr == NULL)
		return;
	fp = (uintptr_t)__builtin_frame_address(0);
	rv = malloc(sizeof(*rv), M_LIVEPATCH, M_WAITOK | M_ZERO);
	sx_xlock(&livepatch_lock);
	tr = livepatch_tr;
	if (tr != NULL && tr->started) {
		rv->tr = tr;
		rv->set = tr->set;
		rv->live = true;
		thread_lock(td);
		/* The chain of frames, for livepatch_stale(). */
		rv->cpu_td[td->td_oncpu] = td;
		rv->cpu_fp[td->td_oncpu] = fp;
		moved = ((td->td_flags & TDF_LIVEPATCH) != 0) !=
		    livepatch_tr_want(tr) &&
		    livepatch_tr_try_td(rv, td, fp, 0);
		thread_unlock(td);
		if (moved) {
			livepatch_crossed++;
			if (++tr->crossed == tr->left) {
				tr->hurry = true;
				wakeup(&livepatch_tr_gen);
			}
		}
	}
	sx_xunlock(&livepatch_lock);
	free(rv, M_LIVEPATCH);
}

static void
livepatch_ast_init(void *arg __unused)
{
	ast_register(TDA_LIVEPATCH, ASTR_ASTF_REQUIRED, 0, livepatch_ast);
}
SYSINIT(livepatch_ast, SI_SUB_KLD, SI_ORDER_ANY, livepatch_ast_init, NULL);

/* The switch has started and is not complete: leave it to a thread. */
static void
livepatch_tr_begin(struct livepatch_tr *tr)
{
	struct livepatch_set *s;
	int error;

	s = tr->set;
	livepatch_tr = tr;
	livepatch_tr_gen++;
	printf("livepatch: %s: %s thread by thread, %u thread(s) to go\n",
	    s->name, tr->enable ? "enabling" : "disabling", tr->left);
	error = kthread_add(livepatch_tr_thread,
	    (void *)(uintptr_t)livepatch_tr_gen, NULL, NULL, 0, 0,
	    "livepatch %s", s->name);
	if (error != 0)
		printf("livepatch: %s: no thread to go on with (error %d); "
		    "each write to kern.patch.%s.enable scans once\n", s->name,
		    error, s->name);
}

static int
livepatch_hook_error(int error)
{
	return (error > 0 && error <= ELAST ? error : ECANCELED);
}

/*
 * Is one of the set's functions patched by another enabled set, which
 * enabling the set would not replace?
 */
static struct livepatch_set *
livepatch_conflict(struct livepatch_set *s, const char **name)
{
	struct livepatch_file *f;
	struct livepatch_set *o;
	size_t i, j, k;

	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->nsets; i++) {
			o = &f->sets[i];
			if (o == s || !o->enabled || livepatch_replaces(s, o))
				continue;
			for (j = 0; j < s->nfuncs; j++) {
				for (k = 0; k < o->nfuncs; k++) {
					if (livepatch_same_func(&s->funcs[j],
					    &o->funcs[k])) {
						*name = s->funcs[j].name;
						return (o);
					}
				}
			}
		}
	}
	return (NULL);
}

static struct livepatch_state *
livepatch_state_find(const struct livepatch_set *s, const char *name)
{
	struct livepatch_state *st;
	size_t i;

	for (i = 0; i < s->file->nstates; i++) {
		st = &s->file->states[i];
		if (st->set == s && strcmp(st->md->name, name) == 0)
			return (st);
	}
	return (NULL);
}

/*
 * Can s, which is about to be enabled, take over from the sets it replaces,
 * and does it have no state that another set has?  Notes for
 * livepatch_state_prev() in which versions it finds its states.
 */
static int
livepatch_states_take(struct livepatch_set *s)
{
	const struct livepatch_state *st;
	struct livepatch_file *f;
	struct livepatch_state *mine;
	size_t i;

	for (i = 0; i < s->file->nstates; i++) {
		if (s->file->states[i].set == s)
			s->file->states[i].prev = 0;
	}
	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->nstates; i++) {
			st = &f->states[i];
			if (st->set == s || !st->set->enabled)
				continue;
			mine = livepatch_state_find(s, st->md->name);
			if (livepatch_replaces(s, st->set)) {
				if (mine != NULL &&
				    mine->md->version >= st->md->version) {
					mine->prev = st->md->version;
					continue;
				}
				printf("livepatch: %s: cannot replace %s: the "
				    "state %s is there in version %u, and it "
				    "knows ", s->name, st->set->name,
				    st->md->name, st->md->version);
				if (mine == NULL)
					printf("none of that name\n");
				else
					printf("version %u\n",
					    mine->md->version);
				return (EINVAL);
			}
			if (mine != NULL) {
				printf("livepatch: %s: %s has the state %s "
				    "already\n", s->name, st->set->name,
				    st->md->name);
				return (EBUSY);
			}
		}
	}
	return (0);
}

int
livepatch_state_prev(const char *name)
{
	const struct livepatch_state *st;

	/* Only a hook that runs under the lock can ask. */
	if (!sx_xlocked(&livepatch_lock) || livepatch_enabling == NULL)
		return (-1);
	st = livepatch_state_find(livepatch_enabling, name);
	return (st == NULL ? -1 : (int)st->prev);
}

static int
livepatch_set_enable(struct livepatch_set *s, bool enable, uintptr_t self_sp)
{
	struct livepatch_md_set *ms;
	struct livepatch_set *o;
	struct livepatch_tr *tr;
	const char *name;
	int error;
	bool other, replace;

	sx_xlock(&livepatch_lock);
	ms = s->md;
	replace = enable && s->replace != 0;
	if (s->file->dying || !s->file->registered) {
		/*
		 * Under way, or refused by a module of the file when another
		 * one was gone already (livepatch_link_stays()).
		 */
		printf("livepatch: %s: %s is being unloaded; if that has "
		    "failed, unload it and load it again to use its sets\n",
		    s->name, s->file->lf->filename);
		error = ENOENT;
		goto out;
	}
	/*
	 * A switch thread by thread is under way.  For its set, the value
	 * it is on its way to scans once more; the other turns it round.
	 */
	tr = livepatch_tr;
	if (tr != NULL && tr->set != s) {
		printf("livepatch: %s: set %s is being switched; try again "
		    "later\n", s->name, tr->set->name);
		error = EBUSY;
		goto out;
	}
	if (tr != NULL && tr->final) {
		/* Its code is switched: nothing to turn round. */
		other = livepatch_tr_heading(tr) != enable;
		if (!livepatch_tr_step(self_sp)) {
			if (other)
				printf("livepatch: %s: the last threads are "
				    "leaving its stubs; try again later\n",
				    s->name);
			error = other ? EBUSY : 0;
			goto out;
		}
		tr = NULL;
	}
	if (tr != NULL) {
		if (livepatch_tr_heading(tr) != enable) {
			tr->back = !tr->back;
			printf("livepatch: %s: turned round, %s\n", s->name,
			    enable ? "enabling" : "disabling");
		}
		(void)livepatch_tr_step(self_sp);
		error = 0;
		goto out;
	}
	if (s->enabled == enable) {
		error = 0;
		goto out;
	}
	if (enable && (o = livepatch_conflict(s, &name)) != NULL) {
		printf("livepatch: %s: %s is already patched by %s\n",
		    s->name, name, o->name);
		error = EBUSY;
		goto out;
	}
	if (enable && (error = livepatch_states_take(s)) != 0)
		goto out;

	livepatch_enabling = enable ? s : NULL;
	if (enable && ms->pre_patch != NULL)
		error = ms->pre_patch();
	else if (!enable && ms->pre_unpatch != NULL)
		error = ms->pre_unpatch();
	else
		error = 0;
	if (error != 0) {
		printf("livepatch: %s: %s hook refused (%d)\n", s->name,
		    enable ? "pre_patch" : "pre_unpatch", error);
		error = livepatch_hook_error(error);
		goto out;
	}
	if (enable && (error = livepatch_objhooks_check(s, NULL)) != 0) {
		if (ms->post_patch != NULL)
			ms->post_patch(error);
		goto out;
	}

	if (s->perthread != 0 && (tr = livepatch_tr_new(s, enable)) != NULL) {
		error = livepatch_data_switch(s, enable, enable, tr->replaced,
		    tr->nreplaced);
		if (error == 0) {
			error = livepatch_tr_run(tr, self_sp);
			if (error != 0 && error != EINPROGRESS && !enable)
				livepatch_data_late(s, NULL, 0);
		}
		if (error == 0) {
			livepatch_tr_finish(tr);
			goto out;
		}
		if (error == EINPROGRESS) {
			livepatch_tr_begin(tr);
			error = 0;
			goto out;
		}
		livepatch_tr_free(tr);
	} else {
		/*
		 * The hooks of sets that are replaced do not run: the new
		 * set takes their state over.
		 */
		error = livepatch_transition(s, enable, replace, self_sp);
	}
	if (error == 0) {
		s->enabled = enable;
		printf("livepatch: %s: %s\n", s->name,
		    enable ? "enabled" : "disabled");
	}
	/* The hooks for the modules that are loaded: inside the set's own. */
	if (error == 0 && !enable)
		livepatch_objhooks_run(s, NULL, false);
	else if (error != 0 && enable)
		livepatch_objhooks_cancel(s, NULL, s->file->nobjchecks);
	if (enable && ms->post_patch != NULL)
		ms->post_patch(error);
	else if (!enable && ms->post_unpatch != NULL)
		ms->post_unpatch(error);
	if (error == 0 && enable)
		livepatch_objhooks_run(s, NULL, true);
out:
	livepatch_enabling = NULL;
	sx_xunlock(&livepatch_lock);
	return (error);
}

/*
 * For the code of a module that is left, a transition scans the
 * requesting thread from this handler's frame address up (its callers'
 * frames); what lies below, including the frames of
 * livepatch_set_enable() even after a tail call, is skipped.
 */
static int
livepatch_sysctl_enable(SYSCTL_HANDLER_ARGS)
{
	struct livepatch_set *s;
	int error, val;

	s = arg1;
	/* While the set is switched: where it is on its way to. */
	sx_slock(&livepatch_lock);
	val = livepatch_tr != NULL && livepatch_tr->set == s ?
	    livepatch_tr_heading(livepatch_tr) : s->enabled;
	sx_sunlock(&livepatch_lock);
	error = sysctl_handle_int(oidp, &val, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (val != 0 && val != 1)
		return (EINVAL);
	if (securelevel_gt(req->td->td_ucred, 0) != 0)
		return (EPERM);
	return (livepatch_set_enable(s, val != 0,
	    (uintptr_t)__builtin_frame_address(0)));
}

/* Is the set being switched thread by thread? */
static int
livepatch_sysctl_set_transition(SYSCTL_HANDLER_ARGS)
{
	struct livepatch_set *s;
	int val;

	s = arg1;
	sx_slock(&livepatch_lock);
	val = livepatch_tr != NULL && livepatch_tr->set == s;
	sx_sunlock(&livepatch_lock);
	return (sysctl_handle_int(oidp, &val, 0, req));
}

/*
 * The switch thread by thread under way: its set, where it is on its way
 * to, the threads that the last scan found in the way and what the first
 * of them were in.  Empty when there is none.
 */
static int
livepatch_sysctl_transition(SYSCTL_HANDLER_ARGS)
{
	struct livepatch_tr *tr;
	struct sbuf sb;
	u_int i;
	int error;

	sbuf_new_for_sysctl(&sb, NULL, 256, req);
	sx_slock(&livepatch_lock);
	tr = livepatch_tr;
	if (tr != NULL) {
		sbuf_printf(&sb, "%s: %s%s, scan %u, %u thread(s) to go",
		    tr->set->name, tr->back ? "back to " : "",
		    livepatch_tr_heading(tr) ? (tr->back ? "enabled" :
		    "enabling") : (tr->back ? "disabled" : "disabling"),
		    tr->scans, tr->left);
		for (i = 0; i < MIN(tr->left, LIVEPATCH_TR_SHOWN); i++)
			sbuf_printf(&sb, "%s %d (pid %d, %s) in %s",
			    i == 0 ? ":" : ",", tr->busy[i].tid,
			    tr->busy[i].pid, tr->busy[i].comm,
			    tr->busy[i].what);
	}
	sx_sunlock(&livepatch_lock);
	error = sbuf_finish(&sb);
	sbuf_delete(&sb);
	return (error);
}
SYSCTL_PROC(_kern_patch, OID_AUTO, transition,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0,
    livepatch_sysctl_transition, "A",
    "The switch thread by thread that is under way");

/*
 * Writing 1 has the next scan of the switch under way wake the threads
 * that sleep in its way (livepatch_tr_wake()), and asks for that scan now.
 * ESRCH: no switch is under way.
 */
static int
livepatch_sysctl_wake(SYSCTL_HANDLER_ARGS)
{
	int error, val;

	val = 0;
	error = sysctl_handle_int(oidp, &val, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (val != 1)
		return (EINVAL);
	sx_xlock(&livepatch_lock);
	if (livepatch_tr == NULL) {
		error = ESRCH;
	} else {
		livepatch_tr->wake = true;
		livepatch_tr->hurry = true;
		wakeup(&livepatch_tr_gen);
	}
	sx_xunlock(&livepatch_lock);
	return (error);
}
SYSCTL_PROC(_kern_patch, OID_AUTO, transition_wake,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0,
    livepatch_sysctl_wake, "I",
    "Write 1 to wake the threads that sleep in the way of the switch "
    "under way (their system calls start again, or return EINTR)");

static int
livepatch_sysctl_syms(SYSCTL_HANDLER_ARGS)
{
	struct livepatch_set *s;
	struct livepatch_func *fn;
	struct sbuf sb;
	size_t i;
	int error;

	s = arg1;
	sbuf_new_for_sysctl(&sb, NULL, 128, req);
	sx_slock(&livepatch_lock);
	for (i = 0; !s->file->dying && i < s->nfuncs; i++) {
		fn = &s->funcs[i];
		sbuf_printf(&sb, "%s%s:%d", i == 0 ? "" : " ", fn->name,
		    fn->sympos);
	}
	sx_sunlock(&livepatch_lock);
	error = sbuf_finish(&sb);
	sbuf_delete(&sb);
	return (error);
}

/* The sets a cumulative set replaces: their names, or "*" for every one. */
static int
livepatch_sysctl_replaces(SYSCTL_HANDLER_ARGS)
{
	const struct livepatch_md_replace *mr;
	struct livepatch_set *s;
	struct sbuf sb;
	size_t i, n;
	int error;

	s = arg1;
	sbuf_new_for_sysctl(&sb, NULL, 128, req);
	sx_slock(&livepatch_lock);
	if (!s->file->dying && s->replace != 0 && s->nreplaces == 0)
		sbuf_cat(&sb, "*");
	for (i = n = 0; !s->file->dying && s->replace != 0 &&
	    i < s->file->nreplaces; i++) {
		mr = &s->file->replaces[i];
		if (strcmp(mr->set, s->name) == 0)
			sbuf_printf(&sb, "%s%s", n++ == 0 ? "" : " ", mr->old);
	}
	sx_sunlock(&livepatch_lock);
	error = sbuf_finish(&sb);
	sbuf_delete(&sb);
	return (error);
}

/* The states of the set and their versions. */
static int
livepatch_sysctl_states(SYSCTL_HANDLER_ARGS)
{
	const struct livepatch_state *st;
	struct livepatch_set *s;
	struct sbuf sb;
	size_t i, n;
	int error;

	s = arg1;
	sbuf_new_for_sysctl(&sb, NULL, 128, req);
	sx_slock(&livepatch_lock);
	for (i = n = 0; !s->file->dying && i < s->file->nstates; i++) {
		st = &s->file->states[i];
		if (st->set == s)
			sbuf_printf(&sb, "%s%s=%u", n++ == 0 ? "" : " ",
			    st->md->name, st->md->version);
	}
	sx_sunlock(&livepatch_lock);
	error = sbuf_finish(&sb);
	sbuf_delete(&sb);
	return (error);
}

/* The static data that the set changes: object+offset, size, and how it is. */
static int
livepatch_sysctl_data(SYSCTL_HANDLER_ARGS)
{
	const struct livepatch_data *d;
	struct livepatch_set *s;
	struct sbuf sb;
	size_t i, n;
	int error;

	s = arg1;
	sbuf_new_for_sysctl(&sb, NULL, 128, req);
	sx_slock(&livepatch_lock);
	for (i = n = 0; !s->file->dying && i < s->file->ndata; i++) {
		d = &s->file->data[i];
		if (d->set == s)
			sbuf_printf(&sb, "%s%s+%zu:%zu=%s", n++ == 0 ? "" :
			    " ", d->md->sym, d->md->off, d->md->size,
			    d->addr == 0 ? "pending" : d->on ? "new" : "old");
	}
	sx_sunlock(&livepatch_lock);
	error = sbuf_finish(&sb);
	sbuf_delete(&sb);
	return (error);
}

/* Functions of the set whose module is not loaded. */
static int
livepatch_sysctl_pending(SYSCTL_HANDLER_ARGS)
{
	struct livepatch_set *s;
	size_t i;
	int n;

	s = arg1;
	n = 0;
	sx_slock(&livepatch_lock);
	for (i = 0; !s->file->dying && i < s->nfuncs; i++)
		n += s->funcs[i].old_addr == 0;
	sx_sunlock(&livepatch_lock);
	return (sysctl_handle_int(oidp, &n, 0, req));
}

static int
livepatch_sysctl_trampolines(SYSCTL_HANDLER_ARGS)
{
	struct livepatch_file *f;
	struct livepatch_set *s;
	struct livepatch_func *fn;
	struct sbuf sb;
	size_t i, j;
	int error;

	sbuf_new_for_sysctl(&sb, NULL, 256, req);
	sbuf_putc(&sb, '\n');
	sx_slock(&livepatch_lock);
	TAILQ_FOREACH(f, &livepatch_files, link) {
		for (i = 0; i < f->nsets; i++) {
			s = &f->sets[i];
			if (!s->enabled)
				continue;
			for (j = 0; j < s->nfuncs; j++) {
				fn = &s->funcs[j];
				if (fn->old_addr == 0)
					continue;
				sbuf_printf(&sb, "%s:%d %#jx -> %#jx (%s)\n",
				    fn->name, fn->sympos,
				    (uintmax_t)fn->old_addr,
				    (uintmax_t)fn->new_addr, s->name);
			}
		}
	}
	sx_sunlock(&livepatch_lock);
	error = sbuf_finish(&sb);
	sbuf_delete(&sb);
	return (error);
}
SYSCTL_PROC(_kern_patch, OID_AUTO, trampolines,
    CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, 0,
    livepatch_sysctl_trampolines, "A", "Enabled redirections");

/*
 * Registration: once the module is fully loaded, its sets appear under
 * kern.patch.
 */
static void
livepatch_register(struct livepatch_file *f)
{
	struct livepatch_set *s;
	struct sysctl_oid *node;
	size_t i;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	if (f->registered || f->dying || !f->linked)
		return;
	sysctl_ctx_init(&f->ctx);
	for (i = 0; i < f->nsets; i++) {
		s = &f->sets[i];
		node = SYSCTL_ADD_NODE(&f->ctx,
		    SYSCTL_STATIC_CHILDREN(_kern_patch), OID_AUTO, s->name,
		    CTLFLAG_RD | CTLFLAG_MPSAFE, NULL, "Live patch set");
		if (node == NULL) {
			printf("livepatch: %s: cannot add kern.patch.%s\n",
			    f->lf->filename, s->name);
			continue;
		}
		SYSCTL_ADD_PROC(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "enable", CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, s, 0,
		    livepatch_sysctl_enable, "I",
		    "Redirect the functions of the set (1) or restore them (0)");
		SYSCTL_ADD_PROC(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "syms", CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, s, 0,
		    livepatch_sysctl_syms, "A", "Functions replaced (name:sympos)");
		SYSCTL_ADD_PROC(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "data", CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE, s, 0,
		    livepatch_sysctl_data, "A",
		    "Static data changed (object+offset:size=new, old or "
		    "pending)");
		SYSCTL_ADD_STRING(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "file", CTLFLAG_RD | CTLFLAG_MPSAFE, f->lf->filename, 0,
		    "Module that holds the set");
		SYSCTL_ADD_PROC(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "pending", CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_MPSAFE, s, 0,
		    livepatch_sysctl_pending, "I",
		    "Functions that wait for their module to be loaded");
		SYSCTL_ADD_INT(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "replace", CTLFLAG_RD | CTLFLAG_MPSAFE, &s->replace, 0,
		    "Enabling the set disables other enabled sets");
		SYSCTL_ADD_PROC(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "replaces", CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE,
		    s, 0, livepatch_sysctl_replaces, "A",
		    "Sets that enabling the set disables (*: every one)");
		SYSCTL_ADD_PROC(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "states", CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_MPSAFE,
		    s, 0, livepatch_sysctl_states, "A",
		    "What the set does beside its functions: names and versions");
		SYSCTL_ADD_INT(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "per_thread", CTLFLAG_RD | CTLFLAG_MPSAFE, &s->perthread,
		    0, "The set is switched thread by thread");
		SYSCTL_ADD_PROC(&f->ctx, SYSCTL_CHILDREN(node), OID_AUTO,
		    "transition", CTLTYPE_INT | CTLFLAG_RD | CTLFLAG_MPSAFE,
		    s, 0, livepatch_sysctl_set_transition, "I",
		    "A switch of the set thread by thread is under way");
	}
	f->registered = true;
}

static void
livepatch_kld_load(void *arg __unused, linker_file_t lf)
{
	struct livepatch_file *f;

	sx_xlock(&livepatch_lock);
	f = livepatch_file_find(lf);
	if (f != NULL)
		livepatch_register(f);
	sx_xunlock(&livepatch_lock);
}

/* The modules in a file. */
static u_int
livepatch_modules(linker_file_t lf)
{
	module_t mod;
	u_int n;

	n = 0;
	MOD_SLOCK;
	for (mod = TAILQ_FIRST(&lf->modules); mod != NULL;
	    mod = module_getfnext(mod))
		n++;
	MOD_SUNLOCK;
	return (n);
}

/*
 * The work of livepatch_left(): is every thread outside the ranges?  Then
 * nothing leads to the methods of the patch but what a class remembers.
 */
static int
livepatch_rv_left(struct livepatch_rv *rv)
{
	size_t i;
	int error;

	error = livepatch_threads(rv, livepatch_check_td);
	for (i = 0; error == 0 && i < rv->given->ndata; i++)
		livepatch_kobj_forget(&rv->given->data[i]);
	return (error);
}

/*
 * No set of f is enabled, but its data has led into the patch: has every
 * thread left it?  A thread can have read the address before the data was
 * changed back and go there after that, when it was in none of the patch's
 * code, or have got there since.  So the threads are looked at once more
 * before the memory goes, for that address, too, in the registers that an
 * interrupt or a switch has saved and in every word of a stack: one that
 * is left over keeps the module, not a switch.
 */
static int
livepatch_left(const struct livepatch_file *f, uintptr_t self_sp)
{
	struct livepatch_range ranges[LIVEPATCH_RANGES(1)];
	struct livepatch_rv *rv;
	int error;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	if (!f->given)
		return (0);
	memset(ranges, 0, sizeof(ranges));
	rv = malloc(sizeof(*rv), M_LIVEPATCH, M_WAITOK | M_ZERO);
	rv->work = livepatch_rv_left;
	rv->given = f;
	rv->nomark = livepatch_tr != NULL;
	rv->self_td = curthread;
	rv->self_sp = self_sp;
	rv->ranges = ranges;
	livepatch_range_module(ranges, &rv->nranges, f);
	error = livepatch_rendezvous_tries(rv);
	if (error != 0) {
		if (error == EBUSY)
			printf("livepatch: %s: thread %d (pid %d, %s) may "
			    "still use %s of it (%#jx); try again later\n",
			    f->lf->filename, rv->busy.tid, rv->busy.pid,
			    rv->busy.comm, rv->busy.what,
			    (uintmax_t)rv->busy.addr);
		else
			printf("livepatch: %s: process %d (%s) kept %s\n",
			    f->lf->filename, rv->busy.pid, rv->busy.comm,
			    rv->busy.what);
		error = EBUSY;
	}
	free(rv, M_LIVEPATCH);
	return (error);
}

/*
 * The first handler to run: DTrace takes the probes of a file away in its
 * own, and does not give them back when a later one refuses the unload.
 * sdt forgets the sites in the file then, without turning them off, and a
 * site that is on in the code of an enabled patch would call a probe that
 * is disabled later.
 */
static void
livepatch_kld_unload_try(void *arg __unused, linker_file_t lf, int *error)
{
	struct livepatch_file *f, *o;
	size_t i;
	u_int n;

	if (*error != 0)
		return;
	n = livepatch_modules(lf);
	sx_xlock(&livepatch_lock);
	f = livepatch_file_find(lf);
	for (i = 0; f != NULL && i < f->nsets; i++) {
		if (f->sets[i].enabled) {
			printf("livepatch: %s: set %s is enabled; "
			    "disable kern.patch.%s.enable first\n",
			    lf->filename, f->sets[i].name, f->sets[i].name);
			*error = EBUSY;
			break;
		}
	}
	/* A switch thread by thread keeps its patches and their modules. */
	if (f != NULL && *error == 0 && livepatch_tr_concerns(f)) {
		printf("livepatch: %s: set %s is being switched\n",
		    lf->filename, livepatch_tr->set->name);
		*error = EBUSY;
	}
	TAILQ_FOREACH(o, &livepatch_files, link) {
		for (i = 0; f == NULL && *error == 0 && i < o->ntargets; i++) {
			if (o->targets[i].lf != lf || !livepatch_tr_concerns(o))
				continue;
			printf("livepatch: %s stays while set %s, which "
			    "changes it, is being switched\n", lf->filename,
			    livepatch_tr->set->name);
			*error = EBUSY;
		}
	}
	if (f != NULL && *error == 0 && !f->dying)
		*error = livepatch_left(f,
		    (uintptr_t)__builtin_frame_address(0));
	/* No set of it is enabled from here on (livepatch_link_stays()). */
	if (f != NULL && *error == 0 && !f->dying) {
		f->dying = true;
		f->nmodules = n;
	}
	sx_xunlock(&livepatch_lock);
}

/*
 * A module that was to be unloaded stays.  The sets of a patch can be used
 * again, unless a module in its file is gone already: what is left of the
 * file may need that one.  sdt may have forgotten the sites in the file:
 * those are turned off for good.
 */
void
livepatch_link_stays(linker_file_t lf)
{
	struct livepatch_file *f;
	u_int n;

	n = livepatch_modules(lf);
	sx_xlock(&livepatch_lock);
	f = livepatch_file_find(lf);
	if (f != NULL && f->dying && f->nmodules == n) {
		f->dying = false;
		if (livepatch_sites_forgotten(f)) {
			(void)livepatch_rv_simple(livepatch_rv_silence, f,
			    NULL, NULL, NULL);
			printf("livepatch: %s stays loaded; the SDT probes "
			    "in its code are silent until it is loaded "
			    "again\n", lf->filename);
		}
	}
	sx_xunlock(&livepatch_lock);
}

static void	livepatch_shadow_unload(linker_file_t lf);

/*
 * The fail points that a patch brought (fail(9)) go with it.  kern_fail.c
 * keeps each setting in a list, with a pointer to its fail point, until a
 * later request of any fail point finds that it is not in use any more:
 * one that is still set would be looked up in memory that is gone, and
 * fail_point_destroy() alone leaves it there.  Their sysctls, which lead
 * to them, are not registered any more, and no thread is in the code.
 * kpatch-build looks for the name of this function in a kernel.
 */
static __noinline void
livepatch_fail_points_gone(linker_file_t lf)
{
	struct fail_point *fp;
	struct sysctl_oid **start, **stop, **oidp;

	if (linker_file_lookup_set(lf, "sysctl_set", &start, &stop, NULL) != 0)
		return;
	for (oidp = start; oidp < stop; oidp++) {
		if ((*oidp)->oid_handler != fail_point_sysctl)
			continue;
		fp = (*oidp)->oid_arg1;
		fp->fp_setting = NULL;
		fail_point_destroy(fp);
	}
}

void
livepatch_link_unload(linker_file_t lf)
{
	struct livepatch_file *f;
	struct livepatch_mod *m;
	size_t i;

	livepatch_shadow_unload(lf);
	/* Nothing waits to be written into text that is going away. */
	text_deferred_forget((uintptr_t)lf->address,
	    (uintptr_t)lf->address + lf->size);
	/* The objects in the file's own data go with it. */
	LIVEPATCH_MEMORY_FREED(lf->address, lf->size);
	sx_xlock(&livepatch_lock);
	livepatch_members_left(lf);
	m = livepatch_mod_find(lf);
	if (m != NULL)
		TAILQ_REMOVE(&livepatch_mods, m, link);
	f = livepatch_file_find(lf);
	if (f != NULL) {
		for (i = 0; i < f->nsets; i++) {
			if (f->sets[i].enabled)
				panic("livepatch: %s unloaded with set %s "
				    "enabled", lf->filename, f->sets[i].name);
		}
		if (livepatch_tr_concerns(f))
			panic("livepatch: %s unloaded while set %s is being "
			    "switched", lf->filename, livepatch_tr->set->name);
		f->dying = true;
		spinlock_enter();
		TAILQ_REMOVE(&livepatch_files, f, link);
		spinlock_exit();
	} else
		livepatch_going(lf);
	sx_xunlock(&livepatch_lock);
	free(m, M_LIVEPATCH_MOD);
	if (f == NULL)
		return;
	/* Waits for running handlers, which take the lock. */
	if (f->registered)
		sysctl_ctx_free(&f->ctx);
	/* Without its relocations the set leads nowhere yet. */
	if (f->linked)
		livepatch_fail_points_gone(lf);
	livepatch_file_free(f);
}

static int
livepatch_preloaded(linker_file_t lf, void *arg __unused)
{
	livepatch_kld_load(NULL, lf);
	return (0);
}

static void
livepatch_init(void *arg __unused)
{
	EVENTHANDLER_REGISTER(kld_load, livepatch_kld_load, NULL,
	    EVENTHANDLER_PRI_ANY);
	EVENTHANDLER_REGISTER(kld_unload_try, livepatch_kld_unload_try, NULL,
	    EVENTHANDLER_PRI_FIRST);
#if defined(KDTRACE_HOOKS) && defined(_SDT_TRACEPOINT_SET)
	text_write_seen = livepatch_write_seen;
#endif
	/* Modules loaded by the boot loader. */
	linker_file_foreach(livepatch_preloaded, NULL);
}
SYSINIT(livepatch, SI_SUB_KLD, SI_ORDER_ANY, livepatch_init, NULL);

/*
 * Shadow variables (<sys/livepatch.h>).  A hash of the object's address
 * finds the chain; a spin mutex guards the chains, so that patched code
 * can look a variable up wherever it runs.  Memory is allocated and freed
 * outside the mutex.
 *
 * The variables of an id that is followed go with their objects.  While
 * any id is followed the allocators report every address they are given
 * back (LIVEPATCH_OBJECT_FREED()); livepatch_shadow_object_freed() reads
 * the head of the address's chain without the mutex first, so that a free
 * costs a few reads as long as no variable hashes there.
 *
 * The table fits the number of variables.  With LIVEPATCH_SHADOW_LOAD of
 * them a chain on average a table with LIVEPATCH_SHADOW_GROW times the
 * chains is made; with fewer variables than one for every
 * LIVEPATCH_SHADOW_SPARSE chains, one with LIVEPATCH_SHADOW_GROW, or a
 * power of it, times fewer chains, never fewer than LIVEPATCH_SHADOW_HASH.
 * Every call that takes the mutex anyway moves a few chains of the old
 * table over (livepatch_shadow_step()), so that nobody holds the mutex
 * for the whole of it.  Until the last chain is moved the old table is
 * the one a free reads, and three rules keep that read right:
 *
 * - A chain that was moved has LIVEPATCH_SHADOW_MOVED for its head, never
 *   NULL, from the first instant: the free takes the mutex and is led to
 *   the new table.
 * - A new variable goes into the old table's chain as long as that chain
 *   was not moved.
 * - A free reads the pointer to the table and the head in a critical
 *   section, and a table that is done with is freed only after every CPU
 *   has been seen outside one (livepatch_shadow_reap()): until then a
 *   free that read the pointer before the table was done with may still
 *   read one of its heads, and all of them say "moved".  The calls that
 *   may sleep free such tables; the others leave them on a list.
 *
 * The members that a patch adds to a structure (livepatch_member_ref())
 * are variables of a second kind, in the same table: a member's object
 * can lie anywhere inside the memory that is freed, so its chain is that
 * of the LIVEPATCH_MEMBER_GRAIN bytes its object begins in, and a free
 * looks at the chains of all the memory it is given
 * (livepatch_members_gone()).
 */
static MALLOC_DEFINE(M_LIVEPATCH_SHADOW, "livepatch_shadow",
    "Shadow variables of kernel live patches");
/* Of its own: "livepatch_shadow" counts the variables and nothing else. */
static MALLOC_DEFINE(M_LIVEPATCH_SHTAB, "livepatch_shtab",
    "Hash tables of the shadow variables of kernel live patches");

#define	LIVEPATCH_SHADOW_HASH	1024	/* chains at first; a power of 2 */
#define	LIVEPATCH_SHADOW_HASH_MAX (1UL << 20)	/* and at most */
#define	LIVEPATCH_SHADOW_GROW	4	/* times the chains in the next table */
#define	LIVEPATCH_SHADOW_LOAD	2	/* variables a chain that ask for it */
#define	LIVEPATCH_SHADOW_SPARSE	32	/* chains a variable that ask for fewer */
#define	LIVEPATCH_SHADOW_STEP	8	/* chains a call moves on its way */
#define	LIVEPATCH_SHADOW_PIECE	4096	/* chains in one hold of the mutex */
#define	LIVEPATCH_MEMBER_GRAIN	1024UL	/* bytes whose objects share one */
#define	LIVEPATCH_MEMBER_BATCH	64	/* chains a free reads at a time */
#define	LIVEPATCH_MEMBER_SPARES	64	/* records kept for each member */

/* An id whose variables are freed with their objects. */
struct livepatch_shadow_follow {
	LIST_ENTRY(livepatch_shadow_follow) link;
	uintptr_t	id;
	livepatch_shadow_dtor_t *dtor;
	u_int		running;	/* variables on their way out */
};

/*
 * A variable, or the link of a variable whose object lies inside memory
 * that begins elsewhere (livepatch_shadow_within()): the link is in the
 * chain of that address, which is what a free reports, and has no data.
 * A variable and its link point at each other, and leave the table
 * together (livepatch_shadow_take()).  A member has no link: it is in
 * the chain of the place its object begins in.
 */
struct livepatch_shadow {
	LIST_ENTRY(livepatch_shadow) link;
	const void	*obj;		/* of a link: where the memory begins */
	uintptr_t	id;
	struct livepatch_shadow *other;	/* its link; of a link, its variable */
	struct livepatch_shadow_follow *fl;	/* once its object is freed */
	bool		islink;
	bool		member;		/* livepatch_member_ref() */
	char		data[] __aligned(sizeof(uintmax_t) * 2);
};
LIST_HEAD(livepatch_shadow_head, livepatch_shadow);

struct livepatch_shadow_table {
	struct livepatch_shadow_head *heads;
	u_long		mask;		/* chains - 1 */
	struct livepatch_shadow_table *older;	/* on the list of the done */
};

/* The head of a chain whose variables are in the next table. */
#define	LIVEPATCH_SHADOW_MOVED	((struct livepatch_shadow *)(uintptr_t)1)

static struct livepatch_shadow_head livepatch_shadows[LIVEPATCH_SHADOW_HASH];
static struct livepatch_shadow_table livepatch_shadow_first = {
	.heads = livepatch_shadows,
	.mask = LIVEPATCH_SHADOW_HASH - 1,
};
/* The table a free reads; the one that is being filled, if any. */
static struct livepatch_shadow_table *livepatch_shadow_tab =
    &livepatch_shadow_first;
static struct livepatch_shadow_table *livepatch_shadow_next;
static u_long livepatch_shadow_moved;	/* chains that are in it already */
static u_long livepatch_shadow_chains = LIVEPATCH_SHADOW_HASH;
/* Tables a free may still read, for livepatch_shadow_reap(). */
static struct livepatch_shadow_table *livepatch_shadow_done;
/* Tables begun: a walk that lets go of the mutex sees whether one was. */
static u_long livepatch_shadow_gen;
static LIST_HEAD(, livepatch_shadow_follow) livepatch_shadow_follows =
    LIST_HEAD_INITIALIZER(livepatch_shadow_follows);
static struct mtx livepatch_shadow_mtx;
MTX_SYSINIT(livepatch_shadow, &livepatch_shadow_mtx, "livepatch shadow",
    MTX_SPIN);
static u_int livepatch_shadow_count;
static u_int livepatch_shadow_links;
u_int __read_mostly livepatch_shadow_followed;
static u_long livepatch_shadow_freed;
/*
 * The records of variables that went with a page
 * (livepatch_shadow_page_freed()).  They wait here for a call that may
 * sleep (livepatch_shadow_reap()).
 */
static struct livepatch_shadow_head livepatch_shadow_late =
    LIST_HEAD_INITIALIZER(livepatch_shadow_late);
static u_int livepatch_shadow_nlate;

SYSCTL_UINT(_kern_patch, OID_AUTO, shadow_count, CTLFLAG_RD,
    &livepatch_shadow_count, 0, "Shadow variables in use");
SYSCTL_UINT(_kern_patch, OID_AUTO, shadow_within, CTLFLAG_RD,
    &livepatch_shadow_links, 0,
    "Shadow variables that go with the memory their object is inside of");
SYSCTL_ULONG(_kern_patch, OID_AUTO, shadow_chains, CTLFLAG_RD,
    &livepatch_shadow_chains, 0,
    "Chains of the hash table of the shadow variables");
SYSCTL_UINT(_kern_patch, OID_AUTO, shadow_followed, CTLFLAG_RD,
    &livepatch_shadow_followed, 0,
    "Ids of shadow variables that are freed with their objects");
SYSCTL_ULONG(_kern_patch, OID_AUTO, shadow_freed, CTLFLAG_RD,
    &livepatch_shadow_freed, 0, "Shadow variables freed with their objects");
SYSCTL_UINT(_kern_patch, OID_AUTO, shadow_late, CTLFLAG_RD,
    &livepatch_shadow_nlate, 0,
    "Records of shadow variables freed with their objects that wait to be "
    "given back");

static uintptr_t
livepatch_shadow_hash(const void *obj)
{
	/*
	 * Objects are aligned and of a few sizes, so their addresses differ
	 * in some of the bits only.  The upper half of the product with an
	 * odd constant depends on all of them.
	 */
	return (((uintptr_t)obj * 0x9e3779b97f4a7c15UL) >> 32);
}

/* The address whose chain a member of an object is in. */
static const void *
livepatch_member_place(const void *obj)
{
	return ((const void *)((uintptr_t)obj & ~(LIVEPATCH_MEMBER_GRAIN - 1)));
}

/* The same for any record. */
static const void *
livepatch_shadow_place(const struct livepatch_shadow *sh)
{
	return (sh->member ? livepatch_member_place(sh->obj) : sh->obj);
}

/* The chain of an object's variables: where they are, and where one goes. */
static struct livepatch_shadow_head *
livepatch_shadow_chain(const void *obj)
{
	struct livepatch_shadow_table *t;
	struct livepatch_shadow_head *head;
	uintptr_t h;

	mtx_assert(&livepatch_shadow_mtx, MA_OWNED);
	h = livepatch_shadow_hash(obj);
	t = livepatch_shadow_tab;
	head = &t->heads[h & t->mask];
	if (LIST_FIRST(head) == LIVEPATCH_SHADOW_MOVED) {
		t = livepatch_shadow_next;
		head = &t->heads[h & t->mask];
	}
	return (head);
}

/*
 * Move up to n chains to the table that is being filled.  With the last
 * one that table becomes the one a free reads.
 */
static void
livepatch_shadow_step(u_long n)
{
	struct livepatch_shadow_table *t, *nt;
	struct livepatch_shadow_head *head;
	struct livepatch_shadow *sh, *next;

	mtx_assert(&livepatch_shadow_mtx, MA_OWNED);
	nt = livepatch_shadow_next;
	if (nt == NULL)
		return;
	t = livepatch_shadow_tab;
	for (; n != 0 && livepatch_shadow_moved <= t->mask; n--) {
		head = &t->heads[livepatch_shadow_moved++];
		sh = LIST_FIRST(head);
		/* In one store: a free must not find the head empty. */
		atomic_store_ptr(&LIST_FIRST(head), LIVEPATCH_SHADOW_MOVED);
		for (; sh != NULL; sh = next) {
			next = LIST_NEXT(sh, link);
			LIST_INSERT_HEAD(&nt->heads[livepatch_shadow_hash(
			    livepatch_shadow_place(sh)) & nt->mask], sh, link);
		}
	}
	if (livepatch_shadow_moved <= t->mask)
		return;
	atomic_store_rel_ptr((uintptr_t *)&livepatch_shadow_tab,
	    (uintptr_t)nt);
	livepatch_shadow_next = NULL;
	livepatch_shadow_moved = 0;
	/* The first table is not allocated. */
	if (t != &livepatch_shadow_first) {
		t->older = livepatch_shadow_done;
		livepatch_shadow_done = t;
	}
}

/* What every call does that takes the mutex for one object. */
static void
livepatch_shadow_lock(void)
{
	mtx_lock_spin(&livepatch_shadow_mtx);
	livepatch_shadow_step(LIVEPATCH_SHADOW_STEP);
}

/*
 * The chains for n variables and links in a table that has these: more
 * when they are many, fewer when they are few, else as many.
 */
static u_long
livepatch_shadow_fit(u_long n, u_long chains)
{
	if (n >= chains * LIVEPATCH_SHADOW_LOAD)
		return (chains < LIVEPATCH_SHADOW_HASH_MAX ?
		    chains * LIVEPATCH_SHADOW_GROW : chains);
	while (chains > LIVEPATCH_SHADOW_HASH &&
	    n * LIVEPATCH_SHADOW_SPARSE < chains)
		chains /= LIVEPATCH_SHADOW_GROW;
	return (chains);
}

/*
 * A table that fits the variables better, when none is being filled;
 * else NULL.  Read without the mutex: livepatch_shadow_begin() looks
 * again.
 */
static struct livepatch_shadow_table *
livepatch_shadow_resized(int mflags)
{
	struct livepatch_shadow_table *nt;
	u_long chains, fit;

	chains = livepatch_shadow_chains;
	fit = livepatch_shadow_fit(livepatch_shadow_count +
	    livepatch_shadow_links, chains);
	if (fit == chains || livepatch_shadow_next != NULL)
		return (NULL);
	nt = malloc(sizeof(*nt) + fit * sizeof(nt->heads[0]),
	    M_LIVEPATCH_SHTAB, mflags | M_ZERO);
	if (nt == NULL)
		return (NULL);
	nt->heads = (struct livepatch_shadow_head *)(nt + 1);
	nt->mask = fit - 1;
	return (nt);
}

/*
 * Put in a table of livepatch_shadow_resized() as the one to fill, if it
 * still fits and none is being filled; else the caller frees it.
 */
static bool
livepatch_shadow_begin(struct livepatch_shadow_table *nt)
{
	mtx_assert(&livepatch_shadow_mtx, MA_OWNED);
	if (nt == NULL || livepatch_shadow_next != NULL ||
	    livepatch_shadow_fit(livepatch_shadow_count +
	    livepatch_shadow_links, livepatch_shadow_chains) != nt->mask + 1)
		return (false);
	livepatch_shadow_next = nt;
	livepatch_shadow_chains = nt->mask + 1;
	livepatch_shadow_gen++;
	return (true);
}

/* A table that fits better, begun if it still does: whether one was. */
static bool
livepatch_shadow_try(int mflags)
{
	struct livepatch_shadow_table *nt;
	bool begun;

	nt = livepatch_shadow_resized(mflags);
	if (nt == NULL)
		return (false);
	livepatch_shadow_lock();
	begun = livepatch_shadow_begin(nt);
	mtx_unlock_spin(&livepatch_shadow_mtx);
	if (!begun)
		free(nt, M_LIVEPATCH_SHTAB);
	return (begun);
}

static void	livepatch_shadow_release(struct livepatch_shadow *sh);

/*
 * Free the tables that are done with.  None of them is the one a free
 * reads any more, but a free may have read the pointer to one just
 * before, and still read one of its heads: it does both in a critical
 * section (livepatch_shadow_object_freed()).  A fence on every CPU makes
 * that section seen, and quiesce_all_critical() waits for its end, the
 * way lock profiling frees its records (subr_lock.c).  The records that
 * wait in livepatch_shadow_late go first.  For the calls that may sleep;
 * it costs two reads when there is nothing to free.
 */
static void
livepatch_shadow_reap(void)
{
	struct livepatch_shadow_table *t, *older;
	struct livepatch_shadow_head late;
	struct livepatch_shadow *sh, *next;

	if (atomic_load_int(&livepatch_shadow_nlate) != 0) {
		LIST_INIT(&late);
		mtx_lock_spin(&livepatch_shadow_mtx);
		LIST_SWAP(&late, &livepatch_shadow_late, livepatch_shadow,
		    link);
		livepatch_shadow_nlate = 0;
		mtx_unlock_spin(&livepatch_shadow_mtx);
		LIST_FOREACH_SAFE(sh, &late, link, next)
			livepatch_shadow_release(sh);
	}
	if (atomic_load_ptr(&livepatch_shadow_done) == NULL)
		return;
	mtx_lock_spin(&livepatch_shadow_mtx);
	t = livepatch_shadow_done;
	livepatch_shadow_done = NULL;
	mtx_unlock_spin(&livepatch_shadow_mtx);
	if (t == NULL)
		return;
	cpus_fence_seq_cst();
	quiesce_all_critical();
	for (; t != NULL; t = older) {
		older = t->older;
		free(t, M_LIVEPATCH_SHTAB);
	}
}

/* The table being filled, if any, filled here, a piece at a time. */
static void
livepatch_shadow_finish(void)
{
	mtx_lock_spin(&livepatch_shadow_mtx);
	while (livepatch_shadow_next != NULL) {
		livepatch_shadow_step(LIVEPATCH_SHADOW_PIECE);
		mtx_unlock_spin(&livepatch_shadow_mtx);
		mtx_lock_spin(&livepatch_shadow_mtx);
	}
	mtx_unlock_spin(&livepatch_shadow_mtx);
}

/*
 * After many variables went: a table that fits what is left, moved
 * here, and the tables that are done with freed.  For the calls that may
 * sleep; a table that cannot be had without waiting is done without.
 */
static void
livepatch_shadow_settle(void)
{
	livepatch_shadow_finish();
	if (livepatch_shadow_try(M_NOWAIT))
		livepatch_shadow_finish();
	livepatch_shadow_reap();
}

static struct livepatch_shadow *
livepatch_shadow_find(const void *obj, uintptr_t id)
{
	struct livepatch_shadow *sh;

	mtx_assert(&livepatch_shadow_mtx, MA_OWNED);
	LIST_FOREACH(sh, livepatch_shadow_chain(obj), link) {
		if (sh->obj == obj && sh->id == id && !sh->islink &&
		    !sh->member)
			return (sh);
	}
	return (NULL);
}

/*
 * Take a variable out of the table with its link, if it has one, or a
 * link with its variable: the variable, whose link (sh->other) goes with
 * it.  Their memory is freed by livepatch_shadow_release(), without the
 * mutex.
 */
static struct livepatch_shadow *
livepatch_shadow_take(struct livepatch_shadow *sh)
{
	mtx_assert(&livepatch_shadow_mtx, MA_OWNED);
	if (sh->islink)
		sh = sh->other;
	LIST_REMOVE(sh, link);
	livepatch_shadow_count--;
	if (sh->other != NULL) {
		LIST_REMOVE(sh->other, link);
		livepatch_shadow_links--;
	}
	return (sh);
}

/*
 * The one after sh in its chain once livepatch_shadow_take(sh) is done:
 * the next but one when the next is its partner, which goes too.
 */
static struct livepatch_shadow *
livepatch_shadow_after(struct livepatch_shadow *sh)
{
	struct livepatch_shadow *next;

	next = LIST_NEXT(sh, link);
	if (next != NULL && next == sh->other)
		next = LIST_NEXT(next, link);
	return (next);
}

static void
livepatch_shadow_release(struct livepatch_shadow *sh)
{
	free(sh->other, M_LIVEPATCH_SHADOW);
	free(sh, M_LIVEPATCH_SHADOW);
}

static struct livepatch_shadow_follow *
livepatch_shadow_follow_find(uintptr_t id)
{
	struct livepatch_shadow_follow *fl;

	mtx_assert(&livepatch_shadow_mtx, MA_OWNED);
	LIST_FOREACH(fl, &livepatch_shadow_follows, link) {
		if (fl->id == id)
			return (fl);
	}
	return (NULL);
}

/*
 * The end of a record that is out of the list: no free can find it any
 * more, but one that did may still be in its destructor.
 */
static void
livepatch_shadow_follow_end(struct livepatch_shadow_follow *fl)
{
	mtx_lock_spin(&livepatch_shadow_mtx);
	while (fl->running != 0) {
		mtx_unlock_spin(&livepatch_shadow_mtx);
		pause("lpshdw", 1);
		mtx_lock_spin(&livepatch_shadow_mtx);
	}
	mtx_unlock_spin(&livepatch_shadow_mtx);
	free(fl, M_LIVEPATCH_SHADOW);
}

void
livepatch_shadow_follow(uintptr_t id, livepatch_shadow_dtor_t *dtor)
{
	struct livepatch_shadow_follow *fl, *old;

	fl = malloc(sizeof(*fl), M_LIVEPATCH_SHADOW, M_WAITOK | M_ZERO);
	fl->id = id;
	fl->dtor = dtor;
	/* A second call replaces the destructor, with no gap between. */
	mtx_lock_spin(&livepatch_shadow_mtx);
	old = livepatch_shadow_follow_find(id);
	if (old != NULL)
		LIST_REMOVE(old, link);
	else
		livepatch_shadow_followed++;
	LIST_INSERT_HEAD(&livepatch_shadow_follows, fl, link);
	mtx_unlock_spin(&livepatch_shadow_mtx);
	if (old != NULL)
		livepatch_shadow_follow_end(old);
	livepatch_shadow_reap();
}

void
livepatch_shadow_unfollow(uintptr_t id)
{
	struct livepatch_shadow_follow *fl;

	mtx_lock_spin(&livepatch_shadow_mtx);
	fl = livepatch_shadow_follow_find(id);
	if (fl != NULL) {
		LIST_REMOVE(fl, link);
		livepatch_shadow_followed--;
	}
	mtx_unlock_spin(&livepatch_shadow_mtx);
	if (fl != NULL)
		livepatch_shadow_follow_end(fl);
	livepatch_shadow_reap();
}

/*
 * A file is unloaded: the destructors in it must not be called again.
 * Their ids are followed no longer (a set that was replaced leaves this
 * way, without its hooks); the variables stay for whoever took them over.
 */
static void
livepatch_shadow_unload(linker_file_t lf)
{
	LIST_HEAD(, livepatch_shadow_follow) gone;
	struct livepatch_shadow_follow *fl, *next;

	LIST_INIT(&gone);
	mtx_lock_spin(&livepatch_shadow_mtx);
	LIST_FOREACH_SAFE(fl, &livepatch_shadow_follows, link, next) {
		if (fl->dtor == NULL || !livepatch_in_file(lf,
		    (const void *)(uintptr_t)fl->dtor, 1))
			continue;
		LIST_REMOVE(fl, link);
		LIST_INSERT_HEAD(&gone, fl, link);
		livepatch_shadow_followed--;
	}
	mtx_unlock_spin(&livepatch_shadow_mtx);
	LIST_FOREACH_SAFE(fl, &gone, link, next) {
		printf("livepatch: %s: shadow variables %#jx are no longer "
		    "freed with their objects\n", lf->filename,
		    (uintmax_t)fl->id);
		livepatch_shadow_follow_end(fl);
	}
	livepatch_shadow_reap();
}

/*
 * The memory at obj is being given back.  Called by the allocators for
 * every free while an id is followed, so the common case, no variable at
 * this hash, takes no lock.  A variable that an id's following covers is
 * freed here, after its destructor; one made for the object while it is
 * freed is the patch's mistake, with or without the unlocked read.  The
 * record of the variable is given back here too, or, when late, put into
 * livepatch_shadow_late.
 */
static __always_inline void
livepatch_shadow_gone(const void *obj, bool late)
{
	struct livepatch_shadow_table *t;
	struct livepatch_shadow_head *head, gone;
	struct livepatch_shadow *sh, *next;
	struct livepatch_shadow_follow *fl;

	/* livepatch_shadow_reap() frees no table under these two reads. */
	critical_enter();
	t = (struct livepatch_shadow_table *)atomic_load_ptr(
	    &livepatch_shadow_tab);
	sh = atomic_load_ptr(&LIST_FIRST(&t->heads[livepatch_shadow_hash(obj) &
	    t->mask]));
	/* Paired with cpus_fence_seq_cst() there. */
	atomic_thread_fence_rel();
	critical_exit();
	if (sh == NULL)
		return;
	LIST_INIT(&gone);
	livepatch_shadow_lock();
	/*
	 * The table may be another by now, and the chain moved.  What goes
	 * is the variables of the object, and those of the links here: of
	 * objects inside this memory.
	 */
	head = livepatch_shadow_chain(obj);
	for (sh = LIST_FIRST(head); sh != NULL; sh = next) {
		next = LIST_NEXT(sh, link);
		if (sh->obj != obj || sh->member)
			continue;
		fl = livepatch_shadow_follow_find(sh->id);
		if (fl == NULL)
			continue;
		next = livepatch_shadow_after(sh);
		sh = livepatch_shadow_take(sh);
		LIST_INSERT_HEAD(&gone, sh, link);
		livepatch_shadow_freed++;
		/* Keeps the destructor's module until it has returned. */
		fl->running++;
		sh->fl = fl;
	}
	mtx_unlock_spin(&livepatch_shadow_mtx);
	LIST_FOREACH_SAFE(sh, &gone, link, next) {
		fl = sh->fl;
		if (fl->dtor != NULL)
			fl->dtor(__DECONST(void *, sh->obj), sh->data);
		mtx_lock_spin(&livepatch_shadow_mtx);
		fl->running--;
		if (late) {
			LIST_INSERT_HEAD(&livepatch_shadow_late, sh, link);
			livepatch_shadow_nlate++;
		}
		mtx_unlock_spin(&livepatch_shadow_mtx);
		/* Comes back here, and finds nothing at these addresses. */
		if (!late)
			livepatch_shadow_release(sh);
	}
}

void
livepatch_shadow_object_freed(const void *obj)
{

	/* free(NULL): a variable of the whole kernel goes with nothing. */
	if (obj != NULL)
		livepatch_shadow_gone(obj, false);
}

/*
 * A page is given back, known by its struct vm_page (vm_page_free_prep(),
 * vm_page.c.diff).  Its thread may hold the VM's locks: the lock of the
 * page's object, of kernel_object for a page of kmem_malloc(9).  free(9)
 * of a record larger than the zones of malloc(9) gives its pages back
 * with the lock of kernel_object, which does not recurse, and whose order
 * with the others this code cannot know; so the records of the variables
 * that go here wait for a call that may sleep, whatever the thread holds.
 */
void
livepatch_shadow_page_freed(const void *m)
{

	livepatch_shadow_gone(m, true);
}

void *
livepatch_shadow_get(const void *obj, uintptr_t id)
{
	struct livepatch_shadow *sh;

	livepatch_shadow_lock();
	sh = livepatch_shadow_find(obj, id);
	mtx_unlock_spin(&livepatch_shadow_mtx);
	return (sh != NULL ? sh->data : NULL);
}

static void *
livepatch_shadow_new(const void *obj, uintptr_t id, size_t size, int mflags,
    bool existing)
{
	struct livepatch_shadow_table *nt;
	struct livepatch_shadow *sh, *new;

	if (size > SIZE_MAX - sizeof(*new))
		return (NULL);
	new = malloc(sizeof(*new) + size, M_LIVEPATCH_SHADOW, mflags | M_ZERO);
	if (new == NULL)
		return (NULL);
	new->obj = obj;
	new->id = id;
	/* Without one the chains get longer, and nothing else. */
	nt = livepatch_shadow_resized(mflags);
	livepatch_shadow_lock();
	if (livepatch_shadow_begin(nt))
		nt = NULL;
	sh = livepatch_shadow_find(obj, id);
	if (sh == NULL) {
		LIST_INSERT_HEAD(livepatch_shadow_chain(obj), new, link);
		livepatch_shadow_count++;
	}
	mtx_unlock_spin(&livepatch_shadow_mtx);
	/* Somebody else made one meanwhile. */
	free(nt, M_LIVEPATCH_SHTAB);
	if ((mflags & M_WAITOK) != 0)
		livepatch_shadow_reap();
	if (sh == NULL)
		return (new->data);
	/* Somebody else was first. */
	free(new, M_LIVEPATCH_SHADOW);
	return (existing ? sh->data : NULL);
}

void *
livepatch_shadow_alloc(const void *obj, uintptr_t id, size_t size, int mflags)
{
	return (livepatch_shadow_new(obj, id, size, mflags, false));
}

void *
livepatch_shadow_get_or_alloc(const void *obj, uintptr_t id, size_t size,
    int mflags)
{
	void *data;

	data = livepatch_shadow_get(obj, id);
	if (data != NULL)
		return (data);
	return (livepatch_shadow_new(obj, id, size, mflags, true));
}

int
livepatch_shadow_within(const void *obj, uintptr_t id, const void *base,
    int mflags)
{
	struct livepatch_shadow_table *nt;
	struct livepatch_shadow *sh, *ln, *old;

	ln = NULL;
	if (base != obj) {
		ln = malloc(sizeof(*ln), M_LIVEPATCH_SHADOW, mflags | M_ZERO);
		if (ln == NULL)
			return (ENOMEM);
		ln->obj = base;
		ln->id = id;
		ln->islink = true;
	}
	nt = livepatch_shadow_resized(mflags);
	livepatch_shadow_lock();
	if (livepatch_shadow_begin(nt))
		nt = NULL;
	old = NULL;
	sh = livepatch_shadow_find(obj, id);
	if (sh != NULL) {
		/* A second call moves the link; one with obj as base drops it. */
		old = sh->other;
		if (old != NULL) {
			LIST_REMOVE(old, link);
			livepatch_shadow_links--;
		}
		sh->other = ln;
		if (ln != NULL) {
			ln->other = sh;
			LIST_INSERT_HEAD(livepatch_shadow_chain(base), ln, link);
			livepatch_shadow_links++;
		}
	}
	mtx_unlock_spin(&livepatch_shadow_mtx);
	free(nt, M_LIVEPATCH_SHTAB);
	if (sh == NULL) {
		free(ln, M_LIVEPATCH_SHADOW);
		return (ENOENT);
	}
	free(old, M_LIVEPATCH_SHADOW);
	if ((mflags & M_WAITOK) != 0)
		livepatch_shadow_reap();
	return (0);
}

void
livepatch_shadow_free(const void *obj, uintptr_t id,
    livepatch_shadow_dtor_t *dtor)
{
	struct livepatch_shadow *sh;

	livepatch_shadow_lock();
	sh = livepatch_shadow_find(obj, id);
	if (sh != NULL)
		(void)livepatch_shadow_take(sh);
	mtx_unlock_spin(&livepatch_shadow_mtx);
	if (sh == NULL)
		return;
	if (dtor != NULL)
		dtor(__DECONST(void *, sh->obj), sh->data);
	livepatch_shadow_release(sh);
	/* Fewer chains when they have become too many; it does not wait. */
	(void)livepatch_shadow_try(M_NOWAIT);
}

/*
 * Take the variables with an id, or a member's, out of the table, into
 * gone.  Called and left with the mutex held.
 */
static void
livepatch_shadow_sweep(uintptr_t id, bool member,
    struct livepatch_shadow_head *gone)
{
	struct livepatch_shadow_table *t;
	struct livepatch_shadow *sh, *next;
	u_long chains, end, gen, i;

	/*
	 * Every chain of one table, a piece at a time: between two pieces
	 * the mutex is given up, for the interrupts and for whoever waits
	 * for it.  A table that is being filled is filled first, and one
	 * that is begun between two pieces means another walk: a variable
	 * may have gone from a chain ahead to one that seems done, and the
	 * table walked may be freed once that one is filled.  That happens
	 * a few times in the life of a system.  The id is followed (a
	 * member kept) until the walk is over, so that an object freed
	 * meanwhile takes its variable along as before.
	 */
	for (;;) {
		while (livepatch_shadow_next != NULL) {
			livepatch_shadow_step(LIVEPATCH_SHADOW_PIECE);
			mtx_unlock_spin(&livepatch_shadow_mtx);
			mtx_lock_spin(&livepatch_shadow_mtx);
		}
		t = livepatch_shadow_tab;
		chains = t->mask + 1;
		gen = livepatch_shadow_gen;
		for (i = 0; i < chains && livepatch_shadow_gen == gen;) {
			end = MIN(i + LIVEPATCH_SHADOW_PIECE, chains);
			for (; i < end; i++) {
				for (sh = LIST_FIRST(&t->heads[i]); sh != NULL;
				    sh = next) {
					next = LIST_NEXT(sh, link);
					if (sh->id != id ||
					    sh->member != member)
						continue;
					next = livepatch_shadow_after(sh);
					sh = livepatch_shadow_take(sh);
					LIST_INSERT_HEAD(gone, sh, link);
				}
			}
			mtx_unlock_spin(&livepatch_shadow_mtx);
			mtx_lock_spin(&livepatch_shadow_mtx);
		}
		if (i == chains)
			break;
	}
}

void
livepatch_shadow_free_all(uintptr_t id, livepatch_shadow_dtor_t *dtor)
{
	struct livepatch_shadow_head gone;
	struct livepatch_shadow *sh, *next;
	struct livepatch_shadow_follow *fl;

	LIST_INIT(&gone);
	mtx_lock_spin(&livepatch_shadow_mtx);
	livepatch_shadow_sweep(id, false, &gone);
	/* The id is done with: nothing of it is left to follow. */
	fl = livepatch_shadow_follow_find(id);
	if (fl != NULL) {
		LIST_REMOVE(fl, link);
		livepatch_shadow_followed--;
	}
	mtx_unlock_spin(&livepatch_shadow_mtx);
	LIST_FOREACH_SAFE(sh, &gone, link, next) {
		if (dtor != NULL)
			dtor(__DECONST(void *, sh->obj), sh->data);
		livepatch_shadow_release(sh);
	}
	if (fl != NULL)
		livepatch_shadow_follow_end(fl);
	livepatch_shadow_settle();
}

/*
 * Members that a patch adds to a structure (kpatch-build build
 * --keep-layout): the structure keeps its layout, and the new code asks
 * for each new member of an object here.  An object may be anywhere, in
 * the middle of an allocation too, and the code may run anywhere but in
 * an NMI; livepatch_member_ref() never fails.  It takes a record from the
 * spares of the member where malloc(9) must not be called, and hands out
 * memory that nobody keeps (kern.patch.member_lost) when there is none.
 * It does so too when no patch has the member any more: the kernel may
 * have kept the address of a function that a patch had brought, and call it
 * after the patch was disabled.
 *
 * A member is kept as long as a patch that is enabled, or being enabled,
 * asks for it: a cumulative patch finds the values of the patch it
 * replaces.  livepatch_lock guards the owners, the mutex of the shadow
 * variables the rest.
 */
struct livepatch_member_owner {
	LIST_ENTRY(livepatch_member_owner) link;
	const struct livepatch_member *m;	/* in the patch */
};

struct livepatch_member_kept {
	LIST_ENTRY(livepatch_member_kept) link;
	uintptr_t	id;
	size_t		size;
	LIST_HEAD(, livepatch_member_owner) owners;
	struct livepatch_shadow_head spares;
	u_int		nspares;
	u_long		lost;
	bool		told;
	void		*scratch;	/* what is handed out when lost */
	char		name[64];
};

static LIST_HEAD(, livepatch_member_kept) livepatch_members =
    LIST_HEAD_INITIALIZER(livepatch_members);
u_int __read_mostly livepatch_members_kept;
static u_long livepatch_member_lost;
/* What is handed out for a member that no patch has any more. */
static long livepatch_member_nobody[howmany(LIVEPATCH_MEMBER_MAX,
    sizeof(long))];
static bool livepatch_member_nobody_told;

SYSCTL_UINT(_kern_patch, OID_AUTO, members, CTLFLAG_RD,
    &livepatch_members_kept, 0,
    "Members of structures that patches keep beside the objects");
SYSCTL_ULONG(_kern_patch, OID_AUTO, member_lost, CTLFLAG_RD,
    &livepatch_member_lost, 0,
    "Uses of such members that found no memory, no patch, or an object on "
    "the stack");

static struct livepatch_member_kept *
livepatch_member_find(uintptr_t id)
{
	struct livepatch_member_kept *k;

	mtx_assert(&livepatch_shadow_mtx, MA_OWNED);
	LIST_FOREACH(k, &livepatch_members, link) {
		if (k->id == id)
			return (k);
	}
	return (NULL);
}

static struct livepatch_shadow *
livepatch_member_get(const void *obj, uintptr_t id)
{
	struct livepatch_shadow *sh;

	mtx_assert(&livepatch_shadow_mtx, MA_OWNED);
	LIST_FOREACH(sh, livepatch_shadow_chain(livepatch_member_place(obj)),
	    link) {
		if (sh->obj == obj && sh->id == id && sh->member)
			return (sh);
	}
	return (NULL);
}

static void
livepatch_member_spare(struct livepatch_member_kept *k,
    struct livepatch_shadow *sh)
{
	mtx_assert(&livepatch_shadow_mtx, MA_OWNED);
	LIST_INSERT_HEAD(&k->spares, sh, link);
	k->nspares++;
}

/*
 * The memory at start is given back, with the objects in it, and their
 * members go.  As in livepatch_shadow_gone(), a free that finds nothing
 * takes no lock.  When late the record's memory must stay: it becomes a
 * spare of its member.
 */
static void
livepatch_members_gone(uintptr_t start, size_t size, bool late)
{
	struct livepatch_shadow_table *t;
	struct livepatch_shadow_head *head, gone;
	struct livepatch_shadow *sh, *next;
	struct livepatch_member_kept *k;
	uintptr_t end, p;
	u_long i, n, left;
	bool any;

	if (size == 0)
		return;
	LIST_INIT(&gone);
	p = start & ~(LIVEPATCH_MEMBER_GRAIN - 1);
	left = (start + size - 1) / LIVEPATCH_MEMBER_GRAIN -
	    p / LIVEPATCH_MEMBER_GRAIN + 1;
	end = start + size - 1;
	for (; left != 0; left -= n, p += n * LIVEPATCH_MEMBER_GRAIN) {
		n = MIN(left, LIVEPATCH_MEMBER_BATCH);
		/* livepatch_shadow_reap() frees no table under these reads. */
		critical_enter();
		t = (struct livepatch_shadow_table *)atomic_load_ptr(
		    &livepatch_shadow_tab);
		for (any = false, i = 0; i < n && !any; i++)
			any = atomic_load_ptr(&LIST_FIRST(&t->heads[
			    livepatch_shadow_hash((const void *)(p +
			    i * LIVEPATCH_MEMBER_GRAIN)) & t->mask])) != NULL;
		atomic_thread_fence_rel();
		critical_exit();
		if (!any)
			continue;
		livepatch_shadow_lock();
		for (i = 0; i < n; i++) {
			head = livepatch_shadow_chain((const void *)(p +
			    i * LIVEPATCH_MEMBER_GRAIN));
			for (sh = LIST_FIRST(head); sh != NULL; sh = next) {
				next = LIST_NEXT(sh, link);
				if (!sh->member || (uintptr_t)sh->obj < start ||
				    (uintptr_t)sh->obj > end)
					continue;
				(void)livepatch_shadow_take(sh);
				livepatch_shadow_freed++;
				k = late ? livepatch_member_find(sh->id) : NULL;
				if (k != NULL)
					livepatch_member_spare(k, sh);
				else
					LIST_INSERT_HEAD(&gone, sh, link);
			}
		}
		mtx_unlock_spin(&livepatch_shadow_mtx);
	}
	LIST_FOREACH_SAFE(sh, &gone, link, next) {
		if (!late) {
			/* Comes back here, and finds nothing. */
			livepatch_shadow_release(sh);
			continue;
		}
		/* The member is being given up: livepatch_member_drop(). */
		mtx_lock_spin(&livepatch_shadow_mtx);
		LIST_INSERT_HEAD(&livepatch_shadow_late, sh, link);
		livepatch_shadow_nlate++;
		mtx_unlock_spin(&livepatch_shadow_mtx);
	}
}

/*
 * What the allocators report: memory; an item of uma(9), of a per-CPU zone
 * with those of every CPU; and a page, with its struct vm_page and the
 * objects in the page itself, which the kernel reaches by the direct map.
 */
void
livepatch_shadow_memory_freed(const void *addr, size_t size)
{

	livepatch_members_gone((uintptr_t)addr, size, false);
}

void
livepatch_shadow_item_freed(const void *item, size_t size, bool pcpu,
    bool smr)
{
	int cpu;

	/*
	 * A reader under SMR may still be at an item that is freed, and
	 * hold what livepatch_member_peek() has given it: the record keeps
	 * its memory, as the item does.
	 */
	if (!pcpu) {
		livepatch_members_gone((uintptr_t)item, size, smr);
		return;
	}
	CPU_FOREACH(cpu)
		livepatch_members_gone((uintptr_t)item +
		    (uintptr_t)UMA_PCPU_ALLOC_SIZE * cpu, size, smr);
}

void
livepatch_shadow_vmpage_freed(const struct vm_page *m)
{

	livepatch_members_gone((uintptr_t)m, sizeof(*m), true);
	livepatch_members_gone((uintptr_t)PHYS_TO_DMAP(VM_PAGE_TO_PHYS(m)),
	    PAGE_SIZE, true);
}

/* More spares, where malloc(9) may be called; what cannot be had waits. */
static void
livepatch_member_refill(struct livepatch_member_kept *k, u_int want, int max,
    int mflags)
{
	struct livepatch_shadow *sh;

	for (; max > 0 && atomic_load_int(&k->nspares) < want; max--) {
		sh = malloc(sizeof(*sh) + k->size, M_LIVEPATCH_SHADOW,
		    mflags | M_ZERO);
		if (sh == NULL)
			break;
		mtx_lock_spin(&livepatch_shadow_mtx);
		livepatch_member_spare(k, sh);
		mtx_unlock_spin(&livepatch_shadow_mtx);
	}
}

const void *
livepatch_member_peek(const void *obj, uintptr_t id)
{
	struct livepatch_shadow *sh;

	livepatch_shadow_lock();
	sh = livepatch_member_get(obj, id);
	mtx_unlock_spin(&livepatch_shadow_mtx);
	return (sh != NULL ? sh->data : zero_region);
}

void *
livepatch_member_ref(const void *obj, uintptr_t id, size_t size)
{
	struct livepatch_shadow_table *nt;
	struct livepatch_member_kept *k;
	struct livepatch_shadow *sh, *new;
	u_long lost;
	void *data;
	bool may, stack, tell;

	livepatch_shadow_lock();
	sh = livepatch_member_get(obj, id);
	mtx_unlock_spin(&livepatch_shadow_mtx);
	if (sh != NULL)
		return (sh->data);
	/*
	 * An object on this thread's stack: nothing would tell when it goes,
	 * and the next one at its place would find what it has left.
	 */
	stack = kstack_contains(curthread, (vm_offset_t)obj, 1);
	may = curthread->td_critnest == 0 && !SCHEDULER_STOPPED();
	new = NULL;
	nt = NULL;
	if (may && !stack) {
		new = malloc(sizeof(*new) + size, M_LIVEPATCH_SHADOW,
		    M_NOWAIT | M_USE_RESERVE | M_ZERO);
		nt = livepatch_shadow_resized(M_NOWAIT);
	}
	livepatch_shadow_lock();
	if (livepatch_shadow_begin(nt))
		nt = NULL;
	k = livepatch_member_find(id);
	if (k == NULL || k->size != size) {
		livepatch_member_lost++;
		data = livepatch_member_nobody;
		memset(data, 0, MIN(size, sizeof(livepatch_member_nobody)));
		tell = may && !livepatch_member_nobody_told;
		if (tell)
			livepatch_member_nobody_told = true;
		mtx_unlock_spin(&livepatch_shadow_mtx);
		if (may) {
			free(new, M_LIVEPATCH_SHADOW);
			free(nt, M_LIVEPATCH_SHTAB);
		}
		if (tell)
			printf("livepatch: code of a patch that is disabled "
			    "uses the member %#jx; what it writes there is "
			    "lost (kern.patch.member_lost)\n", (uintmax_t)id);
		return (data);
	}
	sh = livepatch_member_get(obj, id);
	if (sh == NULL && !stack) {
		if ((sh = new) != NULL)
			new = NULL;
		else if ((sh = LIST_FIRST(&k->spares)) != NULL) {
			LIST_REMOVE(sh, link);
			k->nspares--;
			/* One that was in use before (livepatch_members_gone()). */
			memset(sh->data, 0, size);
		}
		if (sh != NULL) {
			sh->obj = obj;
			sh->id = id;
			sh->member = true;
			LIST_INSERT_HEAD(livepatch_shadow_chain(
			    livepatch_member_place(obj)), sh, link);
			livepatch_shadow_count++;
		}
	}
	if (sh != NULL)
		data = sh->data;
	else {
		k->lost++;
		livepatch_member_lost++;
		data = k->scratch;
		memset(data, 0, size);
	}
	/* Somebody else was first. */
	if (new != NULL)
		livepatch_member_spare(k, new);
	lost = may && !k->told ? k->lost : 0;
	if (lost != 0)
		k->told = true;
	mtx_unlock_spin(&livepatch_shadow_mtx);
	if (!may)
		return (data);
	free(nt, M_LIVEPATCH_SHTAB);
	if (lost != 0)
		printf("livepatch: %lu uses of the member %s are lost: no "
		    "memory, or an object on the stack "
		    "(kern.patch.member_lost)\n", lost, k->name);
	livepatch_member_refill(k, LIVEPATCH_MEMBER_SPARES / 2, 4, M_NOWAIT);
	return (data);
}

/* The last patch that has asked for the member is gone: so are its values. */
static void
livepatch_member_drop(struct livepatch_member_kept *k)
{
	struct livepatch_shadow_head gone;
	struct livepatch_shadow *sh, *next;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	LIST_INIT(&gone);
	mtx_lock_spin(&livepatch_shadow_mtx);
	livepatch_shadow_sweep(k->id, true, &gone);
	LIST_REMOVE(k, link);
	livepatch_members_kept--;
	mtx_unlock_spin(&livepatch_shadow_mtx);
	LIST_FOREACH_SAFE(sh, &gone, link, next)
		livepatch_shadow_release(sh);
	LIST_FOREACH_SAFE(sh, &k->spares, link, next)
		livepatch_shadow_release(sh);
	free(k->scratch, M_LIVEPATCH_SHADOW);
	free(k, M_LIVEPATCH_SHADOW);
	livepatch_shadow_settle();
}

static int
livepatch_member_add(const struct livepatch_member *m)
{
	struct livepatch_member_kept *k, *old;
	struct livepatch_member_owner *o;

	if (m->size == 0 || m->size > LIVEPATCH_MEMBER_MAX) {
		printf("livepatch: member %s of %zu bytes: at most %d are "
		    "kept\n", m->name, m->size, LIVEPATCH_MEMBER_MAX);
		return (EINVAL);
	}
	mtx_lock_spin(&livepatch_shadow_mtx);
	old = livepatch_member_find(m->id);
	mtx_unlock_spin(&livepatch_shadow_mtx);
	if (old != NULL && old->size != m->size) {
		printf("livepatch: member %s has %zu bytes here, %zu (%s) in "
		    "the patch that is enabled\n", m->name, m->size, old->size,
		    old->name);
		return (EEXIST);
	}
	if (old != NULL) {
		LIST_FOREACH(o, &old->owners, link) {
			if (o->m == m)
				return (0);
		}
	}
	o = malloc(sizeof(*o), M_LIVEPATCH_SHADOW, M_WAITOK | M_ZERO);
	o->m = m;
	if (old != NULL) {
		LIST_INSERT_HEAD(&old->owners, o, link);
		return (0);
	}
	k = malloc(sizeof(*k), M_LIVEPATCH_SHADOW, M_WAITOK | M_ZERO);
	k->id = m->id;
	k->size = m->size;
	LIST_INIT(&k->owners);
	LIST_INIT(&k->spares);
	LIST_INSERT_HEAD(&k->owners, o, link);
	k->scratch = malloc(m->size, M_LIVEPATCH_SHADOW, M_WAITOK | M_ZERO);
	strlcpy(k->name, m->name, sizeof(k->name));
	livepatch_member_refill(k, LIVEPATCH_MEMBER_SPARES,
	    LIVEPATCH_MEMBER_SPARES, M_WAITOK);
	mtx_lock_spin(&livepatch_shadow_mtx);
	LIST_INSERT_HEAD(&livepatch_members, k, link);
	livepatch_members_kept++;
	mtx_unlock_spin(&livepatch_shadow_mtx);
	return (0);
}

int
livepatch_members_add(const struct livepatch_member *m, size_t n)
{
	size_t i;
	int error;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	for (i = 0; i < n; i++) {
		error = livepatch_member_add(&m[i]);
		if (error != 0) {
			livepatch_members_remove(m, i);
			return (error);
		}
	}
	return (0);
}

/* The owners in [lo, hi) want their members no longer. */
static void
livepatch_members_disown(uintptr_t lo, uintptr_t hi)
{
	struct livepatch_member_kept *k, *next;
	struct livepatch_member_owner *o, *onext;

	sx_assert(&livepatch_lock, SA_XLOCKED);
	LIST_FOREACH_SAFE(k, &livepatch_members, link, next) {
		LIST_FOREACH_SAFE(o, &k->owners, link, onext) {
			if ((uintptr_t)o->m < lo || (uintptr_t)o->m >= hi)
				continue;
			LIST_REMOVE(o, link);
			free(o, M_LIVEPATCH_SHADOW);
		}
		if (LIST_EMPTY(&k->owners))
			livepatch_member_drop(k);
	}
}

void
livepatch_members_remove(const struct livepatch_member *m, size_t n)
{

	livepatch_members_disown((uintptr_t)m, (uintptr_t)(m + n));
}

/*
 * A patch was replaced, whose hooks do not run then, or its file is
 * unloaded.
 */
static void
livepatch_members_left(linker_file_t lf)
{

	livepatch_members_disown((uintptr_t)lf->address,
	    (uintptr_t)lf->address + lf->size);
}
