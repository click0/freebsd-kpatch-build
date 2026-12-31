/*
 * Copyright (c) 2026 Vladyslav V. Prodan
 *
 * SPDX-License-Identifier: BSD-2-Clause
 */

/*
 * livepatch_machdep.c — kernel live patching: arm64 text redirection (kpatch-build)
 *
 * Author: Vladyslav V. Prodan
 * Contact: github.com/click0
 * Version: 0.5.0
 * Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
 */

/*
 * One instruction of a patched function of the kernel is replaced: a
 * branch, which is written by one CPU while every other CPU spins in a
 * rendezvous with interrupts disabled (sys/kern/kern_livepatch.c).
 *
 * A branch reaches 128 MB, and modules are loaded gigabytes away from the
 * kernel.  So it leads to a veneer in the kernel's own text, one for each
 * function record of a patch for the kernel:
 *
 *	autiasp			(or nop)
 *	ldr	x16, 1f
 *	br	x16		(or ret x16)
 *	brk	#0
 * 1:	.quad	<the replacement>
 *
 * x16 is a register that a veneer between a call and the function called
 * may use (AAPCS64: IP0), so it holds nothing at the entry of a function.
 *
 * With branch target identification a function that is called through a
 * pointer starts with an instruction such a call may land on: 'bti c', or
 * the 'paciasp' that signs the return address with the stack pointer.  It
 * has to stay where it is, so the branch is written behind it.  A thread
 * that is stopped between the two has done nothing that the replacement
 * would not do again, but for the signature: a function that starts with
 * paciasp has a veneer that starts with autiasp, which takes it back, and
 * the replacement finds the return address as the caller left it.
 *
 * 'br x16' may land on 'bti c' and 'paciasp' alike.  A replacement that
 * starts with neither (a static function whose address the compiler saw
 * nobody take) is reached by 'ret x16', which may land anywhere.
 *
 * A function of a module is out of reach of those veneers.  Modules are
 * loaded next to each other, though, and a patch with room for veneers
 * (LIVEPATCH_STUBS_SYMBOL) has them there.  Nothing says that a patch is
 * always near the module it changes, and not every patch brings the room:
 * then what the veneer holds is written into the function itself, behind
 * the landing pad, and up to five instructions are replaced.  No thread is
 * stopped between them, because no switch is made while one is in the
 * function.
 *
 * There are no NMIs here, and an SError stops the kernel: no code runs on
 * a CPU that is stopped.
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/errno.h>
#include <sys/kernel.h>
#include <sys/linker.h>
#include <sys/pcpu.h>
#include <sys/proc.h>
#include <sys/sysctl.h>
#include <sys/livepatch.h>

#include <vm/vm.h>
#include <vm/pmap.h>
#include <vm/vm_param.h>

#include <machine/armreg.h>
#include <machine/atomic.h>
#include <machine/cpu.h>
#include <machine/cpufunc.h>
#include <machine/frame.h>
#include <machine/pcb.h>
#include <machine/vmparam.h>

/* What <machine/cpufunc.h> takes as an address: a number in FreeBSD 14. */
#if __FreeBSD_version >= 1500000
typedef void		*a64_va_t;
#else
typedef vm_offset_t	a64_va_t;
#endif

#define	A64_LEN			4
#define	A64_NOP			0xd503201fU
#define	A64_BTI_C		0xd503245fU
#define	A64_BTI_JC		0xd50324dfU
#define	A64_PACIASP		0xd503233fU
#define	A64_PACIBSP		0xd503237fU
#define	A64_AUTIASP		0xd50323bfU
#define	A64_AUTIBSP		0xd50323ffU
#define	A64_LDR_X16_8		0x58000050U	/* ldr x16, .+8 */
#define	A64_LDR_X16_12		0x58000070U	/* ldr x16, .+12 */
#define	A64_LDR_X16_16		0x58000090U	/* ldr x16, .+16 */
#define	A64_LDR_20		0x580000a0U	/* ldr x<0-31>, .+20 */
#define	A64_BR_X16		0xd61f0200U
#define	A64_RET			0xd65f03c0U
#define	A64_RET_X16		0xd65f0200U
#define	A64_BR_X17		0xd61f0220U
#define	A64_ADD_X16		0x91000210U	/* add x16, x16, #<12 bits> */
#define	A64_ADD_MAX		0xfffU
#define	A64_BRK			0xd4200000U
#define	A64_BRK_TRAP		0xd4200020U	/* brk #1 */
#define	A64_B			0x14000000U
#define	A64_BL			0x94000000U
#define	A64_B_MASK		0xfc000000U
#define	A64_B_IMM		0x03ffffffU
#define	A64_B_RANGE		(128L * 1024 * 1024)

/* brk of any number: DTrace's fbt and kinst, a debugger, a trap(). */
#define	A64_IS_BRK(i)		(((i) & 0xffe0001fU) == A64_BRK)
/* blr, blraa(z), blrab(z) */
#define	A64_IS_BLR(i)		(((i) & 0xfefff000U) == 0xd63f0000U)
/* A barrier of memory accesses, of any kind and domain. */
#define	A64_IS_DMB(i)		(((i) & 0xfffff0ffU) == 0xd50330bfU)
#define	A64_IS_ADR(i)		(((i) & 0x1f000000U) == 0x10000000U)
#define	A64_IS_ADRP(i)		(((i) & 0x9f000000U) == 0x90000000U)
#define	A64_IS_BCOND(i)		(((i) & 0xff000000U) == 0x54000000U)
/* cbz and cbnz test a register, tbz and tbnz a bit of it. */
#define	A64_IS_CB(i)		(((i) & 0x7e000000U) == 0x34000000U)
#define	A64_IS_TB(i)		(((i) & 0x7e000000U) == 0x36000000U)

