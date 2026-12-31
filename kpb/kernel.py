"""kernel.py — kernel image inspection: build-id, compiler, symbol positions (kpatch-build)

Mirrors the symbol resolution rules of the kernel side of the live-patching
subsystem (sys/kern/kern_kpatch.c, kpatch_resolve(), in the upstream branch;
kernel/sys/kern/kern_livepatch.c here uses the same rules):

  * the kernel walks its full symbol table (as loaded by loader(8)) in order;
  * every symbol with a matching name and st_value != 0 counts, whatever its
    type (function, object, ...);
  * "sympos" is the zero-based index among those matches.

buildpatch(8) from the upstream branch counts only STT_FUNC symbols, so for
names shared by a function and a variable the two counts disagree.  This
module computes the position the kernel will actually use.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import glob
import os
import re
import struct
import zlib

from . import a64, elf, x86
from .diff import SDT_TRACEPOINT_SET, SDT_TRACEPOINT_SIZE
from .module import SET_ENDS

AMD64_JMP_LEN = 5
AMD64_PUSH_RBP = 0x55
# Kernel sides and their rules for a target function:
#   kpatch      gsoc-livepatch branch: int3 first, then 'push %rbp' is
#               emulated, so more than 5 bytes and 'push %rbp' first;
#   kpatch-jmp  D59491 (branch kpatch-backup): a jmp written while every
#               CPU waits, so more than 5 bytes;
#   livepatch   kernel/ of this repository: at least 5 bytes.
SIDES = ("kpatch", "kpatch-jmp", "livepatch")
# Functions of the kernel that kernel/ refuses by name: an NMI or a
# machine check runs them before it can be held back for a switch
# (livepatch_md_untouchable() in kernel/sys/amd64/amd64/livepatch_machdep.c
# has the same list).  Three of them only ask; the bodies they have in
# FreeBSD's sources are trap1(), nmi_handle_intr1() and mca_intr1(), which
# can be patched (kernel/patches/).
NMI_PATH = ("trap", "trap_fred_k", "trap_fred_u", "nmi_handle_intr",
            "mca_intr")
# And on arm64 those that write the kernel's text: the switch itself calls
# them (the same function in kernel/sys/arm64/arm64/livepatch_machdep.c).
SWITCH_PATH_ARM64 = ("arm64_get_writable_addr", "pmap_klookup",
                     "arm64_dic_idc_icache_sync_range",
                     "arm64_idc_aliasing_icache_sync_range",
                     "arm64_aliasing_icache_sync_range")
# The way of a request to enable a patch, from the entry of the system call
# (amd64, arm64) to the handler of kern.patch.NAME.enable: the thread that
# asks is in all of them.
REQUEST_PATH = ("amd64_syscall", "do_el0_sync", "userland_sysctl",
                "sysctl_root", "sysctl_root_handler_locked")

# What ld defines itself, as a local symbol, when it links a module as a
# shared object (arm64).
LINKER_SYMBOLS = ("_DYNAMIC", "_GLOBAL_OFFSET_TABLE_")

# What stands for the module itself in the code of a module: the linker of
# the kernel gives it the struct linker_file of the file it is in
# (kern_linker.c; THIS_MODULE of LinuxKPI).
THIS_FILE = "__this_linker_file"


class KernelError(Exception):
    pass


def insns_of(ef):
    """What reads the instructions of an ELF file: x86 or a64."""
    return a64 if ef.e_machine == elf.EM_AARCH64 else x86


def problems_arm64(sym, code, far=False):
    """KernelImage.problems() for an arm64 kernel, or for a module (far):
    kernel/ is the only kernel side there.  No NMI or machine check runs
    code while the CPUs are stopped."""
    problems = []
    need = a64.entry_len(code if code and len(code) >= a64.INSN else b"",
                         far)
    if sym.size < need:
        problems.append(("small", "too small (%d bytes, need %d)" %
                         (sym.size, need)))
    elif code is None:
        problems.append(("no-code", "code bytes not found in image"))
    else:
        why = a64.entry_problem(code)
        if why:
            problems.append(("entry", why))
    if sym.name.startswith("livepatch_"):
        problems.append(("protected", "livepatch_* functions are "
                         "protected by the kernel"))
    if sym.name in SWITCH_PATH_ARM64 and not far:
        problems.append(("protected", "the switch of a live patch itself "
                         "calls it"))
    return problems


# The function of kernel/ that sums up a module's code and data
# (livepatch_md_module_sum() of the two livepatch_machdep.c); without it
# the kernel sums up the code alone.
_HAS_SUM = "livepatch_md_module_sum"
# The sections of a relocatable module that the kernel loads.
LOADED = (elf.SHT_PROGBITS, elf.SHT_NOBITS, elf.SHT_INIT_ARRAY,
          elf.SHT_FINI_ARRAY, elf.SHT_X86_64_UNWIND)
# No module has more in memory than this: the kernel has 2 GB for its
# code and for all of them.
MODULE_ROOM = 1 << 30


def comment_strings(ef):
    """The strings of the .comment section of an ELF file, each once, in
    their order: the compiler's ident, the linker's."""
    sec = ef.section(".comment")
    if sec is None:
        return []
    seen = []
    for p in bytes(sec.data).split(b"\0"):
        s = p.decode("utf-8", "replace").strip()
        if s and s not in seen:
            seen.append(s)
    return seen


class KernelImage:
    def __init__(self, path):
        self.path = path
        self.elf = elf.ElfFile(path)
        if self.elf.e_type not in (elf.ET_EXEC, elf.ET_DYN):
            raise KernelError("%s: not a linked kernel image" % path)
        if self.elf.symtab is None:
            raise KernelError("%s: no .symtab; static symbols cannot be "
                              "resolved (was the kernel stripped?)" % path)
        self.insns = insns_of(self.elf)
        self._by_name = {}
        for sym in self.elf.symbols:
            if sym.name and sym.value != 0:
                self._by_name.setdefault(sym.name, []).append(sym)

    # -- identity ------------------------------------------------------------

    @property
    def build_id(self):
        for name, ntype, desc in self.elf.notes():
            if name == b"GNU" and ntype == elf.NT_GNU_BUILD_ID:
                return desc
        return None

    @property
    def build_id_hex(self):
        bid = self.build_id
        return bid.hex() if bid else None

    @property
    def compiler_ids(self):
        """Strings from .comment, e.g. 'FreeBSD clang version 19.1.7 (...)'."""
        return comment_strings(self.elf)

    @staticmethod
    def ident_version(s):
        """(compiler, version) of a string of .comment; None for one that
        names no compiler (the linker's)."""
        m = re.search(r"clang version (\d+\.\d+\.\d+)", s)
        if m:
            return ("clang", m.group(1))
        m = re.search(r"GCC: \(.*\) (\d+\.\d+\.\d+)", s)
        if m:
            return ("gcc", m.group(1))
        return None

    def compiler_versions(self):
        return {v for v in map(self.ident_version, self.compiler_ids) if v}

    # -- symbols -------------------------------------------------------------

    def matches(self, name):
        """All symbols the kernel counts for this name, in kernel order."""
        return self._by_name.get(name, [])

    def set_end(self, name):
        """(sympos, Symbol) of the start or the end of a linker set of the
        kernel (SET_FOREACH()); None for another name, and for a set that
        the kernel does not have."""
        if not name.startswith(SET_ENDS) or not self.matches(name):
            return None
        return self.find(name)

    def find(self, name, srcfile=None, want_local=None):
        """Locate the symbol that a patch means.

        Returns (sympos, Symbol).  For local symbols srcfile (basename of the
        C file, as recorded in STT_FILE) disambiguates between homonyms.
        Raises KernelError when nothing or more than one candidate matches.
        """
        cands = self.matches(name)
        if not cands:
            raise KernelError("symbol '%s' not found in %s" % (name,
                                                                self.path))
        picked = []
        for pos, sym in enumerate(cands):
            if want_local is True and not sym.local:
                continue
            if want_local is False and sym.local:
                continue
            if sym.local and srcfile and sym.file != srcfile:
                continue
            picked.append((pos, sym))
        if not picked:
            where = ", ".join("%s:%s" % (s.file or "?",
                                         "local" if s.local else "global")
                              for s in cands)
            raise KernelError("symbol '%s' (file %s) not found; candidates: "
                              "%s" % (name, srcfile or "-", where))
        if len(picked) > 1:
            where = ", ".join("#%d %s" % (p, s.file or "?") for p, s in picked)
            raise KernelError("symbol '%s' is ambiguous: %s" % (name, where))
        return picked[0]

    def is_ambiguous(self, name):
        return len(self.matches(name)) > 1

    @staticmethod
    def file_of(sym):
        """The source file of a static symbol; None for a global one."""
        return sym.file if sym.local else None

    @property
    def sides(self):
        """The kernel sides (SIDES) there are for the kernel's machine."""
        return SIDES if self.insns is x86 else ("livepatch",)

    @property
    def live_patch_side(self):
        """Which kernel side the image contains.

        'livepatch': kernel/ of this repository (options LIVEPATCH);
        'kpatch': the upstream branch gsoc-livepatch (int3 handler);
        'kpatch-jmp': the code of D59491 (no int3 handler); None: neither.
        """
        if self.matches("livepatch_link_lookup"):
            return "livepatch"
        if self.matches("kpatch_register"):
            if self.matches("kpatch_trap_handler"):
                return "kpatch"
            return "kpatch-jmp"
        return None

    @property
    def by_data(self):
        """Whether kernel/ in this image tells the build of a module by its
        data too (ModuleImage.func_id())."""
        return bool(self.matches(_HAS_SUM))

    def check_patchable(self, sym, side=None):
        """Return a list of problems that the kernel would reject.

        kernel/ of this repository (options LIVEPATCH) needs room for a
        5-byte jmp and refuses its own livepatch_* functions.  The upstream
        code (kpatch_func_validate() on amd64) wants the function larger
        than 5 bytes and refuses kpatch_* functions; the gsoc-livepatch
        branch also wants 'push %rbp' (0x55) first, which its int3 handler
        emulates.  That strictest rule applies unless the image shows
        another side.  side (one of SIDES) overrides what the image
        carries.
        """
        return [msg for _code, msg in self.problems(sym, side)]

    def problems(self, sym, side=None):
        """check_patchable() as (code, message) pairs.

        Codes: 'type', 'small', 'push-rbp', 'no-code', 'protected',
        'entry' (arm64: a64.entry_problem()).
        """
        if side is None:
            side = self.live_patch_side or self.sides[0]
        if side not in SIDES:
            raise ValueError("unknown kernel side %r" % side)
        problems = []
        if sym.type != elf.STT_FUNC:
            problems.append(("type", "not a function (type %d)" % sym.type))
            return problems
        if self.insns is a64:
            return problems_arm64(sym, self.code(sym))
        if side == "livepatch":
            if sym.size < AMD64_JMP_LEN:
                problems.append(("small", "too small (%d bytes, need %d)" %
                                 (sym.size, AMD64_JMP_LEN)))
            if sym.name.startswith("livepatch_"):
                problems.append(("protected", "livepatch_* functions are "
                                 "protected by the kernel"))
            if sym.name in NMI_PATH:
                problems.append(("protected", "an NMI or a machine check "
                                 "runs it before the kernel can hold them "
                                 "back for a switch"))
            return problems
        if sym.size <= AMD64_JMP_LEN:
            problems.append(("small", "too small (%d bytes, need > %d)" %
                             (sym.size, AMD64_JMP_LEN)))
        if side == "kpatch":
            head = self.elf.read_vaddr(sym.value, 1)
            if head is None:
                problems.append(("no-code", "code bytes not found in image"))
            elif head[0] != AMD64_PUSH_RBP:
                problems.append(("push-rbp", "does not start with 'push "
                                 "%%rbp' (first byte %#04x); the kernel side "
                                 "refuses such functions" % head[0]))
        if sym.name.startswith("kpatch_"):
            problems.append(("protected", "kpatch_* functions are protected "
                             "by the kernel"))
        return problems

    def code(self, sym):
        """The bytes of a function; None when the image lacks them."""
        return self.elf.read_vaddr(sym.value, sym.size)

    def per_thread_problem(self, sym):
        """Why kernel/ cannot switch the function thread by thread
        (x86.per_thread_problem()), or None."""
        code = self.code(sym)
        if code is None:
            return "code bytes not found in image"
        return self.insns.per_thread_problem(code)

    def endless(self, sym):
        """Whether a thread that is in the function stays there
        (x86.endless())."""
        code = self.code(sym)
        return code is not None and self.insns.endless(code)

    def entry_single(self, sym):
        """Whether one instruction makes room for the jump at the start
        of the function (x86.entry_single())."""
        code = self.code(sym)
        return code is not None and self.insns.entry_single(code)

    def functions(self):
        """STT_FUNC symbols with an address, in symbol table order."""
        return [s for s in self.elf.symbols
                if s.type == elf.STT_FUNC and s.value != 0 and s.name]

    def function_stats(self, side):
        """How many functions the rules of a kernel side accept.

        Returns a dict: 'functions' (symbols), 'addresses' (distinct),
        'patchable', 'problems' ({code: count}; a function can have more
        than one) and 'first_bytes' ({byte: count} of the functions that
        fail only the 'push %rbp' rule: what the compiler put there
        instead); for 'livepatch' also 'per_thread', those of the
        patchable ones that it can switch thread by thread, and
        'entry_single', those of them that start with one instruction
        which makes room for the jump (-fpatchable-function-entry=5).
        """
        funcs = self.functions()
        stats = {"side": side, "functions": len(funcs),
                 "addresses": len({s.value for s in funcs}),
                 "patchable": 0, "problems": {}, "first_bytes": {}}
        if side == "livepatch":
            stats["per_thread"] = 0
            stats["entry_single"] = 0
        for sym in funcs:
            probs = self.problems(sym, side)
            if not probs:
                stats["patchable"] += 1
                if side == "livepatch" and \
                        self.per_thread_problem(sym) is None:
                    stats["per_thread"] += 1
                    if self.entry_single(sym):
                        stats["entry_single"] += 1
            for code, _msg in probs:
                stats["problems"][code] = stats["problems"].get(code, 0) + 1
            if [c for c, _m in probs] == ["push-rbp"]:
                b = self.elf.read_vaddr(sym.value, 1)[0]
                stats["first_bytes"][b] = stats["first_bytes"].get(b, 0) + 1
        return stats


class ModuleImage:
    """A kernel module (foo.ko: a relocatable object, on arm64 a shared
    one) as the target of a patch: kernel/ of this repository patches the
    functions of a loaded module too.

    The kernel side sees the module's symbol table as the file has it:
    sympos counts the symbols with a name that the module defines, and
    func_id() is what it compares to know the build.  The build makes
    most global symbols of a module local (kmod_syms.awk) and strips the
    STT_FILE symbols; foo.ko.full and the objects next to the module tell
    which file a local symbol is from and which names were global.
    """

    def __init__(self, path, by_data=True):
        """by_data: KernelImage.by_data of the kernel it is for."""
        self.path = path
        self.name = os.path.basename(path)
        self.by_data = by_data
        self.elf = elf.ElfFile(path)
        self.insns = insns_of(self.elf)
        self.linked = self.insns is a64
        if self.elf.e_type != (elf.ET_DYN if self.linked else elf.ET_REL):
            raise KernelError("%s: not a kernel module (a %s object)" % (
                path, "shared" if self.linked else "relocatable"))
        if self.elf.symtab is None:
            raise KernelError("%s: no .symtab" % path)
        self._by_name = {}
        for sym in self._defined(self.elf):
            self._by_name.setdefault(sym.name, []).append(sym)
        self._globals = None
        self._probes = None
        self._id = {}
        self._dynrelas = None
        self._files = self._file_names()

    @staticmethod
    def _defined(ef):
        """The named symbols a module defines, in symbol table order;
        not the marks of an arm64 assembler between code and data ($x,
        $d)."""
        return [s for s in ef.symbols if s.name and
                s.shndx != elf.SHN_UNDEF and s.shndx < elf.SHN_LORESERVE and
                (s.name[0] != "$" or s.type != elf.STT_NOTYPE)]

    def _file_names(self):
        """{symbol index: source file} of the local symbols, from the
        unstripped module when there is one, else from the objects next
        to the module; None when nothing tells."""
        own = self._defined(self.elf)
        for path in (self.path + ".full", self.path):
            if not os.path.exists(path):
                continue
            ef = self.elf if path == self.path else elf.ElfFile(path)
            if not any(s.type == elf.STT_FILE for s in ef.symbols):
                continue
            syms = self._defined(ef)
            if [s.name for s in syms] != [s.name for s in own]:
                raise KernelError("%s does not have the symbols of %s; "
                                  "rebuild the module" % (path, self.path))
            return {o.index: s.file for o, s in zip(own, syms)}
        return self._files_from_objects(own)

    def _files_from_objects(self, own):
        """The same for a module built without debug data, as a port
        builds one: it has no file symbols and no foo.ko.full.  The
        linker lays the local symbols of each object down together and
        in the object's order, so the objects next to the module are
        fitted to its local symbols, one run after the other; what is
        left at the end are the global symbols the build made local, and
        in a linked module what the linker itself defines.  A
        symbol whose file comes out the same in every way of fitting
        them has that file; None when they do not fit at all."""
        def sig(s):
            return (s.name, s.size, s.type)

        runs = {}
        pattern = os.path.join(glob.escape(os.path.dirname(
            os.path.abspath(self.path))), "*.o")
        for path in sorted(glob.glob(pattern)):
            try:
                loc = [s for s in self._defined(elf.ElfFile(path))
                       if s.local]
            except elf.ElfError:
                continue
            if loc:
                runs.setdefault(tuple(sig(s) for s in loc), []).append(
                    tuple(s.file or None for s in loc))
        mine = [s for s in own if s.local]
        sigs = [sig(s) for s in mine]
        fits, left = [], dict(runs)
        budget = [4096]

        def fit(i, files):
            budget[0] -= 1
            if budget[0] < 0 or len(fits) > 16:
                return
            try:
                rest_ok = all(s.name in self._object_globals() or
                              self.linked and s.name in LINKER_SYMBOLS
                              for s in mine[i:])
            except KernelError:
                rest_ok = False
            if rest_ok:
                fits.append(files + [None] * (len(mine) - i))
            for run in sorted(left):
                if not left[run] or tuple(sigs[i:i + len(run)]) != run:
                    continue
                names = left[run]
                left[run] = names[1:]
                # Objects with the same symbols: their file only when
                # they agree on it.
                fit(i + len(run), files + [
                    f if all(n[k] == f for n in runs[run]) else None
                    for k, f in enumerate(names[0])])
                left[run] = names

        fit(0, [])
        if not fits or budget[0] < 0 or len(fits) > 16:
            return None
        return {s.index: fs[0] for s, fs in zip(mine, zip(*fits))
                if fs[0] is not None and all(f == fs[0] for f in fs)}

    def _object_globals(self):
        """Names the module's objects define as global symbols: the
        objects next to the module that have nothing global the module
        lacks (a build directory holds objects of other things too)."""
        if self._globals is None:
            names, seen = set(), 0
            pattern = os.path.join(glob.escape(os.path.dirname(
                os.path.abspath(self.path))), "*.o")
            for path in sorted(glob.glob(pattern)):
                try:
                    own = {s.name for s in self._defined(elf.ElfFile(path))
                           if not s.local}
                except elf.ElfError:
                    continue
                if all(n in self._by_name for n in own):
                    names |= own
                    seen += 1
            if not seen:
                raise KernelError(
                    "no objects of %s next to it: they tell which of its "
                    "symbols were global before the build made them "
                    "local" % self.path)
            self._globals = names
        return self._globals

    # -- identity ------------------------------------------------------------

    def relas_near(self, sym):
        """The relocations that a pointer in the object sym can have."""
        if not self.linked:
            return self.elf.relas_for(sym.shndx)
        if self._dynrelas is None:
            self._dynrelas = self.elf.dyn_relas()
        return self._dynrelas

    def func_id(self, data=None):
        """(count, CRC-32): the number of the function symbols the module
        defines, and the checksum of the names, each with its NUL, and the
        sizes of these and of its variables, in symbol table order, and of
        the module's code and data (struct livepatch_md_obj of kernel/).
        Without data, that of the functions and the code alone: what a
        kernel with an older kernel/ compares (self.by_data)."""
        data = self.by_data if data is None else data
        if data not in self._id:
            types = (elf.STT_FUNC, elf.STT_OBJECT) if data else \
                (elf.STT_FUNC,)
            syms = [s for s in self._defined(self.elf) if s.type in types]
            crc = 0
            for s in syms:
                crc = zlib.crc32(s.name.encode("utf-8", "replace") + b"\0" +
                                 struct.pack("<Q", s.size), crc)
            if self.linked:
                crc = self._linked_crc(crc, syms, data)
            else:
                crc = self._sections_crc(crc, data)
            self._id[data] = (sum(s.type == elf.STT_FUNC for s in syms),
                              crc & 0xFFFFFFFF)
        return self._id[data]

    def _linked_crc(self, crc, syms, data):
        """crc continued over the relocations of a shared module, then
        over the bytes that each of these symbols names."""
        relas = self.elf.dyn_relas()
        for r in relas:
            crc = self._rela_crc(crc, r.offset, r.type, r.addend, r.sym,
                                 self.elf.dynsymbols)
        if not data:
            for s in syms:
                crc = zlib.crc32(self.elf.read_vaddr(s.value, s.size) or
                                 b"", crc)
            return crc
        loaded = [s for s in self.elf.sections if s.is_alloc and s.size]
        image = bytearray(self._room(max([s.addr + s.size for s in loaded] or
                                         [0])))
        for s in loaded:
            if s.type != elf.SHT_NOBITS:
                image[s.addr:s.addr + s.size] = s.data
        for r in relas:
            if r.offset < len(image):
                end = min(r.offset + 8, len(image))
                image[r.offset:end] = bytes(end - r.offset)
        for s in syms:
            if s.value < len(image) and s.size <= len(image) - s.value:
                crc = zlib.crc32(image[s.value:s.value + s.size], crc)
        return crc

    def _room(self, size):
        """size, unless a module cannot need that much memory: the
        checksum goes over it."""
        if size > MODULE_ROOM:
            raise KernelError("%s: a module of %d bytes in memory" % (
                self.path, size))
        return size

    @staticmethod
    def _rela_crc(crc, off, rtype, addend, sym, syms):
        name = syms[sym].name if sym < len(syms) else ""
        return zlib.crc32(struct.pack("<QQq", off, rtype, addend) +
                          name.encode("utf-8", "replace") + b"\0", crc)

    def _sections_crc(self, crc, with_data):
        """crc continued over the sections of a relocatable module that are
        loaded, or over the executable ones alone: each one's relocations,
        as the file has them, then its bytes, with those that the
        relocations fill in as 0.  Not over the strings of the compiler,
        some of which name the directory of the sources."""
        syms = self.elf.symbols
        tables = {}
        for sec in self.elf.sections:
            if sec.type == elf.SHT_RELA and self.elf.symtab is not None and \
                    sec.link == self.elf.symtab.index:
                tables.setdefault(sec.info, []).append(sec.data)
        for sec in self.elf.sections:
            code = sec.flags & elf.SHF_EXECINSTR
            if not sec.is_alloc or not (code or with_data):
                continue
            if code and sec.type == elf.SHT_NOBITS:
                raise KernelError("%s: section %s holds code that the file "
                                  "has not" % (self.path, sec.name))
            if sec.type not in LOADED or not sec.size or \
                    (with_data and sec.flags & elf.SHF_STRINGS):
                continue
            code = bytearray(self._room(sec.size)
                             if sec.type == elf.SHT_NOBITS else sec.data)
            for data in tables.get(sec.index, []):
                for off, info, addend in struct.iter_unpack(
                        "<QQq", data[:len(data) // 24 * 24]):
                    rtype = info & 0xFFFFFFFF
                    crc = self._rela_crc(crc, off, rtype, addend, info >> 32,
                                         syms)
                    size = 8 if rtype == elf.R_X86_64_64 else 4
                    if off + size <= len(code):
                        code[off:off + size] = bytes(size)
            crc = zlib.crc32(bytes(code), crc)
        return crc

    # -- symbols -------------------------------------------------------------

    def matches(self, name):
        return self._by_name.get(name, [])

    def find(self, name, srcfile=None, want_local=None):
        """(sympos, Symbol) of the symbol a patch means, like
        KernelImage.find().  want_local says what the symbol is in its
        object.  A global one is global in the module too, or the last
        local symbol with the name (the build puts the symbols it makes
        local after the others); a static one is one of the other local
        symbols, told by its file."""
        cands = list(enumerate(self.matches(name)))
        if not cands:
            raise KernelError("symbol '%s' not found in %s" % (name,
                                                                self.path))
        glob_ = [(p, s) for p, s in cands if not s.local]
        loc = [(p, s) for p, s in cands if s.local]
        if not glob_ and name in self._object_globals():
            glob_, loc = loc[-1:], loc[:-1]
        if not want_local:
            picked = glob_
        elif self._files is not None and (
                len(loc) < 2 or all(s.index in self._files
                                    for _p, s in loc)):
            picked = [(p, s) for p, s in loc
                      if self._files.get(s.index, srcfile) == srcfile][:1]
        elif len(loc) > 1:
            raise KernelError(
                "symbol '%s' is ambiguous in %s (%d static symbols; "
                "neither %s.full nor the objects next to the module tell "
                "their files)" % (name, self.path, len(loc), self.name))
        else:
            picked = loc
        if not picked:
            raise KernelError("symbol '%s' (file %s, %s) not found in %s" %
                              (name, srcfile or "-", "static" if want_local
                               else "global", self.path))
        return picked[0]

    def set_end(self, name):
        """(sympos, Symbol) of the start or the end of one of the module's
        linker sets (SET_FOREACH()); None for another name, and for a set
        that the module does not have.  In a relocatable module the symbol
        is one that the file does not define: the kernel makes it a
        defined one as it links the module, and counts it from then on."""
        start = next((p for p in SET_ENDS if name.startswith(p)), None)
        sec = start and self.elf.section(name[len(start):])
        if not sec or not sec.is_alloc:
            return None
        there = self.matches(name) or [
            s for s in self.elf.symbols if s.name == name and
            s.shndx == elf.SHN_UNDEF]
        if len(there) != 1:
            raise KernelError(
                "%s has the linker set %s, but no code that goes through "
                "it: the kernel does not know where it is" % (
                    self.name, sec.name))
        return 0, there[0]

    def _was_global(self, sym):
        """Whether a local symbol is one the build made local: the last
        local symbol of a name that an object defines as global, when
        the module has no global one (see find())."""
        same = self.matches(sym.name)
        if not sym.local or any(not s.local for s in same):
            return False
        try:
            if sym.name not in self._object_globals():
                return False
        except KernelError:
            return False            # no objects: nothing tells
        return [s for s in same if s.local][-1].index == sym.index

    def file_of(self, sym):
        """The source file of a static symbol, when the unstripped
        module tells; None otherwise, and for a symbol that was global
        in its object (the build puts those after the symbols of the
        last file, which is not where they are from)."""
        if not sym.local or self._files is None or self._was_global(sym):
            return None
        return self._files.get(sym.index)

    def has_probe_site(self, name):
        """Whether the global variable name is a DTrace SDT probe with a
        tracepoint in the module's own code."""
        if self._probes is None:
            self._probes = set()
            for sec in self.elf.sections:
                if sec.name == SDT_TRACEPOINT_SET:
                    self._probes |= self._site_probes(sec)
        _pos, sym = self.find(name, want_local=False)
        return (sym.shndx, sym.value) in self._probes

    def _site_probes(self, sec):
        """(section, value) of the probe that each record of the set
        points to with its first field."""
        res = set()
        if not self.linked:
            for r in self.elf.relas_for(sec.index):
                if r.offset % SDT_TRACEPOINT_SIZE == 0:
                    sym = self.elf.symbols[r.sym]
                    res.add((sym.shndx, sym.value + r.addend))
            return res
        # A linked file: the relocation of a pointer to something of its
        # own holds its address, or names a symbol other files see.
        for r in self.elf.dyn_relas():
            at = r.offset - sec.addr
            if not 0 <= at < sec.size or at % SDT_TRACEPOINT_SIZE:
                continue
            addr = r.addend
            if r.type == a64.R_ABS64 and r.sym:
                sym = self.elf.dynsymbols[r.sym]
                if sym.shndx == elf.SHN_UNDEF:
                    continue
                addr += sym.value
            elif r.type != a64.R_RELATIVE:
                continue
            there = self.elf.section_at(addr)
            if there is not None:
                res.add((there.index, addr))
        return res

    def problems(self, sym, side=None):
        """Like KernelImage.problems(); only kernel/ patches modules."""
        if sym.type != elf.STT_FUNC:
            return [("type", "not a function (type %d)" % sym.type)]
        if self.linked:
            return problems_arm64(sym, self.code(sym), far=True)
        problems = []
        if sym.size < AMD64_JMP_LEN:
            problems.append(("small", "too small (%d bytes, need %d)" %
                             (sym.size, AMD64_JMP_LEN)))
        if sym.name.startswith("livepatch_"):
            problems.append(("protected", "livepatch_* functions are "
                             "protected by the kernel"))
        return problems

    def check_patchable(self, sym, side=None):
        return [msg for _code, msg in self.problems(sym, side)]

    def code(self, sym):
        """Like KernelImage.code()."""
        if self.linked:
            return self.elf.read_vaddr(sym.value, sym.size)
        if not 0 < sym.shndx < len(self.elf.sections):
            return None
        sec = self.elf.sec(sym.shndx)
        if sec.type == elf.SHT_NOBITS or \
                sym.value + sym.size > len(sec.data):
            return None
        return bytes(sec.data[sym.value:sym.value + sym.size])

    def per_thread_problem(self, sym):
        """Like KernelImage.per_thread_problem()."""
        code = self.code(sym)
        if code is None:
            return "code bytes not found in image"
        return self.insns.per_thread_problem(code)

    def endless(self, sym):
        """Like KernelImage.endless()."""
        code = self.code(sym)
        if code is None:
            return False
        relocated = () if self.linked else [
            r.offset - sym.value for r in self.elf.relas_for(sym.shndx)
            if sym.value <= r.offset < sym.value + sym.size]
        return self.insns.endless(code, relocated)


class OtherModules:
    """The modules that the module of a patch takes symbols from
    (alias_smedia.ko from libalias.ko).  They are there whenever it is:
    the kernel loads them before it, and unloads none of them under it.
    dirs: where modules are looked for, with all that is below; by_data:
    KernelImage.by_data of the kernel they are for."""

    def __init__(self, dirs, by_data=True):
        self.dirs = dirs
        self.by_data = by_data
        self._paths = None
        self._images = {}

    def paths(self):
        if self._paths is None:
            found = set()
            for top in self.dirs:
                for d, _subdirs, names in os.walk(top):
                    found.update(os.path.realpath(os.path.join(d, n))
                                 for n in names if n.endswith(".ko"))
            self._paths = sorted(found)
        return self._paths

    def _image(self, path, name):
        """The module, or None when nothing in it has the name (which
        the table of names may hold as the end of a longer one)."""
        if path not in self._images:
            with open(path, "rb") as fh:
                if name.encode() + b"\0" not in fh.read():
                    return None
            try:
                self._images[path] = ModuleImage(path, self.by_data)
            except (elf.ElfError, KernelError):
                self._images[path] = None
        return self._images[path]

    def mentioning(self, name, home):
        """The ModuleImages of the modules other than home that have
        the name in them."""
        here = home and os.path.realpath(home.path)
        found = [self._image(path, name) for path in self.paths()
                 if path != here]
        return [image for image in found if image is not None and
                any(s.name == name for s in image.elf.symbols)]

    @staticmethod
    def _gives(image, name):
        """Whether the kernel finds the name there for another module:
        by default that is so for one that the build has made local too
        (debug.link_elf_leak_locals, debug.link_elf_obj_leak_locals), as
        tcphpts.ko relies on."""
        try:
            image.find(name, want_local=False)
        except KernelError:
            return False
        return True

    def provider(self, target, name, kimg):
        """The ModuleImage of the module that gives the global symbol to
        the module target, or None.  Which modules target depends on is
        told by what it takes from them already."""
        here = os.path.realpath(target.path)
        needs = {s.name for s in target.elf.symbols
                 if s.name and not s.defined and not kimg.matches(s.name)}
        found = []
        for path in self.paths():
            image = self._image(path, name) if path != here else None
            if image is not None and self._gives(image, name) and (
                    name in needs or
                    any(self._gives(image, n) for n in needs)):
                found.append(image)
        return found[0] if len(found) == 1 else None
