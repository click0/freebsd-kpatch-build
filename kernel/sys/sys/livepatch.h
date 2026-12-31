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
 * Version: 0.5.0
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
 *
 * Targets other than the kernel are an extension of this kernel side.
 * old_obj and obj then hold the file name of a module ("foo.ko"), and
 * sympos counts the symbols with that name that the module defines
 * (st_shndx names a section; in a relocatable object st_value can be 0).
 * A module has no build-id the kernel could read, so the patch says which
 * build of it is meant: the global symbol LIVEPATCH_OBJS_SYMBOL points to
 * an array of struct livepatch_md_obj that ends with an entry without a
 * name, with one entry for each such object.  The module need not be
 * loaded when the patch is: the records that name it are resolved, and
 * the patch's references to it applied, each time it is loaded.
 *
 * A cumulative set (LIVEPATCH_SET_REPLACE) replaces every other enabled
 * set, unless the patch says which: the global symbol
 * LIVEPATCH_REPLACES_SYMBOL, another extension, points to an array of
 * struct livepatch_md_replace that ends with an entry without a set.  A
 * set with entries there replaces the sets they name and no other.
 *
 * What a set does to the system beside its functions, it can name, with a
 * version, so that a set takes its place only if it knows of it: the
 * global symbol LIVEPATCH_STATES_SYMBOL, an extension, points to an array
 * of struct livepatch_md_state that ends with an entry without a set.
 *
 * The hooks of a set run when the set is switched.  A module that the
 * patch changes may be loaded and unloaded while the set is enabled, with
 * none of them running; for that the patch can have hooks for a module:
 * the global symbol LIVEPATCH_OBJHOOKS_SYMBOL, an extension too, points to
 * an array of struct livepatch_md_objhook that ends with an entry without
 * a set.  Those that can refuse are in a list of their own, struct
 * livepatch_md_objcheck behind LIVEPATCH_OBJCHECKS_SYMBOL.
 *
 * A set with LIVEPATCH_SET_PERTHREAD, the last extension, is switched
 * thread by thread (sys/kern/kern_livepatch.c).  While it is, each of its
 * functions enters through a stub that sends a thread to the old or the
 * new code.  The kernel writes the stubs, but the patch brings the room
 * for them, as its code has to be near the kernel's: the global symbol
 * LIVEPATCH_STUBS_SYMBOL names executable bytes of the module, at least
 * LIVEPATCH_STUB_ROOM for each function record of the patch (the size of
 * the symbol says how many): the stub, and on arm64 behind it two veneers,
 * to the replacement and to the stub, for a function of a module, which
 * the kernel's own veneers are too far from.
 *
 * A set can change static data, too: the global symbol
 * LIVEPATCH_DATA_SYMBOL, an extension, points to an array of struct
 * livepatch_md_data that ends with an entry without a set.
 *
 * A patch for a module may have DTrace SDT tracepoints of the probes that
 * the module defines in its code.  sdt cannot have them, because they stay
 * when the module goes.  Their records, each a struct sdt_tracepoint, are
 * in a linker set of our own, LIVEPATCH_SITES_SET, the probe named by a
 * record like any other symbol of the module.
 */
#define	LIVEPATCH_MD_SYMBOL	"kpatch_info"
#define	LIVEPATCH_MD_VERSION	0
#define	LIVEPATCH_BUILD_ID_MAX	32
#define	LIVEPATCH_USING_SYMPOS	0x1	/* func/reloc flag; always set */
/*
 * Set flag, an extension of this kernel side (the branch has no set flags
 * and ignores the field): a cumulative patch.  Enabling the set disables
 * every other enabled set, or the ones the patch names, in the same
 * transition.
 */
#define	LIVEPATCH_SET_REPLACE	0x1
/*
 * Set flag, also an extension: switch the set thread by thread instead of
 * all threads at once.  A thread moves to the new state when it is found
 * outside the code that the switch leaves; until every thread has, old and
 * new code run side by side, each thread in one of them.  For a function
 * that is always on some stack; the patch must be one that such a mix does
 * not break.
 */
#define	LIVEPATCH_SET_PERTHREAD	0x2
#define	LIVEPATCH_STUBS_SYMBOL	"livepatch_stubs"
#define	LIVEPATCH_STUB_SIZE	48
#ifdef __aarch64__
#define	LIVEPATCH_VENEER_SIZE	24
#else
#define	LIVEPATCH_VENEER_SIZE	0
#endif
#define	LIVEPATCH_STUB_ROOM	(LIVEPATCH_STUB_SIZE + 2 * LIVEPATCH_VENEER_SIZE)
#define	LIVEPATCH_OBJS_SYMBOL	"livepatch_objs"
#define	LIVEPATCH_REPLACES_SYMBOL "livepatch_replaces"
#define	LIVEPATCH_STATES_SYMBOL	"livepatch_states"
#define	LIVEPATCH_OBJHOOKS_SYMBOL "livepatch_objhooks"
#define	LIVEPATCH_OBJCHECKS_SYMBOL "livepatch_objchecks"
#define	LIVEPATCH_DATA_SYMBOL	"livepatch_data"
#define	LIVEPATCH_SITES_SET	"livepatch_sites"

