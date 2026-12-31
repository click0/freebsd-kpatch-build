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

A changed function has two addresses once it is patched, and only one of
them may be seen as its address: that of the original, where the jump to
the new code is.  The patch's code calls the new copy, but where it takes
the address of the function (a callout, a handler, a comparison with a
pointer the kernel holds) it gets the original's, so what the kernel
stores is still there when the patch is gone.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import re
import struct

from . import a64, data, elf
from .diff import (COPIED_SETS, DiffError, POSSIBLE_BIASES, SDT_TRACEPOINT_PLACE,
                   SDT_TRACEPOINT_SET, SDT_TRACEPOINT_SIZE, SYSCTL_SET)
from .kernel import THIS_FILE, KernelError
from .module import SET_ENDS


class ExtractError(Exception):
    pass


KERNEL = "kernel"           # the object name of the kernel in a record
MAX_ALIGN = 1 << 21         # more than any section of a kernel asks for
# The records of the tracepoints whose probe is one of the module that the
# patch changes (LIVEPATCH_SITES_SET of kernel/, with the linker's prefix).
LIVEPATCH_SITES_SET = "set_livepatch_sites"
# What dpcpu_alloc() and vnet_data_alloc() align the variables of a module
# to, whatever they ask for.
COPY_ALIGN = {"set_pcpu": 8, "set_vnet": 16}
# kern_livepatch.c: what gives a patch the linker file of a module.
_HAS_FILES = "livepatch_sym_file"
# The old and new values of the static data that the kernel shall change.
VALUES_SECTION = ".kpatch.values"


class PatchedFunc:
    def __init__(self, name, new_name, sympos, srcfile, local, obj=KERNEL):
        self.name = name
        self.new_name = new_name
        self.sympos = sympos
        self.srcfile = srcfile
        self.local = local
        self.obj = obj          # KERNEL, or the file name of a module
        # Why kernel/ cannot switch it thread by thread, or None.
        self.per_thread_problem = None


class LocalReloc:
    def __init__(self, local_name, real_name, sympos, srcfile, obj=KERNEL):
        self.local_name = local_name
        self.real_name = real_name
        self.sympos = sympos
        self.srcfile = srcfile
        self.obj = obj


class Extraction:
    def __init__(self, tu_id, srcfile, out_path):
        self.tu_id = tu_id
        self.srcfile = srcfile
        self.out_path = out_path
        self.target = None   # kernel.ModuleImage of a module's object
        self.others = []     # those of other modules it refers to
        self.funcs = []      # PatchedFunc
        self.relocs = []     # LocalReloc
        self.data = []       # data.Record
        self.copied = []     # unchanged locals copied into the patch
        self.variables = []  # Variable: new ones with a copy per CPU or vnet
        self.relaxed = 0     # GOT references rewritten as direct ones
        self.probe_sites = 0  # DTrace SDT tracepoint records carried
        self.provides = set()  # global symbols the object defines
        self.addressed = []  # functions of the patch only, address taken
        self.missing = []    # externals the kernel does not have
        self.warnings = []
        self.errors = []


class Variable:
    """A new variable of a set of diff.COPIED_SETS."""

    def __init__(self, name, set_name, size):
        self.name = name
        self.set = set_name
        self.size = size


def missing_external(name):
    return ("external '%s' is not in the kernel symbol table, nor in one "
            "module that the patched one depends on; the module will fail "
            "to load unless another module provides it" % name)


def settle_externals(extractions):
    """The objects of one patch are linked into one module: what one of
    them defines is not missing in another (a function the patch adds
    to the kernel and calls from the new code of a module)."""
    made = set()
    for ex in extractions:
        made |= ex.provides
    for ex in extractions:
        for name in ex.missing:
            if name in made:
                ex.warnings.remove(missing_external(name))
        ex.missing = [n for n in ex.missing if n not in made]


def _ident(s):
    return re.sub(r"[^A-Za-z0-9_]", "_", s)


def relax_gotpcrel(data, off, rtype):
    """Turn a GOT-relative instruction into a direct reference, in place.

    The FreeBSD module linker (sys/amd64/amd64/elf_machdep.c) has no GOT and
    rejects GOT relocations.  Compilers emit them for some symbols anyway:
    clang up to 18 does it for __stack_chk_guard on FreeBSD targets; in the
    kernel itself ld.lld rewrites them while linking.  This does the same
    rewrites as a static linker, which are valid because a module and the
    kernel lie within 2 GB of each other (-mcmodel=kernel):

      mov foo@GOTPCREL(%rip), %r64   ->  lea foo(%rip), %r64
      call *foo@GOTPCREL(%rip)       ->  addr32 call foo
      jmp *foo@GOTPCREL(%rip)        ->  jmp foo; nop

    data is a bytearray of the section, off the offset of the 4-byte field.
    Returns (new relocation type, new field offset); raises ExtractError for
    any other instruction.
    """
    if rtype not in elf.RELAXABLE_GOT_RELOCS:
        raise ExtractError("relocation type %d cannot be rewritten" % rtype)
    if off < 2 or off + 4 > len(data):
        raise ExtractError("GOT relocation at %#x outside the code" % off)
    op, modrm = data[off - 2], data[off - 1]
    if modrm & 0xC7 != 0x05:
        raise ExtractError("GOT relocation at %#x is not RIP-relative" % off)
    if op == 0x8B:
        if (rtype != elf.R_X86_64_REX_GOTPCRELX or off < 3 or
                data[off - 3] & 0xF8 != 0x48):
            raise ExtractError("GOT load at %#x is not a 64-bit mov" % off)
        data[off - 2] = 0x8D
        return elf.R_X86_64_PC32, off
    if op == 0xFF and modrm == 0x15:
        data[off - 2:off] = b"\x67\xe8"
        return elf.R_X86_64_PC32, off
    if op == 0xFF and modrm == 0x25:
        data[off - 2] = 0xE9
        data[off - 1:off + 3] = b"\0\0\0\0"
        data[off + 3] = 0x90
        return elf.R_X86_64_PC32, off - 1
    raise ExtractError("GOT relocation at %#x in an instruction that cannot "
                       "be rewritten (opcode %#04x)" % (off, op))


