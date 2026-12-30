"""cli.py — command-line interface (kpatch-build)

Subcommands:
  build        full pipeline on a FreeBSD build host (patch -> .ko)
  diff         compare two objects of one source file and print the result
  extract      diff + write patch objects, metadata and Makefile (no make)
  kernel-info  build-id, compiler and symbol lookups in a kernel image
  snapshot     an archive of what later patches need of a build directory
  index        a list of patch modules for publishing; those of one kernel

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import argparse
import json
import os
import re
import shutil
import sys
import tempfile

from . import (__version__, build, diff, elf, extract, hooks, index, layout,
               meta, module, patchmap, snapshot, toolchain)
from .kernel import (SIDES, THIS_FILE, KernelError, KernelImage,
                     ModuleImage)


def default_objdir(srcdir, kernconf):
    env = os.environ.get("KERNBUILDDIR")
    if env:
        return env
    machine = os.uname().machine
    # MACHINE.MACHINE_ARCH of the build.
    arch = {"x86_64": "amd64.amd64", "amd64": "amd64.amd64",
            "arm64": "arm64.aarch64"}.get(machine, "%s.%s" % (machine,
                                                              machine))
    prefix = os.environ.get("MAKEOBJDIRPREFIX", "/usr/obj")
    return os.path.join(prefix + os.path.abspath(srcdir),
                        arch, "sys", kernconf)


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
    for h, when in (
            ("coming", "when the patch's functions in that module have come "
                       "into effect: the patch is enabled with the module "
                       "loaded, or the module is loaded with the patch "
                       "enabled"),
            ("going", "when they go out of effect: the patch is disabled, "
                      "or the module unloaded"),
            ("check", "before they come into effect; a value other than 0 "
                      "refuses: the patch is not enabled, or the module not "
                      "loaded"),
            ("cancel", "when the check has said yes, and they do not come "
                       "into effect after all")):
        p.add_argument("--obj-" + h, action="append", dest="obj_" + h,
                       metavar="MODULE.ko=FUNC",
                       help="function of --hooks to run %s (repeatable; "
                            "kernel/ only)" % when)
    p.add_argument("--replace", action="store_true",
                   help="a cumulative patch: enabling it disables every "
                        "other enabled set in the same transition (kernel "
                        "with 'options LIVEPATCH' of kernel/ only)")
    p.add_argument("--replace-set", action="append", metavar="SET",
                   dest="replace_set",
                   help="a cumulative patch that replaces only the set "
                        "SET (repeatable); the other enabled sets stay")
    p.add_argument("--state", action="append", metavar="NAME[=VERSION]",
                   help="what the patch does to the system beside its "
                        "functions, a value its hooks set for one, or the "
                        "form of its shadow variables, by a name and a "
                        "version (repeatable; 1 by default): a cumulative "
                        "patch takes this one's place only when it has the "
                        "same state in this version or a later one (kernel "
                        "with 'options LIVEPATCH' of kernel/ only)")
    p.add_argument("--per-thread", action="store_true", dest="per_thread",
                   help="the kernel switches the set thread by thread, "
                        "each one when it is outside the changed code, "
                        "instead of all at once: for a function that "
                        "some thread is always inside.  Old and new code "
                        "then run side by side for a while (kernel with "
                        "'options LIVEPATCH' of kernel/ only)")


def add_data_arg(p):
    p.add_argument("--change-data", action="append", metavar="NAME",
                   dest="change_data",
                   help="static data whose first value the patch changes, "
                        "a table of methods for one (repeatable): the "
                        "kernel writes the new values into it when the "
                        "patch is enabled, and the old ones when it is "
                        "disabled (kernel with 'options LIVEPATCH' of "
                        "kernel/ only)")


def add_layout_arg(p):
    p.add_argument("--layout-ok", action="append", metavar="NAME",
                   dest="layout_ok",
                   help="a structure to which the patch gives another "
                        "layout, a member more for one, and of which no "
                        "object that is there when the patch is enabled or "
                        "disabled gets to code that expects the other "
                        "layout, or that code can do with it (repeatable): "
                        "only you can know that")


def add_keep_arg(p):
    p.add_argument("--keep-layout", action="append", metavar="NAME",
                   dest="keep_layout",
                   help="a structure that keeps the layout it has: the "
                        "members that the patch adds to it are kept beside "
                        "its objects, as shadow variables, which begin with "
                        "zeros for an object that is there already "
                        "(repeatable; kernel with 'options LIVEPATCH' of "
                        "kernel/ only)")


def add_patch_args(p):
    add_data_arg(p)
    add_layout_arg(p)
    p.add_argument("--patch", action="append", metavar="PATCH",
                   help="the patch the objects come from (repeatable); "
                        "with --srcdir, functions whose code differs only "
                        "in __LINE__ values are reported apart, and "
                        "statics of one name that the patch moves are "
                        "refused")
    p.add_argument("-p", "--strip", type=int, default=1,
                   help="path components to strip from --patch (default 1)")
    p.add_argument("--keep-line-only", action="store_true",
                   help="treat __LINE__-only differences as changes")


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
    b.add_argument("--buildpatch", metavar="PATH|auto",
                   help="post-process the module with buildpatch(8) of the "
                        "upstream branch ('auto': find or build it in the "
                        "tree); by default kpatch-build writes the kernel's "
                        "record format itself")
    b.add_argument("--make-target", help="kernel target for 'make -n'")
    b.add_argument("--make", default="make",
                   help="make(1) command to run; on non-FreeBSD hosts use "
                        "e.g. \"bmake -m /usr/src/share/mk\" (default: make)")
    b.add_argument("--commands", choices=("auto", "meta", "make"),
                   default="auto",
                   help="where the compile commands come from: the meta "
                        "files of a kernel built in meta mode "
                        "(WITH_META_MODE), or 'make -n' on the patched "
                        "tree (default: meta files when the build "
                        "directory has them)")
    b.add_argument("--only", action="append", metavar="OBJECT",
                   help="patch only this object of the build: 'kernel', "
                        "or the file name of a module (cc_dctcp.ko); can "
                        "be given more than once (default: the kernel "
                        "and every module built with it that the patch "
                        "changes; kernel/ only patches modules)")
    b.add_argument("--module-dir", action="append", metavar="DIR",
                   help="a module built outside the kernel build (a port, "
                        "a driver of one's own): the directory of its "
                        "Makefile, with the module built there.  The "
                        "patches are then for its sources, not for "
                        "SRCDIR; can be given more than once (kernel/ "
                        "only)")
    b.add_argument("--module-src", metavar="DIR",
                   help="with several --module-dir: the directory the "
                        "patches apply in (default: the one --module-dir)")
    b.add_argument("--kernel-patch", action="append", metavar="PATCH",
                   help="with --module-dir: a patch for SRCDIR that "
                        "belongs to the same fix; the one patch module "
                        "then changes the kernel (and the modules built "
                        "with it) and the module of --module-dir; more "
                        "than once")
    b.add_argument("--kernel-strip", type=int, metavar="N",
                   help="leading path components to strip from the "
                        "names in --kernel-patch (default: as -p)")
    b.add_argument("--module-make-arg", action="append", metavar="ARG",
                   help="an argument of that module's make, as its build "
                        "was given it (VAR=value); more than once "
                        "(default: SYSDIR=SRCDIR/sys, which is also "
                        "added when no SYSDIR is given)")
    b.add_argument("--skip-build-check", action="store_true",
                   help="do not compare what the original sources "
                        "compile to now with the kernel and the objects "
                        "of its build or of a module (not recommended)")
    b.add_argument("--skip-compiler-check", action="store_true")
    b.add_argument("--no-module", action="store_true",
                   help="stop after generating the module sources")
    b.add_argument("--check-running", action="store_true",
                   help="require the running kernel to have the same "
                        "build-id")
    add_data_arg(b)
    add_layout_arg(b)
    add_keep_arg(b)
    b.add_argument("--keep-line-only", action="store_true",
                   help="also patch functions whose code differs only in "
                        "__LINE__ values (left out by default)")
    add_hook_args(b)

    d = sub.add_parser("diff", help="compare original/patched objects")
    d.add_argument("pairs", nargs="+", type=parse_pair,
                   metavar="[SRC:]ORIG.o:PATCHED.o")
    d.add_argument("--json", action="store_true")
    d.add_argument("--srcdir", help="source tree before the patch (with "
                   "--patch: __LINE__-only differences)")
    add_patch_args(d)

    x = sub.add_parser("extract", help="diff and write patch objects")
    x.add_argument("pairs", nargs="+", type=parse_pair,
                   metavar="[SRC:]ORIG.o:PATCHED.o")
    x.add_argument("--kernel", required=True, help="kernel.full")
    x.add_argument("--target", metavar="FILE.ko",
                   help="the objects are part of this module, not of the "
                        "kernel (kernel/ only)")
    x.add_argument("-n", "--name", required=True)
    x.add_argument("-o", "--out", required=True, help="output directory")
    x.add_argument("--srcdir", default="/usr/src")
    x.add_argument("--objdir", default=None)
    x.add_argument("--buildpatch", metavar="PATH|auto",
                   help="write buildpatch.h records for buildpatch(8) "
                        "instead of the kernel's format")
    add_hook_args(x)
    add_patch_args(x)

    f = sub.add_parser("finalize", help="mark the static-symbol references "
                       "of a linked patch module (run by the generated "
                       "Makefile)")
    f.add_argument("module", metavar="MODULE.ko")
    f.add_argument("relocs", metavar="RELOCS.txt",
                   help="local symbol names in .kpatch.relocs order")

    i = sub.add_parser("inspect", help="show the records of a patch module")
    i.add_argument("module", metavar="MODULE.ko")
    i.add_argument("--kernel", help="kernel.full: also check build-id and "
                   "resolve every record like the kernel does")
    i.add_argument("--target", action="append", metavar="FILE.ko",
                   help="a module the patch changes or refers to: resolve "
                        "its records too (default: looked for under "
                        "'modules' next to --kernel)")
    i.add_argument("--json", action="store_true")

    t = sub.add_parser("hooks-template",
                       help="write a C file with the four callbacks of a "
                            "patch to start from (for build --hooks)")
    t.add_argument("-n", "--name", default="livepatch",
                   help="prefix of the function names (default: livepatch)")
    t.add_argument("-o", "--output", metavar="FILE.c",
                   help="write to a new file instead of standard output")
    t.add_argument("--shadow", action="store_true",
                   help="also show a shadow variable (kernel/ only)")
    t.add_argument("--state", metavar="NAME",
                   help="also show how a state is made and taken over, for "
                        "build --state NAME=VERSION (kernel/ only)")
    t.add_argument("--module", action="append", default=[],
                   metavar="MODULE.ko",
                   help="also write the hooks for a module the patch "
                        "changes, for build --obj-check, --obj-cancel, "
                        "--obj-coming and --obj-going (repeatable; kernel/ "
                        "only)")

    s = sub.add_parser(
        "snapshot", help="save what later patches need of a kernel build "
        "directory", description="Write an archive of the kernel build "
        "directory without what a later 'build' does not read (the "
        "kernel's objects, the split debug files), with a list of the "
        "sources the build read: from the meta files of a kernel built in "
        "meta mode (WITH_META_MODE), else from the .depend files of the "
        "compiler and the makefiles make reads (then run it where build "
        "runs, in make buildenv, with build's --make).  Unpack it later "
        "where the directory was (tar -xf ARCHIVE -C OBJDIR), with the "
        "source tree where it was.")
    s.add_argument("-s", "--srcdir", default="/usr/src")
    s.add_argument("-k", "--kernconf", default="GENERIC")
    s.add_argument("-d", "--objdir", help="kernel build directory (default "
                   "as for build)")
    s.add_argument("--no-modules", action="store_true",
                   help="leave the modules out: for patches of the kernel "
                        "itself only")
    s.add_argument("--compiler", action="store_true",
                   help="take the compiler of the build along (clang, with "
                        "its headers and shared libraries): build then uses "
                        "that one, whatever the host has by then")
    s.add_argument("--make", default="make",
                   help="make command, for a kernel built without meta "
                        "mode (asked which makefiles it reads; default: "
                        "make)")
    s.add_argument("-o", "--output", required=True, metavar="ARCHIVE",
                   help="NAME.tar, .tar.gz or .tar.xz")

    n = sub.add_parser(
        "index", help="describe patch modules for publishing; pick those "
        "for a kernel", description="Write a list of patch modules (file, "
        "size, SHA-256, the kernel's build-id, sets, modules) and sign it, "
        "list the entries for one kernel, or compare downloaded files with "
        "it.  Signatures are made and checked by openssl(1).")
    n.add_argument("files", nargs="*", metavar="FILE",
                   help="patch modules (none with --update: the list "
                        "written again as it is, with a new time); with "
                        "--select, --verify and --pubkey, the index file")
    n.add_argument("-o", "--output", metavar="INDEX.json")
    n.add_argument("--update", action="store_true",
                   help="keep the entries INDEX.json already has, but for "
                        "files of the same names")
    n.add_argument("--base-url", metavar="URL",
                   help="where the files are published: each entry gets "
                        "URL/FILE")
    n.add_argument("--sign-key", metavar="KEY.pem",
                   help="sign the list with this private key (RSA or EC): "
                        "INDEX.json.sig")
    n.add_argument("--pubkey", metavar="KEY.pem",
                   help="read the list only if its signature "
                        "(INDEX.json.sig) is one by the private key of "
                        "this public key")
    n.add_argument("--signature", metavar="FILE",
                   help="the signature, where it is not INDEX.json.sig")
    n.add_argument("--seen", metavar="FILE",
                   help="with --pubkey: refuse a list written before the "
                        "one taken last, whose time FILE records (and "
                        "record this one's)")
    n.add_argument("--max-age", metavar="DAYS", type=float,
                   help="with --pubkey: refuse a list written more than "
                        "DAYS days ago")
    n.add_argument("--select", metavar="BUILD-ID",
                   help="print the entries for the kernel with this "
                        "build-id ('running': sysctl kern.build_id), one a "
                        "line: file, SHA-256, sets, URL")
    n.add_argument("--verify", metavar="DIR",
                   help="compare the files in DIR with the index (with "
                        "--select: those of that kernel)")

    k = sub.add_parser("kernel-info", help="inspect a kernel image")
    k.add_argument("kernel")
    k.add_argument("--symbol")
    k.add_argument("--file", help="source file name for static symbols")
    k.add_argument("--functions", action="store_true",
                   help="count the functions that the rules of each kernel "
                   "side accept (or of --side)")
    k.add_argument("--side", choices=SIDES,
                   help="rules for --symbol and --functions: 'kpatch' "
                   "(gsoc-livepatch branch), 'kpatch-jmp' (D59491) or "
                   "'livepatch' (kernel/); default: what the image carries")

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2
    try:
        return COMMANDS[args.cmd](args)
    except (build.BuildError, diff.DiffError, elf.ElfError,
            extract.ExtractError, KernelError, module.ModuleError, OSError,
            ValueError) as e:
        print("kpatch-build: error: %s" % e, file=sys.stderr)
        return 1
    except build.Stopped as e:
        # Raised only while the build can put the tree back, and it has.
        print("kpatch-build: %s; the source tree is as it was" % e,
              file=sys.stderr)
        return 128 + e.signum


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


def pair_line_maps(args):
    """{patched object: LineContext} from --patch and the original sources
    in --srcdir, for diff and extract."""
    if not args.patch or not args.srcdir:
        return {}
    sp = build.SourcePatch(args.srcdir, args.patch, args.strip)
    sp.check()
    out = {}
    for src, _o, p in args.pairs:
        src = src or diff.ObjInfo(p).srcfile or ""
        for full in sp.files:
            path = os.path.relpath(full, args.srcdir)
            if path == src or path.endswith("/" + src) or \
                    src.endswith("/" + path):
                out[p] = sp.line_context(full)
                break
    return out


def cmd_diff(args):
    results = []
    maps = pair_line_maps(args)
    touched = patchmap.touched(args.patch)
    for src, o, p in args.pairs:
        results.append(diff.diff_objects(diff.ObjInfo(o, src),
                                         diff.ObjInfo(p, src),
                                         maps.get(p), touched,
                                         args.change_data or ()))
    layout.check(results, args.layout_ok or ())
    if args.json:
        json.dump([r.as_dict() for r in results], sys.stdout, indent=2)
        print()
    else:
        build.print_report(results, [], fh=sys.stdout)
    return 1 if any(r.errors for r in results) else 0


def cmd_extract(args):
    kimg = KernelImage(args.kernel)
    target = None
    if args.target:
        build.check_targets(kimg, args.buildpatch)
        target = ModuleImage(args.target, kimg.by_data)
    diffs, exs = build.analyze(args.pairs and
                               [(s, o, p, target) for s, o, p in args.pairs],
                               kimg, args.out, pair_line_maps(args),
                               args.keep_line_only,
                               patchmap.touched(args.patch),
                               build.other_modules(
                                   os.path.dirname(os.path.abspath(
                                       args.kernel)),
                                   [args.target] if args.target else [],
                                   kimg.by_data),
                               args.change_data or (), args.layout_ok or ())
    build.print_report(diffs, exs, fh=sys.stdout)
    hooks = {h: getattr(args, h) for h in meta.HOOK_NAMES}
    objdir = args.objdir or os.path.dirname(os.path.abspath(args.kernel))
    if any(x.funcs or x.data for x in exs):
        build.write_module_sources(
            args.out, args.name, exs, kimg, hooks, None, args.srcdir, objdir,
            os.path.abspath(args.kernel), [args.hooks] if args.hooks else [],
            args.buildpatch, args.replace or bool(args.replace_set),
            args.replace_set, build.obj_hooks_of(args), args.per_thread,
            build.states_of(args))
    with open(os.path.join(args.out, "report.json"), "w") as fh:
        json.dump(build.report_json(diffs, exs, kimg), fh, indent=2)
    bad = [e for d in diffs for e in d.errors] + \
          [e for x in exs for e in x.errors]
    return 1 if bad else 0


def cmd_finalize(args):
    n = module.finalize(args.module, module.read_list(args.relocs))
    print("kpatch-build: %s: %d static reference(s) marked" %
          (args.module, n))
    return 0


def find_module(kernel, name):
    """The module of that file name in the build directory of a kernel
    (under 'modules', where the kernel's make builds them), or None."""
    top = os.path.join(os.path.dirname(os.path.abspath(kernel)),
                       build.MODULES_DIR)
    found = [os.path.join(d, name) for d, _dirs, files in os.walk(top)
             if name in files]
    return found[0] if len(found) == 1 else None


def cmd_inspect(args):
    pm = module.PatchModule(args.module)
    res = {"module": args.module, "version": pm.version,
           "build_id": pm.build_id.hex(), "sets": pm.sets,
           "relocs": pm.relocs, "marked": pm.marked, "objs": pm.objs,
           "replaces": pm.replaces, "states": pm.states,
           "objhooks": pm.objhooks,
           "objchecks": pm.objchecks,
           "data": pm.data, "stubs": pm.stubs}
    problems = module.set_problems(pm) + module.stub_problems(pm)
    notes = []
    recs = [("func", f["old_sym"], f["sympos"], f["old_obj"])
            for st in pm.sets for f in st["funcs"]] + \
           [("reloc", r["sym"], r["sympos"], r["obj"]) for r in pm.relocs] + \
           sorted({("data", r["sym"], r["sympos"], r["obj"])
                   for r in pm.data})
    for i, r in enumerate(pm.data):
        if r["set"] not in {st["name"] for st in pm.sets}:
            problems.append("data record %d: %s is not a set of the patch" %
                            (i, r["set"]))
    listed = {o["name"]: o for o in pm.objs}
    for kind, records, names in (
            ("hook", pm.objhooks, module.OBJHOOK_NAMES),
            ("check", pm.objchecks, module.OBJCHECK_NAMES)):
        for i, r in enumerate(records):
            what = "module %s record %d" % (kind, i)
            if r["set"] not in {st["name"] for st in pm.sets}:
                problems.append("%s: %s is not a set of the patch" %
                                (what, r["set"]))
            if r["obj"] not in listed:
                problems.append("%s: %s is not in the patch's list of "
                                "modules" % (what, r["obj"]))
            if not any(r[h] for h in names):
                problems.append("%s: no function" % what)
    # The kernel side refuses a list of replaced sets like these.
    cumulative = {st["name"] for st in pm.sets
                  if st["flags"] & module.SET_REPLACE}
    for i, r in enumerate(pm.replaces):
        if r["set"] not in cumulative:
            problems.append("replace record %d: %s is not a cumulative set "
                            "of the patch" % (i, r["set"]))
        if not r["old"] or not meta.SET_NAME_RE.match(r["old"]):
            problems.append("replace record %d: bad name of the set to "
                            "replace (%r)" % (i, r["old"]))
        elif r["old"] == r["set"]:
            problems.append("replace record %d: %s replaces itself" %
                            (i, r["set"]))
        elif r in pm.replaces[:i]:
            problems.append("replace record %d: %s listed twice" %
                            (i, r["old"]))
    for i, r in enumerate(pm.states):
        if r["set"] not in {st["name"] for st in pm.sets}:
            problems.append("state record %d: %s is not a set of the patch" %
                            (i, r["set"]))
        if not r["name"] or not meta.SET_NAME_RE.match(r["name"]) or \
                r["version"] < 1 or r["flags"]:
            problems.append("state record %d: the kernel does not take it "
                            "(%r, version %d, flags %#x)" % (
                                i, r["name"], r["version"], r["flags"]))
        elif (r["set"], r["name"]) in [(o["set"], o["name"])
                                       for o in pm.states[:i]]:
            problems.append("state record %d: %s listed twice" %
                            (i, r["name"]))
    # What stands for each object of the records: the kernel, a module.
    images = {}
    if args.kernel:
        kimg = images[module.KERNEL] = KernelImage(args.kernel)
        if kimg.build_id != pm.build_id:
            problems.append("build-id %s, kernel has %s" %
                            (pm.build_id.hex(), kimg.build_id_hex))
    for path in args.target or ():
        t = ModuleImage(path)
        images[t.name] = t
        if t.name not in listed:
            problems.append("%s is not a module the patch changes" % t.name)
    for name in sorted(listed):
        if name == module.KERNEL:
            problems.append("the kernel is in the list of modules")
        elif name not in images and args.kernel:
            path = find_module(args.kernel, name)
            if path is not None:
                images[name] = ModuleImage(path)
        if name in images and name != module.KERNEL:
            want = (listed[name]["funcs"], listed[name]["id"])
            # Which of the two a patch names, the kernel tells; without
            # that image either is right.
            ids = [images[name].func_id(data) for data in (True, False)
                   if not args.kernel or data == kimg.by_data]
            got = ids[0]
            if want not in ids:
                problems.append(
                    "built for another %s (%d functions, id %08x; %s has "
                    "%d, %08x)" % ((name,) + want + (images[name].path,) +
                                   got))
    if images:
        res["resolved"] = []
    for kind, name, pos, obj in recs:
        obj = obj or module.KERNEL
        if obj != module.KERNEL and obj not in listed:
            problems.append("%s %s: %s is not in the patch's list of "
                            "modules" % (kind, name, obj))
        img = images.get(obj)
        if img is None:
            if images and obj != module.KERNEL:
                note = "records for %s not checked (no --target %s)" % (
                    obj, obj)
                if note not in notes:
                    notes.append(note)
            continue
        if name == THIS_FILE and obj != module.KERNEL:
            continue            # the module itself, there when it is
        m = img.matches(name)
        if not m and kind == "reloc" and obj != module.KERNEL:
            m = [sym for _pos, sym in filter(None, [img.set_end(name)])]
        if pos < 0 or pos >= len(m):
            problems.append("%s %s: sympos %d out of range (%d "
                            "candidates%s)" % (
                                kind, name, pos, len(m),
                                "" if obj == module.KERNEL else " in " + obj))
            continue
        sym = m[pos]
        res["resolved"].append({"kind": kind, "name": name,
                                "sympos": pos, "object": obj,
                                "address": sym.value,
                                "file": img.file_of(sym),
                                "size": sym.size})
        if kind == "func":
            problems += ["%s: %s" % (name, p)
                         for p in img.check_patchable(sym)]
    res["problems"] = problems
    res["notes"] = notes
    if args.json:
        json.dump(res, sys.stdout, indent=2)
        print()
        return 1 if problems else 0
    print("module:    %s (format %d)" % (args.module, pm.version))
    print("build-id:  %s" % pm.build_id.hex())
    changed = {f["old_obj"] for st in pm.sets for f in st["funcs"]}
    for o in pm.objs:
        print("%-10s %s (%d functions, id %08x)" % (
            "changes:" if o["name"] in changed else "refers to:",
            o["name"], o["funcs"], o["id"]))
    for st in pm.sets:
        olds = [r["old"] or "?" for r in pm.replaces
                if r["set"] == st["name"]]
        print("set %s:%s%s%s" % (
            st["name"],
            (" replace" + ("=" + ",".join(olds) if olds else ""))
            if st["flags"] & module.SET_REPLACE else "",
            " per-thread" if st["flags"] & module.SET_PERTHREAD else "",
            "".join(" %s=%s" % kv for kv in sorted(st["hooks"].items()))))
        for f in st["funcs"]:
            print("  func  %s #%d (%s) -> %s" % (f["old_sym"], f["sympos"],
                                                 f["old_obj"], f["new_sym"]))
        for r in pm.data:
            if r["set"] == st["name"]:
                print("  data  %s+%d #%d (%s), %d bytes%s" % (
                    r["sym"], r["off"], r["sympos"], r["obj"], r["size"],
                    ", a vnode operation" if r["flags"] & module.DATA_VOP
                    else ", the methods of a class"
                    if r["flags"] & module.DATA_KOBJ else ""))
        for r in pm.states:
            if r["set"] == st["name"]:
                print("  state %s, version %d" % (r["name"], r["version"]))
        for r in pm.objchecks + pm.objhooks:
            if r["set"] == st["name"]:
                print("  hooks %s:%s" % (r["obj"], "".join(
                    " %s=%s" % (h, r[h]) for h in
                    module.OBJCHECK_NAMES + module.OBJHOOK_NAMES
                    if r.get(h))))
    for i, r in enumerate(pm.relocs):
        users = [n for n, v in pm.marked.items() if v == i]
        print("  reloc %d: %s #%d (%s) <- %s" % (i, r["sym"], r["sympos"],
                                                 r["obj"], ", ".join(users)
                                                 or "unused"))
    for r in res.get("resolved", ()):
        # A module has no addresses before it is loaded: the place in
        # its section stands there.
        print("  %-5s %s #%d = %s%#x (%s, %d bytes)" % (
            r["kind"], r["name"], r["sympos"],
            "" if r["object"] == module.KERNEL else r["object"] + "+",
            r["address"], r["file"] or "global", r["size"]))
    for n in notes:
        print("note: %s" % n)
    for p in problems:
        print("problem: %s" % p)
    return 1 if problems else 0


def cmd_snapshot(args):
    if args.objdir is None:
        args.objdir = default_objdir(args.srcdir, args.kernconf)
    moddirs = [] if args.no_modules else build.module_dirs(args.objdir)
    tmp = compiler = None
    try:
        if args.compiler:
            # Next to the archive: on one file system with the compiler it
            # takes no room, and there is room for the archive there.
            tmp = tempfile.mkdtemp(prefix=".kpb-compiler.", dir=os.path.
                                   dirname(os.path.abspath(args.output)))
            compiler = build.take_compiler(os.path.abspath(args.objdir),
                                           build.make_argv(args), tmp)
        man, count, size, left = snapshot.save(
            args.srcdir, args.objdir, args.output, moddirs,
            not args.no_modules, build.make_argv(args), compiler=compiler)
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
    print("%s: kernel %s%s, %d file(s), %.1f MB (%.1f MB left out), "
          "%d source file(s) listed%s" % (
              args.output, man["build_id"],
              " of revision %s" % man["revision"] if man["revision"]
              else "", count, size / 1e6, left / 1e6, len(man["sources"]),
              "" if man.get("commands", "meta") == "meta" else
              " (no meta files: the commands will come from make, the "
              "objects that read a patch from the .depend files)"))
    if compiler is not None:
        print("with the compiler of the build (%s): %d file(s) in %s" % (
            man["compiler"]["command"], len(man["compiler"]["files"]),
            toolchain.DIR))
    print("unpack: mkdir -p %s && tar -xf %s -C %s" % (
        man["objdir"], os.path.basename(args.output), man["objdir"]))
    return 0


def cmd_index(args):
    if (args.seen or args.max_age is not None) and args.pubkey is None:
        raise ValueError("--seen and --max-age need --pubkey: the time a "
                         "list says it was written is worth what its "
                         "signature is")
    if args.max_age is not None and not args.max_age > 0:
        raise ValueError("--max-age: a number of days above 0")
    reading = args.select is not None or args.verify is not None or \
        args.pubkey is not None
    if reading:
        if args.output or args.update or args.base_url or args.sign_key:
            raise ValueError("--select, --verify and --pubkey read an "
                             "index; -o, --update, --base-url and "
                             "--sign-key write one")
        if len(args.files) != 1:
            raise ValueError("--select, --verify and --pubkey take one "
                             "index file")
        sig = args.signature or args.files[0] + index.SIG
        if args.pubkey is None and os.path.exists(sig):
            print("kpatch-build: %s is not checked: give the publisher's "
                  "public key with --pubkey" % sig, file=sys.stderr)
        doc = index.read_doc(args.files[0], args.pubkey, args.signature)
        if args.seen or args.max_age is not None:
            index.fresh(doc["issued"], args.files[0], args.seen,
                        None if args.max_age is None
                        else args.max_age * 86400)
        entries = doc["patches"]
        if args.select is not None:
            bid = args.select
            if bid == "running":
                bid = build.running_build_id()
                if bid is None:
                    raise ValueError("no kern.build_id here: name the "
                                     "build-id")
            entries = index.select(entries, bid)
            if not entries:
                print("kpatch-build: no patch for the kernel %s in %s" %
                      (bid, args.files[0]), file=sys.stderr)
        if args.verify is not None:
            problems = index.verify(entries, args.verify)
            for line in problems:
                print("problem: " + line)
            if problems:
                return 1
        for e in entries:
            print("\t".join([e["file"], e["sha256"],
                             ",".join(s["name"] for s in e["sets"]),
                             e.get("url", "-")]))
        return 0
    if not args.output:
        raise ValueError("index: -o INDEX.json, or --select, --verify or "
                         "--pubkey")
    if args.signature and not args.sign_key:
        raise ValueError("--signature without --sign-key: nothing signs "
                         "the list")
    if not args.files and not args.update:
        raise ValueError("index: no patch module to list (with --update "
                         "and none, the list is written again)")
    entries = index.write(
        args.output, [index.entry(f, args.base_url) for f in args.files],
        args.update, args.sign_key, args.signature)
    kernels = {e["build_id"] for e in entries}
    sig = args.signature or args.output + index.SIG
    print("%s: %d patch(es) for %d kernel(s)%s" %
          (args.output, len(entries), len(kernels),
           ", signed: " + sig if args.sign_key else ""))
    if not args.sign_key and os.path.exists(sig):
        print("kpatch-build: %s was not made for this list: sign the list "
              "(--sign-key) or remove it" % sig, file=sys.stderr)
    return 0


def cmd_hooks_template(args):
    text = hooks.render(args.name, args.shadow, args.module, args.state)
    if args.output:
        with open(args.output, "x") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    return 0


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
            probs = (kimg.check_patchable(sym, args.side)
                     if sym.type == 2 else [])
            print("selected:  sympos %d%s" % (
                pos, "" if not probs else " (" + "; ".join(probs) + ")"))
    if args.functions:
        print("side:      %s" % (kimg.live_patch_side or "none"))
        for side in ([args.side] if args.side else kimg.sides):
            print_function_stats(kimg.function_stats(side))
    return 0


FUNCTION_RULES = {
    "kpatch": "gsoc-livepatch: more than 5 bytes, first byte 'push %rbp'",
    "kpatch-jmp": "D59491: more than 5 bytes",
    "livepatch": "kernel/: room for its jump"}
PROBLEM_NAMES = [("push-rbp", "no 'push %rbp' first"),
                 ("small", "too small"),
                 ("protected", "the side's own functions"),
                 ("no-code", "code not in the image"),
                 ("entry", "branches to its entry")]


def print_function_stats(st):
    n = st["functions"]
    pct = 100.0 * st["patchable"] / n if n else 0.0
    print("%s rules (%s):" % (st["side"], FUNCTION_RULES[st["side"]]))
    print("  %-26s %7d (%d addresses)" % ("functions", n,
                                            st["addresses"]))
    print("  %-26s %7d (%.1f%%)" % ("patchable", st["patchable"], pct))
    if "per_thread" in st:
        print("  %-26s %7d (%.1f%%)" % (
            "thread by thread", st["per_thread"],
            100.0 * st["per_thread"] / n if n else 0.0))
        print("  %-26s %7d (%.1f%%)" % (
            "of them, one instruction", st["entry_single"],
            100.0 * st["entry_single"] / n if n else 0.0))
    for code, label in PROBLEM_NAMES:
        if st["problems"].get(code):
            print("  %-26s %7d" % (label, st["problems"][code]))
    if st["first_bytes"]:
        top = sorted(st["first_bytes"].items(), key=lambda kv: (-kv[1],
                                                                kv[0]))
        print("  first byte instead: %s" % ", ".join(
            "%#04x %d" % kv for kv in top[:8]))


COMMANDS = {"build": cmd_build, "diff": cmd_diff, "extract": cmd_extract,
            "finalize": cmd_finalize, "inspect": cmd_inspect,
            "hooks-template": cmd_hooks_template,
            "kernel-info": cmd_kernel_info, "snapshot": cmd_snapshot,
            "index": cmd_index}
