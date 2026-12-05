"""diff.py — compare original and patched objects function by function (kpatch-build)

Both objects must come from the same source file, compiled with the same
flags plus -ffunction-sections -fdata-sections.  A function counts as changed
when its code bytes or its relocations differ after normalization:
relocations are compared by what they point to (symbol name, string literal
contents, constant bytes), not by section offsets, so adding a string or a
function elsewhere in the file does not mark unrelated functions as changed.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import hashlib

from . import elf

# Sections that never matter for code comparison.
IGNORED_PREFIXES = (".debug", ".comment", ".note", ".llvm_addrsig",
                    ".llvm.call-graph-profile", ".eh_frame", ".group",
                    ".symtab", ".strtab", ".shstrtab", ".rela", ".rel.",
                    ".ctf", ".SUNW_ctf", ".gnu.warning")

# FreeBSD linker sets: SYSINIT, SYSCTL, MODULE metadata, DPCPU, VNET, ...
LINKER_SET_PREFIX = "set_"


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

    def sec(self, idx):
        return self.elf.sections[idx]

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


def _target_bias(rela):
    # PC-relative fields on x86-64 are encoded relative to the end of the
    # 4-byte field; assume no trailing immediate (true for call/jmp/lea).
    if rela.type in (elf.R_X86_64_PC32, elf.R_X86_64_PLT32) or \
            rela.type in elf.RELAXABLE_GOT_RELOCS:
        return 4
    if rela.type == elf.R_X86_64_PC64:
        return 8
    return 0


def describe_target(obj, rela, seen=None):
    """Normalized, comparable description of a relocation target."""
    sym = obj.elf.symbols[rela.sym]
    if sym.type == elf.STT_SECTION:
        tsec = obj.sec(sym.shndx)
        off = rela.addend + _target_bias(rela)
        if tsec.flags & elf.SHF_MERGE and tsec.flags & elf.SHF_STRINGS:
            s = elf.cstring_at(tsec.data, off)
            if s is not None:
                return ("str", s)
        if tsec.flags & elf.SHF_MERGE and tsec.entsize:
            start = off - off % tsec.entsize
            return ("const", bytes(tsec.data[start:start + tsec.entsize]),
                    off - start)
        owner = obj.symbol_at(tsec.index, off)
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


def linker_set_signature(obj, sec):
    return (bytes(sec.data),
            [(r.offset, r.type, describe_target(obj, r))
             for r in obj.elf.relas_for(sec.index)])


class TUDiff:
    """Result of comparing one translation unit."""

    def __init__(self, srcfile, orig_path, patched_path):
        self.srcfile = srcfile
        self.orig_path = orig_path
        self.patched_path = patched_path
        self.changed = []        # function names (exist in both)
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


def diff_objects(orig, patched):
    """Compare two ObjInfo instances of the same TU."""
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
