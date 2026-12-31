/*
 * Copyright (c) 2026 Vladyslav V. Prodan
 *
 * SPDX-License-Identifier: BSD-2-Clause
 */

/*
 * livepatch_machdep.c — kernel live patching: amd64 text redirection (kpatch-build)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

/*
 * A patched function starts with 'jmp rel32' (5 bytes) to its
 * replacement.  The bytes are written by one CPU while every other CPU
 * spins in a rendezvous with interrupts disabled (sys/kern/kern_livepatch.c),
 * so no CPU can execute them half written; each CPU then executes a
 * serializing instruction before it returns to other code.  No frame
 * layout is assumed: any function of at least 5 bytes qualifies.
 * Jumps that no thread can be stopped inside the bytes of may be written
 * while the other CPUs run instead, as Linux does: a breakpoint first,
 * whose handler goes where the jump leads (livepatch_md_poke()).
 *
 * While a set is switched thread by thread, the jump leads to a stub:
 *
 *	mov	%gs:pc_curthread, %r11
 *	testl	$TDF_LIVEPATCH, td_flags(%r11)
 *	jnz	<code for a thread that has not moved yet>
 *	jmp	<code for one that has>
 *
 * %r11 and the flags hold nothing at the entry of a function.  Where one
 * of the two is the function's own code, the stub ends with the
 * instructions that the jump at the entry has replaced and a jump to the
 * one after them.  That limits such a switch to functions that start with
 * instructions which can run at another address (livepatch_md_entry()).
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/bus.h>
#include <sys/endian.h>
#include <sys/errno.h>
#include <sys/kernel.h>
#include <sys/pcpu.h>
#include <sys/proc.h>
#include <sys/smp.h>
#include <sys/sysctl.h>
#include <sys/livepatch.h>

#include <vm/vm.h>
#include <vm/pmap.h>
#include <vm/vm_param.h>

#include <machine/atomic.h>
#include <machine/cpu.h>
#include <machine/cpufunc.h>
#include <machine/intr_machdep.h>
#include <machine/md_var.h>
#include <machine/pcb.h>
#include <machine/psl.h>
#include <machine/segments.h>
#include <machine/specialreg.h>

#include <x86/apicvar.h>
#include <x86/mca.h>

#define	LIVEPATCH_JMP		0xe9
#define	LIVEPATCH_JMP_LEN	5
#define	LIVEPATCH_JMP8		0xeb	/* jmp rel8 */
#define	LIVEPATCH_RET		0xc3
#define	LIVEPATCH_INT3		0xcc
#define	LIVEPATCH_CALL		0xe8	/* call rel32 */
#define	LIVEPATCH_CALL_LEN	5
#define	LIVEPATCH_GRP5		0xff	/* call *r/m is ff /2 */
#define	LIVEPATCH_PUSH		0x68	/* push $imm32 */
#define	LIVEPATCH_JCC_LEN	6	/* 0f 8x rel32 */
#define	LIVEPATCH_JNZ		0x85
#define	LIVEPATCH_JZ		0x84

bool
livepatch_md_tracepoint_on(uintptr_t addr)
{
	return (*(const volatile uint8_t *)addr == LIVEPATCH_JMP);
}

/*
 * A tracepoint that never was a jump is the instruction of
 * _SDT_ASM_PATCH_INSTR (nopw 0(%rax,%rax,1)): one instruction, which no
 * thread can be in the middle of.  Once sdt has had a jump there it puts
 * back five nops of a byte each, and that site is its own to write; or,
 * in a newer kernel, this instruction again.
 */
static const uint8_t livepatch_md_made[LIVEPATCH_JMP_LEN] =
    { 0x66, 0x0f, 0x1f, 0x04, 0x00 };

bool
livepatch_md_tracepoint_made(uintptr_t addr)
{
	return (memcmp((const void *)addr, livepatch_md_made,
	    sizeof(livepatch_md_made)) == 0);
}

size_t
livepatch_md_tracepoint_nop(uint8_t *insn)
{
	memcpy(insn, livepatch_md_made, sizeof(livepatch_md_made));
	return (sizeof(livepatch_md_made));
}

int
livepatch_md_tracepoint_write(const uint8_t *bytes, size_t len)
{
	size_t i;

	/* The breakpoints of fbt and kinst are shorter. */
	if (len != LIVEPATCH_JMP_LEN)
		return (-1);
	if (bytes[0] == LIVEPATCH_JMP)
		return (1);
	if (memcmp(bytes, livepatch_md_made, len) == 0)
		return (0);
	for (i = 0; i < len && bytes[i] == 0x90; i++)
		;
	return (i == len ? 0 : -1);
}

size_t
livepatch_md_redirect(uint8_t *insn, uintptr_t from, uintptr_t to,
    uintptr_t via __unused)
{
	int64_t rel;

	rel = (int64_t)(to - (from + LIVEPATCH_JMP_LEN));
	if (rel < INT32_MIN || rel > INT32_MAX)
		return (0);
	insn[0] = LIVEPATCH_JMP;
	le32enc(insn + 1, (uint32_t)(int32_t)rel);
	return (LIVEPATCH_JMP_LEN);
}

size_t
livepatch_md_site_jump(uint8_t *insn, uintptr_t from, uintptr_t to)
{
	return (livepatch_md_redirect(insn, from, to, 0));
}

/* The jump is the function's first instruction, and reaches a module. */
size_t
livepatch_md_head(uintptr_t addr __unused)
{
	return (0);
}

bool
livepatch_md_long(uintptr_t addr __unused, size_t len __unused)
{
	return (false);
}

int
livepatch_md_veneer(uintptr_t from __unused, uintptr_t to __unused,
    uintptr_t room __unused, uintptr_t *via, const char **why __unused)
{
	*via = 0;
	return (0);
}

void
livepatch_md_veneer_free(uintptr_t via __unused)
{
}

void
livepatch_md_veneers(uintptr_t *lo, uintptr_t *hi)
{
	*lo = *hi = 0;
}

int
livepatch_md_relocate(linker_file_t lf)
{
	return (link_elf_obj_livepatch_relocate(lf));
}

uint32_t
livepatch_md_module_sum(linker_file_t lf, uint32_t crc)
{
	return (link_elf_obj_livepatch_sum(lf, crc));
}

/*
 * Kernel text is mapped read-only; with CR0.WP clear the CPU ignores that
 * for supervisor writes.  Interrupts are disabled here.  When the bytes fit
 * in one aligned quadword, they are written with a single store.
 */
void
livepatch_md_write(uintptr_t addr, const uint8_t *bytes, size_t len)
{
	volatile uint64_t *q;
	uintptr_t base;
	uint64_t v;
	u_long cr0;
	u_int shift;
	size_t i;

	cr0 = rcr0();
	load_cr0(cr0 & ~CR0_WP);
	base = addr & ~(uintptr_t)7;
	if (addr + len <= base + 8) {
		q = (volatile uint64_t *)base;
		v = *q;
		for (i = 0; i < len; i++) {
			shift = (addr - base + i) * 8;
			v &= ~((uint64_t)0xff << shift);
			v |= (uint64_t)bytes[i] << shift;
		}
		*q = v;
	} else {
		for (i = 0; i < len; i++)
			((volatile uint8_t *)addr)[i] = bytes[i];
	}
	load_cr0(cr0);
}

void
livepatch_md_write_data(uintptr_t addr, const uint8_t *bytes, size_t len)
{
	livepatch_md_write(addr, bytes, len);
}

void
livepatch_md_sync(void)
{
	u_int regs[4];

	do_cpuid(0, regs);
}

/*
 * NMIs while the CPUs are stopped, or while breakpoints stand at entries
 * (livepatch_md_poke()); sys/livepatch.h.  The state is NONE, or OTHERS
 * while the working CPU waits for the handlers that had begun on the
 * other CPUs (its own still run: one of them may be the request of a
 * debugger or a panic to stop), or ALL.  A handler tells that it runs
 * before it asks for the state, and the working CPU sets the state
 * before it looks for handlers, each with a full barrier in between: one
 * of the two sees the other.
 *
 * A machine check does not wait either, and is no interrupt that could be
 * sent again: its handler asks the same question (livepatch_md_mc_enter()),
 * counts among the handlers that run, and one that is put off is handled
 * by a call of mca_intr() on its CPU after the stop
 * (livepatch_md_mc_again()).
 */
#define	LIVEPATCH_NMI_NONE	0
#define	LIVEPATCH_NMI_OTHERS	1
#define	LIVEPATCH_NMI_ALL	2