struct linker_file;

struct livepatch_md_func {
	void		*new_addr;	/* replacement, inside the module */
	const char	*old_sym;	/* function to replace */
	const char	*old_obj;	/* "kernel" (or NULL), or "foo.ko" */
	int		sympos;
	int		flags;
};

struct livepatch_md_set {
	const char	*name;		/* kern.patch.<name> */
	struct livepatch_md_func *funcs;
	size_t		funcs_count;
	int		flags;		/* LIVEPATCH_SET_* */
	int		(*pre_patch)(void);
	void		(*post_patch)(int);
	int		(*pre_unpatch)(void);
	void		(*post_unpatch)(int);
};

struct livepatch_md_reloc {
	const char	*sym;
	const char	*obj;		/* "kernel" (or NULL), or "foo.ko" */
	int		sympos;
	int		flags;
};

/*
 * A module that the patch changes or refers to, as the patch was built
 * against it: the number of function symbols it defines, and a CRC-32 (as
 * crc32()) of what its file has, one after the other, every number little
 * endian:
 *
 * - of each symbol of a function or of a variable (STT_OBJECT) that it
 *   defines, in symbol table order, the name with its NUL and the size (8
 *   bytes);
 * - the code and the data of the module.  In a relocatable object, for
 *   each section that is loaded, but those of strings (SHF_STRINGS), in the
 *   file's order: of each relocation of the section, in the file's order,
 *   its offset, type and addend (8 bytes each) and the name of its symbol
 *   with its NUL; then the section, with the fields that these relocations
 *   fill in (8 bytes for R_X86_64_64, else 4) as 0.  In a shared object:
 *   the same of each of its relocations, those of the calls last, then the
 *   bytes that each of the symbols names, in symbol table order, with the 8
 *   that a relocation fills in as 0.
 *
 * What has no bytes in the file (.bss) counts as so many of 0.
 */
struct livepatch_md_obj {
	const char	*name;		/* "foo.ko" */
	uint32_t	funcs;
	uint32_t	id;
};

/* A set that a cumulative set of the patch replaces. */
struct livepatch_md_replace {
	const char	*set;		/* a set of this patch */
	const char	*old;		/* the set it replaces */
};

/*
 * What a set does to the system beside its functions and its static data,
 * so that a set which takes its place has to know of it: a value its hooks
 * have set, the form of its shadow variables.  The hooks of a set that is
 * replaced do not run, so the new one takes that over, and it must be one
 * that can: a cumulative set is not enabled (EINVAL) unless it has every
 * state of the sets it replaces, in the same version or a later one.  Two
 * sets that are enabled at the same time never have the same state (EBUSY).
 */
struct livepatch_md_state {
	const char	*set;		/* a set of this patch */
	const char	*name;
	unsigned int	version;	/* from 1 on */
	int		flags;		/* 0 */
};

/*
 * For the hooks that run while a set is being enabled (pre_patch,
 * post_patch, and check, coming and cancel for a module then): the version
 * in which a set that this one replaces has the state, 0 when none has it,
 * and -1 when the set itself has no such state, or for any other caller.
 * With 0 the hook makes the state, with a version it finds what the older
 * set has made.  What belongs to the state and is no value of the kernel's
 * can be a shadow variable of the object NULL: the older set's module may
 * be unloaded once it is replaced.
 */
int	livepatch_state_prev(const char *name);

/*
 * Hooks of a set for one of the modules it changes.  They run with the
 * module loaded, under the lock of the subsystem (they may sleep; they
 * must not load or unload a module or switch a set), and cannot refuse.
 * Each is given the module.
 *
 * coming(): the set's functions in the module have come into effect:
 *	the set was enabled with the module loaded (after post_patch), or
 *	the module was loaded with the set enabled; then its functions are
 *	redirected already and none of its code has run.
 * going(): they are out of effect, or about to be: the set was disabled
 *	with the module loaded (before post_unpatch), or the module is
 *	being unloaded with the set enabled; its code no longer runs then.
 *
 * Like the hooks of a set they do not run for a set that a cumulative
 * set replaces.
 */
struct livepatch_md_objhook {
	const char	*set;		/* a set of this patch */
	const char	*obj;		/* "foo.ko", a module the patch lists */
	void		(*coming)(struct linker_file *);
	void		(*going)(struct linker_file *);
};

/*
 * Hooks of a set for one of its modules that run before its functions there
 * come into effect, under the same rules, in a list of their own.
 *
 * check(): the set is being enabled with the module loaded (after
 *	pre_patch), or the module is being loaded with the set enabled; then
 *	none of its code has run.  A value other than 0 refuses: the set is
 *	not enabled, or the module not loaded, with that error.
 * cancel(): check() has said yes, and the functions do not come into effect
 *	after all: something else refused, or a switch thread by thread was
 *	turned back (before post_patch, which is given the error).  After
 *	coming() it does not run; going() does then.
 */
struct livepatch_md_objcheck {
	const char	*set;		/* a set of this patch */
	const char	*obj;		/* "foo.ko", a module the patch lists */
	int		(*check)(struct linker_file *);
	void		(*cancel)(struct linker_file *);
};

