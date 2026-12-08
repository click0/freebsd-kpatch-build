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
    lines = text.splitlines()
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
    lines = text.splitlines()
    i = 0
    path = None
    while i < len(lines):
        line = lines[i]
        if line.startswith("+++ ") and i > 0 and \
                lines[i - 1].startswith("--- "):
            p = line[4:].split("\t")[0].strip()
            path = None if p == "/dev/null" else \
                "/".join(p.split("/")[strip:])
            if path is not None:
                maps.setdefault(path, LineMap())
            i += 1
            continue
        m = HUNK.match(line)
        if m and path is not None:
            ostart, nstart = int(m.group(1)), int(m.group(3))
            ocount = 1 if m.group(2) is None else int(m.group(2))
            ncount = 1 if m.group(4) is None else int(m.group(4))
            body = []
            o = n = 0
            i += 1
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
            maps[path].add_hunk(ostart, ocount, nstart, ncount, body)
            continue
        i += 1
    return maps


def parse_files(paths, strip=1):
    """{path: map} for several patches applied in this order.  A file that
    more than one patch changes gets None (no __LINE__ detection there)."""
    chains = {}
    for p in paths:
        with open(p, errors="replace") as fh:
            for path, m in parse(fh.read(), strip).items():
                chains.setdefault(path, []).append(m)
    return {path: (ms[0] if len(ms) == 1 else None)
            for path, ms in chains.items()}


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
        with open(source_path, errors="replace") as fh:
            return LineContext(m, fh.read())
    except OSError:
        return None
