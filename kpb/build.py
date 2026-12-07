"""build.py — drive the full build of a live patch on a FreeBSD host (kpatch-build)

Pipeline:
  1. apply the source patch to the kernel tree;
  2. find the objects the patched files go into and how each of them is
     compiled: from the meta files of a kernel built in meta mode
     (bmeta.py), else by asking make(1) in the kernel build directory
     what is now out of date ("make -n");
  3. compile those files with the same command plus -ffunction-sections
     -fdata-sections, once patched and once (after reverting) original;
  4. compare the object pairs (diff.py) and extract changed code (extract.py);
  5. generate metadata and build the module with buildpatch.mk.

The source tree is always reverted, and file timestamps restored, even when a
step fails.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import concurrent.futures
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

from . import bmeta, diff, extract, meta, module, patchmap
from .kernel import KernelImage

COMPILERS = re.compile(r"(^|/)(cc|c\+\+|clang(\+\+)?(-\d+)?|gcc\d*|"
                       r"x86_64-[\w.-]+-(cc|gcc|clang))$")
DROP_WITH_ARG = {"-MF", "-MT", "-MQ", "-o"}
DROP_FLAGS = {"-MD", "-MMD", "-MP", "-Werror"}
EXTRA_FLAGS = ["-ffunction-sections", "-fdata-sections", "-Wno-error"]
ALWAYS_REBUILT = {"vers.c"}


class BuildError(Exception):
    pass


def log(msg):
    print("kpatch-build: " + msg, file=sys.stderr, flush=True)


def run(argv, cwd=None, env=None, capture=False):
    try:
        p = subprocess.run(argv, cwd=cwd, env=env, check=False,
                           stdout=subprocess.PIPE if capture else None,
                           stderr=subprocess.PIPE if capture else None,
                           universal_newlines=True)
    except OSError as e:
        raise BuildError("%s: %s" % (argv[0], e))
    if p.returncode != 0:
        err = (p.stderr or "").strip()[-2000:] if capture else ""
        raise BuildError("command failed (%d): %s\n%s" %
                         (p.returncode, " ".join(shlex.quote(a) for a in argv),
                          err))
    return p.stdout if capture else None


# -- patch handling ----------------------------------------------------------

def patched_files(patch_path, strip, removed=False):
    """Files a patch changes or adds; with removed, also those it
    deletes."""
    files = []
    old = None
    with open(patch_path, errors="replace") as fh:
        for line in fh:
            if line.startswith("--- "):
                old = line[4:].split("\t")[0].strip()
            elif line.startswith("+++ "):
                path = line[4:].split("\t")[0].strip()
                if path == "/dev/null":
                    if not removed or old in (None, "/dev/null"):
                        continue
                    path = old
                parts = path.split("/")
                name = "/".join(parts[strip:])
                if name not in files:
                    files.append(name)
                old = None
    return files


class SourcePatch:
    """Applies patches to the tree and guarantees the revert."""

    def __init__(self, srcdir, patches, strip):
        self.srcdir = srcdir
        self.patches = patches
        self.strip = strip
        self.applied = []
        self.mtimes = {}
        self.files = []         # every file the patches touch
        for p in patches:
            for f in patched_files(p, strip, removed=True):
                full = os.path.join(srcdir, f)
                if full not in self.files:
                    self.files.append(full)
                if os.path.exists(full) and full not in self.mtimes:
                    st = os.stat(full)
                    self.mtimes[full] = (st.st_atime_ns, st.st_mtime_ns)

    def _patch(self, p, reverse=False, dry=False):
        argv = ["patch", "-p%d" % self.strip, "-s", "-f", "-N", "-d",
                self.srcdir, "-i", os.path.abspath(p)]
        if reverse:
            argv.insert(1, "-R")
        if dry:
            argv.insert(1, "--dry-run")
        run(argv, capture=True)

    def check(self):
        for p in self.patches:
            self._patch(p, dry=True)

    def apply(self):
        for p in self.patches:
            self._patch(p)
            self.applied.append(p)

    def revert(self):
        while self.applied:
            self._patch(self.applied.pop(), reverse=True)

    def restore_times(self):
        for path, (atime, mtime) in self.mtimes.items():
            if os.path.exists(path):
                os.utime(path, ns=(atime, mtime))
        # Objects are untouched, so make(1) sees the tree as before.


# -- compile command discovery ----------------------------------------------

class CompileCmd:
    def __init__(self, src, obj, argv, cwd=None):
        self.src = src
        self.obj = obj
        self.argv = argv
        self.cwd = cwd          # where it runs: the line's last 'cd'

    def variant(self, out):
        argv = []
        skip = False
        for a in self.argv:
            if skip:
                skip = False
                continue
            if a in DROP_WITH_ARG:
                skip = True
                continue
            if a in DROP_FLAGS or a.startswith(("-MF", "-MT", "-MQ")):
                continue
            argv.append(a)
        return argv + EXTRA_FLAGS + ["-o", out]


SEPARATORS = (";", "&&", "||", "|", "&")


def shell_commands(line, cwd):
    """The simple commands of one shell line, as (directory, argv).  A
    'cd DIR' moves the commands after it, to the end of the line or of
    the subshell it stands in.  Enough for the lines make runs, not a
    shell parser: quotes are undone first, so a quoted ';' at the end of
    a word is taken for a real one."""
    try:
        toks = shlex.split(line)
    except ValueError:
        return []
    out, cur, stack = [], [], []

    def end():
        nonlocal cwd
        if cur:
            out.append((cwd, list(cur)))
            if cur[0] == "cd" and len(cur) == 2:
                cwd = os.path.normpath(os.path.join(cwd, cur[1]))
            del cur[:]

    for t in toks:
        while not cur and t[:1] == "(":
            stack.append(cwd)
            t = t[1:]
        tail = []
        while len(t) > 1 and (t[-1] == ";" or (t[-1] == ")" and
                                               len(stack) > tail.count(")"))):
            tail.insert(0, t[-1])
            t = t[:-1]
        for w in [t] + tail:
            if w in SEPARATORS:
                end()
            elif w == ")" and stack and (tail or not cur or t == ")"):
                end()
                cwd = stack.pop()
            elif w:
                cur.append(w)
    end()
    return out


def split_commands(line):
    return [argv for _cwd, argv in shell_commands(line, os.curdir)]


def parse_make_n(output, objdir):
    """Extract compile commands from 'make -n' output."""
    result = {}
    objdir = os.path.normpath(objdir)
    for line in output.splitlines():
        # A line is one shell: 'cd DIR && cc -c file.c' compiles in DIR.
        for cwd, argv in shell_commands(line, objdir):
            ci = 0
            if os.path.basename(argv[0]) == "ccache":
                ci = 1
            if len(argv) <= ci or not COMPILERS.search(argv[ci]):
                continue
            if "-c" not in argv:
                continue
            srcs = [a for a in argv if a.endswith((".c", ".S", ".s"))
                    and not a.startswith("-")]
            if len(srcs) != 1:
                continue
            src = srcs[0]
            if not os.path.isabs(src):
                src = os.path.normpath(os.path.join(cwd, src))
            obj = None
            if "-o" in argv[:-1]:
                obj = argv[argv.index("-o") + 1]
            if not obj:
                obj = os.path.splitext(os.path.basename(src))[0] + ".o"
            if cwd != objdir:
                # Named as make names it: by its place in objdir.
                full = os.path.normpath(os.path.join(cwd, obj))
                obj = os.path.relpath(full, objdir) \
                    if full.startswith(objdir + os.sep) else full
            result[obj] = CompileCmd(src, obj, argv, cwd)
    return result


def make_argv(args):
    """The make(1) command; bmake with FreeBSD's share/mk on other hosts."""
    return shlex.split(getattr(args, "make", None) or "make")