/*
 * Static data that a set changes: a place in an object of the kernel or of
 * a module, what the object's build put there, and what is there while the
 * set is enabled.  Both are written where no thread runs: with the jumps
 * of the set (thread by thread: when the last thread runs the new code,
 * and before the first goes back), or before a module that comes runs.
 * A set whose data does not hold the first value is not enabled; a place
 * that no longer holds the second is left alone when the set is disabled.
 *
 * With LIVEPATCH_DATA_VOP the object is a struct vop_vector and the place
 * one of its operations.  A null pointer, in either value, then stands for
 * what vfs_vector_op_register() makes of it: the operation of the vector
 * it takes its defaults from, or, for a vector with a vop_bypass of its
 * own (LIVEPATCH_DATA_BYPASS, which cannot be told once it is registered),
 * that one.  A record with two null pointers is for a vector that takes
 * this operation from another one that the set changes; it follows the
 * record of that one.
 *
 * With LIVEPATCH_DATA_KOBJ the object is a class of kobj(9), a struct
 * kobj_class or a structure that begins with one, and the place its pointer
 * to the table of methods.  The second value is a table in the patch, which
 * may have more methods than the first or fewer.  A record with old_val ==
 * new_val is for a class that inherits methods from one the set changes:
 * its own table stays.  Either forgets where it has found its methods.
 */
struct livepatch_md_data {
	const char	*set;		/* a set of this patch */
	const char	*sym;		/* the object */
	const char	*obj;		/* "kernel" (or NULL), or "foo.ko" */
	int		sympos;
	int		flags;		/* LIVEPATCH_USING_SYMPOS, below */
	size_t		off;		/* the place in the object */
	size_t		size;
	const void	*old_val;	/* size bytes each, in the patch */
	const void	*new_val;
};
#define	LIVEPATCH_DATA_VOP	0x2
#define	LIVEPATCH_DATA_BYPASS	0x4
#define	LIVEPATCH_DATA_KOBJ	0x8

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
 *	replacement functions and hooks are functions of the module.  For
 *	any other module: binds the records of the loaded patches that name
 *	it, before its code runs; an error keeps the module from loading.
 * livepatch_link_unload(): the module is going away (or failed to load).
 *
 * And for sys/kern/kern_linker.c, with kld_sx held:
 *
 * livepatch_link_stays(): an unload of the module was begun, and has been
 *	refused by a handler of kld_unload_try or by a module in the file.
 *
 * And two functions of each module linker for this code:
 *
 * link_elf_obj_livepatch_relocate(): applies once more the relocations of
 *	a loaded live patch against SHN_FREEBSD_KPATCH symbols, after a
 *	module they refer to has been loaded.  Those with an addend only:
 *	one that keeps its addend in place cannot be applied twice.
 * link_elf_obj_livepatch_sum(): goes on with the CRC of a module over its
 *	code (struct livepatch_md_obj), before anything but the module's
 *	relocations has written there.
 * link_elf_livepatch_relocate(), link_elf_livepatch_sum(): the same for a
 *	module that is a shared object, as they are on arm64.
 *
 * The sets become visible under kern.patch once the module is fully
 * loaded (kld_load event, or at boot for preloaded modules).
 */
int	livepatch_link_prepare(linker_file_t lf);
int	livepatch_link_lookup(linker_file_t lf, Elf_Size index, Elf_Addr *res);
int	livepatch_link_finish(linker_file_t lf);
void	livepatch_link_unload(linker_file_t lf);
void	livepatch_link_stays(linker_file_t lf);
int	link_elf_obj_livepatch_relocate(linker_file_t lf);
int	link_elf_livepatch_relocate(linker_file_t lf);
uint32_t link_elf_obj_livepatch_sum(linker_file_t lf, uint32_t crc);
uint32_t link_elf_livepatch_sum(linker_file_t lf, uint32_t crc);
/* crc32_raw(), whose header those two files cannot have next to zlib's. */
uint32_t livepatch_crc(const void *buf, size_t size, uint32_t crc);