static volatile u_int livepatch_nmi_state;
static u_int livepatch_nmi_cpu;			/* the working CPU */
static volatile u_int livepatch_nmi_in[MAXCPU];	/* handlers running */
static volatile u_int livepatch_nmi_late[MAXCPU];	/* one was put off */
static volatile u_int livepatch_mc_late[MAXCPU];	/* one was put off */
static u_long livepatch_nmi_held;
static u_long livepatch_nmi_resent;
static u_long livepatch_mc_seen;
static u_long livepatch_mc_held;
static u_long livepatch_mc_handled;

SYSCTL_DECL(_kern_patch);
SYSCTL_ULONG(_kern_patch, OID_AUTO, nmi_held, CTLFLAG_RD,
    &livepatch_nmi_held, 0,
    "NMIs that came while every CPU was stopped, or entries were written "
    "with a breakpoint first, and were put off");
SYSCTL_ULONG(_kern_patch, OID_AUTO, nmi_resent, CTLFLAG_RD,
    &livepatch_nmi_resent, 0,
    "Times a CPU sent itself an NMI that was put off");
SYSCTL_ULONG(_kern_patch, OID_AUTO, mc_seen, CTLFLAG_RD,
    &livepatch_mc_seen, 0,
    "Times the handler of machine checks asked whether CPUs are stopped");
SYSCTL_ULONG(_kern_patch, OID_AUTO, mc_held, CTLFLAG_RD,
    &livepatch_mc_held, 0,
    "Machine checks that came while every CPU was stopped, or entries were "
    "written with a breakpoint first, and were put off");
SYSCTL_ULONG(_kern_patch, OID_AUTO, mc_again, CTLFLAG_RD,
    &livepatch_mc_handled, 0,
    "Times a CPU ran the handler for machine checks that were put off");

void
livepatch_md_nmi_hold(void)
{
#ifdef SMP
	u_int cpu;

	livepatch_nmi_cpu = PCPU_GET(cpuid);
	atomic_store_int(&livepatch_nmi_state, LIVEPATCH_NMI_OTHERS);
	atomic_thread_fence_seq_cst();
	CPU_FOREACH(cpu) {
		if (cpu == livepatch_nmi_cpu)
			continue;
		while (atomic_load_int(&livepatch_nmi_in[cpu]) != 0)
			cpu_spinwait();
	}
	atomic_store_int(&livepatch_nmi_state, LIVEPATCH_NMI_ALL);
	atomic_thread_fence_seq_cst();
#endif
}

void
livepatch_md_nmi_release(void)
{
	atomic_store_rel_int(&livepatch_nmi_state, LIVEPATCH_NMI_NONE);
}

/*
 * Runs on each CPU after the release, in the code the NMIs interrupted:
 * what its handler noted cannot change under this.  The NMI goes to this
 * CPU by its APIC id (the shorthand for "self" is defined for interrupts
 * with a vector only).
 */
void
livepatch_md_nmi_resend(void)
{
#ifdef SMP
	u_int cpu;

	cpu = PCPU_GET(cpuid);
	if (atomic_readandclear_int(&livepatch_nmi_late[cpu]) == 0)
		return;
	atomic_add_long(&livepatch_nmi_resent, 1);
	lapic_ipi_vectored(IPI_NMI_FIRST, PCPU_GET(apic_id));
#endif
}

/* Called by nmi_handle_intr(): true when the NMI is put off. */
bool
livepatch_md_nmi_enter(void)
{
	u_int cpu, state;

	cpu = PCPU_GET(cpuid);
	atomic_add_int(&livepatch_nmi_in[cpu], 1);	/* a full barrier */
	state = atomic_load_int(&livepatch_nmi_state);
	if (state == LIVEPATCH_NMI_ALL || (state == LIVEPATCH_NMI_OTHERS &&
	    cpu != livepatch_nmi_cpu)) {
		atomic_store_int(&livepatch_nmi_late[cpu], 1);
		atomic_add_long(&livepatch_nmi_held, 1);
		atomic_subtract_int(&livepatch_nmi_in[cpu], 1);
		return (true);
	}
	return (false);
}

void
livepatch_md_nmi_exit(void)
{
	atomic_subtract_int(&livepatch_nmi_in[PCPU_GET(cpuid)], 1);
}

/*
 * Called by mca_intr(): true when the machine check is put off.  Only
 * one that the interrupted code can be returned to after (RIPV): for any
 * other the handler stops the kernel, and that does not wait.  The
 * processor shuts down at a machine check that comes while the last is
 * marked as in progress, so the mark is taken away as the handler would
 * have at its end; what the banks hold stays for the call after the
 * release, which reads the state again.
 */
bool
livepatch_md_mc_enter(void)
{
	uint64_t mcg;
	u_int cpu, state;

	cpu = PCPU_GET(cpuid);
	atomic_add_long(&livepatch_mc_seen, 1);
	atomic_add_int(&livepatch_nmi_in[cpu], 1);	/* a full barrier */
	state = atomic_load_int(&livepatch_nmi_state);
	if ((state == LIVEPATCH_NMI_ALL || (state == LIVEPATCH_NMI_OTHERS &&
	    cpu != livepatch_nmi_cpu)) && (cpu_feature & CPUID_MCA) != 0) {
		mcg = rdmsr(MSR_MCG_STATUS);
		if ((mcg & MCG_STATUS_RIPV) != 0) {
			atomic_store_int(&livepatch_mc_late[cpu], 1);
			atomic_add_long(&livepatch_mc_held, 1);
			wrmsr(MSR_MCG_STATUS, mcg & ~MCG_STATUS_MCIP);
			atomic_subtract_int(&livepatch_nmi_in[cpu], 1);
			return (true);
		}
	}
	return (false);
}

void
livepatch_md_mc_exit(void)
{
	atomic_subtract_int(&livepatch_nmi_in[PCPU_GET(cpuid)], 1);
}

/* Whether a CPU has put a machine check off (any context). */
bool
livepatch_md_mc_late(u_int cpu)
{
	return (atomic_load_int(&livepatch_mc_late[cpu]) != 0);
}

/*
 * The handler of machine checks, for those this CPU has put off: it
 * finds in the banks what they left, however many they were.  Called
 * after the stop by a thread that is bound to the CPU, not in the stop:
 * the handler queues a task for what it has recorded, and the action of
 * a rendezvous may not make a thread runnable.
 */
void
livepatch_md_mc_again(void)
{
	critical_enter();
	if (atomic_readandclear_int(&livepatch_mc_late[PCPU_GET(cpuid)]) != 0) {
		atomic_add_long(&livepatch_mc_handled, 1);
		mca_intr();
	}
	critical_exit();
}

/*
 * Writes with the other CPUs running (sys/livepatch.h).  The table of the
 * breakpoints is read by the trap code, which tests it before it calls
 * livepatch_md_bpt(): one load for every other breakpoint.
 */
struct livepatch_md_poke *volatile livepatch_md_pokes;
static u_long livepatch_md_pokes_made;
static u_long livepatch_md_poke_traps;
static u_int livepatch_md_poke_wait;

SYSCTL_ULONG(_kern_patch, OID_AUTO, pokes, CTLFLAG_RD,
    &livepatch_md_pokes_made, 0,
    "Times that entries were written while the other CPUs ran, a "
    "breakpoint first");
SYSCTL_ULONG(_kern_patch, OID_AUTO, poke_traps, CTLFLAG_RD,
    &livepatch_md_poke_traps, 0,
    "Times that a CPU met such a breakpoint and went on where the jump "
    "leads");
SYSCTL_UINT(_kern_patch, OID_AUTO, poke_wait, CTLFLAG_RW,
    &livepatch_md_poke_wait, 0,
    "Milliseconds the breakpoints of such a write stay before the jumps "
    "are written (for tests; at most 1000)");

int
livepatch_md_bpt(struct trapframe *frame)
{
	const struct livepatch_md_poke *v;
	uintptr_t at;

	v = (const struct livepatch_md_poke *)atomic_load_acq_ptr(
	    (volatile uintptr_t *)&livepatch_md_pokes);
	if (v == NULL)
		return (0);
	/* The trap leaves the address after the breakpoint. */
	at = frame->tf_rip - 1;
	for (; v->addr != 0; v++) {
		if (v->addr == at) {
			frame->tf_rip = v->to;
			atomic_add_long(&livepatch_md_poke_traps, 1);
			return (1);
		}
	}
	return (0);
}

