"""Static data that a patch changes.

A live patch replaces functions; the data of the kernel stays where it is
and keeps its values.  Two kinds of change can be made all the same:

- A constant that nothing but functions of the patch reads.  The patch
  brings the new one, as it brings what is new altogether: own_constant().
- The first value of data that stays as large as it is, when the user
  names the object (build --change-data).  The patch then holds what the
  build put into the places that differ and what the new source puts
  there (struct livepatch_md_data of kernel/), and the kernel writes the
  one or the other as the set is enabled and disabled: changed_places(),
  Writer.

A table of vnode operations (struct vop_vector) is not left as the build
made it: when it is registered, an operation that it leaves out becomes
that of the table it names as its default.  The kernel side knows that
(LIVEPATCH_DATA_VOP), but not which tables have taken an operation from
one that the patch changes: heirs() looks for them in the kernel and in
its modules.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import struct

from . import a64, elf

POINTER = 8
_U64 = struct.Struct("<Q")
_U64X2 = struct.Struct("<2Q")

# The first fields of struct vop_vector: vop_default, vop_bypass.  What a
# patch may change begins behind them.
VOP_FIRST = 2 * POINTER
# What VFS_VOP_VECTOR_REGISTER() makes of the name of a table.
VOP_INIT = "vfs_vector_%s_f_sys_init"


class DataError(Exception):
    pass


class Place:
    """Bytes of an object that differ between the two builds."""

    def __init__(self, off, size):
        self.off = off
        self.size = size

    def __repr__(self):
        return "Place(%d, %d)" % (self.off, self.size)


class Change:
    """What a patch changes in one object: name, that of the original;
    new_name, that of the patched object; old: the bytes of the original,
    and pointers, the offsets of those in it; vop: a table of vnode
    operations."""

    def __init__(self, name, new_name, places, old, pointers, vop=False):
        self.name = name
        self.new_name = new_name
        self.places = places
        self.old = old
        self.pointers = pointers
        self.vop = vop

    def as_dict(self):
        return {"name": self.name, "vnode_operations": self.vop,
                "places": [[p.off, p.size] for p in self.places]}


class Record:
    """One struct livepatch_md_data of the patch."""

    def __init__(self, name, sympos, obj, off, size, old_sym, new_sym,
                 vop=False, heir_of=None, bypass=False):
        self.name = name
        self.sympos = sympos
        self.obj = obj
        self.off = off
        self.size = size
        self.old_sym = old_sym      # global symbols of the patch object
        self.new_sym = new_sym
        self.vop = vop
        self.heir_of = heir_of      # the table it takes the operation from
        self.bypass = bypass        # it has a vop_bypass of its own


def contents(obj, sym):
    """The bytes of an object as the build has them."""
    sec = obj.sec(sym.shndx)
    if sec.type == elf.SHT_NOBITS:
        return bytes(sym.size)
    return bytes(sec.data[sym.value:sym.value + sym.size])


def pointer_type(obj):
    return a64.R_ABS64 if obj.insns is a64 else elf.R_X86_64_64


def pointers(obj, sym):
    """{offset in the object: relocation} of its pointers."""
    out = {}
    for r in obj.relas_in(sym.shndx, sym.value, sym.value + sym.size):
        if r.type != pointer_type(obj):
            raise DataError("it holds a value the linker computes in "
                            "another way than a pointer (relocation type "
                            "%d at %d)" % (r.type, r.offset - sym.value))
        out[r.offset - sym.value] = r
    return out


def changed_places(orig, osym, patched, psym, same_target, vop):
    """The Places in which the object differs, each as wide as what the
    object is made of can be (a pointer, or less when its alignment says
    so).  same_target(old relocation, new one): do they lead to one
    place?"""
    if osym.size != psym.size:
        raise DataError("its size changes from %d to %d" % (osym.size,
                                                            psym.size))
    old, new = contents(orig, osym), contents(patched, psym)
    olds, news = pointers(orig, osym), pointers(patched, psym)
    unit = min(POINTER, *(max(o.sec(s.shndx).addralign, 1)
                          for o, s in ((orig, osym), (patched, psym))))
    if unit < POINTER and (olds or news):
        raise DataError("it holds pointers that are not aligned")
    if any(off % POINTER for off in list(olds) + list(news)):
        raise DataError("it holds pointers that are not aligned")
    # From where the kernel can count: the object itself is aligned.
    if osym.value % unit or psym.value % unit:
        raise DataError("it is not aligned as its section is")
    places = []
    for off in range(0, len(old), unit):
        end = min(off + unit, len(old))
        a, b = olds.get(off), news.get(off)
        if (a is None) == (b is None) and old[off:end] == new[off:end] and \
                (a is None or same_target(a, b)):
            continue
        if places and not vop and places[-1].off + places[-1].size == off:
            places[-1].size += end - off
        else:
            places.append(Place(off, end - off))
    if vop:
        for p in places:
            if p.off < VOP_FIRST or p.size != POINTER or \
                    p.off not in olds and any(old[p.off:p.off + p.size]) or \
                    p.off not in news and any(new[p.off:p.off + p.size]):
                raise DataError("it is a table of vnode operations, and the "
                                "patch changes more of it than operations")
    return places


def is_vop_vector(obj, name):
    return VOP_INIT % name in obj.objects


def references(obj):
    """{name of an object: [the function, or None for data, with a
    reference to it]}."""
    out = {}
    for idx, relas in obj.elf.relas.items():
        sec = obj.sec(idx)
        if not sec.flags & elf.SHF_ALLOC:
            continue
        for r in relas:
            to = obj.elf.symbols[r.sym]
            if to.type == elf.STT_SECTION:
                _off, to = obj.section_target(r)
            if to is None or to.type != elf.STT_OBJECT:
                continue
            by = None
            if sec.flags & elf.SHF_EXECINSTR:
                by = next((s.name for s in obj.owner.get(idx, ())
                           if s.type == elf.STT_FUNC), None)
            out.setdefault(to.name, []).append(by)
    return out


def own_constant(obj, sym, refs):
    """The functions that read a static constant of the patched object,
    when the patch can bring it along: read-only, known to this file
    alone, reached from functions and from no other data, and without the
    address of code in it (a table of functions is one that the kernel is
    given and keeps).  None otherwise.  refs: references()."""
    sec = obj.sec(sym.shndx)
    if not sym.local or sec.type != elf.SHT_PROGBITS or \
            sec.flags & elf.SHF_WRITE and \
            not sec.name.startswith(".data.rel.ro"):
        return None
    for r in obj.relas_in(sym.shndx, sym.value, sym.value + sym.size):
        to = obj.elf.symbols[r.sym]
        if not to.defined or to.shndx >= elf.SHN_LORESERVE or \
                obj.sec(to.shndx).flags & (elf.SHF_WRITE | elf.SHF_EXECINSTR):
            return None
    users = refs.get(sym.name, [])
    if not users or None in users:
        return None
    return sorted(set(users))


# -- the old values ----------------------------------------------------------

def image_bytes(image, sym, off, size):
    """What the file of the kernel or of a module has at an offset of an
    object, before its relocations."""
    sec = image.elf.sec(sym.shndx)
    if sec.type == elf.SHT_NOBITS:
        return bytes(size)
    at = sym.value + off - (sec.addr if image.elf.e_type != elf.ET_REL
                            else 0)
    return bytes(sec.data[at:at + size])


def image_relas(image, sym):
    """{offset in the object: relocation} of an object of a module."""
    base = sym.value
    return {r.offset - base: r for r in image.relas_near(sym)
            if base <= r.offset < base + sym.size}


def old_pointer(image, sym, off):
    """Where the pointer at an offset of an object of the kernel or of a
    module leads: (symbol, distance from it) with a symbol that the image
    defines, sym itself for one, or (name, addend) with a name that it
    takes from elsewhere; None for a null pointer."""
    if image.elf.e_type == elf.ET_EXEC:
        # The kernel is linked to its addresses.
        v, = _U64.unpack(image_bytes(image, sym, off, POINTER))
        return None if v == 0 else (sym, v - sym.value)
    r = image_relas(image, sym).get(off)
    if r is None:
        if any(image_bytes(image, sym, off, POINTER)):
            raise DataError("no relocation for the pointer at %d" % off)
        return None
    if image.elf.e_type != elf.ET_REL:
        if r.type == a64.R_RELATIVE:
            return sym, r.addend - sym.value
        to = image.elf.dynsymbols[r.sym]
        if to.defined:
            return sym, to.value + r.addend - sym.value
        return to.name, r.addend
    to = image.elf.symbols[r.sym]
    if not to.defined:
        return to.name, r.addend
    # The loader puts each section where it likes: only what lies in the
    # same one is at a known distance.
    at = to.value + r.addend
    for s in image.elf.symbols:
        if s.name and s.shndx == to.shndx and s.type in (
                elf.STT_FUNC, elf.STT_OBJECT) and \
                s.value <= at < s.value + max(s.size, 1):
            return s, at - s.value
    raise DataError("the pointer at %d leads to something without a name "
                    "in %s" % (off, image.name))


# -- tables that take operations from another ---------------------------------

def _own_word(image, sym, relas, off):
    """Whether a table has a value of its own at an offset."""
    return off in relas or any(image_bytes(image, sym, off, POINTER))


def heirs(sym, home, kimg, modules, offs):
    """[(ModuleImage or None, symbol, [offsets])] of the tables of vnode
    operations that take an operation at one of the offsets from the
    table sym of home (None: the kernel), directly or through another
    table; each after the one it takes it from.  modules: a function
    that gives the ModuleImages of the other modules with a name in
    them."""
    out = []
    todo = [(home, sym, list(offs))]
    seen = {(home, sym.index)}
    while todo:
        where, table, want = todo.pop(0)
        # The kernel takes nothing from a module, and a module finds what
        # the kernel has there first.
        images = [where]
        if where is None or not kimg.matches(table.name):
            images += modules(table.name, where)
        for image in images:
            img = image or kimg
            for s in img.elf.symbols:
                if s.type != elf.STT_OBJECT or s.size != table.size or \
                        not s.defined or s.shndx >= elf.SHN_LORESERVE or \
                        (image, s.index) in seen:
                    continue
                relas = image_relas(img, s) if image is not None else {}
                if not _takes_from(img, s, relas, where, image, table):
                    continue
                if _own_word(img, s, relas, POINTER):
                    continue    # a vop_bypass of its own
                own = [o for o in want if not _own_word(img, s, relas, o)]
                if own:
                    seen.add((image, s.index))
                    out.append((image, s, own))
                    todo.append((image, s, own))
    return out


def _takes_from(img, s, relas, where, image, table):
    """Whether the first pointer of s leads to the table."""
    if image is None:
        return _U64.unpack(image_bytes(img, s, 0, POINTER))[0] == table.value
    r = relas.get(0)
    if r is None:
        return False
    if img.elf.e_type != elf.ET_REL:
        if r.type == a64.R_RELATIVE:
            return where is image and r.addend == table.value
        to = img.elf.dynsymbols[r.sym]
    else:
        to = img.elf.symbols[r.sym]
    if to.defined:
        return where is image and to.shndx == table.shndx and \
            to.value + r.addend == table.value
    return where is not image and to.name == table.name and r.addend == 0
