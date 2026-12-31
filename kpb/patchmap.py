"""patchmap.py — old-to-new line numbers of the files a patch changes (kpatch-build)

On kernels with WITNESS or INVARIANTS, lock and assertion macros pass
__LINE__ to the kernel, so a patch that adds or removes lines changes the
code of every function below them in the file, although their source is
the same.  kpb/diff.py uses a LineContext to recognize such functions:
the patch touches no line of the function, and its code differs only in
immediates where old is a line inside a function the patch does not touch
and map(old) == new.  The map comes from the file before the patches and
after them, the function extents from the first
(style(9) layout: name at the start of a line, body closed by a "}" at
the start of a line).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import difflib
import re

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def read_text(path):
    """A diff or a C source as it is: only a newline ends a line."""
    with open(path, errors="replace", newline="\n") as fh:
        return fh.read()


def split_lines(text):
    """The lines of a text as patch(1) and the compiler count them.  Not
    str.splitlines(), for which a form feed (which old sources have
    between functions) ends a line too."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines]


def walk(text):
    """[(old name, new name, [hunk])] of the files in a unified diff; a
    hunk is (old start, old count, new start, new count, lines).  The
    lines of a hunk are taken by its counts: one that was removed may
    look like a header ("-- x" of an SQL file, "--- x" in the diff)."""
    lines = split_lines(text)
    files = []
    old = None
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.startswith("--- "):
            old = line[4:].split("\t")[0].strip()
        elif line.startswith("+++ "):
            files.append((old, line[4:].split("\t")[0].strip(), []))
            old = None
        m = HUNK.match(line)
        if m is None or not files:
            continue
        ostart, nstart = int(m.group(1)), int(m.group(3))
        ocount = 1 if m.group(2) is None else int(m.group(2))
        ncount = 1 if m.group(4) is None else int(m.group(4))
        body = []
        o = n = 0
        while i < len(lines) and (o < ocount or n < ncount):
            b = lines[i]
            tag = b[:1]
            if tag == "\\":                  # "\ No newline at end"
                i += 1
                continue
            if tag not in (" ", "-", "+") and b != "":
                break
            body.append(b)
            if tag != "+":
                o += 1
            if tag != "-":
                n += 1
            i += 1
        files[-1][2].append((ostart, ocount, nstart, ncount, body))
    return files


def stripped(name, strip):
    """The name of a file in a diff without its first strip directories."""
    return "/".join(name.split("/")[strip:])


class LineMap:
    """Maps a line of the old text of a file to the new one (from 1).
    Made from the two texts and not from the numbers in a diff: patch(1)
    finds the place of a hunk by its lines, and several patches may
    change one file, each with the numbers of the text before it."""

    def __init__(self, old, new):
        a, b = split_lines(old), split_lines(new)
        self.new_line = to = [None] * len(a)        # both from 0
        first = 0
        while first < min(len(a), len(b)) and a[first] == b[first]:
            to[first] = first
            first += 1
        last, delta = len(a), len(b) - len(a)
        while last > first and last + delta > first and \
                a[last - 1] == b[last + delta - 1]:
            last -= 1
            to[last] = last + delta
        if last > first and last + delta > first:
            for i, j, n in difflib.SequenceMatcher(
                    None, a[first:last],
                    b[first:last + delta]).get_matching_blocks():
                for k in range(n):
                    to[first + i + k] = first + j + k
        self._slide(a, b)
        # Old lines with new ones before them that are none of them; a
        # line that was changed has them, too.
        self.inserted = set()
        prev = -1
        for i, j in enumerate(to + [len(b)]):
            if j is not None:
                if j != prev + 1:
                    self.inserted.add(i + 1)
                prev = j

    def _slide(self, a, b):
        """Lines that were added or taken away between two others can
        often be named in several ways: of a function put after another,
        the "}" before it may be the added one.  Take the last way, as
        diff(1) does, which leaves the function before it whole."""
        to = self.new_line
        i, prev = 0, -1
        while i < len(a):
            if to[i] is None:
                end = i
                while end < len(a) and to[end] is None:
                    end += 1
                if end < len(a) and to[end] == prev + 1:
                    while end < len(a) and to[end] is not None and \
                            to[end] == prev + 1 and a[i] == a[end]:
                        to[i], to[end] = to[end], None
                        prev += 1
                        i += 1
                        end += 1
                i = end
                continue
            while i < len(a) and to[i] is not None and to[i] > prev + 1 and \
                    b[prev + 1] == b[to[i]]:
                to[i] = prev = prev + 1
                i += 1
            if i < len(a) and to[i] is not None:
                prev = to[i]
                i += 1

    def __call__(self, line):
        """The new number of a line, None when the patch changes it."""
        if not 1 <= line <= len(self.new_line) or \
                self.new_line[line - 1] is None:
            return None
        return self.new_line[line - 1] + 1

    def leaves(self, first, last):
        """Whether the lines first to last stay as they are, with nothing
        between them."""
        return None not in self.new_line[first - 1:last] and \
            not any(first < i <= last for i in self.inserted)