static void
livepatch_md_poke_write(uintptr_t addr, const uint8_t *bytes, size_t len)
{
	register_t intr;

	intr = intr_disable();
	livepatch_md_write(addr, bytes, len);
	intr_restore(intr);
}

/*
 * The first byte of every entry: the breakpoint, or that of the jump.
 * Each such step is made twice, the second time after the round that
 * follows the first, with the same byte.  On hardware the second write
 * changes nothing.  QEMU's TCG translates text into code of its own, and
 * may finish, after the byte is written, a translation of the entry that
 * it began before, and keep it: a CPU then meets the breakpoint after the
 * table is gone (seen in the DEBUG suite, 4 CPUs).  The round has waited
 * for such a translation to be finished, and a write to its page makes
 * QEMU throw it away.
 */
static void
livepatch_md_poke_first(const struct livepatch_md_poke *v, size_t n,
    bool bpt)
{
	static const uint8_t int3 = LIVEPATCH_INT3;
	size_t i;

	for (i = 0; i < n; i++)
		livepatch_md_poke_write(v[i].addr, bpt ? &int3 : v[i].bytes, 1);
}

/*
 * The action of a round: every CPU, this one included, executes a
 * serializing instruction after the text it may run was written, and none
 * is any longer in a handler of a breakpoint that began before (they run
 * with interrupts disabled).  The last round also sends the NMIs that
 * were put off.
 */
static void
livepatch_md_poke_sync(void *arg)
{
	livepatch_md_sync();
	if (arg != NULL)
		livepatch_md_nmi_resend();
}

static void
livepatch_md_poke_round(bool last)
{
	static int resend;

	smp_rendezvous(smp_no_rendezvous_barrier, livepatch_md_poke_sync,
	    smp_no_rendezvous_barrier, last ? &resend : NULL);
}

int
livepatch_md_poke(struct livepatch_md_poke *v, size_t n)
{
	size_t i;
	u_int ms;

	for (i = 0; i < n; i++) {
		if (v[i].addr == 0 || v[i].len < LIVEPATCH_JMP_LEN ||
		    v[i].len > LIVEPATCH_TEXT_MAX ||
		    v[i].bytes[0] != LIVEPATCH_JMP)
			return (EINVAL);
		v[i].to = v[i].addr + LIVEPATCH_JMP_LEN +
		    (intptr_t)(int32_t)le32dec(v[i].bytes + 1);
	}
	v[n].addr = 0;
	v[n].to = 0;
	/*
	 * Not preempted while the breakpoints stand: the NMIs of every CPU
	 * wait for the end, which must not wait for a thread of higher
	 * priority.  The rounds are interrupts, which still come.
	 */
	critical_enter();
	atomic_store_rel_ptr((volatile uintptr_t *)&livepatch_md_pokes,
	    (uintptr_t)v);
	/* Where the jumps lead is written already: no CPU has an old view. */
	livepatch_md_poke_round(false);
	livepatch_md_nmi_hold();
	livepatch_md_poke_first(v, n, true);
	livepatch_md_poke_round(false);
	livepatch_md_poke_first(v, n, true);
	ms = atomic_load_int(&livepatch_md_poke_wait);
	if (ms != 0)
		DELAY(MIN(ms, 1000) * 1000);
	for (i = 0; i < n; i++)
		livepatch_md_poke_write(v[i].addr + 1, v[i].bytes + 1,
		    v[i].len - 1);
	livepatch_md_poke_round(false);
	livepatch_md_poke_first(v, n, false);
	livepatch_md_poke_round(false);
	livepatch_md_poke_first(v, n, false);
	livepatch_md_poke_round(false);
	/* No CPU can run a breakpoint of these any more. */
	atomic_store_rel_ptr((volatile uintptr_t *)&livepatch_md_pokes, 0);
	livepatch_md_nmi_release();
	livepatch_md_poke_round(true);
	critical_exit();
	atomic_add_long(&livepatch_md_pokes_made, 1);
	return (0);
}

void
livepatch_md_stack(struct thread *td, uintptr_t running_sp, uintptr_t *lo,
    uintptr_t *hi)
{
	uintptr_t base, top, sp;

	base = (uintptr_t)td->td_kstack;
	top = base + ptoa(td->td_kstack_pages);
	if ((uintptr_t)td->td_md.md_stack_base > base &&
	    (uintptr_t)td->td_md.md_stack_base <= top)
		top = (uintptr_t)td->td_md.md_stack_base;
	sp = running_sp != 0 ? running_sp : td->td_pcb->pcb_rsp;
	/* Outside the stack (thread never ran, IST stack): all of it. */
	if (sp < base || sp >= top)
		sp = base;
	*lo = sp;
	*hi = top;
}

/* cpu_switch() leaves the address it returns to on the stack. */
uintptr_t
livepatch_md_switch_pc(struct thread *td __unused)
{
	return (0);
}

const uintptr_t *
livepatch_md_switch_regs(struct thread *td, size_t *n)
{
	const struct pcb *pcb;

	pcb = td->td_pcb;
	*n = (offsetof(struct pcb, pcb_rbx) - offsetof(struct pcb, pcb_r15)) /
	    sizeof(uintptr_t) + 1;
	return ((const uintptr_t *)&pcb->pcb_r15);
}

/*
 * Frame pointers (sys/livepatch.h).  The kernel is compiled to keep
 * them: a function pushes %rbp and points it at that word before
 * anything else, so the word at a frame pointer is the frame pointer of
 * the caller and the word above it the address the function returns to.
 * %rbp of a thread that is switched out is what cpu_switch() saved.
 */
uintptr_t
livepatch_md_frame(struct thread *td)
{
	return (td->td_pcb->pcb_rbp);
}

/*
 * cpu_switch() saves the stack pointer it was called with, at which the
 * address it returns to lies, and that address as the program counter.
 * A thread that has never run has other values there.
 */
uintptr_t
livepatch_md_switch_ret(struct thread *td, uintptr_t lo, uintptr_t hi,
    uintptr_t *own)
{
	uintptr_t at;

	at = td->td_pcb->pcb_rsp;
	if (at != lo || at >= hi || hi - at < sizeof(uintptr_t) ||
	    (at & (sizeof(uintptr_t) - 1)) != 0 ||
	    *(const uintptr_t *)at != td->td_pcb->pcb_rip)
		return (0);
	*own = at + sizeof(uintptr_t);
	return (td->td_pcb->pcb_rip);
}

uintptr_t
livepatch_md_frame_up(uintptr_t fp, uintptr_t top)
{
	uintptr_t up;

	/*
	 * Compared without a sum, which could wrap: the outermost frame of a
	 * thread that came from user mode keeps the program's %rbp, which
	 * can be anything (-8 and two words end at 8).
	 */
	up = *(const uintptr_t *)fp;
	if (up <= fp || (up & (sizeof(uintptr_t) - 1)) != 0 || up >= top ||
	    top - up < 2 * sizeof(uintptr_t))
		return (0);
	/* What a frame returns to is code of the kernel or of a module. */
	if (((const uintptr_t *)up)[1] < KERNBASE)
		return (0);
	return (up);
}

bool
livepatch_md_text(uintptr_t addr, size_t len)
{
	return (addr >= (uintptr_t)btext && addr < (uintptr_t)etext &&
	    len <= (uintptr_t)etext - addr);
}

/*
 * Whether the word at w is the %rip of a context interrupted in the
 * kernel: the hardware part of a trap frame follows it (%cs with the
 * kernel code selector, then %rflags with bit 1 set and nothing above the
 * ID bit).  An interrupt, an exception or the rendezvous IPI leaves such a
 * frame on the stack of the thread it stopped.  top is the end of the
 * stack; nothing at or above it is read.
 */
bool
livepatch_md_trappc(const uintptr_t *w, uintptr_t top)
{
	uintptr_t cs, rflags;

	if ((uintptr_t)(w + 3) > top)
		return (false);
	cs = w[1] & 0xffff;		/* FRED keeps event data above it */
	rflags = w[2];
	return (cs == GSEL(GCODE_SEL, SEL_KPL) &&
	    (rflags & PSL_RESERVED_DEFAULT) != 0 &&
	    (rflags & ~(uintptr_t)(PSL_ID | (PSL_ID - 1))) == 0);
}

/*
 * Where a context goes on that was interrupted in a copy of an instruction
 * with a probe of DTrace's kinst on it.  Behind the copy stands
 * 'jmp *0(%rip)' and the address of the instruction that follows the
 * original.  The context runs what is there now, so what is there now
 * answers for it: a live one meets that jump within the length of an
 * instruction, and one left over on the stack may meet the jump of a
 * later copy, or none.  The jump is looked for at every byte, and not
 * behind an instruction whose length is worked out: bytes of the copy
 * that look like it add an address to compare and hide none.
 */