def discover(objdir, target, env, make=("make",)):
    out = run(list(make) + ["-n", target], cwd=objdir, env=env,
              capture=True)
    return parse_make_n(out, objdir)


def discover_meta(objdir, files):
    """The same answer from the meta files of a kernel built in meta mode
    (bmeta.py): the compile commands of the objects that depend on one of
    files (the files a patch touches), as bmake ran them, without a look
    at any timestamp of the sources.  Raises bmeta.MetaError when the
    meta files cannot tell, and BuildError for what no way of asking
    would make right."""
    metas = bmeta.scan(objdir)
    real = bmeta.Resolver()
    want = {real(objdir, f): f for f in files}
    robj = os.path.realpath(objdir)
    cmds, generated, incomplete = {}, [], []
    direct, used = set(), set()
    for m in metas:
        if real(m.cwd, ".") != robj:
            raise bmeta.MetaError("%s was written in %s" % (m.path, m.cwd))
        cc = parse_make_n("\n".join(m.shell_commands()), m.cwd).get(m.target)
        deps = m.reads
        if deps is None and cc is not None:
            deps = bmeta.read_depend(
                os.path.join(objdir, ".depend." + m.target), m.cwd)
        known = set(m.mentions())
        if deps is not None:
            known |= deps
        hit = sorted(want[r] for r in {real(*d) for d in known}
                     if r in want)
        if cc is None:
            if hit and m.target not in ALWAYS_REBUILT:
                generated.append("%s (from %s)" % (m.target, hit[0]))
            continue
        direct.add(real(m.cwd, cc.src))
        if deps is None and os.path.basename(cc.src) not in ALWAYS_REBUILT:
            incomplete.append(m.target)
        if not hit:
            continue
        used.update(hit)
        obj = os.path.join(objdir, m.target)
        if m.reads is not None and os.path.exists(obj) and \
                os.stat(obj).st_mtime_ns > os.stat(m.path).st_mtime_ns:
            raise bmeta.MetaError(
                "%s is newer than its meta file; was the kernel rebuilt "
                "without meta mode?" % obj)
        cmds[m.target] = cc
    if generated:
        raise BuildError("the patch changes what the build generates other "
                         "files from, not supported: %s" %
                         ", ".join(sorted(generated)))
    if incomplete and any(r not in direct for r in want):
        raise bmeta.MetaError(
            "no dependency data for %s (neither filemon data nor a .depend "
            "file)" % incomplete[0])
    for f in files:
        if f not in used and os.path.exists(f):
            log("note: no object of the kernel reads %s" % f)
    return cmds


