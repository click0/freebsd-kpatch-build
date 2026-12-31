"""elf.py — minimal ELF64 little-endian reader/writer (kpatch-build)

Reads relocatable objects (ET_REL) and kernel images (ET_EXEC), and writes
new relocatable objects for x86-64.  Standard library only, so the tool runs
on a stock FreeBSD host with nothing but python3 installed.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import mmap
import struct

# --- constants -------------------------------------------------------------

ET_REL, ET_EXEC, ET_DYN = 1, 2, 3
EM_X86_64, EM_AARCH64 = 62, 183

SHT_NULL, SHT_PROGBITS, SHT_SYMTAB, SHT_STRTAB = 0, 1, 2, 3
SHT_RELA, SHT_HASH, SHT_DYNAMIC, SHT_NOTE = 4, 5, 6, 7
SHT_NOBITS, SHT_REL, SHT_DYNSYM = 8, 9, 11
SHT_INIT_ARRAY, SHT_FINI_ARRAY = 14, 15
SHT_GROUP, SHT_SYMTAB_SHNDX = 17, 18
SHT_X86_64_UNWIND = 0x70000001
SHT_LLVM_ADDRSIG = 0x6FFF4C03

SHF_WRITE, SHF_ALLOC, SHF_EXECINSTR = 0x1, 0x2, 0x4
SHF_MERGE, SHF_STRINGS, SHF_INFO_LINK = 0x10, 0x20, 0x40
SHF_GROUP = 0x200

SHN_UNDEF, SHN_LORESERVE, SHN_ABS, SHN_COMMON, SHN_XINDEX = (
    0, 0xFF00, 0xFFF1, 0xFFF2, 0xFFFF)

STB_LOCAL, STB_GLOBAL, STB_WEAK = 0, 1, 2
STT_NOTYPE, STT_OBJECT, STT_FUNC, STT_SECTION, STT_FILE = 0, 1, 2, 3, 4
STV_DEFAULT, STV_HIDDEN = 0, 2

R_X86_64_NONE = 0
R_X86_64_64 = 1
R_X86_64_PC32 = 2
R_X86_64_PLT32 = 4
R_X86_64_GOTPCREL = 9
R_X86_64_32 = 10
R_X86_64_32S = 11
R_X86_64_PC64 = 24
R_X86_64_GOTPCRELX = 41
R_X86_64_REX_GOTPCRELX = 42

PC_RELATIVE_RELOCS = frozenset((R_X86_64_PC32, R_X86_64_PLT32,
                                R_X86_64_PC64, R_X86_64_GOTPCREL,
                                R_X86_64_GOTPCRELX, R_X86_64_REX_GOTPCRELX))
SUPPORTED_RELOCS = frozenset((R_X86_64_64, R_X86_64_PC32, R_X86_64_PLT32,
                              R_X86_64_32, R_X86_64_32S, R_X86_64_PC64))
# GOT-relative loads that a static linker may rewrite into direct references.
# The kernel's module linker has no GOT, so extract.py rewrites them itself.
RELAXABLE_GOT_RELOCS = frozenset((R_X86_64_GOTPCRELX, R_X86_64_REX_GOTPCRELX))

NT_GNU_BUILD_ID = 3

_EHDR = struct.Struct("<16sHHIQQQIHHHHHH")
_SHDR = struct.Struct("<IIQQQQIIQQ")
_SYM = struct.Struct("<IBBHQQ")
_RELA = struct.Struct("<QQq")


class ElfError(Exception):
    """Malformed or unsupported ELF input."""


class Section:
    __slots__ = ("index", "name", "type", "flags", "addr", "offset", "size",
                 "link", "info", "addralign", "entsize", "_elf")

    def __init__(self, elf, index, name_off, fields):
        (self.name, self.type, self.flags, self.addr, self.offset, self.size,
         self.link, self.info, self.addralign, self.entsize) = fields
        self.index = index
        self._elf = elf
        self.name = name_off  # resolved later, once .shstrtab is known

    @property
    def data(self):
        if self.type == SHT_NOBITS:
            return b""
        return self._elf._raw[self.offset:self.offset + self.size]

    def unpack(self, st, off):
        """st.unpack_from() on the section's data; ElfError if outside."""
        return unpack_from(st, self.data, off,
                           "%s: section %s" % (self._elf.path, self.name))

    @property
    def is_alloc(self):
        return bool(self.flags & SHF_ALLOC)

    def __repr__(self):
        return "<Section %d %s type=%d size=%d>" % (
            self.index, self.name, self.type, self.size)