static inline uint32_t
livepatch_md_insn(uintptr_t addr)
{
	return (*(const volatile uint32_t *)addr);
}

/* Where the branch instruction i at the address at leads. */
static inline uintptr_t
livepatch_md_b_target(uint32_t i, uintptr_t at)
{
	return (at + ((int64_t)(int32_t)(i << 6) >> 6) * A64_LEN);
}

/* The same for b.cond, cbz, cbnz, tbz and tbnz. */
static inline uintptr_t
livepatch_md_cond_target(uint32_t i, uintptr_t at)
{
	if (A64_IS_TB(i))
		return (at + ((int64_t)(int32_t)(i << 13) >> 18) * A64_LEN);
	return (at + ((int64_t)(int32_t)(i << 8) >> 13) * A64_LEN);
}

/* May 'blr' and 'br x16' land on it? */
static bool
livepatch_md_landing(uint32_t i)
{
	return (i == A64_BTI_C || i == A64_BTI_JC || i == A64_PACIASP ||
	    i == A64_PACIBSP);
}

size_t
livepatch_md_head(uintptr_t addr)
{
	return (livepatch_md_landing(livepatch_md_insn(addr)) ? A64_LEN : 0);
}

bool
livepatch_md_long(uintptr_t addr, size_t len)
{
	return (len > livepatch_md_head(addr) + A64_LEN);
}

/*
 * DTrace's sdt: a nop that becomes a branch, and a nop again.
 */
bool
livepatch_md_tracepoint_on(uintptr_t addr)
{
	return ((livepatch_md_insn(addr) & A64_B_MASK) == A64_B);
}

bool
livepatch_md_tracepoint_made(uintptr_t addr)
{
	return (livepatch_md_insn(addr) == A64_NOP);
}

size_t
livepatch_md_tracepoint_nop(uint8_t *insn)
{
	uint32_t i;

	i = A64_NOP;
	memcpy(insn, &i, sizeof(i));
	return (sizeof(i));
}

int
livepatch_md_tracepoint_write(const uint8_t *bytes, size_t len)
{
	uint32_t i;

	if (len != sizeof(i))
		return (-1);
	memcpy(&i, bytes, sizeof(i));
	if ((i & A64_B_MASK) == A64_B)
		return (1);
	return (i == A64_NOP ? 0 : -1);
}

bool
livepatch_md_text(uintptr_t addr, size_t len)
{
	extern char etext[];

	return (addr >= VM_MIN_KERNEL_ADDRESS && addr < (uintptr_t)etext &&
	    len <= (uintptr_t)etext - addr);
}

/* What takes back the signature that the function at addr starts with. */
static uint32_t
livepatch_md_auth(uintptr_t addr)
{
	switch (livepatch_md_insn(addr)) {
	case A64_PACIASP:
		return (A64_AUTIASP);
	case A64_PACIBSP:
		return (A64_AUTIBSP);
	default:
		return (A64_NOP);
	}
}

/* The branch to the replacement at to, whose address is in x16. */
static uint32_t
livepatch_md_br(uintptr_t to)
{
	return (livepatch_md_landing(livepatch_md_insn(to)) ? A64_BR_X16 :
	    A64_RET_X16);
}

/* Is the function at addr sure to be in reach of the veneers? */
static bool
livepatch_md_near(uintptr_t addr)
{
	return (livepatch_md_text(addr, A64_LEN));
}

/* How long the redirection of the function at addr is at most. */
static size_t
livepatch_md_need(uintptr_t addr)
{
	size_t len;

	len = livepatch_md_head(addr) + A64_LEN;
	if (!livepatch_md_near(addr)) {
		if (livepatch_md_auth(addr) != A64_NOP)
			len += A64_LEN;
		len += A64_LEN + sizeof(uint64_t);
	}
	return (len);
}

size_t
livepatch_md_site_jump(uint8_t *insn, uintptr_t from, uintptr_t to)
{
	uint32_t i;
	intptr_t rel;

	rel = (intptr_t)(to - from);
	if (rel < -A64_B_RANGE || rel >= A64_B_RANGE ||
	    (rel & (A64_LEN - 1)) != 0)
		return (0);
	i = A64_B | ((uint32_t)(rel / A64_LEN) & A64_B_IMM);
	memcpy(insn, &i, sizeof(i));
	return (sizeof(i));
}

size_t
livepatch_md_redirect(uint8_t *insn, uintptr_t from, uintptr_t to,
    uintptr_t via)
{
	uint32_t code[LIVEPATCH_TEXT_MAX / A64_LEN];
	size_t head, len, n;

	head = livepatch_md_head(from);
	if (via != 0) {
		memcpy(insn, (const void *)from, head);
		len = livepatch_md_site_jump(insn + head, from + head, via);
		return (len == 0 ? 0 : head + len);
	}
	if (livepatch_md_near(from))
		return (0);
	n = 0;
	if (head != 0)
		code[n++] = livepatch_md_insn(from);
	if (livepatch_md_auth(from) != A64_NOP)
		code[n++] = livepatch_md_auth(from);
	code[n++] = A64_LDR_X16_8;
	code[n++] = livepatch_md_br(to);
	code[n++] = (uint32_t)to;
	code[n++] = (uint32_t)(to >> 32);
	memcpy(insn, code, n * A64_LEN);
	return (n * A64_LEN);
}

