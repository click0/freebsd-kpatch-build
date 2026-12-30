"""dwarf.py — the structures of an object file, from its debug information
(kpatch-build)

Reads DWARF 2 to 5 of a relocatable object, as clang and gcc write it with
-g, and of that only what says how structures and unions are laid out,
which numbers the constants of an enumeration have and, when asked, what
the variables are: .debug_info, .debug_abbrev and the strings.  layout.py
compares what two objects say.

The entries of .debug_info are a tree written one after the other.  Each
starts with the number of an abbreviation, which says what kind of entry it
is and in which form its attributes follow; nothing says where the next one
starts, so every form has to be known.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import struct
import zlib

from . import elf

SHF_COMPRESSED = 0x800
ELFCOMPRESS_ZLIB = 1
MAX_SECTION = 1 << 30           # more than any object of a kernel has

TAG_ARRAY = 0x01
TAG_ENUM = 0x04
TAG_PARAMETER = 0x05
TAG_MEMBER = 0x0d
TAG_POINTER = 0x0f
TAG_STRUCT = 0x13
TAG_FUNCTION = 0x15             # DW_TAG_subroutine_type
TAG_TYPEDEF = 0x16
TAG_UNION = 0x17
TAG_MORE = 0x18                 # DW_TAG_unspecified_parameters
TAG_SUBRANGE = 0x21
TAG_BASE = 0x24
TAG_CONST = 0x26
TAG_ENUMERATOR = 0x28
TAG_VARIABLE = 0x34
TAG_VOLATILE = 0x35
TAG_RESTRICT = 0x37
TAG_ATOMIC = 0x47
KINDS = {TAG_STRUCT: "struct", TAG_UNION: "union"}
# Types that are the type they name, with something said of it.
SAME_SIZE = (TAG_TYPEDEF, TAG_CONST, TAG_VOLATILE, TAG_RESTRICT, TAG_ATOMIC)

AT_PLACE = 0x02                 # DW_AT_location, of a variable
AT_NAME = 0x03
AT_BYTE_SIZE = 0x0b
AT_BIT_OFFSET = 0x0c
AT_BIT_SIZE = 0x0d
AT_CONST_VALUE = 0x1c
AT_UPPER_BOUND = 0x2f
AT_COUNT = 0x37
AT_LOCATION = 0x38              # DW_AT_data_member_location
AT_DECLARATION = 0x3c
AT_TYPE = 0x49
AT_BIT_LOCATION = 0x6b          # DW_AT_data_bit_offset
AT_STR_OFFSETS = 0x72           # DW_AT_str_offsets_base
WANTED = frozenset((AT_NAME, AT_BYTE_SIZE, AT_BIT_OFFSET, AT_BIT_SIZE,
                    AT_UPPER_BOUND, AT_COUNT, AT_LOCATION, AT_DECLARATION,
                    AT_TYPE, AT_BIT_LOCATION, AT_STR_OFFSETS,
                    AT_CONST_VALUE))
READ_TAGS = frozenset((TAG_ARRAY, TAG_ENUM, TAG_ENUMERATOR, TAG_MEMBER,
                       TAG_POINTER, TAG_STRUCT, TAG_TYPEDEF, TAG_UNION,
                       TAG_SUBRANGE, TAG_BASE, TAG_CONST, TAG_VOLATILE,
                       TAG_RESTRICT, TAG_ATOMIC, TAG_FUNCTION, TAG_PARAMETER,
                       TAG_MORE))
# Of these a function that is defined has many, and only those of the type
# of a function say something here.
OF_FUNCTIONS = (TAG_PARAMETER, TAG_MORE)

# Forms with a fixed number of bytes; Dwarf.unit() adds those that depend
# on the unit.
FIXED = {
    0x0b: 1, 0x05: 2, 0x06: 4, 0x07: 8, 0x1e: 16,       # data1 ... data16
    0x0c: 1, 0x19: 0,                                   # flag, flag_present
    0x11: 1, 0x12: 2, 0x13: 4, 0x14: 8,                 # ref1 ... ref8
    0x20: 8,                                            # ref_sig8
    0x25: 1, 0x26: 2, 0x27: 3, 0x28: 4,                 # strx1 ... strx4
    0x29: 1, 0x2a: 2, 0x2b: 3, 0x2c: 4,                 # addrx1 ... addrx4
    0x1c: 4, 0x24: 8,                                   # ref_sup4, ref_sup8
}
FORM_ADDR = 0x01
FORM_BLOCK2, FORM_BLOCK4, FORM_BLOCK, FORM_BLOCK1 = 0x03, 0x04, 0x09, 0x0a
FORM_STRING = 0x08
FORM_SDATA, FORM_UDATA, FORM_REF_UDATA = 0x0d, 0x0f, 0x15
FORM_STRP, FORM_LINE_STRP, FORM_STRP_SUP = 0x0e, 0x1f, 0x1d
FORM_REF_ADDR, FORM_SEC_OFFSET = 0x10, 0x17
FORM_INDIRECT, FORM_IMPLICIT = 0x16, 0x21
FORM_EXPRLOC = 0x18
FORM_STRX, FORM_ADDRX, FORM_LOCLISTX, FORM_RNGLISTX = 0x1a, 0x1b, 0x22, 0x23
ULEBS = frozenset((FORM_UDATA, FORM_STRX, FORM_ADDRX, FORM_LOCLISTX,
                   FORM_RNGLISTX, FORM_REF_UDATA))
STRX = frozenset((FORM_STRX, 0x25, 0x26, 0x27, 0x28))
REF_UNIT = frozenset((0x11, 0x12, 0x13, 0x14, FORM_REF_UDATA))

OP_PLUS_UCONST = 0x23           # what old compilers give a member's place in
OP_ADDR, OP_ADDRX = 0x03, 0xa1  # a variable that is not on the stack

_CHDR = struct.Struct("<IIQQ")
_U16 = struct.Struct("<H")
_U32 = struct.Struct("<I")


class DwarfError(ValueError):
    pass


class Entry:
    """One entry that says something of a type.  attrs: {attribute:
    number, string or None}; a DW_AT_type is the offset of the entry it
    names."""

    __slots__ = ("offset", "tag", "attrs", "children", "addr_size")

    def __init__(self, offset, tag, attrs, addr_size):
        self.offset = offset
        self.tag = tag
        self.attrs = attrs
        self.children = []
        self.addr_size = addr_size

    @property
    def name(self):
        return self.attrs.get(AT_NAME)


def uleb(buf, pos):
    """(value, the offset behind it)."""
    out = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        out |= (b & 0x7f) << shift
        if b < 0x80:
            return out, pos
        shift += 7
        if shift > 70:
            raise DwarfError("a number of more than ten bytes")


def sleb(buf, pos):
    out = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        out |= (b & 0x7f) << shift
        shift += 7
        if b < 0x80:
            return out - (1 << shift) if b & 0x40 else out, pos
        if shift > 70:
            raise DwarfError("a number of more than ten bytes")


def string(buf, pos):
    end = buf.find(b"\0", pos)
    if not 0 <= pos <= len(buf) or end < 0:
        raise DwarfError("a string that does not end in its section")
    return buf[pos:end].decode("utf-8", "replace")


def contents(sec):
    """The bytes of a section, uncompressed (-gz)."""
    if not sec.flags & SHF_COMPRESSED:
        return sec.data
    kind, _pad, size, _align = sec.unpack(_CHDR, 0)
    if kind != ELFCOMPRESS_ZLIB:
        raise DwarfError("%s is compressed in a way (%d) that this Python "
                         "does not read" % (sec.name, kind))
    if size > MAX_SECTION:
        raise DwarfError("%s says it has %d bytes" % (sec.name, size))
    try:
        d = zlib.decompressobj()
        out = d.decompress(sec.data[_CHDR.size:], size)
    except zlib.error as e:
        raise DwarfError("%s: %s" % (sec.name, e))
    if len(out) != size:
        raise DwarfError("%s has %d bytes, not the %d it says" %
                         (sec.name, len(out), size))
    return out


class Dwarf:
    """The entries of an object (elf.ElfFile) that say something of types,
    with variables those of the variables too: entries, {offset in
    .debug_info: Entry}."""

    def __init__(self, obj, variables=False):
        self.obj = obj
        self.tags = READ_TAGS | {TAG_VARIABLE} if variables else READ_TAGS
        self.secs = {}
        for sec in obj.sections:
            if sec.name.startswith(".debug_") and sec.name not in self.secs:
                self.secs[sec.name] = sec
        self.packed = any(s.flags & SHF_COMPRESSED
                          for s in self.secs.values())
        self._data = {}
        self._abbrevs = {}
        self.entries = {}
        self.info = self.data(".debug_info")
        self.places = self.relocated(".debug_info")
        try:
            pos = 0
            while pos < len(self.info):
                pos = self.unit(pos)
        except (IndexError, struct.error):
            raise DwarfError("%s: .debug_info ends in the middle of an "
                             "entry" % obj.path)

    def data(self, name):
        if name not in self._data:
            sec = self.secs.get(name)
            self._data[name] = b"" if sec is None else contents(sec)
        return self._data[name]

    def relocated(self, name):
        """{offset: value} of the fields that name a place in another
        section: in an object they are relocations."""
        sec = self.secs.get(name)
        if sec is None or self.obj.e_type != elf.ET_REL:
            return {}
        syms = self.obj.symbols
        return {r.offset: syms[r.sym].value + r.addend
                for r in self.obj.relas_for(sec.index)}

    def abbrevs(self, off, fixed):
        """{number: (tag, has children, [(attribute, form, value)], the
        bytes of all when the number is fixed or None)}."""
        key = (off, tuple(sorted(fixed.items())))
        if key in self._abbrevs:
            return self._abbrevs[key]
        buf = self.data(".debug_abbrev")
        out = {}
        pos = off
        while True:
            code, pos = uleb(buf, pos)
            if code == 0:
                break
            tag, pos = uleb(buf, pos)
            has_children = buf[pos] != 0
            pos += 1
            attrs = []
            size = 0
            while True:
                at, pos = uleb(buf, pos)
                form, pos = uleb(buf, pos)
                value = None
                if form == FORM_IMPLICIT:
                    value, pos = sleb(buf, pos)
                if at == 0 and form == 0:
                    break
                attrs.append((at, form, value))
                if size is not None:
                    size = size + fixed[form] if form in fixed else None
            out[code] = (tag, has_children, attrs, size)
        self._abbrevs[key] = out
        return out

    def unit(self, start):
        """Read the unit at an offset; the offset of the next one."""
        info = self.info
        length = _U32.unpack_from(info, start)[0]
        if length >= 0xfffffff0:
            raise DwarfError("%s: 64-bit DWARF" % self.obj.path)
        end = start + 4 + length
        if end > len(info):
            raise DwarfError("%s: a unit goes past the end of .debug_info" %
                             self.obj.path)
        version = _U16.unpack_from(info, start + 4)[0]
        if not 2 <= version <= 5:
            raise DwarfError("%s: DWARF version %d" %
                             (self.obj.path, version))
        if version == 5:
            utype, addr = info[start + 6], info[start + 7]
            at, pos = start + 8, start + 12
            if utype not in (1, 3):
                raise DwarfError("%s: a unit of type %d" %
                                 (self.obj.path, utype))
        else:
            at, addr, pos = start + 6, info[start + 10], start + 11
        if addr not in (4, 8):
            raise DwarfError("%s: addresses of %d bytes" %
                             (self.obj.path, addr))
        where = self.places.get(at, _U32.unpack_from(info, at)[0])
        fixed = dict(FIXED)
        fixed.update({FORM_ADDR: addr, FORM_STRP: 4, FORM_LINE_STRP: 4,
                      FORM_STRP_SUP: 4, FORM_SEC_OFFSET: 4,
                      FORM_REF_ADDR: addr if version == 2 else 4,
                      FORM_IMPLICIT: 0})
        self.tree(start, pos, end, self.abbrevs(where, fixed), fixed, addr)
        return end

    def tree(self, start, pos, end, abbrevs, fixed, addr):
        info = self.info
        entries = self.entries
        stack = [None]          # an Entry, or None for one not read
        self.strings = None     # where the unit's string offsets start
        while pos < end:
            off = pos
            code = info[pos]
            pos += 1
            if code >= 0x80:
                code, pos = uleb(info, off)
            if code == 0:
                if len(stack) == 1:
                    continue            # padding behind the tree
                stack.pop()
                continue
            if code not in abbrevs:
                raise DwarfError("%s: no abbreviation %d" %
                                 (self.obj.path, code))
            tag, has_children, attrs, size = abbrevs[code]
            entry = None
            first = len(stack) == 1
            read = tag in self.tags and (
                tag not in OF_FUNCTIONS or stack[-1] is not None and
                stack[-1].tag == TAG_FUNCTION)
            if size is not None and not read and not first:
                pos += size
            else:
                keep = read or first
                got = {}
                for at, form, value in attrs:
                    if at == AT_PLACE and tag == TAG_VARIABLE and read:
                        value, pos = self.place(form, pos, fixed)
                        got[at] = value
                    elif keep and at in WANTED:
                        value, pos = self.value(form, value, pos, start,
                                                fixed)
                        if value is not None and \
                                isinstance(value, str) == (at == AT_NAME):
                            got[at] = value
                    else:
                        pos = self.skip(form, pos, fixed)
                if first and AT_STR_OFFSETS in got:
                    # The unit's own name may have come before this.
                    self.strings = got[AT_STR_OFFSETS]
                if read:
                    entry = Entry(off, tag, got, addr)
                    entries[off] = entry
                    if stack[-1] is not None:
                        stack[-1].children.append(entry)
            if has_children:
                stack.append(entry)
        if pos != end:
            raise DwarfError("%s: an entry goes past the end of its unit" %
                             self.obj.path)

    def skip(self, form, pos, fixed):
        info = self.info
        if form in fixed:
            return pos + fixed[form]
        if form in ULEBS or form == FORM_SDATA:
            while info[pos] >= 0x80:
                pos += 1
            return pos + 1
        if form == FORM_EXPRLOC or form == FORM_BLOCK:
            n, pos = uleb(info, pos)
            return pos + n
        if form == FORM_BLOCK1:
            return pos + 1 + info[pos]
        if form == FORM_BLOCK2:
            return pos + 2 + _U16.unpack_from(info, pos)[0]
        if form == FORM_BLOCK4:
            return pos + 4 + _U32.unpack_from(info, pos)[0]
        if form == FORM_STRING:
            end = info.find(b"\0", pos)
            if end < 0:
                raise IndexError
            return end + 1
        if form == FORM_INDIRECT:
            form, pos = uleb(info, pos)
            if form == FORM_INDIRECT or form == FORM_IMPLICIT:
                raise DwarfError("%s: a form that names none" % self.obj.path)
            return self.skip(form, pos, fixed)
        raise DwarfError("%s: unknown form %#x" % (self.obj.path, form))

    def place(self, form, pos, fixed):
        """(1 for a variable at an address of its own, 0 for one on the
        stack or in registers, the offset behind the attribute)."""
        behind = self.skip(form, pos, fixed)
        if form == FORM_EXPRLOC:
            pos = uleb(self.info, pos)[1]
            return int(self.info[pos] in (OP_ADDR, OP_ADDRX)
                       if pos < behind else 1), behind
        return 0, behind

    def value(self, form, implicit, pos, start, fixed):
        """(value of an attribute, the offset behind it); None for a value
        that says nothing here, a computed one for example."""
        info = self.info
        if form == FORM_INDIRECT:
            form, pos = uleb(info, pos)
            if form == FORM_INDIRECT or form == FORM_IMPLICIT:
                raise DwarfError("%s: a form that names none" % self.obj.path)
        behind = self.skip(form, pos, fixed)
        if form == FORM_IMPLICIT:
            return implicit, behind
        if form == 0x19:                        # flag_present
            return 1, behind
        if form == FORM_STRING:
            return string(info, pos), behind
        if form == FORM_SDATA:
            return sleb(info, pos)[0], behind
        if form in ULEBS:
            n = uleb(info, pos)[0]
        elif form in fixed:
            if behind > len(info):
                raise IndexError
            n = self.places.get(pos)
            if n is None:
                n = int.from_bytes(info[pos:behind], "little")
        elif form in (FORM_EXPRLOC, FORM_BLOCK, FORM_BLOCK1):
            block = info[uleb(info, pos)[1] if form != FORM_BLOCK1 else
                         pos + 1:behind]
            if block[:1] == bytes((OP_PLUS_UCONST,)):
                n, at = uleb(block, 1)
                if at == len(block):
                    return n, behind
            return None, behind
        else:
            return None, behind
        if form in REF_UNIT:
            return start + n, behind
        if form == FORM_STRP:
            return string(self.data(".debug_str"), n), behind
        if form == FORM_LINE_STRP:
            return string(self.data(".debug_line_str"), n), behind
        if form in STRX:
            return self.indexed(n), behind
        return n, behind

    def indexed(self, n):
        """A string by its number (DWARF 5)."""
        if self.strings is None:
            return None         # the unit's own name, before its base
        table = ".debug_str_offsets"
        if table not in self._data:
            self.string_places = self.relocated(table)
        buf = self.data(table)
        at = self.strings + 4 * n
        if at + 4 > len(buf):
            raise DwarfError("%s: no string %d" % (self.obj.path, n))
        return string(self.data(".debug_str"), self.string_places.get(
            at, _U32.unpack_from(buf, at)[0]))

    # -- types ----------------------------------------------------------------

    def bare(self, off):
        """The entry of a type without its typedefs and qualifiers: None
        for void, for one that cannot be found and for one that names
        itself."""
        for _ in range(64):
            entry = self.entries.get(off)
            if entry is None or entry.tag not in SAME_SIZE:
                return entry
            off = entry.attrs.get(AT_TYPE)
        return None

    def count(self, array):
        """How many elements an array has; None: it does not say."""
        n = 1
        for sub in array.children:
            if sub.tag != TAG_SUBRANGE:
                continue
            if sub.attrs.get(AT_COUNT) is not None:
                n *= sub.attrs[AT_COUNT]
            elif sub.attrs.get(AT_UPPER_BOUND) is not None:
                last = sub.attrs[AT_UPPER_BOUND]
                n *= last + 1 if last < 1 << 63 else 0      # -1: [0]
            else:
                return None
        return n

    def size(self, off, depth=0):
        """The bytes of a type; None when it is not known, or has none, as
        the array at the end of a structure that names no size."""
        entry = self.bare(off)
        if entry is None or depth > 64:
            return None
        if entry.tag == TAG_ARRAY and entry.attrs.get(AT_BYTE_SIZE) is None:
            n = self.count(entry)
            one = self.size(entry.attrs.get(AT_TYPE), depth + 1)
            return None if n is None or one is None else n * one
        if entry.tag == TAG_POINTER:
            return entry.attrs.get(AT_BYTE_SIZE, entry.addr_size)
        return entry.attrs.get(AT_BYTE_SIZE)
