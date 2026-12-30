#!/usr/bin/env python3
"""fuzzmod.py — damaged copies of a live-patch module for the kernel side (kpatch-build)

Writes mutants of a finished patch module (.ko) for a fuzz run of the
kernel side (kernel/ of this repository) in a VM: fuzz.vm with
fuzz-guest.sh in this directory, set up by tools/vmtest/run-cycle.sh from
the script's @fuzz lines.

    fuzzmod.py [--seed N] [--count N] MODULE.ko OUTDIR

A mutant stays a well-formed relocatable object (or, for arm64, shared
object: Seed.linked): only what the kernel side itself reads is changed, so
the run tests its checks and not those of the stock module linker (which
trusts section sizes and relocation offsets).
One or two changes per mutant, of these kinds:

    field    a 4- or 8-byte field of a record (.kpatch.* sections)
    count    one of the counters (sets, functions, relocs)
    flags    a flags or padding field (the kernel side ignores all but
             USING_SYMPOS and, in the flags of a set, REPLACE, which
             changes nothing while no other set is enabled, and
             PERTHREAD, with which the set is enabled all the same;
             a patch that names the sets it replaces is refused without
             the first, one without room for stubs with the second)
    stubs    the symbol of the room for stubs, when the module has one:
             its size, value, section or type
    buildid  the build-id or its length
    addend, symbol, offset, type
             a relocation of a record section: another addend, another
             symbol, another (aligned) place in the same section, another
             type (of those the stock linker applies to such a module)
    marked   a symbol marked SHN_FREEBSD_KPATCH: another reloc index, or
             the mark removed
    mark     the mark put on an undefined symbol (for both: no index that
             there is for a symbol which data of the patch point to, see
             _no_other())
    info     the kpatch_info symbol: value, size, section, binding
    string   a byte of a string the records point to, or its terminator
    site     a record of a DTrace SDT probe site (m_site() below)
    hook     a hook's relocation: a marked symbol, not the function

OUTDIR gets the mutants and an 'index' file, one line per mutant:

    FILE KIND DESCRIPTION

KIND is 'e' when the mutant differs from the module only in fields the
kernel side ignores: if it loads, it must also work, so the guest enables
it.  It is 'r' when only relocations changed and a replacement function
or a hook no longer points to the start of a function of the module: the
kernel side must refuse it.  'k': see _pointers().  Every other mutant
is 'l': load (when the kernel takes it), read the sysctls, unload.
Enabling those would run whatever the damaged records point to, which no
check can make safe.

The same seed gives the same mutants for the same module.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import argparse
import os
import random
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from kpb import elf, module  # noqa: E402

RECORD_SECTIONS = (".kpatch.info", ".kpatch.sets", ".kpatch.funcs",
                   ".kpatch.relocs", ".kpatch.objs", ".kpatch.replaces",
                   ".kpatch.states",
                   ".kpatch.objhooks", ".kpatch.objchecks", ".kpatch.data")
# The records of the probe sites (sys/sdt.h): the probe, the site, where
# its jump leads, and a list entry that sdt fills.
SITE_SECTION = "set_sdt_tracepoint_set"
# The same records in a set that sdt does not read: of the probes that the
# module defines which the patch changes.
OWN_SITE_SECTION = "set_livepatch_sites"
SITE_SECTIONS = (SITE_SECTION, OWN_SITE_SECTION)
SITE_SIZE, SITE_PROBE, SITE_ENTRY = 32, 0, 24
SYM_SIZE = 24                   # Elf64_Sym: name, info, other, shndx, value,
SYM_INFO, SYM_SHNDX, SYM_VALUE, SYM_SIZE_OFF = 4, 6, 8, 16      # size
RELA_SIZE = 24                  # Elf64_Rela: offset, info, addend
# Types the amd64 kernel applies to a module by storing 4 or 8 bytes at
# the place (sys/amd64/amd64/elf_machdep.c): NONE, 64, PC32, PLT32,
# GLOB_DAT, JMP_SLOT, 32S.  Not RELATIVE: for a relocatable module the
# stock linker panics on it (elf_relocaddr() expects another kind of
# file; found by the first run of this fuzzer), and not IRELATIVE, which
# calls into the module.
RELA_TYPES = (0, 1, 2, 4, 6, 7, 11)
R_64, R_GLOB_DAT, R_JMP_SLOT = 1, 6, 7
# The same for arm64 (sys/arm64/arm64/elf_machdep.c): NONE, ABS64, GLOB_DAT,
# JUMP_SLOT, and RELATIVE, which is what the pointers of a shared object to
# itself are: the address in the file, with no symbol.
RELA_TYPES_ARM64 = (0, 257, 1025, 1026, 1027)
R_ABS64, R_RELATIVE = 257, 1027
# The sections the kernel's linker loads, when they are SHF_ALLOC and not
# empty (SHT_X86_64_UNWIND, SHT_INIT_ARRAY, SHT_FINI_ARRAY).
LOADED_TYPES = (elf.SHT_PROGBITS, elf.SHT_NOBITS, 0x70000001, 14, 15)
HOOKS = ("pre_patch", "post_patch", "pre_unpatch", "post_unpatch")
# (kind, field) ignored by the kernel side; (kind, offset, size) of padding.
# Bit 0 of a set's flags makes it a cumulative set, which is enabled like
# any other when it is the only one, as the mutants are.  Bit 1 has it
# switched thread by thread: the same result, or (without room for stubs
# in the module) a load that is refused.
IGNORED_FIELDS = (("set", "flags"), ("func", "flags"), ("reloc", "flags"))
PADDING = (("info", 4, 4), ("set", 28, 4))
COUNTS = (("info", "sets_count"), ("info", "relocs_count"),
          ("set", "funcs_count"))
INTERESTING = (0, 1, 2, 3, 4, 5, 6, 8, 16, 19, 20, 21, 24, 31, 32, 33, 63,
               64, 65, 80, 255, 256, 257, 4095, 4096, 4097, 0x7FFF, 0x8000,
               0xFFFF, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 1 << 32,
               (1 << 58) + 1, (1 << 59) + 1, (1 << 61) + 1,
               0x7FFFFFFFFFFFFFFF, 1 << 63, 0xFFFFFFFF80000000,
               0xFFFFFFFFFFFFFFF8, 0xFFFFFFFFFFFFFFFF)
STRING_BYTES = (0, 0x20, 0x25, 0x2E, 0x2F, 0x41, 0x5F, 0x7F, 0x80, 0xFF)


class Seed:
    """What can be changed in a module, as file offsets."""

    def __init__(self, path):
        with open(path, "rb") as fh:
            self.data = fh.read()
        ef = elf.ElfFile(path)
        pm = module.PatchModule(path)
        try:
            self._scan(ef, pm)
        finally:
            ef.close()
            pm.elf.close()

    def _scan(self, ef, pm):
        # A shared object: relocations and symbols have addresses in the
        # place of offsets in a section, and the relocations of all
        # sections are together and name the symbols of .dynsym.  Of a
        # section whose contents are at file offset O, self.base[O] is
        # what its offsets start from.
        self.linked = ef.e_type == elf.ET_DYN
        self.room = module.stub_room(ef.e_machine)
        self.base = {s.offset: s.addr if self.linked else 0
                     for s in ef.sections if s.type == elf.SHT_PROGBITS and
                     s.size}
        self.rela_types = RELA_TYPES_ARM64 if self.linked else RELA_TYPES
        symtab = ef.dynsym if self.linked else ef.symtab
        symbols = ef.dynsymbols if self.linked else ef.symbols
        self.nsections = len(ef.sections)
        self.records = [(s.name, s.offset, s.size) for s in ef.sections
                        if s.name in RECORD_SECTIONS and
                        s.type == elf.SHT_PROGBITS and s.size]
        # Relocations of the record sections: (file offset of the entry,
        # (offset, size) of the section it applies to).
        self.relas = []
        covered = set()
        for off, target, r_off in self._relocations(ef, RECORD_SECTIONS):
            self.relas.append((off, (target.offset, target.size)))
            covered.add(target.offset + r_off)
        self.covered = covered          # fields a relocation overwrites
        # The records of probe sites and their relocations; those of the
        # probe itself stay as they are where sdt could read them (see
        # m_site).
        self.sites = [(s.offset, s.size) for s in ef.sections
                      if s.name in SITE_SECTIONS and
                      s.type == elf.SHT_PROGBITS and s.size]
        self.own_sites = {s.offset for s in ef.sections
                          if s.name == OWN_SITE_SECTION}
        self.site_relas = []
        for off, target, r_off in self._relocations(ef, SITE_SECTIONS):
            if r_off % SITE_SIZE != SITE_PROBE or \
                    target.offset in self.own_sites:
                self.site_relas.append((off, (target.offset, target.size)))
        self.rela_bytes = set()         # file offsets of those entries
        for off, _target in self.relas:
            self.rela_bytes.update(range(off, off + RELA_SIZE))
        # For the 'r' kind: the symbols as (section, value, weak), the
        # sizes of the sections the kernel loads (None for another: a
        # symbol of it keeps the value the file gives it), where the
        # functions start, and the pointers that must lead there as
        # (file offset, may be NULL).
        self.symbols = [(s.shndx, s.value, s.bind == elf.STB_WEAK)
                        for s in symbols]
        self.sizes = [s.size if s.is_alloc and s.size and
                      s.type in LOADED_TYPES else None
                      for s in ef.sections]
        self.starts = {(s.shndx, s.value) for s in ef.symbols
                       if s.type == elf.STT_FUNC and
                       0 < s.shndx < len(ef.sections)}
        # A shared object is loaded in one piece, from address 0 to the
        # end of its last section.
        self.image = max([s.addr + s.size for s in ef.sections
                          if s.is_alloc] or [0])
        self.code = []
        # A hook for a module is looked at only when its list is read as
        # far as its record: with the set names up to there as they are.
        # reached: place of the hook -> the relocation entries of those.
        entry = {}
        for off, (toff, _tsize) in self.relas:
            entry[self.place(self.data, off, toff)] = off
        self.reached = {}
        names = {"objhook": [], "objcheck": []}
        for kind, sec, off in pm.spans:
            f = module.LAYOUT[kind][1]
            if kind == "func":
                self.code.append((sec.offset + off + f["new_addr"], False))
            elif kind == "set":
                self.code += [(sec.offset + off + f[h], True) for h in HOOKS]
            elif kind in names:
                names[kind].append(entry[sec.offset + off + f["set"]])
                for h in (module.OBJHOOK_NAMES if kind == "objhook" else
                          module.OBJCHECK_NAMES):
                    self.code.append((sec.offset + off + f[h], True))
                    self.reached[self.code[-1][0]] = list(names[kind])
        # The hooks that are there: the relocation entry of each.
        self.hook_relas = [entry[place] for place, hook in self.code
                           if hook and place in entry]
        self.symoff = symtab.offset
        self.nsyms = symtab.size // SYM_SIZE
        self.marked = [s.index for s in symbols
                       if s.shndx == module.SHN_FREEBSD_KPATCH]
        self.undefined = [s.index for s in symbols
                          if s.index and s.shndx == elf.SHN_UNDEF]
        # Symbols whose address the patch keeps in data of its own, the
        # parent of a sysctl that it adds for one: the kernel's linker
        # follows that before it asks the kernel side anything.
        self.in_data = {
            struct.unpack_from("<Q", self.data, off + 8)[0] >> 32
            for off, _target, _r_off in self._relocations(ef, [
                s.name for s in ef.sections if s.is_alloc and
                s.flags & elf.SHF_WRITE and s.name not in RECORD_SECTIONS +
                SITE_SECTIONS and not s.name.startswith(".got")])}
        self.info_sym = [s.index for s in symbols
                         if s.name == module.METADATA_SYMBOL][0]
        self.stubs_sym = ([s.index for s in symbols
                           if s.name == module.STUBS_SYMBOL] or [None])[0]
        # The records themselves: fields by name.
        self.fields = {}                # (kind, field) -> [file offset]
        self.ignored = []               # (file offset, size)
        self.build_id = None            # (offset of the length, of the id)
        for kind, sec, off in pm.spans:
            base = sec.offset + off
            for name, foff in module.LAYOUT[kind][1].items():
                self.fields.setdefault((kind, name), []).append(base + foff)
            for k, name in IGNORED_FIELDS:
                if k == kind:
                    self.ignored.append(
                        (base + module.LAYOUT[kind][1][name], 4))
            for k, poff, psize in PADDING:
                if k == kind:
                    self.ignored.append((base + poff, psize))
            if kind == "info":
                f = module.LAYOUT["info"][1]
                self.build_id = (base + f["build_id_len"],
                                 base + f["build_id"])
                # The bytes after the build-id are not compared.
                used = len(pm.build_id)
                self.ignored.append((base + f["build_id"] + used,
                                     module.BUILD_ID_MAX - used))
        # Strings the records point to: (file offset, length without NUL).
        self.strings = []
        for kind, sec, off in pm.spans:
            for name in ("name", "old_sym", "old_obj", "sym", "obj", "set",
                         "old"):
                foff = module.LAYOUT[kind][1].get(name)
                if foff is None or pm._rela(sec, off + foff) is None:
                    continue
                tsec, toff = pm._ptr(sec, off + foff)
                s = elf.cstring_at(tsec.data, toff)
                if s is not None and tsec.type == elf.SHT_PROGBITS:
                    span = (tsec.offset + toff, len(s))
                    if span not in self.strings:
                        self.strings.append(span)
        self.nrelocs = len(pm.relocs)

    def _relocations(self, ef, names):
        """The relocations of the sections of these names: (file offset
        of the entry, the section, the offset in it)."""
        targets = [s for s in ef.sections if s.name in names and s.size]
        for s in ef.sections:
            if s.type != elf.SHT_RELA:
                continue
            for i in range(s.size // RELA_SIZE):
                off = s.offset + i * RELA_SIZE
                r_off, = struct.unpack_from("<Q", self.data, off)
                for t in targets:
                    if t.addr <= r_off < t.addr + t.size \
                            if self.linked else s.info == t.index:
                        yield off, t, r_off - (t.addr if self.linked else 0)

    def place(self, buf, off, toff):
        """The file offset of what the relocation entry at off writes in
        the section whose contents are at toff."""
        return toff + struct.unpack_from("<Q", buf, off)[0] - self.base[toff]

    def sym(self, index, field):
        return self.symoff + index * SYM_SIZE + field

    def unread(self):
        """The file offsets where a change leaves the patch what it was:
        the ignored fields, and the records of probe sites with their
        relocations."""
        spans = list(self.ignored) + list(self.sites)
        spans += [(off, RELA_SIZE) for off, _target in self.site_relas]
        out = set()
        for off, size in spans:
            out.update(range(off, off + size))
        return out


def _value(rng, old, bits):
    mask = (1 << bits) - 1
    pick = rng.randrange(6)
    if pick == 0:
        v = old + rng.choice((-1, 1))
    elif pick == 1:
        v = old ^ (1 << rng.randrange(bits))
    elif pick == 2:
        v = rng.getrandbits(bits)
    else:
        v = rng.choice(INTERESTING)
    v &= mask
    return v if v != old else (old + 1) & mask


def _put(buf, off, bits, value):
    fmt = {8: "<B", 16: "<H", 32: "<I", 64: "<Q"}[bits]
    struct.pack_into(fmt, buf, off, value)


def _get(buf, off, bits):
    fmt = {8: "<B", 16: "<H", 32: "<I", 64: "<Q"}[bits]
    return struct.unpack_from(fmt, buf, off)[0]


def _set(buf, off, bits, rng, what):
    old = _get(buf, off, bits)
    new = _value(rng, old, bits)
    _put(buf, off, bits, new)
    return "%s %#x -> %#x" % (what, old, new)


# Each mutation changes buf and returns a description, or None when the
# module has nothing of that kind.

def m_field(seed, buf, rng):
    name, soff, size = rng.choice(seed.records)
    bits = rng.choice((32, 64))
    step = bits // 8
    places = [o for o in range(soff, soff + size - step + 1, step)]
    free = [o for o in places if o & ~7 not in seed.covered]
    off = rng.choice(free if free and rng.randrange(4) else places)
    return _set(buf, off, bits, rng, "%s+%#x (%d bits)" % (name, off - soff,
                                                           bits))


def m_count(seed, buf, rng):
    kind, name = rng.choice(COUNTS)
    offs = seed.fields.get((kind, name))
    if not offs:
        return None
    return _set(buf, rng.choice(offs), 64, rng, name)


def m_flags(seed, buf, rng):
    off, size = rng.choice(seed.ignored)
    if size not in (1, 2, 4, 8):
        off, size = off + rng.randrange(size), 1
    return _set(buf, off, size * 8, rng, "ignored field at %#x" % off)


def m_buildid(seed, buf, rng):
    len_off, id_off = seed.build_id
    if rng.randrange(2):
        return _set(buf, len_off, 64, rng, "build-id length")
    off = id_off + rng.randrange(module.BUILD_ID_MAX)
    return _set(buf, off, 8, rng, "build-id byte %d" % (off - id_off))


def m_addend(seed, buf, rng):
    if not seed.relas:
        return None
    off, _target = rng.choice(seed.relas)
    old, = struct.unpack_from("<q", buf, off + 16)
    pick = rng.randrange(4)
    if pick == 0:
        new = old + rng.choice((-64, -32, -24, -8, -1, 1, 8, 24, 32, 64))
    elif pick == 1:
        new = rng.randrange(-0x4000, 0x4000)
    else:
        new = rng.choice(INTERESTING)
        if new >= 1 << 63:
            new -= 1 << 64
    if new == old:
        new += 1
    struct.pack_into("<q", buf, off + 16, new)
    return "relocation at %#x: addend %d -> %d" % (off, old, new)


def m_symbol(seed, buf, rng):
    if not seed.relas or seed.nsyms < 2:
        return None
    off, _target = rng.choice(seed.relas)
    info, = struct.unpack_from("<Q", buf, off + 8)
    old = info >> 32
    new = rng.randrange(seed.nsyms)
    if new == old:
        new = (new + 1) % seed.nsyms
    struct.pack_into("<Q", buf, off + 8, new << 32 | info & 0xFFFFFFFF)
    return "relocation at %#x: symbol %d -> %d" % (off, old, new)


def m_offset(seed, buf, rng):
    if not seed.relas:
        return None
    off, (toff, tsize) = rng.choice(seed.relas)
    old = seed.place(buf, off, toff) - toff
    new = rng.randrange(tsize // 8) * 8
    if new == old:
        new = (new + 8) % (tsize // 8 * 8)
    struct.pack_into("<Q", buf, off, seed.base[toff] + new)
    return "relocation at %#x: offset %#x -> %#x" % (off, old, new)


def m_type(seed, buf, rng):
    if not seed.relas:
        return None
    off, _target = rng.choice(seed.relas)
    info, = struct.unpack_from("<Q", buf, off + 8)
    old = info & 0xFFFFFFFF
    new = rng.choice([t for t in seed.rela_types if t != old])
    struct.pack_into("<Q", buf, off + 8, info & ~0xFFFFFFFF | new)
    return "relocation at %#x: type %d -> %d" % (off, old, new)


def m_hook(seed, buf, rng):
    """A hook that takes its address from a marked symbol: something of
    the kernel, or of a module the patch changes, which gives 0 (no
    hook) until that module is loaded."""
    if not seed.hook_relas or not seed.marked:
        return None
    off = rng.choice(seed.hook_relas)
    info, = struct.unpack_from("<Q", buf, off + 8)
    old = info >> 32
    new = rng.choice(seed.marked)
    if new == old:
        return None
    if seed.linked:
        # What was there names no symbol, but an address.
        struct.pack_into("<QQ", buf, off + 8, new << 32 | R_ABS64, 0)
    else:
        struct.pack_into("<Q", buf, off + 8, new << 32 | info & 0xFFFFFFFF)
    return "relocation at %#x: symbol %d -> %d (a hook, marked)" % (
        off, old, new)


def m_marked(seed, buf, rng):
    if not seed.marked:
        return None
    index = rng.choice(seed.marked)
    if rng.randrange(4) == 0:
        _put(buf, seed.sym(index, SYM_SHNDX), 16, elf.SHN_UNDEF)
        return "symbol %d: mark removed" % index
    off = seed.sym(index, SYM_VALUE)
    old = _get(buf, off, 64)
    new = rng.choice((0, 1, seed.nrelocs - 1, seed.nrelocs,
                      seed.nrelocs + 1, 4096, 4097, 1 << 32, 1 << 63,
                      (1 << 64) - 1, rng.getrandbits(64)))
    if new == old:
        new = old + 1
    new = _no_other(seed, index, new)
    _put(buf, off, 64, new)
    return "symbol %d: reloc index %d -> %d" % (index, old, new)


def _no_other(seed, index, new):
    """The reloc index new for the symbol, or for one that data of the
    patch point to one that there is not.  With another symbol's the
    patch is a sound one whose author has written the wrong name into it:
    the kernel side cannot tell, and the kernel goes where that leads
    (a sysctl whose parent was a number of cc_dctcp.ko: a panic in
    sysctl_register_oid(), as with any module like that)."""
    return seed.nrelocs if index in seed.in_data and new < seed.nrelocs \
        else new


def m_mark(seed, buf, rng):
    if not seed.undefined:
        return None
    index = rng.choice(seed.undefined)
    new = _no_other(seed, index, rng.choice(
        (0, 1, seed.nrelocs, 4096, (1 << 64) - 1)))
    _put(buf, seed.sym(index, SYM_SHNDX), 16, module.SHN_FREEBSD_KPATCH)
    _put(buf, seed.sym(index, SYM_VALUE), 64, new)
    return "symbol %d: marked, reloc index %d" % (index, new)


def m_info(seed, buf, rng):
    index = seed.info_sym
    pick = rng.randrange(4)
    if pick == 0:
        off = seed.sym(index, SYM_VALUE)
        old = _get(buf, off, 64)
        new = rng.choice((1, 4, 8, 16, 48, 72, 79, 80, 81, 4096, 1 << 32,
                          1 << 47, 1 << 63, 0xFFFFFFFF80000000,
                          (1 << 64) - 80, (1 << 64) - 8, (1 << 64) - 1,
                          rng.getrandbits(64), rng.randrange(1, 256)))
        _put(buf, off, 64, new)
        return "%s: value %#x -> %#x" % (module.METADATA_SYMBOL, old, new)
    if pick == 1:
        return _set(buf, seed.sym(index, SYM_SIZE_OFF), 64, rng,
                    "%s: size" % module.METADATA_SYMBOL)
    if pick == 2:
        off = seed.sym(index, SYM_SHNDX)
        old = _get(buf, off, 16)
        new = rng.randrange(1, seed.nsections)
        if new == old:
            new = new % (seed.nsections - 1) + 1
        _put(buf, off, 16, new)
        return "%s: section %d -> %d" % (module.METADATA_SYMBOL, old, new)
    off = seed.sym(index, SYM_INFO)
    old = _get(buf, off, 8)
    new = rng.choice([v for v in (0x00, 0x01, 0x02, 0x10, 0x11, 0x12, 0x21)
                      if v != old])
    _put(buf, off, 8, new)
    return "%s: st_info %#x -> %#x" % (module.METADATA_SYMBOL, old, new)


def m_stubs(seed, buf, rng):
    index = seed.stubs_sym
    if index is None:
        return None
    name = module.STUBS_SYMBOL
    pick = rng.randrange(4)
    if pick == 0:
        off = seed.sym(index, SYM_SIZE_OFF)
        old = _get(buf, off, 64)
        new = rng.choice([v for v in (
            0, 1, seed.room - 1, seed.room,
            old - seed.room, old - 1, old + 1, old + seed.room,
            4096, 1 << 32, 1 << 63, (1 << 64) - 1, rng.getrandbits(64))
            if 0 <= v != old])
        _put(buf, off, 64, new)
        return "%s: size %#x -> %#x" % (name, old, new)
    if pick == 1:
        off = seed.sym(index, SYM_VALUE)
        old = _get(buf, off, 64)
        new = rng.choice([v for v in (
            old + 1, old + 8, old + seed.room, 4096, 1 << 32, 1 << 47,
            1 << 63, 0xFFFFFFFF80000000, (1 << 64) - seed.room,
            (1 << 64) - 1, rng.getrandbits(64)) if v != old])
        _put(buf, off, 64, new)
        return "%s: value %#x -> %#x" % (name, old, new)
    if pick == 2:
        off = seed.sym(index, SYM_SHNDX)
        old = _get(buf, off, 16)
        new = rng.randrange(1, seed.nsections)
        if new == old:
            new = new % (seed.nsections - 1) + 1
        _put(buf, off, 16, new)
        return "%s: section %d -> %d" % (name, old, new)
    off = seed.sym(index, SYM_INFO)
    old = _get(buf, off, 8)
    new = rng.choice([v for v in (0x00, 0x01, 0x02, 0x10, 0x11, 0x12, 0x21)
                      if v != old])
    _put(buf, off, 8, new)
    return "%s: st_info %#x -> %#x" % (name, old, new)


def m_string(seed, buf, rng):
    if not seed.strings:
        return None
    off, length = rng.choice(seed.strings)
    pos = rng.choice((0, length - 1, length, rng.randrange(length + 1)))
    old = buf[off + pos]
    new = rng.choice([b for b in STRING_BYTES + (old ^ 0x20, old ^ 1)
                      if b != old])
    buf[off + pos] = new
    return "string at %#x: byte %d %#x -> %#x" % (off, pos, old, new)


def m_site(seed, buf, rng):
    """A record of a DTrace SDT probe site of the new code, when the
    module carries such (set_sdt_tracepoint_set): a relocation of the
    site's address or of where its jump leads (another addend, symbol,
    place or type), or the word of the record that no relocation writes.
    Such a mutant is one to enable: the kernel side reads the records in
    every stop, writes a site only where the compiled nop still is in
    the code of the patch, and only for a probe that is enabled, which
    none is in that run (sdt, which trusts these records as the stock
    linker trusts a module, is not loaded there).  No relocation is
    moved onto the probe of a record, and that of the probe stays: the
    kernel side only compares that pointer, yet the record is left such
    that another reader could follow it.  In the set that only the kernel
    side reads (OWN_SITE_SECTION) the probe is damaged like the rest."""
    if not seed.sites:
        return None
    pick = rng.randrange(8)
    if pick == 0 or not seed.site_relas:
        soff, size = rng.choice(seed.sites)
        off = soff + rng.randrange(size // SITE_SIZE) * SITE_SIZE + \
            SITE_ENTRY
        return _set(buf, off, 64, rng, "probe site: list entry at %#x" %
                    (off - soff))
    rela = rng.choice(seed.site_relas)
    saved = seed.relas
    seed.relas = [rela]
    try:
        if pick < 4:
            what = m_addend(seed, buf, rng)
        elif pick < 6:
            what = m_symbol(seed, buf, rng)
        elif pick < 7:
            what = m_type(seed, buf, rng)
        else:
            off, (toff, tsize) = rela
            old = seed.place(buf, off, toff) - toff
            places = [o for o in range(0, tsize, 8)
                      if o != old and (o % SITE_SIZE != SITE_PROBE or
                                       toff in seed.own_sites)]
            new = rng.choice(places)
            struct.pack_into("<Q", buf, off, seed.base[toff] + new)
            what = "relocation at %#x: offset %#x -> %#x" % (off, old, new)
    finally:
        seed.relas = saved
    return "probe site: " + what


# Mutations and their weights.
MUTATIONS = ((m_field, 5), (m_count, 3), (m_flags, 5), (m_buildid, 1),
             (m_addend, 4), (m_symbol, 3), (m_offset, 2), (m_type, 2),
             (m_marked, 2), (m_mark, 1), (m_info, 3), (m_string, 4),
             (m_stubs, 3), (m_site, 6), (m_hook, 1))


def _pointers(seed, buf):
    """With only relocations changed: does a replacement or a hook of buf
    point to something else than the start of a function?  'r' only when
    that is certain: a place written by one whole 64-bit relocation, or by
    none, a target inside its section, and for a hook for a module the
    list read as far as its record.  'k' when a hook takes the address of
    a marked symbol and nothing else was changed: 0, which is no hook,
    while the module that has the symbol is not loaded, and an address
    outside the patch from then on.  The kernel side must refuse such a
    mutant when the module is loaded, and keep the module out when the
    patch is.  None otherwise."""
    relas = []                          # (file offset of the place, ...)
    changed = 0
    for off, (toff, _tsize) in seed.relas:
        info, addend = struct.unpack_from("<Qq", buf, off + 8)
        relas.append((seed.place(buf, off, toff), info >> 32,
                      info & 0xFFFFFFFF, addend))
        changed += buf[off:off + RELA_SIZE] != seed.data[off:off + RELA_SIZE]
    marked = False
    for place, hook in seed.code:
        if any(buf[o:o + RELA_SIZE] != seed.data[o:o + RELA_SIZE]
               for o in seed.reached.get(place, ())):
            continue                    # perhaps not read at all
        near = [r for r in relas if abs(r[0] - place) < 8]
        if not near:
            # NULL (or whatever the file holds): fine for a hook only.
            if not hook or any(buf[place:place + 8]):
                return "r"
            continue
        at, sym, rtype, addend = near[0]
        if seed.linked:
            if len(near) > 1 or at != place:
                continue
            if rtype == R_RELATIVE:
                shndx, value, weak = None, 0, False
            elif rtype == R_ABS64 and 0 < sym < len(seed.symbols):
                shndx, value, weak = seed.symbols[sym]
            else:
                continue
            if shndx == module.SHN_FREEBSD_KPATCH:
                if not hook or addend:
                    return "r"
                marked = True
            elif shndx == elf.SHN_UNDEF:
                if not weak:
                    return "r"
            elif 0 <= value + addend < seed.image and \
                    value + addend not in {v for _s, v in seed.starts}:
                return "r"
            continue
        if len(near) > 1 or at != place or \
                rtype not in (R_64, R_GLOB_DAT, R_JMP_SLOT):
            continue
        shndx, value, weak = seed.symbols[sym]
        if rtype != R_64:
            addend = 0
        if shndx == module.SHN_FREEBSD_KPATCH:
            # An address of the kernel or of a module, or 0.
            if not hook or addend:
                return "r"
            marked = True
        elif shndx == elf.SHN_UNDEF:
            # A kernel address, or none at all; 0 for a weak symbol
            # that nothing defines.
            if not weak:
                return "r"
        elif shndx >= len(seed.sizes) or seed.sizes[shndx] is None:
            # Not loaded: the value of the file, which is no address of
            # the kernel.  0 is no hook.
            value += addend
            if (not hook or value) and 0 <= value < 1 << 47:
                return "r"
        else:
            value += addend
            if 0 <= value < seed.sizes[shndx] and \
                    (shndx, value) not in seed.starts:
                return "r"
    return "k" if marked and changed == 1 else None


def classify(seed, buf):
    """'e' when buf differs from the module only in what the kernel side
    ignores (Seed.unread()), 'r' when it must be refused and 'k' when it
    must be refused once everything it names is loaded (see _pointers),
    'l' otherwise."""
    ignored = seed.unread()
    orig = seed.data
    diff = [i for i in range(len(orig)) if buf[i] != orig[i]]
    if all(i in ignored for i in diff):
        return "e"
    if all(i in seed.rela_bytes for i in diff):
        return _pointers(seed, buf) or "l"
    return "l"


def mutants(seed, count, rng):
    """Yield (kind, description, bytes): count distinct mutants."""
    funcs = [m for m, w in MUTATIONS for _ in range(w)]
    seen = {seed.data}
    made = tries = 0
    while made < count:
        tries += 1
        if tries > count * 50 + 1000:
            raise RuntimeError("cannot make %d distinct mutants" % count)
        buf = bytearray(seed.data)
        what = []
        first = rng.choice(funcs)
        # A second change usually of the same kind: two different ones
        # mostly fail at the first check.
        todo = [first]
        if rng.randrange(4) == 0:
            todo.append(first if rng.randrange(3) else rng.choice(funcs))
        for m in todo:
            d = m(seed, buf, rng)
            if d is not None:
                what.append(d)
        out = bytes(buf)
        if not what or out in seen:
            continue
        seen.add(out)
        made += 1
        yield classify(seed, out), "; ".join(what), out


def write_mutants(path, outdir, count, seed_value):
    """Write count mutants of path and the index; returns its lines."""
    seed = Seed(path)
    rng = random.Random(seed_value)
    os.makedirs(outdir, exist_ok=True)
    lines = []
    for n, (kind, what, data) in enumerate(mutants(seed, count, rng), 1):
        name = "%s%04d.ko" % (kind, n)
        with open(os.path.join(outdir, name), "wb") as fh:
            fh.write(data)
        lines.append("%s %s %s" % (name, kind, what))
    with open(os.path.join(outdir, "index"), "w") as fh:
        fh.write("".join(line + "\n" for line in lines))
    return lines


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--count", type=int, default=200)
    p.add_argument("module", help="a finished patch module (.ko)")
    p.add_argument("outdir")
    a = p.parse_args(argv)
    try:
        lines = write_mutants(a.module, a.outdir, a.count, a.seed)
    except (OSError, elf.ElfError, module.ModuleError) as e:
        sys.exit("fuzzmod.py: %s" % e)
    kinds = [line.split()[1] for line in lines]
    print("fuzzmod.py: %s: %d mutants in %s (seed %d), %d of them to enable,"
          " %d to be refused, %d once their module is loaded" % (
              os.path.basename(a.module), len(lines), a.outdir, a.seed,
              kinds.count("e"), kinds.count("r"), kinds.count("k")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