/*
 * Veneers.  The slots are part of the kernel's text; one that is free
 * holds breakpoints.
 */
#define	LIVEPATCH_VENEERS	1024
struct livepatch_md_slot {
	uint32_t	auth;		/* autiasp, autibsp or nop */
	uint32_t	load;
	uint32_t	jump;
	uint32_t	stop;
	uint64_t	to;
};
_Static_assert(sizeof(struct livepatch_md_slot) == LIVEPATCH_VENEER_SIZE,
    "livepatch_md_slot");

extern const struct livepatch_md_slot livepatch_md_slots[LIVEPATCH_VENEERS];

__asm(
"	.pushsection .text\n"
"	.balign	64\n"
"	.globl	livepatch_md_slots\n"
"	.type	livepatch_md_slots, %object\n"
"livepatch_md_slots:\n"
"	.fill	" __XSTRING(LIVEPATCH_VENEERS * LIVEPATCH_VENEER_SIZE / 4)
", 4, 0xd4200000\n"
"	.size	livepatch_md_slots, . - livepatch_md_slots\n"
"	.popsection\n");

static bool livepatch_md_taken[LIVEPATCH_VENEERS];
static u_int livepatch_md_ntaken;

SYSCTL_DECL(_kern_patch);
SYSCTL_UINT(_kern_patch, OID_AUTO, veneers, CTLFLAG_RD,
    &livepatch_md_ntaken, 0,
    "Ways from functions of the kernel to the loaded patches, one to each "
    "replacement and one to each stub");
static u_int livepatch_md_nrooms;
SYSCTL_UINT(_kern_patch, OID_AUTO, veneers_patch, CTLFLAG_RD,
    &livepatch_md_nrooms, 0,
    "Such ways from functions of modules, in the memory of the patches");

static void
livepatch_md_slot_write(uintptr_t at, const struct livepatch_md_slot *slot)
{
	register_t intr;

	intr = intr_disable();
	livepatch_md_write(at, (const uint8_t *)slot, sizeof(*slot));
	intr_restore(intr);
}

/* Does the branch in the function at from reach to? */
static bool
livepatch_md_reach(uintptr_t from, uintptr_t to)
{
	uint8_t insn[A64_LEN];

	return (livepatch_md_site_jump(insn, from + livepatch_md_head(from),
	    to) != 0);
}

/*
 * One of the kernel's slots where it is in reach, which it is for a module
 * that the boot loader has put behind the kernel, too; else the room in
 * the patch.
 *
 * No CPU runs the slot before a branch leads to it.  That is written with
 * every CPU stopped, and each executes an isb afterwards.
 */
int
livepatch_md_veneer(uintptr_t from, uintptr_t to, uintptr_t room,
    uintptr_t *via, const char **why)
{
	struct livepatch_md_slot slot;
	size_t n;

	*via = 0;
	for (n = 0; n < LIVEPATCH_VENEERS && livepatch_md_taken[n]; n++)
		;
	if (n < LIVEPATCH_VENEERS &&
	    livepatch_md_reach(from, (uintptr_t)&livepatch_md_slots[n])) {
		livepatch_md_taken[n] = true;
		livepatch_md_ntaken++;
		*via = (uintptr_t)&livepatch_md_slots[n];
	} else if (livepatch_md_near(from)) {
		*why = "every veneer is taken";
		return (ENOSPC);
	} else if (room != 0 && livepatch_md_reach(from, room)) {
		livepatch_md_nrooms++;
		*via = room;
	} else
		return (0);
	slot.auth = livepatch_md_auth(from);
	slot.load = A64_LDR_X16_12;
	slot.jump = livepatch_md_br(to);
	slot.stop = A64_BRK;
	slot.to = to;
	livepatch_md_slot_write(*via, &slot);
	return (0);
}

void
livepatch_md_veneer_free(uintptr_t via)
{
	struct livepatch_md_slot slot;
	size_t n;

	slot.auth = slot.load = slot.jump = slot.stop = A64_BRK;
	slot.to = (uint64_t)A64_BRK << 32 | A64_BRK;
	livepatch_md_slot_write(via, &slot);
	n = (via - (uintptr_t)livepatch_md_slots) / LIVEPATCH_VENEER_SIZE;
	if (via < (uintptr_t)livepatch_md_slots || n >= LIVEPATCH_VENEERS) {
		livepatch_md_nrooms--;
		return;
	}
	KASSERT(livepatch_md_taken[n],
	    ("%s: %#lx is no veneer", __func__, via));
	livepatch_md_taken[n] = false;
	livepatch_md_ntaken--;
}

void
livepatch_md_veneers(uintptr_t *lo, uintptr_t *hi)
{
	*lo = (uintptr_t)&livepatch_md_slots[0];
	*hi = (uintptr_t)&livepatch_md_slots[LIVEPATCH_VENEERS];
}

int
livepatch_md_relocate(linker_file_t lf)
{
	return (link_elf_livepatch_relocate(lf));
}