/*
 * Shadow variables, for the code of a patch: data that a fix has to add
 * to an object whose structure it cannot change.  A variable is found by
 * the address of its object and an id that the patches using it agree on
 * (a cumulative patch takes the variables of the patches it replaces
 * over by using their ids).
 *
 * livepatch_shadow_get(): the variable's data, or NULL.
 * livepatch_shadow_alloc(): a new variable of size bytes, zeroed; NULL
 *	if the object already has one with this id, or without memory.
 *	mflags is M_WAITOK or M_NOWAIT, as for malloc(9).
 * livepatch_shadow_get_or_alloc(): the existing variable, else a new one.
 * livepatch_shadow_free(): forget the variable of one object; dtor, if
 *	not NULL, sees it first.  Call it where the object dies.
 *	The object may be NULL: one variable for the whole kernel, which
 *	goes with no memory that is freed.
 * livepatch_shadow_free_all(): the same for every object's variable with
 *	this id, e.g. in a post_unpatch hook.  The id is no longer followed
 *	afterwards.
 *
 * The lookups take a spin mutex for a short time and can be called from
 * any context but an NMI; the allocating calls follow malloc(9), and so
 * does livepatch_shadow_free() with M_NOWAIT (it may begin a smaller
 * table).  With M_WAITOK they also free the hash tables that are done
 * with (outgrown, or too big), after a round of interrupts on every
 * CPU.  The data stays where it is until it is freed: freeing it while
 * another thread may still use it is the patch's business to prevent.
 *
 * A patch that cannot change the code where its object dies lets the
 * allocators tell:
 *
 * livepatch_shadow_follow(): from now on a variable with this id is freed
 *	when the memory of its object is given back with free(9), zfree(9),
 *	uma_zfree(9), uma_zfree_smr(9) or kmem_free(9), or, for a struct
 *	vm_page, when its page is freed (vm_page_free(9) and the rest);
 *	dtor, if not NULL, sees it first.  The record of a variable of a
 *	page is given back later, by a call that may sleep.
 *	Call it before the first variable is made, e.g. in a pre_patch
 *	hook.  A second call for an id replaces the destructor.
 * livepatch_shadow_unfollow(): no longer; the variables stay.
 *
 * The object is the address that is freed, and a realloc(9) that moves
 * the object frees its variables.  For an object inside memory that
 * begins elsewhere:
 *
 * livepatch_shadow_within(): the variable of obj with this id goes when
 *	base is freed (while the id is followed, as the variables of base
 *	do).  obj lies inside the memory that begins at base: for a
 *	structure inside another, base is the outer one; for an item of a
 *	per-CPU zone, zpcpu_offset_to_base() of the item, which
 *	uma_zfree_pcpu(9) frees.  0, ENOENT when obj has no variable with
 *	this id, or ENOMEM (mflags as above).  A second call moves the
 *	variable to another base; obj as base takes it back to obj.  The
 *	variable still goes when obj itself is freed, or by
 *	livepatch_shadow_free().
 *
 * The destructor runs in the thread that frees, before the memory goes:
 * it can read the object, cannot sleep, and may run with that thread's
 * locks held.  It must not call livepatch_shadow_follow(), _unfollow()
 * or _free_all() for its own id:
 * these three sleep until the destructors under way have returned, which
 * is what lets the module of a destructor be unloaded after them.  While
 * any id is followed every free in the kernel looks for variables of its
 * address, and every page that is freed for those of its struct vm_page
 * (kern.patch.shadow_followed, kern.patch.shadow_freed,
 * kern.patch.shadow_late).
 */
typedef void livepatch_shadow_dtor_t(void *obj, void *data);

void	*livepatch_shadow_get(const void *obj, uintptr_t id);
void	*livepatch_shadow_alloc(const void *obj, uintptr_t id, size_t size,
	    int mflags);
void	*livepatch_shadow_get_or_alloc(const void *obj, uintptr_t id,
	    size_t size, int mflags);
void	livepatch_shadow_free(const void *obj, uintptr_t id,
	    livepatch_shadow_dtor_t *dtor);
void	livepatch_shadow_free_all(uintptr_t id, livepatch_shadow_dtor_t *dtor);
int	livepatch_shadow_within(const void *obj, uintptr_t id,
	    const void *base, int mflags);
void	livepatch_shadow_follow(uintptr_t id, livepatch_shadow_dtor_t *dtor);
void	livepatch_shadow_unfollow(uintptr_t id);

/*
 * Members that a patch adds to a structure, kept beside its objects, whose
 * layout stays as it is: what "kpatch-build build --keep-layout" makes of
 * the uses of such members.  They are shadow variables too, with two
 * differences: the object may lie anywhere inside the memory that is
 * freed (a structure in another, an item of an array), and the calls that
 * use them never fail.
 *
 * livepatch_members_add(): the members of a patch, from its pre_patch
 *	hook: 0, EINVAL (a size of 0, or more than LIVEPATCH_MEMBER_MAX) or
 *	EEXIST (an enabled patch has it with another size).  The array
 *	stays where it is, in the patch, as long as the patch wants its
 *	members.
 * livepatch_members_remove(): no longer, from post_unpatch or a post_patch
 *	that is told of an error.  The values go when no patch wants the
 *	member any more.  A patch that is replaced, or unloaded, wants none.
 * livepatch_member_ref(): the member of an object, made and zeroed when it
 *	has none.  In any context but an NMI; where malloc(9) must not be
 *	called it takes one of a few records kept for that.  Without any,
 *	for an object on the stack of the calling thread, and once no
 *	patch has the member any more, it returns memory that nothing is
 *	kept in (kern.patch.member_lost).
 * livepatch_member_peek(): the same to read only: zeros when the object
 *	has none, and none is made.
 *
 * The member is freed with the memory of its object, as the variable of an
 * id that is followed is, or with the module in whose data the object lies.
 */
struct livepatch_member {
	const char	*name;		/* "structure.member" */
	uintptr_t	id;
	size_t		size;
};

#define	LIVEPATCH_MEMBER_MAX	4096	/* bytes */

int	livepatch_members_add(const struct livepatch_member *m, size_t n);
void	livepatch_members_remove(const struct livepatch_member *m, size_t n);
void	*livepatch_member_ref(const void *obj, uintptr_t id, size_t size);
const void *livepatch_member_peek(const void *obj, uintptr_t id);

