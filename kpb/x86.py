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
Version: 0.4.2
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


def load_imm32(code, ins):
    """(offset of the imm32, destination register or None) of
    'mov $imm32, %r32' (B8+r), 'mov $imm32, r/m' (C7 /0) or 'push $imm32'
    (68) at ins, else None.  Line numbers that lock and assertion macros
    pass to functions are loaded this way, the ones behind the sixth
    argument pushed."""
    pos = ins.start
    if code[pos] == 0x68:
        return ins.end - 4, None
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


BRANCH_FIELD = 1    # the distance of a call or a jump follows its opcode


def line_value(old, new, ins):
    """(value in old, value in new, register or None) when the instruction
    at ins is a load_imm32() that differs in its value alone, else None."""
    mi = load_imm32(new, ins)
    if mi is None or old[ins.start:mi[0]] != new[ins.start:mi[0]]:
        return None
    off, reg = mi
    return (int.from_bytes(old[off:off + 4], "little"),
            int.from_bytes(new[off:off + 4], "little"), reg)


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
    """('call', target) for call rel32, ('call', None) for a call through
    a pointer (FF /2), ('jmp', target) for jmp rel8 or rel32, else None:
    a jump through a pointer may be one to a case of a switch.  target is
    the offset the field encodes (meaningful only when no relocation
    applies to it)."""
    op = code[ins.start]
    pos = ins.start + (0x40 <= op <= 0x4F)
    if code[pos] == 0xFF and (code[pos + 1] >> 3) & 7 == 2:
        return "call", None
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
JCC_LEN = 6             # a jump on a condition with a 32-bit distance
ENTRY_MAX = 16          # LIVEPATCH_TEXT_MAX of the kernel side
INSN_MAX = 15           # no instruction is longer
# opcode -> bytes of the immediate after its ModRM (4: 2 after a 66)
_MOVABLE_OPS = dict.fromkeys(
    (0x63, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8A, 0x8B, 0x8D, 0xD0,
     0xD1, 0xD2, 0xD3, 0xFE, 0xFF), 0)
# add, or, adc, sbb, and, sub, xor, cmp in their four forms with a ModRM
_MOVABLE_OPS.update((op, 0) for op in range(0x40) if op & 7 < 4)
_MOVABLE_OPS.update({0x6B: 1, 0x80: 1, 0x83: 1, 0xC0: 1, 0xC1: 1, 0xC6: 1,
                     0x69: 4, 0x81: 4, 0xC7: 4, 0xF6: 0, 0xF7: 0})
# opcode -> the /r it is taken with (f6 and f7 /0 have an immediate)
_MOVABLE_REG = {0xC6: (0,), 0xC7: (0,), 0xF6: (0, 2, 3), 0xF7: (0, 2, 3),
                0xFE: (0, 1), 0xFF: (0, 1, 6)}
_MOVABLE_REG.update(dict.fromkeys(
    (0xC0, 0xC1, 0xD0, 0xD1, 0xD2, 0xD3), (0, 1, 4, 5, 7)))
# what may follow a lock prefix, with memory as its destination
_MOVABLE_LOCK = frozenset([0x80, 0x81, 0x83, 0x86, 0x87, 0xF6, 0xF7, 0xFE,
                           0xFF] + [op for op in range(0x38) if op & 7 < 2])
# after 0f: movzx, movsx, imul; cmpxchg and xadd; cmovcc and setcc; bt,
# bts, btr, btc, bsf and bsr
_MOVABLE_0F = frozenset([0xAF, 0xB0, 0xB1, 0xB6, 0xB7, 0xBE, 0xBF, 0xC0,
                         0xC1, 0xA3, 0xAB, 0xB3, 0xBA, 0xBB, 0xBC, 0xBD] +
                        list(range(0x40, 0x50)) + list(range(0x90, 0xA0)))
_MOVABLE_0F_LOCK = frozenset((0xAB, 0xB0, 0xB1, 0xB3, 0xBA, 0xBB, 0xC0,
                              0xC1))
# op $imm, %al and op $imm, %eax: add, or, adc, sbb, and, sub, xor, cmp;
# test
_MOVABLE_ACC = frozenset([0xA8, 0xA9] + [op for op in range(0x40)
                                         if op & 7 in (4, 5)])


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


