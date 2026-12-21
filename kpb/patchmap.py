"""patchmap.py — old-to-new line numbers of the files a patch changes (kpatch-build)

On kernels with WITNESS or INVARIANTS, lock and assertion macros pass
__LINE__ to the kernel, so a patch that adds or removes lines changes the
code of every function below them in the file, although their source is
the same.  kpb/diff.py uses a LineContext to recognize such functions:
the patch touches no line of the function, and its code differs only in
immediates where old is a line inside a function the patch does not touch
and map(old) == new.  Function extents come from the original source
(style(9) layout: name at the start of a line, body closed by a "}" at
the start of a line).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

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
    """Maps a line of the old file to the new one; None if it changed."""

    def __init__(self):
        # (first old line, old count, {old: new} inside, delta after)
        self.hunks = []
        # Old lines the patch removes or changes, and the two lines around
        # each insertion.
        self.touched = set()

    def add_hunk(self, ostart, ocount, nstart, ncount, body):
        # A count of 0 means "after line start" (pure insert or delete).
        ofirst = ostart if ocount else ostart + 1
        nfirst = nstart if ncount else nstart + 1
        inside = {}
        o, n = ofirst, nfirst
        removed = False         # a "+" run right after "-" lines replaces them
        for line in body:
            tag = line[:1]
            if tag == " " or line == "":
                inside[o] = n
                o += 1
                n += 1
                removed = False
            elif tag == "-":
                self.touched.add(o)
                o += 1
                removed = True
            elif tag == "+":
                if not removed:
                    self.touched.update((o - 1, o))
                n += 1
        if o != ofirst + ocount or n != nfirst + ncount:
            raise ValueError("hunk -%d,%d +%d,%d: body does not match "
                             "the counts" % (ostart, ocount, nstart, ncount))
        self.hunks.append((ofirst, ocount, inside,
                           (nfirst + ncount) - (ofirst + ocount)))
        self.hunks.sort(key=lambda h: h[0])

    def __call__(self, line):
        delta = 0
        for first, count, inside, after in self.hunks:
            if line < first:
                break
            if line < first + count:
                return inside.get(line)
            delta = after
        return line + delta


# A function definition in style(9) or on one line: the name is the last
# identifier before "(" on a line that starts at column 0.
DEF = re.compile(r"^(?:[A-Za-z_][\w \t\*]*[\s\*])?([A-Za-z_]\w*)\s*\(")
NOT_FUNCS = frozenset(("if", "for", "while", "switch", "return", "sizeof",
                       "do", "else", "case", "typedef"))


def function_extents(text):
    """{name: (first line, last line)} of the function definitions found
    in C source text; lines count from 1."""
    lines = split_lines(text)
    out = {}
    i = 0
    while i < len(lines):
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
            out.setdefault(m.group(1), (i + 1, k + 1))
        i = k + 1
    return out


class LineContext:
    """What diff.py needs to tell a __LINE__-only change: the line map of
    the source file and the extents of its functions before the patch."""

    def __init__(self, linemap, source_text):
        self.map = linemap
        touched = sorted(linemap.touched)
        self.untouched = {}
        for name, (a, b) in function_extents(source_text).items():
            if not any(a <= t <= b for t in touched):
                self.untouched[name] = (a, b)

    def function_untouched(self, name):
        return name in self.untouched

    def in_untouched_function(self, line):
        return any(a <= line <= b for a, b in self.untouched.values())


def parse(text, strip=1):
    """{path: LineMap} for the files a unified diff changes."""
    maps = {}
    for _old, new, hunks in walk(text):
        if new == "/dev/null":
            continue
        lm = maps.setdefault(stripped(new, strip), LineMap())
        for hunk in hunks:
            lm.add_hunk(*hunk)
    return maps


def parse_files(paths, strip=1):
    """{path: map} for several patches applied in this order.  A file that
    more than one patch changes gets None (no __LINE__ detection there)."""
    chains = {}
    for p in paths:
        for path, m in parse(read_text(p), strip).items():
            chains.setdefault(path, []).append(m)
    return {path: (ms[0] if len(ms) == 1 else None)
            for path, ms in chains.items()}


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


def context_for(pmaps, rel, source_path):
    """LineContext of the source file rel (as the patch names it, or a
    path that ends with it) read from source_path, or None."""
    m = None
    for path, lm in pmaps.items():
        if path == rel or path.endswith("/" + rel) or \
                rel.endswith("/" + path):
            m = lm
            break
    if m is None or not source_path:
        return None
    try:
        return LineContext(m, read_text(source_path))
    except OSError:
        return None
