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
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import re

from . import elf

AMD64_JMP_LEN = 5
AMD64_PUSH_RBP = 0x55
# Kernel sides and their rules for a target function:
#   kpatch      gsoc-livepatch branch: int3 first, then 'push %rbp' is
#               emulated, so more than 5 bytes and 'push %rbp' first;
#   kpatch-jmp  D59491 (branch kpatch-backup): a jmp written while every
#               CPU waits, so more than 5 bytes;
#   livepatch   kernel/ of this repository: at least 5 bytes.
SIDES = ("kpatch", "kpatch-jmp", "livepatch")


class KernelError(Exception):
    pass


class KernelImage:
    def __init__(self, path):
        self.path = path
        self.elf = elf.ElfFile(path)
        if self.elf.e_type not in (elf.ET_EXEC, elf.ET_DYN):
            raise KernelError("%s: not a linked kernel image" % path)
        if self.elf.symtab is None:
            raise KernelError("%s: no .symtab; static symbols cannot be "
                              "resolved (was the kernel stripped?)" % path)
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
        sec = self.elf.section(".comment")
        if sec is None:
            return []
        parts = bytes(sec.data).split(b"\0")
        seen = []
        for p in parts:
            s = p.decode("utf-8", "replace").strip()
            if s and s not in seen:
                seen.append(s)
        return seen

    def compiler_versions(self):
        vers = set()
        for s in self.compiler_ids:
            m = re.search(r"clang version (\d+\.\d+\.\d+)", s)
            if m:
                vers.add(("clang", m.group(1)))
            m = re.search(r"GCC: \(.*\) (\d+\.\d+\.\d+)", s)
            if m:
                vers.add(("gcc", m.group(1)))
        return vers

    # -- symbols -------------------------------------------------------------

    def matches(self, name):
        """All symbols the kernel counts for this name, in kernel order."""
        return self._by_name.get(name, [])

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

        Codes: 'type', 'small', 'push-rbp', 'no-code', 'protected'.
        """
        if side is None:
            side = self.live_patch_side or "kpatch"
        if side not in SIDES:
            raise ValueError("unknown kernel side %r" % side)
        problems = []
        if sym.type != elf.STT_FUNC:
            problems.append(("type", "not a function (type %d)" % sym.type))
            return problems
        if side == "livepatch":
            if sym.size < AMD64_JMP_LEN:
                problems.append(("small", "too small (%d bytes, need %d)" %
                                 (sym.size, AMD64_JMP_LEN)))
            if sym.name.startswith("livepatch_"):
                problems.append(("protected", "livepatch_* functions are "
                                 "protected by the kernel"))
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
        instead).
        """
        funcs = self.functions()
        stats = {"side": side, "functions": len(funcs),
                 "addresses": len({s.value for s in funcs}),
                 "patchable": 0, "problems": {}, "first_bytes": {}}
        for sym in funcs:
            probs = self.problems(sym, side)
            if not probs:
                stats["patchable"] += 1
            for code, _msg in probs:
                stats["problems"][code] = stats["problems"].get(code, 0) + 1
            if [c for c, _m in probs] == ["push-rbp"]:
                b = self.elf.read_vaddr(sym.value, 1)[0]
                stats["first_bytes"][b] = stats["first_bytes"].get(b, 0) + 1
        return stats