def _movable_pad(code, pos, n):
    """Length of the endbr64 or nop at code[pos:pos + n], else 0
    (livepatch_md_pad() of kernel/)."""
    if n >= 4 and bytes(code[pos:pos + 4]) == b"\xf3\x0f\x1e\xfa":
        return 4
    i = 0
    while i < n and i < INSN_MAX and code[pos + i] == 0x66:
        i += 1
    if i < n and code[pos + i] == 0x90:
        return i + 1 if i + 1 <= INSN_MAX else 0
    if i < n and code[pos + i] == 0x2E:     # %cs: of a long one
        i += 1
    if n - i >= 3 and code[pos + i] == 0x0F and code[pos + i + 1] == 0x1F \
            and code[pos + i + 2] & 0x38 == 0:
        k = _movable_modrm(code, pos + i + 2, pos + n)
        return i + 2 + k if k and i + 2 + k <= INSN_MAX else 0
    return 0


def _movable(code, pos, end):
    """movable(), and the bytes of the distance the instruction ends
    with when it is a jump (1 or 4), else 0."""
    n = end - pos
    i = _movable_pad(code, pos, n)
    if i:
        return i, 0
    if n >= 2 and code[pos] == 0xF3 and code[pos + 1] == 0x90:  # pause
        return 2, 0
    if code[pos:pos + 1] == b"\xe8":                # call rel32
        return (5 if n >= 5 else 0), 0
    if code[pos:pos + 1] == b"\xeb":                # jmp rel8
        return (2 if n >= 2 else 0), 1
    if code[pos:pos + 1] == b"\xe9":                # jmp rel32
        return (5 if n >= 5 else 0), 4
    if code[pos:pos + 1] == b"\xc3":                # ret
        return 1, 0
    gs = o16 = lock = False
    while i < n:
        b = code[pos + i]
        if b == 0x65 and not gs:
            gs = True
        elif b == 0x66 and not o16:
            o16 = True
        elif b == 0xF0 and not lock:
            lock = True
        else:
            break
        i += 1
    rex = 0
    if i < n and code[pos + i] & 0xF0 == 0x40:
        rex = code[pos + i]
        i += 1
    if i >= n or (o16 and rex & 0x08):
        return 0, 0
    op = code[pos + i]
    i += 1
    plain = not (gs or o16 or lock)
    wide = 2 if o16 else 4
    imm = -1
    if plain and op & 0xF0 == 0x50:                 # push, pop
        return (i if rex & 0x0E == 0 else 0), 0
    if plain and op in (0x98, 0x99):                # cltq, cltd, cqto
        return i, 0
    if plain and not rex and 0x70 <= op <= 0x7F:    # jcc rel8
        return (i + 1 if n - i >= 1 else 0), 1
    if plain and not rex and op == 0x6A:            # push $imm8
        imm = 1
    elif plain and not rex and op == 0x68:          # push $imm32
        imm = 4
    elif plain and 0xB0 <= op <= 0xB7:              # mov $imm8, %r8
        imm = 1
    elif not gs and not lock and 0xB8 <= op <= 0xBF:
        imm = 8 if rex & 0x08 else wide             # mov $imm, %r
    elif not gs and not lock and op in _MOVABLE_ACC:
        imm = wide if op & 1 else 1
    if imm >= 0:
        return (i + imm if n - i >= imm else 0), 0
    two = op == 0x0F
    if two:
        if i >= n:
            return 0, 0
        op = code[pos + i]
        i += 1
        if plain and not rex and 0x80 <= op <= 0x8F:    # jcc rel32
            return (i + 4 if n - i >= 4 else 0), 4
        if plain and not rex and op == 0x31:            # rdtsc
            return i, 0
        if plain and not rex and op in (0x01, 0xAE):
            if i >= n:
                return 0, 0
            m = code[pos + i]
            # rdtscp; lfence, mfence, sfence
            ok = m == 0xF9 if op == 0x01 else m in (0xE8, 0xF0, 0xF8)
            return (i + 1 if ok else 0), 0
        if not (gs or lock or o16) and 0xC8 <= op <= 0xCF:  # bswap
            return i, 0
        if op not in _MOVABLE_0F:
            return 0, 0
        imm = int(op == 0xBA)                           # bt $imm8, r/m
        reg = (4, 5, 6, 7) if op == 0xBA else None
        lockable = op in _MOVABLE_0F_LOCK
    else:
        imm = _MOVABLE_OPS.get(op)
        if imm is None:
            return 0, 0
        if imm == 4:
            imm = wide
        reg = _MOVABLE_REG.get(op)
        lockable = op in _MOVABLE_LOCK
    k = _movable_modrm(code, pos + i, end)
    if k == 0:
        return 0, 0
    m = code[pos + i]
    r = (m >> 3) & 7
    if reg is not None and r not in reg:
        return 0, 0
    if not two and op == 0xFF and r == 6 and not plain:     # push r/m
        return 0, 0
    if not two and op in (0xF6, 0xF7) and r == 0:       # test $imm, r/m
        imm = 1 if op == 0xF6 else wide
    # In %gs only at a fixed offset: no base, no index.
    if gs and (m >> 6 != 0 or m & 7 != 4 or code[pos + i + 1] != 0x25):
        return 0, 0
    if not two and op == 0x8D and m >> 6 == 3:
        return 0, 0
    if lock and (not lockable or m >> 6 == 3 or (
            r == 4 and op == 0xBA if two else
            (op in (0x80, 0x81, 0x83) and r == 7) or
            (op in (0xF6, 0xF7) and r == 0))):
        return 0, 0
    i += k + imm
    return (i if i <= n else 0), 0


