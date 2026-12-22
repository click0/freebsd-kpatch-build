#!/usr/bin/env python3
"""fetch-packages.py — FreeBSD packages for a VM without a network (kpatch-build)

Fetches the named packages of pkg.FreeBSD.org and all they depend on into
a directory, as NAME-VERSION.pkg, the name by which 'pkg add' finds a
dependency next to a package, for a test VM (port-check.sh).  Prints the
names of the files.
The catalogue is fetched anew every time; a package that is in the
directory already is kept when it is the one the catalogue names.  Every
package has to have the size and the checksum of the catalogue.

    fetch-packages.py [--abi FreeBSD:15:amd64] DIRECTORY NAME ...

Needs curl and bsdtar (libarchive-tools), which reads the zstd archive of
the catalogue.  Exit status: 0, or 1 with a line that says why.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.3.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from urllib.parse import quote

SITE = "https://pkg.freebsd.org"
# pkg(8) writes a checksum as "2$" and the BLAKE2b sum in this alphabet,
# five bits at a time, the low ones first.
BASE32 = "ybndrfg8ejkmcpqxot1uwisza345h769"


class PackageError(Exception):
    """A package or the catalogue is not what it should be."""


def checksum(data):
    """The sum of data as the catalogue has it."""
    value = int.from_bytes(hashlib.blake2b(data).digest(), "little")
    return "2$" + "".join(BASE32[value >> i & 31] for i in range(0, 512, 5))


def read_catalogue(lines):
    """name -> record, from the lines of packagesite.yaml (one JSON object
    each).  A record that lacks a field we need is an error."""
    records = {}
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            name, version, size = rec["name"], rec["version"], rec["pkgsize"]
            path, total = rec.get("repopath") or rec["path"], rec["sum"]
            deps = sorted(dict(rec.get("deps") or {}))
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise PackageError("catalogue: a record cannot be read: %r" % e)
        # The two make the name of a file.
        if not isinstance(name, str) or not isinstance(version, str) or \
                not re.match(r"[A-Za-z0-9][A-Za-z0-9._+-]*-[A-Za-z0-9._+,]+"
                             r"\Z", name + "-" + version):
            raise PackageError("catalogue: a package named %r, version %r" %
                               (name, version))
        records.setdefault(name, {
            "file": "%s-%s.pkg" % (name, version), "path": path,
            "size": size, "sum": total, "deps": deps})
    return records


def closure(records, names):
    """names and everything they depend on, sorted."""
    found, todo = set(), list(names)
    while todo:
        name = todo.pop()
        if name in found:
            continue
        if name not in records:
            raise PackageError("no package %s in the catalogue" % name)
        found.add(name)
        todo += records[name]["deps"]
    return sorted(found)


def is_the_one(path, rec):
    """Does path hold the package of the record?"""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return False
    return len(data) == rec["size"] and checksum(data) == rec["sum"]


def curl(url, path):
    if subprocess.call(["curl", "-fsS", "--retry", "3", "-o", path, url]):
        raise PackageError("cannot fetch %s" % url)


def fetch(base, directory, names):
    os.makedirs(directory, exist_ok=True)
    archive = os.path.join(directory, "packagesite.txz")
    curl(base + "/packagesite.pkg", archive)
    try:
        text = subprocess.check_output(["bsdtar", "-xOf", archive,
                                        "packagesite.yaml"])
    except (OSError, subprocess.CalledProcessError) as e:
        raise PackageError("catalogue: %s" % e)
    finally:
        os.unlink(archive)
    records = read_catalogue(text.decode("utf-8", "replace").splitlines())
    files = []
    for name in closure(records, names):
        rec = records[name]
        path = os.path.join(directory, rec["file"])
        files.append(rec["file"])
        if is_the_one(path, rec):
            continue
        curl(base + "/" + quote(rec["path"]), path + ".part")
        if not is_the_one(path + ".part", rec):
            os.unlink(path + ".part")
            raise PackageError("%s: not the package of the catalogue" % name)
        os.replace(path + ".part", path)
    return files


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--abi", default="FreeBSD:15:amd64")
    p.add_argument("--branch", default="latest")
    p.add_argument("directory")
    p.add_argument("names", nargs="+", metavar="NAME")
    args = p.parse_args(argv)
    try:
        for name in fetch("%s/%s/%s" % (SITE, args.abi, args.branch),
                          args.directory, args.names):
            print(name)
    except PackageError as e:
        print("fetch-packages: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
