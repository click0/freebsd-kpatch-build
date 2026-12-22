"""index.py — a list of published live patches (kpatch-build)

A patch module fits one kernel: the one with its build-id.  Whoever
publishes patches for several kernels puts a list next to them, so that
a machine can pick the files for the kernel it runs:

    {"format": 1,
     "issued": 1797768000,               when it was written (seconds
                                         since 1970, UTC)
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
(module.PatchModule).  The kernel checks the build-id and the records of
a module, not where it came from.  So the list can be signed, by
openssl(1) of the base system: the signature is what `openssl dgst
-sha256 -sign KEY` makes of the list's bytes, in INDEX.json.sig, and a
machine checks it with the publisher's public key before it reads a
line of the list (`openssl dgst -sha256 -verify` by hand); the list
then vouches for each file by its SHA-256.  A list without a signature
is only as good as the way it came.

A signed list does not say by itself that it is the newest: an older
one, signed as well, could be served in its place.  So the list says
when it was written ("issued": seconds since 1970, UTC, and always more
than the list it was written over), and a machine can refuse a list
older than the last one it took (a file that records that time) or
older than a number of days.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.3.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import json
import os
import re
import shutil
import subprocess
import time

from . import module
from .snapshot import sha256

FORMAT = 1
MAX_INDEX = 16 << 20
_HEX = re.compile(r"[0-9a-f]+\Z")
_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*\Z")
SIG = ".sig"


class IndexFileError(ValueError):
    pass


def _openssl(argv, data, what):
    """openssl(1) with argv, data on its standard input."""
    path = shutil.which("openssl")
    if path is None:
        raise IndexFileError("%s: openssl(1) is not here: it signs lists "
                             "and checks their signatures" % what)
    try:
        return subprocess.run([path] + argv, input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        raise IndexFileError("%s: openssl: %s" % (what, e.strerror or e))


def _said(p):
    """The first line openssl wrote about what went wrong."""
    for line in (p.stderr + p.stdout).decode("utf-8", "replace").splitlines():
        if line.strip():
            return line.strip()
    return "status %d" % p.returncode


def sign(data, key):
    """The signature of data by the private key in the file key (PEM; RSA
    or EC): what `openssl dgst -sha256 -sign KEY` makes of it."""
    p = _openssl(["dgst", "-sha256", "-sign", key], data, key)
    if p.returncode != 0 or not p.stdout:
        raise IndexFileError("%s: cannot sign with it (openssl: %s)" %
                             (key, _said(p)))
    return p.stdout


def check(data, signature, pubkey, where):
    """Raise unless signature (a file) is the signature of data by the
    private key of pubkey (a file, PEM)."""
    if not os.path.isfile(signature):
        raise IndexFileError("%s: not signed: no %s" % (where, signature))
    p = _openssl(["dgst", "-sha256", "-verify", pubkey, "-signature",
                  signature], data, where)
    if p.returncode == 0:
        return
    if b"Verification failure" in p.stdout + p.stderr:
        raise IndexFileError("%s: %s is not a signature of this list by "
                             "the key %s (another key, or the list was "
                             "changed)" % (where, signature, pubkey))
    raise IndexFileError("%s: cannot check %s with %s (openssl: %s)" %
                         (where, signature, pubkey, _said(p)))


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


def read(path, pubkey=None, signature=None):
    """The entries of an index file, checked; with pubkey (a file, PEM),
    only when signature (path + SIG by default) is a signature of the
    bytes that are read by its private key."""
    return read_doc(path, pubkey, signature)["patches"]


def read_doc(path, pubkey=None, signature=None):
    """As read(): {"issued": seconds or None, "patches": the entries}."""
    try:
        if os.path.getsize(path) > MAX_INDEX:
            raise IndexFileError("%s: too large for an index" % path)
        with open(path, "rb") as fh:
            data = fh.read(MAX_INDEX + 1)
    except OSError as e:
        raise IndexFileError("%s: not an index of patches (%s)" % (path, e))
    if len(data) > MAX_INDEX:
        raise IndexFileError("%s: too large for an index" % path)
    if pubkey is not None:
        check(data, signature or path + SIG, pubkey, path)
    try:
        doc = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as e:
        raise IndexFileError("%s: not an index of patches (%s)" % (path, e))
    if not isinstance(doc, dict) or isinstance(doc.get("format"), bool) or \
            not isinstance(doc.get("format"), int):
        raise IndexFileError("%s: not an index of patches" % path)
    if doc["format"] != FORMAT:
        raise IndexFileError("%s: format %d, this tool reads %d" %
                             (path, doc["format"], FORMAT))
    issued = doc.get("issued")
    if issued is not None and (isinstance(issued, bool) or
                               not isinstance(issued, int) or issued < 0):
        raise IndexFileError("%s: bad time of issue" % path)
    patches = doc.get("patches")
    if not isinstance(patches, list):
        raise IndexFileError("%s: no list of patches" % path)
    seen = set()
    for e in patches:
        check_entry(e, path)
        if e["file"] in seen:
            raise IndexFileError("%s: %s is listed twice" % (path, e["file"]))
        seen.add(e["file"])
    return {"issued": issued, "patches": patches}


def when(issued):
    """A time of issue as people read it."""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(issued))
    except (OverflowError, OSError, ValueError):
        return "at %d" % issued


def fresh(issued, where, seen=None, max_age=None, now=None):
    """Raise when a list issued at issued (seconds) is older than max_age
    seconds, or than the list whose time the file seen records; else
    record its time there, when it is later."""
    if issued is None:
        raise IndexFileError("%s: the list does not say when it was "
                             "written (an older kpatch-build wrote it): "
                             "write it again" % where)
    now = time.time() if now is None else now
    if max_age is not None and now - issued > max_age:
        raise IndexFileError("%s: issued %s, more than %g day(s) ago" %
                             (where, when(issued), max_age / 86400.0))
    if seen is None:
        return
    last = 0
    try:
        with open(seen, "rb") as fh:
            text = fh.read(65).decode("ascii").strip()
        if not text.isdigit() or len(text) > 30:
            raise ValueError
        last = int(text)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        raise IndexFileError("%s: not a time of issue that kpatch-build "
                             "index recorded" % seen)
    if issued < last:
        raise IndexFileError("%s: issued %s, before the list taken last "
                             "(%s, %s): an old list served again?" %
                             (where, when(issued), when(last), seen))
    if issued > last:
        tmp = seen + ".part"
        try:
            with open(tmp, "w") as fh:
                fh.write("%d\n" % issued)
            os.replace(tmp, seen)
        except OSError as e:
            raise IndexFileError("%s: %s" % (seen, e.strerror or e))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def write(path, entries, update=False, key=None, signature=None):
    """Write the index; with update, the entries of the file that is
    there stay, but for those of the same file names.  With key (a
    private key, PEM), also its signature, to signature (path + SIG by
    default)."""
    names = [e["file"] for e in entries]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise IndexFileError("%s: two modules of one file name; a list "
                             "names each file once" % ", ".join(twice))
    prev = None
    if os.path.exists(path):
        try:
            prev = read_doc(path)
        except IndexFileError:
            if update:
                raise
    old = []
    if update and prev:
        old = [e for e in prev["patches"] if e["file"] not in names]
    issued = int(time.time())
    if prev and prev["issued"] is not None:
        issued = max(issued, prev["issued"] + 1)
    doc = {"format": FORMAT, "issued": issued,
           "patches": sorted(old + list(entries),
                             key=lambda e: (e["build_id"], e["file"]))}
    data = (json.dumps(doc, indent=1, sort_keys=True) + "\n").encode()
    files = [(path, data)]
    if key is not None:
        files.append((signature or path + SIG, sign(data, key)))
    for name, content in files:
        tmp = name + ".part"
        try:
            with open(tmp, "wb") as fh:
                fh.write(content)
            os.replace(tmp, name)
        except OSError as e:
            raise IndexFileError("%s: %s" % (name, e.strerror or e))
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