#define	LIVEPATCH_COPY_MAX	15	/* bytes of one instruction */

uintptr_t
livepatch_md_copy(uintptr_t pc, uintptr_t end, uintptr_t lo, uintptr_t hi)
{
	static const uint8_t jmp[] = { 0xff, 0x25, 0, 0, 0, 0 };
	uintptr_t at, to;

	for (at = pc; at <= pc + LIVEPATCH_COPY_MAX; at++) {
		if (end - at < sizeof(jmp) + sizeof(to))
			break;
		if (memcmp((const void *)at, jmp, sizeof(jmp)) != 0)
			continue;
		memcpy(&to, (const void *)(at + sizeof(jmp)), sizeof(to));
		if (to > lo && to <= hi)
			return (to);
	}
	return (0);
}

uintptr_t
livepatch_md_branch(uintptr_t at __unused)
{

	return (0);
}

/*
 * Length of what a compiler may put before the first instruction of a
 * function, at p (n bytes are readable), else 0: endbr64, and nop in its
 * forms of one to fifteen bytes (90 and 0f 1f /0, after any number of
 * 66, the longer one also after a 2e behind them), which is what
 * -fpatchable-function-entry puts first and what aligns the head of a
 * loop.  No instruction has more than fifteen bytes.
 */
#define	LIVEPATCH_INSN_MAX	15

static size_t
livepatch_md_pad(const uint8_t *p, size_t n)
{
	size_t i;
	uint8_t m;

	if (n >= 4 && p[0] == 0xf3 && p[1] == 0x0f && p[2] == 0x1e &&
	    p[3] == 0xfa)
		return (4);				/* endbr64 */
	for (i = 0; i < n && i < LIVEPATCH_INSN_MAX && p[i] == 0x66; i++)
		;
	if (i < n && p[i] == 0x90)			/* nop */
		return (i + 1 <= LIVEPATCH_INSN_MAX ? i + 1 : 0);
	if (i < n && p[i] == 0x2e)			/* %cs: of a long one */
		i++;
	if (n - i >= 3 && p[i] == 0x0f && p[i + 1] == 0x1f &&
	    (p[i + 2] & 0x38) == 0) {			/* nop r/m */
		m = p[i + 2];
		i += 3;
		if ((m >> 6) != 3 && (m & 7) == 4) {	/* SIB */
			if (i >= n)
				return (0);
			if ((m >> 6) == 0 && (p[i] & 7) == 5)
				i += 4;
			i++;
		} else if ((m >> 6) == 0 && (m & 7) == 5)
			i += 4;
		if ((m >> 6) == 1)
			i += 1;
		else if ((m >> 6) == 2)
			i += 4;
		return (i <= n && i <= LIVEPATCH_INSN_MAX ? i : 0);
	}
	return (0);
}

/*
 * Length of a ModRM byte at p with what belongs to it (SIB byte,
 * displacement; n bytes are readable); 0 when it is cut short.  *pcrel
 * is where its displacement starts when that one is relative to the
 * program counter, else 0.
 */
static size_t
livepatch_md_modrm(const uint8_t *p, size_t n, size_t *pcrel)
{
	size_t k;
	uint8_t m;

	*pcrel = 0;
	if (n == 0)
		return (0);
	m = p[0];
	k = 1;
	if ((m >> 6) == 3)
		return (k);
	if ((m & 7) == 4) {				/* SIB */
		if (n < 2)
			return (0);
		if ((m >> 6) == 0 && (p[1] & 7) == 5)
			k += 4;
		k++;
	} else if ((m >> 6) == 0 && (m & 7) == 5) {	/* (%rip) */
		*pcrel = k;
		k += 4;
	}
	if ((m >> 6) == 1)
		k += 1;
	else if ((m >> 6) == 2)
		k += 4;
	return (k <= n ? k : 0);
}

/*
 * Length of the instruction at p (n bytes are readable) if it is one a
 * stub may run in a function's place, else 0.  Only what compilers start
 * a function with, in forms that change the program counter only to jump,
 * call or return, and else use it at most to address memory:
 * endbr64; push and pop of a register, push of memory; mov of an
 * immediate to a register; mov, movzx, movsx, movsxd, lea, xchg, add, adc,
 * sub, sbb, and, or, xor, cmp, test and imul between registers or a
 * register and memory, and the same arithmetic, test and mov with an
 * immediate (sub $n, %rsp; movq $0, 8(%rdi); testb $1, 4(%rdi)), also in
 * the short forms for %al and %eax; not, neg, inc, dec and the shifts shl,
 * shr, sar, rol and ror by one, by an immediate or by %cl; cltq and its
 * kin; cmpxchg and xadd; bt, bts, btr, btc, bsf and bsr; setcc and cmovcc;
 * all of these on 16 bits too (one 66), and those that write memory with a
 * lock prefix; memory addressed by
 * registers, at a fixed offset in %gs (mov %gs:0, %rax, the running
 * thread) or by %rip (a global variable); a jump, on a condition or not,
 * with a distance of 8 or 32 bits; nop in its forms of one to ten bytes
 * (90 and 0f 1f /0, after up to two 66), which -fpatchable-function-entry
 * puts first; ret, which leaves the function from a stub as well as from
 * its own code; and a call of a function by its name (call rel32), which
 * is the last of them, because it reaches past the jump.
 *
 * The stub does not call: that would leave a return address into the
 * stub on the stack.  It pushes the address behind the call in the
 * function and jumps, and the function that is called returns there.  The
 * call itself is not there any more, so the reading of a stack looks for
 * it in the bytes the function had (livepatch_retaddr()).  No call and no
 * jump through a pointer.  Nothing that can trap but by the memory it
 * addresses (no div).
 *
 * *pcrel is the offset in the instruction of a displacement relative to
 * the program counter, which a copy elsewhere must have corrected
 * (livepatch_md_stub()), else 0.  A nop has none: it addresses nothing.
 * *jcc is the size of the distance a jump ends with (1 or 4), else 0: the
 * copy needs one that reaches the same place.
 */
