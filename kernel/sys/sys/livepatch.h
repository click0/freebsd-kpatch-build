/*
 * Copyright (c) 2026 Vladyslav V. Prodan
 *
 * SPDX-License-Identifier: BSD-2-Clause
 */

/*
 * livepatch.h — kernel live patching: module format and kernel interface (kpatch-build)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.1.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#ifndef _SYS_LIVEPATCH_H_
#define	_SYS_LIVEPATCH_H_

#include <sys/types.h>

/*
 * Module format.
 *
 * A live patch is an ordinary kernel module that carries the records
 * below.  The layout is the one of the live-patching branch by Federico
 * Angelilli (struct kpatch_metadata and friends), so modules built for
 * either kernel side load on both.  kpatch-build writes these records
 * itself; buildpatch(8) of that branch writes the same.
 *
 * The global symbol LIVEPATCH_MD_SYMBOL points to struct livepatch_md.
 * A reference from the patch to a symbol of the running kernel that the
 * module linker cannot resolve by name (a static function or variable) is
 * an undefined symbol with st_shndx == SHN_FREEBSD_KPATCH and st_value
 * set to its index in the relocs array.
 *
 * Symbol positions (sympos): among all symbols of the target object whose
 * name matches and whose st_value is not 0, in symbol table order, the
 * zero-based index of the one meant.
 */
#define	LIVEPATCH_MD_SYMBOL	"kpatch_info"
#define	LIVEPATCH_MD_VERSION	0
#define	LIVEPATCH_BUILD_ID_MAX	32
#define	LIVEPATCH_USING_SYMPOS	0x1	/* func/reloc flag; always set */

struct livepatch_md_func {
	void		*new_addr;	/* replacement, inside the module */
	const char	*old_sym;	/* function to replace */
	const char	*old_obj;	/* "kernel" (or NULL) */
	int		sympos;
	int		flags;
};

struct livepatch_md_set {
	const char	*name;		/* kern.patch.<name> */
	struct livepatch_md_func *funcs;
	size_t		funcs_count;
	int		flags;
	int		(*pre_patch)(void);
	void		(*post_patch)(int);
	int		(*pre_unpatch)(void);
	void		(*post_unpatch)(int);
};

struct livepatch_md_reloc {
	const char	*sym;
	const char	*obj;		/* "kernel" (or NULL) */
	int		sympos;
	int		flags;
};

struct livepatch_md {
	int		version;	/* LIVEPATCH_MD_VERSION */
	size_t		build_id_len;
	uint8_t		build_id[LIVEPATCH_BUILD_ID_MAX];
	struct livepatch_md_set *sets;
	size_t		sets_count;
	struct livepatch_md_reloc *relocs;
	size_t		relocs_count;
};

#ifdef _KERNEL

#include <sys/linker.h>

/*
 * Hooks for the module linker (sys/kern/link_elf_obj.c).
 *
 * livepatch_link_prepare(): after the module's local relocations (the
 *	records are readable then) and before its references to the kernel
 *	are resolved.  Reads and checks the records; 0 for modules without
 *	them.
 * livepatch_link_lookup(): resolves a SHN_FREEBSD_KPATCH symbol.
 * livepatch_link_finish(): every relocation is applied; checks that the
 *	replacement functions and hooks are functions of the module.
 * livepatch_link_unload(): the module is going away (or failed to load).
 *
 * The sets become visible under kern.patch once the module is fully
 * loaded (kld_load event, or at boot for preloaded modules).
 */
int	livepatch_link_prepare(linker_file_t lf);
int	livepatch_link_lookup(linker_file_t lf, Elf_Size index, Elf_Addr *res);
int	livepatch_link_finish(linker_file_t lf);
void	livepatch_link_unload(linker_file_t lf);

/*
 * Machine-dependent part (e.g. sys/amd64/amd64/livepatch_machdep.c).
 */
#define	LIVEPATCH_TEXT_MAX	16

/*
 * Can the function at addr (size bytes) be redirected?  0, or an errno
 * and a reason.  Reads the function's first bytes.
 */
int	livepatch_md_check(uintptr_t addr, size_t size, const char **why);
/* Instruction that redirects from to to; returns its length or 0. */
size_t	livepatch_md_redirect(uint8_t *insn, uintptr_t from, uintptr_t to);
/* Write text; called with every CPU stopped and interrupts disabled. */
void	livepatch_md_write(uintptr_t addr, const uint8_t *bytes, size_t len);
/* Make this CPU see modified text (serializing instruction). */
void	livepatch_md_sync(void);
/* Current stack pointer of this CPU. */
uintptr_t livepatch_md_sp(void);
/*
 * Live part of a thread's kernel stack, [*lo, *hi).  running_sp is the
 * stack pointer recorded for a thread on a CPU, or 0 for one that is
 * switched out.
 */
void	livepatch_md_stack(struct thread *td, uintptr_t running_sp,
	    uintptr_t *lo, uintptr_t *hi);
/*
 * Does a word found on a stack place the thread in code?  v (> lo) is a
 * return address after a call that lies in [lo, v); the word at w, on a
 * stack ending at top, is the program counter of an interrupted kernel
 * context.  Other values (stale data, function pointers) are neither.
 */
bool	livepatch_md_retaddr(uintptr_t v, uintptr_t lo);
bool	livepatch_md_trappc(const uintptr_t *w, uintptr_t top);

#endif /* _KERNEL */

#endif /* !_SYS_LIVEPATCH_H_ */
