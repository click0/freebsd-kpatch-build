"""Static data that a patch changes.

A live patch replaces functions; the data of the kernel stays where it is
and keeps its values.  Two kinds of change can be made all the same:

- A constant that nothing but functions of the patch reads.  The patch
  brings the new one, as it brings what is new altogether: own_constant().
- The first value of data that gets no larger than it is, when the user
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

A table of the methods of a driver (kobj(9)) is not written to when it
gets a method, loses one or has them in another order: the patch brings
the new one, and the kernel gives it to the classes that have the old one
(LIVEPATCH_DATA_KOBJ): other_methods(), Table, class_heirs().

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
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

# struct kobj_method: desc, func.
METHOD = 2 * POINTER
# Of struct kobj_class, or what begins with KOBJ_CLASS_FIELDS: where
# methods and baseclasses are, and how large it is at least.
CLASS_METHODS = 8
CLASS_BASES = 24
CLASS_SIZE = 48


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


class Table:
    """A table of the methods of drivers of which the patch brings a new
    one: name, that of the original; new_name, that of the patched object;
    size: the original's; classes: [(name, name in the patched object)] of
    those that have it."""

    def __init__(self, name, new_name, size, classes):
        self.name = name
        self.new_name = new_name
        self.size = size
        self.classes = classes

    def as_dict(self):
        return {"name": self.name, "classes": [c for c, _new in self.classes]}


class Record:
    """One struct livepatch_md_data of the patch."""

    def __init__(self, name, sympos, obj, off, size, old_sym, new_sym,
                 vop=False, heir_of=None, bypass=False, table=None):
        self.name = name
        self.sympos = sympos
        self.obj = obj
        self.off = off
        self.size = size
        self.old_sym = old_sym      # global symbols of the patch object
        self.new_sym = new_sym
        self.vop = vop
        self.heir_of = heir_of      # the table it takes the operation from,
        self.bypass = bypass        # or the class; a vop_bypass of its own
        self.table = table          # a class, and the table it gets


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
    place?  What a shorter object no longer has stays as it is: the new
    sources read nothing there."""
    if osym.size < psym.size or vop and osym.size != psym.size:
        raise DataError("its size changes from %d to %d" % (osym.size,
                                                            psym.size))
    new = contents(patched, psym)
    old = contents(orig, osym)[:len(new)]
    news = pointers(patched, psym)
    olds = {off: r for off, r in pointers(orig, osym).items()
            if off < len(new)}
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


def methods(obj, sym):
    """The names of the methods in a table of the methods of a driver
    (struct kobj_method[]), in their order; None for another object."""
    if sym.size % METHOD or not sym.size or \
            any(contents(obj, sym)[-METHOD:]):
        return None
    try:
        there = pointers(obj, sym)
    except DataError:
        return None
    names = []
    for off in range(0, sym.size - METHOD, METHOD):
        r = there.get(off)
        to = obj.elf.symbols[r.sym] if r is not None else None
        if to is not None and to.type == elf.STT_SECTION:
            at, to = obj.section_target(r)
            if to is not None and at != to.value:
                return None
        elif r is not None and r.addend:
            return None
        if to is None or not to.name.endswith("_desc"):
            return None
        names.append(to.name[:-len("_desc")])
    if any(off >= sym.size - METHOD for off in there):
        return None
    return names


def classes_of(obj, sym):
    """The names of the classes of kobj(9) that have the table for their
    methods.  Nothing else may lead to it: what does would go on with the
    old one."""
    if not sym.local:
        raise DataError("it is not static, and another file may use it")
    found = []
    for idx, relas in sorted(obj.elf.relas.items()):
        sec = obj.sec(idx)
        if not sec.flags & elf.SHF_ALLOC:
            continue
        for r in relas:
            to = obj.elf.symbols[r.sym]
            at = to.value + r.addend
            if to.type == elf.STT_SECTION:
                at, to = obj.section_target(r)
            if to is not sym:
                continue
            by = obj.owner_of(idx, r.offset)
            if by is None or by.type != elf.STT_OBJECT or \
                    not sec.flags & elf.SHF_WRITE or \
                    r.type != pointer_type(obj) or at != sym.value or \
                    r.offset - by.value != CLASS_METHODS or \
                    by.size < CLASS_SIZE:
                raise DataError("%s refers to it, which is not a class" % (
                    "'%s'" % by.name if by else "something without a name"))
            found.append(by.name)
    if not found:
        raise DataError("nothing in the file is a class that has it")
    return sorted(found)


