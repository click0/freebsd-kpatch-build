/*
 * kpbmod_fault.c — test module, a page fault that takes its time
 * (kpatch-build)
 *
 * For tests/realkernel/dtrace.vm: a write of 1 to debug.kpbmod.fault
 * calls kpbmod_fault_read(), which reads a word of memory whose page is
 * not there.  The page comes when 0 is written, and the writer of the 1
 * sleeps in the fault until then: its stack has the address of the one
 * instruction that reads as the program counter of an interrupted
 * context, or, with a probe of DTrace's kinst on that instruction, the
 * address of kinst's copy of it.  A read gives the number of threads
 * asleep so, and debug.kpbmod.fault_got is what the last call returned:
 * 1, for the word is zero.
 *
 * For tests/realkernel/busy.vm: a write of 2 calls kpbmod_moved_read()
 * for the same.  On arm64 its instruction that reads is not in it, but
 * behind the code of this file with a branch back, as the linker does it
 * for an erratum of the Cortex-A53 (--fix-cortex-a53-843419) in some
 * functions of the kernel.  What it returns is 2.
 *
 * A file of its own, so that the lines of the others, which the patches
 * for them name, stay where they are.
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.3.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/lock.h>
#include <sys/mutex.h>
#include <sys/rwlock.h>
#include <sys/sysctl.h>

#include <vm/vm.h>
#include <vm/vm_param.h>
#include <vm/pmap.h>
#include <vm/vm_extern.h>
#include <vm/vm_kern.h>
#include <vm/vm_map.h>
#include <vm/vm_object.h>
#include <vm/vm_page.h>
#include <vm/vm_pager.h>

#include "kpbmod.h"

static int kpbmod_fault_held;	/* threads asleep in the fault */
static int kpbmod_fault_gen;	/* a write of 0 moves it on */
static int kpbmod_fault_reads;	/* calls of kpbmod_fault_read() */
SYSCTL_INT(_debug_kpbmod, OID_AUTO, fault_reads, CTLFLAG_RD,
    &kpbmod_fault_reads, 0, "calls of kpbmod_fault_read()");
static int kpbmod_fault_got;
SYSCTL_INT(_debug_kpbmod, OID_AUTO, fault_got, CTLFLAG_RD,
    &kpbmod_fault_got, 0, "what kpbmod_fault_read() returned last");

/* The pager of the memory: a page of zeros, when it is told to. */
static int
kpbmod_fault_populate(vm_object_t object, vm_pindex_t pidx, int fault_type,
    vm_prot_t max_prot, vm_pindex_t *first, vm_pindex_t *last)
{
	int gen;

	VM_OBJECT_WUNLOCK(object);
	gen = atomic_load_int(&kpbmod_fault_gen);
	atomic_add_int(&kpbmod_fault_held, 1);
	while (atomic_load_int(&kpbmod_fault_gen) == gen)
		tsleep(&kpbmod_fault_gen, 0, "kpbflt", hz / 10);
	atomic_subtract_int(&kpbmod_fault_held, 1);
	VM_OBJECT_WLOCK(object);
	return (default_phys_pg_ops.phys_pg_populate(object, pidx, fault_type,
	    max_prot, first, last));
}

static struct phys_pager_ops kpbmod_fault_ops;

/*
 * What a patch changes.  The word is read behind the bytes that a jump at
 * the entry replaces.
 */
static __noinline int
kpbmod_fault_read(const volatile int *p)
{
	int v;

	atomic_add_int(&kpbmod_fault_reads, 1);
	v = *p;
	return (v + 1);
}

/* The same, with the instruction that reads elsewhere. */
static __noinline int
kpbmod_moved_read(const volatile int *p)
{
	int v;

	atomic_add_int(&kpbmod_fault_reads, 1);
#ifdef __aarch64__
	__asm __volatile(
	    "	b	1f		\n"
	    "2:				\n"
	    "	.subsection 1		\n"
	    "1:	ldr	%w0, [%1]	\n"
	    "	b	2b		\n"
	    "	.previous		\n"
	    : "=r" (v) : "r" (p) : "memory");
#else
	v = *p;
#endif
	return (v + 2);
}

static int
kpbmod_fault(SYSCTL_HANDLER_ARGS)
{
	vm_object_t object;
	vm_offset_t addr;
	int error, v;

	v = atomic_load_int(&kpbmod_fault_held);
	error = sysctl_handle_int(oidp, &v, 0, req);
	if (error != 0 || req->newptr == NULL)
		return (error);
	if (v == 0) {
		atomic_add_int(&kpbmod_fault_gen, 1);
		wakeup(&kpbmod_fault_gen);
		return (0);
	}
	object = phys_pager_allocate(NULL, &kpbmod_fault_ops, NULL, PAGE_SIZE,
	    VM_PROT_READ, 0, NULL);
	if (object == NULL)
		return (ENOMEM);
	addr = vm_map_min(kernel_map);
	if (vm_map_find(kernel_map, object, 0, &addr, PAGE_SIZE, 0,
	    VMFS_ANY_SPACE, VM_PROT_READ, VM_PROT_READ, 0) != KERN_SUCCESS) {
		vm_object_deallocate(object);
		return (ENOMEM);
	}
	if (v == 2)
		kpbmod_fault_got = kpbmod_moved_read((const int *)addr);
	else
		kpbmod_fault_got = kpbmod_fault_read((const int *)addr);
	vm_map_remove(kernel_map, addr, addr + PAGE_SIZE);
	return (0);
}
SYSCTL_PROC(_debug_kpbmod, OID_AUTO, fault,
    CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_MPSAFE, NULL, 0, kpbmod_fault, "I",
    "a write keeps the writer asleep in a page fault until 0 is written");

static void
kpbmod_fault_init(void *arg __unused)
{

	kpbmod_fault_ops = default_phys_pg_ops;
	kpbmod_fault_ops.phys_pg_populate = kpbmod_fault_populate;
}
SYSINIT(kpbmod_fault, SI_SUB_DRIVERS, SI_ORDER_FIRST, kpbmod_fault_init,
    NULL);