def takes_address(data, off, rtype, code):
    """Whether a relocated field is the address of what it names, and not
    a branch to it.  data: the section, after relax_gotpcrel(); off: the
    offset of the field; code: the section holds instructions."""
    if rtype not in elf.PC_RELATIVE_RELOCS:
        return True
    if not code or rtype == elf.R_X86_64_PC64:
        return False        # a distance (a table of relative labels)
    # An operand relative to %rip follows its ModRM byte (mod 00, rm 101);
    # the distance of a call or a jump follows e8, e9 or 0f 8x.
    return off > 0 and data[off - 1] & 0xC7 == 0x05


_RELA = struct.Struct("<QQq")       # r_offset, r_info, r_addend


def relax_file(path):
    """(the bytes of the file with every GOT reference of its code
    rewritten as relax_gotpcrel() does it, their number).  For what the
    compiler made of sources that are not a patch's code and go into a
    module as they are: a hooks file, a module of the tests.  Nothing
    moves: symbols, sizes and the other relocations stay."""
    ef = elf.ElfFile(path)
    with open(path, "rb") as fh:
        buf = bytearray(fh.read())
    count = 0
    for sec in ef.sections:
        if sec.type != elf.SHT_RELA:
            continue
        target = ef.sec(sec.info)
        code = None
        for i in range(sec.size // _RELA.size):
            at = sec.offset + i * _RELA.size
            offset, info, addend = _RELA.unpack_from(buf, at)
            rtype = info & 0xFFFFFFFF
            if rtype not in elf.RELAXABLE_GOT_RELOCS:
                continue
            if code is None:
                code = bytearray(buf[target.offset:target.offset +
                                     target.size])
            rtype, offset = relax_gotpcrel(code, offset, rtype)
            _RELA.pack_into(buf, at, offset, (info & ~0xFFFFFFFF) | rtype,
                            addend)
            count += 1
        if code is not None:
            buf[target.offset:target.offset + target.size] = code
    return bytes(buf), count


class _Extractor:
    def __init__(self, tudiff, obj, kimg, tu_id, out_path, target=None,
                 others=None, exposed=None, shared=None, added=None):
        self.d = tudiff
        self.obj = obj
        self.k = kimg
        # The object the code is part of: the kernel, or a module.  Its
        # own symbols are reached by position (a module's are not in the
        # reach of the linker of another module); what a module does not
        # define comes from the kernel by name.
        self.t = target or kimg
        self.objname = target.name if target is not None else KERNEL
        self.others = others    # for what the target takes from another
        self.exposed = exposed or {}    # exposed_statics()
        self.shared = shared or {}      # shared_globals()
        self.added = added or {}        # added_globals()
        self.tu = tu_id
        self.res = Extraction(tu_id, obj.srcfile, out_path)
        self.res.target = target
        self.w = elf.ElfWriter(obj.elf.e_machine)
        self.arm64 = obj.insns is a64
        self.pointer = a64.R_ABS64 if self.arm64 else elf.R_X86_64_64
        # arm64: writer symbol of the kernel -> its address in the image;
        # the literals with the pages of such symbols; the symbols that
        # another object of the patch defines, and those of variables with
        # copies (diff.COPIED_SETS), which are not where the file has them.
        self.address = {}
        self.elsewhere = set()
        self.copies = set()
        self.literals = {}
        self.litsec = self.litsym = None
        self.included_funcs = set(tudiff.changed) | set(tudiff.new_funcs) | \
            set(tudiff.parts)
        self.originals = set()  # changed functions found in the target
        self.new_objects = set(tudiff.new_objects)
        self.secmap = {}      # patched section index -> writer section
        self.secsym = {}      # patched section index -> writer STT_SECTION sym
        self.symmap = {}      # key -> writer symbol
        self.queue = []
        self.prefix = "__kpb_%d_" % tu_id
        self.names = set()    # what made_name() has given out
        self.tpsecs = {}      # name -> writer section of tracepoint records
        self.tpdone = {}      # (section, record) -> None, or why left out
        self.sysctls = {}     # patched section index -> new sysctl in it
        self.here = None      # the section whose relocations are read
        self.values = None    # the writer section of the values of data
        self.giving = False   # a pointer that the kernel takes back is read
        self.tables = set()   # sections of tables of which it does so

    # -- sections ------------------------------------------------------------

    @staticmethod
    def check_align(src):
        if src.addralign & (src.addralign - 1) or src.addralign > MAX_ALIGN:
            raise ExtractError("section %s has an alignment of %#x" %
                               (src.name, src.addralign))

    def include_section(self, idx, newname=None):
        if idx in self.secmap:
            return self.secmap[idx]
        src = self.obj.sec(idx)
        if src.type not in (elf.SHT_PROGBITS, elf.SHT_NOBITS):
            raise ExtractError("cannot include section %s (type %d)" %
                               (src.name, src.type))
        self.check_align(src)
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

    def made_name(self, prefix, name):
        """A name for a symbol of the patch object that C can write.  Two
        names may differ only in what C cannot (the static 'count' of
        go() is 'go.count', next to a go_count): the second gets a
        number."""
        base = made = prefix + _ident(name)
        n = 2
        while made in self.names:
            made = "%s__%d" % (base, n)
            n += 1
        self.names.add(made)
        return made

    def link_name(self, name):
        """The name by which the linker of the patch knows a global symbol
        that the patch adds to the target."""
        return shared_name(self.objname, name) \
            if self.objname in self.shared.get(name, ()) else name

    def define(self, sym, name, bind):
        key = ("def", sym.index)
        if key not in self.symmap and sym.type == elf.STT_OBJECT and \
                self.obj.sec(sym.shndx).name in COPIED_SETS:
            self.symmap[key] = self.define_variable(sym, name, bind)
        if key not in self.symmap:
            newname = None
            if sym.type == elf.STT_FUNC:
                newname = ".text." + name
            wsec = self.include_section(sym.shndx, newname)
            if bind != elf.STB_LOCAL and name == sym.name:
                name = self.link_name(name)
            self.symmap[key] = self.w.add_symbol(name, sym.value, sym.size,
                                                 bind, sym.type, wsec)
            if bind == elf.STB_GLOBAL:
                self.res.provides.add(name)
        return self.symmap[key]

    def define_variable(self, sym, name, bind):
        """A new variable of DPCPU_DEFINE() or VNET_DEFINE().  All of a
        file are in one section, the kernel's too, so the patch gets a set
        with the new ones only.  The kernel's module linker gives the set
        room in every CPU's area, or every network stack's, copies the
        first values there and relocates what refers to it."""
        sec = self.obj.sec(sym.shndx)
        if data.pointers(self.obj, sym):
            raise ExtractError(
                "the first value of '%s' holds a pointer; the kernel's "
                "module linker copies it before it is relocated" % name)
        first = data.contents(self.obj, sym)
        # What the variable asks for is not in the object: no more than
        # this, a type having a multiple of its alignment for a size.
        align = max(sec.addralign, 1)
        while (sym.value | sym.size) % align:
            align //= 2
        most = self.tpsecs[sec.name].align if sec.name in self.tpsecs \
            else 1
        out = self.set_section(sec, sec.name)
        out.align = max(most, align)
        at = -(-len(out.data) // align) * align
        out.data = out.data + bytes(at - len(out.data)) + first
        out.size = len(out.data)
        if bind != elf.STB_LOCAL and name == sym.name:
            name = self.link_name(name)
        wsym = self.w.add_symbol(name, at, sym.size, bind, sym.type, out)
        self.copies.add(wsym)
        if bind == elf.STB_GLOBAL:
            self.res.provides.add(name)
        self.res.variables.append(Variable(sym.name, sec.name, sym.size))
        room = COPY_ALIGN[sec.name]
        if align > room:
            self.res.warnings.append(
                "'%s' may want an alignment of %d; the kernel aligns such "
                "variables of a module to %d" % (sym.name, align, room))
        return wsym

    def undef(self, name, bind=elf.STB_GLOBAL):
        key = ("undef", name)
        if key not in self.symmap:
            self.symmap[key] = self.w.add_symbol(name, 0, 0, bind,
                                                 elf.STT_NOTYPE)
            if self.arm64:
                there = [s for s in self.k.matches(name) if not s.local]
                if len(there) == 1:
                    self.address[self.symmap[key]] = there[0].value
        return self.symmap[key]

    def main_name(self, sym):
        """The symbol of a function by which the patch knows it, for one of
        its other names (diff.ObjInfo.aliases): the function itself, or
        sym when it is not the same place in the target.  A weak name may
        be that of a function of another file there."""
        main = self.obj.aliases.get(sym.name)
        if main is None or not sym.defined or sym.type != elf.STT_FUNC or \
                main.name not in self.included_funcs:
            return sym
        there = {s.value for s in self.t.matches(sym.name)}
        if main.name in self.d.new_funcs and not there:
            return main
        # Not told: the name leads to the target's function, which leads
        # to the new code.
        return main if len(there) == 1 and there == {
            s.value for s in self.t.matches(main.name)} else sym

    def was_local(self, sym):
        """Whether a symbol is static in the original, and so in the
        target: the patch may have changed that."""
        return self.d.rebound.get(sym.name, sym.local)

    def exposed_static(self, name):
        """The symbol for what another source file kept static until the
        patch: it is that in the target, where the linker might take
        another one of the name.  None when there is no such thing."""
        for objname, image in ((self.objname, self.t), (KERNEL, self.k)):
            srcfile = self.exposed.get((objname, name))
            if srcfile is None:
                continue
            key = ("exposed", name)
            if key not in self.symmap:
                lname = self.made_name(self.prefix, name)
                self.symmap[key] = wsym = self.undef(lname)
                try:
                    pos, ksym = image.find(name, srcfile, want_local=True)
                except KernelError as e:
                    self.res.errors.append(
                        "reference to '%s', static in %s before the patch, "
                        "cannot be satisfied: %s" % (name, srcfile, e))
                    return wsym
                if self.arm64:
                    self.address[wsym] = ksym.value
                self.res.relocs.append(LocalReloc(lname, name, pos, srcfile,
                                                  objname))
            return self.symmap[key]
        return None

    def shared_global(self, name):
        """The symbol for what the patch adds to more than one of the
        kernel and its modules: the target's own, else the kernel's."""
        there = self.shared[name]
        objname = self.objname if self.objname in there else KERNEL
        if objname not in there and ("undef", name) not in self.symmap:
            self.res.errors.append(
                "'%s' is new in %s; which of them %s means cannot be told" %
                (name, " and in ".join(sorted(there)), self.objname))
        return self.undef(shared_name(objname, name) if objname in there
                          else name)

    def added_global(self, name, wsym):
        """wsym; noted, when another object of the patch adds what it
        stands for (added_globals())."""
        if name in self.added:
            self.elsewhere.add(wsym)
            if self.added[name]:
                self.copies.add(wsym)
        return wsym

    def resolve(self, sym):
        """Writer symbol standing for a named symbol of the patched object."""
        sym = self.main_name(sym)
        name = sym.name
        if not sym.defined:
            wsym = self.exposed_static(name)
            if wsym is not None:
                return wsym
            if name in self.shared:
                return self.added_global(name, self.shared_global(name))
            wsym = self.own_name(name)
            if wsym is not None:
                return wsym
            if self.t is not self.k and self.module_has_global(name):
                return self.module_global(name)
            if self.t is not self.k and self.others is not None and \
                    not self.k.matches(name):
                other = self.others.provider(self.t, name, self.k)
                if other is not None:
                    return self.module_global(name, other)
            bind = elf.STB_WEAK if sym.bind == elf.STB_WEAK else elf.STB_GLOBAL
            if (bind != elf.STB_WEAK and ("undef", name) not in self.symmap
                    and not self.k.matches(name)):
                self.res.missing.append(name)
                self.res.warnings.append(missing_external(name))
            return self.added_global(name, self.undef(name, bind))
        if sym.shndx >= elf.SHN_LORESERVE:
            raise ExtractError("symbol %s has special section index %#x" %
                               (name, sym.shndx))
        if sym.type == elf.STT_FUNC and name in self.included_funcs:
            return self.define_included_func(sym)
        if sym.type == elf.STT_OBJECT and name in self.d.ambiguous and \
                ("ambiguous", name) not in self.symmap:
            self.symmap[("ambiguous", name)] = None
            self.res.errors.append(
                "static '%s' cannot be told from the others of its name: "
                "clang numbers them in the order of the file, and the "
                "patch adds, moves or takes away one (%s); give the new "
                "one another name" % (
                    name, ", ".join(self.d.ambiguous)))
        if sym.type == elf.STT_OBJECT and name in self.d.numbered:
            self.warn_numbered(name)
        if sym.type == elf.STT_OBJECT and name in self.new_objects:
            return self.define(sym, name, sym.bind)
        if not self.was_local(sym):
            if self.t is not self.k:
                return self.module_global(name)
            self.require_kernel_global(name)
            return self.undef(name)
        return self.kernel_local(sym)

    def warn_numbered(self, name):
        group = self.d.numbered[name]
        key = ("numbered", group[0])
        if key in self.symmap or name in self.d.ambiguous:
            return
        self.symmap[key] = None
        self.res.warnings.append(
            "static '%s' is one of %d that the compiler tells apart by a "
            "number (%s); they are taken for the original's in that order, "
            "which is wrong if %s" % (
                name, len(group), ", ".join(group),
                "they are parts of a structure and the patch uses a field "
                "that the file did not use, and no longer uses another"
                if group[0].endswith(".0") else
                "the patch adds one and takes another away or changes "
                "their order, through a macro for example"))

    def define_included_func(self, sym):
        if sym.name in self.d.changed:
            if ("def", sym.index) in self.symmap:
                return self.symmap[("def", sym.index)]
            return self.define(sym, self.made_name("__kpb_new_%d_" % self.tu,
                                                   sym.name), elf.STB_GLOBAL)
        wsym = self.define(sym, sym.name, sym.bind)
        for name, main in sorted(self.obj.aliases.items()):
            # Other objects of the patch may use the other names.
            if main is sym and ("alias", name) not in self.symmap:
                other = next(s for s in self.obj.elf.symbols
                             if s.name == name and s.defined)
                made = name if other.local else self.link_name(name)
                self.symmap[("alias", name)] = self.w.add_symbol(
                    made, other.value, other.size, other.bind, other.type,
                    self.secmap[sym.shndx])
                if not other.local:
                    self.res.provides.add(made)
        return wsym

    def original_func(self, sym):
        """The function that a changed one stands in for."""
        if self.was_local(sym):
            return self.kernel_local(sym)
        if self.t is not self.k:
            return self.module_global(sym.name)
        return self.undef(sym.name)

    def require_kernel_global(self, name):
        try:
            self.k.find(name, want_local=False)
        except KernelError as e:
            self.res.errors.append(
                "reference to global '%s' cannot be satisfied: %s" % (name, e))

    def module_has_global(self, name):
        try:
            self.t.find(name, want_local=False)
        except KernelError:
            return False
        return True

    def own_name(self, name):
        """The symbol for a name that means the module whose code it is
        in, or an end of a linker set of that module or of the kernel.
        The linker of modules would take it for the patch's, where that
        has such a set, and else for the kernel's; and the ends of a set
        are weak symbols: with none of them the new code finds the set
        empty.  None for another name."""
        key = ("own", name)
        if key in self.symmap:
            return self.symmap[key]
        try:
            if name != THIS_FILE or self.t is self.k:
                there = self.t.set_end(name)
                if there is None:
                    return None
                pos, address = there[0], there[1].value
            elif self.k.matches(_HAS_FILES):
                # Where the kernel has that is not known, so an arm64
                # patch reads the whole address.
                pos = address = 0
            else:
                raise KernelError(
                    "it is THIS_MODULE and has to be %s, not the patch, and "
                    "this kernel has an older version of kernel/ of "
                    "kpatch-build, which does not know that" % self.objname)
        except KernelError as e:
            self.res.errors.append(
                "reference to '%s' cannot be satisfied: %s" % (name, e))
            self.symmap[key] = self.undef(name)
            return self.symmap[key]
        lname = self.made_name(self.prefix, name)
        self.symmap[key] = wsym = self.undef(lname)
        if self.arm64:
            self.address[wsym] = address
        self.res.relocs.append(LocalReloc(
            lname, name, pos, self.obj.srcfile, self.objname))
        return wsym

    def module_global(self, name, other=None):
        """A global symbol of the module the object is part of, or of the
        other module (kernel.OtherModules)."""
        image = other or self.t
        key = ("modglobal", name)
        if key in self.symmap:
            return self.symmap[key]
        lname = self.made_name(self.prefix, name)
        wsym = self.undef(lname)
        self.symmap[key] = wsym
        try:
            pos, msym = image.find(name, want_local=False)
        except KernelError as e:
            self.res.errors.append(
                "reference to global '%s' cannot be satisfied: %s" %
                (name, e))
            return wsym
        if self.arm64:
            self.address[wsym] = msym.value
        if other is not None and other not in self.res.others:
            self.res.others.append(other)
        self.res.relocs.append(LocalReloc(
            lname, name, pos, self.obj.srcfile,
            self.objname if other is None else other.name))
        return wsym

    def kernel_local(self, sym):
        key = ("local", sym.index)
        if key in self.symmap:
            return self.symmap[key]
        # Its name in the original, where clang numbered it otherwise
        # (diff.pair_numbered()), or a macro did (diff.pair_lines()).
        name = sym.name
        if sym.type == elf.STT_OBJECT:
            name = self.d.renamed.get(name, self.d.line_names.get(name, name))
        try:
            pos, ksym = self.t.find(name, self.obj.srcfile,
                                    want_local=True)
        except KernelError as e:
            return self.copy_missing_local(sym, str(e))
        lname = self.made_name(self.prefix, sym.name)
        wsym = self.undef(lname)
        self.symmap[key] = wsym
        if self.arm64:
            self.address[wsym] = ksym.value
        self.res.relocs.append(LocalReloc(lname, name, pos,
                                          self.obj.srcfile, self.objname))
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
        return self.undef(self.made_name(self.prefix, sym.name))

    # -- static data the kernel shall change ---------------------------------

    def carry_data(self):
        """The records of the static data that the patch changes, with
        the values before and after."""
        for carry, change in [(self.carry_change, c) for c in self.d.data] + \
                [(self.carry_table, t) for t in self.d.tables]:
            try:
                carry(change)
            except (KernelError, data.DataError) as e:
                self.res.errors.append(
                    "the static data '%s' cannot be changed: %s" % (
                        change.name, e))

    def there(self, name, new_name, size):
        """(position, symbol) of an object of the kernel or the module by
        its names in the original and in the patched object, and its size
        in the original."""
        pos, there = self.t.find(
            name, self.obj.srcfile,
            want_local=self.was_local(self.obj.objects[new_name]))
        if there.type != elf.STT_OBJECT or there.size != size:
            raise data.DataError(
                "in the %s %s has %d bytes, and %d in the original "
                "sources" % ("kernel" if self.t is self.k else "module",
                             name, there.size, size))
        return pos, there

    def carry_table(self, table):
        """The patch's table of methods, and the records that give it to
        the classes that have the old one."""
        psym = self.obj.objects[table.new_name]
        _pos, old = self.there(table.name, table.new_name, table.size)
        new = self.resolve(psym)
        self.tables.add(psym.shndx)
        for name, new_name in table.classes:
            pos, there = self.there(name, new_name,
                                    self.obj.objects[new_name].size)
            to = data.old_pointer(self.t, there, data.CLASS_METHODS)
            if to is None or isinstance(to[0], str) or \
                    to[0].value + to[1] != old.value:
                raise data.DataError("the class '%s' has another one" % name)
            names = []
            for what, wsym in (("old", self.old_symbol(old)), ("new", new)):
                names.append(self.made_name("__kpb_%s_%d_" % (
                    what, self.tu), "%s_%d" % (name, data.CLASS_METHODS)))
                sec, at = self.value(names[-1], data.POINTER)
                self.w.add_rela(sec, at, wsym, self.pointer, 0)
            self.res.data.append(data.Record(
                name, pos, self.objname, data.CLASS_METHODS, data.POINTER,
                names[0], names[1], table=table.name))
            self.carry_class_heirs(name, there, table)

    def carry_class_heirs(self, name, there, table):
        """The records of the classes that inherit methods from one with
        another table: they remember where they have found them."""
        home = None if self.t is self.k else self.t
        found = data.class_heirs(there, home, self.k, self.mentioning())
        for image, sym in found:
            pos, objname = self.elsewhere_in(image, sym)
            none = self.made_name("__kpb_none_%d_" % self.tu, sym.name)
            self.value(none, data.POINTER)
            self.res.data.append(data.Record(
                sym.name, pos, objname, data.CLASS_METHODS, data.POINTER,
                none, none, heir_of=name, table=table.name))
        if found:
            self.res.warnings.append(
                "other classes inherit the methods of '%s' (%s): one in a "
                "module that this build does not know is not told of the "
                "new table; unload such a module before the patch" % (
                    name, ", ".join(sorted({s.name for _i, s in found}))))

    def mentioning(self):
        return self.others.mentioning if self.others is not None else \
            lambda name, home: []

    def elsewhere_in(self, image, sym):
        """(position, object) of a symbol of the kernel (None) or of a
        module, which the patch then changes, too."""
        if image is not None and image is not self.t and \
                image not in self.res.others:
            self.res.others.append(image)
        return (image or self.k).matches(sym.name).index(sym), \
            KERNEL if image is None else image.name

    def carry_change(self, change):
        psym = self.obj.objects[change.new_name]
        pos, there = self.there(change.name, change.new_name,
                                len(change.old))
        new = data.contents(self.obj, psym)
        news = data.pointers(self.obj, psym)
        for p in change.places:
            old = data.image_bytes(self.t, there, p.off, p.size)
            names = []
            for what in ("old", "new"):
                names.append(self.made_name("__kpb_%s_%d_" % (
                    what, self.tu), "%s_%d" % (change.name, p.off)))
            sec, at = self.value(names[0], p.size)
            for off in range(p.off, p.off + p.size, data.POINTER):
                if off not in change.pointers:
                    n = min(data.POINTER, p.off + p.size - off)
                    mine = old[off - p.off:off - p.off + n]
                    if mine != change.old[off:off + n]:
                        raise data.DataError(
                            "at %d it has not what the original sources "
                            "put there" % off)
                    self.fill(sec, at + off - p.off, mine)
                    continue
                to = data.old_pointer(self.t, there, off)
                if to is None:
                    raise data.DataError("no pointer at %d, where the "
                                         "original sources have one" % off)
                self.w.add_rela(sec, at + off - p.off,
                                self.old_symbol(to[0]), self.pointer, to[1])
            sec, at = self.value(names[1], p.size)
            self.fill(sec, at, new[p.off:p.off + p.size])
            for off, r in sorted(news.items()):
                if p.off <= off < p.off + p.size:
                    self.fill(sec, at + off - p.off, bytes(data.POINTER))
                    self.giving = True
                    wsym, addend = self.target_of(r, True)
                    self.giving = False
                    self.w.add_rela(sec, at + off - p.off, wsym,
                                    self.pointer, addend)
            self.res.data.append(data.Record(
                change.name, pos, self.objname, p.off, p.size, names[0],
                names[1], change.vop, bypass=change.vop and
                data.POINTER in change.pointers))
        if change.vop:
            self.carry_heirs(change, there)

    def carry_heirs(self, change, there):
        """The records of the tables that take one of the operations
        from the changed one."""
        home = None if self.t is self.k else self.t
        for image, sym, offs in data.heirs(
                there, home, self.k, self.mentioning(),
                [p.off for p in change.places]):
            pos, objname = self.elsewhere_in(image, sym)
            for off in offs:
                name = self.made_name("__kpb_none_%d_" % self.tu,
                                      "%s_%d" % (sym.name, off))
                self.value(name, data.POINTER)
                self.res.data.append(data.Record(
                    sym.name, pos, objname, off, data.POINTER, name, name,
                    True, change.name))

    def value(self, name, size):
        """(section, offset) of size zero bytes with a global name, for
        the records."""
        if self.values is None:
            self.values = self.w.add_section(
                VALUES_SECTION, elf.SHT_PROGBITS,
                elf.SHF_ALLOC | elf.SHF_WRITE, b"", data.POINTER)
        sec = self.values
        at = len(sec.data)
        sec.data = bytes(sec.data) + bytes(-(-size // data.POINTER) *
                                           data.POINTER)
        sec.size = len(sec.data)
        self.w.add_symbol(name, at, size, elf.STB_GLOBAL, elf.STT_OBJECT, sec)
        return sec, at

    @staticmethod
    def fill(sec, at, what):
        sec.data = sec.data[:at] + what + sec.data[at + len(what):]

    def old_symbol(self, to):
        """Writer symbol for what a pointer in the kernel or the module
        leads to (data.old_pointer())."""
        if isinstance(to, str):
            own = self.own_name(to)
            if own:
                return own
            if self.k.matches(to):
                return self.undef(to)
            other = self.others and self.others.provider(self.t, to, self.k)
            if not other:
                raise data.DataError("it leads to '%s', which is not in the "
                                     "kernel" % to)
            return self.module_global(to, other)
        there = self.t.matches(to.name)
        if self.t is self.k and len(there) == 1 and not to.local:
            return self.undef(to.name)
        key = ("image", to.index)
        if key not in self.symmap:
            lname = self.made_name(self.prefix, to.name)
            self.symmap[key] = self.undef(lname)
            self.res.relocs.append(LocalReloc(
                lname, to.name, there.index(to), self.obj.srcfile,
                self.objname))
        return self.symmap[key]

    # -- relocations ---------------------------------------------------------

    def func_at(self, sym, start, address):
        """Writer symbol for a named symbol that a reference leads to.
        start: it points to the first byte; address: it is not a branch
        (takes_address())."""
        sym = self.main_name(sym)
        if not (address and start and sym.type == elf.STT_FUNC):
            return self.resolve(sym)
        if sym.name in self.originals and sym.defined:
            return self.original_func(sym)
        wsym = self.resolve(sym)
        if ("def", sym.index) in self.symmap and \
                self.here not in self.sysctls and \
                self.here not in self.tables and not self.giving and \
                sym.name not in self.d.changed + self.res.addressed:
            self.res.addressed.append(sym.name)
        return wsym

    def target_of(self, rela, address=False):
        """(writer symbol, addend) of a relocation; address: the field is
        the address of its target (takes_address())."""
        sym = self.obj.elf.symbols[rela.sym]
        if sym.type != elf.STT_SECTION:
            bias = rela.bias
            if bias is None:
                bias = POSSIBLE_BIASES[0]   # lea has no immediate
            return (self.func_at(sym, rela.addend + bias == 0, address),
                    rela.addend)
        tsec = self.obj.sec(sym.shndx)
        off, owner = self.obj.section_target(rela)
        if owner is not None:
            return (self.func_at(owner, off == owner.value, address),
                    rela.addend - owner.value)
        # What has a name is the kernel's, and what has none is copied: of
        # which of the two this is a part cannot be told.
        if self.obj.owner.get(tsec.index) and (
                tsec.flags & elf.SHF_WRITE or not 0 <= off <= tsec.size):
            raise ExtractError("reference to %s%+#x, which is in none of the "
                               "objects of that section" % (tsec.name, off))
        return self.section_symbol(tsec.index), rela.addend

    def literal(self, wsym, addend):
        """(section symbol, offset) of a pointer to wsym + addend."""
        if self.litsec is None:
            self.litsec = self.w.add_section(
                ".rodata.kpb_literals", elf.SHT_PROGBITS, elf.SHF_ALLOC,
                b"", 8)
            self.litsym = self.w.add_symbol("", 0, 0, elf.STB_LOCAL,
                                            elf.STT_SECTION, self.litsec)
        key = (wsym, addend)
        if key not in self.literals:
            at = self.literals[key] = len(self.litsec.data)
            self.litsec.data += bytes(8)
            self.litsec.size = len(self.litsec.data)
            self.w.add_rela(self.litsec, at, wsym, a64.R_ABS64, addend)
        return self.litsym, self.literals[key]

    def process_arm64(self, idx):
        """process() for AArch64.  What the patch has itself, and every
        branch, is for the linker as it is (it makes a branch to a
        symbol of the kernel go through its table of pointers).  A
        reference to the kernel's data is rewritten: a64.py says how.  So
        is one to a new variable of which every CPU or network stack has a
        copy: the kernel corrects a pointer to it, but no instructions.
        Where it will be is not known, so the pointer leads to the
        variable and not to the page it is on."""
        wsec = self.secmap[idx]
        name = self.obj.sec(idx).name
        code = bool(wsec.flags & elf.SHF_EXECINSTR)
        data = bytearray(wsec.data)
        for r in self.obj.elf.relas_for(idx):
            rtype, offset = r.type, r.offset
            if offset + (8 if rtype in a64.WIDE_RELOCS else 4) > len(data):
                raise ExtractError("%s: relocation at %#x outside the "
                                   "section" % (name, offset))
            if rtype not in a64.SUPPORTED_RELOCS or not code and \
                    rtype not in a64.WIDE_RELOCS | a64.DISTANCE_RELOCS:
                raise ExtractError("%s: unsupported relocation type %d" %
                                   (name, rtype))
            wsym, addend = self.target_of(
                r, rtype not in a64.BRANCH_RELOCS | a64.DISTANCE_RELOCS)
            page = rtype in a64.PAGE_RELOCS
            if not (page or rtype in a64.LO12_RELOCS) or \
                    wsym not in self.copies and (
                        wsym.shndx != elf.SHN_UNDEF or
                        wsym in self.elsewhere):
                self.w.add_rela(wsec, offset, wsym, rtype, addend)
                continue
            if wsym not in self.address and wsym not in self.copies:
                raise ExtractError(
                    "%s: reference at %#x to '%s', which is not one symbol "
                    "of the kernel: a patch for arm64 cannot reach the "
                    "data of another module" % (name, offset, wsym.name))
            addr = addend
            if wsym not in self.copies:
                addr += self.address[wsym]
            try:
                insn = a64.word(data, offset)
                insn = a64.page_to_literal(insn) if page else \
                    a64.put_lo12(insn, rtype, addr)
            except a64.DecodeError as e:
                raise ExtractError("%s: %s" % (name, e))
            data[offset:offset + 4] = insn.to_bytes(4, "little")
            if page:
                lsym, at = self.literal(wsym, addend - addr % a64.PAGE)
                self.w.add_rela(wsec, offset, lsym, a64.R_LD_PREL_LO19, at)
        wsec.data = bytes(data)

    def process(self, idx):
        self.here = idx
        if self.arm64:
            self.process_arm64(idx)
            return
        wsec = self.secmap[idx]
        name = self.obj.sec(idx).name
        code = bool(wsec.flags & elf.SHF_EXECINSTR)
        data = None
        for r in self.obj.elf.relas_for(idx):
            rtype, offset = r.type, r.offset
            if offset + 4 > len(wsec.data):
                raise ExtractError("%s: relocation at %#x outside the "
                                   "section" % (name, offset))
            if rtype in elf.RELAXABLE_GOT_RELOCS:
                if data is None:
                    data = bytearray(wsec.data)
                try:
                    rtype, offset = relax_gotpcrel(data, offset, rtype)
                except ExtractError as e:
                    raise ExtractError("%s: %s" % (name, e))
                self.res.relaxed += 1
            elif rtype not in elf.SUPPORTED_RELOCS:
                raise ExtractError("%s: unsupported relocation type %d" %
                                   (name, rtype))
            wsym, addend = self.target_of(r, takes_address(
                wsec.data if data is None else data, offset, rtype, code))
            self.w.add_rela(wsec, offset, wsym, rtype, addend)
        if data is not None:
            wsec.data = bytes(data)

    # -- DTrace SDT probe sites ----------------------------------------------

    def site_owner(self, rela):
        """The function of the patch that a field of a tracepoint record
        points into, as (symbol of the object, offset), or None."""
        sym = self.obj.elf.symbols[rela.sym]
        off = rela.addend
        if sym.type == elf.STT_SECTION:
            try:
                _, sym = self.obj.section_target(rela)
            except DiffError:
                return None
            if sym is None:
                return None
            off -= sym.value
        if sym.type != elf.STT_FUNC or \
                self.obj.funcs.get(sym.name) is not sym or \
                ("def", sym.index) not in self.symmap or \
                not 0 <= off < max(sym.size, 1):
            return None
        return sym, off

    def probe_of(self, rela):
        """(name, None) of the probe a record names when the patch can
        reach it, else (name, why not).  A probe is a global variable, of
        the kernel, whose linker binds the record to it by its name when
        the patch is loaded, or of the module the patch changes, where it
        is found by position like any other variable of the module.  The
        kernel side has sdt's word for one of those only through a site
        in the module's own code."""
        sym = self.obj.elf.symbols[rela.sym]
        if sym.type == elf.STT_SECTION:
            try:
                _, sym = self.obj.section_target(rela)
            except DiffError:
                sym = None
        if sym is None or not sym.name:
            return "?", "its probe has no name"
        name = sym.name
        if sym.local:
            return name, "the probe '%s' is static" % name
        if self.own_probe(name):
            if not self.t.has_probe_site(name):
                return name, ("the module that defines the probe '%s' has "
                              "no site of it" % name)
            return name, None
        try:
            self.k.find(name, want_local=False)
        except KernelError:
            return name, "the probe '%s' is not a symbol of the kernel" % name
        return name, None

    def own_probe(self, name):
        """Whether the module the patch changes defines the probe."""
        return self.t is not self.k and self.module_has_global(name)

    def set_section(self, sec, name):
        """The section of the patch for a linker set, for entries of sec:
        the records of the sites (sdt's set, or the one of kernel/,
        LIVEPATCH_SITES_SET), new sysctls, or new variables."""
        if name not in self.tpsecs:
            self.check_align(sec)
            self.tpsecs[name] = self.w.add_section(
                name, elf.SHT_PROGBITS, sec.flags, b"", sec.addralign,
                sec.entsize)
            if self.arm64:
                # The kernel finds a set of a linked module by two symbols,
                # which the linker makes only when an object asks for them
                # (__WEAK() of sys/linker_set.h).
                for end in SET_ENDS:
                    self.w.add_symbol(end + name, 0, 0, elf.STB_WEAK,
                                      elf.STT_NOTYPE)
        return self.tpsecs[name]

    def carry_sites(self):
        """Copy the tracepoint records of the functions the patch
        defines: sdt reads the set of every file that is loaded, the
        patch module's too, and then its probes fire in the new code.
        The probes of a module come and go with it, and sdt lets no
        module go while a site of its probes is left elsewhere: kernel/
        looks after those, in a set that sdt does not read.
        True when a record was added (which may ask for more code)."""
        size = SDT_TRACEPOINT_SIZE
        added = False
        for sec in self.obj.elf.sections:
            if sec.name != SDT_TRACEPOINT_SET or \
                    sec.type != elf.SHT_PROGBITS:
                continue
            relas = {}
            for r in self.obj.elf.relas_for(sec.index):
                relas.setdefault(r.offset // size, []).append(r)
            data = bytes(sec.data)
            for k in range(len(data) // size):
                if (sec.index, k) in self.tpdone:
                    continue
                recs = {r.offset % size: r for r in relas.get(k, ())}
                place = recs.get(SDT_TRACEPOINT_PLACE)
                owner = self.site_owner(place) if place is not None else None
                if owner is None:
                    continue    # not in the code of the patch (so far)
                why = None
                target = recs.get(2 * SDT_TRACEPOINT_PLACE)
                if sorted(recs) != [0, SDT_TRACEPOINT_PLACE,
                                    2 * SDT_TRACEPOINT_PLACE] or \
                        len(relas[k]) != 3 or \
                        any(r.type != self.pointer for r in relas[k]):
                    why = "its record is not as sys/sdt.h writes it"
                else:
                    other = self.site_owner(target)
                    if other is None or other[0] is not owner[0]:
                        why = "its code is not in the function"
                    else:
                        probe, why = self.probe_of(recs[0])
                self.tpdone[(sec.index, k)] = (owner[0].name, why)
                if why is not None:
                    continue
                if self.own_probe(probe):
                    out = self.set_section(sec, LIVEPATCH_SITES_SET)
                    psym = self.module_global(probe)
                else:
                    out = self.set_section(sec, SDT_TRACEPOINT_SET)
                    psym = self.undef(probe)
                at = len(out.data)
                out.data += data[k * size:(k + 1) * size]
                out.size = len(out.data)
                self.w.add_rela(out, at, psym, self.pointer,
                                recs[0].addend)
                for r in (place, target):
                    wsym, addend = self.target_of(r)
                    self.w.add_rela(out, at + r.offset % size, wsym,
                                    r.type, addend)
                self.res.probe_sites += 1
                added = True
        return added

    def report_sites(self):
        left = {}
        for name, why in self.tpdone.values():
            if why is not None:
                left.setdefault((name, why), []).append(1)
        for (name, why), n in sorted(left.items()):
            self.res.warnings.append(
                "%d DTrace SDT probe site(s) in '%s' left out of the patch "
                "(%s): no probe fires there in the patched code" %
                (len(n), name, why))

    # -- new sysctls ---------------------------------------------------------

    def carry_sysctls(self):
        """Put the sysctls that the source adds into a set of the patch:
        the kernel registers them when it loads the patch, and takes them
        away when it unloads it, so func_at() has nothing to warn of for
        their handlers."""
        for name in self.d.new_sysctls:
            sec = self.obj.elf.section(SYSCTL_SET)
            sym = self.obj.objects[name]
            self.sysctls[sym.shndx] = name
            out = self.set_section(sec, SYSCTL_SET)
            at = len(out.data)
            out.data += bytes(8)
            out.size = len(out.data)
            self.w.add_rela(out, at, self.resolve(sym), self.pointer, 0)

    def check_sysctls(self):
        """A sysctl of the patch can be read as long as the patch is
        loaded, which may be before the module that the patch is for, or
        after it: nothing that it leads to may be in that module."""
        away = {r.local_name: (r.real_name, r.obj) for r in self.res.relocs
                if r.obj != KERNEL}
        if not away:
            return
        for idx, name in sorted(self.sysctls.items(), key=lambda x: x[1]):
            seen, todo = set(), [(self.secmap[idx], None)]
            while todo:
                sec, only = todo.pop()
                if (sec.index, only) in seen:
                    continue
                seen.add((sec.index, only))
                for offset, wsym, _type, addend in sec.relas:
                    if only is not None and offset != only:
                        continue
                    if wsym.name in away:
                        self.res.errors.append(
                            "the new sysctl '%s' needs '%s' of %s, which "
                            "can be absent while the patch is loaded; not "
                            "supported" % ((name,) + away[wsym.name]))
                        todo = []
                        break
                    if 0 < wsym.shndx < elf.SHN_LORESERVE:
                        # Of the pointers of an arm64 patch only the one.
                        todo.append((self.w.sec(wsym.shndx),
                                     addend if wsym is self.litsym
                                     else None))

    # -- driver --------------------------------------------------------------

    def run(self):
        """Fill in and return the Extraction.  Something the patch object
        cannot hold is one of its errors, like the other findings, and no
        object is written."""
        try:
            self.collect()
        except ExtractError as e:
            self.res.errors.append("cannot build the patch object: %s" % e)
            return self.res
        self.w.add_section(".note.GNU-stack", elf.SHT_PROGBITS, 0)
        if self.arm64:
            # What says that the code has landing pads: the linker of a
            # module takes no object without it (-z bti-report=error).
            note = self.obj.elf.section(".note.gnu.property")
            if note is not None:
                self.w.add_section(note.name, note.type, note.flags,
                                   bytes(note.data), note.addralign,
                                   note.entsize)
        self.w.write(self.res.out_path)
        return self.res

    def collect(self):
        fsyms = self.obj.funcs
        for name in self.d.changed:
            sym = fsyms[name]
            try:
                pos, ksym = self.t.find(name, self.obj.srcfile,
                                        want_local=self.was_local(sym))
            except KernelError as e:
                self.res.errors.append(
                    "changed function '%s' not found in the %s: %s "
                    "(different compiler or flags? inlined everywhere?)"
                    % (name, "kernel" if self.t is self.k else "module",
                       e))
                continue
            for p in self.t.check_patchable(ksym):
                self.res.errors.append("'%s' cannot be patched: %s" %
                                       (name, p))
            self.originals.add(name)
            wsym = self.define_included_func(sym)
            func = PatchedFunc(name, wsym.name, pos, self.obj.srcfile,
                               self.was_local(sym), self.objname)
            func.per_thread_problem = self.t.per_thread_problem(ksym)
            if self.t.endless(ksym):
                self.res.warnings.append(
                    "'%s' never returns: while a thread stays in it, as a "
                    "kernel thread does in its main loop, the patch can be "
                    "neither enabled nor disabled (--per-thread: the switch "
                    "does not end)" % name)
            self.res.funcs.append(func)
        for name in self.d.new_funcs + sorted(self.d.parts):
            self.define_included_func(fsyms[name])
        for name in self.d.wanted:
            self.resolve(self.obj.objects[name])
        self.carry_sysctls()
        self.carry_data()
        while True:
            while self.queue:
                self.process(self.queue.pop(0))
            if not self.carry_sites():
                break
        self.report_sites()
        self.check_sysctls()
        for name in self.res.addressed:
            self.res.warnings.append(
                "the address of '%s' is taken, and only the patch has that "
                "function: if the kernel keeps the address (a callout, a "
                "handler), disabling the patch does not take it back, and "
                "the patch must not be unloaded before it is dropped" % name)


def exposed_statics(diffs):
    """{(kernel or module, name): source file} of the functions and data
    that a patch no longer keeps static, for the other files of the patch
    that use them now.  diffs: [(kernel.ModuleImage or None, TUDiff)]."""
    return {(KERNEL if target is None else target.name, name): d.srcfile
            for target, d in diffs
            for name, was_static in d.rebound.items() if was_static}


def shared_name(objname, name):
    return "__kpb_%s_%s" % (_ident(objname), name)


def new_globals(d, obj):
    """The symbols of the global functions and data that a patch adds to
    an object (diff.TUDiff, diff.ObjInfo of the patched one)."""
    new = set(d.new_funcs)
    syms = [obj.funcs[n] for n in new] + \
        [obj.objects[n] for n in d.new_objects] + \
        [s for s in obj.elf.symbols
         if s.defined and s.name in obj.aliases and
         obj.aliases[s.name].name in new]
    return [s for s in syms if not s.local]


def added_globals(units):
    """{name: every CPU or network stack has a copy of it} of what the
    patch adds, for the objects that use what another one defines.  units:
    as for shared_globals()."""
    return {sym.name: sym.type == elf.STT_OBJECT and
            obj.sec(sym.shndx).name in COPIED_SETS
            for _target, d, obj in units for sym in new_globals(d, obj)}


def shared_globals(units):
    """{name: {kernel or module}} of the global functions and data that a
    patch adds to more than one of them, through a file that is compiled
    for each: the patch is linked into one module, where every one needs
    a name of its own (shared_name()).  units: [(kernel.ModuleImage or
    None, TUDiff, ObjInfo of the patched object)]."""
    there = {}
    for target, d, obj in units:
        for sym in new_globals(d, obj):
            there.setdefault(sym.name, set()).add(
                KERNEL if target is None else target.name)
    return {name: objs for name, objs in there.items() if len(objs) > 1}


def wanted_data(units):
    """Per unit the names of the global data that the patch adds to it and
    that another object of the patch uses: its own functions need not, so
    nothing else would lead there.  units: as for shared_globals()."""
    used = {s.name for _target, _d, obj in units
            for s in obj.elf.symbols if not s.defined and s.name}
    return [[n for n in d.new_objects
             if n in used and not obj.objects[n].local]
            for _target, d, obj in units]


def extract(tudiff, patched_obj, kimg, tu_id, out_path, target=None,
            others=None, exposed=None, shared=None, added=None):
    """Write the patch object for one TU; return an Extraction.  target:
    the kernel.ModuleImage of the module the object is part of; others:
    the kernel.OtherModules that this one may depend on; exposed, shared
    and added: the exposed_statics(), shared_globals() and
    added_globals() of the whole patch."""
    return _Extractor(tudiff, patched_obj, kimg, tu_id, out_path,
                      target, others, exposed, shared, added).run()
