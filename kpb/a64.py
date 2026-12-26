"""a64.py — the AArch64 instructions a live patch has to know (kpatch-build)

The counterpart of x86.py for arm64 kernels.  Every instruction is four
bytes, so there is no length to decode; what is here is

  * the relocations of a kernel object, by what they fill in;
  * the rewrite of a reference to data of the kernel (extract.py).  The
    kernel's code reaches its data by a pair of instructions: ADRP, the
    page, as a distance of at most 4 GB, and the low 12 bits in the
    instruction after it.  A module of an arm64 kernel lies gigabytes
    above it, no linker makes such a distance a matter of the load, and
    the kernel's module linker could not fill it in.  So ADRP becomes a
    load of the page's address from a literal next to the code, which
    the module linker does fill in (an ordinary 64-bit pointer), and the
    low bits go into the second instruction when the patch is built: they
    are those of the symbol's address in the kernel image, the one the
    patch is for (a page is at least 4 KB and moves as a whole);
  * the instructions by which diff.py tells a line number that is handed
    to a function (x86.py has the same functions);
  * the start of a function: with branch protection it is a landing pad.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.3.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import struct

R_NONE = 0
R_ABS64, R_ABS32, R_ABS16 = 257, 258, 259
R_PREL64, R_PREL32, R_PREL16 = 260, 261, 262
R_LD_PREL_LO19 = 273
R_ADR_PREL_PG_HI21, R_ADR_PREL_PG_HI21_NC = 275, 276
R_ADD_ABS_LO12_NC = 277
R_LDST8_ABS_LO12_NC = 278
R_JUMP26, R_CALL26 = 282, 283
R_LDST16_ABS_LO12_NC, R_LDST32_ABS_LO12_NC = 284, 285
R_LDST64_ABS_LO12_NC, R_LDST128_ABS_LO12_NC = 286, 299
R_ADR_GOT_PAGE, R_LD64_GOT_LO12_NC = 311, 312
# In a linked file, for the module linker of the kernel.
R_GLOB_DAT, R_JUMP_SLOT, R_RELATIVE = 1025, 1026, 1027

PAGE_RELOCS = frozenset((R_ADR_PREL_PG_HI21, R_ADR_PREL_PG_HI21_NC))
# The low 12 bits of an address -> the bits of it that the instruction's
# scale leaves out.
LO12_RELOCS = {R_ADD_ABS_LO12_NC: 0, R_LDST8_ABS_LO12_NC: 0,
               R_LDST16_ABS_LO12_NC: 1, R_LDST32_ABS_LO12_NC: 2,
               R_LDST64_ABS_LO12_NC: 3, R_LDST128_ABS_LO12_NC: 4}
BRANCH_RELOCS = frozenset((R_JUMP26, R_CALL26))
GOT_RELOCS = frozenset((R_ADR_GOT_PAGE, R_LD64_GOT_LO12_NC))
DISTANCE_RELOCS = frozenset((R_PREL64, R_PREL32, R_PREL16))
SUPPORTED_RELOCS = (frozenset((R_ABS64,)) | PAGE_RELOCS | BRANCH_RELOCS |
                    GOT_RELOCS | DISTANCE_RELOCS | frozenset(LO12_RELOCS))
WIDE_RELOCS = frozenset((R_ABS64, R_PREL64))    # eight bytes, not four

PAGE = 4096
INSN = 4
ADD_MAX = 0xFFF     # the largest immediate of an add
_WORD = struct.Struct("<I")

BTI_C, BTI_JC = 0xD503245F, 0xD50324DF
PACIASP, PACIBSP = 0xD503233F, 0xD503237F
LANDING_PADS = frozenset((BTI_C, BTI_JC, PACIASP, PACIBSP))


class DecodeError(Exception):
    """Not whole instructions, or not the one that was expected."""


class Insn:
    """One instruction, by its place (as x86.Insn)."""
    __slots__ = ("start", "length")

    def __init__(self, start):
        self.start = start
        self.length = INSN

    @property
    def end(self):
        return self.start + INSN


def word(code, off):
    """The instruction at off."""
    if off < 0 or off & 3 or off + INSN > len(code):
        raise DecodeError("no instruction at %#x" % off)
    return _WORD.unpack_from(code, off)[0]


def decode(code):
    if len(code) % INSN:
        raise DecodeError("%d bytes are not whole instructions" % len(code))
    return [Insn(i) for i in range(0, len(code), INSN)]


# -- references to the kernel's data ----------------------------------------

def page_to_literal(insn):
    """'adrp xN, page' as 'ldr xN, literal' (its distance 0: an
    R_AARCH64_LD_PREL_LO19 relocation fills it in)."""
    if insn & 0x9F000000 != 0x90000000:
        raise DecodeError("%#010x is not an adrp" % insn)
    return 0x58000000 | insn & 0x1F


def put_lo12(insn, rtype, addr):
    """The instruction with the low 12 bits of addr in it."""
    scale = LO12_RELOCS[rtype]
    if rtype == R_ADD_ABS_LO12_NC:
        # add (immediate), not shifted: sf 0 0 100010 0 imm12 Rn Rd
        good = insn & 0x7FC00000 == 0x11000000
    else:
        # a load or a store with an unsigned offset: size 111 V 01 opc,
        # and the scale of the relocation is that of its size (a quad
        # register: size 00, V and the high bit of opc)
        good = insn & 0x3B000000 == 0x39000000
        size = 4 if insn & 0xFF800000 == 0x3D800000 else insn >> 30
        good = good and size == scale
    if not good:
        raise DecodeError("%#010x is not an instruction for relocation "
                          "type %d" % (insn, rtype))
    if addr & (1 << scale) - 1:
        raise DecodeError("address %#x is not aligned for relocation type "
                          "%d" % (addr, rtype))
    return insn & ~(0xFFF << 10) | (addr & PAGE - 1) >> scale << 10


# -- the start of a function ------------------------------------------------

def landing_pad(code):
    """Whether the function starts with an instruction that an indirect
    branch may land on (-mbranch-protection: 'bti c', or the 'paciasp'
    that signs the return address)."""
    return len(code) >= INSN and word(code, 0) in LANDING_PADS


def entry_len(code, far=False):
    """How much of the start of a function its redirection takes
    (livepatch_md_need() of kernel/sys/arm64/arm64/livepatch_machdep.c).
    A landing pad stays as it is.  Behind it kernel/ writes one
    instruction, a branch to a veneer in the kernel's text; in a function
    of a module (far), from where no branch goes there, what the veneer
    holds: an instruction that takes back the signature of paciasp, a load
    of the address behind the next instruction, that one, a branch, and
    the address."""
    head = INSN if landing_pad(code) else 0
    if not far:
        return head + INSN
    if head and word(code, 0) in (PACIASP, PACIBSP):
        head += INSN
    return head + 2 * INSN + 8


def branch_target(code, off):
    """Where the branch at off leads (b, b.cond, cbz, cbnz, tbz, tbnz; not
    a call), as an offset like off; None for any other instruction."""
    w = word(code, off)
    if w & 0xFC000000 == 0x14000000:                    # b
        shift, bits = 0, 26
    elif w & 0xFF000000 == 0x54000000 or \
            w & 0x7E000000 == 0x34000000:               # b.cond, cb(n)z
        shift, bits = 5, 19
    elif w & 0x7E000000 == 0x36000000:                  # tb(n)z
        shift, bits = 5, 14
    else:
        return None
    rel = w >> shift & (1 << bits) - 1
    if rel >> bits - 1:
        rel -= 1 << bits
    return off + INSN * rel


def entry_problem(code):
    """Why the first instruction (behind a landing pad) cannot be replaced
    by a branch: the function branches back to it, with whatever it has in
    the registers by then.  None when it can.  livepatch_md_check() has the
    same rule."""
    at = INSN if landing_pad(code) else 0
    for off in range(at, len(code) - INSN + 1, INSN):
        if branch_target(code, off) == at:
            return "branches back to its entry"
    return None


def endless(code, relocated=()):
    """Whether a thread that calls the function with this code stays in it
    (x86.endless()).  A module is linked here: nothing is relocated."""
    loop = False
    for off in range(0, len(code) - INSN + 1, INSN):
        w = word(code, off)
        # br, ret, eret and drps, with or without a pointer to check; the
        # same with a link (blr) is a call.
        if w & 0xFE000000 == 0xD6000000 and w >> 21 & 7 != 1:
            return False
        t = branch_target(code, off)
        if t is None:
            continue
        if not 0 <= t < len(code):
            return False
        loop = loop or t <= off
    return loop


def movable(w):
    """May a stub run the instruction w in the function's place
    (livepatch_md_movable() of kernel/sys/arm64/arm64/livepatch_machdep.c)?
    It does the same wherever it is: nothing that takes the program
    counter, no system instruction but dmb, no exclusive access.  Of those
    that do take it the stub has another way to do two: an address
    relative to it (adr, adrp), and a test that branches (cbz, cbnz, tbz,
    tbnz) forward by no more than an add can hold.  And it names neither
    x16 nor x17: the stub uses x16."""
    regs = [w, w >> 5]
    if w == 0xD503201F or w & 0xFFFFF0FF == 0xD50330BF:     # nop, dmb
        return True
    if w & 0x7C000000 == 0x34000000:    # cbz, cbnz, tbz, tbnz
        regs = [w]
        if not 0 <= branch_target(_WORD.pack(w), 0) - INSN <= ADD_MAX:
            return False
    elif w & 0x1C000000 == 0x10000000:  # data processing, immediate
        if w & 0x1F000000 == 0x10000000:            # adr, adrp
            regs = [w]
        elif w & 0x1F800000 == 0x12800000:          # movz, movn, movk
            regs = [w]
        elif w & 0x1F800000 == 0x13800000:          # extr
            if w & 0x60000000:                      # autiasppc
                return False
            regs.append(w >> 16)
    elif w & 0x0E000000 == 0x0A000000:  # data processing, register
        if w & 0xFFFF0000 == 0xDAC10000:            # paciasppc
            return False
        regs.append(w >> 16)
        if w & 0x1F000000 == 0x1B000000:            # multiply and add
            regs.append(w >> 10)
    elif w & 0x3A000000 == 0x28000000:  # a pair of registers
        regs.append(w >> 10)
    elif w & 0x3A000000 == 0x38000000:  # one register
        if w & 0x01200000 == 0x00200000:            # by a register; atomics
            regs.append(w >> 16)
    else:
        return False
    return not any(r & 31 in (16, 17) for r in regs)


def per_thread_problem(code):
    """Why kernel/ cannot switch the function of the kernel thread by
    thread, or None (livepatch_md_entry() there): a stub runs the one
    instruction that is replaced in the function's place, and goes on
    behind it."""
    at = INSN if landing_pad(code) else 0
    if len(code) < at + 2 * INSN:
        return "ends with the instruction that is replaced"
    if not movable(word(code, at)):
        return "starts with an instruction that cannot run elsewhere"
    return None


def entry_single(code):
    """Whether one instruction makes room for the redirection
    (x86.entry_single()): always."""
    return len(code) >= entry_len(code)


# -- line numbers handed to a function (diff.line_only_change()) --------------

ARG_REGS = frozenset(range(8))              # x0-x7
SAVED_REGS = frozenset(range(19, 29))       # x19-x28
BRANCH_FIELD = 0    # the relocation of a branch is at its first byte


def line_value(old, new, ins):
    """(value in old, value in new, register) when the instruction at ins
    is 'mov wN, #value' in both, of one register, else None."""
    a, b = word(old, ins.start), word(new, ins.start)
    if a & 0xFFE00000 != 0x52800000 or (a ^ b) & ~(0xFFFF << 5):
        return None
    return a >> 5 & 0xFFFF, b >> 5 & 0xFFFF, a & 0x1F


def mov_reg(code, ins):
    """(source, destination) of 'mov wD, wS' or 'mov xD, xS' (orr with the
    zero register), else None."""
    w = word(code, ins.start)
    if w & 0x7FE0FFE0 != 0x2A0003E0:
        return None
    return w >> 16 & 0x1F, w & 0x1F


def branch(code, ins):
    """('call', target) for bl, ('call', None) for blr, a call through a
    pointer, ('jmp', target) for b, else None; target is the offset the
    field encodes."""
    w = word(code, ins.start)
    if w & 0xFFFFFC1F == 0xD63F0000:
        return "call", None
    if w & 0x7C000000 != 0x14000000:
        return None
    rel = w & 0x3FFFFFF
    if rel & 0x2000000:
        rel -= 0x4000000
    return ("call" if w >> 31 else "jmp", ins.start + 4 * rel)