static size_t
livepatch_md_movable(const uint8_t *p, size_t n, size_t *pcrel, size_t *jcc)
{
	size_t i, imm, k, rel, wide;
	uint8_t m, op, r, rex;
	bool gs, lock, lockable, o16, plain, two;

	*pcrel = 0;
	*jcc = 0;
	i = livepatch_md_pad(p, n);
	if (i != 0)
		return (i);
	if (n >= 2 && p[0] == 0xf3 && p[1] == 0x90)	/* pause */
		return (2);
	if (n >= 1 && p[0] == LIVEPATCH_CALL) {		/* call rel32 */
		*pcrel = 1;
		return (n >= LIVEPATCH_CALL_LEN ? LIVEPATCH_CALL_LEN : 0);
	}
	if (n >= 1 && p[0] == LIVEPATCH_JMP8) {		/* jmp rel8 */
		*jcc = 1;
		return (n >= 2 ? 2 : 0);
	}
	if (n >= 1 && p[0] == LIVEPATCH_JMP) {		/* jmp rel32 */
		*jcc = 4;
		return (n >= LIVEPATCH_JMP_LEN ? LIVEPATCH_JMP_LEN : 0);
	}
	if (n >= 1 && p[0] == LIVEPATCH_RET)
		return (1);
	gs = o16 = lock = false;
	for (; i < n; i++) {
		if (p[i] == 0x65 && !gs)
			gs = true;
		else if (p[i] == 0x66 && !o16)
			o16 = true;
		else if (p[i] == 0xf0 && !lock)
			lock = true;
		else
			break;
	}
	rex = 0;
	if (i < n && (p[i] & 0xf0) == 0x40)
		rex = p[i++];
	if (i >= n || (o16 && (rex & 0x08) != 0))
		return (0);
	op = p[i++];
	plain = !gs && !o16 && !lock;
	wide = o16 ? 2 : 4;
	if (plain && (op & 0xf0) == 0x50)		/* push, pop */
		return ((rex & 0x0e) == 0 ? i : 0);
	if (plain && (op == 0x98 || op == 0x99))	/* cltq, cltd, cqto */
		return (i);
	if (plain && rex == 0 && op >= 0x70 && op <= 0x7f) {	/* jcc rel8 */
		*jcc = 1;
		return (n - i >= 1 ? i + 1 : 0);
	}
	imm = SIZE_MAX;
	if (plain && rex == 0 && op == 0x6a)		/* push $imm8 */
		imm = 1;
	else if (plain && rex == 0 && op == 0x68)	/* push $imm32 */
		imm = 4;
	else if (plain && op >= 0xb0 && op <= 0xb7)	/* mov $imm8, %r8 */
		imm = 1;
	else if (!gs && !lock && op >= 0xb8 && op <= 0xbf)
		imm = (rex & 0x08) != 0 ? 8 : wide;	/* mov $imm, %r */
	else if (!gs && !lock && (op == 0xa8 || op == 0xa9 ||
	    (op < 0x40 && (op & 0x06) == 0x04)))	/* op $imm, %al, %eax */
		imm = (op & 1) != 0 ? wide : 1;
	if (imm != SIZE_MAX)
		return (n - i >= imm ? i + imm : 0);
	imm = 0;
	lockable = false;
	two = op == 0x0f;
	if (two) {
		if (i >= n)
			return (0);
		op = p[i++];
		if (plain && rex == 0 && op >= 0x80 && op <= 0x8f) {
			*jcc = 4;			/* jcc rel32 */
			return (n - i >= 4 ? i + 4 : 0);
		}
		/*
		 * What reads the time and what orders it: no operands, and
		 * no trap in the kernel of a processor that has them.
		 */
		if (plain && rex == 0 && op == 0x31)	/* rdtsc */
			return (i);
		if (plain && rex == 0 && (op == 0x01 || op == 0xae)) {
			if (i >= n)
				return (0);
			m = p[i++];
			if (op == 0x01 ? m == 0xf9 :	/* rdtscp */
			    (m == 0xe8 || m == 0xf0 || m == 0xf8))
				return (i);		/* l-, m-, sfence */
			return (0);
		}
		if (!gs && !lock && !o16 && op >= 0xc8 && op <= 0xcf)
			return (i);			/* bswap */
		switch (op) {
		case 0xaf:				/* imul */
		case 0xb6: case 0xb7:			/* movzx */
		case 0xbe: case 0xbf:			/* movsx */
		case 0xa3:				/* bt %r, r/m */
		case 0xbc: case 0xbd:			/* bsf, bsr */
			break;
		case 0xb0: case 0xb1:			/* cmpxchg */
		case 0xc0: case 0xc1:			/* xadd */
		case 0xab: case 0xb3: case 0xbb:	/* bts, btr, btc */
			lockable = true;
			break;
		case 0xba:				/* the same, $imm8 */
			lockable = true;
			imm = 1;
			break;
		default:
			if ((op & 0xf0) != 0x40 &&	/* cmovcc */
			    (op & 0xf0) != 0x90)	/* setcc */
				return (0);
			break;
		}
	} else if (op < 0x40) {
		/*
		 * add, or, adc, sbb, and, sub, xor, cmp: to r/m, then to a
		 * register, of 8 bits and of more.
		 */
		if ((op & 0x07) > 3)
			return (0);
		lockable = (op & 0x07) < 2 && op < 0x38;
	} else {
		switch (op) {
		case 0x86: case 0x87:			/* xchg */
		case 0xfe: case 0xff:			/* inc, dec, push */
			lockable = true;
			break;
		case 0x63:				/* movsxd */
		case 0x84: case 0x85:			/* test */
		case 0x88: case 0x89: case 0x8a: case 0x8b:	/* mov */
		case 0x8d:				/* lea */
		case 0xd0: case 0xd1:			/* shifts by one */
		case 0xd2: case 0xd3:			/* and by %cl */
			break;
		case 0x80: case 0x83:			/* op $imm8, r/m */
			lockable = true;
			imm = 1;
			break;
		case 0x6b:				/* imul $imm8 */
		case 0xc0: case 0xc1:			/* shifts by $imm8 */
		case 0xc6:				/* mov $imm8, r/m */
			imm = 1;
			break;
		case 0x81:				/* op $imm, r/m */
			lockable = true;
			imm = wide;
			break;
		case 0x69:				/* imul $imm */
		case 0xc7:				/* mov $imm, r/m */
			imm = wide;
			break;
		case 0xf6: case 0xf7:			/* test $imm, not, neg */
			lockable = true;
			break;
		default:
			return (0);
		}
	}
	k = livepatch_md_modrm(p + i, n - i, &rel);
	if (k == 0)
		return (0);
	m = p[i];
	r = (m >> 3) & 7;
	if (!two) {
		switch (op) {
		case 0xc6: case 0xc7:			/* mov is /0 only */
			if (r != 0)
				return (0);
			break;
		case 0xf6: case 0xf7:
			if (r != 0 && r != 2 && r != 3)
				return (0);
			if (r == 0)			/* test: not locked */
				imm = op == 0xf6 ? 1 : wide;
			break;
		case 0xfe: case 0xff:			/* no call, no jmp */
			if (r > 1 && (r != 6 || op == 0xfe || !plain))
				return (0);
			break;
		case 0xc0: case 0xc1: case 0xd0: case 0xd1:
		case 0xd2: case 0xd3:			/* none with carry */
			if (r == 2 || r == 3 || r == 6)
				return (0);
			break;
		case 0x8d:
			if ((m >> 6) == 3)
				return (0);
			break;
		}
	} else if (op == 0xba && r < 4)
		return (0);
	/* In %gs only at a fixed offset: no base, no index. */
	if (gs && ((m >> 6) != 0 || (m & 7) != 4 || p[i + 1] != 0x25))
		return (0);
	/* A lock only where memory is written: anything else traps. */
	if (lock && (!lockable || (m >> 6) == 3 || (two && op == 0xba &&
	    r == 4) || (!two &&
	    (((op == 0x80 || op == 0x81 || op == 0x83) && r == 7) ||
	    ((op == 0xf6 || op == 0xf7) && r == 0)))))
		return (0);
	if (i + k + imm > n)
		return (0);
	if (rel != 0)
		*pcrel = i + rel;
	return (i + k + imm);
}

/*
 * Length of the stub's copy of a jump that starts with this byte: one
 * without a condition or one with.
 */
static size_t
livepatch_md_jump_len(uint8_t op)
{

	return (op == LIVEPATCH_JMP || op == LIVEPATCH_JMP8 ?
	    LIVEPATCH_JMP_LEN : LIVEPATCH_JCC_LEN);
}

size_t
livepatch_md_entry(const uint8_t *text, size_t size)
{
	int64_t to[LIVEPATCH_JMP_LEN];
	size_t i, jcc, len, n, njumps, pcrel, pos, room;

	n = MIN(size, LIVEPATCH_TEXT_MAX);
	room = LIVEPATCH_TEXT_MAX;
	njumps = 0;
	for (pos = 0; pos < LIVEPATCH_JMP_LEN; pos += len) {
		len = livepatch_md_movable(text + pos, n - pos, &pcrel, &jcc);
		if (len == 0)
			return (0);
		/*
		 * What stands behind a return or a jump without a condition
		 * is reached from elsewhere, perhaps by the table of a
		 * switch, which livepatch_md_entry_jumps() does not see.
		 */
		if (pos + len < LIVEPATCH_JMP_LEN && (text[pos] ==
		    LIVEPATCH_RET || text[pos] == LIVEPATCH_JMP8))
			return (0);
		if (jcc == 0)
			continue;
		/* The stub's copy has a distance of 32 bits. */
		room -= livepatch_md_jump_len(text[pos]) - len;
		to[njumps++] = (int64_t)(pos + len) + (jcc == 1 ?
		    (int8_t)text[pos + len - 1] :
		    (int32_t)le32dec(text + pos + len - 4));
	}
	/* The function goes on after them, and the stub has room for them. */
	if (pos >= size || pos > room)
		return (0);
	/* None of them is jumped at by another: it would run in place. */
	for (i = 0; i < njumps; i++)
		if (to[i] > 0 && to[i] < (int64_t)pos)
			return (0);
	return (pos);
}

bool
livepatch_md_entry_single(const uint8_t *text, size_t n)
{
	size_t jcc, pcrel;

	return (livepatch_md_movable(text, MIN(n, LIVEPATCH_TEXT_MAX), &pcrel,
	    &jcc) >= LIVEPATCH_JMP_LEN);
}