/*
 * For the allocators (kernel/patches/kern_malloc.c.diff, uma_core.c.diff,
 * vm_kern.c.diff):
 * the memory at an address is given back; and for vm_page_free_prep()
 * (vm_page.c.diff): a page, by its struct vm_page, with the records of
 * its variables kept until a call that may sleep (kern.patch.shadow_late).
 * One read of a variable that hardly ever changes while no id is
 * followed.  Members are looked for in all of the memory, whose size
 * uma(9) and kmem_free(9) know: a second variable, not 0 while a patch
 * keeps one.
 */
struct vm_page;
extern u_int	livepatch_shadow_followed;
extern u_int	livepatch_members_kept;
void	livepatch_shadow_object_freed(const void *obj);
void	livepatch_shadow_page_freed(const void *m);
void	livepatch_shadow_memory_freed(const void *addr, size_t size);
void	livepatch_shadow_item_freed(const void *item, size_t size, bool pcpu,
	    bool smr);
void	livepatch_shadow_vmpage_freed(const struct vm_page *m);

#define	LIVEPATCH_OBJECT_FREED(obj) do {				\
	if (__predict_false(livepatch_shadow_followed != 0) &&		\
	    (obj) != NULL)						\
		livepatch_shadow_object_freed(obj);			\
} while (0)

#define	LIVEPATCH_MEMORY_FREED(addr, size) do {				\
	if (__predict_false(livepatch_members_kept != 0) &&		\
	    (addr) != NULL)						\
		livepatch_shadow_memory_freed(addr, size);		\
} while (0)

#define	LIVEPATCH_ITEM_FREED(item, size, pcpu, smr) do {		\
	if (__predict_false(livepatch_members_kept != 0) &&		\
	    (item) != NULL)						\
		livepatch_shadow_item_freed(item, size, pcpu, smr);	\
} while (0)

#define	LIVEPATCH_PAGE_FREED(m) do {					\
	if (__predict_false(livepatch_shadow_followed != 0))		\
		livepatch_shadow_page_freed(m);				\
	if (__predict_false(livepatch_members_kept != 0))		\
		livepatch_shadow_vmpage_freed(m);			\
} while (0)

/*
 * A thread that still runs the code of the state that a switch thread by
 * thread leaves; the stubs test it.  It changes when the thread cannot
 * be in a stub or in the code that is left: with every CPU stopped, off
 * the CPUs under the thread's lock, or by the thread itself on its way to
 * user mode.  A switch with all threads at once, which cannot be under way
 * at the same time, marks the threads with it that it has seen outside the
 * code before it stops the CPUs (livepatch_ahead()).  It is one of the bits
 * of td_flags that <sys/proc.h> keeps free: should that bit be given a use,
 * this no longer compiles.
 */
#if __FreeBSD_version >= 1500000
#define	TDF_LIVEPATCH		TDF_UNUSED12
#else
#define	TDF_LIVEPATCH		TDF_UNUSED10
#endif

/*
 * The thread looks at the switch under way before it returns to user
 * mode, where it is outside all code of the kernel, and changes sides
 * there.  One of the numbers <sys/proc.h> keeps for code outside the
 * base system (the one handled after signals and suspension; it is
 * spelled like that in FreeBSD 14).
 */
#if __FreeBSD_version >= 1500000
#define	TDA_LIVEPATCH		TDA_MOD4
#else
#define	TDA_LIVEPATCH		TAD_MOD4
#endif

/*
 * A switch thread by thread that writes the entries while the CPUs run
 * (livepatch_md_poke()) marks every thread first, each under its locks,
 * and a thread that is created meanwhile is marked too: thread_link()
 * and do_fork() do this under the lock of its process, before the thread
 * can run, the latter under the thread's lock as well (lock true).  Not
 * 0 while the marking lasts.
 */
extern u_int	livepatch_marking;

#define	LIVEPATCH_THREAD_NEW(td, lock) do {				\
	if (__predict_false(atomic_load_int(&livepatch_marking) != 0)) { \
		if (lock)						\
			thread_lock(td);				\
		(td)->td_flags |= TDF_LIVEPATCH;			\
		if (lock)						\
			thread_unlock(td);				\
	}								\
} while (0)

/*
 * Machine-dependent part (sys/amd64/amd64/livepatch_machdep.c,
 * sys/arm64/arm64/livepatch_machdep.c).
 */
#ifdef __aarch64__
#define	LIVEPATCH_TEXT_MAX	24
#else
#define	LIVEPATCH_TEXT_MAX	16
#endif
/* How much of a function is looked at first for its frame. */
#ifdef __aarch64__
#define	LIVEPATCH_FRAME_MAX	40
#else
#define	LIVEPATCH_FRAME_MAX	16
#endif

/*
 * Whether a module has code outside its functions: a shared object calls
 * the kernel through stubs of the linker (.plt), which have no symbols.
 */
#ifdef __aarch64__
#define	LIVEPATCH_CODE_WHOLE	1
#else
#define	LIVEPATCH_CODE_WHOLE	0
#endif

/*
 * The length of a branch by which an instruction leads back into its
 * function (livepatch_md_branch()) from where the linker has put it; 0:
 * the linker leaves instructions where they are.
 */