class Symbol:
    __slots__ = ("index", "name", "value", "size", "bind", "type", "other",
                 "shndx", "file")

    def __init__(self, index, name, info, other, shndx, value, size, file):
        self.index = index
        self.name = name
        self.bind = info >> 4
        self.type = info & 0xF
        self.other = other
        self.shndx = shndx
        self.value = value
        self.size = size
        self.file = file  # of a local symbol: the STT_FILE before it

    @property
    def defined(self):
        return self.shndx != SHN_UNDEF

    @property
    def local(self):
        return self.bind == STB_LOCAL

    def __repr__(self):
        return "<Symbol %d %s bind=%d type=%d shndx=%d value=%#x>" % (
            self.index, self.name, self.bind, self.type, self.shndx,
            self.value)


class Rela:
    __slots__ = ("offset", "sym", "type", "addend", "bias")

    def __init__(self, offset, info, addend):
        self.offset = offset
        self.sym = info >> 32
        self.type = info & 0xFFFFFFFF
        self.addend = addend
        # Distance from the relocated field to the point a PC-relative
        # value is relative to (the end of the instruction); set by
        # diff.ObjInfo, None while unknown.
        self.bias = None

    def __repr__(self):
        return "<Rela off=%#x sym=%d type=%d addend=%d>" % (
            self.offset, self.sym, self.type, self.addend)


