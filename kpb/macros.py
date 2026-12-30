"""macros.py — macros to which a patch gives another value (kpatch-build)

A constant of an enumeration is in the debug information (layout.py), a
constant that is a macro is nowhere in an object: a flag that a patch gives
another bit, a state with another number, a size.  The objects that are there
hold the old ones, and the new code takes them for the new.

changed() reads the sources before and after the patches for the names of
such macros, so that nothing more is done for the many patches that change
none.  values() asks the preprocessor of the build what each of them stands
for at the end of a source file, once with the patched tree and once with
the original one, and constant() works that out as C does.  moved() is the
difference.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import re

# Before each value in the output of the preprocessor.  What a macro stands
# for is in one line behind it, whatever lines the macro has.
MARK = "kpb_macro_value"

COMMENT = re.compile(r"//[^\n]*|/\*.*?(?:\*/|\Z)|"
                     r"\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'", re.S)
DIRECTIVE = re.compile(r"^[ \t]*#[ \t]*(\w+)[ \t]*(.*?)[ \t]*$", re.M)
NAME = re.compile(r"([A-Za-z_]\w*)(\(?)[ \t]*(.*)", re.S)
CHOICES = ("if", "ifdef", "ifndef", "elif", "elifdef", "elifndef", "else",
           "endif", "undef")

TOKEN = re.compile(
    r"\s*(?:(0[xX][0-9a-fA-F]+|0[bB][01]+|[0-9]+)([uUlL]*)(?![\w.])|"
    r"(L|u8|u|U)?'((?:\\.|[^'\\])+)'|"
    r"([A-Za-z_]\w*)|"
    r"(<<|>>|<=|>=|==|!=|&&|\|\||[-+*/%&|^~!<>?:()]))")
SUFFIX = {"", "u", "l", "ul", "lu", "ll", "ull", "llu"}
ESCAPES = {"n": 10, "t": 9, "r": 13, "a": 7, "b": 8, "f": 12, "v": 11,
           "0": 0, "\\": 92, "'": 39, '"': 34, "?": 63}
# (bits, is it unsigned) of the types a constant is cast to.
TYPES = {"bool": (1, True), "_Bool": (1, True),
         "u_char": (8, True), "u_short": (16, True), "ushort": (16, True),
         "u_int": (32, True), "uint": (32, True), "u_long": (64, True),
         "size_t": (64, True), "ssize_t": (64, False), "off_t": (64, False),
         "uintptr_t": (64, True), "intptr_t": (64, False),
         "vm_offset_t": (64, True), "vm_paddr_t": (64, True),
         "vm_size_t": (64, True), "register_t": (64, False),
         "uintmax_t": (64, True), "intmax_t": (64, False)}
for _n in (8, 16, 32, 64):
    TYPES["uint%d_t" % _n] = TYPES["u_int%d_t" % _n] = (_n, True)
    TYPES["int%d_t" % _n] = (_n, False)
WORDS = frozenset(("char", "short", "int", "long", "signed", "unsigned",
                   "const", "volatile"))
INT, UINT = (32, False), (32, True)
LONG, ULONG = (64, False), (64, True)
LEVELS = (("||",), ("&&",), ("|",), ("^",), ("&",), ("==", "!="),
          ("<", ">", "<=", ">="), ("<<", ">>"), ("+", "-"), ("*", "/", "%"))
DEEP = 100                      # parentheses in parentheses


def plain(text):
    """The source without its comments, a logical line in each line."""
    text = re.sub(r"\\[ \t]*\r?\n", " ", text)
    return COMMENT.sub(lambda m: " " if m.group()[0] == "/" else m.group(),
                       text)


def macros(text):
    """({name: [what it stands for]} of the macros without arguments, the
    directives that choose between them) of a source file."""
    found, choices = {}, []
    for word, rest in DIRECTIVE.findall(plain(text)):
        if word == "define":
            m = NAME.match(rest)
            if m and not m.group(2):
                found.setdefault(m.group(1), []).append(
                    " ".join(m.group(3).split()))
        elif word in CHOICES:
            choices.append((word, " ".join(rest.split())))
    return found, choices


def changed(texts):
    """The names of macros that a patch may give another value, of [(a file
    before it, after it)]: those it defines in another way, and all of a
    file in which it changes what chooses between definitions."""
    names = set()
    for before, after in texts:
        if before == after:
            continue
        (old, old_choices), (new, new_choices) = macros(before), macros(after)
        names.update(n for n in old if n in new and
                     (old[n] != new[n] or old_choices != new_choices))
    return sorted(names)


def probe(source, names):
    """A source file that has the preprocessor tell what the names stand for
    at the end of another."""
    out = ['#include "%s"' % source]
    for n in names:
        out += ["#ifdef " + n, '%s "%s" %s' % (MARK, n, n), "#endif"]
    return "\n".join(out) + "\n"


def values(text):
    """{name: what it stands for} from the output for probe()."""
    out = {}
    for m in re.finditer(r'^[ \t]*%s[ \t]*"(\w+)"[ \t]*(.*?)[ \t]*$' % MARK,
                         text, re.M):
        out[m.group(1)] = m.group(2)
    return out


def moved(old, new):
    """[(name, number, number with the patch)] of two of values()."""
    out = []
    for name in sorted(old):
        if name not in new or old[name] == new[name]:
            continue
        was, now = constant(old[name]), constant(new[name])
        if was is not None and now is not None and was != now:
            out.append((name, was, now))
    return out


def other_values(known, files, most=4):
    """The warning about them: {name: (number, number with the patch)}."""
    def some(what, n):
        return ", ".join(what[:n]) + (" and %d more" % (len(what) - n)
                                      if len(what) > n else "")

    def pair(was, now):
        flags = all(n >= 0 and n & (n - 1) == 0 for n in (was, now))
        return ("%#x (was %#x)" if flags and max(was, now) > 9 else
                "%d (was %d)") % (now, was)

    return ("macros have other values in the new code of %s: %s.  Where an "
            "object that is there holds the old one, the new code takes it "
            "for something else, and the old code the new one once the patch "
            "is disabled" % (some(files, 3), some([
                "%s %s" % (n, pair(*known[n])) for n in sorted(known)],
                                                  most)))


def constant(text):
    """The number of a constant expression of C, or None of anything
    else."""
    try:
        got = Reader(text).whole()
    except (NotConstant, RecursionError):
        return None
    return None if got is None else got[0]


class NotConstant(ValueError):
    """What is there is no constant expression, or none that is known."""


def fit(n, kind):
    """A number as an object of a type holds it."""
    bits, unsigned = kind
    if bits == 1:
        return int(n != 0), kind
    n &= (1 << bits) - 1
    if not unsigned and n >> (bits - 1):
        n -= 1 << bits
    return n, kind


def promoted(a):
    return a if a is None or a[1][0] >= 32 else (a[0], INT)


def together(a, b):
    """The type of what two operands give."""
    if a[1][0] == b[1][0]:
        return a[1][0], a[1][1] or b[1][1]
    return max(a[1], b[1])


class Reader:
    """Reads one expression.  A value is (number, type), or None where C has
    none (a division by zero)."""

    def __init__(self, text):
        self.toks = []
        at = 0
        text = text.rstrip()
        while at < len(text):
            m = TOKEN.match(text, at)
            if m is None:
                raise NotConstant(text[at:at + 20])
            self.toks.append(m)
            at = m.end()
        self.at = 0
        self.depth = 0

    def next(self):
        """The operator or name that is next, or None."""
        if self.at >= len(self.toks):
            return None
        m = self.toks[self.at]
        return m.group(6) or m.group(5)

    def take(self, *what):
        got = self.next()
        if got is None or got not in what:
            return None
        self.at += 1
        return got

    def need(self, what):
        if not self.take(what):
            raise NotConstant(what)

    def whole(self):
        got = promoted(self.choice())
        if self.at != len(self.toks):
            raise NotConstant("more")
        return got

    def choice(self):
        self.depth += 1
        if self.depth > DEEP:
            raise NotConstant("too deep")
        cond = self.level(0)
        if self.take("?"):
            a = promoted(self.choice())
            self.need(":")
            b = promoted(self.choice())
            cond = None if None in (cond, a, b) else \
                fit((a if cond[0] else b)[0], together(a, b))
        self.depth -= 1
        return cond

    def level(self, n):
        if n == len(LEVELS):
            return self.unary()
        a = self.level(n + 1)
        while True:
            op = self.take(*LEVELS[n])
            if op is None:
                return a
            a = binary(op, a, self.level(n + 1))

    def cast(self):
        """The type in parentheses that is next, or None."""
        i = self.at + 1
        words = []
        while i < len(self.toks) and self.toks[i].group(5):
            words.append(self.toks[i].group(5))
            i += 1
        if not words or i >= len(self.toks) or self.toks[i].group(6) != ")":
            return None
        kind = None
        core = [w for w in words if w not in ("const", "volatile")]
        if len(core) == 1 and core[0] in TYPES:
            kind = TYPES[core[0]]
        elif core and all(w in WORDS for w in core):
            bits = 8 if "char" in core else 16 if "short" in core else \
                64 if "long" in core else 32
            if bits == 8 and "signed" not in core and "unsigned" not in core:
                return None             # not the same on every machine
            kind = bits, "unsigned" in core
        if kind is None:
            raise NotConstant(" ".join(words))
        self.at = i + 1
        return kind

    def unary(self):
        self.depth += 1
        if self.depth > DEEP:
            raise NotConstant("too deep")
        got = self.operand()
        self.depth -= 1
        return got

    def operand(self):
        op = self.take("-", "+", "~", "!")
        if op:
            a = promoted(self.unary())
            if a is None:
                return None
            if op == "!":
                return int(not a[0]), INT
            n = {"-": -a[0], "+": a[0], "~": ~a[0]}[op]
            got = fit(n, a[1])
            return got if a[1][1] or got[0] == n else None
        if self.next() == "(":
            kind = self.cast()
            if kind is not None:
                a = self.unary()
                return None if a is None else fit(a[0], kind)
            self.at += 1
            got = self.choice()
            self.need(")")
            return got
        if self.at >= len(self.toks) or self.next() is not None:
            raise NotConstant("no operand")
        m = self.toks[self.at]
        self.at += 1
        return character(m) if m.group(1) is None else \
            literal(m.group(1), m.group(2).lower())


def literal(digits, suffix):
    if suffix not in SUFFIX:
        raise NotConstant(suffix)
    low = digits.lower()
    if low.startswith("0x"):
        n = int(low[2:], 16)
    elif low.startswith("0b"):
        n = int(low[2:], 2)
    elif low.startswith("0"):
        if low.strip("01234567"):
            raise NotConstant(digits)
        n = int(low, 8)
    else:
        if len(low) > 20:
            raise NotConstant(digits)
        n = int(low)
    kinds = [INT, UINT, LONG, ULONG]
    if "l" in suffix:
        kinds = kinds[2:]
    if "u" in suffix:
        kinds = [k for k in kinds if k[1]]
    elif not low.startswith("0"):
        kinds = [k for k in kinds if not k[1]]
    for kind in kinds:
        if n < 1 << (kind[0] - (not kind[1])):
            return n, kind
    raise NotConstant(digits)


def character(m):
    text = m.group(4)
    if m.group(3) is not None:
        raise NotConstant("wide")
    if text[0] != "\\":
        code = ord(text) if len(text) == 1 else 128
    elif len(text) == 2:
        code = ESCAPES.get(text[1], 128) if text[1] not in "1234567" else \
            int(text[1])
    elif text[1] in "xX":
        code = int(text[2:], 16) \
            if re.match(r"[0-9a-fA-F]{1,2}\Z", text[2:]) else 128
    else:
        code = int(text[1:], 8) if re.match(r"[0-7]{1,3}\Z", text[1:]) \
            else 128
    if code > 127:
        raise NotConstant(text)         # its sign is the machine's
    return code, INT


def binary(op, a, b):
    if op in ("&&", "||"):
        for v in (a, b):
            if v is None:
                return None
            if bool(v[0]) == (op == "||"):
                return int(op == "||"), INT
        return int(op == "&&"), INT
    a, b = promoted(a), promoted(b)
    if a is None or b is None:
        return None
    if op in ("<<", ">>"):
        bits, unsigned = a[1]
        if not 0 <= b[0] < bits or (a[0] < 0 and op == "<<"):
            return None
        if op == ">>":
            return a[0] >> b[0], a[1]
        # A bit that is put into the sign is what the kernel's compilers
        # make of 1 << 31.
        return fit(a[0] << b[0], a[1])
    kind = together(a, b)
    x, y = fit(a[0], kind)[0], fit(b[0], kind)[0]
    if op in ("==", "!=", "<", ">", "<=", ">="):
        return int({"==": x == y, "!=": x != y, "<": x < y, ">": x > y,
                    "<=": x <= y, ">=": x >= y}[op]), INT
    if op in ("/", "%"):
        if y == 0:
            return None
        q = abs(x) // abs(y)
        q = -q if (x < 0) != (y < 0) else q
        n = q if op == "/" else x - q * y
    else:
        n = {"+": x + y, "-": x - y, "*": x * y, "&": x & y, "|": x | y,
             "^": x ^ y}[op]
    got = fit(n, kind)
    return got if kind[1] or got[0] == n else None
