"""index.py — a list of published live patches (kpatch-build)

A patch module fits one kernel: the one with its build-id.  Whoever
publishes patches for several kernels puts a list next to them, so that
a machine can pick the files for the kernel it runs:

    {"format": 1,
     "patches": [
      {"file": "fix_mib.ko", "size": 4520, "sha256": "...",
       "build_id": "47b4d7c4...",        the kernel it is for
       "url": "https://.../fix_mib.ko",  with --base-url
       "sets": [{"name": "fix_mib", "functions": 2,
                 "cumulative": false, "replaces": [],
                 "per_thread": false}],
       "modules": [{"name": "cc_dctcp.ko", "functions": 6,
                    "id": "83342796"}]}]}

Everything but the file's name, size and digest is read from the module
(module.PatchModule).  The list is a description, not a signature: the
kernel checks the build-id and the records of a module, not where it
came from, and whoever fetches the list has to trust the way it came.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import json
import os
import re

from . import module
from .snapshot import sha256

FORMAT = 1
MAX_INDEX = 16 << 20
_HEX = re.compile(r"[0-9a-f]+\Z")
_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*\Z")


class IndexFileError(ValueError):
    pass


def entry(path, base_url=None):
    """The entry of one patch module."""
    name = os.path.basename(path)
    if not _FILE.match(name):
        raise IndexFileError("%s: a file name of letters, digits and "
                             "'_.+-' is expected" % path)
    pm = module.PatchModule(path)
    e = {
        "file": name,
        "size": os.path.getsize(path),
        "sha256": sha256(path),
        "build_id": pm.build_id.hex(),
        "sets": [{
            "name": st["name"],
            "functions": len(st["funcs"]),
            "cumulative": bool(st["flags"] & module.SET_REPLACE),
            "replaces": sorted(r["old"] for r in pm.replaces
                               if r["set"] == st["name"] and r["old"]),
            "per_thread": bool(st["flags"] & module.SET_PERTHREAD),
        } for st in pm.sets],
        "modules": [{"name": o["name"], "functions": o["funcs"],
                     "id": "%08x" % o["id"]} for o in pm.objs],
    }
    if base_url:
        e["url"] = base_url.rstrip("/") + "/" + name
    return e


def check_entry(e, where):
    def bad(what):
        return IndexFileError("%s: %s" % (where, what))
    if not isinstance(e, dict):
        raise bad("an entry is not an object")
    name = e.get("file")
    if not isinstance(name, str) or not _FILE.match(name):
        raise bad("bad file name %r" % (name,))
    size = e.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise bad("%s: bad size" % name)
    for key, n in (("sha256", 64), ("build_id", None)):
        v = e.get(key)
        if not isinstance(v, str) or not _HEX.match(v) or \
                n is not None and len(v) != n:
            raise bad("%s: bad %s" % (name, key))
    if "url" in e and not (isinstance(e["url"], str) and e["url"] and
                           not re.search(r"\s", e["url"])):
        raise bad("%s: bad url" % name)
    sets = e.get("sets")
    if not isinstance(sets, list):
        raise bad("%s: no sets" % name)
    for st in sets:
        if not isinstance(st, dict) or \
                not isinstance(st.get("name"), str) or \
                not re.match(r"\w+\Z", st["name"], re.ASCII):
            raise bad("%s: bad set" % name)
        rep = st.get("replaces", [])
        if not isinstance(rep, list) or \
                not all(isinstance(r, str) and re.match(r"\w+\Z", r, re.ASCII)
                        for r in rep):
            raise bad("%s: bad list of replaced sets" % name)


def read(path):
    """The entries of an index file, checked."""
    try:
        if os.path.getsize(path) > MAX_INDEX:
            raise IndexFileError("%s: too large for an index" % path)
        with open(path, "rb") as fh:
            doc = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError, RecursionError) as e:
        if isinstance(e, IndexFileError):
            raise
        raise IndexFileError("%s: not an index of patches (%s)" % (path, e))
    if not isinstance(doc, dict) or isinstance(doc.get("format"), bool) or \
            not isinstance(doc.get("format"), int):
        raise IndexFileError("%s: not an index of patches" % path)
    if doc["format"] != FORMAT:
        raise IndexFileError("%s: format %d, this tool reads %d" %
                             (path, doc["format"], FORMAT))
    patches = doc.get("patches")
    if not isinstance(patches, list):
        raise IndexFileError("%s: no list of patches" % path)
    seen = set()
    for e in patches:
        check_entry(e, path)
        if e["file"] in seen:
            raise IndexFileError("%s: %s is listed twice" % (path, e["file"]))
        seen.add(e["file"])
    return patches


def write(path, entries, update=False):
    """Write the index; with update, the entries of the file that is
    there stay, but for those of the same file names."""
    names = [e["file"] for e in entries]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise IndexFileError("%s: two modules of one file name; a list "
                             "names each file once" % ", ".join(twice))
    old = []
    if update and os.path.exists(path):
        old = [e for e in read(path) if e["file"] not in names]
    doc = {"format": FORMAT,
           "patches": sorted(old + list(entries),
                             key=lambda e: (e["build_id"], e["file"]))}
    tmp = path + ".part"
    try:
        with open(tmp, "w") as fh:
            json.dump(doc, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except OSError as e:
        raise IndexFileError("%s: %s" % (path, e.strerror or e))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return doc["patches"]


def select(entries, build_id):
    """The entries for the kernel with this build-id."""
    build_id = build_id.strip().lower()
    if not _HEX.match(build_id):
        raise IndexFileError("%r is not a build-id" % build_id)
    return [e for e in entries if e["build_id"] == build_id]


def verify(entries, directory):
    """What is wrong with the files of the entries in directory: a list
    of lines, empty when every file is there as the index describes."""
    problems = []
    for e in entries:
        p = os.path.join(directory, e["file"])
        try:
            if not os.path.isfile(p):
                problems.append("%s: not there" % e["file"])
            elif os.path.getsize(p) != e["size"]:
                problems.append("%s: %d bytes, the index says %d" %
                                (e["file"], os.path.getsize(p), e["size"]))
            elif sha256(p) != e["sha256"]:
                problems.append("%s: another file than the index "
                                "describes (SHA-256)" % e["file"])
        except OSError as err:
            problems.append("%s: %s" % (e["file"], err.strerror or err))
    return problems