uint32_t
livepatch_md_module_sum(linker_file_t lf, uint32_t crc)
{
	return (link_elf_livepatch_sum(lf, crc));
}

/*
 * Kernel text is mapped read-only: it is written through the direct map,
 * as DTrace and the debugger do.  Each instruction is one store.
 */
void
livepatch_md_write(uintptr_t addr, const uint8_t *bytes, size_t len)
{
	a64_va_t alias;
	uint32_t i;
	size_t n;

	KASSERT((addr & (A64_LEN - 1)) == 0 && (len & (A64_LEN - 1)) == 0,
	    ("%s: %zu bytes at %#lx", __func__, len, addr));
	/* Page by page they may be anywhere. */
	for (n = 0; n < len; n += A64_LEN) {
		if (!arm64_get_writable_addr((a64_va_t)(addr + n), &alias))
			panic("livepatch: cannot write the text at %#lx",
			    addr + n);
		memcpy(&i, bytes + n, sizeof(i));
		*(volatile uint32_t *)alias = i;
	}
	cpu_icache_sync_range((a64_va_t)addr, len);
}

void
livepatch_md_write_data(uintptr_t addr, const uint8_t *bytes, size_t len)
{
	a64_va_t alias;
	uint64_t v;
	size_t i;

	if (!arm64_get_writable_addr((a64_va_t)addr, &alias))
		panic("livepatch: cannot write the data at %#lx", addr);
	if (len == sizeof(v)) {
		/* A pointer: one store. */
		memcpy(&v, bytes, sizeof(v));
		*(volatile uint64_t *)alias = v;
		return;
	}
	for (i = 0; i < len; i++)
		((volatile uint8_t *)alias)[i] = bytes[i];
}

void
livepatch_md_sync(void)
{
	isb();
}

/*
 * NMIs and machine checks (sys/livepatch.h): there are none.
 */
void
livepatch_md_nmi_hold(void)
{
}

void
livepatch_md_nmi_release(void)
{
}

void
livepatch_md_nmi_resend(void)
{
}

bool
livepatch_md_mc_late(u_int cpu __unused)
{
	return (false);
}

void
livepatch_md_mc_again(void)
{
}

/* What livepatch_md_write() calls between the writes of one switch. */
const char *
livepatch_md_untouchable(const char *name)
{
	static const char *const names[] = {
		"arm64_get_writable_addr", "pmap_klookup",
		/* arm64_icache_sync_range() is one of these. */
		"arm64_dic_idc_icache_sync_range",
		"arm64_idc_aliasing_icache_sync_range",
		"arm64_aliasing_icache_sync_range",
	};
	size_t i;

	for (i = 0; i < nitems(names); i++) {
		if (strcmp(name, names[i]) == 0)
			return ("the switch itself calls it");
	}
	return (NULL);
}

void
livepatch_md_stack(struct thread *td, uintptr_t running_sp, uintptr_t *lo,
    uintptr_t *hi)
{
	uintptr_t base, top, sp;

	base = (uintptr_t)td->td_kstack;
	top = base + ptoa(td->td_kstack_pages);
	sp = running_sp != 0 ? running_sp : td->td_pcb->pcb_sp;
	/* Outside the stack (a thread that never ran): all of it. */
	if (sp < base || sp >= top)
		sp = base;
	*lo = sp;
	*hi = top;
}

/*
 * cpu_switch() is called with its return address in the link register and
 * keeps it in the pcb with the other registers.  Whatever else a function
 * has in a register when it calls the switch, it is no return address.
 */
uintptr_t
livepatch_md_switch_pc(struct thread *td)
{
	return (LIVEPATCH_ADDR(td->td_pcb->pcb_x[PCB_LR]));
}

const uintptr_t *
livepatch_md_switch_regs(struct thread *td, size_t *n)
{
	*n = nitems(td->td_pcb->pcb_x);
	return ((const uintptr_t *)td->td_pcb->pcb_x);
}

/* It keeps nothing on the stack: all of that is its caller's. */
uintptr_t
livepatch_md_switch_ret(struct thread *td, uintptr_t lo,
    uintptr_t hi __unused, uintptr_t *own)
{
	if (td->td_pcb->pcb_sp != lo)
		return (0);
	*own = lo;
	return (livepatch_md_switch_pc(td));
}

/*
 * Frame records: the frame pointer addresses the frame pointer of the
 * caller, and the word above it is the address the function returns to.
 *
 * The code that takes an interrupt or a trap of the kernel makes none.  It
 * leaves the frame pointer behind the context it saves (sys/arm64/arm64/
 * exception.S), at words that hold anything: the chain ends there.
 */
uintptr_t
livepatch_md_frame(struct thread *td)
{
	return (td->td_pcb->pcb_x[PCB_FP]);
}

uintptr_t
livepatch_md_frame_up(uintptr_t fp, uintptr_t top)
{
	uintptr_t up;

	/* Compared without a sum, which could wrap. */
	up = *(const uintptr_t *)fp;
	if (up <= fp || (up & (sizeof(uintptr_t) - 1)) != 0 || up >= top ||
	    top - up < 2 * sizeof(uintptr_t))
		return (0);
	if (LIVEPATCH_ADDR(((const uintptr_t *)up)[1]) < VM_MIN_KERNEL_ADDRESS)
		return (0);
	if (up - fp > sizeof(struct trapframe) && livepatch_md_trappc(
	    (const uintptr_t *)(up - sizeof(struct trapframe) +
	    offsetof(struct trapframe, tf_elr)), top))
		return (0);
	return (up);
}

