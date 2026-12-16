#!/usr/bin/env python3
"""fakemake.py — make(1) for the tests: bsd.kmod.mk without FreeBSD (kpatch-build)

Given to 'kpatch-build build' as --make by tests/test_units.py.  With
'-C DIR' and a module Makefile written by kpb/module.py in DIR it does
what bsd.kmod.mk and the Makefile's finalize rule do: compile SRCS, link
them with OBJS into KMOD.ko (ld -r), run KPB_FINALIZE.  '-V .OBJDIR'
answers as bmake would where nothing sets an object directory: with the
directory it runs in.  Every other invocation ('make -n kernel.full' in
the kernel build directory) goes to the real make.

Environment: CC, LD, KPB_TEST_CFLAGS (compiler flags), and
KPB_FAKEMAKE=no-ko (build nothing), no-finalize (skip the finalize rule).
A Makefile for buildpatch.mk (kpb/meta.py) is refused: that needs
buildpatch(8).

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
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
        if argv[argv.index("-V") + 1:] != [".OBJDIR"]:
            sys.stderr.write("fakemake: -V %s\n" % argv[-1])
            return 1
        print(os.environ.get("KPB_FAKE_OBJDIR") or os.getcwd())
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
    cc = os.environ.get("CC", "clang")
    ld = os.environ.get("LD", "ld.lld")
    cflags = shlex.split(os.environ.get("KPB_TEST_CFLAGS", ""))
    objs = v["OBJS"].split()
    for src in v["SRCS"].split():
        obj = src[:-2] + ".o"
        subprocess.check_call([cc, "-c"] + cflags + [src, "-o", obj], cwd=d)
        objs.append(obj)
    ko = v["KMOD"] + ".ko"
    subprocess.check_call([ld, "-r", "-o", ko] + objs, cwd=d)
    if mode != "no-finalize":
        subprocess.check_call(shlex.split(v["KPB_FINALIZE"]) +
                              [ko, "kpb_relocs.txt"], cwd=d)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