# -- compiler identity --------------------------------------------------------

def compiler_version(cc_argv, env):
    out = run(cc_argv + ["--version"], env=env, capture=True)
    first = out.splitlines()[0] if out else ""
    m = re.search(r"clang version (\d+\.\d+\.\d+)", first)
    if m:
        return ("clang", m.group(1)), first
    m = re.search(r"(\d+\.\d+\.\d+)", first)
    return (("gcc", m.group(1)) if m else None), first


def compiler_argv(cmd):
    """Compiler part of a compile command (keeps ccache/target flags)."""
    argv = list(cmd.argv)
    i = 1 if os.path.basename(argv[0]) == "ccache" else 0
    cc = argv[i:i + 1]
    # Flags that select the compiler/target must come along for --version.
    for a in argv[i + 1:]:
        if a.startswith(("-target", "--target", "--sysroot", "-B")):
            cc.append(a)
    return cc


def check_compiler(kimg, cmd, env):
    ver, line = compiler_version(compiler_argv(cmd), env)
    kvers = kimg.compiler_versions()
    if not kvers:
        log("warning: kernel image has no .comment; compiler not verified")
        return
    if ver not in kvers:
        raise BuildError(
            "compiler mismatch: kernel built with %s, current compiler is "
            "'%s'.  Different inlining decisions can silently leave old code "
            "in place.  Build inside 'make buildenv' of the same tree, or "
            "pass --skip-compiler-check if you know what you are doing." %
            (", ".join("%s %s" % v for v in sorted(kvers)), line))