/*
 * What follows the first byte of an instruction, for every byte: the
 * kind of its immediate, whether a ModRM byte comes, whether it is no
 * instruction in 64-bit code, whether it ends with a 32-bit distance
 * (call and jmp; the jumps on a condition in the second table), and
 * whether it is a prefix.  The second table is for the byte after 0f,
 * where the only immediate is one byte.  Lengths only, as kpb/x86.py of
 * kpatch-build has them (a test compares the two decoders).
 */
#define	LIVEPATCH_OP_IMM	0x07
#define	LIVEPATCH_OP_MODRM	0x08
#define	LIVEPATCH_OP_BAD	0x10
#define	LIVEPATCH_OP_REL32	0x20
#define	LIVEPATCH_OP_PREFIX	0x40
enum { LP_NONE, LP_IB, LP_IW, LP_IZ, LP_IV, LP_IW_IB, LP_MOFFS };

static const uint8_t livepatch_md_op1[256] = {
	0x08, 0x08, 0x08, 0x08, 0x01, 0x03, 0x10, 0x10,	/* 00 */
	0x08, 0x08, 0x08, 0x08, 0x01, 0x03, 0x10, 0x00,	/* 08 */
	0x08, 0x08, 0x08, 0x08, 0x01, 0x03, 0x10, 0x10,	/* 10 */
	0x08, 0x08, 0x08, 0x08, 0x01, 0x03, 0x10, 0x10,	/* 18 */
	0x08, 0x08, 0x08, 0x08, 0x01, 0x03, 0x40, 0x10,	/* 20 */
	0x08, 0x08, 0x08, 0x08, 0x01, 0x03, 0x40, 0x10,	/* 28 */
	0x08, 0x08, 0x08, 0x08, 0x01, 0x03, 0x40, 0x10,	/* 30 */
	0x08, 0x08, 0x08, 0x08, 0x01, 0x03, 0x40, 0x10,	/* 38 */
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,	/* 40 */
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,	/* 48 */
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,	/* 50 */
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,	/* 58 */
	0x10, 0x10, 0x00, 0x08, 0x40, 0x40, 0x40, 0x40,	/* 60 */
	0x03, 0x0b, 0x01, 0x09, 0x00, 0x00, 0x00, 0x00,	/* 68 */
	0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01,	/* 70 */
	0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01,	/* 78 */
	0x09, 0x0b, 0x18, 0x09, 0x08, 0x08, 0x08, 0x08,	/* 80 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 88 */
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,	/* 90 */
	0x00, 0x00, 0x10, 0x00, 0x00, 0x00, 0x00, 0x00,	/* 98 */
	0x06, 0x06, 0x06, 0x06, 0x00, 0x00, 0x00, 0x00,	/* a0 */
	0x01, 0x03, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,	/* a8 */
	0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01,	/* b0 */
	0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04,	/* b8 */
	0x09, 0x09, 0x02, 0x00, 0x00, 0x00, 0x09, 0x0b,	/* c0 */
	0x05, 0x00, 0x02, 0x00, 0x00, 0x01, 0x10, 0x00,	/* c8 */
	0x08, 0x08, 0x08, 0x08, 0x10, 0x10, 0x10, 0x00,	/* d0 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* d8 */
	0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01,	/* e0 */
	0x20, 0x20, 0x10, 0x01, 0x00, 0x00, 0x00, 0x00,	/* e8 */
	0x40, 0x00, 0x40, 0x40, 0x00, 0x00, 0x08, 0x08,	/* f0 */
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x08, 0x08,	/* f8 */
};

static const uint8_t livepatch_md_op2[256] = {
	0x08, 0x08, 0x08, 0x08, 0x18, 0x00, 0x00, 0x00,	/* 00 */
	0x00, 0x00, 0x18, 0x00, 0x18, 0x08, 0x00, 0x08,	/* 08 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 10 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 18 */
	0x08, 0x08, 0x08, 0x08, 0x18, 0x18, 0x18, 0x18,	/* 20 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 28 */
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00,	/* 30 */
	0x08, 0x18, 0x08, 0x18, 0x18, 0x18, 0x18, 0x18,	/* 38 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 40 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 48 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 50 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 58 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 60 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 68 */
	0x09, 0x09, 0x09, 0x09, 0x08, 0x08, 0x08, 0x00,	/* 70 */
	0x08, 0x08, 0x18, 0x18, 0x08, 0x08, 0x08, 0x08,	/* 78 */
	0x20, 0x20, 0x20, 0x20, 0x20, 0x20, 0x20, 0x20,	/* 80 */
	0x20, 0x20, 0x20, 0x20, 0x20, 0x20, 0x20, 0x20,	/* 88 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 90 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* 98 */
	0x00, 0x00, 0x00, 0x08, 0x09, 0x08, 0x08, 0x08,	/* a0 */
	0x00, 0x00, 0x00, 0x08, 0x09, 0x08, 0x08, 0x08,	/* a8 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* b0 */
	0x08, 0x08, 0x09, 0x08, 0x08, 0x08, 0x08, 0x08,	/* b8 */
	0x08, 0x08, 0x09, 0x08, 0x09, 0x09, 0x09, 0x08,	/* c0 */
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,	/* c8 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* d0 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* d8 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* e0 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* e8 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* f0 */
	0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08, 0x08,	/* f8 */

};

/*
 * Length of the instruction at p, whatever it does (n bytes are
 * readable); 0 when it cannot be told.  *rel is the size of the field
 * at its end from which a jump takes its target (jmp, the jumps on a
 * condition, loop, jrcxz), else 0.
 */
static size_t
livepatch_md_insn(const uint8_t *p, size_t n, size_t *rel)
{
	size_t i, k, pcrel;
	uint8_t f, map, op;
	bool addr32, opsize16, rexw;

	*rel = 0;
	addr32 = opsize16 = rexw = false;
	/* A REX byte counts only right before the opcode. */
	for (i = 0; i < n; i++) {
		op = p[i];
		if ((livepatch_md_op1[op] & LIVEPATCH_OP_PREFIX) != 0) {
			if (op == 0x66)
				opsize16 = true;
			else if (op == 0x67)
				addr32 = true;
			rexw = false;
		} else if ((op & 0xf0) == 0x40)
			rexw = (op & 0x08) != 0;
		else
			break;
		if (i >= 14)
			return (0);
	}
	if (i >= n)
		return (0);
	op = p[i++];
	if (op == 0xc4 || op == 0xc5 || op == 0x62) {	/* VEX, EVEX */
		if (op == 0x62) {
			if (i + 2 >= n)
				return (0);
			map = p[i] & 0x07;
			i += 3;
		} else if (op == 0xc5) {
			map = 1;
			i += 1;
		} else {
			if (i + 1 >= n)
				return (0);
			map = p[i] & 0x1f;
			i += 2;
		}
		if (i >= n)
			return (0);
		op = p[i++];
		if (map == 1 && op == 0x77)		/* vzeroupper */
			goto out;
		if (map != 1 && map != 2 && map != 3 && map != 5 && map != 6)
			return (0);
		k = livepatch_md_modrm(p + i, n - i, &pcrel);
		if (k == 0)
			return (0);
		i += k;
		if (map == 3 || (map == 1 &&
		    (livepatch_md_op2[op] & LIVEPATCH_OP_IMM) != 0))
			i++;
		goto out;
	}
	if (op == 0x8f && i < n && ((p[i] >> 3) & 7) != 0)	/* XOP */
		return (0);
	if (op == 0x0f) {
		if (i >= n)
			return (0);
		op = p[i++];
		if (op == 0x38 || op == 0x3a || op == 0x0f) {
			/* Two more maps, and 3DNow! with its last byte. */
			if (op != 0x0f && i++ >= n)
				return (0);
			k = livepatch_md_modrm(p + i, n - i, &pcrel);
			if (k == 0)
				return (0);
			i += k + (op != 0x38);
			goto out;
		}
		f = livepatch_md_op2[op];
		if ((f & LIVEPATCH_OP_BAD) != 0)
			return (0);
		if ((f & LIVEPATCH_OP_REL32) != 0) {
			*rel = 4;
			i += 4;
			goto out;
		}
		if ((f & LIVEPATCH_OP_MODRM) != 0) {
			k = livepatch_md_modrm(p + i, n - i, &pcrel);
			if (k == 0)
				return (0);
			i += k;
		}
		i += f & LIVEPATCH_OP_IMM;
		goto out;
	}
	f = livepatch_md_op1[op];
	if ((f & LIVEPATCH_OP_BAD) != 0)
		return (0);
	if ((f & LIVEPATCH_OP_REL32) != 0) {
		if (op == LIVEPATCH_JMP)
			*rel = 4;
		i += 4;
		goto out;
	}
	k = f & LIVEPATCH_OP_IMM;
	if ((f & LIVEPATCH_OP_MODRM) != 0) {
		if (i >= n)
			return (0);
		/* f6 and f7 are test with an immediate for /0 and /1. */
		if ((op == 0xf6 || op == 0xf7) && ((p[i] >> 3) & 7) <= 1)
			k = op == 0xf6 ? LP_IB : LP_IZ;
		f = k;
		k = livepatch_md_modrm(p + i, n - i, &pcrel);
		if (k == 0)
			return (0);
		i += k;
		k = f;
	}
	switch (k) {
	case LP_IB:
		i += 1;
		break;
	case LP_IW:
		i += 2;
		break;
	case LP_IW_IB:
		i += 3;
		break;
	case LP_IZ:
		i += opsize16 && !rexw ? 2 : 4;
		break;
	case LP_IV:
		i += rexw ? 8 : opsize16 ? 2 : 4;
		break;
	case LP_MOFFS:
		i += addr32 ? 4 : 8;
		break;
	}
	if (op == 0xeb || (op >= 0x70 && op <= 0x7f) ||
	    (op >= 0xe0 && op <= 0xe3))
		*rel = 1;
out:
	if (i > n || i > 15) {
		*rel = 0;
		return (0);
	}
	return (i);
}