/*
 * A function that calls has to save the link register, and compiled code
 * saves it in a frame record and nowhere else (the kernel is built with
 * -fno-omit-frame-pointer): 'stp x29, x30' to the stack and an 'add' that
 * makes x29 the address of that pair, with nothing between the two but
 * other registers saved and, for a stack that has to be aligned further,
 * an address below them worked out in a register.  Whether this is so
 * where the stp i stands, whose next instruction is at offset at.
 */
static bool
livepatch_md_record(const uint8_t *p, size_t n, size_t at, uint32_t i)
{
	size_t off;

	off = 0;
	if ((i & 0xffc07fffU) == 0xa9007bfdU)	/* stp x29, x30, [sp, #n] */
		off = ((i >> 15) & 0x7f) * sizeof(uint64_t);
	for (; at < n && n - at >= A64_LEN; at += A64_LEN) {
		memcpy(&i, p + at, sizeof(i));
		if ((i & 0xffc003ffU) == 0x910003fdU)	/* add x29, sp, #n */
			return (((i >> 10) & 0xfff) == off);
		if ((i & 0xffc003e0U) != 0xa90003e0U &&	/* stp a, b, [sp] */
		    (i & 0xffc003e0U) != 0xf90003e0U &&	/* str a, [sp] */
		    ((i & 0xff8003e0U) != 0xd10003e0U || (i & 31) >= 29))
			return (false);		/* sub a, sp, #n */
	}
	return (false);
}

/*
 * The record may lie anywhere in the function's storage, so room made on
 * the stack before it is like any other instruction; x29 and x30 have to
 * be the caller's until they are saved.  The compiler's trap is brk #1.
 */
enum livepatch_step
livepatch_md_step(const uint8_t *p, size_t n, size_t at, size_t *len,
    size_t *to)
{
	uint32_t i;

	if (at % A64_LEN != 0 || at >= n || n - at < A64_LEN)
		return (LIVEPATCH_STEP_DOUBT);
	memcpy(&i, p + at, sizeof(i));
	*len = A64_LEN;
	if ((i & 0xffc07fffU) == 0xa9807bfdU ||	/* stp x29, x30, [sp, #n]! */
	    (i & 0xffc07fffU) == 0xa9007bfdU)	/* [sp, #n] */
		return (livepatch_md_record(p, n, at + A64_LEN, i) ?
		    LIVEPATCH_STEP_FRAME : LIVEPATCH_STEP_DOUBT);
	if (i == A64_RET || i == A64_BRK_TRAP)
		return (LIVEPATCH_STEP_END);
	if ((i & A64_B_MASK) == A64_B) {
		*to = livepatch_md_b_target(i, at);
		return (LIVEPATCH_STEP_JUMP);
	}
	if (A64_IS_BCOND(i) || A64_IS_CB(i) || A64_IS_TB(i)) {
		*to = livepatch_md_cond_target(i, at);
		return (LIVEPATCH_STEP_COND);
	}
	if ((i & A64_B_MASK) == A64_BL ||
	    (i & 0x1e000000U) == 0 ||		/* no instruction, or SME */
	    (i & 0xfe000000U) == 0xd6000000U ||	/* br, blr, ret, eret */
	    (i & 0xff000000U) == 0xd4000000U)	/* svc, hvc, smc, brk, hlt */
		return (LIVEPATCH_STEP_DOUBT);
	/* What an instruction writes is named last; a pair names two. */
	if ((i & 31) == 29 || (i & 31) == 30 ||
	    ((i & 0x3a000000U) == 0x28000000U &&
	    (((i >> 10) & 31) == 29 || ((i >> 10) & 31) == 30)))
		return (LIVEPATCH_STEP_DOUBT);
	return (LIVEPATCH_STEP_ON);
}

/*
 * Whether the word at w is the program counter of a context interrupted
 * in the kernel: struct trapframe has the saved program status behind it
 * (tf_elr, tf_spsr), with a mode of EL1 or, where the kernel runs as a
 * host of virtual machines, EL2, in the 64-bit state and with nothing in
 * the bits that are reserved.  A small number can look like that, so two
 * things more.  The processor keeps the stack pointer, and with it the
 * context, at a multiple of 16.  And the stack pointer of the interrupted
 * code is saved two words before (tf_sp): the entry code stores the
 * context right below it, and DTrace, which runs the instruction that a
 * probe of its replaced, may have moved it by what 'sub sp, sp, #n' can
 * subtract.  The word is not looked at where it could be below the stack,
 * in another page than w.  The other registers of the context are words of
 * the stack like any other: the link register of a function that has not
 * saved it is found there.
 */
#define	LIVEPATCH_SPSR_RES0	(PSR_M_32 | PSR_T | 0x000fc000UL |	\
    0x0c000000UL | ~0x1fffffffffUL)

