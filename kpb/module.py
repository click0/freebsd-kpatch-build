"""module.py — write live-patch modules in the kernel's format without buildpatch(8) (kpatch-build)

The kernel side reads a patch module through four records, as defined by
the live-patching branch of Federico Angelilli (sys/sys/kpatch.h) and
implemented independently by kernel/ in this repository:

  kpatch_info      struct kpatch_metadata: version, kernel build-id,
                   pointers to the set and relocation arrays (.kpatch.info)
  .kpatch.sets     struct kpatch_set_metadata[]: name, functions, hooks
  .kpatch.funcs    struct kpatch_func_metadata[]: new address, old symbol,
                   object, position among homonyms (sympos), flags
  .kpatch.relocs   struct kpatch_reloc_metadata[]: symbol, object, sympos

A reference from the new code to a static symbol of the kernel is an
undefined symbol whose st_shndx is SHN_FREEBSD_KPATCH and whose st_value
is its index in .kpatch.relocs; the kernel's module linker resolves it
through that record.

buildpatch(8) produces this from the .buildpatch.* records of
buildpatch.h.  Here the C compiler lays the records out directly (the
layout is pinned with _Static_assert), bsd.kmod.mk links the module, and
finalize() marks the relocation symbols.  The result loads on either
kernel side and needs neither buildpatch(8) nor buildpatch.mk.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import struct

from . import __version__, a64, elf
from .meta import SET_NAME_RE

C_NAME_RE = SET_NAME_RE

METADATA_SYMBOL = "kpatch_info"
FORMAT_VERSION = 0
BUILD_ID_MAX = 32
PATCH_USING_SYMPOS = 0x1
# Set flag of kernel/ (LIVEPATCH_SET_REPLACE): a cumulative patch, whose
# enabling disables every other enabled set in the same transition, or
# only the sets the patch names (struct livepatch_md_replace; the list
# ends with an entry without a set).
SET_REPLACE = 0x1
# Another one: the set is switched thread by thread (LIVEPATCH_SET_PERTHREAD
# there).  The kernel then sends each thread to the old or the new code
# through a stub; it writes the stubs, into room the module brings.
SET_PERTHREAD = 0x2
STUBS_SYMBOL = "livepatch_stubs"
STUB_SIZE = 48
# Behind each stub, for a function of an arm64 module: the way to the
# replacement and the way to the stub (LIVEPATCH_VENEER_SIZE).
VENEER_SIZE_ARM64 = 24
# What the linker calls the two ends of a section, before its name.
SET_ENDS = ("__start_", "__stop_")
REPLACES_SYMBOL = "livepatch_replaces"
MAX_REPLACES = 64
# kernel/ only: what a set does to the system beside its functions, with a
# version: a set that replaces it has to know of it (struct
# livepatch_md_state; the list ends with an entry without a set).
STATES_SYMBOL = "livepatch_states"
MAX_STATES = 64
MAX_STATE_VERSION = 0x7fffffff
# kernel/ only: hooks of the set for a module the patch changes, run when
# the set's functions in that module come into effect or go out of it,
# also when the module is loaded or unloaded under the enabled set
# (struct livepatch_md_objhook; the list ends with an entry without a
# set).
OBJHOOKS_SYMBOL = "livepatch_objhooks"
MAX_OBJHOOKS = 64
OBJHOOK_NAMES = ("coming", "going")
# The same before they come into effect: one that can refuse, and one for
# when something else has refused after it (struct livepatch_md_objcheck).
OBJCHECKS_SYMBOL = "livepatch_objchecks"
OBJCHECK_NAMES = ("check", "cancel")
# kernel/ only: static data that a set changes (struct livepatch_md_data;
# the list ends with an entry without a set).
DATA_SYMBOL = "livepatch_data"
DATA_VOP = 0x2                        # a table of vnode operations
DATA_BYPASS = 0x4                     # with a vop_bypass of its own
DATA_KOBJ = 0x8                       # the methods of a class of drivers
MAX_DATA = 1024
MAX_DATUM = 65536
SHN_FREEBSD_KPATCH = 0xFF21           # SHN_LOOS + 1
# kernel/ only: the modules a patch changes, with what identifies their
# build (struct livepatch_md_obj; the list ends with an entry without a
# name).
OBJS_SYMBOL = "livepatch_objs"
MAX_OBJS = 64
# kernel/ only: the records of one patch that it takes
# (build.check_limits()).
MAX_FUNCS = 1024
MAX_RELOCS = 4096
KERNEL = "kernel"

# The layout, that of amd64 and arm64: (size, {field: offset})
LAYOUT = {
    "info": (80, {"version": 0, "build_id_len": 8, "build_id": 16,
                  "sets": 48, "sets_count": 56, "relocs": 64,
                  "relocs_count": 72}),
    "set": (64, {"name": 0, "funcs": 8, "funcs_count": 16, "flags": 24,
                 "pre_patch": 32, "post_patch": 40, "pre_unpatch": 48,
                 "post_unpatch": 56}),
    "func": (32, {"new_addr": 0, "old_sym": 8, "old_obj": 16, "sympos": 24,
                  "flags": 28}),
    "reloc": (24, {"sym": 0, "obj": 8, "sympos": 16, "flags": 20}),
    "obj": (16, {"name": 0, "funcs": 8, "id": 12}),
    "replace": (16, {"set": 0, "old": 8}),
    "state": (24, {"set": 0, "name": 8, "version": 16, "flags": 20}),
    "objhook": (32, {"set": 0, "obj": 8, "coming": 16, "going": 24}),
    "objcheck": (32, {"set": 0, "obj": 8, "check": 16, "cancel": 24}),
    "data": (64, {"set": 0, "sym": 8, "obj": 16, "sympos": 24, "flags": 28,
                  "off": 32, "size": 40, "old_val": 48, "new_val": 56}),
}
RELOCS_LIST = "kpb_relocs.txt"


class ModuleError(Exception):
    pass


def _cstr(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


_STRUCTS = """\
struct kpb_func {			/* struct kpatch_func_metadata */
	void		*new_addr;
	const char	*old_sym;
	const char	*old_obj;
	int		sympos;
	int		flags;
};