def other_methods(orig, osym, patched, psym, name_of):
    """The Table when both objects are tables of methods and the patch adds
    one, takes one away or gives them another order; None for a change of
    another kind.  name_of(name in the patched object): that in the
    original.  Such a table is never changed where it is: kobj(9) reads
    first the method of an entry and then its function, without a lock."""
    old, new = methods(orig, osym), methods(patched, psym)
    if old is None and new is None or old == new:
        return None
    if old is None or new is None:
        if old or new:
            raise DataError("it is a table of methods in one of the two "
                            "versions only")
        return None
    try:
        classes = [(name_of(n), n) for n in classes_of(patched, psym)]
        if sorted(n for n, _new in classes) != classes_of(orig, osym):
            raise DataError("the patch gives it to other classes")
    except DataError as e:
        raise DataError("it is a table of methods, and the patch changes "
                        "which it has; %s" % e)
    return Table(name_of(psym.name), psym.name, osym.size, classes)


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


# -- classes that inherit methods from another -------------------------------

def _object_at(image, sec, addr):
    """The symbol of the object of an image with that address in it; sec:
    the section, for a file with addresses of their own in each."""
    for s in image.elf.symbols:
        if s.type == elf.STT_OBJECT and s.defined and \
                s.value <= addr < s.value + s.size and \
                (sec is None or s.shndx == sec):
            return s
    return None


def leading_to(image, home, sym, kimg):
    """[(symbol, offset)] of the pointers in the objects of a module
    (image; None: the kernel) to the start of the object sym of another
    or the same (home; None: the kernel)."""
    img = image or kimg
    found = []
    if image is None:
        word = _U64.pack(sym.value)
        for sec in img.elf.sections:
            if not sec.flags & elf.SHF_ALLOC or sec.type != \
                    elf.SHT_PROGBITS or sec.flags & elf.SHF_EXECINSTR:
                continue
            raw = bytes(sec.data)
            at = raw.find(word)
            while at >= 0:
                if (sec.addr + at) % POINTER == 0:
                    found.append((None, sec.addr + at))
                at = raw.find(word, at + 1)
    elif img.elf.e_type != elf.ET_REL:
        for r in img.elf.dyn_relas():
            if r.type == a64.R_RELATIVE:
                hit = home is image and r.addend == sym.value
            else:
                to = img.elf.dynsymbols[r.sym]
                hit = to.value + r.addend == sym.value \
                    if to.defined and home is image else \
                    home is not image and not to.defined and \
                    to.name == sym.name and r.addend == 0
            if hit:
                found.append((None, r.offset))
    else:
        for idx, relas in sorted(img.elf.relas.items()):
            sec = img.elf.sec(idx)
            if not sec.flags & elf.SHF_ALLOC or \
                    sec.flags & elf.SHF_EXECINSTR:
                continue
            for r in relas:
                to = img.elf.symbols[r.sym]
                if to.shndx == sym.shndx and home is image and \
                        to.value + r.addend == sym.value or \
                        home is not image and not to.defined and \
                        to.name == sym.name and r.addend == 0:
                    found.append((idx, r.offset))
    out = []
    for sec, addr in found:
        by = _object_at(img, sec, addr)
        if by is not None:
            out.append((by, addr - by.value))
    return out


def class_heirs(sym, home, kimg, modules):
    """[(ModuleImage or None, symbol)] of the classes of kobj(9) that
    inherit methods from the class sym of home (None: the kernel), directly
    or through another.  modules: as for heirs()."""
    out = []
    todo = [(home, sym)]
    seen = {(home, sym.index)}
    while todo:
        where, cls = todo.pop(0)
        images = [where]
        if where is None or not kimg.matches(cls.name):
            images += modules(cls.name, where)
        for image in images:
            lists = {s.index: s for s, _off in
                     leading_to(image, where, cls, kimg)}
            for _index, bases in sorted(lists.items()):
                for s, off in leading_to(image, image, bases, kimg):
                    if off == CLASS_BASES and s.size >= CLASS_SIZE and \
                            (image, s.index) not in seen:
                        seen.add((image, s.index))
                        out.append((image, s))
                        todo.append((image, s))
    return out
