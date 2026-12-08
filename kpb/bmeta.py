"""bmeta.py — commands and dependencies from bmake meta files (kpatch-build)

A kernel built in meta mode (WITH_META_MODE in src-env.conf) keeps a file
TARGET.meta next to every target of its build directory.  bmake writes
there the commands that made the target, as they were run, and where it
ran them:

    # Meta data file /usr/obj/.../kern_mib.o.meta
    CMD cc -target ... -c -O2 ... /usr/src/sys/kern/kern_mib.c
    CMD @:
    CWD /usr/obj/usr/src/amd64.amd64/sys/GENERIC
    TARGET kern_mib.o
    OODATE /usr/src/sys/kern/kern_mib.c ...
    -- command output --
    -- filemon acquired metadata --
    # filemon version 5
    V 5
    E 4242 /usr/bin/cc
    R 4242 /usr/src/sys/kern/kern_mib.c
    R 4242 machine/param.h
    ...

With filemon(4) the last section lists what the commands did: R and E
are the files they read and ran, C a change of directory, F a fork.
Without it (META_MODE with nofilemon) the section is missing and the
compiler writes the headers to .depend.TARGET, as in a build without
meta mode.

This module only reads those files.  build.py picks the objects that
depend on the files of a patch and their compile commands, instead of
asking 'make -n' what the timestamps of a patched tree make out of date.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import re
import shlex

SUFFIX = ".meta"
OUTPUT = "-- command output --"
FILEMON = "-- filemon acquired metadata --"
KEYS = ("CMD", "CWD", "TARGET", "OODATE", "ENV")
# How make runs a command line: silently, ignoring errors, always.
CMD_FLAGS = "@-+"
MAX_SIZE = 64 << 20


class MetaError(Exception):
    """The meta files cannot tell; make(1) has to be asked."""


class NoMeta(MetaError):
    """The directory was not built in meta mode."""


class MetaFile:
    """One TARGET.meta.

    cmds    the commands, as bmake ran them (flags like '@' included)
    cwd     where they ran
    target  the target's name
    oodate  the sources that were out of date at that time
    reads   files the commands read or ran, as (directory, path) with the
            path as the process gave it; None without a filemon section
    """

    def __init__(self, path):
        self.path = path
        self.cmds = []
        self.cwd = None
        self.target = None
        self.oodate = []
        self.reads = None
        try:
            if os.path.getsize(path) > MAX_SIZE:
                raise MetaError("%s: too large for a meta file" % path)
            with open(path, errors="surrogateescape") as fh:
                self._parse(fh.read())
        except OSError as e:
            raise MetaError("%s: %s" % (path, e.strerror or e))
        if not self.target or not self.cwd or \
                not os.path.isabs(self.cwd) or "\0" in self.target + self.cwd:
            raise MetaError("%s: not a meta file of bmake" % path)

    def _parse(self, text):
        lines = text.split("\n")
        last = None
        n = 0
        for n, line in enumerate(lines):
            if line == OUTPUT:
                break
            key, sep, value = line.partition(" ")
            if key in KEYS and (sep or not value):
                last = key
                if key == "CMD":
                    self.cmds.append(value)
                elif key == "CWD":
                    self.cwd = value
                elif key == "TARGET":
                    self.target = value
                elif key == "OODATE":
                    self.oodate = value.split()
            elif last == "CMD":
                # A command with a newline in it goes on.
                self.cmds[-1] += "\n" + line
        try:
            start = lines.index(FILEMON, n)
        except ValueError:
            return
        if not self.cwd:
            return              # not a meta file: __init__ says so
        self.reads = set()
        cwd = {}
        for line in lines[start + 1:]:
            if line[1:2] != " " or line[0] not in "RECF":
                continue
            pid, _, arg = line[2:].partition(" ")
            if not arg:
                continue
            here = cwd.get(pid, self.cwd)
            if line[0] == "F":
                cwd[arg] = here
            elif line[0] == "C":
                cwd[pid] = os.path.join(here, arg)
            else:
                self.reads.add((here, arg))

    def shell_commands(self):
        """The commands without make's flags, one shell line each."""
        out = []
        for c in self.cmds:
            c = c.lstrip().lstrip(CMD_FLAGS).lstrip()
            out.append(c.replace("\\\n", " ").replace("\n", " ; "))
        return out

    def mentions(self):
        """Paths named in the commands and among the out-of-date sources:
        what is known of a target's inputs without filemon."""
        found = set(self.oodate)
        for c in self.shell_commands():
            try:
                found.update(shlex.split(c))
            except ValueError:
                found.update(c.split())
        found = {w.strip(";&|()<>") for w in found}
        return {(self.cwd, w) for w in found
                if w and not w.startswith("-") and "=" not in w}


_UNESCAPED_SPACE = re.compile(r"(?<!\\)\s+")
_RULE = re.compile(r"[^\s:][^:]*:(?=\s|$)")


def read_depend(path, cwd):
    """Prerequisites in a .depend file written by the compiler (-MD), as
    (cwd, path); None when there is no such file."""
    try:
        if os.path.getsize(path) > MAX_SIZE:
            raise MetaError("%s: too large for a dependency file" % path)
        with open(path, errors="surrogateescape") as fh:
            text = fh.read()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise MetaError("%s: %s" % (path, e.strerror or e))
    deps = set()
    for rule in text.replace("\\\n", " ").split("\n"):
        m = _RULE.match(rule)
        if not m:
            continue
        for w in _UNESCAPED_SPACE.split(rule[m.end():].strip()):
            if w:
                deps.add((cwd, w.replace("\\ ", " ").replace("$$", "$")))
    return deps


class Resolver:
    """(directory, path) to the real path of the file, remembered: the
    same headers come up for every object, many through the 'machine'
    link of a kernel build directory."""

    def __init__(self):
        self.known = {}

    def __call__(self, cwd, path):
        key = (cwd, path)
        real = self.known.get(key)
        if real is None:
            try:
                real = os.path.realpath(os.path.join(cwd, path))
            except (OSError, ValueError):
                real = os.path.normpath(os.path.join(cwd, path))
            self.known[key] = real
        return real


def scan(objdir):
    """The meta files of the targets of objdir, not of directories below
    it: a kernel's own objects all lie in its build directory, and those
    of each module built with it in one of the module's."""
    try:
        names = sorted(n for n in os.listdir(objdir) if n.endswith(SUFFIX))
    except OSError as e:
        raise MetaError("%s: %s" % (objdir, e.strerror or e))
    if not any(n.endswith(".o" + SUFFIX) for n in names):
        raise NoMeta("%s has no meta files (not built in meta mode)" %
                     objdir)
    return [MetaFile(os.path.join(objdir, n)) for n in names]