#ifdef __aarch64__
#define	LIVEPATCH_BRANCH_LEN	4
#else
#define	LIVEPATCH_BRANCH_LEN	0
#endif

/*
 * Whether livepatch_md_poke() writes jumps while the other CPUs run.  On
 * arm64 a CPU may run an instruction that another one replaces only when
 * both are of a few kinds (branches, nop, breakpoints), which the first
 * instruction of a function is not.
 */
#ifdef __aarch64__
#define	LIVEPATCH_MD_POKE	0
#else
#define	LIVEPATCH_MD_POKE	1
#endif

/*
 * Can the first len bytes of the function at addr (size bytes) be
 * replaced?  0, or an errno and a reason: a function too short, or a
 * breakpoint of somebody else in those bytes.  With a len of 0, the
 * question is about the first byte.  Reads the function's first bytes.
 */
int	livepatch_md_check(uintptr_t addr, size_t size, size_t len,
	    const char **why);
/* Is the DTrace SDT tracepoint at addr a jump now, and not its nops? */
bool	livepatch_md_tracepoint_on(uintptr_t addr);
/* Is it still the one nop that sys/sdt.h compiled there? */
bool	livepatch_md_tracepoint_made(uintptr_t addr);
/* That nop, LIVEPATCH_TEXT_MAX bytes at most; returns its length. */
size_t	livepatch_md_tracepoint_nop(uint8_t *insn);
/*
 * What are the len bytes that sdt writes, or would, at a tracepoint: 1 the
 * jump, 0 the nops, -1 neither (a breakpoint of fbt or kinst).
 */
int	livepatch_md_tracepoint_write(const uint8_t *bytes, size_t len);
/* The jump that sdt writes at the tracepoint from; its length or 0. */
size_t	livepatch_md_site_jump(uint8_t *insn, uintptr_t from, uintptr_t to);
/*
 * What makes the code at from lead to to, through the veneer via when that
 * is not 0; returns its length or 0.  An instruction that an indirect
 * branch may land on stays in front of the jump (livepatch_md_head()): the
 * first bytes are then those at from.
 */
size_t	livepatch_md_redirect(uint8_t *insn, uintptr_t from, uintptr_t to,
	    uintptr_t via);
/*
 * How many bytes at the start of the function at addr its redirection
 * leaves as they are: a thread stopped after them has run nothing that the
 * function and its replacement do not share.
 */
size_t	livepatch_md_head(uintptr_t addr);
/*
 * Is the redirection of len bytes at the entry of the function at addr
 * more than one instruction?
 */
bool	livepatch_md_long(uintptr_t addr, size_t len);
/*
 * On arm64 a branch reaches 128 MB, and a module is loaded further from
 * the kernel than that: a function of the kernel leads to its replacement
 * through a veneer, a few instructions in the kernel's own text
 * (sys/arm64/arm64/livepatch_machdep.c), and a function of a module
 * through one at room, LIVEPATCH_VENEER_SIZE executable bytes that the
 * patch brings, or 0.  livepatch_md_veneer() makes one from the function
 * from to to: 0 and its address, or an errno and a reason.  *via is 0
 * where none is used (a module's function without room in reach, amd64).
 * livepatch_md_veneer_free(): nothing leads there and no thread is in it
 * any more.  livepatch_md_veneers(): where those of the kernel are,
 * [*lo, *hi); empty without any.  Under the lock of the subsystem.
 */
int	livepatch_md_veneer(uintptr_t from, uintptr_t to, uintptr_t room,
	    uintptr_t *via, const char **why);
void	livepatch_md_veneer_free(uintptr_t via);
void	livepatch_md_veneers(uintptr_t *lo, uintptr_t *hi);
/*
 * Apply the relocations of a patch against its references by position once
 * more (link_elf_obj_livepatch_relocate(), link_elf_livepatch_relocate()).
 */
int	livepatch_md_relocate(linker_file_t lf);
/* link_elf_obj_livepatch_sum(), link_elf_livepatch_sum(). */
uint32_t livepatch_md_module_sum(linker_file_t lf, uint32_t crc);
/*
 * Write text, with interrupts disabled: with every CPU stopped, or where
 * no CPU runs those bytes meanwhile (a stub; livepatch_md_poke()).
 */
void	livepatch_md_write(uintptr_t addr, const uint8_t *bytes, size_t len);
/* The same for data, read-only or not; at most 8 bytes, in one quadword. */
void	livepatch_md_write_data(uintptr_t addr, const uint8_t *bytes,
	    size_t len);
/* Make this CPU see modified text (serializing instruction). */
void	livepatch_md_sync(void);
/*
 * Write jumps at the entries of functions while the other CPUs run, as
 * Linux's text_poke_bp() does: a breakpoint over the first byte of each
 * entry, then the rest of each jump, then its first byte, each step
 * followed by an interrupt that every CPU takes, so that it sees the text
 * as it is now (the call waits for all of them; a first byte is written
 * once more after that, for QEMU: livepatch_md_poke_first()).  A CPU that meets one
 * of the breakpoints meanwhile goes on where the jump leads
 * (livepatch_md_bpt()).  NMIs and machine checks are held back from the
 * first breakpoint to the last step, as in a stop: their handlers could
 * meet a breakpoint, and the return from it would let the next NMI in
 * while the stack of the last is still in use.  v holds n writes and room
 * for one more, the end of the table that livepatch_md_bpt() reads; the
 * caller may free it when this returns.  Each write starts with a jump
 * (what follows it never runs); EINVAL, with nothing written, otherwise.
 * No thread may be stopped inside the bytes that are replaced: they are
 * written in three steps.
 */