bool
livepatch_md_trappc(const uintptr_t *w, uintptr_t top)
{
	uintptr_t at, sp, spsr;

	at = (uintptr_t)w;
	if ((at & STACKALIGNBYTES) != 0 || (uintptr_t)(w + 2) > top)
		return (false);
	if ((at & PAGE_MASK) != 0) {
		sp = w[-2];
		if ((sp & STACKALIGNBYTES) != 0 || sp > top ||
		    sp < at - PAGE_SIZE)
			return (false);
	}
	spsr = w[1];
	if ((spsr & LIVEPATCH_SPSR_RES0) != 0)
		return (false);
	switch (spsr & PSR_M_MASK) {
	case PSR_M_EL1t:
	case PSR_M_EL1h:
	case PSR_M_EL2t:
	case PSR_M_EL2h:
		return (true);
	default:
		return (false);
	}
}

/*
 * Where a context goes on that was interrupted in a copy of an instruction
 * with a probe of DTrace's kinst on it.  A breakpoint stands behind the
 * copy here, and kinst knows the way back: the copy does not say which
 * function it is of, so it may be of this one.  An interrupt does not
 * leave such a context, because kinst has the copy run with interrupts
 * masked; a page fault that the instruction causes does.
 */
uintptr_t
livepatch_md_copy(uintptr_t pc, uintptr_t end __unused,
    uintptr_t lo __unused, uintptr_t hi __unused)
{

	return (pc);
}

/*
 * The linker makes such branches for an erratum of the Cortex-A53
 * (--fix-cortex-a53-843419, which the kernel is linked with): a load or a
 * store behind an adrp at the end of a page becomes a branch to its copy
 * behind the text, and the copy has a branch back behind it.
 */
uintptr_t
livepatch_md_branch(uintptr_t at)
{
	uint32_t i;

	if (at % A64_LEN != 0)
		return (0);
	i = livepatch_md_insn(at);
	if ((i & A64_B_MASK) != A64_B)
		return (0);
	return (livepatch_md_b_target(i, at));
}

/*
 * Can the function be redirected?  Its first bytes are read, and all of it
 * when it is asked about for the first time (len 0): a branch of its own
 * to the first instruction that is replaced could have a thread stopped
 * there, where it is taken for one that has just entered, and lead it to
 * the replacement with whatever it has in the registers by then.  A
 * function of a module has to be long enough for the longer redirection
 * then: whether a veneer will be near it is not known yet.
 */
int
livepatch_md_check(uintptr_t addr, size_t size, size_t len, const char **why)
{
	uintptr_t at, p, to;
	uint32_t i;
	size_t need;

	if ((addr & (A64_LEN - 1)) != 0 || size < A64_LEN) {
		*why = "no instruction at its entry";
		return (EINVAL);
	}
	need = livepatch_md_need(addr);
	if (len != 0 && !livepatch_md_long(addr, len))
		need = livepatch_md_head(addr) + A64_LEN;
	if (size < need) {
		*why = "function too short to be redirected";
		return (EINVAL);
	}
	at = addr + livepatch_md_head(addr);
	for (p = addr; p < addr + need; p += A64_LEN) {
		if (A64_IS_BRK(livepatch_md_insn(p))) {
			*why = "breakpoint at the entry (DTrace probe?)";
			return (EBUSY);
		}
	}
	if (len != 0) {
		if (len == need)
			return (0);
		*why = "more bytes to replace than can be";
		return (EINVAL);
	}
	for (p = at; p < addr + (size & ~(size_t)(A64_LEN - 1));
	    p += A64_LEN) {
		i = livepatch_md_insn(p);
		if ((i & A64_B_MASK) == A64_B)			/* b */
			to = livepatch_md_b_target(i, p);
		else if (A64_IS_BCOND(i) || A64_IS_CB(i) || A64_IS_TB(i))
			to = livepatch_md_cond_target(i, p);
		else
			continue;
		if (to == at) {
			*why = "it branches back to its entry";
			return (EINVAL);
		}
	}
	return (0);
}

/*
 * Whether v is a return address: the instruction before it is a call and
 * lies in [lo, v).  A breakpoint counts as one: DTrace's kinst may have
 * put it over a call.
 */
bool
livepatch_md_retaddr(uintptr_t v, uintptr_t lo)
{
	uint32_t i;

	if ((v & (A64_LEN - 1)) != 0 || v < lo + A64_LEN)
		return (false);
	i = livepatch_md_insn(v - A64_LEN);
	return ((i & A64_B_MASK) == A64_BL || A64_IS_BLR(i) || A64_IS_BRK(i));
}

uintptr_t
livepatch_md_call_target(uintptr_t v, uintptr_t lo)
{
	uint32_t i;

	if ((v & (A64_LEN - 1)) != 0 || v < lo + A64_LEN)
		return (0);
	i = livepatch_md_insn(v - A64_LEN);
	if ((i & A64_B_MASK) != A64_BL)
		return (0);
	return (livepatch_md_b_target(i, v - A64_LEN));
}

/*
 * An entry of a module's PLT, as ld.lld makes it (with a landing pad in
 * front or not):
 *
 *	adrp	x16, slot
 *	ldr	x17, [x16, :lo12:slot]
 *	add	x16, x16, :lo12:slot
 *	br	x17
 */