# A function definition in style(9) or on one line: the name is the last
# identifier before "(" on a line that starts at column 0.
DEF = re.compile(r"^(?:[A-Za-z_][\w \t\*]*[\s\*])?([A-Za-z_]\w*)\s*\(")
NOT_FUNCS = frozenset(("if", "for", "while", "switch", "return", "sizeof",
                       "do", "else", "case", "typedef"))
# Another name for a function from here on, as kernel/patches/ gives one to
# a function of the kernel that it puts itself before.
RENAME = re.compile(r"^#\s*define\s+([A-Za-z_]\w*)\((\w+)\)\s+"
                    r"([A-Za-z_]\w*)\(\2\)\s*$")


def function_extents(text):
    """{name: (first line, last line)} of the function definitions found
    in C source text; lines count from 1.  The name is the one in the
    object: a macro of the file may give a function another."""
    lines = split_lines(text)
    out = {}
    names = {}
    i = 0
    while i < len(lines):
        m = RENAME.match(lines[i])
        if m:
            names[m.group(1)] = m.group(3)
        m = DEF.match(lines[i])
        if not m or m.group(1) in NOT_FUNCS or \
                lines[i].rstrip().endswith(";"):
            i += 1
            continue
        # The body opens on this line or on a "{" line within a few lines
        # (arguments over several lines, K&R declarations).
        j = i
        while j < len(lines) and j < i + 15 and \
                not lines[j].rstrip().endswith("{") and \
                not lines[j].rstrip().endswith(";"):
            j += 1
        if j >= len(lines) or not lines[j].rstrip().endswith("{"):
            i += 1
            continue
        k = j + 1
        while k < len(lines) and not lines[k].startswith("}"):
            k += 1
        if k < len(lines):
            name = m.group(1)
            out.setdefault(names.get(name, name), (i + 1, k + 1))
        i = k + 1
    return out


NUMBER = re.compile(r"\b(?:0[xX][0-9a-fA-F]{1,8}|\d{1,10})")


class LineContext:
    """What diff.py needs to tell a __LINE__-only change: the line map of
    the source file and the extents of its functions before the patch
    (old and new: the texts)."""

    def __init__(self, old, new):
        self.map = LineMap(old, new)
        self.untouched = {
            name: extent for name, extent in function_extents(old).items()
            if self.map.leaves(*extent)}
        a, b = split_lines(old), split_lines(new)
        kept = set(self.map.new_line)
        self.numbers = [
            {int(n, 16 if n[:2] in ("0x", "0X") else 10)
             for line in lines for n in NUMBER.findall(line)}
            for lines in (
                [ln for ln, to in zip(a, self.map.new_line) if to is None],
                [ln for j, ln in enumerate(b) if j not in kept])]

    def function_untouched(self, name):
        return name in self.untouched

    def moved(self, old, new):
        """Whether the number old in the code is that of a line in a
        function the patch does not touch, and new what this line has
        now; not when the patch changes such a number in the source."""
        return self.map(old) == new and \
            any(a <= old <= b for a, b in self.untouched.values()) and \
            not (old in self.numbers[0] and new in self.numbers[1])


# What a scan of C code for declarations has to step over or stop at.
C_TOKEN = re.compile(r"""/\*.*?(?:\*/|\Z) | //[^\n]* |
                         "(?:\\.|[^"\\\n])*" | '(?:\\.|[^'\\\n])*' |
                         [A-Za-z_]\w* | \S""", re.S | re.X)


WORD = re.compile(r"[A-Za-z_]\w*")


def static_declarations(text):
    """[(first line, last line, {identifiers})] of the declarations with
    'static' in a piece of C code; lines count from 0.  The names are
    all the words of one, types and initializers too; of a function
    those before its body."""
    out = []
    first = None
    names, depth, before = set(), 0, ""
    for m in C_TOKEN.finditer(text):
        tok = m.group(0)
        if tok[:2] in ("/*", "//"):
            continue
        if first is None:
            if tok == "static":
                first = text.count("\n", 0, m.start())
                names, depth = set(), 0
        elif tok == "{" and not depth and before == ")" or \
                tok == ";" and not depth or tok == "}" and not depth:
            out.append((first, text.count("\n", 0, m.start()), names))
            first = None
        elif tok in "{}":
            depth += 1 if tok == "{" else -1
        elif WORD.match(tok):
            names.add(tok)
        before = tok
    if first is not None:
        out.append((first, text.count("\n"), names))
    return out


class Touched:
    """What the lines that a patch adds and removes name.  declared: the
    words of the static declarations that such a line belongs to (one it
    adds, takes away, moves or changes); words: every identifier in
    them."""

    def __init__(self, texts=()):
        self.declared = set()
        self.words = set()
        for text in texts:
            for _old, _new, hunks in walk(text):
                for hunk in hunks:
                    self.add_hunk(hunk[-1])

    def add_hunk(self, body):
        for tag in "-+":
            side = [b for b in body if b[:1] in ("", " ", tag)]
            touched = [i for i, b in enumerate(side) if b[:1] == tag]
            for i in touched:
                self.words.update(WORD.findall(side[i][1:]))
            for a, b, names in static_declarations(
                    "\n".join(ln[1:] for ln in side)):
                if any(a <= t <= b for t in touched):
                    self.declared |= names


def touched(paths):
    """Touched of several patches together, or None without one."""
    return Touched(read_text(p) for p in paths) if paths else None