struct kpb_set {			/* struct kpatch_set_metadata */
	const char	*name;
	struct kpb_func	*funcs;
	unsigned long	funcs_count;
	int		flags;
	int		(*pre_patch)(void);
	void		(*post_patch)(int);
	int		(*pre_unpatch)(void);
	void		(*post_unpatch)(int);
};

struct kpb_reloc {			/* struct kpatch_reloc_metadata */
	const char	*sym;
	const char	*obj;
	int		sympos;
	int		flags;
};

struct kpb_obj {			/* struct livepatch_md_obj (kernel/) */
	const char	*name;
	unsigned int	funcs;
	unsigned int	id;
};

struct kpb_replace {			/* struct livepatch_md_replace (kernel/) */
	const char	*set;
	const char	*old;
};

struct kpb_state {			/* struct livepatch_md_state (kernel/) */
	const char	*set;
	const char	*name;
	unsigned int	version;
	int		flags;
};

struct linker_file;

struct kpb_objhook {			/* struct livepatch_md_objhook (kernel/) */
	const char	*set;
	const char	*obj;
	void		(*coming)(struct linker_file *);
	void		(*going)(struct linker_file *);
};

struct kpb_objcheck {			/* struct livepatch_md_objcheck (kernel/) */
	const char	*set;
	const char	*obj;
	int		(*check)(struct linker_file *);
	void		(*cancel)(struct linker_file *);
};

struct kpb_data {			/* struct livepatch_md_data (kernel/) */
	const char	*set;
	const char	*sym;
	const char	*obj;
	int		sympos;
	int		flags;
	unsigned long	off;
	unsigned long	size;
	const void	*old_val;
	const void	*new_val;
};

