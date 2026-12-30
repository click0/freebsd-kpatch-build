"""layout.py — structures to which a patch gives another layout (kpatch-build)

A live patch replaces code; what the old code has allocated stays as it is.
A patch that adds a member to a structure makes code that reads it in
objects which have no room for it, and nothing in the code tells: an
offset or a size is a number like any other.  The debug information of the
two builds does tell.  This file compares it, structure by structure, for
the objects of which something goes into the patch.

What counts as another layout: another size; a member that is gone, lies
elsewhere, or has another size or type; a new one where no member was.
A new name for bytes that members had before and still have, one more
member of a union for example, does not.

A structure that only holds a changed one, by value, is named with it and
not by itself: an object of the one is there where one of the other is.

Three more things that the debug information tells are worth a warning, for
only the user can say whether they do harm: constants of an enumeration that
have another number with the patch, because it puts one before them;
variables of the patch that the kernel links into its lists, a callout or a
task for example; and changed functions that the kernel has called already
for what is there, when a module was loaded or a device attached.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

from . import dwarf, elf
from .dwarf import (AT_BIT_LOCATION, AT_BIT_OFFSET, AT_BIT_SIZE,
                    AT_BYTE_SIZE, AT_CONST_VALUE, AT_DECLARATION, AT_LOCATION,
                    AT_TYPE)
from .module import KERNEL

DEPTH = 12              # of types inside types
STEPS = 200000          # for one structure; more is a damaged file
LOOK_AT = 5             # definitions of one name, in other objects
KEEP = 8                # objects whose types are kept in memory
SAID = 4                # differences that a message lists

# Members by which an object is linked into a list or a tree (queue(3),
# tree(3), ck_queue.h), and the structures that have one and that the kernel
# itself takes out again when a module goes.
LINKS = frozenset(("le_next", "sle_next", "stqe_next", "tqe_next",
                   "cle_next", "csle_next", "cstqe_next", "rbe_link",
                   "rbe_left", "spe_left"))
GO_WITH_MODULE = frozenset(("struct sysctl_oid", "struct sdt_provider",
                            "struct sdt_probe", "struct sdt_argtype",
                            "struct fail_point"))

# Members with what the kernel calls when a module is loaded and unloaded,
# and the methods of a driver for a device that comes.
MODULE_CALLS = frozenset((("struct moduledata", "evhand"),
                          ("struct driver_module_data", "dmd_chainevh"),
                          ("struct syscall_module_data", "chainevh"),
                          ("struct ng_type", "mod_event"),
                          ("struct vfsops", "vfs_init"),
                          ("struct vfsops", "vfs_uninit"),
                          ("struct cc_algo", "mod_init"),
                          ("struct cc_algo", "mod_destroy"),
                          ("struct helper", "mod_init"),
                          ("struct helper", "mod_destroy")))
DEVICE_CALLS = frozenset(("device_identify", "device_probe",
                          "device_attach"))


class Member:
    __slots__ = ("name", "off", "size", "type")

    def __init__(self, name, off, size, mtype):
        self.name = name
        self.off = off          # in bits
        self.size = size        # in bits; None: an array without a size
        self.type = mtype       # Types.key()

    def end(self):
        return self.off + (self.size or 0)


class Layout:
    """What an object says of one structure or union."""

    __slots__ = ("name", "size", "members")

    def __init__(self, name, size, members):
        self.name = name        # "struct foo", or the name of a typedef
        self.size = size        # in bytes
        self.members = members

    def inside(self):
        """Names of the structures that it holds by value."""
        out = set()
        for m in self.members:
            held(m.type, out)
        return out


def held(key, out):
    if key[0] == "array":
        held(key[2], out)
    elif key[0] == "struct":
        out.add(key[1])
    elif key[0] == "anon":
        for _n, _off, _size, k in key[2]:
            held(k, out)


def same_type(a, b):
    """Whether what one type has written the other reads as the same.  A
    number is as good as one of its size; so is a pointer to nothing in
    particular as one to a structure, but not one to another structure,
    nor a function called with other arguments."""
    if a[0] != b[0]:
        return False
    if a[0] == "pointer":
        return a[1] is None or b[1] is None or same_type(a[1], b[1])
    if a[0] == "array":
        return a[1] == b[1] and same_type(a[2], b[2])
    if a[0] == "function":
        return a[3] == b[3] and len(a[2]) == len(b[2]) and \
            same_type(a[1], b[1]) and \
            all(same_type(x, y) for x, y in zip(a[2], b[2]))
    if a[0] == "anon":
        return a[1] == b[1] and len(a[2]) == len(b[2]) and \
            all(x[:3] == y[:3] and same_type(x[3], y[3])
                for x, y in zip(a[2], b[2]))
    return a == b


class Types:
    """The structures of one object: by_name, {name: [Layout]}, more than
    one when functions have a type of that name for themselves."""

    def __init__(self, path, variables=False):
        self.dw = dwarf.Dwarf(elf.ElfFile(path), variables)
        self.known = bool(self.dw.info)
        self.by_name = {}
        self._names = {}
        self._keys = {}
        self._steps = 0
        for off, e in self.dw.entries.items():
            if e.tag == dwarf.TAG_TYPEDEF and e.name:
                to = self.dw.entries.get(e.attrs.get(AT_TYPE))
                if to is not None and not to.name and (
                        to.tag in dwarf.KINDS or to.tag == dwarf.TAG_ENUM):
                    self._names.setdefault(to.offset, e.name)
        for off, e in self.dw.entries.items():
            if e.tag not in dwarf.KINDS or e.attrs.get(AT_DECLARATION):
                continue
            name = self.name(e)
            if name is not None:
                self.by_name.setdefault(name, []).append(off)

    def name(self, entry):
        """The name a structure is known by; None: it has none, and is a
        part of the one around it."""
        if entry.name:
            return "%s %s" % (dwarf.KINDS[entry.tag], entry.name)
        return self._names.get(entry.offset)

    def enums(self):
        """[(name or None, {constant: number})] of the enumerations."""
        out = []
        for off, e in self.dw.entries.items():
            if e.tag == dwarf.TAG_ENUM and e.children:
                out.append(("enum " + e.name if e.name else
                            self._names.get(off),
                            {c.name: c.attrs[AT_CONST_VALUE]
                             for c in e.children
                             if c.name and AT_CONST_VALUE in c.attrs}))
        return out

    def variables(self):
        """{name: [entry of the type]} (with variables): what functions
        keep static has the name it has there."""
        out = {}
        for e in self.dw.entries.values():
            if e.tag == dwarf.TAG_VARIABLE and e.name:
                out.setdefault(e.name, []).append(
                    self.dw.bare(e.attrs.get(AT_TYPE)))
        return out

    def linked(self, entry):
        """The structure in an object of a type, or the type itself, that
        the kernel links into a list ("": one without a name); None: there
        is none."""
        self._steps = 0
        return self._linked(entry, 0)

    def _linked(self, entry, depth):
        while entry is not None and entry.tag == dwarf.TAG_ARRAY:
            self.step()
            entry = self.dw.bare(entry.attrs.get(AT_TYPE))
        if entry is None or entry.tag not in dwarf.KINDS or depth > DEPTH:
            return None
        name = self.name(entry)
        if name in GO_WITH_MODULE:
            return None
        for m in entry.children:
            if m.tag != dwarf.TAG_MEMBER:
                continue
            if m.name in LINKS:
                return name or ""
            self.step()
            got = self._linked(self.dw.bare(m.attrs.get(AT_TYPE)), depth + 1)
            if got is not None:
                return got or name or ""
        return None

    def member_at(self, entry, off):
        """(structure, member) for a byte of an object of a type, in the
        innermost structure there; None: it is in none."""
        out = None
        off *= 8
        for _ in range(DEPTH):
            if entry is not None and entry.tag == dwarf.TAG_ARRAY:
                one = self.dw.size(entry.attrs.get(AT_TYPE))
                if one:
                    off %= one * 8
                entry = self.dw.bare(entry.attrs.get(AT_TYPE))
                continue
            if entry is None or entry.tag not in dwarf.KINDS:
                break
            for m in entry.children:
                if m.tag != dwarf.TAG_MEMBER:
                    continue
                at = self.bit_place(m)
                if at <= off < at + (self.bits(m) or 0):
                    break
            else:
                break
            out = (self.name(entry), m.name)
            off -= at
            entry = self.dw.bare(m.attrs.get(AT_TYPE))
        return out

    def layouts(self, name):
        found = self.by_name.get(name, [])
        for i, off in enumerate(found):
            if not isinstance(off, Layout):
                self._steps = 0
                e = self.dw.entries[off]
                found[i] = Layout(name, e.attrs.get(AT_BYTE_SIZE, 0),
                                  self.members(e))
        return found

    def members(self, entry, base=0, prefix="", depth=0):
        """The members of a structure, those of the ones without a name
        inside it among them: 'u.x' for one of a member u."""
        out = []
        if depth > DEPTH:
            return out
        for m in entry.children:
            if m.tag != dwarf.TAG_MEMBER:
                continue
            self.step()
            off = base + self.bit_place(m)
            to = m.attrs.get(AT_TYPE)
            bare = self.dw.bare(to)
            if bare is not None and bare.tag in dwarf.KINDS and \
                    self.name(bare) is None and \
                    not bare.attrs.get(AT_DECLARATION):
                out += self.members(bare, off, prefix + (
                    m.name + "." if m.name else ""), depth + 1)
                continue
            out.append(Member(prefix + (m.name or "?"), off, self.bits(m),
                              self.key(to)))
        return out

    def bits(self, m):
        """The size of a member; None: it is not known, or has none."""
        size = m.attrs.get(AT_BIT_SIZE)
        if size is None:
            size = self.dw.size(m.attrs.get(AT_TYPE))
            size = None if size is None else size * 8
        return size

    def step(self):
        """Types that name each other in a circle would never end."""
        self._steps += 1
        if self._steps > STEPS:
            raise dwarf.DwarfError("%s: types without an end" %
                                   self.dw.obj.path)

    def bit_place(self, m):
        """Where a member lies, in bits (little endian)."""
        at = m.attrs.get(AT_BIT_LOCATION)
        if at is not None:
            return at
        at = (m.attrs.get(AT_LOCATION) or 0) * 8
        high = m.attrs.get(AT_BIT_OFFSET)
        if high is None:
            return at
        # The way of DWARF 2: counted from the highest bit of a unit of
        # that many bytes, and less than nothing for a field that begins
        # in one and ends behind it, in as many bytes as the compiler likes.
        unit = m.attrs.get(AT_BYTE_SIZE) or \
            self.dw.size(m.attrs.get(AT_TYPE)) or 0
        for width in (8, 16, 32, 64):
            if 0 < (1 << width) - high <= 128:
                high -= 1 << width
                break
        return at + unit * 8 - high - (m.attrs.get(AT_BIT_SIZE) or 0)

    def key(self, off, depth=0):
        """A type as something to compare with same_type()."""
        if off in self._keys:
            return self._keys[off]
        out = self._key(off, depth)
        if depth == 0:
            self._keys[off] = out
        return out

    def _key(self, off, depth):
        self.step()
        e = self.dw.bare(off)
        if e is None:
            return ("void",)
        if depth > DEPTH:
            return ("deep",)
        to = e.attrs.get(AT_TYPE)
        if e.tag == dwarf.TAG_POINTER:
            t = self.dw.bare(to)
            if t is None or t.tag not in dwarf.KINDS and \
                    t.tag not in (dwarf.TAG_FUNCTION, dwarf.TAG_POINTER):
                return ("pointer", None)
            if t.tag in dwarf.KINDS:
                name = self.name(t)
                return ("pointer", None if name is None else
                        ("struct", name))
            return ("pointer", self.key(to, depth + 1))
        if e.tag == dwarf.TAG_ARRAY:
            return ("array", self.dw.count(e), self.key(to, depth + 1))
        if e.tag == dwarf.TAG_FUNCTION:
            args = [c for c in e.children if c.tag == dwarf.TAG_PARAMETER]
            return ("function", self.key(to, depth + 1),
                    tuple(self.key(a.attrs.get(AT_TYPE), depth + 1)
                          for a in args),
                    any(c.tag == dwarf.TAG_MORE for c in e.children))
        if e.tag in dwarf.KINDS:
            name = self.name(e)
            if name is not None:
                return ("struct", name)
            return ("anon", e.attrs.get(AT_BYTE_SIZE), tuple(
                (m.name, m.off, m.size, m.type)
                for m in self.members(e, depth=depth + 1)))
        return ("number", self.dw.size(off))


def bytes_of(bits):
    return "%d" % (bits // 8) if bits % 8 == 0 else \
        "%d, bit %d" % (bits // 8, bits % 8)


def covered(m, others):
    """Whether every bit of a member is one of others."""
    at = m.off
    for o in sorted(others, key=lambda o: o.off):
        if o.off <= at < o.end():
            at = o.end()
    return at >= m.end() and m.size is not None


def differences(old, new):
    """What makes two layouts different, as a list of phrases; nothing:
    what one has written the other reads."""
    was = {m.name: m for m in old.members}
    now = {m.name: m for m in new.members}
    gone = [m for m in old.members if m.name not in now]
    out = []
    moved = [m for m in new.members
             if m.name in was and was[m.name].off != m.off]
    for m in new.members:
        o = was.get(m.name)
        if o is None:
            inplace = [g for g in gone if g.off == m.off and
                       g.size == m.size]
            if inplace:
                gone.remove(inplace[0])
                out.append("'%s' is where '%s' was" % (m.name,
                                                       inplace[0].name))
            elif old.size != new.size or gone or moved or \
                    not covered(m, old.members):
                out.append("'%s' is new at byte %s" % (m.name,
                                                       bytes_of(m.off)))
            continue
        if o.size != m.size:
            out.append("'%s' has another size" % m.name)
        elif not same_type(o.type, m.type):
            out.append("'%s' has another type" % m.name)
    out += ["'%s' is gone" % m.name for m in gone]
    if moved:
        first = moved[0]
        out.append("'%s'%s moved from byte %s to %s" % (
            first.name, " and %d behind it have" % (len(moved) - 1)
            if len(moved) > 1 else " has",
            bytes_of(was[first.name].off), bytes_of(first.off)))
    if not out and old.size == new.size:
        return []
    if old.size != new.size:
        out.insert(0, "%d bytes instead of %d" % (new.size, old.size))
    return out


def in_holes(old, new):
    """Whether all that is different are new members where none was: then
    the objects that are there have the bytes, with whatever is in them."""
    now = {m.name: m for m in new.members}
    return old.size == new.size and all(
        m.name in now and now[m.name].off == m.off and
        now[m.name].size == m.size and same_type(m.type, now[m.name].type)
        for m in old.members)


def more_members(old, new):
    """Whether the new layout has members that the old one does not, and
    every member of both means the same: what --keep-layout can do."""
    was = {m.name: m for m in old.members}
    both = [(was[m.name], m) for m in new.members if m.name in was]
    return len(both) < len(new.members) and all(
        o.size == m.size and same_type(o.type, m.type) for o, m in both)


def only_through(old, new, changed):
    """The changed structures that two layouts of one name differ by, when
    they have the same members otherwise."""
    if [m.name for m in old.members] != [m.name for m in new.members] or \
            not all(same_type(o.type, n.type)
                    for o, n in zip(old.members, new.members)):
        return set()
    return new.inside() & changed


class Finding:
    """One structure with another layout: name; what, phrases;
    files, the sources in whose code it is; holders, the names of those that
    have it inside; holes, whether it is about in_holes() only; more, about
    more_members() only."""

    def __init__(self, name, what, holes=False, more=False):
        self.name = name
        self.what = what
        self.holes = holes
        self.more = more
        self.files = []
        self.holders = set()
        self.allowed = False

    def as_dict(self):
        return {"name": self.name, "differences": self.what,
                "files": self.files, "inside": sorted(self.holders),
                "allowed": self.allowed}

    def text(self):
        said = self.what[:SAID]
        if len(self.what) > SAID:
            said.append("%d more" % (len(self.what) - SAID))
        return "; ".join(said)


def compare(old, new, elsewhere=None):
    """{name: (old Layout, new Layout, [phrase])} of what two Types have by
    one name and in two layouts.  elsewhere: a function that gives the
    layouts of a name in the other original objects, asked for one that
    this original does not define."""
    out = {}
    for name in new.by_name:
        news = new.layouts(name)
        olds = old.layouts(name)
        if not olds and elsewhere is not None:
            olds = elsewhere(name, news)
        if not olds:
            continue
        for i, n in enumerate(news):
            if not any(not differences(o, n) for o in olds):
                o = olds[min(i, len(olds) - 1)]
                out[name] = (o, n, differences(o, n))
                break
    return out


def renumbered(old, new):
    """{name of an enumeration: [(constant, number, number with the
    patch)]} of what two Types have by one name and with other numbers."""
    was = {}
    for _name, constants in old.enums():
        for c, n in constants.items():
            was.setdefault(c, set()).add(n)
    out = {}
    for name, constants in new.enums():
        got = [(c, min(was[c]), n) for c, n in constants.items()
               if c in was and n not in was[c]]
        if got:
            out.setdefault(name or "the enumeration of %s" %
                           next(iter(constants)), got)
    return out


def called_before(d, types):
    """[(name, structure.member or method, is it a device's)] of the
    changed functions that the kernel calls once for what comes."""
    out = []
    known = types.variables()
    for func in sorted(d.pointed):
        found = set()
        for var, off, beside in d.pointed[func]:
            words = [w for w in var.split(".") if not w.isdigit()]
            for entry in known.get(var) or \
                    known.get(words[-1] if words else "", ()):
                at = types.member_at(entry, off)
                if at in MODULE_CALLS:
                    found.add((False, "%s.%s" % at))
                elif at == ("struct kobj_method", "func") and beside and \
                        beside.endswith("_desc") and \
                        beside[:-5] in DEVICE_CALLS:
                    found.add((True, beside[:-5]))
        out += [(func, what, device) for device, what in sorted(found)[:1]]
    return out


def linked_variables(d, types):
    """[(name, structure)] of the variables only the patch has that the
    kernel links into a list."""
    out = []
    known = types.variables()
    for sym in d.new_objects:
        if sym in d.new_sysctls or sym in getattr(d, "constants", {}) or \
                any(sym == t.new_name for t in getattr(d, "tables", ())):
            continue
        # "func.name" is what a function keeps static, and a number behind
        # that tells two of one name apart.
        words = [w for w in sym.split(".") if not w.isdigit()]
        for entry in known.get(sym) or known.get(words[-1] if words else "",
                                                 ()):
            try:
                what = types.linked(entry)
            except dwarf.DwarfError:
                continue        # a damaged file; compare() is not for less
            if what is not None:
                out.append((sym, what))
                break
    return out


class Elsewhere:
    """Definitions of a structure in the original objects of a build.  One
    that a file did not use before has no definition in its own."""

    def __init__(self, paths):
        self.paths = paths
        self.packed = False     # are they compressed
        self.types = {}         # path -> Types or None, of the last ones
        self.found = {}         # name -> (its Layouts so far, paths left)

    def read(self, path):
        if path not in self.types:
            if len(self.types) >= KEEP:
                del self.types[next(iter(self.types))]
            try:
                self.types[path] = Types(path)
            except (dwarf.DwarfError, elf.ElfError):
                self.types[path] = None
        return self.types[path]

    def may_have(self, path, name):
        """Whether a file has the name at all: most do not, and looking for
        it takes a hundredth of the time of reading the types."""
        if self.packed:
            return True
        word = plain(name).encode("utf-8", "replace") + b"\0"
        if len(word) > 5:
            word = b"\0" + word         # a shorter one may be in the entry
        with open(path, "rb") as fh:
            return word in fh.read()

    def __call__(self, name, news):
        """Definitions of the name: one in the layout of one of news, or
        the first few of all."""
        if name not in self.found:
            self.found[name] = [], iter(self.paths)
        olds, left = self.found[name]
        while True:
            for old in olds:
                if any(not differences(old, n) for n in news):
                    return [old]
            path = next(left, None) if len(olds) < LOOK_AT else None
            if path is None:
                return olds
            if self.may_have(path, name):
                types = self.read(path)
                if types is not None:
                    olds += types.layouts(name)


def plain(name):
    """A structure as the user may name it: without the 'struct'."""
    words = name.split()
    return words[-1] if words else ""


def check(diffs, allowed=()):
    """Compare the structures of every object of which something goes into
    the patch.  Sets d.layouts of the diff.TUDiffs, and adds an error to
    the first object of each target for each structure that is not in
    allowed (names, --layout-ok)."""
    allowed = {plain(n) for n in allowed}
    others = Elsewhere([d.orig_path for d in diffs])
    found = {}                  # (target, name) -> Finding
    first = {}
    numbers = {}                # (target, name) -> (TUDiff, numbers, files)
    for d in diffs:
        if not d.has_changes:
            continue
        try:
            old = Types(d.orig_path, bool(d.pointed))
            new = Types(d.patched_path, bool(d.new_objects))
            others.packed = old.dw.packed
            got = compare(old, new, others)
            other_numbers = renumbered(old, new)
            for sym, what in linked_variables(d, new):
                d.warnings.append(kept_link(sym, what))
            for func, what, device in called_before(d, old):
                d.warnings.append(has_run(d, func, what, device))
        except dwarf.DwarfError as e:
            d.warnings.append("the debug information cannot be read (%s): "
                              "whether the patch gives a structure another "
                              "layout was not looked at" % e)
            continue
        d.typed = old.known and new.known
        if not d.typed:
            continue
        target = getattr(d, "target", None)
        for name, got_numbers in other_numbers.items():
            numbers.setdefault((target, name), (d, got_numbers, []))[
                2].append(d.srcfile)
        through = {n: only_through(o, w, set(got) - {n})
                   for n, (o, w, _what) in got.items()}
        for name, (o, w, what) in got.items():
            if through[name]:
                continue
            f = found.setdefault((target, name),
                                 Finding(name, what, in_holes(o, w),
                                         more_members(o, w)))
            f.files.append(d.srcfile)
            f.holders |= holders(name, through)
            f.allowed = plain(name) in allowed
            if f not in first.setdefault(target, (d, []))[1]:
                first[target][1].append(f)
    for (_target, name), (d, moved, files) in numbers.items():
        d.warnings.append(other_meaning(name, moved, files))
    for d, findings in first.values():
        d.layouts = sorted(findings, key=lambda f: f.name)
        for f in d.layouts:
            if not f.allowed:
                d.errors.append(problem(f))
    return [f for d, findings in first.values() for f in findings]


def holders(name, through):
    """The structures that hold one, themselves or by another."""
    out = set()
    todo = [name]
    while todo:
        one = todo.pop()
        for n, inner in through.items():
            if one in inner and n not in out:
                out.add(n)
                todo.append(n)
    return out


def named(names, most=3):
    names = list(names)
    return ", ".join(names[:most]) + (
        " and %d more" % (len(names) - most) if len(names) > most else "")


def other_meaning(name, moved, files):
    return ("constants of %s have other numbers in the new code of %s: %s.  "
            "The objects that are there hold the old ones, which the new "
            "code takes for something else, and the old code the new ones "
            "once the patch is disabled" % (
                name, named(files), named(["%s %d (was %d)" % (c, now, was)
                                           for c, was, now in moved])))


def kept_link(sym, what):
    return ("the patch brings '%s', which the kernel can link into a list "
            "of its own (%s): disabling the patch does not take it out of "
            "there, and the patch must not be unloaded before it is.  That "
            "is for a hook (--pre-unpatch)" % (sym, what or "it has a link"))


def has_run(d, func, what, device):
    if device:
        return ("'%s' is called when a device comes (%s): those that are "
                "there have been through the old code, and enabling the "
                "patch does not call the new for them" % (func, what))
    if getattr(d, "target", None) == KERNEL:
        return ("'%s' is called when the kernel starts (%s): enabling the "
                "patch does not do that again" % (func, what))
    news = sorted(n for n in d.new_objects if n.startswith(func + "."))
    return ("'%s' is called when the module is loaded and unloaded (%s): "
            "one that is there when the patch is enabled has been loaded by "
            "the old code, and is unloaded by the new%s" % (
                func, what, "" if not news else
                ", for which %s has its first value" % named(
                    "'%s'" % n for n in news)))


def problem(f):
    inside = ", and so has what holds it (%s)" % named(sorted(f.holders)) \
        if f.holders else ""
    if f.holes:
        why = ("Nothing was there, so in the objects that are there when "
               "the patch is enabled it is what their memory held, zero "
               "where that was cleared (code of %s uses the structure); "
               "--layout-ok %s if the new code can do with that")
    else:
        why = ("The objects that are there when the patch is enabled keep "
               "the old one (code of %s uses it); --layout-ok %s if none "
               "of them gets to the new code, and none that is made with "
               "the patch to the old code when it is disabled")
    name = plain(f.name)
    beside = ".  --keep-layout %s builds the patch for the old one and " \
        "keeps what is new beside each object" % name \
        if f.more and f.name.startswith("struct ") else ""
    return "%s has another layout with the patch: %s%s.  %s%s" % (
        f.name, f.text(), inside, why % (named(f.files), name), beside)
