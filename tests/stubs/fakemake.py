#!/usr/bin/env python3
"""fakemake.py — make(1) for the tests: bsd.kmod.mk without FreeBSD (kpatch-build)

Given to 'kpatch-build build' as --make by tests/test_units.py.  With
'-C DIR' and a module Makefile written by kpb/module.py in DIR it does
what bsd.kmod.mk and the Makefile's finalize rule do: compile SRCS, link
them with OBJS into KMOD.ko (ld -r), run KPB_FINALIZE.  '-V .OBJDIR'
answers as bmake would: MAKEOBJDIRPREFIX and the directory it runs in
when that directory exists, else the directory it runs in;
'-V .MAKE.MAKEFILES' with the Makefile there and the files of
KPB_FAKE_MAKEFILES, '-V CC' with CC.  Every other invocation ('make -n
kernel.full' in the kernel build directory) goes to the real make.

Environment: CC, LD, KPB_TEST_CFLAGS (compiler flags), and
KPB_FAKEMAKE=no-ko (build nothing), no-finalize (skip the finalize rule).
A Makefile for buildpatch.mk (kpb/meta.py) is refused: that needs
buildpatch(8).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import shlex
import subprocess
import sys


def variables(path):
    out = {}
    with open(path) as fh:
        for line in fh:
            name, sep, value = line.partition("=")
            if sep and name.rstrip("+").strip().isidentifier():
                out[name.rstrip("+").strip()] = value.strip()
    return out


def main(argv):
    if "-V" in argv:
        names = argv[argv.index("-V"):]
        if names[::2] != ["-V"] * (len(names) // 2) or len(names) % 2:
            sys.stderr.write("fakemake: %s\n" % " ".join(names))
            return 1
        for name in names[1::2]:
            if name == ".OBJDIR":
                prefix = os.environ.get("MAKEOBJDIRPREFIX")
                there = prefix + os.getcwd() if prefix else None
                print(os.environ.get("KPB_FAKE_OBJDIR") or (
                    there if there and os.path.isdir(there)
                    else os.getcwd()))
            elif name == "CC":
                print(os.environ.get("CC", "clang"))
            elif name == ".MAKE.MAKEFILES":
                print(" ".join(["Makefile"] + os.environ.get(
                    "KPB_FAKE_MAKEFILES", "").split()))
            else:
                sys.stderr.write("fakemake: -V %s\n" % name)
                return 1
        return 0
    if "-C" not in argv:
        os.execvp("make", ["make"] + argv)
    d = argv[argv.index("-C") + 1]
    v = variables(os.path.join(d, "Makefile"))
    if "KPB_FINALIZE" not in v:
        sys.stderr.write("fakemake: no buildpatch(8) here\n")
        return 1
    mode = os.environ.get("KPB_FAKEMAKE", "")
    if mode == "no-ko":
        return 0
    cc = shlex.split(os.environ.get("CC", "clang"))
    ld = os.environ.get("LD", "ld.lld")
    cflags = shlex.split(os.environ.get("KPB_TEST_CFLAGS", ""))
    objs = v["OBJS"].split()
    for src in v["SRCS"].split():
        obj = src[:-2] + ".o"
        subprocess.check_call(cc + ["-c"] + cflags + [src, "-o", obj], cwd=d)
        objs.append(obj)
    ko = v["KMOD"] + ".ko"
    subprocess.check_call([ld, "-r", "-o", ko] + objs, cwd=d)
    if mode != "no-finalize":
        subprocess.check_call(shlex.split(v["KPB_FINALIZE"]) +
                              [ko, "kpb_relocs.txt"], cwd=d)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
