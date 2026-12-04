"""extract.py — build the patch object from changed functions (kpatch-build)

Takes the patched object of one translation unit and copies only what the
live patch needs into a new relocatable object:

  * changed functions, renamed to __kpb_new_<tu>_<name> (patch targets);
  * new functions and new variables introduced by the patch;
  * anonymous read-only data they use (string literals, constant pools,
    switch jump tables).

Every other reference is turned into an undefined symbol that resolves
against the running kernel:

  * global symbols keep their names (the kernel exports all globals);
  * static (file-local) symbols become __kpb_<tu>_<name> and are described by
    a PATCH_RELOC record, so the kernel side resolves them with its private
    relocation type (SHN_FREEBSD_KPATCH) using an exact symbol position.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Phone: +38(099)6053340
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import re

from . import elf
from .diff import _target_bias
from .kernel import KernelError


class ExtractError(Exception):
    pass


class PatchedFunc:
    def __init__(self, name, new_name, sympos, srcfile, local):
        self.name = name
        self.new_name = new_name
        self.sympos = sympos
        self.srcfile = srcfile
        self.local = local


class LocalReloc:
    def __init__(self, local_name, real_name, sympos, srcfile):
        self.local_name = local_name
        self.real_name = real_name
        self.sympos = sympos
        self.srcfile = srcfile


class Extraction:
    def __init__(self, tu_id, srcfile, out_path):
        self.tu_id = tu_id
        self.srcfile = srcfile
        self.out_path = out_path
        self.funcs = []      # PatchedFunc
        self.relocs = []     # LocalReloc
        self.copied = []     # unchanged locals copied into the patch
        self.warnings = []
        self.errors = []


def _ident(s):
    return re.sub(r"[^A-Za-z0-9_]", "_", s)


class _Extractor:
    def __init__(self, tudiff, obj, kimg, tu_id, out_path):
        self.d = tudiff
        self.obj = obj
        self.k = kimg
        self.tu = tu_id
        self.res = Extraction(tu_id, obj.srcfile, out_path)
        self.w = elf.ElfWriter()
        self.included_funcs = set(tudiff.changed) | set(tudiff.new_funcs)
        self.new_objects = set(tudiff.new_objects)
        self.secmap = {}      # patched section index -> writer section
        self.secsym = {}      # patched section index -> writer STT_SECTION sym
        self.symmap = {}      # key -> writer symbol
        self.queue = []
        self.prefix = "__kpb_%d_" % tu_id

    # -- sections ------------------------------------------------------------

    def include_section(self, idx, newname=None):
        if idx in self.secmap:
            return self.secmap[idx]
        src = self.obj.sec(idx)
        if src.type not in (elf.SHT_PROGBITS, elf.SHT_NOBITS):
            raise ExtractError("cannot include section %s (type %d)" %
                               (src.name, src.type))
        name = newname or src.name
        if src.type == elf.SHT_NOBITS:
            wsec = self.w.add_section(name, src.type, src.flags, b"",
                                      src.addralign, src.entsize,
                                      size=src.size)
        else:
            wsec = self.w.add_section(name, src.type, src.flags,
                                      bytes(src.data), src.addralign,
                                      src.entsize)
        self.secmap[idx] = wsec
        self.queue.append(idx)
        return wsec

    def section_symbol(self, idx):
        if idx not in self.secsym:
            wsec = self.include_section(idx)
            self.secsym[idx] = self.w.add_symbol("", 0, 0, elf.STB_LOCAL,
                                                 elf.STT_SECTION, wsec)
        return self.secsym[idx]

    # -- symbols -------------------------------------------------------------

    def define(self, sym, name, bind):
        key = ("def", sym.index)
        if key not in self.symmap:
            newname = None
            if sym.type == elf.STT_FUNC:
                newname = ".text." + name
            wsec = self.include_section(sym.shndx, newname)
            self.symmap[key] = self.w.add_symbol(name, sym.value, sym.size,
                                                 bind, sym.type, wsec)
        return self.symmap[key]

    def undef(self, name, bind=elf.STB_GLOBAL):
        key = ("undef", name)
        if key not in self.symmap:
            self.symmap[key] = self.w.add_symbol(name, 0, 0, bind,
                                                 elf.STT_NOTYPE)
        return self.symmap[key]

    def resolve(self, sym):
        """Writer symbol standing for a named symbol of the patched object."""
        name = sym.name
        if not sym.defined:
            bind = elf.STB_WEAK if sym.bind == elf.STB_WEAK else elf.STB_GLOBAL
            if (bind != elf.STB_WEAK and ("undef", name) not in self.symmap
                    and not self.k.matches(name)):
                self.res.warnings.append(
                    "external '%s' is not in the kernel symbol table; the "
                    "module will fail to load unless another module "
                    "provides it" % name)
            return self.undef(name, bind)
        if sym.shndx >= elf.SHN_LORESERVE:
            raise ExtractError("symbol %s has special section index %#x" %
                               (name, sym.shndx))
        if sym.type == elf.STT_FUNC and name in self.included_funcs:
            return self.define_included_func(sym)
        if sym.type == elf.STT_OBJECT and name in self.new_objects:
            return self.define(sym, name, sym.bind)
        if not sym.local:
            self.require_kernel_global(name)
            return self.undef(name)
        return self.kernel_local(sym)

    def define_included_func(self, sym):
        if sym.name in self.d.changed:
            return self.define(sym, "__kpb_new_%d_%s" % (self.tu, sym.name),
                               elf.STB_GLOBAL)
        return self.define(sym, sym.name, sym.bind)

    def require_kernel_global(self, name):
        try:
            self.k.find(name, want_local=False)
        except KernelError as e:
            self.res.errors.append(
                "reference to global '%s' cannot be satisfied: %s" % (name, e))

    def kernel_local(self, sym):
        key = ("local", sym.index)
        if key in self.symmap:
            return self.symmap[key]
        try:
            pos, _ksym = self.k.find(sym.name, self.obj.srcfile,
                                     want_local=True)
        except KernelError as e:
            return self.copy_missing_local(sym, str(e))
        lname = self.prefix + _ident(sym.name)
        wsym = self.undef(lname)
        self.symmap[key] = wsym
        self.res.relocs.append(LocalReloc(lname, sym.name, pos,
                                          self.obj.srcfile))
        return wsym

    def copy_missing_local(self, sym, why):
        """A static symbol that the running kernel does not have."""
        sec = self.obj.sec(sym.shndx)
        if sym.type == elf.STT_FUNC or not sec.flags & elf.SHF_WRITE:
            self.res.warnings.append(
                "static '%s' is not in the kernel symbol table (%s); a copy "
                "is linked into the patch" % (sym.name, why))
            self.res.copied.append(sym.name)
            if sym.type == elf.STT_FUNC:
                self.included_funcs.add(sym.name)
            wsym = self.define(sym, sym.name, elf.STB_LOCAL)
            self.symmap[("local", sym.index)] = wsym
            return wsym
        self.res.errors.append(
            "writable static '%s' is not in the kernel symbol table (%s); "
            "duplicating it would split its state" % (sym.name, why))
        return self.undef(self.prefix + _ident(sym.name))

    # -- relocations ---------------------------------------------------------

    def target_of(self, rela):
        sym = self.obj.elf.symbols[rela.sym]
        if sym.type != elf.STT_SECTION:
            return self.resolve(sym), rela.addend
        tsec = self.obj.sec(sym.shndx)
        owner = self.obj.symbol_at(tsec.index, rela.addend + _target_bias(rela))
        if owner is not None:
            return self.resolve(owner), rela.addend - owner.value
        if tsec.flags & elf.SHF_WRITE and self.obj.owner.get(tsec.index):
            raise ExtractError("relocation into the middle of writable "
                               "section %s" % tsec.name)
        return self.section_symbol(tsec.index), rela.addend

    def process(self, idx):
        wsec = self.secmap[idx]
        for r in self.obj.elf.relas_for(idx):
            if r.type not in elf.SUPPORTED_RELOCS:
                raise ExtractError("%s: unsupported relocation type %d" %
                                   (self.obj.sec(idx).name, r.type))
            wsym, addend = self.target_of(r)
            self.w.add_rela(wsec, r.offset, wsym, r.type, addend)

    # -- driver --------------------------------------------------------------

    def run(self):
        fsyms = self.obj.funcs
        for name in self.d.changed:
            sym = fsyms[name]
            try:
                pos, ksym = self.k.find(name, self.obj.srcfile,
                                        want_local=sym.local)
            except KernelError as e:
                self.res.errors.append(
                    "changed function '%s' not found in the kernel: %s "
                    "(different compiler or flags? inlined everywhere?)"
                    % (name, e))
                continue
            for p in self.k.check_patchable(ksym):
                self.res.errors.append("'%s' cannot be patched: %s" %
                                       (name, p))
            wsym = self.define_included_func(sym)
            self.res.funcs.append(PatchedFunc(name, wsym.name, pos,
                                              self.obj.srcfile, sym.local))
        for name in self.d.new_funcs:
            self.define_included_func(fsyms[name])
        while self.queue:
            self.process(self.queue.pop(0))
        self.w.add_section(".note.GNU-stack", elf.SHT_PROGBITS, 0)
        self.w.write(self.res.out_path)
        return self.res


def extract(tudiff, patched_obj, kimg, tu_id, out_path):
    """Write the patch object for one TU; return an Extraction."""
    return _Extractor(tudiff, patched_obj, kimg, tu_id, out_path).run()