uintptr_t
livepatch_md_plt(uintptr_t at)
{
	uint32_t i;
	int64_t page;

	if ((at & (A64_LEN - 1)) != 0)
		return (0);
	if (livepatch_md_insn(at) == A64_BTI_C)
		at += A64_LEN;
	i = livepatch_md_insn(at);
	if ((i & 0x9f00001fU) != 0x90000010U ||
	    livepatch_md_insn(at + 3 * A64_LEN) != A64_BR_X17)
		return (0);
	/* 21 bits: the low two in 30:29, the others in 23:5. */
	page = (int64_t)((uint64_t)((i >> 5 & 0x7ffff) << 2 | (i >> 29 & 3)) <<
	    43) >> 31;
	i = livepatch_md_insn(at + A64_LEN);
	if ((i & 0xffc003ffU) != 0xf9400211U)
		return (0);
	return ((at & ~(uintptr_t)0xfff) + page + (i >> 10 & 0xfff) * 8);
}

/* No text is written while other CPUs may run it (LIVEPATCH_MD_POKE). */
struct livepatch_md_poke *volatile livepatch_md_pokes;

int
livepatch_md_poke(struct livepatch_md_poke *v __unused, size_t n __unused)
{
	return (EOPNOTSUPP);
}

/*
 * The first instruction that is replaced, when a stub runs it in the
 * function's place (sys/livepatch.h).  It has to do the same there: nothing
 * that takes the program counter (a literal, a signature made with it), no
 * system instruction but 'dmb' and no exclusive access.  Of those that do
 * take it the stub has another way to do two: an address relative to it
 * (adr, adrp), and a test that branches (cbz, cbnz, tbz, tbnz) forward by
 * no more than an add can hold.  And the stub uses x16, before it and to
 * go on behind it: an instruction that names x16 or x17 stays where it is.
 * a64.movable() of the tool has the same rule.
 */
static bool
livepatch_md_ip(uint32_t reg)
{
	return ((reg & 31) == 16 || (reg & 31) == 17);
}

static bool
livepatch_md_movable(uint32_t i)
{
	bool rm, ra;

	rm = ra = false;
	if (i == A64_NOP || A64_IS_DMB(i))
		return (true);
	if (A64_IS_ADR(i))
		return (!livepatch_md_ip(i));
	if (A64_IS_CB(i) || A64_IS_TB(i))
		return (!livepatch_md_ip(i) &&
		    livepatch_md_cond_target(i, 0) - A64_LEN <= A64_ADD_MAX);
	if ((i & 0x1c000000U) == 0x10000000U) {
		/* Data processing, immediate. */
		if ((i & 0x1f800000U) == 0x12800000U)	/* movz, movk */
			return (!livepatch_md_ip(i));
		if ((i & 0x1f800000U) == 0x13800000U) {	/* extr */
			if ((i & 0x60000000U) != 0)	/* autiasppc */
				return (false);
			rm = true;
		}
	} else if ((i & 0x0e000000U) == 0x0a000000U) {
		/* Data processing, register; a fourth to multiply and add. */
		if ((i & 0xffff0000U) == 0xdac10000U)	/* paciasppc */
			return (false);
		rm = true;
		ra = (i & 0x1f000000U) == 0x1b000000U;
	} else if ((i & 0x3a000000U) == 0x28000000U) {
		/* A pair of registers. */
		ra = true;
	} else if ((i & 0x3a000000U) == 0x38000000U) {
		/* One register; by an offset of 12 bits, or in other ways. */
		rm = (i & 0x01200000U) == 0x00200000U;
	} else
		return (false);
	return (!livepatch_md_ip(i) && !livepatch_md_ip(i >> 5) &&
	    !(rm && livepatch_md_ip(i >> 16)) &&
	    !(ra && livepatch_md_ip(i >> 10)));
}

size_t
livepatch_md_entry(const uint8_t *text, size_t size)
{
	size_t head;
	uint32_t i;

	if (size < A64_LEN)
		return (0);
	memcpy(&i, text, sizeof(i));
	head = livepatch_md_landing(i) ? A64_LEN : 0;
	/* The function goes on behind it. */
	if (size < head + 2 * A64_LEN)
		return (0);
	memcpy(&i, text + head, sizeof(i));
	return (livepatch_md_movable(i) ? head + A64_LEN : 0);
}

/* It is one. */
bool
livepatch_md_entry_single(const uint8_t *text __unused, size_t n __unused)
{
	return (true);
}

/* livepatch_md_check() has refused such a function when it was bound. */
const char *
livepatch_md_entry_jumps(const uint8_t *text __unused, size_t size __unused,
    size_t len __unused)
{
	return (NULL);
}

/*
 *	ldr	x16, [x18, #pc_curthread]
 *	ldr	w16, [x16, #td_flags]
 *	tbnz	w16, #TDF_LIVEPATCH, 1f		(or tbz)
 *	<to one side>
 * 1:	<to the other>
 *
 * To the replacement that the stub's own patch brings, when the other side
 * is the function's own code: a branch.  To a replacement else, that of
 * another patch may be anywhere:
 *
 *	ldr	x16, 2f
 *	br	x16		(or ret x16)
 * 2:	.quad	<the replacement>
 *
 * To the function's own code: what the veneer before the stub took back
 * (autiasp) is done again, then the instruction that is replaced, and the
 * way to the one behind it, where only 'ret x16' may land.  When that is
 * 'adr' or 'adrp', the stub loads the address:
 *
 *	ldr	xN, 3f
 *	ldr	x16, 2f
 *	ret	x16
 * 2:	.quad	<the instruction behind it>
 * 3:	.quad	<the address>
 *
 * and a test that branches is turned round, to skip what makes the one
 * address the other:
 *
 *	ldr	x16, 2f
 *	cbnz	xN, 1f		(for cbz)
 *	add	x16, x16, #<how far it branches>
 * 1:	ret	x16
 * 2:	.quad	<the instruction behind it>
 */
