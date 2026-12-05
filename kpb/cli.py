"""cli.py — command-line interface (kpatch-build)

Subcommands:
  build        full pipeline on a FreeBSD build host (patch -> .ko)
  diff         compare two objects of one source file and print the result
  extract      diff + write patch objects, metadata and Makefile (no make)
  kernel-info  build-id, compiler and symbol lookups in a kernel image

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import argparse
import json
import os
import re
import sys
import tempfile

from . import __version__, build, diff, meta
from .kernel import KernelError, KernelImage


def default_objdir(srcdir, kernconf):
    env = os.environ.get("KERNBUILDDIR")
    if env:
        return env
    machine = os.uname().machine
    arch = {"x86_64": "amd64"}.get(machine, machine)
    prefix = os.environ.get("MAKEOBJDIRPREFIX", "/usr/obj")
    return os.path.join(prefix + os.path.abspath(srcdir),
                        "%s.%s" % (arch, arch), "sys", kernconf)


def default_name(patches):
    base = os.path.basename(patches[0])
    base = re.sub(r"\.(patch|diff)$", "", base)
    name = re.sub(r"[^A-Za-z0-9_]", "_", base).strip("_") or "livepatch"
    if name[0].isdigit():
        name = "p_" + name
    return name[:64]


def add_hook_args(p):
    p.add_argument("--hooks", metavar="FILE.c",
                   help="C file with callback functions linked into the "
                        "module")
    for h in meta.HOOK_NAMES:
        p.add_argument("--" + h.replace("_", "-"), dest=h, metavar="FUNC",
                       help="name of the %s callback in --hooks" % h)


def parse_pair(spec):
    parts = spec.split(":")
    if len(parts) == 2:
        return None, parts[0], parts[1]
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    raise argparse.ArgumentTypeError(
        "expected ORIG.o:PATCHED.o or SRCFILE:ORIG.o:PATCHED.o")


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="kpatch-build",
        description="Build FreeBSD kernel live patches from source diffs "
                    "(companion to the kernel live-patching subsystem by "
                    "Federico Angelilli).")
    ap.add_argument("--version", action="version",
                    version="kpatch-build " + __version__)
    sub = ap.add_subparsers(dest="cmd")

    b = sub.add_parser("build", help="build a patch module from a diff")
    b.add_argument("patches", nargs="+", metavar="PATCH")
    b.add_argument("-s", "--srcdir", default="/usr/src")
    b.add_argument("-k", "--kernconf", default="GENERIC")
    b.add_argument("-d", "--objdir", help="kernel build directory "
                   "(default: $KERNBUILDDIR or /usr/obj/<srcdir>/<arch>/sys/"
                   "<kernconf>)")
    b.add_argument("-n", "--name", help="patch name, used as kern.patch.<name>"
                   " (default: from the first patch file name)")
    b.add_argument("-w", "--workdir")
    b.add_argument("-O", "--output-dir", default=".")
    b.add_argument("-p", "--strip", type=int, default=1,
                   help="leading path components to strip (patch -p)")
    b.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    b.add_argument("--buildpatch", help="path to buildpatch(8)")
    b.add_argument("--make-target", help="kernel target for 'make -n'")
    b.add_argument("--make", default="make",
                   help="make(1) command to run; on non-FreeBSD hosts use "
                        "e.g. \"bmake -m /usr/src/share/mk\" (default: make)")
    b.add_argument("--skip-compiler-check", action="store_true")
    b.add_argument("--no-module", action="store_true",
                   help="stop after generating the module sources")
    b.add_argument("--check-running", action="store_true",
                   help="require the running kernel to have the same "
                        "build-id")
    add_hook_args(b)

    d = sub.add_parser("diff", help="compare original/patched objects")
    d.add_argument("pairs", nargs="+", type=parse_pair,
                   metavar="[SRC:]ORIG.o:PATCHED.o")
    d.add_argument("--json", action="store_true")

    x = sub.add_parser("extract", help="diff and write patch objects")
    x.add_argument("pairs", nargs="+", type=parse_pair,
                   metavar="[SRC:]ORIG.o:PATCHED.o")
    x.add_argument("--kernel", required=True, help="kernel.full")
    x.add_argument("-n", "--name", required=True)
    x.add_argument("-o", "--out", required=True, help="output directory")
    x.add_argument("--srcdir", default="/usr/src")
    x.add_argument("--objdir", default=None)
    x.add_argument("--buildpatch", default="buildpatch")
    add_hook_args(x)

    k = sub.add_parser("kernel-info", help="inspect a kernel image")
    k.add_argument("kernel")
    k.add_argument("--symbol")
    k.add_argument("--file", help="source file name for static symbols")

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2
    try:
        return COMMANDS[args.cmd](args)
    except (build.BuildError, diff.DiffError, KernelError, OSError,
            ValueError) as e:
        print("kpatch-build: error: %s" % e, file=sys.stderr)
        return 1


def cmd_build(args):
    if args.objdir is None:
        args.objdir = default_objdir(args.srcdir, args.kernconf)
    if args.name is None:
        args.name = default_name(args.patches)
    if not meta.SET_NAME_RE.match(args.name):
        raise ValueError("invalid --name %r (C identifier expected)" %
                         args.name)
    if args.workdir is None:
        args.workdir = tempfile.mkdtemp(prefix="kpatch-build.")
    build.build(args)
    return 0


def cmd_diff(args):
    results = []
    for src, o, p in args.pairs:
        results.append(diff.diff_objects(diff.ObjInfo(o, src),
                                         diff.ObjInfo(p, src)))
    if args.json:
        json.dump([r.as_dict() for r in results], sys.stdout, indent=2)
        print()
    else:
        build.print_report(results, [], fh=sys.stdout)
    return 1 if any(r.errors for r in results) else 0


def cmd_extract(args):
    kimg = KernelImage(args.kernel)
    diffs, exs = build.analyze(args.pairs and
                               [(s, o, p) for s, o, p in args.pairs],
                               kimg, args.out)
    build.print_report(diffs, exs, fh=sys.stdout)
    hooks = {h: getattr(args, h) for h in meta.HOOK_NAMES}
    with open(os.path.join(args.out, "kpb_meta.c"), "w") as fh:
        fh.write(meta.render_meta_c(args.name, exs, hooks))
    objdir = args.objdir or os.path.dirname(os.path.abspath(args.kernel))
    with open(os.path.join(args.out, "Makefile"), "w") as fh:
        fh.write(meta.render_makefile(args.name, [x.out_path for x in exs],
                                      args.srcdir, objdir,
                                      os.path.abspath(args.kernel),
                                      args.buildpatch,
                                      [args.hooks] if args.hooks else []))
    with open(os.path.join(args.out, "report.json"), "w") as fh:
        json.dump(build.report_json(diffs, exs, kimg), fh, indent=2)
    bad = [e for d in diffs for e in d.errors] + \
          [e for x in exs for e in x.errors]
    return 1 if bad else 0


def cmd_kernel_info(args):
    kimg = KernelImage(args.kernel)
    print("image:     %s" % kimg.path)
    print("build-id:  %s" % kimg.build_id_hex)
    for c in kimg.compiler_ids:
        print("compiler:  %s" % c)
    if args.symbol:
        for pos, s in enumerate(kimg.matches(args.symbol)):
            print("  #%d %s %s file=%s value=%#x size=%d" % (
                pos, "local " if s.local else "global",
                {1: "object", 2: "func"}.get(s.type, "type%d" % s.type),
                s.file or "?", s.value, s.size))
        if args.file is not None or not kimg.is_ambiguous(args.symbol):
            pos, sym = kimg.find(args.symbol, args.file)
            probs = kimg.check_patchable(sym) if sym.type == 2 else []
            print("selected:  sympos %d%s" % (
                pos, "" if not probs else " (" + "; ".join(probs) + ")"))
    return 0


COMMANDS = {"build": cmd_build, "diff": cmd_diff, "extract": cmd_extract,
            "kernel-info": cmd_kernel_info}
