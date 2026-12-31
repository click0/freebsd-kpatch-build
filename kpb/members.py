"""members.py — a patch that adds members to a structure (kpatch-build)

The objects that are there when a patch is enabled have no room for a
member that it adds to their structure.  'build --keep-layout NAME' builds
such a patch against the old structure: its definition is put back to
what it was, and each new member becomes a shadow variable of the object,
which the kernel side of this repository keeps beside it
(<sys/livepatch.h>, livepatch_member_ref()).

The patched sources are rewritten for that while they are in the tree:

  1. the body of the structure is the old one again, and behind it stands,
     for each new member, a structure of its own that has nothing else;
  2. the compiler is asked where the new members are used: each use is
     an error now, "no member named ...", with its place;
  3. there 'p->m' becomes 'KPB_REF(..., (p))->m', a call that gives the
     member of that object, or, where the value is only read, a call that
     makes no record for an object that has none; and 2. again, for uses
     inside a use, until the compiler finds none.

The accessors have the compiler check that p points to this structure and
no other.  A use that cannot be written so (offsetof(), an initializer, the
member's name as an argument of a macro) ends the build with its place.
Every line keeps its number.

What is taken from the source here is text; whether the structure really
has its old layout then says the debug information (layout.py), as for
every other patch.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import collections
import os
import re
import zlib

from . import dwarf, elf, layout

MAX_SIZE = 4096                 # LIVEPATCH_MEMBER_MAX
HAS_MEMBERS = "livepatch_member_ref"    # a function of kernel/
ROUNDS = 64                     # of rewriting: uses inside uses
NAME = re.compile(r"(?:struct\s+)?([A-Za-z_]\w*)\Z", re.A)

TOKEN = re.compile(r"""
    (?P<space>(?:[ \t\f\v\r]|\\\r?\n)+)
  | (?P<line>\n)
  | (?P<comment>/\*.*?\*/ | //(?:\\\r?\n|[^\n])*)
  | (?P<string>"(?:\\.|[^"\\\n])*" | '(?:\\.|[^'\\\n])*')
  | (?P<word>[A-Za-z_$][\w$]*)
  | (?P<number>\.?[0-9](?:[eEpP][+-]|[\w.])*)
  | (?P<mark>->|\+\+|--|<<=|>>=|<<|>>|<=|>=|==|!=|&&|\|\||[-+*/%&|^]=|
             \.\.\.|\#\#|.)""", re.S | re.X | re.A)

# text: of the token; pos: its offset; line: the directive it is part of, by
# the offset of its '#', or -1 for the code.
Token = collections.namedtuple("Token", "kind text pos line")

OPEN = {"(": ")", "[": "]", "{": "}"}
CLOSE = {v: k for k, v in OPEN.items()}
BRANCH = ("if", "ifdef", "ifndef", "elif", "else", "endif")

# What may stand behind the name of a member and is not it.
ATTRIBUTES = frozenset(("__aligned", "__packed", "__unused", "__attribute__",
                        "__guarded_by", "__pt_guarded_by", "__may_alias",
                        "__read_mostly", "__cacheline_aligned",
                        "__exclusive_cache_line", "____cacheline_aligned",
                        "____cacheline_aligned_in_smp"))
QUALIFIERS = frozenset(("const", "volatile", "restrict", "__restrict",
                        "__const", "__volatile"))
KEYWORDS = frozenset(("if", "while", "for", "switch", "return", "sizeof",
                      "case", "else", "do", "goto", "typeof", "__typeof__",
                      "__typeof", "_Alignof", "__alignof__", "defined"))
# Types whose values an expression can have without being the member itself.
SCALARS = frozenset(("bool", "_Bool", "char", "short", "int", "long",
                     "signed", "unsigned", "float", "double", "u_char",
                     "u_short", "u_int", "u_long", "u8", "u16", "u32", "u64",
                     "s8", "s16", "s32", "s64", "__be16", "__be32",
                     "__be64", "__le16", "__le32", "__le64", "boolean_t",
                     "size_t", "ssize_t", "off_t", "time_t", "sbintime_t",
                     "vm_offset_t", "vm_size_t", "vm_paddr_t", "bus_addr_t",
                     "bus_size_t", "caddr_t", "pid_t", "uid_t", "gid_t",
                     "device_t", "register_t", "intptr_t", "uintptr_t",
                     "int8_t", "int16_t", "int32_t", "int64_t", "uint8_t",
                     "uint16_t", "uint32_t", "uint64_t", "uint_t", "uchar_t",
                     "ushort_t", "ulong_t", "hrtime_t"))

# What stands behind a value that is only read.
READ_AFTER = frozenset(("==", "!=", "<", ">", "<=", ">=", "&&", "||", "+",
                        "-", "*", "/", "%", "&", "|", "^", "<<", ">>", "?",
                        ":", ";", ",", "]"))

# What stands before one, when a bracket closes behind it.
READ_BEFORE = frozenset(("==", "!=", "<", ">", "<=", ">=", "&&", "||", "+",
                         "-", "*", "/", "%", "&", "|", "^", "<<", ">>", "?",
                         ":", "!", "~", "="))

# Structures that nothing may take for ready when all their bytes are 0:
# the kernel expects a call that makes them, and one that ends them.
NOT_ZERO = frozenset(("lock_object", "mtx", "sx", "rwlock", "rmlock", "lock",
                      "mtx_padalign", "rwlock_padalign", "rmslock",
                      "callout", "task", "timeout_task", "cv", "sema",
                      "sysctl_ctx_list", "selinfo", "knlist", "gtask",
                      "grouptask"))
# Lists whose head points to itself when they are empty (queue(3)).
LAST = frozenset(("tqh_last", "stqh_last", "cstqh_last"))

HEADER = """\
/*
 * Members that the patch adds to a structure, for the code that uses them.
 * Written by kpatch-build (build --keep-layout); every source of the patch
 * was compiled with it.  A file with callbacks (--hooks) can include it
 * for the numbers and sizes below, after <sys/param.h>:
 *
 *	*(TYPE *)livepatch_member_ref(object, KPB_ID_STRUCTURE__MEMBER,
 *	    sizeof(TYPE)) = value;
 */
#ifndef KPB_MEMBERS_H
#define	KPB_MEMBERS_H
#pragma GCC system_header
void	*livepatch_member_ref(const void *, __UINTPTR_TYPE__, __SIZE_TYPE__);
const void *livepatch_member_peek(const void *, __UINTPTR_TYPE__);

/* The address of an object, which must be one of the type s. */
#define	KPB_OBJ(s, e)	((const void *)((__UINTPTR_TYPE__)(e) + 0 * sizeof(  \\
	struct { char c; _Static_assert(__builtin_types_compatible_p(	\\
	__typeof__(*(e)), s), "kpatch-build: a use of " #s); })))
/* The member, to read and write; and to read only: no record is made. */
#define	KPB_REF(s, t, id, e)	((struct t *)				\\
	livepatch_member_ref(KPB_OBJ(s, e), id, sizeof(struct t)))
#define	KPB_PEEK(s, t, id, e)	((const struct t *)			\\
	livepatch_member_peek(KPB_OBJ(s, e), id))
/* Two declarations of a member that code can take for one another. */
#define	KPB_SAME(a, b)	(__builtin_types_compatible_p(a, b) ||		\\
	(sizeof(a) == sizeof(b) && __builtin_classify_type(*(a *)0) == 1 && \\
	__builtin_classify_type(*(b *)0) == 1))
"""


class MemberError(ValueError):
    pass


# -- C source as tokens ------------------------------------------------------

def tokens(text):
    """The tokens of a source without its comments and blanks."""
    out = []
    line = -1
    fresh = True                # nothing stands on the line yet
    pos = 0
    for m in TOKEN.finditer(text):
        if m.start() != pos:
            raise MemberError("the source cannot be read")
        pos = m.end()
        kind = m.lastgroup
        if kind == "line":
            line, fresh = -1, True
        elif kind not in ("space", "comment"):
            if fresh and m.group() == "#":
                line = m.start()
            fresh = False
            out.append(Token(kind, m.group(), m.start(), line))
    return out


def words(toks):
    return tuple(t.text for t in toks)


def directives(toks):
    """{offset of a '#': the tokens behind it}."""
    out = {}
    for t in toks:
        if t.line >= 0 and t.pos != t.line:
            out.setdefault(t.line, []).append(t)
    return out


def match(toks, i):
    """The index of the bracket that closes the one at i; None: none does.
    Of two branches of an #if only one is counted when they do not agree."""
    want = [OPEN[toks[i].text]]
    line = toks[i].line
    for j in range(i + 1, len(toks)):
        t = toks[j]
        if t.line != line or t.kind != "mark":
            continue
        if t.text in OPEN:
            want.append(OPEN[t.text])
        elif t.text in CLOSE:
            if want.pop() != t.text:
                return None
            if not want:
                return j
    return None


class Definition:
    """The definition of a structure in a source: its tag or None; toks, all
    of the source; from the token first ('struct', or 'typedef' before it)
    to the last, its ';', with the body between the braces at open and
    close."""

    def __init__(self, tag, toks, first, body, close, last):
        self.tag = tag
        self.toks = toks
        self.first = first
        self.open = body
        self.close = close
        self.last = last

    def outside(self):
        """What is written around the body."""
        return words(self.toks[self.first:self.open + 1]) + \
            words(self.toks[self.close:self.last + 1])

    def body(self):
        return self.toks[self.open + 1:self.close]


def definitions(toks, name):
    """The definitions at the outermost level of a source of the structure
    that has a name, its tag or that of a typedef for it."""
    out = []
    depth = 0
    branches = []
    starts = directives(toks)
    i = 0
    begin = 0                   # of the declaration
    while i < len(toks):
        t = toks[i]
        if t.line >= 0:
            if t.pos == t.line and starts.get(t.pos):
                word = starts[t.pos][0].text
                if word in ("if", "ifdef", "ifndef"):
                    branches.append(depth)
                elif word in ("else", "elif") and branches:
                    depth = branches[-1]
                elif word == "endif" and branches:
                    branches.pop()
            i += 1
            if depth == 0 and begin == i - 1:
                begin = i
            continue
        if depth == 0 and t.text == "struct":
            d = definition_at(toks, i, begin)
            if d is not None:
                if d.tag == name or name in typedef_names(d):
                    out.append(d)
                i = begin = d.last + 1
                continue
        if t.text == "{":
            depth += 1
        elif t.text == "}":
            depth = max(0, depth - 1)
        if depth == 0 and t.text in (";", "}"):
            begin = i + 1
        i += 1
    return out


def definition_at(toks, i, begin):
    """The Definition whose 'struct' is at i, or None."""
    tag = None
    j = i + 1
    while j < len(toks) and toks[j].text != "{":
        t = toks[j]
        if t.line >= 0:
            return None
        if t.kind == "word" and t.text not in ATTRIBUTES:
            if tag is not None:
                return None
            tag = t.text
        elif t.text == "(":
            j = match(toks, j)
            if j is None:
                return None
        elif t.kind != "word":
            return None
        j += 1
    if j >= len(toks):
        return None
    close = match(toks, j)
    if close is None:
        return None
    last = close + 1
    while last < len(toks) and toks[last].text != ";":
        if toks[last].line >= 0 or toks[last].text in ("{", "}"):
            return None
        last += 1
    if last >= len(toks):
        return None
    first = i
    while first > begin and toks[first - 1].line < 0:
        first -= 1
    return Definition(tag, toks, first, j, close, last)


def typedef_names(d):
    """The names that a typedef gives the structure itself."""
    if d.toks[d.first].text != "typedef":
        return []
    # Any type before the names: that is what the braces are.
    names = [Token("word", "int", -1, -1)] + d.toks[d.close + 1:d.last]
    return [n for n, decl in declarators(names)
            if n and "*" not in words(decl) and "[" not in words(decl)]


# -- what a body declares ----------------------------------------------------

class Statement:
    """One declaration in the body of a structure, or a #define there.
    where: the conditions it stands under, [[directive, ...]] with the
    branches of an #if before its own; split: a directive is inside it."""

    def __init__(self, toks, where, split=False, define=None):
        self.toks = toks
        self.where = where
        self.split = split
        self.define = define    # the name, of a #define or an #undef

    def key(self):
        return words(self.toks), \
            tuple(tuple(map(words, level)) for level in self.where)


def statements(body):
    """The Statements of a body."""
    out = []
    where = []
    cur = []
    split = False
    begun = []
    depth = 0
    i = 0
    while i < len(body):
        t = body[i]
        if t.line >= 0:
            j = i
            while j < len(body) and body[j].line == t.line:
                j += 1
            line = body[i:j]
            i = j
            word = line[1].text if len(line) > 1 else ""
            if word in ("if", "ifdef", "ifndef"):
                where.append([line])
            elif word in ("elif", "else"):
                if not where:
                    raise MemberError("#%s without #if" % word)
                where[-1] = where[-1] + [line]
            elif word == "endif":
                if not where:
                    raise MemberError("#endif without #if")
                where.pop()
            elif word in ("define", "undef") and len(line) > 2:
                out.append(Statement(line, [list(w) for w in where],
                                     define=line[2].text))
                continue
            elif word:
                raise MemberError("a directive #%s" % word)
            split = split or bool(cur)
            continue
        i += 1
        if t.text in OPEN:
            depth += 1
        elif t.text in CLOSE:
            depth -= 1
        if t.text == ";" and depth == 0:
            if cur:
                out.append(Statement(cur, begun, split))
            cur, split = [], False
            continue
        if not cur:
            begun = [list(w) for w in where]
        cur.append(t)
    if cur or where:
        raise MemberError("a declaration that does not end")
    return out


def groups(toks):
    """toks with every bracketed group as one item: [[token, ...]]."""
    out = []
    i = 0
    while i < len(toks):
        j = i
        if toks[i].text in OPEN:
            j = match(toks, i)
            if j is None:
                raise MemberError("brackets that do not match")
        out.append(toks[i:j + 1])
        i = j + 1
    return out


def declarators(toks):
    """[(name or None, the tokens of a declaration of this one alone)] of
    a declaration without its ';'."""
    items = groups(toks)
    parts = [[]]
    for g in items:
        if g[0].text == ",":
            parts.append([])
        else:
            parts[-1].append(g)
    out = []
    spec = None
    for n, part in enumerate(parts):
        name, start = declared(part, n == 0)
        if n == 0:
            spec = part[:start]
        out.append((name, [t for g in (part if n == 0 else spec + part)
                           for t in g]))
    return out


def declared(part, first):
    """(name, where its declarator starts) in one of the parts of a
    declaration, as groups(); first: the part with the type."""
    ends = next((i for i, g in enumerate(part) if g[0].text in ("[", ":",
                                                                "=")),
                len(part))
    # (*name)(...), a pointer to a function; (*name)[...], to an array.
    for i, g in enumerate(part):
        if g[0].text == "(" and len(g) > 3 and g[1].text == "*" and \
                i + 1 < len(part) and part[i + 1][0].text in ("(", "["):
            inner = [t for t in g if t.kind == "word" and
                     t.text not in QUALIFIERS]
            if inner:
                while i > 0 and part[i - 1][0].text == "*":
                    i -= 1
                return inner[0].text, i
    found = [i for i, g in enumerate(part[:ends]) if g[0].kind == "word"
             and g[0].text not in QUALIFIERS]
    brace = max([i for i, g in enumerate(part[:ends]) if g[0].text == "{"]
                or [-1])
    found = [i for i in found if i > brace]
    while found:
        i = found[-1]
        called = i + 1 < len(part) and part[i + 1][0].text == "("
        if part[i][0].text in ATTRIBUTES or called:
            found.pop()
            continue
        break
    if not found or first and brace < 0 and \
            not any(g[0].kind == "word" for g in part[:found[-1]]):
        return None, len(part)
    at = start = found[-1]
    if first and brace < 0 and part[at - 1][0].text in (
            "struct", "union", "enum") and at == 1:
        return None, len(part)          # a declaration of the type only
    i = at - 1
    while i >= 0 and (part[i][0].text == "*" or
                      part[i][0].text in QUALIFIERS):
        if part[i][0].text == "*":
            start = i
        i -= 1
    return part[at][0].text, start


class Member:
    """A member that the patch adds: name, decl (tokens of a declaration of
    it alone), where (Statement.where)."""

    def __init__(self, struct, name, decl, where):
        self.struct = struct    # as C has it: "struct foo", or a typedef
        self.name = name
        self.decl = decl
        self.where = where
        self.uses = 0
        self.reads = 0

    @property
    def plain(self):
        return layout.plain(self.struct)

    @property
    def title(self):
        return "%s.%s" % (self.plain, self.name)

    @property
    def companion(self):
        return "kpb_%s__%s" % (self.plain, self.name)

    @property
    def text(self):
        return " ".join(words(self.decl))

    @property
    def id(self):
        """What tells it in the kernel: a later patch that has the member
        declared in the same way finds its values."""
        return zlib.crc32(("%s: %s" % (self.title, self.text)).encode(
            "utf-8", "replace"))

    @property
    def scalar(self):
        """Whether its value can be used without its place."""
        w = words(self.decl)
        if "[" in w or "(" in w or "{" in w:
            return False
        return "*" in w or any(x in SCALARS for x in w)

    @property
    def pointer(self):
        w = words(self.decl)
        return "*" in w and "[" not in w


class Change:
    """What a patch does to one definition: members, [Member]; gone,
    names of members only the old one has; others, [(name, old
    declaration, new declaration, where)] of those declared in another way;
    defines, [Statement] of the #defines only the new one has."""

    def __init__(self, struct):
        self.struct = struct
        self.members = []
        self.gone = []
        self.others = []
        self.defines = []


def members_of(body, what):
    """{name: (tokens, Statement)}, the keys of what declares no name, and
    the defines, of the body of a Definition."""
    named, plain, defines = collections.OrderedDict(), [], []
    try:
        for s in statements(body):
            if s.define is not None:
                defines.append(s)
                continue
            for name, decl in declarators(s.toks):
                if name is None:
                    plain.append(s.key())
                elif name in named:
                    if s.where == [] or named[name][1].where == []:
                        raise MemberError("'%s' is declared twice" % name)
                    # One for each branch of an #if.
                    named[name][2].append((decl, s))
                else:
                    named[name] = (decl, s, [])
    except MemberError as e:
        raise MemberError("%s: %s" % (what, e))
    return named, plain, defines


def compare(old, new):
    """The Change from one Definition to another."""
    if old.outside() != new.outside():
        raise MemberError("the patch changes what is written around the "
                          "members of the structure")
    struct = "struct " + new.tag if new.tag else typedef_names(new)[0]
    ch = Change(struct)
    was, was_plain, was_defines = members_of(old.body(), struct)
    now, now_plain, now_defines = members_of(new.body(), struct)
    if collections.Counter(was_plain) != collections.Counter(now_plain):
        raise MemberError("%s: the patch changes a part of the structure "
                          "that has no name" % struct)

    def told(entry):
        decl, s, more = entry
        return [(words(d), one.key()[1], one.split and one.key()[0])
                for d, one in [(decl, s)] + more]

    for name, entry in now.items():
        decl, s, more = entry
        if name in was:
            if told(entry) != told(was[name]):
                if more or was[name][2] or s.split or was[name][1].split or \
                        s.key()[1] != was[name][1].key()[1]:
                    raise MemberError("%s: the patch declares '%s' under "
                                      "other conditions" % (struct, name))
                ch.others.append((name, was[name][0], decl, s.where))
            continue
        if more or s.split:
            raise MemberError("%s: the new member '%s' is declared once for "
                              "each of several conditions" % (struct, name))
        ch.members.append(Member(struct, name, decl, s.where))
    ch.gone = [n for n in was if n not in now]
    for m in ch.members:
        for n in ch.gone:
            if words(m.decl) == tuple(m.name if w == n else w
                                      for w in words(was[n][0])):
                raise MemberError(
                    "%s: '%s' is gone and '%s' is declared as it was: if "
                    "the patch gives the member another name only, or the "
                    "new one can take what is in its place, that is for "
                    "--layout-ok" % (struct, n, m.name))
    left = collections.Counter(s.key() for s in was_defines)
    for s in now_defines:
        if left[s.key()]:
            left[s.key()] -= 1
        else:
            ch.defines.append(s)
    return ch


# -- the definition as it was ------------------------------------------------

LINE_MARK = "/*kpb-line %d*/"
MARKS = re.compile(r"/\*kpb-line (\d+)\*/")


def under(where, lines):
    """Lines under the conditions of a Statement.where."""
    out = [" ".join(words(d)) for level in where for d in level]
    return out + lines + ["#endif"] * len(where)


def old_definition(text, d, old_text, o, ch, used):
    """The text of a patched source with the old body in the definition d
    (o: that of the original source), and the structures for its new members
    behind it.  used: a function that tells of a name whether the patched
    sources have it anywhere else."""
    toks = d.toks
    body = old_text[o.toks[o.open].pos + 1:o.toks[o.close].pos]
    end = toks[d.last].pos + 1
    lines = []
    for s in ch.defines:
        w = [" ".join(words(s.toks[:2])), raw(text, s.toks[2:])]
        name = s.define
        lines += under(s.where, (["#undef " + name] if s.toks[1].text ==
                                 "define" else []) + [" ".join(w)])
    for m in ch.members:
        lines += under(m.where, ["struct %s { %s; };" % (m.companion,
                                                         m.text)])
    for name, was, now, where in ch.others:
        if not used(name):
            continue
        if ":" in words(was) or ":" in words(now):
            raise MemberError("%s: the patch changes the bit-field '%s' and "
                              "uses it" % (ch.struct, name))
        t = "kpb_%s__%s_new" % (layout.plain(ch.struct), name)
        lines += under(where, [
            "struct %s { %s; };" % (t, " ".join(words(now))),
            '_Static_assert(KPB_SAME(__typeof__(((%s *)0)->%s), '
            '__typeof__(((struct %s *)0)->%s)), "kpatch-build: the patch '
            'gives %s.%s another type");' % (
                ch.struct, name, t, name, layout.plain(ch.struct), name)])
    number = text.count("\n", 0, end) + 1
    return text[:toks[d.open].pos + 1] + body + \
        text[toks[d.close].pos:end] + "\n" + "".join(
            line + "\n" for line in lines) + LINE_MARK % number + text[end:]


def raw(text, toks):
    """What a source has from the first to the last of some tokens, on one
    line and without comments."""
    out = []
    end = None
    for t in toks:
        if end is not None and t.pos != end:
            out.append(" ")
        out.append(t.text)
        end = t.pos + len(t.text)
    return "".join(out)


def mentioned(toks, d=None):
    """The names that a source has outside the body of a definition."""
    a, b = (d.toks[d.open].pos, d.toks[d.close].pos) if d else (0, 0)
    return {t.text for t in toks if t.kind == "word" and not a < t.pos < b}


def finished(text):
    """The text for the compiler that makes the objects: behind a structure
    the numbers of the lines go on as in the patched source."""
    return MARKS.sub(lambda m: "\n#line %s\n" % m.group(1), text)


# -- uses of the new members -------------------------------------------------

Place = collections.namedtuple("Place", "path line col")

ERROR = re.compile(r"^(.+?):(\d+):(\d+): (error|fatal error|note): (.*)$")
NO_MEMBER = re.compile(r"no member named '(\w+)' in '(?:struct )?(\w+)'")
NO_FIELD = re.compile(r"field designator '(\w+)' does not refer to any "
                      r"field in type '(?:struct )?(\w+)'")


class Error:
    """An error of the compiler: its places, the outermost first, then those
    inside the macros it was made by."""

    def __init__(self, place, text):
        self.places = [place]
        self.text = text


def errors_of(output, cwd):
    """The errors in what clang writes (FLAGS)."""
    out = []
    for line in output.split("\n"):
        m = ERROR.match(line)
        if m is None:
            continue
        path, row, col, kind, text = m.groups()
        place = Place(os.path.realpath(os.path.join(cwd, path)), int(row),
                      int(col))
        if kind != "note":
            out.append(Error(place, text))
        elif out and text.startswith("expanded from macro"):
            out[-1].places.append(place)
    return out


# -w: warnings say nothing here; the rest: every error, one line each.
FLAGS = ["-fsyntax-only", "-w", "-ferror-limit=0", "-fno-spell-checking",
         "-fno-caret-diagnostics", "-fno-color-diagnostics",
         "-fmacro-backtrace-limit=0"]


class Source:
    """The text of a patched file while it is rewritten."""

    def __init__(self, path, text):
        self.path = path
        self.set(text)

    def set(self, text):
        self.text = text
        self.toks = tokens(text)
        self.at = {t.pos: i for i, t in enumerate(self.toks)}
        self.lines = [0]
        for m in re.finditer("\n", text):
            self.lines.append(m.end())

    def token(self, place):
        """The index of the token at a Place; None: none starts there."""
        if not 0 < place.line <= len(self.lines):
            return None
        return self.at.get(self.lines[place.line - 1] + place.col - 1)


def back(toks, i):
    """The index of the bracket that opens the one closed at i, or None."""
    want = []
    line = toks[i].line
    for j in range(i, -1, -1):
        t = toks[j]
        if t.line != line:
            if line >= 0:
                return None
            continue
        if t.kind != "mark":
            continue
        if t.text in CLOSE:
            want.append(CLOSE[t.text])
        elif t.text in OPEN:
            if want.pop() != t.text:
                return None
            if not want:
                return j
    return None


def before(toks, i):
    """The index of the token before i in the same text: code, or one
    directive; -1: there is none."""
    line = toks[i].line
    j = i - 1
    while j >= 0 and toks[j].line != line:
        if line >= 0:
            return -1
        j -= 1
    return j


def behind(toks, i):
    line = toks[i].line
    j = i + 1
    while j < len(toks) and toks[j].line != line:
        if line >= 0:
            return len(toks)
        j += 1
    return j


def is_type(toks):
    """Whether what stands in brackets is a type, of a cast: True, False,
    or None when the text does not tell."""
    w = words(toks)
    if not w:
        return False
    if w[0] in ("struct", "union", "enum", "const", "volatile") or \
            w[-1] == "*":
        return True
    if all(x in SCALARS or x in QUALIFIERS for x in w):
        return True
    if any(t.kind == "mark" for t in toks):
        return False
    return None


def expression(toks, i):
    """The index at which the operand of a '->' or '.' starts whose last
    token is at i: a name, brackets, with calls, indexes and members behind
    them."""
    while True:
        t = toks[i]
        if t.text == "]":
            i = back(toks, i)
            i = -1 if i is None else before(toks, i)
        elif t.text == ")":
            start = back(toks, i)
            if start is None:
                raise MemberError("brackets that do not match")
            prev = before(toks, start)
            p = toks[prev] if prev >= 0 else None
            if p is None or p.kind == "mark" and p.text not in (")", "]") \
                    or p.text in KEYWORDS or p.kind == "string":
                return start
            if p.kind == "word" and p.line >= 0 and \
                    p.pos == macro_name(toks, p.line):
                return start            # '#define SM (sc)->m'
            if p.text == ")":
                opened = back(toks, prev)
                if opened is None:
                    raise MemberError("brackets that do not match")
                lead = before(toks, opened)
                if lead >= 0 and toks[lead].text in KEYWORDS:
                    return start        # if (...) (p)->m
                if p.line >= 0 and lead >= 0 and toks[lead].pos == \
                        macro_name(toks, p.line) and glued(toks, lead):
                    return start        # '#define SM(p) (p)->m'
                cast = is_type(toks[opened + 1:prev])
                if cast is None:
                    raise MemberError("whether '(%s)' is a cast there" %
                                      " ".join(words(
                                          toks[opened + 1:prev])))
                if cast:
                    return start
            i = prev
        elif t.kind == "word":
            prev = before(toks, i)
            if prev < 0 or toks[prev].text not in ("->", "."):
                return i
            i = before(toks, prev)
        else:
            raise MemberError("the object there")
        if i < 0:
            raise MemberError("the object there")


def macro_name(toks, line):
    """The offset of the name that a #define gives; -1: it is none."""
    for i, t in enumerate(toks):
        if t.pos == line:
            if i + 2 < len(toks) and toks[i + 1].text == "define":
                return toks[i + 2].pos
            break
    return -1


def glued(toks, i):
    """Whether a bracket stands right behind a name: the parameters of a
    macro, not its text."""
    return i + 1 < len(toks) and toks[i + 1].text == "(" and \
        toks[i + 1].pos == toks[i].pos + len(toks[i].text)


def only_read(toks, start, end, pointer):
    """Whether the member that ends at a token is only read there, as far
    as the text around it proves that."""
    while True:
        prev, nxt = before(toks, start), behind(toks, end)
        p = toks[prev].text if prev >= 0 else ""
        n = toks[nxt].text if nxt < len(toks) else ""
        if p in ("++", "--") or p == "&" and not binary(toks, prev):
            return False
        if n in READ_AFTER or pointer and n in ("->", "[", "("):
            return True
        if n == ")" and p in READ_BEFORE:
            return True
        if p != "(" or n != ")":
            return False
        lead = before(toks, prev)
        if lead >= 0:
            t = toks[lead]
            if t.text in ("if", "while", "switch"):
                return True
            if t.text != "return" and (
                    t.kind != "mark" or t.text in (")", "]")):
                return False            # a call, or a macro
        start, end = prev, nxt


def binary(toks, i):
    """Whether an '&' has an operand before it."""
    prev = before(toks, i)
    return prev >= 0 and (toks[prev].kind in ("word", "number") and
                          toks[prev].text not in KEYWORDS or
                          toks[prev].text == "]")


class Rewriter:
    """The structures that keep their layout, their new members, and the
    sources that use them.  peek: whether a use that only reads is written
    so.  changes: [Change]; wide: the new members are named in a source that
    is not compiled by itself, so whatever includes it can have a use."""

    def __init__(self, sources, peek=True):
        self.peek = peek
        self.sources = {s.path: s for s in sources}
        self.members = {}       # (structure, member) -> Member
        self.changes = []
        self.wide = False

    def keep(self, name, originals, compiled):
        """Put the old definition of a structure back.  originals: {path:
        the text before the patches}; compiled: the paths of the sources
        that a command names."""
        m = NAME.match(name.strip())
        if m is None:
            raise MemberError("'%s' is not the name of a structure" % name)
        name = m.group(1)
        found = []
        for path, src in sorted(self.sources.items()):
            old = tokens(originals[path])
            news = definitions(src.toks, name)
            olds = definitions(old, name)
            if [words(d.body()) for d in news] == \
                    [words(d.body()) for d in olds]:
                continue
            if len(news) != 1 or len(olds) != 1:
                raise MemberError(
                    "%s defines %s %d time(s) with the patch and %d without "
                    "it; one definition can keep its layout" % (
                        path, name, len(news), len(olds)))
            found.append((path, src, news[0], olds[0]))
        if not found:
            raise MemberError("the patch does not change the definition of a "
                              "structure %s" % name)
        if len(found) > 1:
            raise MemberError("the patch changes a structure %s in %s" % (
                name, " and in ".join(f[0] for f in found)))
        path, src, new, old = found[0]
        try:
            ch = compare(old, new)
            named = {p: mentioned(s.toks, new if p == path else None)
                     for p, s in self.sources.items()}
            text = old_definition(src.text, new, originals[path], old, ch,
                                  lambda n: any(n in w
                                                for w in named.values()))
        except MemberError as e:
            raise MemberError("%s: %s" % (path, e))
        news = {m.name for m in ch.members}
        self.wide = self.wide or any(
            news & w for p, w in named.items() if p not in compiled)
        src.set(text)
        self.add(ch)

    def add(self, change):
        self.changes.append(change)
        for m in change.members:
            self.members[layout.plain(change.struct), m.name] = m
        ids = {}
        for m in self.members.values():
            other = ids.setdefault(m.id, m)
            if other is not m:
                raise MemberError("%s and %s have one number" % (
                    other.title, m.title))

    def step(self, errors):
        """Rewrite the uses that some Errors name.  Returns the errors that
        are none; when there are only those, nothing was changed."""
        left = []
        edits = {}              # path -> {(offset, order): (length, text)}
        for e in errors:
            m = NO_MEMBER.search(e.text)
            field = NO_FIELD.search(e.text) if m is None else None
            got = m or field
            member = None if got is None else \
                self.members.get((got.group(2), got.group(1)))
            if member is None:
                left.append(e)
                continue
            if field is not None:
                raise MemberError(
                    "%s: an initializer gives the new member %s its value: "
                    "an object that is made so cannot have it beside "
                    "itself" % (said(e.places[0]), member.title))
            self.use(e, member, edits)
        for path, todo in edits.items():
            src = self.sources[path]
            text = src.text
            for (pos, _order), (n, new) in sorted(todo.items(),
                                                  reverse=True):
                text = text[:pos] + new + text[pos + n:]
            src.set(text)
        return left

    def use(self, error, member, edits):
        src, i = self.place(error, member)
        toks = src.toks
        arrow = before(toks, i)
        try:
            start = expression(toks, before(toks, arrow))
        except MemberError as e:
            raise MemberError("%s: cannot tell %s, a use of the new member "
                              "%s" % (said(error.places[0]), e,
                                      member.title))
        todo = edits.setdefault(src.path, {})
        end = toks[i].pos + len(toks[i].text)
        if (toks[arrow].pos, 0) in todo or (toks[start].pos, 1) in todo \
                or (end, 0) in todo:
            return      # the same text once more, or for the next round
        read = self.peek and member.scalar and \
            only_read(toks, start, i, member.pointer)
        member.uses += 1
        member.reads += read
        amp = "&" if toks[arrow].text == "." else ""
        head = "%s(%s, %s, %#xUL, %s(" % (
            "((void)0, KPB_PEEK" if read else "KPB_REF", member.struct,
            member.companion, member.id, amp)
        todo[toks[start].pos, 1] = (0, head)
        todo[toks[arrow].pos, 0] = (len(toks[arrow].text), "))->")
        if read:
            todo[end, 0] = (0, ")")

    def place(self, error, member):
        """(Source, index of the member's name) for a use."""
        for place in error.places:
            src = self.sources.get(place.path)
            i = None if src is None else src.token(place)
            if i is None or src.toks[i].text != member.name:
                continue
            arrow = before(src.toks, i)
            if arrow >= 0 and src.toks[arrow].text in ("->", "."):
                return src, i
        raise MemberError(
            "%s: the new member %s is used in a way that cannot be written "
            "for one beside its object (offsetof(), or its name is an "
            "argument of a macro)" % (said(error.places[0]), member.title))

    def used(self):
        return [m for _k, m in sorted(self.members.items())
                if m.uses]


def said(place):
    return "%s:%d" % (place.path, place.line)


OURS = re.compile(r'"?kpatch-build: ([^"]*)')


def refused(error):
    """An error that is none of a new member, for the user."""
    m = OURS.search(error.text)
    if m is None:
        return "%s: %s" % (said(error.places[0]), error.text)
    text = m.group(1)
    if text.startswith("a use of "):
        text = "a macro that uses a new member of %s serves another " \
            "structure too" % text[len("a use of "):]
    return "%s: %s" % (said(error.places[0]), text)


# -- what the objects say ----------------------------------------------------

def sizes(members, paths):
    """{Member: bytes} of the members that the code of some objects uses.
    Raises MemberError for one the kernel cannot keep."""
    out = {}
    for path in paths:
        try:
            types = layout.Types(path, True)
        except (dwarf.DwarfError, elf.ElfError) as e:
            raise MemberError("the debug information cannot be read: %s" % e)
        for m in members:
            found = types.by_name.get("struct " + m.companion, ())
            name = on_stack(types, m.struct) if found else None
            if name is not None:
                raise MemberError(
                    "the patched code that uses %s has an object of %s on "
                    "the stack ('%s'), where the kernel keeps nothing beside "
                    "it" % (m.title, m.struct, name))
            for off in found:
                entry = types.dw.entries[off]
                size = entry.attrs.get(dwarf.AT_BYTE_SIZE, 0)
                if out.setdefault(m, size) != size:
                    raise MemberError("%s has another size in another "
                                      "file" % m.title)
                if not size:
                    raise MemberError("%s has no size" % m.title)
                if size > MAX_SIZE:
                    raise MemberError("%s has %d bytes; the kernel side "
                                      "keeps %d for a member at most" % (
                                          m.title, size, MAX_SIZE))
                bad = needs_making(types, entry)
                if bad:
                    raise MemberError(
                        "%s has %s in it, which has to be made by a call: "
                        "that of an object that is there already never was"
                        % (m.title, bad))
    return out


def on_stack(types, struct):
    """The name of a variable on the stack that is, or holds, an object of a
    structure; None: there is none."""
    for e in types.dw.entries.values():
        if e.tag == dwarf.TAG_VARIABLE and \
                e.attrs.get(dwarf.AT_PLACE) == 0 and \
                holds(types, e, struct):
            return e.name or "?"
    return None


def holds(types, entry, struct, depth=0):
    """Whether the type of an entry is a structure, or has one inside."""
    to = types.dw.bare(entry.attrs.get(dwarf.AT_TYPE))
    while to is not None and to.tag == dwarf.TAG_ARRAY:
        to = types.dw.bare(to.attrs.get(dwarf.AT_TYPE))
    if to is None or to.tag not in dwarf.KINDS or depth > layout.DEPTH:
        return False
    return types.name(to) == struct or any(
        holds(types, m, struct, depth + 1) for m in to.children
        if m.tag == dwarf.TAG_MEMBER)


def needs_making(types, entry, depth=0):
    """The structure of NOT_ZERO, or the list, that a type holds; None."""
    for m in entry.children:
        if m.tag != dwarf.TAG_MEMBER:
            continue
        if m.name in LAST:
            return "the head of a list that points to itself"
        to = types.dw.bare(m.attrs.get(dwarf.AT_TYPE))
        while to is not None and to.tag == dwarf.TAG_ARRAY:
            to = types.dw.bare(to.attrs.get(dwarf.AT_TYPE))
        if to is None or to.tag not in dwarf.KINDS or \
                depth > layout.DEPTH:
            continue
        if to.name in NOT_ZERO:
            return "a struct " + to.name
        got = needs_making(types, to, depth + 1)
        if got:
            return got
    return None


# -- what goes into the module -----------------------------------------------

def header(members):
    """kpb_members.h, which every source of the patch is compiled with."""
    out = [HEADER]
    for m in members:
        out.append("/* %s; */\n#define\tKPB_ID_%s__%s\t%#xUL\n" % (
            m.text.replace("*/", "* /"), m.plain, m.name, m.id))
    out.append("#endif\n")
    return "".join(out)


HOOKS = """\
/*
 * The members that the patch adds to a structure, for the kernel side
 * (<sys/livepatch.h>).  Written by kpatch-build (build --keep-layout).
 */

#include <sys/param.h>
#include <sys/systm.h>
#include <sys/kernel.h>
#include <sys/livepatch.h>

int	kpb_members_pre_patch(void);
void	kpb_members_post_patch(int);
void	kpb_members_post_unpatch(int);
%(protos)s
static const struct livepatch_member kpb_members[] = {
%(rows)s};

int
kpb_members_pre_patch(void)
{
	int error;

	error = livepatch_members_add(kpb_members, nitems(kpb_members));
%(pre_patch)s	return (error);
}

void
kpb_members_post_patch(int error)
{

%(post_patch)s	if (error != 0)
		livepatch_members_remove(kpb_members, nitems(kpb_members));
}

void
kpb_members_post_unpatch(int error)
{

%(post_unpatch)s	if (error == 0)
		livepatch_members_remove(kpb_members, nitems(kpb_members));
}
"""
PROTOS = {"pre_patch": "int\t%s(void);\n", "post_patch": "void\t%s(int);\n",
          "post_unpatch": "void\t%s(int);\n"}


def hooks_file(found, hooks):
    """(text of kpb_members.c, the hooks of the patch then); found: {Member:
    size}; hooks: those the user named, which it calls."""
    own = {h: hooks.get(h) for h in PROTOS}
    text = HOOKS % {
        "protos": "".join(PROTOS[h] % own[h] for h in sorted(PROTOS)
                          if own[h]),
        "rows": "".join('\t{ "%s", %#xUL, %d },\n' % (m.title, m.id, size)
                        for m, size in sorted(found.items(),
                                              key=lambda x: x[0].title)),
        "pre_patch": "" if not own["pre_patch"] else
        "\tif (error != 0)\n\t\treturn (error);\n\terror = %s();\n"
        "\tif (error != 0)\n\t\tlivepatch_members_remove(kpb_members,\n"
        "\t\t    nitems(kpb_members));\n" % own["pre_patch"],
        "post_patch": "" if not own["post_patch"] else
        "\t%s(error);\n" % own["post_patch"],
        "post_unpatch": "" if not own["post_unpatch"] else
        "\t%s(error);\n" % own["post_unpatch"]}
    return text, dict(hooks, **{h: "kpb_members_" + h for h in PROTOS})