def running_build_id():
    try:
        out = subprocess.run(["sysctl", "-n", "kern.build_id"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.strip().lower() or None


# -- the pipeline -------------------------------------------------------------

def compile_all(cmds, outdir, objdir, env, jobs):
    os.makedirs(outdir, exist_ok=True)

    def one(c):
        out = os.path.join(outdir, os.path.basename(c.obj))
        run(c.variant(out), cwd=c.cwd or objdir, env=env, capture=True)
        return out

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        return dict(zip([c.obj for c in cmds], ex.map(one, cmds)))


def finalize_command():
    """Command line that runs 'kpatch-build finalize' with this Python."""
    tool = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "kpatch-build")
    return "%s %s finalize" % (shlex.quote(sys.executable), shlex.quote(tool))


def check_replace(kimg, buildpatch):
    """A cumulative patch (--replace) is a set flag that only kernel/ of
    this repository knows and only the tool's own writer sets."""
    if buildpatch:
        raise BuildError("--replace cannot be used with --buildpatch: "
                         "buildpatch(8) writes no set flags")
    side = kimg.live_patch_side
    if side != "livepatch":
        raise BuildError("--replace needs a kernel with 'options "
                         "LIVEPATCH' (kernel/ of kpatch-build); this one "
                         "has %s" % ("the upstream code, which has no "
                                     "cumulative patches" if side else
                                     "no live-patching code"))


def write_module_sources(kmoddir, name, extractions, kimg, hooks, sources,
                         srcdir, objdir, kpath, extra, buildpatch=None,
                         replace=False):
    """kpb_meta.c and Makefile; the kernel's record format unless
    buildpatch names buildpatch(8) (then buildpatch.h records)."""
    objs = [x.out_path for x in extractions]
    if replace:
        check_replace(kimg, buildpatch)
    if buildpatch:
        with open(os.path.join(kmoddir, "kpb_meta.c"), "w") as fh:
            fh.write(meta.render_meta_c(name, extractions, hooks, sources))
        with open(os.path.join(kmoddir, "Makefile"), "w") as fh:
            fh.write(meta.render_makefile(
                name, objs, srcdir, objdir, kpath,
                "buildpatch" if buildpatch == "auto" else buildpatch, extra))
        return
    with open(os.path.join(kmoddir, "kpb_meta.c"), "w") as fh:
        fh.write(module.render_meta_c(name, extractions, kimg.build_id,
                                      hooks, sources, replace))
    with open(os.path.join(kmoddir, module.RELOCS_LIST), "w") as fh:
        fh.write(module.render_relocs_list(extractions))
    with open(os.path.join(kmoddir, "Makefile"), "w") as fh:
        fh.write(module.render_makefile(name, objs, srcdir,
                                        finalize_command(), extra))


def check_module(ko, name, extractions, kimg):
    """Read the finished module back and compare it with what was meant."""
    try:
        pm = module.PatchModule(ko)
    except module.ModuleError as e:
        raise BuildError("module check: %s" % e)
    funcs = [f for x in extractions for f in x.funcs]
    relocs = module.reloc_order(extractions)
    problems = []
    if pm.build_id != kimg.build_id:
        problems.append("build-id differs from the kernel's")
    if [st["name"] for st in pm.sets] != [name]:
        problems.append("unexpected sets %r" % [st["name"] for st in pm.sets])
    else:
        got = [(f["old_sym"], f["sympos"]) for f in pm.sets[0]["funcs"]]
        if got != [(f.name, f.sympos) for f in funcs]:
            problems.append("function records %r" % got)
    if [(r["sym"], r["sympos"]) for r in pm.relocs] != \
            [(r.real_name, r.sympos) for r in relocs]:
        problems.append("relocation records differ")
    want = {r.local_name: i for i, r in enumerate(relocs)}
    if pm.marked != want:
        problems.append("marked symbols %r, expected %r" % (pm.marked, want))
    if problems:
        raise BuildError("module check of %s failed: %s" %
                         (ko, "; ".join(problems)))


def find_buildpatch(args, workdir, env):
    if args.buildpatch and args.buildpatch != "auto":
        return os.path.abspath(args.buildpatch)
    found = shutil.which("buildpatch")
    if found:
        return found
    tooldir = os.path.join(args.srcdir, "tools", "tools", "buildpatch")
    if not os.path.isdir(tooldir):
        raise BuildError("buildpatch not found and %s does not exist; is the "
                         "live-patching branch applied to the tree?" % tooldir)
    bpobj = os.path.join(workdir, "buildpatch-obj")
    os.makedirs(bpobj, exist_ok=True)
    benv = dict(env, MAKEOBJDIR=bpobj)
    log("building buildpatch from %s" % tooldir)
    run(make_argv(args) + ["-C", tooldir, "all"], env=benv, capture=True)
    path = os.path.join(bpobj, "buildpatch")
    if not os.path.exists(path):
        raise BuildError("buildpatch build did not produce %s" % path)
    return path


def kernel_image_path(objdir):
    for name in ("kernel.full", "kernel"):
        p = os.path.join(objdir, name)
        if os.path.exists(p):
            return p
    raise BuildError("no kernel.full or kernel in %s; build the kernel "
                     "first" % objdir)


def analyze(pairs, kimg, kmoddir, line_ctx=None, keep_line_only=False):
    """pairs: list of (srcfile, orig_obj, patched_obj); line_ctx:
    {patched_obj: patchmap.LineContext}. Returns report."""
    diffs, extractions = [], []
    os.makedirs(kmoddir, exist_ok=True)
    tu = 0
    for srcfile, o, p in pairs:
        oi = diff.ObjInfo(o, srcfile)
        pi = diff.ObjInfo(p, srcfile)
        d = diff.diff_objects(oi, pi, (line_ctx or {}).get(p))
        if keep_line_only and d.line_only:
            d.changed = sorted(d.changed + d.line_only)
            d.kept_line_only = True
        diffs.append(d)
        if not d.has_changes or d.errors:
            continue
        out = os.path.join(kmoddir, "kpb_tu%d.o" % tu)
        ex = extract.extract(d, pi, kimg, tu, out)
        extractions.append(ex)
        tu += 1
    return diffs, extractions


def print_report(diffs, extractions, fh=sys.stderr):
    for d in diffs:
        if not (d.has_changes or d.errors or d.warnings):
            continue
        print("  %s:" % d.srcfile, file=fh)
        kept = getattr(d, "kept_line_only", False)
        for n in d.changed:
            if not (kept and n in d.line_only):
                print("    changed  %s" % n, file=fh)
        for n in d.line_only:
            print("    line     %s (only __LINE__ values differ; %s)" %
                  (n, "patched anyway, --keep-line-only" if kept else
                   "left out"), file=fh)
        for n in d.new_funcs:
            print("    new      %s" % n, file=fh)
        for n in d.new_objects:
            print("    new data %s" % n, file=fh)
        for w in d.warnings:
            print("    warning: %s" % w, file=fh)
        for e in d.errors:
            print("    ERROR: %s" % e, file=fh)
    for ex in extractions:
        if ex.relaxed:
            print("    note: %d GOT reference(s) rewritten as direct ones" %
                  ex.relaxed, file=fh)
        for r in ex.relocs:
            print("    static ref %s (%s, sympos %d)" %
                  (r.real_name, r.srcfile, r.sympos), file=fh)
        for w in ex.warnings:
            print("    warning: %s" % w, file=fh)
        for e in ex.errors:
            print("    ERROR: %s" % e, file=fh)


def report_json(diffs, extractions, kimg):
    return {
        "kernel": kimg.path, "build_id": kimg.build_id_hex,
        "units": [d.as_dict() for d in diffs],
        "patched_functions": [
            {"name": f.name, "file": f.srcfile, "sympos": f.sympos,
             "replacement": f.new_name}
            for ex in extractions for f in ex.funcs],
        "static_references": [
            {"name": r.real_name, "file": r.srcfile, "sympos": r.sympos,
             "symbol": r.local_name}
            for ex in extractions for r in ex.relocs],
    }


def build(args):
    env = dict(os.environ)
    srcdir = os.path.abspath(args.srcdir)
    objdir = os.path.abspath(args.objdir)
    workdir = os.path.abspath(args.workdir)
    os.makedirs(workdir, exist_ok=True)
    kpath = kernel_image_path(objdir)
    kimg = KernelImage(kpath)
    log("kernel image %s, build-id %s" % (kpath, kimg.build_id_hex))
    if args.check_running:
        rid = running_build_id()
        if rid != kimg.build_id_hex:
            raise BuildError("running kernel build-id %s differs from %s" %
                             (rid, kimg.build_id_hex))
    target = args.make_target or os.path.basename(kpath)
    replace = bool(getattr(args, "replace", False))
    if replace:
        check_replace(kimg, args.buildpatch)

    sp = SourcePatch(srcdir, args.patches, args.strip)
    sp.check()
    # The meta files answer for the tree as it is; make is asked about
    # the patched one.
    how = getattr(args, "commands", None) or "auto"
    cmds = None
    if how != "make":
        try:
            cmds = discover_meta(objdir, sp.files)
            log("compile commands from the meta files of %s" % objdir)
        except bmeta.MetaError as e:
            if how == "meta":
                raise BuildError("--commands meta: %s" % e)
            if not isinstance(e, bmeta.NoMeta):
                log("meta files not used (%s); asking make" % e)
    # Whatever happens, the tree gets its sources and their timestamps
    # back, so the next make(1) there rebuilds nothing because of us.
    try:
        try:
            sp.apply()
            asked = cmds is None
            if asked:
                cmds = discover(objdir, target, env, make_argv(args))
            cmds = {k: v for k, v in cmds.items()
                    if os.path.basename(v.src) not in ALWAYS_REBUILT}
            asm = [c.src for c in cmds.values() if not c.src.endswith(".c")]
            if asm:
                raise BuildError("assembly sources changed, not supported: "
                                 "%s" % ", ".join(asm))
            if not cmds:
                raise BuildError("%s; is %s the build directory of this "
                                 "tree?" % (
                                     "make -n reports nothing to rebuild"
                                     if asked else "no object depends on "
                                     "the patched files", objdir))
            clist = sorted(cmds.values(), key=lambda c: c.obj)
            if not args.skip_compiler_check:
                check_compiler(kimg, clist[0], env)
            log("%d object(s) affected; compiling patched sources" %
                len(clist))
            patched = compile_all(clist, os.path.join(workdir, "patched"),
                                  objdir, env, args.jobs)
        finally:
            sp.revert()
        log("compiling original sources")
        orig = compile_all(clist, os.path.join(workdir, "orig"), objdir,
                           env, args.jobs)
    finally:
        sp.restore_times()

    pairs = [(os.path.basename(c.src), orig[c.obj], patched[c.obj])
             for c in clist]
    # The tree is back to the original: read the sources as they were.
    pmaps = patchmap.parse_files(args.patches, args.strip)
    rsrc = os.path.realpath(srcdir)
    line_ctx = {
        patched[c.obj]: patchmap.context_for(
            pmaps, os.path.relpath(os.path.realpath(c.src), rsrc), c.src)
        for c in clist}
    kmoddir = os.path.join(workdir, "kmod")
    diffs, extractions = analyze(pairs, kimg, kmoddir, line_ctx,
                                 getattr(args, "keep_line_only", False))
    log("results:")
    print_report(diffs, extractions)
    with open(os.path.join(workdir, "report.json"), "w") as fh:
        json.dump(report_json(diffs, extractions, kimg), fh, indent=2)

    errors = [e for d in diffs for e in d.errors] + \
             [e for x in extractions for e in x.errors]
    if errors:
        raise BuildError("%d problem(s) found; see above" % len(errors))
    if not any(x.funcs for x in extractions):
        raise BuildError("no function changes found")

    hooks = {h: getattr(args, h) for h in meta.HOOK_NAMES}
    extra = []
    if args.hooks:
        extra.append(args.hooks)
        shutil.copy(args.hooks, kmoddir)
    objs = [x.out_path for x in extractions]
    native = not args.buildpatch
    write_module_sources(kmoddir, args.name, extractions, kimg, hooks,
                         args.patches, srcdir, objdir, kpath, extra,
                         None if native else args.buildpatch, replace)
    if args.no_module:
        log("module sources left in %s (--no-module)" % kmoddir)
        return kmoddir
    if not native:
        bp = find_buildpatch(args, workdir, env)
        with open(os.path.join(kmoddir, "Makefile"), "w") as fh:
            fh.write(meta.render_makefile(args.name, objs, srcdir, objdir,
                                          kpath, bp, extra))
    log("building module (%s)" % ("kernel format, no buildpatch(8)"
                                  if native else "buildpatch(8)"))
    menv = dict(env, MAKEOBJDIR=kmoddir)
    run(make_argv(args) + ["-m", os.path.join(srcdir, "share", "mk"),
                           "-C", kmoddir], env=menv, capture=True)
    ko = os.path.join(kmoddir, args.name + ".ko")
    if not os.path.exists(ko):
        raise BuildError("module build did not produce %s" % ko)
    check_module(ko, args.name, extractions, kimg)
    os.makedirs(args.output_dir, exist_ok=True)
    dest = os.path.join(args.output_dir, args.name + ".ko")
    shutil.copy(ko, dest)
    log("done: %s" % dest)
    log("load:   kldload %s" % os.path.abspath(dest))
    log("enable: sysctl kern.patch.%s.enable=1" % args.name)
    return dest