class ElfFile:
    """Read-only view of an ELF64 LE file."""

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as fh:
            try:
                self._raw = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            except ValueError:  # empty file
                raise ElfError("%s: empty file" % path)
            except OSError as e:  # not a regular file
                raise ElfError("%s: cannot map the file (%s)" % (
                    path, e.strerror or e))
        raw = self._raw
        if raw[:4] != b"\x7fELF":
            raise ElfError("%s: not an ELF file" % path)
        if len(raw) < _EHDR.size:
            raise ElfError("%s: truncated ELF header" % path)
        if raw[4] != 2 or raw[5] != 1:
            raise ElfError("%s: only ELF64 little-endian is supported" % path)
        (ident, self.e_type, self.e_machine, _ver, _entry, _phoff, shoff,
         _flags, _ehsize, _phentsize, _phnum, shentsize, shnum,
         shstrndx) = _EHDR.unpack_from(raw, 0)
        if shoff == 0:
            raise ElfError("%s: no section headers" % path)
        if shentsize != _SHDR.size:
            raise ElfError("%s: section header size %d, expected %d" % (
                path, shentsize, _SHDR.size))
        if shoff + _SHDR.size > len(raw):
            raise ElfError("%s: section headers lie outside the file "
                           "(truncated?)" % path)
        if shnum == 0:  # extended numbering
            shnum = _SHDR.unpack_from(raw, shoff)[5]
        if shstrndx == SHN_XINDEX:
            shstrndx = _SHDR.unpack_from(raw, shoff)[6]
        if shnum == 0 or shoff + shnum * shentsize > len(raw):
            raise ElfError("%s: section headers lie outside the file "
                           "(truncated?)" % path)
        self.sections = []
        for i in range(shnum):
            fields = _SHDR.unpack_from(raw, shoff + i * shentsize)
            sec = Section(self, i, fields[0], fields)
            if sec.type != SHT_NOBITS and sec.offset + sec.size > len(raw):
                raise ElfError("%s: section %d reaches past the end of the "
                               "file (truncated?)" % (path, i))
            self.sections.append(sec)
        if shstrndx >= shnum:
            raise ElfError("%s: bad section name table index %d" % (
                path, shstrndx))
        shstr = self.sections[shstrndx].data
        for sec in self.sections:
            sec.name = _cstr(shstr, sec.name)
        self._by_name = {}
        for sec in self.sections:
            self._by_name.setdefault(sec.name, sec)
        self.symtab = None
        self.dynsym = None      # of a linked file: .dynsym
        for sec in self.sections:
            if sec.type == SHT_SYMTAB and self.symtab is None:
                self.symtab = sec
            elif sec.type == SHT_DYNSYM and self.dynsym is None:
                self.dynsym = sec
        if any(s.type == SHT_SYMTAB_SHNDX for s in self.sections):
            raise ElfError("%s: SHT_SYMTAB_SHNDX is not supported" % path)
        self.symbols = self._read_symbols(self.symtab)
        self._dynsymbols = None
        self._relas = None

    # -- symbols -------------------------------------------------------------

    def _read_symbols(self, table):
        if table is None:
            return []
        data = table.data
        strtab = self.sec(table.link).data
        nsec = len(self.sections)
        syms = []
        curfile = ""
        for i in range(len(data) // _SYM.size):
            st_name, info, other, shndx, value, size = _SYM.unpack_from(
                data, i * _SYM.size)
            if nsec <= shndx < SHN_LORESERVE:
                raise ElfError("%s: symbol %d is in section %d, the file "
                               "has %d" % (self.path, i, shndx, nsec))
            name = _cstr(strtab, st_name) if st_name else ""
            if info & 0xF == STT_FILE:
                curfile = name
            # Only local symbols belong to the file named before them.
            syms.append(Symbol(i, name, info, other, shndx, value, size,
                               curfile if info >> 4 == STB_LOCAL else ""))
        return syms

    @property
    def dynsymbols(self):
        """The symbols of .dynsym: what the relocations of a linked file
        (dyn_relas()) name."""
        if self._dynsymbols is None:
            self._dynsymbols = self._read_symbols(self.dynsym)
        return self._dynsymbols

    def section(self, name):
        return self._by_name.get(name)

    def sec(self, index):
        """Section by index; ElfError for a reserved or wrong index."""
        if not 0 <= index < len(self.sections):
            raise ElfError("%s: no section %#x" % (self.path, index))
        return self.sections[index]

    # -- relocations ---------------------------------------------------------

    @property
    def relas(self):
        """dict: target section index -> list of Rela (sorted by offset)."""
        if self._relas is None:
            self._relas = {}
            nsyms = len(self.symbols)
            for sec in self.sections:
                if sec.type == SHT_REL:
                    raise ElfError("%s: SHT_REL sections are not supported "
                                   "(amd64 and arm64 objects use RELA)" % self.path)
                if sec.type != SHT_RELA or self.symtab is None or \
                        sec.link != self.symtab.index:
                    continue
                self.sec(sec.info)
                data = sec.data
                lst = [Rela(*_RELA.unpack_from(data, i * _RELA.size))
                       for i in range(len(data) // _RELA.size)]
                for r in lst:
                    if r.sym >= nsyms:
                        raise ElfError(
                            "%s: relocation in %s names symbol %d, the file "
                            "has %d" % (self.path, sec.name, r.sym, nsyms))
                lst.sort(key=lambda r: r.offset)
                self._relas.setdefault(sec.info, []).extend(lst)
        return self._relas

    def relas_for(self, sec_index):
        return self.relas.get(sec_index, [])

    def dyn_relas(self):
        """The relocations of a linked file, which are applied when it is
        loaded: their offsets are addresses, their symbols those of
        dynsymbols."""
        res = []
        nsyms = len(self.dynsymbols)
        for sec in self.sections:
            if sec.type != SHT_RELA or self.dynsym is None or \
                    sec.link != self.dynsym.index:
                continue
            for i in range(sec.size // _RELA.size):
                r = Rela(*_RELA.unpack_from(sec.data, i * _RELA.size))
                if r.sym >= max(nsyms, 1):
                    raise ElfError(
                        "%s: relocation in %s names symbol %d, the file "
                        "has %d" % (self.path, sec.name, r.sym, nsyms))
                res.append(r)
        return res

    def section_at(self, addr):
        """The section of a linked file that is loaded at an address; one
        that ends there when none is."""
        end = None
        for sec in self.sections:
            if not sec.is_alloc:
                continue
            if sec.addr <= addr < sec.addr + sec.size:
                return sec
            if addr == sec.addr + sec.size:
                end = sec
        return end

    # -- helpers for executables -------------------------------------------

    def notes(self):
        """Yield (name, type, desc) from all SHT_NOTE sections."""
        for sec in self.sections:
            if sec.type != SHT_NOTE:
                continue
            data = sec.data
            off = 0
            while off + 12 <= len(data):
                namesz, descsz, ntype = struct.unpack_from("<III", data, off)
                name_off = off + 12
                desc_off = name_off + _align(namesz, 4)
                end = desc_off + _align(descsz, 4)
                if end > len(data):
                    break
                name = bytes(data[name_off:name_off + namesz]).rstrip(b"\0")
                yield name, ntype, bytes(data[desc_off:desc_off + descsz])
                off = end

    def read_vaddr(self, addr, size):
        """Read bytes at a virtual address of an executable."""
        for sec in self.sections:
            if (sec.is_alloc and sec.type != SHT_NOBITS and
                    sec.addr <= addr and addr + size <= sec.addr + sec.size):
                off = sec.offset + (addr - sec.addr)
                return bytes(self._raw[off:off + size])
        return None

    def close(self):
        self._raw.close()


# --- writer ----------------------------------------------------------------

class _WSym:
    __slots__ = ("name", "value", "size", "bind", "type", "other", "shndx",
                 "final_index")

    def __init__(self, name, value, size, bind, stype, shndx, other):
        self.name = name
        self.value = value
        self.size = size
        self.bind = bind
        self.type = stype
        self.shndx = shndx
        self.other = other
        self.final_index = None


class _WSec:
    __slots__ = ("name", "type", "flags", "data", "align", "entsize", "link",
                 "info", "relas", "index", "size")

    def __init__(self, name, stype, flags, data, align, entsize, size):
        self.name = name
        self.type = stype
        self.flags = flags
        self.data = bytes(data)
        self.align = max(1, align)
        self.entsize = entsize
        self.link = 0
        self.info = 0
        self.relas = []
        self.index = None
        self.size = size if size is not None else len(self.data)


class ElfWriter:
    """Builds a new ET_REL object (for x86-64 unless machine says)."""

    def __init__(self, machine=EM_X86_64):
        self.machine = machine
        self._secs = []
        self._syms = []

    def add_section(self, name, stype, flags, data=b"", align=1, entsize=0,
                    size=None):
        sec = _WSec(name, stype, flags & ~SHF_GROUP, data, align, entsize,
                    size)
        sec.index = len(self._secs) + 1  # index 0 is the null section
        self._secs.append(sec)
        return sec

    def sec(self, index):
        return self._secs[index - 1]

    def add_symbol(self, name, value=0, size=0, bind=STB_LOCAL,
                   stype=STT_NOTYPE, section=None, shndx=None,
                   other=STV_DEFAULT):
        if section is not None:
            shndx = section.index
        elif shndx is None:
            shndx = SHN_UNDEF
        sym = _WSym(name, value, size, bind, stype, shndx, other)
        self._syms.append(sym)
        return sym

    @staticmethod
    def add_rela(section, offset, sym, rtype, addend):
        if not -1 << 63 <= addend < 1 << 63:
            raise ElfError("%s: the relocation at %#x has an addend out of "
                           "range" % (section.name, offset))
        section.relas.append((offset, sym, rtype, addend))

    def write(self, path):
        # Symbols: null, locals (FILE first, then the rest), then globals.
        locals_ = [s for s in self._syms if s.bind == STB_LOCAL]
        locals_.sort(key=lambda s: 0 if s.type == STT_FILE else 1)
        globals_ = [s for s in self._syms if s.bind != STB_LOCAL]
        ordered = locals_ + globals_
        for i, s in enumerate(ordered, 1):
            s.final_index = i
        first_global = len(locals_) + 1

        strtab = _StrTab()
        symdata = bytearray(_SYM.pack(0, 0, 0, 0, 0, 0))
        for s in ordered:
            symdata += _SYM.pack(strtab.add(s.name) if s.name else 0,
                                 (s.bind << 4) | s.type, s.other, s.shndx,
                                 s.value, s.size)

        all_secs = list(self._secs)
        rela_secs = []
        for sec in self._secs:
            if not sec.relas:
                continue
            body = bytearray()
            for off, sym, rtype, addend in sorted(sec.relas,
                                                  key=lambda r: r[0]):
                body += _RELA.pack(off, (sym.final_index << 32) | rtype,
                                   addend)
            rsec = _WSec(".rela" + sec.name, SHT_RELA, SHF_INFO_LINK, body, 8,
                         _RELA.size, None)
            rsec.info = sec.index
            rela_secs.append(rsec)
        symtab = _WSec(".symtab", SHT_SYMTAB, 0, symdata, 8, _SYM.size, None)
        symtab.info = first_global
        strsec = _WSec(".strtab", SHT_STRTAB, 0, strtab.data(), 1, 0, None)
        shstr = _StrTab()
        all_secs += rela_secs + [symtab, strsec]
        shstrsec = _WSec(".shstrtab", SHT_STRTAB, 0, b"", 1, 0, None)
        all_secs.append(shstrsec)
        for i, sec in enumerate(all_secs, 1):
            sec.index = i
        symtab.link = strsec.index
        for rsec in rela_secs:
            rsec.link = symtab.index
        names = [shstr.add(sec.name) for sec in all_secs]
        shstrsec.data = shstr.data()
        shstrsec.size = len(shstrsec.data)

        out = bytearray(_EHDR.size)
        offsets = []
        for sec in all_secs:
            if sec.type == SHT_NOBITS:
                offsets.append(len(out))
                continue
            pad = _align(len(out), sec.align) - len(out)
            out += b"\0" * pad
            offsets.append(len(out))
            out += sec.data
        shoff = _align(len(out), 8)
        out += b"\0" * (shoff - len(out))
        out += _SHDR.pack(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        for sec, name, off in zip(all_secs, names, offsets):
            out += _SHDR.pack(name, sec.type, sec.flags, 0, off, sec.size,
                              sec.link, sec.info, sec.align, sec.entsize)
        ident = b"\x7fELF" + bytes((2, 1, 1, 9)) + b"\0" * 8  # OSABI FreeBSD
        _EHDR.pack_into(out, 0, ident, ET_REL, self.machine, 1, 0, 0, shoff,
                        0, _EHDR.size, 0, 0, _SHDR.size, len(all_secs) + 1,
                        shstrsec.index)
        with open(path, "wb") as fh:
            fh.write(out)


class _StrTab:
    def __init__(self):
        self._buf = bytearray(b"\0")
        self._idx = {}

    def add(self, s):
        if s in self._idx:
            return self._idx[s]
        off = len(self._buf)
        self._buf += s.encode() + b"\0"
        self._idx[s] = off
        return off

    def data(self):
        return bytes(self._buf)


def _cstr(buf, off):
    end = buf.find(b"\0", off)
    if end < 0:
        end = len(buf)
    return bytes(buf[off:end]).decode("utf-8", "replace")


def unpack_from(st, buf, off, what="data"):
    """st.unpack_from(buf, off); ElfError when the bytes are not there."""
    if off < 0 or off + st.size > len(buf):
        raise ElfError("%s: %d bytes at offset %#x lie outside it" % (
            what, st.size, off))
    return st.unpack_from(buf, off)


def cstring_at(buf, off):
    """Return the NUL-terminated byte string starting at off (or None)."""
    if off < 0 or off >= len(buf):
        return None
    end = buf.find(b"\0", off)
    if end < 0:
        return None
    return bytes(buf[off:end])


def _align(v, a):
    return (v + a - 1) & ~(a - 1) if a > 1 else v