const char *
livepatch_md_entry_jumps(const uint8_t *text, size_t size, size_t len)
{
	size_t k, pos, rel;
	int64_t to;

	/* Jumps among the first instructions: livepatch_md_entry(). */
	for (pos = len; pos < size; pos += k) {
		k = livepatch_md_insn(text + pos, size - pos, &rel);
		if (k == 0)
			return ("its instructions cannot be told apart "
			    "(a probe in it?)");
		if (rel == 0)
			continue;
		to = (int64_t)(pos + k) + (rel == 1 ?
		    (int8_t)text[pos + k - 1] :
		    (int32_t)le32dec(text + pos + k - 4));
		if (to > 0 && to < (int64_t)len)
			return ("a jump in it aims into its first "
			    "instructions, which run in a stub");
	}
	return (NULL);
}

/*
 * May the first len bytes of the function at addr, size bytes long, be
 * replaced?  Not when one of them is a breakpoint: somebody else put it
 * there over the first byte of an instruction (DTrace's fbt and kinst
 * do), and would do the work of the instruction it saved and go on in the
 * middle of ours, or put the saved byte back over it.  Looked for where
 * an instruction starts as long as the instructions can be told apart
 * (livepatch_md_movable()), and in every byte from there on.  A len of 0
 * asks about the first byte alone.
 */
int
livepatch_md_check(uintptr_t addr, size_t size, size_t len, const char **why)
{
	uint8_t text[LIVEPATCH_TEXT_MAX];
	size_t jcc, n, pcrel, pos, step;

	if (size < LIVEPATCH_JMP_LEN) {
		*why = "function shorter than 5 bytes";
		return (EINVAL);
	}
	if (len > sizeof(text) || len > size) {
		*why = "more bytes to replace than can be";
		return (EINVAL);
	}
	n = MIN(size, sizeof(text));
	memcpy(text, (const void *)addr, n);
	step = 1;
	for (pos = 0; pos < MAX(len, 1); pos += MAX(step, 1)) {
		if (text[pos] == LIVEPATCH_INT3) {
			*why = pos == 0 ?
			    "breakpoint at the entry (DTrace probe?)" :
			    "breakpoint in the first bytes (DTrace probe?)";
			return (EBUSY);
		}
		if (step != 0)
			step = livepatch_md_movable(text + pos, n - pos,
			    &pcrel, &jcc);
	}
	return (0);
}

static bool
livepatch_md_rel32(uint8_t *field, uintptr_t next, uintptr_t to)
{
	int64_t rel;

	rel = (int64_t)(to - next);
	if (rel < INT32_MIN || rel > INT32_MAX)
		return (false);
	le32enc(field, (uint32_t)(int32_t)rel);
	return (true);
}

_Static_assert(9 + 11 + LIVEPATCH_JCC_LEN + LIVEPATCH_TEXT_MAX +
    LIVEPATCH_JMP_LEN <= LIVEPATCH_STUB_SIZE, "a stub fits its room");

int
livepatch_md_stub(uint8_t *code, uintptr_t at, uintptr_t on, uintptr_t off,
    const uint8_t *entry, size_t len, uintptr_t resume)
{
	int64_t disp;
	uintptr_t back, start;
	size_t jcc, k, n, pcrel, pos;
	bool own;

	own = on == 0 || off == 0;
	if ((on == 0 && off == 0) || (own && (len < LIVEPATCH_JMP_LEN ||
	    len > LIVEPATCH_TEXT_MAX)))
		return (EINVAL);
	memset(code, LIVEPATCH_INT3, LIVEPATCH_STUB_SIZE);
	n = 0;
	/* mov %gs:pc_curthread, %r11 */
	code[n++] = 0x65;
	code[n++] = 0x4c;
	code[n++] = 0x8b;
	code[n++] = 0x1c;
	code[n++] = 0x25;
	le32enc(code + n, offsetof(struct pcpu, pc_curthread));
	n += 4;
	/* testl $TDF_LIVEPATCH, td_flags(%r11) */
	code[n++] = 0x41;
	code[n++] = 0xf7;
	code[n++] = 0x83;
	le32enc(code + n, offsetof(struct thread, td_flags));
	n += 4;
	le32enc(code + n, TDF_LIVEPATCH);
	n += 4;
	/* The conditional jump to the replacement; the other code follows. */
	code[n++] = 0x0f;
	code[n++] = off == 0 || !own ? LIVEPATCH_JNZ : LIVEPATCH_JZ;
	n += 4;
	if (!livepatch_md_rel32(code + n - 4, at + n,
	    off == 0 || !own ? on : off))
		return (ERANGE);
	if (own) {
		/*
		 * The function's first instructions.  One that addresses
		 * memory by the program counter does so from here now: its
		 * displacement takes up the way back.  A jump gets the
		 * distance from here to where it aimed, in 32 bits
		 * whatever it had.  A call is made of a push of the
		 * address behind it in the function, where it leads back,
		 * and a jump: as many bytes as the call itself and the
		 * jump back, which it needs no more.
		 */
		start = resume - len;
		for (pos = 0; pos < len; pos += k) {
			k = livepatch_md_movable(entry + pos, len - pos,
			    &pcrel, &jcc);
			if (k == 0)
				return (EINVAL);
			if (jcc != 0) {
				if (n + livepatch_md_jump_len(entry[pos]) +
				    LIVEPATCH_JMP_LEN > LIVEPATCH_STUB_SIZE)
					return (EINVAL);
				disp = (int64_t)(pos + k) + (jcc == 1 ?
				    (int8_t)entry[pos + k - 1] :
				    (int32_t)le32dec(entry + pos + k - 4));
				if (livepatch_md_jump_len(entry[pos]) ==
				    LIVEPATCH_JMP_LEN)
					code[n++] = LIVEPATCH_JMP;
				else {
					code[n++] = 0x0f;
					code[n++] = jcc == 1 ?
					    entry[pos] + 0x10 : entry[pos + 1];
				}
				n += 4;
				if (!livepatch_md_rel32(code + n - 4, at + n,
				    start + disp))
					return (ERANGE);
				continue;
			}
			if (n + k + LIVEPATCH_JMP_LEN > LIVEPATCH_STUB_SIZE)
				return (EINVAL);
			if (entry[pos] == LIVEPATCH_CALL) {
				back = start + pos + k;
				disp = (int32_t)le32dec(entry + pos + pcrel);
				/* The push extends the sign of 32 bits. */
				if ((uintptr_t)(intptr_t)(int32_t)back != back)
					return (ERANGE);
				code[n++] = LIVEPATCH_PUSH;
				le32enc(code + n, (uint32_t)back);
				n += 4;
				code[n++] = LIVEPATCH_JMP;
				n += 4;
				return (livepatch_md_rel32(code + n - 4,
				    at + n, back + disp) ? 0 : ERANGE);
			}
			memcpy(code + n, entry + pos, k);
			if (pcrel != 0) {
				disp = (int32_t)le32dec(entry + pos + pcrel);
				disp += (int64_t)(start + pos - (at + n));
				if (disp < INT32_MIN || disp > INT32_MAX)
					return (ERANGE);
				le32enc(code + n + pcrel,
				    (uint32_t)(int32_t)disp);
			}
			n += k;
		}
	}
	code[n++] = LIVEPATCH_JMP;
	n += 4;
	if (!livepatch_md_rel32(code + n - 4, at + n, own ? resume : off))
		return (ERANGE);
	return (0);
}