_Static_assert(powerof2(TDF_LIVEPATCH) && TDF_LIVEPATCH != 0,
    "TDF_LIVEPATCH is one bit");
_Static_assert(offsetof(struct pcpu, pc_curthread) % 8 == 0 &&
    offsetof(struct pcpu, pc_curthread) < 8 * 4096, "pc_curthread");
_Static_assert(offsetof(struct thread, td_flags) % 4 == 0 &&
    offsetof(struct thread, td_flags) < 4 * 4096, "td_flags");
_Static_assert(sizeof(((struct thread *)NULL)->td_flags) == 4, "td_flags");

#define	A64_STUB_WORDS	(LIVEPATCH_STUB_SIZE / A64_LEN)
_Static_assert(A64_STUB_WORDS >= 12, "a stub fits its room");

static size_t
livepatch_md_quad(uint32_t *w, uintptr_t v)
{

	w[0] = (uint32_t)v;
	w[1] = (uint32_t)(v >> 32);
	return (2);
}

static size_t
livepatch_md_far(uint32_t *w, uint32_t branch, uintptr_t to)
{

	w[0] = A64_LDR_X16_8;
	w[1] = branch;
	return (2 + livepatch_md_quad(&w[2], to));
}

/*
 * The instruction i of the function, and on to the one behind it.  0 when
 * it branches further than livepatch_md_movable() lets it.
 */
static size_t
livepatch_md_moved(uint32_t *w, uint32_t i, uintptr_t resume)
{
	uintptr_t at, to;
	size_t n;

	n = 0;
	at = resume - A64_LEN;
	if (A64_IS_CB(i) || A64_IS_TB(i)) {
		to = livepatch_md_cond_target(i, at) - resume;
		if (to > A64_ADD_MAX)
			return (0);
		w[n++] = A64_LDR_X16_16;
		i &= ~(A64_IS_TB(i) ? 0x0007ffe0U : 0x00ffffe0U);
		w[n++] = (i ^ 0x01000000U) | 2 << 5;
		w[n++] = A64_ADD_X16 | (uint32_t)to << 10;
		w[n++] = A64_RET_X16;
		n += livepatch_md_quad(&w[n], resume);
	} else if (A64_IS_ADR(i)) {
		w[n++] = A64_LDR_20 | (i & 31);
		n += livepatch_md_far(&w[n], A64_RET_X16, resume);
		/* 21 bits, of which the lowest two stand apart. */
		to = ((int64_t)(int32_t)(i << 8) >> 13) * 4 + (i >> 29 & 3);
		if (A64_IS_ADRP(i))
			to = (at & ~(uintptr_t)0xfff) + (to << 12);
		else
			to += at;
		n += livepatch_md_quad(&w[n], to);
	} else {
		w[n++] = i;
		n += livepatch_md_far(&w[n], A64_RET_X16, resume);
	}
	return (n);
}

int
livepatch_md_stub(uint8_t *code, uintptr_t at, uintptr_t on, uintptr_t off,
    const uint8_t *entry, size_t len, uintptr_t resume)
{
	uint32_t w[A64_STUB_WORDS], i;
	uintptr_t to;
	size_t k, n;
	bool own;

	own = on == 0 || off == 0;
	if ((on == 0 && off == 0) ||
	    (own && len != A64_LEN && len != 2 * A64_LEN))
		return (EINVAL);
	for (n = 0; n < A64_STUB_WORDS; n++)
		w[n] = A64_BRK;
	n = 0;
	w[n++] = 0xf9400250U |				/* ldr x16, [x18] */
	    (uint32_t)(offsetof(struct pcpu, pc_curthread) / 8) << 10;
	w[n++] = 0xb9400210U |				/* ldr w16, [x16] */
	    (uint32_t)(offsetof(struct thread, td_flags) / 4) << 10;
	/* What follows is for the threads that do not take this branch. */
	to = own ? (on != 0 ? on : off) : off;
	w[n] = (to == on ? 0x36000010U : 0x37000010U) |	/* tbz, tbnz w16 */
	    (uint32_t)(ffs(TDF_LIVEPATCH) - 1) << 19 |
	    (uint32_t)(own ? 2 : 5) << 5;
	n++;
	if (own) {
		if (livepatch_md_site_jump((uint8_t *)&w[n],
		    at + n * A64_LEN, to) == 0)
			return (ERANGE);
		n++;
		if (len == 2 * A64_LEN) {
			memcpy(&i, entry, sizeof(i));
			if (i == A64_PACIASP || i == A64_PACIBSP)
				w[n++] = i;
		}
		memcpy(&i, entry + len - A64_LEN, sizeof(i));
		k = livepatch_md_moved(&w[n], i, resume);
		if (k == 0)
			return (ERANGE);
		n += k;
	} else {
		n += livepatch_md_far(&w[n], livepatch_md_br(off), off);
		n += livepatch_md_far(&w[n], livepatch_md_br(on), on);
	}
	KASSERT(n <= A64_STUB_WORDS, ("%s: %zu instructions", __func__, n));
	memcpy(code, w, LIVEPATCH_STUB_SIZE);
	return (0);
}
