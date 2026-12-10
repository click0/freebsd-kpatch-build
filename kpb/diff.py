"""diff.py — compare original and patched objects function by function (kpatch-build)

Both objects must come from the same source file, compiled with the same
flags plus -ffunction-sections -fdata-sections.  A function counts as changed
when its code bytes or its relocations differ after normalization:
relocations are compared by what they point to (symbol name, string literal
contents, constant bytes), not by section offsets, so adding a string or a
function elsewhere in the file does not mark unrelated functions as changed.

Given the patch's LineContext of the source file (kpb/patchmap.py), a
function whose code differs only in line numbers passed to calls
(__LINE__ of lock and assertion macros, kernels with WITNESS or
INVARIANTS) is reported as line_only instead of changed, as Linux
kpatch-build does for its line macros.  The patch must touch no line of
the function, and each differing instruction must load an imm32 that goes
to a call, with old a line of an untouched function and map(old) == new.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import hashlib

from . import elf, x86

# Sections that never matter for code comparison.
IGNORED_PREFIXES = (".debug", ".comment", ".note", ".llvm_addrsig",
                    ".llvm.call-graph-profile", ".eh_frame", ".group",
                    ".symtab", ".strtab", ".shstrtab", ".rela", ".rel.",
                    ".ctf", ".SUNW_ctf", ".gnu.warning")

# FreeBSD linker sets: SYSINIT, SYSCTL, MODULE metadata, DPCPU, VNET, ...
LINKER_SET_PREFIX = "set_"

# The set of DTrace's SDT tracepoints: one record (struct sdt_tracepoint
# of sys/sdt.h, four pointers) for each place where a probe is compiled
# in.  The second pointer is the place, in the function that has it.
SDT_TRACEPOINT_SET = "set_sdt_tracepoint_set"
SDT_TRACEPOINT_SIZE = 32
SDT_TRACEPOINT_PLACE = 8

# Possible distances from a 4-byte PC-relative field to the end of its
# instruction: no immediate, imm8, imm16, imm32.
POSSIBLE_BIASES = (4, 5, 6, 8)

# A line number is loaded at most this many instructions before the call
# that takes it.
LINE_ARG_WINDOW = 12


class DiffError(Exception):
    pass


class ObjInfo:
    """Indexes one relocatable object."""

    def __init__(self, path, srcfile=None):
        self.path = path
        self.elf = elf.ElfFile(path)
        if self.elf.e_type != elf.ET_REL:
            raise DiffError("%s: not a relocatable object" % path)
        if self.elf.e_machine != elf.EM_X86_64:
            raise DiffError("%s: only x86-64 (amd64) is supported" % path)
        files = [s.name for s in self.elf.symbols if s.type == elf.STT_FILE]
        self.srcfile = srcfile or (files[0] if files else None)
        self.funcs = {}      # name -> Symbol
        self.objects = {}    # name -> Symbol
        self.owner = {}      # section index -> list of named symbols in it
        for sym in self.elf.symbols:
            if not sym.name or not sym.defined or sym.shndx >= elf.SHN_LORESERVE:
                continue
            if sym.type == elf.STT_FUNC:
                self.funcs[sym.name] = sym
            elif sym.type == elf.STT_OBJECT:
                self.objects[sym.name] = sym
            else:
                continue
            self.owner.setdefault(sym.shndx, []).append(sym)
        for name, sym in self.funcs.items():
            peers = [s for s in self.owner[sym.shndx]
                     if s.type == elf.STT_FUNC]
            if len(peers) > 1:
                raise DiffError(
                    "%s: function %s shares section %s with %s; compile with "
                    "-ffunction-sections" % (path, name,
                                             self.elf.sections[sym.shndx].name,
                                             ", ".join(p.name for p in peers
                                                       if p is not sym)))
        self.decode_errors = {}  # section index -> why biases are unknown
        self._set_biases()

    def _set_biases(self):
        """Set Rela.bias from the instruction that holds each field."""
        for sec in self.elf.sections:
            relas = self.elf.relas_for(sec.index)
            if not relas:
                continue
            if not sec.flags & elf.SHF_EXECINSTR:
                # Data: a PC-relative value is relative to the field itself.
                for r in relas:
                    r.bias = 0
                continue
            try:
                insns = x86.decode(sec.data)
            except x86.DecodeError as e:
                self.decode_errors[sec.index] = str(e)
                insns = None
            for r in relas:
                if r.type not in elf.PC_RELATIVE_RELOCS:
                    r.bias = 0
                    continue
                if insns is None:
                    continue
                ins = x86.containing(insns, r.offset)
                width = 8 if r.type == elf.R_X86_64_PC64 else 4
                if ins is None or r.offset == ins.start or \
                        r.offset + width > ins.end:
                    self.decode_errors[sec.index] = (
                        "relocation at %#x does not fall inside an "
                        "instruction" % r.offset)
                    continue
                r.bias = ins.end - r.offset

    def section_target(self, rela):
        """(offset, owner) that a section-relative relocation points to.

        owner is the named function or object covering the offset, or None.
        When the instruction could not be decoded, every possible
        instruction end must lead to the same owner; otherwise DiffError.
        """
        sym = self.elf.symbols[rela.sym]
        tsec = self.sec(sym.shndx)
        if rela.bias is not None:
            off = rela.addend + rela.bias
            return off, self.symbol_at(tsec.index, off)
        owners = [self.symbol_at(tsec.index, rela.addend + b)
                  for b in POSSIBLE_BIASES]
        if any(o is not owners[0] for o in owners):
            src = [s for s, rl in self.elf.relas.items() if rela in rl]
            where = self.sec(src[0]).name if src else "?"
            raise DiffError(
                "%s: cannot tell which object the reference at %s+%#x "
                "points to (%s); candidates: %s" % (
                    self.path, where, rela.offset,
                    self.decode_errors.get(src[0] if src else -1,
                                           "instruction not decoded"),
                    ", ".join(sorted(set(o.name if o else "-"
                                         for o in owners)))))
        return rela.addend + POSSIBLE_BIASES[0], owners[0]

    def sec(self, idx):
        return self.elf.sec(idx)

    def symbol_at(self, sec_index, offset):
        """Named function/object symbol covering offset in a section."""
        best = None
        for sym in self.owner.get(sec_index, ()):
            end = sym.value + max(sym.size, 1)
            if sym.value <= offset < end:
                if best is None or sym.value > best.value:
                    best = sym
        return best

    def func_bytes(self, sym):
        sec = self.sec(sym.shndx)
        return bytes(sec.data[sym.value:sym.value + sym.size])

    def relas_in(self, sec_index, start, end):
        return [r for r in self.elf.relas_for(sec_index)
                if start <= r.offset < end]


def describe_target(obj, rela, seen=None):
    """Normalized, comparable description of a relocation target."""
    sym = obj.elf.symbols[rela.sym]
    if sym.type == elf.STT_SECTION:
        tsec = obj.sec(sym.shndx)
        off, owner = obj.section_target(rela)
        if tsec.flags & elf.SHF_MERGE and tsec.flags & elf.SHF_STRINGS:
            s = elf.cstring_at(tsec.data, off)
            if s is not None:
                return ("str", s)
        if tsec.flags & elf.SHF_MERGE and tsec.entsize:
            start = off - off % tsec.entsize
            return ("const", bytes(tsec.data[start:start + tsec.entsize]),
                    off - start)
        if owner is not None:
            return ("sym", owner.name, rela.addend - owner.value)
        return ("sec", tsec.name, rela.addend,
                section_digest(obj, tsec.index, seen))
    return ("sym", sym.name, rela.addend)


def section_digest(obj, sec_index, seen=None):
    """Digest of an anonymous section (jump table, constant pool)."""
    seen = set() if seen is None else seen
    if sec_index in seen:
        return "recursive"
    seen.add(sec_index)
    sec = obj.sec(sec_index)
    h = hashlib.sha1()
    h.update(bytes(sec.data))
    h.update(str(sec.size).encode())
    for r in obj.elf.relas_for(sec_index):
        h.update(repr((r.offset, r.type,
                       describe_target(obj, r, seen))).encode())
    return h.hexdigest()


def code_signature(obj, sym):
    sec = obj.sec(sym.shndx)
    relas = obj.relas_in(sec.index, sym.value, sym.value + sym.size)
    return (obj.func_bytes(sym),
            [(r.offset - sym.value, r.type, describe_target(obj, r))
             for r in relas])


def data_signature(obj, sym):
    sec = obj.sec(sym.shndx)
    if sec.type == elf.SHT_NOBITS:
        body = ("nobits", sym.size)
    else:
        body = bytes(sec.data[sym.value:sym.value + sym.size])
    relas = obj.relas_in(sec.index, sym.value, sym.value + max(sym.size, 1))
    return (body, [(r.offset - sym.value, r.type, describe_target(obj, r))
                   for r in relas])


def line_only_change(orig, osym, patched, psym, ctx):
    """True if the two versions of a function differ only in line numbers
    (see the module comment)."""
    if ctx is None or osym.size != psym.size or \
            not ctx.function_untouched(psym.name.split(".")[0]):
        return False
    obytes, orelas = code_signature(orig, osym)
    pbytes, prelas = code_signature(patched, psym)
    if orelas != prelas or obytes == pbytes:
        return False
    try:
        oins = x86.decode(obytes)
        pins = x86.decode(pbytes)
    except x86.DecodeError:
        return False
    if [(i.start, i.length) for i in oins] != \
            [(i.start, i.length) for i in pins]:
        return False
    for k, ins in enumerate(pins):
        a, b = ins.start, ins.end
        if obytes[a:b] == pbytes[a:b]:
            continue
        mi = x86.mov_imm32(pbytes, ins)
        if mi is None or obytes[a:mi[0]] != pbytes[a:mi[0]]:
            return False
        off, reg = mi
        old = int.from_bytes(obytes[off:off + 4], "little")
        new = int.from_bytes(pbytes[off:off + 4], "little")
        if not ctx.in_untouched_function(old) or ctx.map(old) != new:
            return False
        if not line_arg(pbytes, pins, k, reg, {r[0] for r in prelas}):
            return False
    return True


def line_arg(code, insns, k, reg, reloc_offsets):
    """The value loaded by insns[k] into reg (None: memory) goes to a call:
    a call follows, or reg is preserved across calls and some call takes
    it from there (the compiler hoists line numbers of a loop or of a
    shared unlock path into rbx or r12-r15)."""
    if call_follows(code, insns, k, reloc_offsets):
        return True
    if reg not in x86.SAVED_REGS:
        return False
    for n, ins in enumerate(insns):
        mv = x86.mov_reg(code, ins)
        if mv and mv[0] == reg and mv[1] in x86.ARG_REGS and \
                call_follows(code, insns, n, reloc_offsets):
            return True
    return False


def call_follows(code, insns, k, reloc_offsets):
    """A call (or tail jump) to another function is reached from insns[k]
    within LINE_ARG_WINDOW instructions, following jumps inside the
    function (the compiler merges the calls of several lock macros)."""
    index = {ins.start: n for n, ins in enumerate(insns)}
    n = k + 1
    for _ in range(LINE_ARG_WINDOW):
        if n >= len(insns):
            return False
        ins = insns[n]
        br = x86.branch(code, ins)
        if br is not None:
            external = ins.start + 1 in reloc_offsets
            if br[0] == "call" or external:
                return True
            if br[1] not in index:
                return False
            n = index[br[1]]
            continue
        n += 1
    return False


def linker_set_signature(obj, sec):
    return (bytes(sec.data),
            [(r.offset, r.type, describe_target(obj, r))
             for r in obj.elf.relas_for(sec.index)])


def tracepoints(obj, sec):
    """The records of the SDT tracepoint set sec (None: no such set) by
    the function they are in: {name or None: [signature]}.  None is for
    a record whose function cannot be told."""
    result = {}
    if sec is None:
        return result
    size = SDT_TRACEPOINT_SIZE
    relas = {}
    for r in obj.elf.relas_for(sec.index):
        relas.setdefault(r.offset // size, []).append(r)
    data = bytes(sec.data)
    for k in range((len(data) + size - 1) // size):
        owner = None
        sig = []
        for r in sorted(relas.get(k, ()), key=lambda r: r.offset):
            t = describe_target(obj, r)
            if r.offset % size == SDT_TRACEPOINT_PLACE and \
                    t[0] == "sym" and t[1] in obj.funcs:
                owner = t[1]
            sig.append((r.offset % size, r.type, t))
        result.setdefault(owner, []).append(
            (data[k * size:(k + 1) * size], sig))
    return result


def diff_tracepoints(orig, osec, patched, psec, res):
    """Compare the SDT tracepoint sets.  The records of a function that
    changed move with its code and are not a change of their own: the
    patch leaves them out, and the probes do not fire in the new code.
    False when something else differs."""
    orecs, precs = tracepoints(orig, osec), tracepoints(patched, psec)
    moved = set(res.changed) | set(res.new_funcs) | set(res.removed_funcs)
    for name in set(orecs) | set(precs):
        if name not in moved and orecs.get(name) != precs.get(name):
            return False
    lost = sorted(n for n in precs if n in res.changed or n in res.new_funcs)
    if lost:
        res.warnings.append(
            "%d DTrace SDT probe site(s) in %s: the probes do not fire in "
            "the patched code" % (sum(len(precs[n]) for n in lost),
                                  ", ".join("'%s'" % n for n in lost)))
    return True


class TUDiff:
    """Result of comparing one translation unit."""

    def __init__(self, srcfile, orig_path, patched_path):
        self.srcfile = srcfile
        self.orig_path = orig_path
        self.patched_path = patched_path
        self.changed = []        # function names (exist in both)
        self.line_only = []      # differ only in __LINE__ values
        self.new_funcs = []      # only in patched
        self.removed_funcs = []  # only in orig
        self.new_objects = []    # only in patched
        self.errors = []
        self.warnings = []

    @property
    def has_changes(self):
        return bool(self.changed or self.new_funcs)

    def as_dict(self):
        return {"file": self.srcfile, "orig": self.orig_path,
                "patched": self.patched_path, "changed": self.changed,
                "line_only": self.line_only,
                "new_functions": self.new_funcs,
                "removed_functions": self.removed_funcs,
                "new_objects": self.new_objects, "errors": self.errors,
                "warnings": self.warnings}


def sysinit_targets(obj):
    """Functions reachable from SYSINIT/SYSUNINIT records in this object."""
    result = set()
    for sec in obj.elf.sections:
        if sec.name not in ("set_sysinit_set", "set_sysuninit_set"):
            continue
        for r in obj.elf.relas_for(sec.index):
            d = describe_target(obj, r)
            if d[0] != "sym" or d[1] not in obj.objects:
                continue
            rec = obj.objects[d[1]]
            for r2 in obj.relas_in(rec.shndx, rec.value,
                                   rec.value + rec.size):
                d2 = describe_target(obj, r2)
                if d2[0] == "sym" and d2[1] in obj.funcs:
                    result.add(d2[1])
    return result


def diff_objects(orig, patched, line_ctx=None):
    """Compare two ObjInfo instances of the same TU.  line_ctx: the
    patch's LineContext of the TU's source file (kpb/patchmap.py), or None
    to report every difference as a change."""
    if orig.srcfile != patched.srcfile:
        raise DiffError("source file mismatch: %s vs %s" %
                        (orig.srcfile, patched.srcfile))
    res = TUDiff(patched.srcfile, orig.path, patched.path)

    for name in sorted(patched.funcs):
        if name not in orig.funcs:
            res.new_funcs.append(name)
            continue
        if code_signature(orig, orig.funcs[name]) != \
                code_signature(patched, patched.funcs[name]):
            if line_only_change(orig, orig.funcs[name], patched,
                                patched.funcs[name], line_ctx):
                res.line_only.append(name)
            else:
                res.changed.append(name)
    res.removed_funcs = sorted(set(orig.funcs) - set(patched.funcs))

    for name in sorted(patched.objects):
        psym = patched.objects[name]
        if name not in orig.objects:
            res.new_objects.append(name)
            continue
        if data_signature(orig, orig.objects[name]) != \
                data_signature(patched, psym):
            res.errors.append(
                "static data '%s' changed (initializer, size or the "
                "pointers it holds); live patches cannot change existing "
                "data" % name)

    osets = {s.name: s for s in orig.elf.sections
             if s.name.startswith(LINKER_SET_PREFIX)}
    psets = {s.name: s for s in patched.elf.sections
             if s.name.startswith(LINKER_SET_PREFIX)}
    for name in sorted(set(osets) | set(psets)):
        if name == SDT_TRACEPOINT_SET and diff_tracepoints(
                orig, osets.get(name), patched, psets.get(name), res):
            continue
        if name not in osets or name not in psets or \
                linker_set_signature(orig, osets[name]) != \
                linker_set_signature(patched, psets[name]):
            res.errors.append(
                "linker set '%s' changed (SYSINIT/SYSCTL/MODULE/DPCPU/VNET "
                "entries); not supported" % name)

    init_funcs = sysinit_targets(orig)
    for name in res.changed:
        if name in init_funcs:
            res.warnings.append(
                "'%s' is a SYSINIT/SYSUNINIT callback; patching it does not "
                "re-run initialization that already happened" % name)
        if name.startswith("kpatch_"):
            res.errors.append("'%s': kpatch_* functions cannot be patched"
                              % name)
    for name in res.changed + res.new_funcs:
        sec = patched.sec(patched.funcs[name].shndx)
        for r in patched.elf.relas_for(sec.index):
            if r.type not in elf.SUPPORTED_RELOCS and \
                    r.type not in elf.RELAXABLE_GOT_RELOCS:
                res.errors.append("'%s': unsupported relocation type %d"
                                  % (name, r.type))
                break
    return res