struct livepatch_md_poke {
	uintptr_t	addr;
	const uint8_t	*bytes;
	size_t		len;
	uintptr_t	to;		/* (set) where the jump leads */
};
int	livepatch_md_poke(struct livepatch_md_poke *v, size_t n);
/*
 * Called by the trap code for every breakpoint in kernel mode, before any
 * other handler of breakpoints (sys/amd64/amd64/exception.S; with FRED,
 * trap_fred_k()), with interrupts disabled, while the table is not NULL:
 * 1 when the breakpoint was one of livepatch_md_poke()'s and the frame
 * now leads where its jump does, else 0.
 */
struct trapframe;
extern struct livepatch_md_poke *volatile livepatch_md_pokes;
int	livepatch_md_bpt(struct trapframe *frame);
/*
 * NMIs and a stop.  An NMI does not wait for the CPUs to be released: its
 * handlers could run a function while its entry is written, or the old
 * code of one function and the new code of another.  So the CPU that does
 * the work has the NMIs held back first: livepatch_md_nmi_hold() returns
 * when no other CPU is in an NMI handler, and from then on the handler of
 * an NMI does nothing but note it (livepatch_md_nmi_enter() returns true
 * to trap() and nmi_handle_intr(), which is all the machine-dependent
 * trap code needs to know; an NMI that the first lets go on may still be
 * put off by the second).  After livepatch_md_nmi_release() each CPU
 * sends itself the NMI it has put off (livepatch_md_nmi_resend()), and
 * the handlers find its source as they would have: they ask the sources.
 * The code an NMI runs before it gets to this question cannot be held
 * back and is not to be patched: livepatch_md_untouchable() names it.
 *
 * The same holds for a machine check, with one difference: nothing can
 * send it again.  Its handler asks livepatch_md_mc_enter(), and after the
 * stop the thread that made it goes to each CPU that has put one off
 * (livepatch_md_mc_late()) and calls the handler there
 * (livepatch_md_mc_again()), which reads what the processor recorded.  A
 * machine check that the interrupted code cannot be returned to after is
 * not put off: the kernel stops for it at once.
 */
void	livepatch_md_nmi_hold(void);
void	livepatch_md_nmi_release(void);
void	livepatch_md_nmi_resend(void);
bool	livepatch_md_nmi_enter(void);
void	livepatch_md_nmi_exit(void);
bool	livepatch_md_mc_enter(void);
void	livepatch_md_mc_exit(void);
bool	livepatch_md_mc_late(u_int cpu);
void	livepatch_md_mc_again(void);
/* NULL, or why a patch cannot have the kernel's function of that name. */
const char *livepatch_md_untouchable(const char *name);
/*
 * Live part of a thread's kernel stack, [*lo, *hi).  running_sp is where
 * the live part of a thread on a CPU begins, or 0 for one that is switched
 * out.
 */
void	livepatch_md_stack(struct thread *td, uintptr_t running_sp,
	    uintptr_t *lo, uintptr_t *hi);
/*
 * A word of a stack as an address: arm64 may sign the return addresses it
 * saves (PAC), in the bits that every address of the kernel has set.
 */
#ifdef __aarch64__
#define	LIVEPATCH_ADDR(v)	ADDR_MAKE_CANONICAL((uintptr_t)(v))
#else
#define	LIVEPATCH_ADDR(v)	((uintptr_t)(v))
#endif
/*
 * The address a thread that is switched out goes on at, where its switch
 * has not left it on the stack (arm64: the link register, in the pcb); 0
 * on amd64, where livepatch_md_switch_ret() finds it.
 */
uintptr_t livepatch_md_switch_pc(struct thread *td);
/* The registers that its switch saved, *n of them. */
const uintptr_t *livepatch_md_switch_regs(struct thread *td, size_t *n);
/*
 * Does a word found on a stack place the thread in code?  v (> lo) is a
 * return address after a call that lies in [lo, v); the word at w, on a
 * stack ending at top, is the program counter of an interrupted kernel
 * context.  Other values (stale data, function pointers) are neither.
 */
bool	livepatch_md_retaddr(uintptr_t v, uintptr_t lo);
bool	livepatch_md_trappc(const uintptr_t *w, uintptr_t top);
/*
 * An interrupted context whose program counter, pc, lies in memory where
 * DTrace runs copies of instructions (sys/textown.h; the memory ends at
 * end): where it goes on in the function in (lo, hi], or pc itself when
 * the copy does not say which function it is of; 0 when it goes on
 * elsewhere.
 */
uintptr_t livepatch_md_copy(uintptr_t pc, uintptr_t end, uintptr_t lo,
	    uintptr_t hi);
/*
 * Where the LIVEPATCH_BRANCH_LEN bytes at at lead when they are a branch
 * that is always taken and is no call; 0 otherwise.
 */