/*
 * Whether a 'call *r/m' (ff /2, 2 to 7 bytes, with or without a prefix)
 * ends at v and lies in [lo, v).  Only bytes of that range are read.  The
 * breakpoint of a kinst probe may stand in place of the first byte.
 */
static bool
livepatch_md_call_indirect(uintptr_t v, uintptr_t lo)
{
	const uint8_t *p;
	u_int k, len, mod, rm;

	for (k = 2; k <= 7 && v >= lo + k; k++) {
		p = (const uint8_t *)(v - k);
		if ((p[0] != LIVEPATCH_GRP5 && p[0] != LIVEPATCH_INT3) ||
		    ((p[1] >> 3) & 7) != 2)
			continue;
		mod = p[1] >> 6;
		rm = p[1] & 7;
		len = 2;
		if (mod != 3 && rm == 4) {		/* SIB byte */
			if (k < 3)
				continue;
			len++;
			if (mod == 0 && (p[2] & 7) == 5)
				len += 4;		/* no base: disp32 */
		}
		if (mod == 0 && rm == 5)		/* %rip-relative */
			len += 4;
		else if (mod == 1)
			len += 1;
		else if (mod == 2)
			len += 4;
		if (len == k)
			return (true);
	}
	return (false);
}

/*
 * Whether v is a return address: the bytes before it are a call, 'call
 * rel32' (e8) or 'call *r/m', and the call lies in [lo, v).
 *
 * A probe of DTrace's kinst on a call puts a breakpoint over its first
 * byte and makes the call itself, with the return address the call would
 * leave.  So a breakpoint there counts as a call, unless the four bytes
 * behind it are breakpoints as well: that is what lies between functions,
 * in front of an address that is not a return address (as the distance of
 * a call they would be -820 MB, further than the kernel is large).
 */
bool
livepatch_md_retaddr(uintptr_t v, uintptr_t lo)
{
	static const uint8_t pad[LIVEPATCH_CALL_LEN] = {
		LIVEPATCH_INT3, LIVEPATCH_INT3, LIVEPATCH_INT3,
		LIVEPATCH_INT3, LIVEPATCH_INT3,
	};
	const uint8_t *p;

	if (v >= lo + LIVEPATCH_CALL_LEN) {
		p = (const uint8_t *)(v - LIVEPATCH_CALL_LEN);
		if (*p == LIVEPATCH_CALL || (*p == LIVEPATCH_INT3 &&
		    memcmp(p, pad, sizeof(pad)) != 0))
			return (true);
	}
	return (livepatch_md_call_indirect(v, lo));
}

/*
 * The function that the call before v calls, when those bytes are a
 * 'call rel32' and cannot be read as a call through a pointer too.
 */
uintptr_t
livepatch_md_call_target(uintptr_t v, uintptr_t lo)
{
	int32_t rel;

	if (v < lo + LIVEPATCH_CALL_LEN ||
	    *(const uint8_t *)(v - LIVEPATCH_CALL_LEN) != LIVEPATCH_CALL ||
	    livepatch_md_call_indirect(v, lo))
		return (0);
	memcpy(&rel, (const void *)(v - sizeof(rel)), sizeof(rel));
	return (v + (intptr_t)rel);
}

/* A module is an object here, and its calls go where they lead. */
uintptr_t
livepatch_md_plt(uintptr_t at __unused)
{
	return (0);
}

/*
 * Whether an instruction that livepatch_md_movable() knows, and that is no
 * call, return or jump, pushes, pops, or has %rsp or %rbp as an operand
 * in a register (memory they address is none).
 */
static bool
livepatch_md_stack_reg(const uint8_t *p)
{
	uint8_t m, op, rex;
	bool group;

	while (*p == 0x65 || *p == 0x66 || *p == 0xf0)
		p++;
	rex = 0;
	if ((*p & 0xf0) == 0x40)
		rex = *p++;
	op = *p++;
	if ((op & 0xf0) == 0x50 || op == 0x68 || op == 0x6a)
		return (true);				/* push, pop */
	if ((op & 0xf0) == 0xb0 || (op == 0x0f && (*p & 0xf8) == 0xc8)) {
		/* mov of an immediate, bswap: the register in the opcode. */
		m = op == 0x0f ? *p : op;
		return ((rex & 1) == 0 && ((m & 7) == 4 || (m & 7) == 5));
	}
	if (op == 0x98 || op == 0x99 || op == 0xa8 || op == 0xa9 ||
	    (op < 0x40 && (op & 0x06) == 0x04))
		return (false);				/* on %rax */
	if (op == 0x0f) {
		op = *p++;
		if (op == 0x31 || op == 0x01 || op == 0xae)
			return (false);			/* no operands */
		group = op == 0xba;
	} else
		group = (op >= 0x80 && op <= 0x83) || op >= 0xc0;
	m = *p;
	if (!group && (rex & 4) == 0 &&
	    ((m & 0x38) == 0x20 || (m & 0x38) == 0x28))
		return (true);
	/* The third bits of a group tell the operation; /6 of ff pushes. */
	if (group && op == 0xff && (m & 0x38) == 0x30)
		return (true);
	return ((m >> 6) == 3 && (rex & 1) == 0 &&
	    ((m & 7) == 4 || (m & 7) == 5));
}

/*
 * The frame is made by push %rbp; mov %rsp,%rbp.  It has to stand right
 * below the return address, so nothing may push before it.  Of the
 * others those a stub may run are known, the ones compilers start a
 * function with, and in and out by %dx, with which a driver asks its
 * device first; ud2 is where one stops that does not go on.
 */
enum livepatch_step
livepatch_md_step(const uint8_t *p, size_t n, size_t at, size_t *len,
    size_t *to)
{
	size_t jump, pcrel;
	int32_t dist;

	if (at >= n)
		return (LIVEPATCH_STEP_DOUBT);
	p += at;
	n -= at;
	if (n >= 4 && p[0] == 0x55 && p[1] == 0x48 && p[2] == 0x89 &&
	    p[3] == 0xe5)
		return (LIVEPATCH_STEP_FRAME);
	if (p[0] == LIVEPATCH_RET ||
	    (n >= 2 && p[0] == 0x0f && p[1] == 0x0b))
		return (LIVEPATCH_STEP_END);
	*len = n >= 2 && p[0] == 0x66 ? 2 : 1;
	if ((p[*len - 1] & 0xfc) == 0xec)	/* in, out by %dx */
		return (LIVEPATCH_STEP_ON);
	*len = livepatch_md_movable(p, n, &pcrel, &jump);
	if (*len == 0 || p[0] == LIVEPATCH_CALL)
		return (LIVEPATCH_STEP_DOUBT);
	if (jump == 0)
		return (livepatch_md_pad(p, n) == 0 &&
		    livepatch_md_stack_reg(p) ? LIVEPATCH_STEP_DOUBT :
		    LIVEPATCH_STEP_ON);
	if (jump == 1)
		dist = (int8_t)p[*len - 1];
	else
		memcpy(&dist, p + *len - sizeof(dist), sizeof(dist));
	/* A distance that leads out wraps to no offset of the function. */
	*to = at + *len + (size_t)(intptr_t)dist;
	return (p[0] == LIVEPATCH_JMP8 || p[0] == LIVEPATCH_JMP ?
	    LIVEPATCH_STEP_JUMP : LIVEPATCH_STEP_COND);
}

/*
 * The C code an NMI or a machine check runs before
 * livepatch_md_nmi_enter() or livepatch_md_mc_enter() has answered: the
 * functions of kernel/patches/ that ask, which have the names of those
 * they stand before (FreeBSD's own bodies are trap1(), nmi_handle_intr1()
 * and mca_intr1(), and can be patched), and the entries of FRED, which
 * have no such function before them.  What answers is livepatch_*, which
 * is never patched.  The tool has the same list (kernel.NMI_PATH).
 */
const char *
livepatch_md_untouchable(const char *name)
{
	static const char *const names[] = {
		"trap", "trap_fred_k", "trap_fred_u", "nmi_handle_intr",
		"mca_intr",
	};
	size_t i;

	for (i = 0; i < nitems(names); i++) {
		if (strcmp(name, names[i]) == 0)
			return ("an NMI or a machine check runs it during a "
			    "switch");
	}
	return (NULL);
}