def movable(code, pos, end):
    """Length of the instruction at code[pos:end] if a stub of kernel/ may
    run it in a function's place, else 0.  The rule of
    livepatch_md_movable() there, which must stay the same: endbr64; push
    and pop of a register, push of memory; mov of an immediate to a
    register; mov, movzx, movsx, movsxd, lea, xchg, add, adc, sub, sbb,
    and, or, xor, cmp, test and imul between registers or a register and
    memory, and the same arithmetic, test and mov with an immediate, also
    in the short forms for %al and %eax; not, neg, inc, dec and the shifts
    shl, shr, sar, rol and ror by one, by an immediate or by %cl; cltq and
    its kin; cmpxchg and xadd; bt, bts, btr, btc, bsf and bsr; setcc and
    cmovcc; all of these on 16 bits too (one 66), and those that write
    memory with a lock prefix; memory addressed by
    registers, at a fixed offset in %gs or by %rip (the stub corrects
    that displacement); a jump, on a condition or not, with a distance of
    8 or 32 bits (the stub's copy of it aims at the same place); nop in
    its forms of one to ten bytes (90 and 0f 1f /0, after up to two 66),
    which -fpatchable-function-entry puts first; ret; and call rel32, of
    which the stub makes a push of the address behind it in the function
    and a jump.  No call and no jump through a pointer."""
    return _movable(code, pos, end)[0]


def entry_len(code, start=0, end=None):
    """How many bytes at the start of the function code[start:end] a stub
    runs in its place (livepatch_md_entry() of kernel/): whole movable
    instructions that cover the jump.  0 when it does not start so, when
    one of them is a jump into the others after the first, when a return
    or a jump without a condition is not the last of them (what stands
    behind it is reached from elsewhere, perhaps by the table of a switch,
    where no search for jumps finds it), or when the stub has no room for
    them (it gives a short jump a 32-bit distance)."""
    end = len(code) if end is None else end
    lim = min(end, start + ENTRY_MAX)
    pos = start
    room = ENTRY_MAX
    jumps = []
    while pos - start < JMP_LEN:
        n, rel = _movable(code, pos, lim)
        if n == 0:
            return 0
        leaves = code[pos] in (0xC3, 0xE9, 0xEB)
        pos += n
        if leaves and pos - start < JMP_LEN:
            return 0
        if rel:
            jumps.append(pos - start + int.from_bytes(
                code[pos - rel:pos], "little", signed=True))
            room -= (JMP_LEN if leaves else JCC_LEN) - n
    n = pos - start
    if pos >= end or n > room:
        return 0
    for to in jumps:
        if 0 < to < n:
            return 0
    return n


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


def _leaves(code, ins):
    """Whether the instruction at ins may lead out of a function for good:
    a return (ret, iret, sysret, sysexit) or a jump through a pointer,
    which may be one to a case of a switch as well."""
    pos = ins.start
    while pos < ins.end and (code[pos] in PREFIXES or
                             0x40 <= code[pos] <= 0x4F):
        pos += 1
    op = code[pos:ins.end]
    return op[:1] in (b"\xc2", b"\xc3", b"\xca", b"\xcb", b"\xcf") or \
        op[:2] in (b"\x0f\x07", b"\x0f\x35") or \
        op[:1] == b"\xff" and (op[1] >> 3) & 7 in (4, 5)


def endless(code, relocated=()):
    """Whether a thread that calls the function with this code stays in it:
    it has a loop and no way out, neither a return nor a jump to another
    function (the main loop of a kernel thread).  relocated: the offsets
    in code that the linker still fills in (a module); a jump with such a
    field leads to another function.  False when in doubt."""
    try:
        insns = decode(code)
    except DecodeError:
        return False
    loop = False
    for ins in insns:
        if _leaves(code, ins):
            return False
        t = jump_target(code, ins)
        if t is None:
            continue
        if not 0 <= t < len(code) or \
                any(ins.start < r < ins.end for r in relocated):
            return False
        loop = loop or t <= ins.start
    return loop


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