struct kpb_info {			/* struct kpatch_metadata */
	int		version;
	unsigned long	build_id_len;
	unsigned char	build_id[32];
	struct kpb_set	*sets;
	unsigned long	sets_count;
	struct kpb_reloc *relocs;
	unsigned long	relocs_count;
};
"""

_TYPES = {"info": "kpb_info", "set": "kpb_set", "func": "kpb_func",
          "reloc": "kpb_reloc", "obj": "kpb_obj", "replace": "kpb_replace",
          "state": "kpb_state", "objhook": "kpb_objhook",
          "objcheck": "kpb_objcheck", "data": "kpb_data"}


def _asserts():
    out = []
    for key, (size, fields) in sorted(LAYOUT.items()):
        t = "struct " + _TYPES[key]
        out.append("_Static_assert(sizeof(%s) == %d, \"%s layout\");" %
                   (t, size, _TYPES[key]))
        for f, off in sorted(fields.items(), key=lambda kv: kv[1]):
            out.append("_Static_assert(__builtin_offsetof(%s, %s) == %d, "
                       "\"%s.%s\");" % (t, f, off, _TYPES[key], f))
    return out


def reloc_order(extractions):
    """Relocation records in .kpatch.relocs order."""
    return [r for ex in extractions for r in ex.relocs]


def data_order(extractions):
    """The records of static data in the order of the kernel's list.  A
    class that inherits methods from two that change has one record, and
    one whose own table changes, too, only that."""
    records = [r for ex in extractions for r in getattr(ex, "data", ())]
    seen = {(r.obj, r.name, r.sympos) for r in records
            if r.table and not r.heir_of}
    out = []
    for r in records:
        if r.table and r.heir_of:
            if (r.obj, r.name, r.sympos) in seen:
                continue
            seen.add((r.obj, r.name, r.sympos))
        out.append(r)
    return out


def changed_modules(extractions):
    """The file names of the modules that the extractions change."""
    return {ex.target.name for ex in extractions
            if getattr(ex, "target", None) is not None}


def targets_of(extractions):
    """[(file name, functions, id)] of the modules the extractions
    change or refer to, as the kernel side checks them
    (ModuleImage.func_id())."""
    seen = {}
    for ex in extractions:
        for t in [getattr(ex, "target", None)] + \
                list(getattr(ex, "others", ())):
            if t is not None and t.name not in seen:
                seen[t.name] = (t.name,) + tuple(t.func_id())
    return [seen[k] for k in sorted(seen)]


def check_replaces(set_name, replaces):
    """The sets a cumulative patch names to replace, as the kernel side
    takes them."""
    replaces = list(replaces or ())
    if len(replaces) > MAX_REPLACES:
        raise ModuleError("the patch replaces %d sets by name; the kernel "
                          "side takes %d" % (len(replaces), MAX_REPLACES))
    for i, old in enumerate(replaces):
        if not SET_NAME_RE.match(old):
            raise ModuleError("invalid name of a set to replace: %r" % old)
        if old == set_name:
            raise ModuleError("the set %s cannot replace itself" % old)
        if old in replaces[:i]:
            raise ModuleError("the set %s is named twice as one to "
                              "replace" % old)
    return replaces


def check_states(states):
    """The states of a set, [(name, version)], as the kernel side takes
    them."""
    states = [tuple(st) for st in states or ()]
    if len(states) > MAX_STATES:
        raise ModuleError("the patch has %d states; the kernel side takes "
                          "%d" % (len(states), MAX_STATES))
    for i, (name, version) in enumerate(states):
        if not SET_NAME_RE.match(name):
            raise ModuleError("invalid name of a state: %r" % name)
        if not 0 < version <= MAX_STATE_VERSION:
            raise ModuleError("the version of the state %s is not from 1 "
                              "to %d: %d" % (name, MAX_STATE_VERSION,
                                             version))
        if name in [n for n, _v in states[:i]]:
            raise ModuleError("the state %s is named twice" % name)
    return states


def check_obj_hooks(obj_hooks, targets):
    """{module: {"coming": function, "going": function, "check": function,
    "cancel": function}} as the kernel side takes it: a list for
    OBJHOOK_NAMES and one for OBJCHECK_NAMES, of (module, function or None,
    function or None)."""
    names = OBJHOOK_NAMES + OBJCHECK_NAMES
    res = []
    for obj in sorted(obj_hooks or {}):
        fns = obj_hooks[obj]
        if obj not in targets:
            raise ModuleError("hooks for %s, which is not a module the "
                              "patch changes" % obj)
        for h in names:
            if fns.get(h) and not C_NAME_RE.match(fns[h]):
                raise ModuleError("invalid name of a hook function for "
                                  "%s: %r" % (obj, fns[h]))
        if not any(fns.get(h) for h in names):
            raise ModuleError("no hook function for %s" % obj)
        if fns.get("cancel") and not fns.get("check"):
            raise ModuleError("the hook %s for %s is for what a check has "
                              "made, and there is none" % (fns["cancel"],
                                                           obj))
        res.append(obj)
    if len(res) > MAX_OBJHOOKS:
        raise ModuleError("hooks for %d modules; the kernel side takes %d"
                          % (len(res), MAX_OBJHOOKS))
    return [[(obj,) + tuple(obj_hooks[obj].get(h) or None for h in kind)
             for obj in res if any(obj_hooks[obj].get(h) for h in kind)]
            for kind in (OBJHOOK_NAMES, OBJCHECK_NAMES)]


def hook_kinds(obj_hooks):
    """The lists that a patch with such hooks for modules has."""
    given = {h for fns in (obj_hooks or {}).values() for h in fns if fns[h]}
    return [symbol for symbol, kind in ((OBJHOOKS_SYMBOL, OBJHOOK_NAMES),
                                        (OBJCHECKS_SYMBOL, OBJCHECK_NAMES))
            if given & set(kind)]


def stub_room(machine):
    """The bytes a patch for that machine brings for each function it
    switches thread by thread (LIVEPATCH_STUB_ROOM)."""
    return STUB_SIZE + (2 * VENEER_SIZE_ARM64
                        if machine == elf.EM_AARCH64 else 0)


def brings_stubs(extractions, machine, per_thread):
    """Whether a patch gets room for stubs.  One that changes an arm64
    module gets it without --per-thread, too: the veneers are in there,
    and only with one does a single instruction lead out of a function of
    a module.  A later patch can then replace it thread by thread.  For a
    function of the kernel it would only take one more of the kernel's
    veneers."""
    return per_thread or (machine == elf.EM_AARCH64 and
                          any(f.obj != KERNEL for x in extractions
                              for f in x.funcs))


def render_stubs(count):
    """Room for the stubs of count functions: executable bytes behind
    STUBS_SYMBOL, whose size tells the kernel how many there are."""
    size = count * stub_room(elf.EM_X86_64)
    size64 = count * stub_room(elf.EM_AARCH64)
    return ["/* Room for the stubs of a switch thread by thread; the "
            "kernel writes them. */",
            "__asm__(",
            '"\t.pushsection .text.%s,\\"ax\\",@progbits\\n"' %
            STUBS_SYMBOL,
            '"\t.globl\t%s\\n"' % STUBS_SYMBOL,
            '"\t.type\t%s, @object\\n"' % STUBS_SYMBOL,
            '"\t.p2align\t4\\n"',
            '"%s:\\n"' % STUBS_SYMBOL,
            "#ifdef __aarch64__",
            '"\t.fill\t%d, 4, 0xd4200000\\n"' % (size64 // 4),
            "#else",
            '"\t.fill\t%d, 1, 0xcc\\n"' % size,
            "#endif",
            '"\t.size\t%s, . - %s\\n"' % (STUBS_SYMBOL, STUBS_SYMBOL),
            '"\t.popsection\\n");', ""]


def render_no_modules():
    """An empty set of module metadata, for arm64.  The boot loader takes
    a linked file without that set for a damaged one ("input/output
    error") in FreeBSD 14.5, 15.1 and before; an empty one will do.  The
    linker makes the two symbols, as for the sets of sys/module.h."""
    name = "set_modmetadata_set"
    return ["#ifdef __aarch64__",
            "/* No modules in here; the boot loader looks for the set. */",
            "__asm__("] + \
        ['"\t.globl\t%s%s\\n"' % (end, name) for end in SET_ENDS] + \
        ['"\t.pushsection %s,\\"aw\\",@progbits\\n"' % name,
         '"\t.p2align\t3\\n"',
         '"\t.popsection\\n");',
         "#endif", ""]


def render_meta_c(set_name, extractions, build_id, hooks=None, sources=None,
                  replace=False, replaces=(), obj_hooks=None,
                  per_thread=False, stubs=False, states=()):
    """replace: a cumulative patch; replaces: the sets it replaces, by
    name (none: every enabled set); states: [(name, version)] of what it
    does beside its functions; obj_hooks: {module: {"coming":
    function, "going": function, "check": function, "cancel": function}};
    per_thread: the set is switched
    thread by thread; stubs: the patch has room for that (brings_stubs()),
    as one with per_thread always has."""
    if not build_id or len(build_id) > BUILD_ID_MAX:
        raise ModuleError("kernel build-id missing or longer than %d bytes"
                          % BUILD_ID_MAX)
    replaces = check_replaces(set_name, replaces)
    if replaces and not replace:
        raise ModuleError("only a cumulative patch names sets to replace")
    states = check_states(states)
    targets = targets_of(extractions)
    if len(targets) > MAX_OBJS:
        raise ModuleError("the patch is for %d modules; the kernel side "
                          "takes %d" % (len(targets), MAX_OBJS))
    known = {KERNEL} | {t[0] for t in targets}
    data = data_order(extractions)
    for ex in extractions:
        for rec in list(ex.funcs) + list(ex.relocs) + data:
            if rec.obj not in known:
                raise ModuleError("no module image for %r" % rec.obj)
    hooks = hooks or {}
    obj_hooks, obj_checks = check_obj_hooks(obj_hooks,
                                            changed_modules(extractions))
    sec = '__attribute__((__section__("%s"), __used__))'
    out = ["/*",
           " * Live patch '%s': records for the kernel's live-patching" %
           set_name,
           " * subsystem.  Generated by kpatch-build %s; do not edit." %
           __version__]
    for s in sources or ():
        out.append(" * Source patch: %s" % os.path.basename(s))
    out += [" *",
            " * Self-contained on purpose: the layout below is the module",
            " * format (size_t is unsigned long there) and is checked with",
            " * _Static_assert.",
            " */", "", _STRUCTS]
    out += _asserts() + [""]
    for h in ("pre_patch", "post_patch", "pre_unpatch", "post_unpatch"):
        if hooks.get(h):
            proto = "int %s(void);" if h.startswith("pre") else \
                "void %s(int);"
            out.append(proto % hooks[h])
    declared = {}
    for records, protos in (
            (obj_hooks, ("void %s(struct linker_file *);",) * 2),
            (obj_checks, ("int %s(struct linker_file *);",
                          "void %s(struct linker_file *);"))):
        for rec in records:
            for fn, proto in zip(rec[1:], protos):
                if fn and declared.setdefault(fn, proto) != proto:
                    raise ModuleError("the hook %s cannot be both one that "
                                      "refuses and one that does not" % fn)
    out += [declared[fn] % fn for fn in declared]
    funcs = [f for ex in extractions for f in ex.funcs]
    if not funcs and not data:
        raise ModuleError("no functions to patch")
    if funcs:
        for f in funcs:
            out.append("extern char %s[];" % f.new_name)
        out += ["", "static struct kpb_func kpb_funcs[] %s = {" %
                (sec % ".kpatch.funcs")]
        for f in funcs:
            out.append("\t{ %s, %s, %s, %d, %d }," %
                       (f.new_name, _cstr(f.name),
                        _cstr(f.obj), f.sympos,
                        PATCH_USING_SYMPOS))
        out += ["};", ""]
    out.append("static struct kpb_set kpb_sets[] %s = {" %
               (sec % ".kpatch.sets"))
    hook_args = ", ".join(hooks.get(h) or "0" for h in
                          ("pre_patch", "post_patch", "pre_unpatch",
                           "post_unpatch"))
    out += ["\t{ %s, %s, %d, %d, %s }," % (
        _cstr(set_name), "kpb_funcs" if funcs else "0", len(funcs),
        (SET_REPLACE if replace else 0) |
        (SET_PERTHREAD if per_thread else 0), hook_args), "};", ""]
    if per_thread or stubs:
        out += render_stubs(len(funcs))
    relocs = reloc_order(extractions)
    if relocs:
        out.append("static struct kpb_reloc kpb_relocs[] %s = {" %
                   (sec % ".kpatch.relocs"))
        for i, r in enumerate(relocs):
            out.append("\t{ %s, %s, %d, %d },\t/* %d: %s */" %
                       (_cstr(r.real_name), _cstr(r.obj),
                        r.sympos, PATCH_USING_SYMPOS, i, r.local_name))
        out += ["};", ""]
    if targets:
        out.append("struct kpb_obj %s[] %s = {" %
                   (OBJS_SYMBOL, sec % ".kpatch.objs"))
        for name, nfuncs, ident in targets:
            out.append("\t{ %s, %d, 0x%08x }," % (_cstr(name), nfuncs,
                                                  ident))
        out += ["\t{ 0, 0, 0 },", "};", ""]
    if replaces:
        out.append("struct kpb_replace %s[] %s = {" %
                   (REPLACES_SYMBOL, sec % ".kpatch.replaces"))
        for old in replaces:
            out.append("\t{ %s, %s }," % (_cstr(set_name), _cstr(old)))
        out += ["\t{ 0, 0 },", "};", ""]
    if states:
        out.append("struct kpb_state %s[] %s = {" %
                   (STATES_SYMBOL, sec % ".kpatch.states"))
        for state, version in states:
            out.append("\t{ %s, %s, %d, 0 }," % (_cstr(set_name),
                                                 _cstr(state), version))
        out += ["\t{ 0, 0, 0, 0 },", "};", ""]
    if obj_hooks:
        out.append("struct kpb_objhook %s[] %s = {" %
                   (OBJHOOKS_SYMBOL, sec % ".kpatch.objhooks"))
        for obj, coming, going in obj_hooks:
            out.append("\t{ %s, %s, %s, %s }," % (
                _cstr(set_name), _cstr(obj), coming or "0", going or "0"))
        out += ["\t{ 0, 0, 0, 0 },", "};", ""]
    if obj_checks:
        out.append("struct kpb_objcheck %s[] %s = {" %
                   (OBJCHECKS_SYMBOL, sec % ".kpatch.objchecks"))
        for obj, check, cancel in obj_checks:
            out.append("\t{ %s, %s, %s, %s }," % (
                _cstr(set_name), _cstr(obj), check, cancel or "0"))
        out += ["\t{ 0, 0, 0, 0 },", "};", ""]
    if data:
        for name in sorted({n for r in data for n in (r.old_sym,
                                                      r.new_sym)}):
            out.append("extern const char %s[];" % name)
        out += ["", "struct kpb_data %s[] %s = {" %
                (DATA_SYMBOL, sec % ".kpatch.data")]
        for r in data:
            out.append("\t{ %s, %s, %s, %d, %d, %d, %d, %s, %s }," % (
                _cstr(set_name), _cstr(r.name), _cstr(r.obj), r.sympos,
                PATCH_USING_SYMPOS | (DATA_VOP if r.vop else 0) |
                (DATA_BYPASS if r.bypass else 0) |
                (DATA_KOBJ if r.table else 0), r.off,
                r.size, r.old_sym, r.new_sym))
        out += ["\t{ 0, 0, 0, 0, 0, 0, 0, 0, 0 },", "};", ""]
    out += render_no_modules()
    bid = ", ".join("0x%02x" % b for b in build_id)
    out += ["struct kpb_info %s %s = {" % (METADATA_SYMBOL,
                                          sec % ".kpatch.info"),
            "\t%d," % FORMAT_VERSION,
            "\t%d," % len(build_id),
            "\t{ %s }," % bid,
            "\tkpb_sets, 1,",
            ("\tkpb_relocs, %d," % len(relocs)) if relocs else "\t0, 0,",
            "};", ""]
    return "\n".join(out)


def render_relocs_list(extractions):
    return "".join(r.local_name + "\n" for r in reloc_order(extractions))


def render_makefile(set_name, objs, srcdir, finalize_cmd, extra_srcs=(),
                    targets=False, replaces=False, obj_hooks=(),
                    stubs=False, data=False, states=False):
    """targets: the patch changes modules, and the kernel side has to
    find their list by its name too; replaces, stubs, data, states: the
    same for the list of sets it replaces, for the room for stubs, for the
    static data it changes and for its states; obj_hooks: what kinds of hooks for modules it has
    (hook_kinds())."""
    srcs = ["kpb_meta.c"] + [os.path.basename(s) for s in extra_srcs]
    export = [METADATA_SYMBOL] + ([OBJS_SYMBOL] if targets else []) + \
        ([REPLACES_SYMBOL] if replaces else []) + \
        ([STATES_SYMBOL] if states else []) + \
        list(obj_hooks) + \
        ([STUBS_SYMBOL] if stubs else []) + \
        ([DATA_SYMBOL] if data else [])
    return "\n".join([
        "# Generated by kpatch-build %s; do not edit." % __version__,
        "KMOD=\t%s" % set_name,
        "SRCS=\t%s" % " ".join(srcs),
        "OBJS+=\t%s" % " ".join(os.path.basename(o) for o in objs),
        "SYSDIR=\t%s" % os.path.join(srcdir, "sys"),
        "EXPORT_SYMS=\t%s" % " ".join(export),
        "WERROR=",
        "KPB_FINALIZE=\t%s" % finalize_cmd,
        "",
        ".include <bsd.kmod.mk>",
        "",
        "all: .kpb_finalized",
        ".kpb_finalized: ${KMOD}.ko %s" % RELOCS_LIST,
        "\t${KPB_FINALIZE} ${KMOD}.ko %s" % RELOCS_LIST,
        "\t@touch ${.TARGET}",
        "",
        "CLEANFILES+=\t.kpb_finalized",
        "",
    ])


# -- post-link step ---------------------------------------------------------

def finalize(ko_path, names):
    """Mark relocation symbols: st_shndx SHN_FREEBSD_KPATCH, st_value index.

    names: local symbol names in .kpatch.relocs order.  Idempotent.
    Returns the number of symbols marked.
    """
    ko = elf.ElfFile(ko_path)
    if ko.e_type not in (elf.ET_REL, elf.ET_DYN) or ko.symtab is None:
        raise ModuleError("%s: not a kernel module" % ko_path)
    info = [s for s in ko.symbols if s.name == METADATA_SYMBOL]
    if len(info) != 1 or not info[0].defined or \
            info[0].bind != elf.STB_GLOBAL:
        raise ModuleError("%s: no global '%s' symbol" % (ko_path,
                                                          METADATA_SYMBOL))
    want = {}
    for i, n in enumerate(names):
        if n in want:
            raise ModuleError("relocation symbol %s listed twice" % n)
        want[n] = i
    marks = [(ko.symtab.offset, _to_mark(ko_path, ko.symbols, want))]
    if ko.e_type == elf.ET_DYN:
        # A module of arm64 is a linked file: the kernel relocates it by
        # .dynsym, .symtab is for the debugger.
        if ko.dynsym is None and want:
            raise ModuleError("%s: no .dynsym" % ko_path)
        if want:
            marks.append((ko.dynsym.offset,
                          _to_mark(ko_path, ko.dynsymbols, want)))
    del ko
    with open(ko_path, "r+b") as fh:
        for sym_off, found in marks:
            for name, s in found.items():
                pos = sym_off + s.index * 24
                fh.seek(pos + 4)
                fh.write(bytes([(elf.STB_GLOBAL << 4) | elf.STT_NOTYPE]))
                fh.seek(pos + 6)
                fh.write(struct.pack("<HQ", SHN_FREEBSD_KPATCH, want[name]))
    return len(want)


def _to_mark(ko_path, symbols, want):
    """{name: Symbol} of the relocation symbols in a symbol table."""
    found = {}
    for s in symbols:
        if s.name not in want:
            continue
        if s.name in found:
            raise ModuleError("%s: symbol %s is not unique" % (ko_path,
                                                                s.name))
        idx = want[s.name]
        if s.shndx == SHN_FREEBSD_KPATCH and s.value == idx:
            found[s.name] = s
            continue
        if s.shndx != elf.SHN_UNDEF:
            raise ModuleError("%s: %s should be undefined" % (ko_path,
                                                               s.name))
        if s.bind != elf.STB_GLOBAL:
            # Local relocations are applied before the kernel has read
            # the patch records, so the symbol must stay global.
            raise ModuleError("%s: %s is not global" % (ko_path, s.name))
        found[s.name] = s
    missing = sorted(set(want) - set(found))
    if missing:
        raise ModuleError("%s: symbols not found: %s" % (ko_path,
                                                         ", ".join(missing)))
    return found


def read_list(path):
    with open(path) as fh:
        return [ln.strip() for ln in fh if ln.strip()]


# -- reader (tests, 'kpatch-build inspect') -----------------------------------

_I32 = struct.Struct("<i")
_I32X2 = struct.Struct("<ii")
_U32X2 = struct.Struct("<II")
_U64 = struct.Struct("<Q")


class PatchModule:
    """Decodes the records of a finished patch module (.ko)."""

    def __init__(self, path):
        self.path = path
        self.elf = elf.ElfFile(path)
        syms = [s for s in self.elf.symbols if s.name == METADATA_SYMBOL]
        if not syms or not syms[0].defined:
            raise ModuleError("%s: no '%s' symbol" % (path, METADATA_SYMBOL))
        info = syms[0]
        # An arm64 module is a linked file, with addresses where an amd64
        # one has offsets in sections, and the relocations left for the
        # kernel instead of the compiler's.
        self._linked = self.elf.e_type != elf.ET_REL
        self._dynrelas = {}
        if self._linked:
            self._dynrelas = {r.offset: r for r in self.elf.dyn_relas()}
        self._info_sec, base = self._where(info)
        # Where each record lies: (kind of LAYOUT, section, offset).
        self.spans = [("info", self._info_sec, base)]
        f = LAYOUT["info"][1]
        if base + LAYOUT["info"][0] > len(self._info_sec.data):
            raise ModuleError("%s: '%s' does not fit in section %s" % (
                path, METADATA_SYMBOL, self._info_sec.name))
        d = bytes(self._info_sec.data)
        self.version, = _I32.unpack_from(d, base + f["version"])
        blen, = _U64.unpack_from(d, base + f["build_id_len"])
        if blen > BUILD_ID_MAX:
            raise ModuleError("%s: bad build-id length %d" % (path, blen))
        self.build_id = d[base + f["build_id"]:base + f["build_id"] + blen]
        nsets, = _U64.unpack_from(d, base + f["sets_count"])
        nrel, = _U64.unpack_from(d, base + f["relocs_count"])
        self.sets = []
        if nsets:
            ssec, soff = self._ptr(self._info_sec, base + f["sets"])
            for i in range(nsets):
                self.spans.append(("set", ssec, soff + i * LAYOUT["set"][0]))
                self.sets.append(self._set(ssec, soff + i *
                                           LAYOUT["set"][0]))
        self.relocs = []
        if nrel:
            rsec, roff = self._ptr(self._info_sec, base + f["relocs"])
            for i in range(nrel):
                o = roff + i * LAYOUT["reloc"][0]
                fr = LAYOUT["reloc"][1]
                sympos, flags = rsec.unpack(_I32X2, o + fr["sympos"])
                self.spans.append(("reloc", rsec, o))
                self.relocs.append({
                    "sym": self._str(rsec, o + fr["sym"]),
                    "obj": self._str(rsec, o + fr["obj"]),
                    "sympos": sympos, "flags": flags})
        self.marked = {s.name: s.value for s in self.elf.symbols
                       if s.shndx == SHN_FREEBSD_KPATCH}
        self.objs = self._objs()
        self.replaces = self._replaces()
        self.states = self._states()
        self.objhooks = self._objhooks(OBJHOOKS_SYMBOL, "objhook",
                                       OBJHOOK_NAMES)
        self.objchecks = self._objhooks(OBJCHECKS_SYMBOL, "objcheck",
                                        OBJCHECK_NAMES)
        self.data = self._data()
        self.stubs = self._stubs()

    def _stubs(self):
        """{size, exec}: the room for stubs, how many bytes and whether
        its section can be executed; None without it."""
        syms = [s for s in self.elf.symbols
                if s.name == STUBS_SYMBOL and s.defined]
        if not syms:
            return None
        sym = syms[0]
        if sym.shndx >= elf.SHN_LORESERVE:
            raise ModuleError("%s: '%s' is in no section" %
                              (self.path, STUBS_SYMBOL))
        sec, off = self._where(sym)
        if off + sym.size > sec.size:
            raise ModuleError("%s: '%s' does not fit in section %s" %
                              (self.path, STUBS_SYMBOL, sec.name))
        return {"size": sym.size,
                "exec": bool(sec.flags & elf.SHF_EXECINSTR)}

    def _list(self, symbol):
        """(section, offset) of an extension's array, or None."""
        syms = [s for s in self.elf.symbols
                if s.name == symbol and s.defined]
        if not syms:
            return None
        if syms[0].shndx >= elf.SHN_LORESERVE:
            raise ModuleError("%s: '%s' is in no section" %
                              (self.path, symbol))
        return self._where(syms[0])

    def _where(self, sym, addend=0):
        """(section, offset) of a defined symbol."""
        sec = self.elf.sec(sym.shndx)
        off = sym.value + addend - (sec.addr if self._linked else 0)
        if off < 0:
            raise ModuleError("%s: '%s' lies before its section %s" %
                              (self.path, sym.name, sec.name))
        return sec, off

    def _replaces(self):
        """[{set, old}]: the sets that cumulative sets of the patch
        replace, where it names them."""
        at = self._list(REPLACES_SYMBOL)
        if at is None:
            return []
        sec, base = at
        size, f = LAYOUT["replace"]
        res = []
        for i in range(MAX_REPLACES + 1):
            o = base + i * size
            if o + size > len(sec.data):
                raise ModuleError("%s: '%s' has no end" %
                                  (self.path, REPLACES_SYMBOL))
            name = self._str(sec, o + f["set"])
            if name is None:
                return res
            self.spans.append(("replace", sec, o))
            res.append({"set": name, "old": self._str(sec, o + f["old"])})
        raise ModuleError("%s: more than %d sets in '%s'" %
                          (self.path, MAX_REPLACES, REPLACES_SYMBOL))

    def _states(self):
        """[{set, name, version, flags}]: what sets of the patch do beside
        their functions."""
        at = self._list(STATES_SYMBOL)
        if at is None:
            return []
        sec, base = at
        size, f = LAYOUT["state"]
        res = []
        for i in range(MAX_STATES + 1):
            o = base + i * size
            if o + size > len(sec.data):
                raise ModuleError("%s: '%s' has no end" %
                                  (self.path, STATES_SYMBOL))
            name = self._str(sec, o + f["set"])
            if name is None:
                return res
            self.spans.append(("state", sec, o))
            version, flags = sec.unpack(_I32X2, o + f["version"])
            res.append({"set": name, "name": self._str(sec, o + f["name"]),
                        "version": version, "flags": flags})
        raise ModuleError("%s: more than %d entries in '%s'" %
                          (self.path, MAX_STATES, STATES_SYMBOL))

    def _objhooks(self, symbol, kind, names):
        """[{set, obj, coming, going}], or with check and cancel: the hooks
        of sets for modules, by the names of their functions."""
        at = self._list(symbol)
        if at is None:
            return []
        sec, base = at
        size, f = LAYOUT[kind]
        res = []
        for i in range(MAX_OBJHOOKS + 1):
            o = base + i * size
            if o + size > len(sec.data):
                raise ModuleError("%s: '%s' has no end" %
                                  (self.path, symbol))
            name = self._str(sec, o + f["set"])
            if name is None:
                return res
            self.spans.append((kind, sec, o))
            rec = {"set": name, "obj": self._str(sec, o + f["obj"])}
            for h in names:
                s = self._sym(sec, o + f[h])
                rec[h] = None if s is None else s.name
            res.append(rec)
        raise ModuleError("%s: more than %d entries in '%s'" %
                          (self.path, MAX_OBJHOOKS, symbol))

    def _data(self):
        """[{set, sym, obj, sympos, flags, off, size}]: the static data
        that sets of the patch change."""
        at = self._list(DATA_SYMBOL)
        if at is None:
            return []
        sec, base = at
        size, f = LAYOUT["data"]
        res = []
        for i in range(MAX_DATA + 1):
            o = base + i * size
            if o + size > len(sec.data):
                raise ModuleError("%s: '%s' has no end" %
                                  (self.path, DATA_SYMBOL))
            name = self._str(sec, o + f["set"])
            if name is None:
                return res
            self.spans.append(("data", sec, o))
            sympos, flags = sec.unpack(_I32X2, o + f["sympos"])
            off, = sec.unpack(_U64, o + f["off"])
            n, = sec.unpack(_U64, o + f["size"])
            for which in ("old_val", "new_val"):
                vsec, voff = self._ptr(sec, o + f[which])
                if voff + n > vsec.size:
                    raise ModuleError("%s: the values of '%s' record %d do "
                                      "not fit in section %s" % (
                                          self.path, DATA_SYMBOL, i,
                                          vsec.name))
            res.append({"set": name, "sym": self._str(sec, o + f["sym"]),
                        "obj": self._str(sec, o + f["obj"]),
                        "sympos": sympos, "flags": flags, "off": off,
                        "size": n})
        raise ModuleError("%s: more than %d entries in '%s'" %
                          (self.path, MAX_DATA, DATA_SYMBOL))

    def _objs(self):
        """[{name, funcs, id}]: the modules the patch changes."""
        at = self._list(OBJS_SYMBOL)
        if at is None:
            return []
        sec, base = at
        size, f = LAYOUT["obj"]
        objs = []
        for i in range(MAX_OBJS + 1):
            o = base + i * size
            if o + size > len(sec.data):
                raise ModuleError("%s: '%s' has no end" %
                                  (self.path, OBJS_SYMBOL))
            name = self._str(sec, o + f["name"])
            if name is None:
                return objs
            nfuncs, ident = sec.unpack(_U32X2, o + f["funcs"])
            self.spans.append(("obj", sec, o))
            objs.append({"name": name, "funcs": nfuncs, "id": ident})
        raise ModuleError("%s: more than %d modules in '%s'" %
                          (self.path, MAX_OBJS, OBJS_SYMBOL))

    def _rela(self, sec, off):
        if self._linked:
            return self._dynrelas.get(sec.addr + off)
        for r in self.elf.relas_for(sec.index):
            if r.offset == off:
                return r
        return None

    def _ptr(self, sec, off):
        r = self._rela(sec, off)
        if r is None:
            raise ModuleError("%s: no pointer at %s+%#x" % (self.path,
                                                            sec.name, off))
        if not self._linked:
            return self._where(self.elf.symbols[r.sym], r.addend)
        if r.type != a64.R_RELATIVE:
            return self._where(self.elf.dynsymbols[r.sym], r.addend)
        tsec = self.elf.section_at(r.addend)
        if tsec is None:
            raise ModuleError("%s: the pointer at %s+%#x leads nowhere" %
                              (self.path, sec.name, off))
        return tsec, r.addend - tsec.addr

    def _sym(self, sec, off):
        """The symbol a pointer names, or None."""
        r = self._rela(sec, off)
        if r is None:
            return None
        if not self._linked:
            return self.elf.symbols[r.sym]
        if r.type != a64.R_RELATIVE:
            return self.elf.dynsymbols[r.sym]
        for s in self.elf.symbols:
            # '$x' and '$d' only mark code and data.
            if s.value == r.addend and s.name and s.defined and \
                    not s.name.startswith("$") and s.type in (
                        elf.STT_NOTYPE, elf.STT_OBJECT, elf.STT_FUNC):
                return s
        return None

    def _str(self, sec, off):
        r = self._rela(sec, off)
        if r is None:
            return None
        tsec, toff = self._ptr(sec, off)
        s = elf.cstring_at(tsec.data, toff)
        return None if s is None else s.decode("utf-8", "replace")

    def _set(self, sec, off):
        f = LAYOUT["set"][1]
        nfuncs, = sec.unpack(_U64, off + f["funcs_count"])
        flags, = sec.unpack(_I32, off + f["flags"])
        funcs = []
        if nfuncs:
            fsec, foff = self._ptr(sec, off + f["funcs"])
            ff = LAYOUT["func"][1]
            for i in range(nfuncs):
                o = foff + i * LAYOUT["func"][0]
                sympos, fl = fsec.unpack(_I32X2, o + ff["sympos"])
                self.spans.append(("func", fsec, o))
                new = self._sym(fsec, o + ff["new_addr"])
                funcs.append({"old_sym": self._str(fsec, o + ff["old_sym"]),
                              "old_obj": self._str(fsec, o + ff["old_obj"]),
                              "sympos": sympos, "flags": fl,
                              "new_sym": new.name if new else None})
        hooks = {}
        for h in ("pre_patch", "post_patch", "pre_unpatch", "post_unpatch"):
            s = self._sym(sec, off + f[h])
            if s is not None:
                hooks[h] = s.name
        return {"name": self._str(sec, off + f["name"]), "flags": flags,
                "funcs": funcs, "hooks": hooks}


def set_problems(pm):
    """The linker sets that the kernel would not find in a linked module
    (a PatchModule): link_elf_lookup_set() of sys/kern/link_elf.c looks
    for the symbols of their ends, and takes a set without them for none."""
    if pm.elf.e_type != elf.ET_DYN:
        return []       # link_elf_obj.c goes by the names of the sections
    there = {s.name for s in pm.elf.dynsymbols if s.defined}
    return ["the kernel does not find the set '%s': no symbol '%s'" %
            (sec.name, end + sec.name) for sec in pm.elf.sections
            if sec.name.startswith("set_") and sec.size
            for end in SET_ENDS if end + sec.name not in there]


def stub_problems(pm):
    """What the kernel side would refuse about the room for stubs of a
    module (a PatchModule), as a list of messages."""
    nfuncs = sum(len(st["funcs"]) for st in pm.sets)
    per_thread = [st["name"] or "?" for st in pm.sets
                  if st["flags"] & SET_PERTHREAD]
    if pm.stubs is None:
        return ["set %s is switched thread by thread, but the module has "
                "no room for stubs ('%s')" % (name, STUBS_SYMBOL)
                for name in per_thread]
    problems = []
    room = pm.stubs["size"] // stub_room(pm.elf.e_machine)
    if room < nfuncs:
        problems.append("room for %d stub(s) (%d bytes), but %d "
                        "function(s)" % (room,
                                         pm.stubs["size"], nfuncs))
    if not pm.stubs["exec"]:
        problems.append("the room for stubs ('%s') is not in a section "
                        "that can be executed" % STUBS_SYMBOL)
    return problems
