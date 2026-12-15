"""x86.py — x86-64 instruction length decoder (kpatch-build)

A PC-relative relocation is relative to the end of the instruction, not to
the end of its 4-byte field: in 'movb $1, flag(%rip)' an immediate byte
follows the displacement, so the assembler writes 'flag - 5', not
'flag - 4'.  To map 'section + addend' back to the variable it means, the
tool must know where each instruction ends.  This module decodes
instruction boundaries (lengths only, no semantics) of 64-bit code, as
kpatch and objtool do for Linux.

Supported: legacy prefixes, REX, the one-byte map, 0F, 0F38, 0F3A, 3DNow!,
VIA PadLock, VEX (C4/C5) and EVEX (62).  XOP raises DecodeError, and
callers fall back to a safe check.  Checked against llvm-objdump on a
whole FreeBSD amd64 kernel (1.5 million instructions, no mismatch).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""


class DecodeError(Exception):
    pass


PREFIXES = frozenset((0xF0, 0xF2, 0xF3, 0x2E, 0x36, 0x3E, 0x26, 0x64, 0x65,
                      0x66, 0x67))

# Immediate kinds.
NONE, IB, IW, IZ, IV, IW_IB, MOFFS = range(7)


def _ranges(*spans):
    out = set()
    for a, b in spans:
        out.update(range(a, b + 1))
    return frozenset(out)


# One-byte map, 64-bit mode.
_INVALID1 = frozenset((0x06, 0x07, 0x0E, 0x16, 0x17, 0x1E, 0x1F, 0x27, 0x2F,
                       0x37, 0x3F, 0x60, 0x61, 0x82, 0x9A, 0xCE, 0xD4, 0xD5,
                       0xD6, 0xEA))
_MODRM1 = _ranges((0x00, 0x03), (0x08, 0x0B), (0x10, 0x13), (0x18, 0x1B),
                  (0x20, 0x23), (0x28, 0x2B), (0x30, 0x33), (0x38, 0x3B),
                  (0x63, 0x63), (0x69, 0x69), (0x6B, 0x6B), (0x80, 0x8F),
                  (0xC0, 0xC1), (0xC6, 0xC7), (0xD0, 0xD3), (0xD8, 0xDF),
                  (0xF6, 0xF7), (0xFE, 0xFF))
_IMM1 = {}
for _op in (0x04, 0x0C, 0x14, 0x1C, 0x24, 0x2C, 0x34, 0x3C, 0x6A, 0x6B, 0x80,
            0x83, 0xA8, 0xC0, 0xC1, 0xC6, 0xCD, 0xE4, 0xE5, 0xE6, 0xE7,
            0xEB):
    _IMM1[_op] = IB
for _op in range(0x70, 0x80):                     # jcc rel8
    _IMM1[_op] = IB
for _op in range(0xB0, 0xB8):                     # mov r8, imm8
    _IMM1[_op] = IB
for _op in range(0xE0, 0xE4):                     # loop*, jrcxz rel8
    _IMM1[_op] = IB
for _op in (0x05, 0x0D, 0x15, 0x1D, 0x25, 0x2D, 0x35, 0x3D, 0x68, 0x69, 0x81,
            0xA9, 0xC7):
    _IMM1[_op] = IZ
for _op in range(0xB8, 0xC0):                     # mov r, imm32/imm64
    _IMM1[_op] = IV
for _op in range(0xA0, 0xA4):                     # mov al/rax <-> moffs
    _IMM1[_op] = MOFFS
_IMM1[0xC2] = IW
_IMM1[0xCA] = IW
_IMM1[0xC8] = IW_IB                                # enter
_REL32 = frozenset((0xE8, 0xE9))                  # call/jmp rel32

# Two-byte map (0F xx).
_INVALID2 = frozenset((0x04, 0x0A, 0x0C, 0x24, 0x25, 0x26, 0x27, 0x36, 0x39,
                       0x3B, 0x3C, 0x3D, 0x3E, 0x3F, 0x7A, 0x7B))
_NOMODRM2 = _ranges((0x05, 0x09), (0x0B, 0x0B), (0x0E, 0x0E), (0x30, 0x37),
                    (0x77, 0x77), (0x80, 0x8F), (0xA0, 0xA2), (0xA8, 0xAA),
                    (0xC8, 0xCF))
_IB2 = frozenset((0x70, 0x71, 0x72, 0x73, 0xA4, 0xAC, 0xBA, 0xC2, 0xC4, 0xC5,
                  0xC6))


class Insn:
    __slots__ = ("start", "length")

    def __init__(self, start, length):
        self.start = start
        self.length = length

    @property
    def end(self):
        return self.start + self.length

    def __repr__(self):
        return "<Insn %#x+%d>" % (self.start, self.length)


def _modrm_len(code, pos, end):
    """Bytes taken by ModRM, SIB and displacement starting at pos."""
    if pos >= end:
        raise DecodeError("truncated at ModRM")
    modrm = code[pos]
    mod, rm = modrm >> 6, modrm & 7
    n = 1
    if mod == 3:
        return n
    if rm == 4:
        if pos + 1 >= end:
            raise DecodeError("truncated at SIB")
        sib = code[pos + 1]
        n += 1
        if mod == 0 and sib & 7 == 5:
            n += 4
    elif mod == 0 and rm == 5:
        n += 4                                    # RIP-relative disp32
    if mod == 1:
        n += 1
    elif mod == 2:
        n += 4
    return n


def _imm_len(kind, opsize16, rexw, addr32):
    if kind == NONE:
        return 0
    if kind == IB:
        return 1
    if kind == IW:
        return 2
    if kind == IW_IB:
        return 3
    if kind == IZ:
        return 2 if opsize16 and not rexw else 4
    if kind == IV:
        if rexw:
            return 8
        return 2 if opsize16 else 4
    if kind == MOFFS:
        return 4 if addr32 else 8
    raise AssertionError(kind)


def insn_length(code, start, end=None):
    """Length of the instruction at code[start:]."""
    end = len(code) if end is None else end
    pos = start
    opsize16 = addr32 = rexw = False
    # Legacy prefixes, then REX.  A REX byte counts only right before the
    # opcode: one followed by another prefix is ignored by the CPU.
    while pos < end:
        b = code[pos]
        if b in PREFIXES:
            if b == 0x66:
                opsize16 = True
            elif b == 0x67:
                addr32 = True
            rexw = False
        elif 0x40 <= b <= 0x4F:
            rexw = bool(b & 8)
        else:
            break
        pos += 1
        if pos - start > 14:
            raise DecodeError("too many prefixes at %#x" % start)
    if pos >= end:
        raise DecodeError("truncated instruction at %#x" % start)
    op = code[pos]
    pos += 1

    if op in (0xC4, 0xC5, 0x62):                  # VEX, EVEX
        if op == 0x62:
            if pos + 2 >= end:
                raise DecodeError("truncated EVEX at %#x" % start)
            mmap, pos = code[pos] & 0x07, pos + 3
        elif op == 0xC5:
            if pos >= end:
                raise DecodeError("truncated VEX at %#x" % start)
            mmap, pos = 1, pos + 1
        else:
            if pos + 1 >= end:
                raise DecodeError("truncated VEX at %#x" % start)
            mmap, pos = code[pos] & 0x1F, pos + 2
        if pos >= end:
            raise DecodeError("truncated VEX at %#x" % start)
        vop = code[pos]
        pos += 1
        if mmap == 1 and vop == 0x77:             # vzeroupper/vzeroall
            return _checked(pos, start, end)
        if mmap not in (1, 2, 3, 5, 6):
            raise DecodeError("unknown VEX map %d at %#x" % (mmap, start))
        pos += _modrm_len(code, pos, end)
        if mmap == 3 or (mmap == 1 and vop in _IB2):
            pos += 1
        return _checked(pos, start, end)
    if op == 0x8F and pos < end and (code[pos] >> 3) & 7 != 0:
        raise DecodeError("XOP instruction at %#x not supported" % start)

    if op == 0x0F:
        if pos >= end:
            raise DecodeError("truncated 0F at %#x" % start)
        op2 = code[pos]
        pos += 1
        if op2 == 0x38:
            if pos >= end:
                raise DecodeError("truncated 0F38 at %#x" % start)
            pos += 1
            pos += _modrm_len(code, pos, end)
            return _checked(pos, start, end)
        if op2 == 0x3A:
            if pos >= end:
                raise DecodeError("truncated 0F3A at %#x" % start)
            pos += 1
            pos += _modrm_len(code, pos, end) + 1
            return _checked(pos, start, end)
        if op2 == 0x0F:                           # 3DNow!: suffix byte
            pos += _modrm_len(code, pos, end) + 1
            return _checked(pos, start, end)
        if op2 in _INVALID2:
            raise DecodeError("invalid opcode 0f %02x at %#x" % (op2, start))
        if 0x80 <= op2 <= 0x8F:                   # jcc rel32
            return _checked(pos + 4, start, end)
        if op2 not in _NOMODRM2:
            pos += _modrm_len(code, pos, end)
        if op2 in _IB2:
            pos += 1
        return _checked(pos, start, end)

    if op in _INVALID1:
        raise DecodeError("invalid opcode %02x at %#x" % (op, start))
    if op in _REL32:
        return _checked(pos + 4, start, end)
    kind = _IMM1.get(op, NONE)
    if op in _MODRM1:
        if op in (0xF6, 0xF7):                    # test r/m, imm
            if pos >= end:
                raise DecodeError("truncated at ModRM")
            if (code[pos] >> 3) & 7 in (0, 1):
                kind = IB if op == 0xF6 else IZ
        pos += _modrm_len(code, pos, end)
    pos += _imm_len(kind, opsize16, rexw, addr32)
    return _checked(pos, start, end)


def _checked(pos, start, end):
    if pos > end:
        raise DecodeError("instruction at %#x runs past the end" % start)
    if pos - start > 15:
        raise DecodeError("instruction at %#x longer than 15 bytes" % start)
    return pos - start


def decode(code, start=0, end=None):
    """Decode code[start:end] linearly; return the list of Insn."""
    end = len(code) if end is None else end
    out = []
    pos = start
    while pos < end:
        n = insn_length(code, pos, end)
        out.append(Insn(pos, n))
        pos += n
    return out


def containing(insns, offset):
    """The Insn that contains byte offset, or None (binary search)."""
    lo, hi = 0, len(insns)
    while lo < hi:
        mid = (lo + hi) // 2
        ins = insns[mid]
        if offset < ins.start:
            hi = mid
        elif offset >= ins.end:
            lo = mid + 1
        else:
            return ins
    return None


# Registers that pass the first integer arguments (SysV amd64 ABI) and
# those a callee preserves.
ARG_REGS = frozenset((7, 6, 2, 1, 8, 9))          # rdi rsi rdx rcx r8 r9
SAVED_REGS = frozenset((3, 5, 12, 13, 14, 15))    # rbx rbp r12-r15


def mov_imm32(code, ins):
    """(offset of the imm32, destination register or None) of
    'mov $imm32, %r32' (B8+r) or 'mov $imm32, r/m' (C7 /0) at ins, else
    None.  Line numbers that lock and assertion macros pass to functions
    are loaded this way."""
    pos = ins.start
    rex = 0
    if 0x40 <= code[pos] <= 0x4F:
        rex = code[pos]
        pos += 1
    op = code[pos]
    if 0xB8 <= op <= 0xBF and not rex & 8 and ins.end - pos == 5:
        return ins.end - 4, (op & 7) | (rex & 1) << 3
    if op == 0xC7 and (code[pos + 1] >> 3) & 7 == 0:
        modrm = code[pos + 1]
        reg = (modrm & 7) | (rex & 1) << 3 if modrm >> 6 == 3 else None
        return ins.end - 4, reg
    return None


def mov_reg(code, ins):
    """(source, destination) of a register-to-register mov (89 or 8B with
    a register operand) at ins, else None."""
    pos = ins.start
    rex = 0
    if 0x40 <= code[pos] <= 0x4F:
        rex = code[pos]
        pos += 1
    if ins.end - pos != 2 or code[pos] not in (0x89, 0x8B):
        return None
    modrm = code[pos + 1]
    if modrm >> 6 != 3:
        return None
    reg = (modrm >> 3) & 7 | (rex & 4) << 1
    rm = modrm & 7 | (rex & 1) << 3
    return (reg, rm) if code[pos] == 0x89 else (rm, reg)


def branch(code, ins):
    """('call', target) for call rel32, ('jmp', target) for jmp rel8 or
    rel32, else None.  target is the offset the field encodes (meaningful
    only when no relocation applies to it)."""
    op = code[ins.start]
    if ins.length == 5 and op in _REL32:
        rel = int.from_bytes(code[ins.start + 1:ins.end], "little",
                             signed=True)
        return ("call" if op == 0xE8 else "jmp", ins.end + rel)
    if ins.length == 2 and op == 0xEB:
        rel = int.from_bytes(code[ins.start + 1:ins.end], "little",
                             signed=True)
        return ("jmp", ins.end + rel)
    return None


# -- the entry of a function, for a switch thread by thread (kernel/) -------

JMP_LEN = 5             # the jump that redirects a function
ENTRY_MAX = 16          # LIVEPATCH_TEXT_MAX of the kernel side
# opcode -> bytes of the immediate after its ModRM
_MOVABLE_OPS = dict.fromkeys(
    (0x01, 0x03, 0x09, 0x0B, 0x21, 0x23, 0x29, 0x2B, 0x31, 0x33, 0x38,
     0x39, 0x3A, 0x3B, 0x63, 0x84, 0x85, 0x88, 0x89, 0x8A, 0x8B, 0x8D), 0)
_MOVABLE_OPS.update({0x80: 1, 0x83: 1, 0xC6: 1, 0x81: 4, 0xC7: 4})
_MOVABLE_0F = frozenset((0xB6, 0xB7, 0xBE, 0xBF))


def _movable_modrm(code, pos, end):
    """Length of the ModRM byte at code[pos:end] with its SIB byte and
    displacement; 0 when it is cut short (livepatch_md_modrm() of
    kernel/)."""
    if pos >= end:
        return 0
    m = code[pos]
    k = 1
    if m >> 6 == 3:
        return k
    if m & 7 == 4:
        if end - pos < 2:
            return 0
        if m >> 6 == 0 and code[pos + 1] & 7 == 5:
            k += 4
        k += 1
    elif m >> 6 == 0 and m & 7 == 5:
        k += 4                                    # disp32(%rip)
    if m >> 6 == 1:
        k += 1
    elif m >> 6 == 2:
        k += 4
    return k if pos + k <= end else 0


def movable(code, pos, end):
    """Length of the instruction at code[pos:end] if a stub of kernel/ may
    run it in a function's place, else 0.  The rule of
    livepatch_md_movable() there, which must stay the same: endbr64; push
    and pop of a register; mov $imm32 to a register; mov, movzx, movsx,
    movsxd, lea, add, sub, and, or, xor, cmp and test between registers
    or a register and memory, and the same arithmetic and mov with an
    immediate; memory addressed by registers, at a fixed offset in %gs
    or by %rip (the stub corrects that displacement); nop in its forms
    of one to ten bytes (90 and 0f 1f /0, after up to two 66), which
    -fpatchable-function-entry puts first."""
    n = end - pos
    if n >= 4 and bytes(code[pos:pos + 4]) == b"\xf3\x0f\x1e\xfa":
        return 4
    i = 0
    while i < 2 and i < n and code[pos + i] == 0x66:
        i += 1
    if i < n and code[pos + i] == 0x90:
        return i + 1
    if n - i >= 3 and code[pos + i] == 0x0F and code[pos + i + 1] == 0x1F \
            and code[pos + i + 2] & 0x38 == 0:
        m = code[pos + i + 2]
        i += 3
        if m >> 6 != 3 and m & 7 == 4:
            if i >= n:
                return 0
            if m >> 6 == 0 and code[pos + i] & 7 == 5:
                i += 4
            i += 1
        elif m >> 6 == 0 and m & 7 == 5:
            i += 4
        if m >> 6 == 1:
            i += 1
        elif m >> 6 == 2:
            i += 4
        return i if i <= n else 0
    if i:
        return 0
    gs = n > 0 and code[pos] == 0x65
    if gs:
        i = 1
    rex = 0
    if i < n and code[pos + i] & 0xF0 == 0x40:
        rex = code[pos + i]
        i += 1
    if i >= n:
        return 0
    op = code[pos + i]
    i += 1
    if not gs and op & 0xF0 == 0x50:
        return i if rex & 0x0E == 0 else 0
    if not gs and 0xB8 <= op <= 0xBF:
        return i + 4 if rex & 0x08 == 0 and n - i >= 4 else 0
    if op == 0x0F:
        if i >= n or code[pos + i] not in _MOVABLE_0F:
            return 0
        i += 1
        op = 0x8B
    imm = _MOVABLE_OPS.get(op)
    if imm is None:
        return 0
    k = _movable_modrm(code, pos + i, end)
    if k == 0:
        return 0
    m = code[pos + i]
    if gs and (m >> 6 != 0 or m & 7 != 4 or code[pos + i + 1] != 0x25):
        return 0
    if op == 0x8D and m >> 6 == 3:
        return 0
    if op in (0xC6, 0xC7) and (m >> 3) & 7 != 0:
        return 0
    i += k + imm
    return i if i <= n else 0


def entry_len(code, start=0, end=None):
    """How many bytes at the start of the function code[start:end] a stub
    runs in its place (livepatch_md_entry() of kernel/): whole movable
    instructions that cover the jump.  0 when it does not start so."""
    end = len(code) if end is None else end
    lim = min(end, start + ENTRY_MAX)
    pos = start
    while pos - start < JMP_LEN:
        n = movable(code, pos, lim)
        if n == 0:
            return 0
        pos += n
    return pos - start if pos < lim else 0


def entry_single(code, start=0, end=None):
    """Whether the first instruction of the function code[start:end] makes
    room for the jump alone (livepatch_md_entry_single() of kernel/), as
    the nop of -fpatchable-function-entry=5 does: no thread can then be
    stopped inside what the jump replaces, and a switch thread by thread
    starts without reading the stacks."""
    end = len(code) if end is None else end
    return movable(code, start, min(end, start + ENTRY_MAX)) >= JMP_LEN


def jump_target(code, ins):
    """The offset a direct jump at ins aims at (jmp, jcc, loop, jcxz with
    a rel8 or rel32), else None.  Meaningful only when no relocation
    applies to the field."""
    pos = ins.start
    while pos < ins.end and (code[pos] in PREFIXES or
                             0x40 <= code[pos] <= 0x4F):
        pos += 1
    if pos >= ins.end:
        return None
    op = code[pos]
    size = 0
    if op == 0xE9 or (op == 0x0F and pos + 1 < ins.end and
                      0x80 <= code[pos + 1] <= 0x8F):
        size = 4
    elif op == 0xEB or 0x70 <= op <= 0x7F or 0xE0 <= op <= 0xE3:
        size = 1
    if size == 0 or ins.end - size <= pos:
        return None
    rel = int.from_bytes(code[ins.end - size:ins.end], "little", signed=True)
    return ins.end + rel


def per_thread_problem(code):
    """Why kernel/ cannot switch the function with this code thread by
    thread, or None.  Its first instructions then run in a stub while the
    rest runs in place: they must be movable, and no jump of the function
    may aim at one of them after the first (the kernel side cannot see
    that: it reads the entry only)."""
    n = entry_len(code)
    if n == 0:
        return ("does not start with instructions that can run in a stub "
                "(%s)" % bytes(code[:8]).hex())
    try:
        insns = decode(code)
    except DecodeError as e:
        return "its code cannot be decoded (%s)" % e
    for ins in insns:
        t = jump_target(code, ins)
        if t is not None and 0 < t < n:
            return ("a jump at +%#x aims at +%#x, one of its first %d "
                    "bytes, which run in a stub" % (ins.start, t, n))
    return None