uintptr_t livepatch_md_branch(uintptr_t at);
/*
 * Frame pointers, for telling a return address that a call has left on a
 * stack from an older one that nothing was written over since.
 * livepatch_md_frame(): the frame pointer of a thread that is switched
 * out.  livepatch_md_frame_up(): the frame of the caller of the function
 * with the frame fp, on a stack that ends at top; 0 where the chain ends
 * or does not look like one.  livepatch_md_call_target(): the function
 * called by the call that v returns from (it lies in [lo, v)); 0 when it
 * calls through a pointer or the bytes can be read both ways.
 * livepatch_md_plt(): when the LIVEPATCH_PLT_LEN bytes at at are an entry
 * of a module's procedure linkage table, where the address lies that it
 * jumps to; 0 otherwise.
 * livepatch_md_step(): what the instruction at offset at of the n bytes of
 * a function at p, which has no frame yet, does to its way: goes on to
 * the next one, len bytes on (ON), makes the frame there (FRAME), leaves
 * the function or stops the kernel (END), jumps to offset to, always
 * (JUMP) or on a condition (COND); an offset of n or more, counted modulo
 * 2^64, is outside the function.  DOUBT is every other: a call, a jump
 * through a pointer, a breakpoint, what changes the registers of the
 * frame or cannot be read.  livepatch_md_text(): whether
 * len bytes at addr are text of the kernel itself.
 * livepatch_md_switch_ret(): the address that the call of the switch
 * returns to in a thread that is switched out, whose stack is [lo, hi),
 * and in *own where the words of the function it returns to begin; 0
 * when it is not known.
 */
uintptr_t livepatch_md_frame(struct thread *td);
uintptr_t livepatch_md_switch_ret(struct thread *td, uintptr_t lo,
	    uintptr_t hi, uintptr_t *own);
uintptr_t livepatch_md_frame_up(uintptr_t fp, uintptr_t top);
uintptr_t livepatch_md_call_target(uintptr_t v, uintptr_t lo);
#define	LIVEPATCH_PLT_LEN	20
uintptr_t livepatch_md_plt(uintptr_t at);
enum livepatch_step {
	LIVEPATCH_STEP_DOUBT,
	LIVEPATCH_STEP_ON,
	LIVEPATCH_STEP_FRAME,
	LIVEPATCH_STEP_END,
	LIVEPATCH_STEP_JUMP,
	LIVEPATCH_STEP_COND
};
enum livepatch_step livepatch_md_step(const uint8_t *p, size_t n, size_t at,
	    size_t *len, size_t *to);
bool	livepatch_md_text(uintptr_t addr, size_t len);
/*
 * For a switch thread by thread.  How many of the bytes at text, the
 * first of a function of size bytes (LIVEPATCH_TEXT_MAX of them are
 * read, or all it has), a stub has to run in the function's place: whole
 * instructions that cover the redirecting one and do the same wherever
 * they are, or can be made to (livepatch_md_stub()).  0 when the function
 * does not start with such instructions, when one of them is a jump at
 * another of them after the first, or when the stub has no room for them
 * as it writes them (a short jump on a condition is four bytes longer
 * there).
 * That no jump of the rest of the function aims at one of them after the
 * first is another question (livepatch_md_entry_jumps()): this one reads
 * no more than the entry.
 */
size_t	livepatch_md_entry(const uint8_t *text, size_t size);
/*
 * Whether the first of those instructions covers the redirecting one
 * alone, as the nop of -fpatchable-function-entry=5 does: then no thread
 * can be stopped inside what the redirecting instruction replaces.
 */
bool	livepatch_md_entry_single(const uint8_t *text, size_t n);
/*
 * Whether a jump of the function at text, size bytes long, aims at one of
 * its first len bytes after the very first, where another thread may be
 * running the copy in the stub: what is wrong with it, or NULL.  The
 * function is read from its instruction len bytes in to its end; one that
 * cannot be read so (a breakpoint in the middle of it, data among its
 * code) is not switched thread by thread.
 */
const char *livepatch_md_entry_jumps(const uint8_t *text, size_t size,
	    size_t len);
/*
 * The code of the stub at address at (LIVEPATCH_STUB_SIZE bytes): a thread
 * with TDF_LIVEPATCH goes to on, any other to off.  One of the two may be
 * 0, the function's own code: the len bytes at entry, then the rest of the
 * function at resume.  An instruction among them that addresses memory by
 * the program counter gets the displacement that reaches the same place
 * from the stub, and a jump on a condition a distance of 32 bits to where
 * it aimed; a call leaves the return address that it leaves in the
 * function (livepatch_retaddr() in kern_livepatch.c).  On arm64 the stub is reached through a veneer, like a
 * replacement, and what that took back of the entry is done again before
 * them; an address relative to the program counter is loaded there, and a
 * test that branches chooses between two addresses.  0, or ERANGE for a
 * target out of reach.
 */
int	livepatch_md_stub(uint8_t *code, uintptr_t at, uintptr_t on,
	    uintptr_t off, const uint8_t *entry, size_t len, uintptr_t resume);

#endif /* _KERNEL */

#endif /* !_SYS_LIVEPATCH_H_ */
