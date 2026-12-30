"""diff.py — compare original and patched objects function by function (kpatch-build)

Both objects must come from the same source file, compiled with the same
flags plus -ffunction-sections -fdata-sections.  A function counts as changed
when its code bytes or its relocations differ after normalization:
relocations are compared by what they point to (symbol name, string literal
contents, constant bytes), not by section offsets, so adding a string or a
function elsewhere in the file does not mark unrelated functions as changed.
Nor do the numbers clang gives names it has to set apart in a file (a
static of a block, the table of a switch): the patched object's are
paired with the original's (pair_numbered()).

Given the patch's LineContext of the source file (kpb/patchmap.py), a
function whose code differs only in line numbers passed to calls
(__LINE__ of vn_lock(), and of lock and assertion macros in kernels with
WITNESS or INVARIANTS) is reported as line_only instead of changed, as
Linux kpatch-build does for its line macros.  The patch must touch no
line of the function, and each differing instruction must load an imm32
that goes to a call, with old a line of an untouched function and
map(old) == new.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import hashlib
import re

from . import a64, data, elf, x86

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

# The set of the sysctls: a pointer to each struct sysctl_oid.
SYSCTL_SET = "set_sysctl_set"

# Possible distances from a 4-byte PC-relative field to the end of its
# instruction: no immediate, imm8, imm16, imm32.
POSSIBLE_BIASES = (4, 5, 6, 8)

# A line number is loaded at most this many instructions before the call
# that takes it (up to 16 for vn_lock() on arm64, which fills a structure
# with it and two addresses of two instructions each).
LINE_ARG_WINDOW = 20


# A name that clang has to set apart from another of the file gets a
# number: a static of a block ("f.buf.263"), the table of a switch (in
# section ".rodata..Lswitch.table.f.269").  The numbers count through the
# whole file, so a patch that adds a string or a static before them
# renumbers them all.
NUMBERED = re.compile(r"^(.+)\.([0-9]+)$")


# A number in a name that may be that of the line a macro stands on.
LINE_NUMBER = re.compile(r"(?<![0-9])[1-9][0-9]*(?![0-9])")


# What gcc calls the part of a function that it has put elsewhere because
# it seldom runs (paths to a panic, to a cold function).
COLD_PART = re.compile(r"^(.+)\.cold(\.[0-9]+)?$")


# What reads the instructions of an object, by its machine.
MACHINES = {elf.EM_X86_64: x86, elf.EM_AARCH64: a64}


class DiffError(Exception):
    pass


def unnumbered(name):
    m = NUMBERED.match(name)
    return m.group(1) if m else name


class ObjInfo:
    """Indexes one relocatable object."""

    def __init__(self, path, srcfile=None):
        self.path = path
        self.elf = elf.ElfFile(path)
        if self.elf.e_type != elf.ET_REL:
            raise DiffError("%s: not a relocatable object" % path)
        if self.elf.e_machine not in MACHINES:
            raise DiffError("%s: only x86-64 (amd64) and AArch64 (arm64) are "
                            "supported" % path)
        self.insns = MACHINES[self.elf.e_machine]
        files = [s.name for s in self.elf.symbols if s.type == elf.STT_FILE]
        self.srcfile = srcfile or (files[0] if files else None)
        self.funcs = {}      # name -> Symbol
        self.objects = {}    # name -> Symbol
        # Of the patched object: name of a local object -> the name of
        # the same object in the original one (pair_numbered()).
        self.rename = {}
        # Another name of a function (__strong_reference(), #pragma weak)
        # -> the symbol in funcs.
        self.aliases = {}
        self.owner = {}      # section index -> list of named symbols in it
        self._unname_literals()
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
        self._settle_aliases()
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

    def _unname_literals(self):
        """clang refers to a string literal by the section and the place
        in it, but by a symbol of its own (".L.str.8") when the reference
        is to a place past its beginning.  Make those relative to the
        section too: such a name says nothing (NUMBERED), the string
        does (describe_target())."""
        secsyms = {s.shndx: s.index for s in self.elf.symbols
                   if s.type == elf.STT_SECTION}
        gone = {}
        for sym in list(self.elf.symbols):
            if not sym.name.startswith(".L") or not sym.local or \
                    sym.type == elf.STT_SECTION or not sym.defined or \
                    sym.shndx >= elf.SHN_LORESERVE or \
                    not self.sec(sym.shndx).flags & elf.SHF_MERGE:
                continue
            if sym.shndx not in secsyms:
                new = elf.Symbol(len(self.elf.symbols), "",
                                 elf.STT_SECTION, 0, sym.shndx, 0, 0, None)
                self.elf.symbols.append(new)
                secsyms[sym.shndx] = new.index
            gone[sym.index] = (secsyms[sym.shndx], sym.value)
            sym.type = elf.STT_NOTYPE       # no object of this file
        if not gone:
            return
        for relas in self.elf.relas.values():
            for r in relas:
                if r.sym in gone:
                    r.sym, value = gone[r.sym]
                    r.addend += value

    def _settle_aliases(self):
        """Of the names of one function keep one in funcs and owner: a
        global one before a weak and a static one, so that both objects
        of a source file keep the same."""
        rank = {elf.STB_GLOBAL: 0, elf.STB_WEAK: 1}
        groups = {}
        for sym in self.funcs.values():
            groups.setdefault((sym.shndx, sym.value, sym.size),
                              []).append(sym)
        for group in groups.values():
            if len(group) < 2 or not group[0].size:
                continue
            group.sort(key=lambda s: (rank.get(s.bind, 2), s.name))
            for sym in group[1:]:
                del self.funcs[sym.name]
                self.owner[sym.shndx].remove(sym)
                self.aliases[sym.name] = group[0]

    def _set_biases(self):
        """Set Rela.bias from the instruction that holds each field."""
        for sec in self.elf.sections:
            relas = self.elf.relas_for(sec.index)
            if not relas:
                continue
            if not sec.flags & elf.SHF_EXECINSTR or self.insns is a64:
                # Data: a PC-relative value is relative to the field itself,
                # and so is one of an AArch64 instruction.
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

        owner is the named function or object the offset belongs to
        (owner_of()), or None.
        When the instruction could not be decoded, every possible
        instruction end must lead to the same owner; otherwise DiffError.
        """
        sym = self.elf.symbols[rela.sym]
        tsec = self.sec(sym.shndx)
        if rela.bias is not None:
            off = rela.addend + rela.bias
            return off, self.owner_of(tsec.index, off)
        owners = [self.owner_of(tsec.index, rela.addend + b)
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

    def owner_of(self, sec_index, offset):
        """The named function or object that a reference to an offset of a
        section is about, or None.  Mostly the one that covers it.  Code
        also names places outside an object: its end, where a loop over
        an array stops, and a base an index is added to (tbl - 8 of gcc, for
        an index that starts at 1).  The end is the end of one object, unless
        two end there; and what a section with one object is asked for is
        that object.  In read-only data only the end counts so: the rest
        may be a constant or a table without a name."""
        best = self.symbol_at(sec_index, offset)
        sec = self.sec(sec_index)
        if best is not None or sec.flags & elf.SHF_MERGE:
            return best
        places = {(s.value, s.size): s for s in self.owner.get(sec_index, ())}
        ends = [s for (value, size), s in places.items()
                if size and value + size == offset]
        if len(ends) == 1:
            return ends[0]
        if len(places) == 1 and (
                sec.flags & (elf.SHF_WRITE | elf.SHF_EXECINSTR) or
                not 0 <= offset <= sec.size):
            return next(iter(places.values()))
        return None

    def func_bytes(self, sym):
        sec = self.sec(sym.shndx)
        return bytes(sec.data[sym.value:sym.value + sym.size])

    def relas_in(self, sec_index, start, end):
        return [r for r in self.elf.relas_for(sec_index)
                if start <= r.offset < end]


def supported_relocs(obj):
    """The relocations of code that a patch can hold."""
    if obj.insns is a64:
        return a64.SUPPORTED_RELOCS
    return elf.SUPPORTED_RELOCS | elf.RELAXABLE_GOT_RELOCS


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
            return ("sym", obj.rename.get(owner.name, owner.name),
                    rela.addend - owner.value)
        # Its name is that of what the section holds: the contents
        # tell it, not the number clang gave it.
        return ("sec", unnumbered(tsec.name), rela.addend,
                section_digest(obj, tsec.index, seen))
    return ("sym", obj.rename.get(sym.name, sym.name), rela.addend)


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


# KFAIL_POINT_DEFINE() keeps "(FILE:LINE)" in the static structure of a
# fail point.
PLACE = re.compile(br"^(\(.+:)[0-9]+\)$")


def moved_place(a, b):
    """True if two results of data_signature() differ in nothing but the
    line numbers of such places in the source: the code around the object
    has moved, and the object the kernel has is as good."""
    if a[0] != b[0] or len(a[1]) != len(b[1]) or a == b:
        return False
    for (off, typ, x), (off2, typ2, y) in zip(a[1], b[1]):
        if (off, typ) != (off2, typ2):
            return False
        if x == y:
            continue
        if x[0] != "str" or y[0] != "str":
            return False
        old, new = PLACE.match(x[1]), PLACE.match(y[1])
        if old is None or new is None or old.group(1) != new.group(1):
            return False
    return True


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
    isa = patched.insns
    try:
        oins = isa.decode(obytes)
        pins = isa.decode(pbytes)
    except isa.DecodeError:
        return False
    if [(i.start, i.length) for i in oins] != \
            [(i.start, i.length) for i in pins]:
        return False
    for k, ins in enumerate(pins):
        a, b = ins.start, ins.end
        if obytes[a:b] == pbytes[a:b]:
            continue
        lv = isa.line_value(obytes, pbytes, ins)
        if lv is None:
            return False
        old, new, reg = lv
        if not ctx.moved(old, new):
            return False
        if not line_arg(isa, pbytes, pins, k, reg, {r[0] for r in prelas}):
            return False
    return True


def line_arg(isa, code, insns, k, reg, reloc_offsets):
    """The value loaded by insns[k] into reg (None: memory) goes to a call:
    a call follows, or reg is preserved across calls and some call takes
    it from there (the compiler hoists line numbers of a loop or of a
    shared unlock path into rbx or r12-r15, x19-x28 of arm64)."""
    if call_follows(isa, code, insns, k, reloc_offsets):
        return True
    if reg not in isa.SAVED_REGS:
        return False
    for n, ins in enumerate(insns):
        mv = isa.mov_reg(code, ins)
        if mv and mv[0] == reg and mv[1] in isa.ARG_REGS and \
                call_follows(isa, code, insns, n, reloc_offsets):
            return True
    return False


def call_follows(isa, code, insns, k, reloc_offsets):
    """A call (or tail jump) to another function is reached from insns[k]
    within LINE_ARG_WINDOW instructions, following jumps inside the
    function (the compiler merges the calls of several lock macros).
    One through a pointer counts: vn_lock() is VOP_LOCK1(), which hands
    the line over in a structure on the stack, to what the vnode's table
    of operations has."""
    index = {ins.start: n for n, ins in enumerate(insns)}
    n = k + 1
    for _ in range(LINE_ARG_WINDOW):
        if n >= len(insns):
            return False
        ins = insns[n]
        br = isa.branch(code, ins)
        if br is not None:
            external = ins.start + isa.BRANCH_FIELD in reloc_offsets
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


def part_of(name, funcs):
    """The one of funcs that the function of that name is a part of, or
    None."""
    m = COLD_PART.match(name)
    return m.group(1) if m and m.group(1) in funcs else None


def settle_parts(orig, patched, res):
    """gcc makes two functions of one: foo jumps to foo.cold, which jumps
    back into the middle of foo.  They go into a patch together, or the
    new code of the one would go on in the old code of the other; and
    only foo is redirected: nothing else leads to foo.cold, and a thread
    that is just there has what foo has left it in the registers.  Any
    other two functions of which one jumps into the middle of the other
    are not known to be one.  (One that only takes an address there, of
    the instruction it is about to change say, is no such function.)"""
    changed, line = set(res.changed), set(res.line_only)
    new = set(res.new_funcs)
    for name in patched.funcs:
        whole = part_of(name, patched.funcs)
        if whole is None or not {name, whole} & (changed | new):
            continue
        res.parts[name] = whole
        for names in (changed, line, new):
            names.discard(name)
        if whole not in new:
            changed.add(whole)
            line.discard(whole)
    res.changed, res.line_only = sorted(changed), sorted(line)
    res.new_funcs = sorted(new)
    for name in sorted(orig.funcs):
        whole = part_of(name, orig.funcs)
        why = ("a part of '%s' is elsewhere in the kernel ('%s', what gcc "
               "takes for seldom run): the kernel does not see a thread that "
               "is in that part during a switch, and it goes on in the code "
               "it was in" % (whole, name))
        if whole in changed and why not in res.warnings:
            res.warnings.append(why)
    moved = changed | new | set(res.parts)
    for name, sym in sorted(patched.funcs.items()):
        for r in patched.relas_in(sym.shndx, sym.value, sym.value + sym.size):
            other, off = reached(patched, sym.shndx, r)
            if other is None or other.name == name or \
                    not 0 < off < other.size or \
                    not {name, other.name} & moved or \
                    part_of(name, patched.funcs) == other.name or \
                    part_of(other.name, patched.funcs) == name:
                continue
            why = ("'%s' goes on in the middle of '%s': the two cannot be "
                   "patched apart" % (name, other.name))
            if why not in res.errors:
                res.errors.append(why)


def reached(obj, shndx, rela):
    """(function, offset in it) that a call or a jump of this section leads
    to, or (None, 0): for any other relocation, too."""
    if obj.insns is a64:
        jumps = rela.type in a64.BRANCH_RELOCS
    else:
        # The distance follows the opcode (e8, e9, 0f 8x), and that of an
        # operand its ModRM byte (mod 00, rm 101).
        data = obj.sec(shndx).data
        jumps = rela.type in (elf.R_X86_64_PC32, elf.R_X86_64_PLT32) and \
            0 < rela.offset <= len(data) and \
            data[rela.offset - 1] & 0xC7 != 0x05
    if not jumps:
        return None, 0
    sym = obj.elf.symbols[rela.sym]
    if sym.type == elf.STT_SECTION:
        off, sym = obj.section_target(rela)
        off -= sym.value if sym is not None else 0
    elif rela.bias is None:
        return None, 0
    else:
        off = rela.addend + rela.bias
    if sym is None or sym.type != elf.STT_FUNC:
        return None, 0
    return sym, off


def diff_tracepoints(orig, osec, patched, psec, res):
    """Compare the SDT tracepoint sets.  The records of a function that
    changed move with its code and are not a change of their own: they
    go into the patch with the function (extract.carry_sites()).  False
    when something else differs."""
    orecs, precs = tracepoints(orig, osec), tracepoints(patched, psec)
    here = set(res.changed) | set(res.new_funcs) | set(res.parts)
    moved = here | set(res.removed_funcs)
    for name in set(orecs) | set(precs):
        if name not in moved and orecs.get(name) != precs.get(name):
            return False
    for name in precs:
        if name in here:
            res.probe_sites[name] = len(precs[name])
    return True


def added_sysctls(orig, osec, patched, psec, res):
    """The sysctls that only the patched object has, by the names of
    their structures, or None when its set differs in anything else.  The
    kernel registers those of every file it loads, so they can go into
    the patch (extract)."""
    def entries(obj, sec):
        if sec is None:
            return []
        if any(bytes(sec.data)):
            return None
        relas = sorted(obj.elf.relas_for(sec.index), key=lambda r: r.offset)
        if [r.offset for r in relas] != list(range(0, sec.size, 8)):
            return None
        return [(r.type, describe_target(obj, r)) for r in relas]
    old, new = entries(orig, osec), entries(patched, psec)
    if old is None or new is None:
        return None
    added = []
    for e in new:
        if e in old:
            old.remove(e)
        elif e[1][0] == "sym" and e[1][2] == 0 and \
                e[1][1] in res.new_objects:
            added.append(e[1][1])
        else:
            return None
    return None if old else added


DATA_CHANGED = "live patches cannot change existing data"


class TUDiff:
    """Result of comparing one translation unit."""

    def __init__(self, srcfile, orig_path, patched_path):
        self.srcfile = srcfile
        self.orig_path = orig_path
        self.patched_path = patched_path
        self.changed = []        # function names (exist in both)
        self.line_only = []      # differ only in __LINE__ values
        self.line_data = []      # static data that does (moved_place())
        self.new_funcs = []      # only in patched
        self.removed_funcs = []  # only in orig
        self.parts = {}          # foo.cold -> foo, a changed or a new one
        self.new_objects = []    # only in patched
        self.renamed = {}        # patched name -> original (numbers)
        self.line_names = {}     # the same, named after a line
        self.ambiguous = []      # patched statics that cannot be paired
        self.numbered = {}       # paired by order alone: name -> all of them
        self.rebound = {}        # static now or no longer: name -> was it
        self.probe_sites = {}    # changed or new function -> SDT sites
        self.new_sysctls = []    # those of new_objects that are one
        self.wanted = []         # of new_objects, for extract.wanted_data()
        self.data = []           # data.Change: what the kernel shall write
        self.tables = []         # data.Table: of new_objects, as well
        self.constants = {}      # changed ones the patch brings -> readers
        self.copies = {}         # new object -> its set of COPIED_SETS
        self.pointed = {}        # changed function -> held_by() of it
        self.layouts = []        # layout.Finding, of every object, in one
        self.typed = None        # is there debug information to compare
        self.errors = []
        self.warnings = []

    @property
    def has_changes(self):
        """Whether there is something of the object for the patch to
        bring.  A sysctl that the source adds comes with nothing else, and
        so may a variable that another file uses."""
        return bool(self.changed or self.new_funcs or self.new_sysctls or
                    self.wanted or self.data or self.tables)

    def as_dict(self):
        return {"file": self.srcfile, "orig": self.orig_path,
                "patched": self.patched_path, "changed": self.changed,
                "line_only": self.line_only,
                "line_only_data": self.line_data,
                "new_functions": self.new_funcs,
                "removed_functions": self.removed_funcs,
                "parts": self.parts,
                "new_objects": self.new_objects,
                "new_sysctls": self.new_sysctls,
                "changed_data": [c.as_dict() for c in self.data],
                "changed_tables": [t.as_dict() for t in self.tables],
                "changed_constants": self.constants,
                "new_variables_with_copies": self.copies,
                "changed_structures": [f.as_dict() for f in self.layouts],
                "renamed": self.renamed, "line_names": self.line_names,
                "ambiguous": self.ambiguous,
                "probe_sites": self.probe_sites, "errors": self.errors,
                "warnings": self.warnings}


SYSINIT_SETS = ("set_sysinit_set", "set_sysuninit_set")
# What their entries point to is read when the kernel starts or the module
# is loaded, and never again.
ONCE_SETS = SYSINIT_SETS + ("set_modmetadata_set",)

# The sets that hold variables of DPCPU_DEFINE() and VNET_DEFINE(): what
# the file has are the first values, and the code uses copies of them.
COPIED_SETS = {
    "set_pcpu": "every CPU has its own copy, made when it started",
    "set_vnet": "every network stack has its own copy, made with it",
}


def set_records(obj, names):
    """Names of the objects that the entries of linker sets point to."""
    out = set()
    for sec in obj.elf.sections:
        if sec.name in names:
            for r in obj.elf.relas_for(sec.index):
                d = describe_target(obj, r)
                if d[0] == "sym" and d[1] in obj.objects:
                    out.add(d[1])
    return out


def sysinit_targets(obj):
    """Functions reachable from SYSINIT/SYSUNINIT records in this object."""
    result = set()
    for name in set_records(obj, SYSINIT_SETS):
        rec = obj.objects[name]
        for r in obj.relas_in(rec.shndx, rec.value, rec.value + rec.size):
            d = describe_target(obj, r)
            if d[0] == "sym" and d[1] in obj.funcs:
                result.add(d[1])
            elif d[0] == "sym" and d[1] in obj.aliases:
                result.add(obj.aliases[d[1]].name)
    return result


def held_by(obj, names):
    """{function: [(variable, offset, beside)]} of the static data that
    holds the address of one of these functions; beside: what the pointer
    before it names, as the entry of a table of methods has it, or None."""
    out = {}
    if not names:
        return out
    for sec in obj.elf.sections:
        if not sec.is_alloc or sec.flags & elf.SHF_EXECINSTR or \
                sec.name.startswith(LINKER_SET_PREFIX):
            continue
        before = {}
        for r in sorted(obj.elf.relas_for(sec.index), key=lambda r: r.offset):
            d = describe_target(obj, r)
            name = d[1] if d[0] == "sym" and d[2] == 0 else None
            before[r.offset] = name
            alias = obj.aliases.get(name)
            name = name if alias is None else alias.name
            owner = obj.owner_of(sec.index, r.offset) if name in names \
                else None
            if owner is not None and owner.name in obj.objects:
                off = r.offset - owner.value
                out.setdefault(name, []).append((
                    owner.name, off,
                    before.get(r.offset - 8) if off >= 8 else None))
    return out


def pair_numbered(orig, patched, res, touched=None):
    """{name in patched: name in orig} of the local objects whose names
    differ only in the numbers clang gave them.  The statics of one name
    keep their order in the file (the first has no number), so those
    that both objects have as many of are paired in that order.  Of a
    name that the patch gives one more or one less nothing can be told:
    the patched object's statics of that name go into res.ambiguous,
    and extract refuses new code that uses one of them.

    Writable ones that the patch has as many of go there too when it
    declares them otherwise (touched: patchmap.Touched, None when the
    patch is not known): it may have taken one away and added another, or
    changed their order.  A macro can hide that, so extract warns when
    new code uses one (res.numbered).  The parts that clang makes of a
    static structure ('x.0', 'x.1') are numbered by the fields the file
    uses, and nothing is said of them when no line of the patch names
    the structure.  Read-only statics are told by their contents."""
    def numbered(o):
        g = {}
        for name, sym in o.objects.items():
            m = NUMBERED.match(name)
            if m and sym.local:
                g.setdefault(m.group(1), []).append((int(m.group(2)), name))
        return g
    go, gp = numbered(orig), numbered(patched)

    def group(o, g, base):
        first = o.objects.get(base)
        return ([base] if first is not None and first.local else []) + \
            [n for _num, n in sorted(g.get(base, ()))]
    rename = {}
    for base in sorted(set(go) | set(gp)):
        o, p = group(orig, go, base), group(patched, gp, base)
        if len(o) == len(p) > 1 and any(
                patched.sec(patched.objects[n].shndx).flags & elf.SHF_WRITE
                for n in p):
            var = base.rsplit(".", 1)[-1]
            if touched is not None and var in touched.declared:
                res.ambiguous.extend(p)
            elif touched is None or var in touched.words or \
                    p[0] != base + ".0":
                res.numbered.update((n, p) for n in p)
        if o == p:
            continue
        if len(o) != len(p):
            res.ambiguous.extend(p)
            continue
        rename.update((b, a) for a, b in zip(o, p) if a != b)
    return rename


def pair_lines(orig, patched, ctx):
    """{name in patched: name in orig} of the local objects that a macro
    has named after its line, which the patch has moved: TUNABLE_INT() of
    sys/kernel.h makes __tunable_int_195, __Tunable_init_195_sys_init and
    a pointer to it in set_sysinit_set.  Names alone would tell wrong
    even where both objects have one: that of the next line, say.

    Only of what no function of either object uses.  Such data are
    compared, and nothing more; no code can come to the wrong ones when a
    name has its number from somewhere else."""
    if ctx is None:
        return {}

    def numbers(o):
        g = {}
        for name, sym in o.objects.items():
            if sym.local:
                for m in LINE_NUMBER.finditer(name):
                    g.setdefault((name[:m.start()], name[m.end():]),
                                 {})[int(m.group(0))] = name
        return g
    go, gp = numbers(orig), numbers(patched)
    moved = {key: old for key, old in go.items()
             if key in gp and set(old) != set(gp[key])}
    if not moved:
        return {}
    used = used_by_code(orig) | used_by_code(patched)
    pairs = {}
    for key, old in sorted(moved.items()):
        new = gp[key]
        if used & (set(old.values()) | set(new.values())):
            continue
        for line, name in sorted(old.items()):
            to = ctx.map(line)
            if to != line and to in new:
                pairs.setdefault(new[to], name)
    return pairs


def used_by_code(obj):
    """The names of the objects that the functions of obj refer to."""
    used = set()
    for sym in obj.funcs.values():
        for r in obj.relas_in(sym.shndx, sym.value, sym.value + sym.size):
            to = obj.elf.symbols[r.sym]
            if to.type == elf.STT_SECTION:
                _off, to = obj.section_target(r)
            if to is not None:
                used.add(to.name)
    return used


def diff_data(orig, osym, patched, psym, name, chosen):
    """(data.Change, None) for an object whose first value the patch
    changes and the user has chosen to be written (--change-data), or
    (data.Table, None), else (None, what to say about it)."""
    said = ("static data '%s' changed (initializer, size or the pointers "
            "it holds)" % name)
    vop = data.is_vop_vector(orig, name)
    table = None
    try:
        if name in set_records(orig, ONCE_SETS):
            raise data.DataError("it is read once, when the kernel starts or "
                                 "the module is loaded")
        if orig.sec(osym.shndx).name in COPIED_SETS:
            raise data.DataError(COPIED_SETS[orig.sec(osym.shndx).name])
        table = data.other_methods(
            orig, osym, patched, psym,
            lambda n: patched.rename.get(n, n))
        places = [] if table else data.changed_places(
            orig, osym, patched, psym,
            lambda a, b: describe_target(orig, a) ==
            describe_target(patched, b), vop)
    except data.DataError as e:
        return None, "%s; %s%s: %s" % (
            said, DATA_CHANGED, ", nor does --change-data" if name in chosen
            else "", e)
    if name not in chosen:
        return None, ("%s; %s, unless the kernel shall %s (--change-data %s)" %
                      (said, DATA_CHANGED, "give the new table of methods to "
                       "what has the old one" if table else
                       "write the new values into it", name))
    return table or data.Change(name, psym.name, places,
                                data.contents(orig, osym),
                                sorted(data.pointers(orig, osym)), vop), None


def diff_objects(orig, patched, line_ctx=None, touched=None, chosen=()):
    """Compare two ObjInfo instances of the same TU.  line_ctx: the
    patch's LineContext of the TU's source file (kpb/patchmap.py), or None
    to report every difference as a change; touched: what the lines of
    the patch name (patchmap.Touched), for pair_numbered(); chosen: the
    names of static data that the kernel shall change."""
    if orig.srcfile != patched.srcfile:
        raise DiffError("source file mismatch: %s vs %s" %
                        (orig.srcfile, patched.srcfile))
    res = TUDiff(patched.srcfile, orig.path, patched.path)
    res.renamed = pair_numbered(orig, patched, res, touched)
    res.line_names = pair_lines(orig, patched, line_ctx)
    patched.rename = dict(res.line_names, **res.renamed)
    # One that is new on a line where another was before is not that one.
    patched.rename.update(
        (name, name + " (new)") for name in res.line_names.values()
        if name in patched.objects and name not in patched.rename)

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
    names = {n: s.name for n, s in orig.aliases.items()}
    pnames = {n: s.name for n, s in patched.aliases.items()}
    for name in sorted(set(names) | set(pnames)):
        main = pnames.get(name)
        if names.get(name) != main and not (
                main in res.new_funcs and name not in orig.funcs and
                name not in names):
            old = names.get(name)
            res.errors.append(
                "'%s' is %s; not supported" % (
                    name, "a function of its own now, and was another name "
                    "of '%s'" % old if main is None else
                    "another name of '%s' now, and was %s" % (
                        main, "one of '%s'" % old if old else
                        "a function of its own" if name in orig.funcs else
                        "none")))
    res.removed_funcs = sorted(set(orig.funcs) - set(patched.funcs))

    refs = None
    for name in sorted(patched.objects):
        psym = patched.objects[name]
        oname = patched.rename.get(name, name)
        if oname not in orig.objects:
            res.new_objects.append(name)
            where = patched.sec(psym.shndx).name
            if where in COPIED_SETS:
                res.copies[name] = where
            continue
        old = data_signature(orig, orig.objects[oname])
        new = data_signature(patched, psym)
        if moved_place(old, new):
            res.line_data.append(oname)
        elif old != new:
            if refs is None:
                refs = data.references(patched)
            users = data.own_constant(patched, psym, refs)
            if users is not None and oname not in chosen:
                # What reads the new one is a function of the patch.
                res.constants[name] = users
                res.new_objects.append(name)
                again = [n for n in users if n in orig.funcs]
                res.changed = sorted(set(res.changed + again))
                res.line_only = [n for n in res.line_only if n not in again]
                continue
            change, why = diff_data(orig, orig.objects[oname], patched, psym,
                                    oname, chosen)
            if change is None:
                res.errors.append(why)
            elif isinstance(change, data.Table):
                res.tables.append(change)
                res.new_objects.append(name)
            else:
                res.data.append(change)
    settle_parts(orig, patched, res)

    # Not told apart in what follows: the target has the original's.
    for here, there in ((orig.funcs, patched.funcs),
                        (orig.objects, patched.objects)):
        for name in sorted(set(here) & set(there)):
            if here[name].local != there[name].local:
                res.rebound[name] = here[name].local

    osets = {s.name: s for s in orig.elf.sections
             if s.name.startswith(LINKER_SET_PREFIX)}
    psets = {s.name: s for s in patched.elf.sections
             if s.name.startswith(LINKER_SET_PREFIX)}
    for name in sorted(set(osets) | set(psets)):
        if name in COPIED_SETS:
            continue    # variables: compared one by one
        if name == SDT_TRACEPOINT_SET and diff_tracepoints(
                orig, osets.get(name), patched, psets.get(name), res):
            continue
        if name == SYSCTL_SET:
            added = added_sysctls(orig, osets.get(name), patched,
                                  psets.get(name), res)
            if added is not None:
                res.new_sysctls = added
                # The pointers in the set are no data of the patch.
                res.new_objects = [
                    n for n in res.new_objects if name not in psets or
                    patched.objects[n].shndx != psets[name].index]
                continue
        if name not in osets or name not in psets or \
                linker_set_signature(orig, osets[name]) != \
                linker_set_signature(patched, psets[name]):
            res.errors.append(
                "linker set '%s' changed (SYSINIT/SYSCTL/MODULE entries); "
                "not supported" % name)

    init_funcs = sysinit_targets(orig)
    for name in res.changed:
        if name in init_funcs:
            res.warnings.append(
                "'%s' is a SYSINIT/SYSUNINIT callback; patching it does not "
                "re-run initialization that already happened" % name)
        if name.startswith("kpatch_"):
            res.errors.append("'%s': kpatch_* functions cannot be patched"
                              % name)
    res.pointed = held_by(orig, set(res.changed))
    for name in res.changed + res.new_funcs + sorted(res.parts):
        sec = patched.sec(patched.funcs[name].shndx)
        for r in patched.elf.relas_for(sec.index):
            if r.type not in supported_relocs(patched):
                res.errors.append("'%s': unsupported relocation type %d"
                                  % (name, r.type))
                break
    return res
