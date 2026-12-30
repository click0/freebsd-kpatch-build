# Design: live patching for FreeBSD with kpatch-build

[Українською](DESIGN.uk.md)

This document describes how the pieces of this repository fit together:
the build tool, the module format and the kernel side in `kernel/`. It
also records why things are done this way and what is still missing.

The idea and the module format come from Federico Angelilli's FreeBSD
GSoC 2026 work (https://reviews.freebsd.org/D59491, branch
`gsoc-livepatch` of https://github.com/fedang/freebsd-src). The kernel
side here is an independent implementation of the same interface, written
from the interface and from the findings in `ANALYSIS.md`; no code of that
branch is used (its files carry no license, finding C6).

`kernel/` is an experimental reference implementation: a kernel side
this project controls, for testing the tool and for trying out the design
changes the review proposes. It is not meant to replace or compete with
the author's subsystem, which stays the primary target of `kpatch-build`.

## 1. Goal

Fix a running FreeBSD kernel without a reboot, for the kind of change a
security advisory or an errata notice makes: a few functions with a bug.
The workflow is the one of Linux `kpatch`:

1. `kpatch-build build fix.patch` compiles the kernel sources twice
   (before and after the patch), finds the functions whose code changed,
   and writes a kernel module that holds the new versions and a
   description of what they replace.
2. `kldload fix.ko` loads it; nothing changes yet.
3. `sysctl kern.patch.<set>.enable=1` redirects the old functions to the
   new ones; `=0` puts them back; `kldunload` removes the module.

Scope: amd64, and since 2026-12-22 arm64 with less of it (4.13);
functions of the kernel and, on amd64, of its modules; a "consistency
model" that never mixes old and new code inside one thread's call chain.

## 2. Pieces

```
fix.patch --kpatch-build--> fix.ko --kldload--> link_elf_obj.c hooks
                                                (arm64: link_elf.c)
                                                       |
                                          sys/kern/kern_livepatch.c
                                          (records, sysctls, transition)
                                                       |
                                     sys/amd64/amd64/livepatch_machdep.c
                                     sys/arm64/arm64/livepatch_machdep.c
                                          (jump, text write, stacks)
```

| Piece | Where | What it does |
|---|---|---|
| build tool | `kpatch-build`, `kpb/` | diff, extraction, module writing (`kpb/module.py`), checks against `kernel.full` |
| module format | `kernel/sys/sys/livepatch.h`, `kpb/module.py` | records the kernel reads; same layout as the upstream branch |
| kernel side | `kernel/` | overlay for a stock source tree, `options LIVEPATCH` |
| published kernels | `kpb/snapshot.py`, `kpb/toolchain.py`, `kpb/index.py` | what later patches need of a build directory, as one archive with the list of sources the build read, and with its compiler when asked for; a list of patch modules by the kernel's build-id, signed by openssl(1) ([PUBLISHING.md](PUBLISHING.md)) |

Functions whose code differs only because the patch moved lines
(`__LINE__` in `vn_lock()` of every kernel, and in lock and assertion
macros of `WITNESS`/`INVARIANTS` kernels) are left out, as Linux
kpatch-build does for its line macros
(`kpb/patchmap.py`, `diff.line_only_change()`): the patch touches no
line of the function (extents from the original source), every differing
instruction loads an imm32 that goes to a call (directly, on the stack,
or through a callee-saved register the compiler hoisted it into; the
call may be one through a pointer), and each old value
is a line of an untouched function that the patch maps to the new value.
Anything else counts as a change, also a value that the patch writes in
the source for another (`#define N 120` that becomes 121 where line 120
becomes 121, too). The map of the lines comes from the file before the
patches and after them, not from the numbers in the patch: `patch(1)`
finds the place of a hunk by its lines, wherever the patch says it is,
and several patches may change one file.
Static data that names its own line is left out the same way: the
structure of a fail point has `"(kern_foo.c:1234)"` in it, and the
patch goes on with the kernel's (`diff.moved_place()`). The structures of
`TUNABLE_INT()` and its like (`sys/kernel.h`) have the line in their
names (`__tunable_int_195`, `__Tunable_init_195_sys_init`): they are
paired by the map of the lines (`diff.pair_lines()`), where the names
alone would say that the linker set of the initializers has changed, or
take one for that of the line before. Only data that no function uses
are paired so: new code that uses data named after a line is told by the
names.

Nor does a number clang gives a name to set it apart from another of
the file: a static of a block (`f.buf.263`), the table of a switch (in
section `.rodata..Lswitch.table.f.269`). The numbers count through the
whole file, so a string that the patch adds renumbers every such name
below it (2026-12-20: a `printf` in `re_probe()` of the driver of
`net/realtek-re-kmod` marked six other functions as changed). A table
is told by its contents, and the statics of one name are paired in
the order of their numbers, the first without one, when both objects
have as many (`diff.pair_numbered()`): the original's name stands for
the patched object's, in the comparison and when the patch looks the
static up in the module or the kernel (`renamed` in the report). Of a
name that the patch gives one more static or one less, nothing can be
told, and new code that uses one of them is refused. So it is, for
writable ones, when a line that the patch adds or removes belongs to a
declaration of a static of that name (`patchmap.Touched`): the
number stays the same when one goes and another comes, or when two
blocks change places, and the new code would then use the counter of
the other block. What the lines of the patch do not show (a static
that a macro declares, a block that `#if` turns on) gets a warning.
The parts clang makes of a static structure (`x.0`, `x.1`) are numbered
by the fields the file uses; they get the warning when a line of the
patch names the structure. Eight files of the 1080 of
`LIVEPATCH-DEBUG` have writable statics that share a name.
A string that code refers to somewhere past its beginning has a symbol
with a number too (`.L.str.8`); such a reference is made relative to the
section on reading, like clang's others (`ObjInfo._unname_literals()`),
and is told by the text.

A function can have two names (`__strong_reference()`, `#pragma weak`,
as `dbuf_add_ref()` of ZFS has). It is patched once, under the global
name; a call by the other goes to the new code when the kernel has both
at one address, and to what the kernel has under that name when the
linker took a function of another file for a weak one
(`ObjInfo._settle_aliases()`, `Extractor.main_name()`). A patch that
makes a function another name of one, or the reverse, is refused.

A sysctl that the patch adds goes into it, structure and entry of the
linker set (`diff.added_sysctls()`, `Extractor.carry_sysctls()`): a
patch is a module, and the kernel registers the sysctls of every module
that it loads, after `kernel/` has filled in the references, and removes
them when it goes. So a fix can bring a switch of its own
(`kern.ipc.tls.rx_enable` in `releng/15.1`), with a value from
loader.conf too, or a fail point. The sysctl is there before the patch
is enabled, and after it has been disabled, when it changes nothing.
What it leads to must not be in a module that the patch is for
(`check_sysctls()`): the patch can be loaded without the module, and the
sysctl would read what is not there. Two loaded patches cannot have the
same sysctl. The kernel keeps the first one, so a cumulative patch that
brings a sysctl of an earlier patch again has to give it another name,
or be loaded when the earlier one is gone (`sysctl.vm`). The same holds
inside one patch, for a file that is part of the kernel and of a module
(`crypto.c`, `crypto.ko`) or of two modules: each copy of the code has a
sysctl and a variable of its own, and only the first is registered, the
kernel's where it has one. `build` says so. That is right for a file the
kernel has, which never loads the module then; for two modules the
sysctl reaches the code of the first. When such a patch is unloaded the
kernel prints `failed(22) to unregister sysctl` of the second, which was
never registered.

A variable that the patch adds with `DPCPU_DEFINE()` or `VNET_DEFINE()`
is of another kind: every CPU has its own, or every network stack, and
the code adds the address of the variable to where the area of the CPU or
of the stack begins. All such variables of a file are in one section, the
kernel's too, so the patch gets a section of that name with the new ones
only (`Extractor.define_variable()`); the others are reached where the
kernel or the module has them. The rest is what the kernel's module
linker does for every module: it finds the set, gives it room in the
areas, copies the first values there for every CPU and every stack, those
made later too, and corrects what refers to it. That happens at
`kldload`, so the variables are there before the patch is enabled, and
they keep their values while it is disabled. On arm64 the linker corrects
pointers and no instructions, so the code takes the address of a new
variable from a pointer next to it, as it does for the kernel's data
(4.13). Three things follow from how the kernel does it:

- the first value cannot hold a pointer: the copies are made before the
  linker relocates it. The tool refuses such a variable;
- the room is what the kernel keeps for all modules together, 2048 bytes
  for each CPU and eight pages for each stack (`pcpu_entry_modspace`,
  `vnet_entry_modspace`). The tool refuses a patch that needs more
  (`build.check_variables()`); when other modules have taken the room,
  `kldload` fails, and the kernel's message names the size ("pcpu module
  space is out of space");
- there is no constructor. `VNET_SYSINIT()` is a linker set that stays
  refused, so a variable that needs more than a first value gets it from
  a hook of the patch, or from the code that uses it first.

`vars.vm` runs both kinds, for a function of the kernel and one of a
module.

The third kind of data is what the kernel has allocated. A patch that
gives a structure a member moves the members behind it, and to a
comparison of code the functions that read them are changed functions
like any other: an offset is a number. The new code would read the
objects that are there by the new layout and write behind their end. So
the tool compares the types too. The compiler writes them into the debug
information of every object (`-g`, which the tool adds when the kernel's
own flags do not ask for it), `kpb/dwarf.py` reads them, and
`kpb/layout.py` compares, for every object of which something goes into
the patch, each structure and union by its name. Another layout is:

- another size;
- a member that is gone, lies elsewhere, or has another size or type. A
  type is what the bytes mean: `int` and `u_int` are the same one, and so
  are `void *` and `struct foo *`, but not `struct foo *` and
  `struct bar *`, nor two functions with other arguments;
- a new member where no member was, in a hole for example: its bytes are
  in the objects that are there, and nobody has set them.

One more member of a union that is no larger for it is none. The patch is
refused with the name of the structure and what is different, once for
all files that use it and without those that only have it inside
(`--layout-ok` for the inner one speaks for them, too: where one of them
is, one of the inner ones is). A structure that the original of a changed
file knows by name only is looked up in the other objects of the build.
`--layout-ok NAME` lets a patch pass whose author knows that no object of
the other layout gets to the code, when enabled and when disabled again:
a structure that lives on the stack of the changed functions, for one. It
is also for a new member in a hole when the new code can do with what
was there: `struct bstp_port` gets a flag from `5b3379087` of
`stable/15`, and the bridge has its memory cleared, so the flag is not
set in any port that is there. The way back is the one that is easy to
forget. `958de92ab` of `releng/15.1` does without the list of pages in the
objects of the device pager, and its code takes any object. The old code
does not: a mapping of `/dev/mem` made with that patch had no list, and
the next page the program read after the patch was disabled panicked the
kernel. For a fix that needs a member in existing objects there are the
shadow variables (4.7), and `--keep-layout` makes them of it.

`--keep-layout NAME` (2026-12-30, for `kernel/` only) builds the patch
against the structure as the kernel knows it, and each new member becomes
a variable that the kernel keeps beside its object. The diff stays as it
is; `kpb/members.py` rewrites the patched sources while they are in the
tree:

- the structure has its old body again, and behind it stands, for each new
  member, a structure of its own with nothing else in it;
- each use of a new member is an error now, and clang says where: "no
  member named 'b_free' in 'struct box'". There `p->b_free` becomes a call
  that gives the member of the object `p`, or, where the value is only
  read, one that makes no record for an object that has none. Then the
  compiler is asked again, for a use inside a use, until it finds none;
- every line keeps its number, and the compiler checks that `p` points to
  this structure and to no other. Whether the structure has its old layout
  then says the debug information, as for every patch.

The option is the user's to give, as `--layout-ok` is: what the refusal
says when it would help is its name. These things are to be known about
such a patch:

- **An object that is there begins with zeros** in its new members, like
  one from memory that was cleared. Where zero is not what the new code
  expects, a callback sets them (`--post-patch`): `build` writes
  `kpb_members.h` with a number for each member, which the file of
  `--hooks` can include. `a70e38ecb` of `stable/15` needs that for the
  devices that are there: their driver has asked them for a key once.
- A copy or a clear of the whole object (`*a = *b`, `bzero(p,
  sizeof(*p))`) does not reach what is kept beside it, and a `realloc(9)`
  that moves an object leaves it behind.
- A member that the patch takes out stays in the structure. Nothing sets
  it in an object made while the patch is enabled, and the old code reads
  it once the patch is disabled; `build` names it.
- The values go when the patch is disabled. A pointer to a new member that
  the kernel has kept by then points to memory that is free.

Refused are a member that a call has to make ready (a lock, a callout, a
task, the head of a `TAILQ`), one of more than 4096 bytes, an object of
the structure on the stack of a file that uses the member, a use that is
not `p->m` or `s.m` (`offsetof()`, an initializer, the name as an argument
of a macro), a member that is declared in another way under the same name,
and a build with a compiler other than clang. Of the 13 fixes that were
refused for a structure, of the 326 that were tried on 15.1, 15.2, 14.5
and `stable/15`, eight are patches with this option (`UPSTREAM.md`).

The same debug information shows three more things. They do harm in some
patches and none in others, so `build` warns of them and goes on:

- constants of an enumeration that have another number with the patch. A
  constant that a patch puts before others moves all that follow, and the
  diff has only the line of the new one. An object that holds the number
  of the old `ST_DEAD` is an `ST_RUN` to the new code. The warning names
  the constants with both numbers. It does not come when the new constant
  is the last one, or when the others are given their numbers. A constant
  that is a macro is in no debug information: when a patch defines one in
  another way, or changes a condition in a file that defines some, `build`
  has the preprocessor say what it stands for in each changed object, with
  the patch and without it, and warns when these are two numbers
  (`kpb/macros.py`). A macro with arguments, and one that stands for more
  than a constant expression, is not looked at;
- a variable that the patch brings and that the kernel links into a list
  of its own: a callout, a task, an event handler, an `ifnet`, or a
  structure or an array that holds one. It is told by the names that
  `queue(3)`, `tree(3)` and `ck_queue.h` give to their links. When the
  patch is disabled, it is in the list still, and a hook has to take it
  out (`pre_unpatch`; section 6). Sysctls, the probes of SDT and fail
  points are taken out by the kernel as the module goes;
- a changed function that the kernel calls once for what comes: the
  handler of a module's events, the functions that a file system, a type
  of netgraph node or a congestion control has for its load and unload,
  and `identify`, `probe` and `attach` of a driver. It is told by the
  member of the structure that holds its address (`moduledata.evhand`,
  the `device_attach` of a table of methods), so what goes through another
  function first is not seen. What is part of the kernel, or was loaded or
  attached before the patch was enabled, has been through the old code, and
  the new code does not see it come. For a module it sees only the unload.
  The fix for `virtio_p9fs.ko` counts the loads in a new static variable to
  undo them once. With the patch enabled first it does what it should.
  Enabled when the module was there, it counts from 0 down, undoes nothing,
  and the module does not work when it is loaded the next time
  (`UPSTREAM.md`, 2026-12-30). A live patch of such a fix has to know which
  code loaded the module, or refuse its unload (`MOD_QUIESCE`).

New data otherwise comes with the code that refers to it. A file can add
a variable for another one to use, or a sysctl, and none of its own
functions differs: the fix for AMD's erratum 1718 puts both into `pmap.c`,
and what uses them is in `machdep.c` and `mp_machdep.c`.
`extract.wanted_data()` looks for such variables among what the objects
of the patch leave undefined, so that the patch defines them.

A fail point (fail(9)) that a patch adds has one more hold on the kernel.
`kern_fail.c` keeps the settings of all fail points in one list, each with
a pointer to its fail point, and goes through it whenever any fail point
is read or set, as `sysctl -a` does. A setting leaves the list when its
fail point has got another one or `off`. Nothing in FreeBSD sees to that
when a module goes, and `fail_point_destroy()` leaves a setting in use
where it is: a module that is unloaded with a fail point set makes the
kernel read memory that is gone. An arm64 kernel panicked there after the
fix of 15.1 that brings `debug.fail_point.crypto` had been unloaded.
`kernel/` takes the settings back when it unloads a patch
(`livepatch_fail_points_gone()`). In a kernel without that function
`build` says that the fail point has to be set to `off` first.

Assembly code is not patched, but a change of a header reaches it: make
rebuilds every `.S` file when `genassym.c` reads the header, and that
is most of them. So both sources are compiled there too
(`build.settle_assembly()`). What `genassym.c` tells the assembler, the
sizes of its symbols, and the code of the `.S` files have to be the same
before and after the patch; if not, the patch changes a layout that
assembly code knows, and is refused by the name of the structure or the
file.

gcc can put a part of a function elsewhere: what it takes for seldom
run becomes `foo.cold` in a section of its own
(`.text.unlikely.foo`), which `foo()` jumps to and which jumps back into
the middle of `foo()`. The two are one function, so the patch takes
both when either differs (`diff.settle_parts()`, `part_of()`; the report
lists the part). Only `foo()` is redirected: nobody calls the part, and
a thread stopped at its first instruction has the frame of the old
function, which the new part would take for its own. When a call or a
jump between two other functions of the object leads into the middle of
one, which such a name does not explain, the patch is refused; a
function that only takes an address in the middle of another does no
harm. `kernel/` looks for the part of a function that it redirects when
the function is bound (`livepatch_cold_part()`: a symbol `foo.cold` or
`foo.cold.7` in the same file, and a jump from the one of the two into the
other, because several files may have a `foo()`), and takes a thread there
for one inside the function. For another kernel side `build` warns that a
switch does not see such a thread. Kernels built with clang have none of
these.

A changed function has two addresses while its patch is loaded: that
of the original, where the jump is, and that of the new code. The
patch's code calls the new code directly, but where it takes the
*address* of a changed function (an immediate, a `lea`, a pointer in
its data) `extract` gives it the original's (`takes_address()`,
`func_at()`): a static one by its position, like any static of the
kernel. The kernel may keep such an address (46 functions of an amd64
kernel store their own: `loadav()` sets its callout again with it) and
use it after the patch has been disabled and unloaded; and it compares
one with those it keeps (`c->c_func == foo`), which are the original's.
Until 2026-12-21 the new code's address was used, and a patch for
`loadav()` ended in a page fault two seconds after its `kldunload`;
`callout.vm` holds the tool to it. Addresses inside a function (the
table of a switch, an SDT site) stay with the new code. A function
new in the patch has no other address, so the report warns when it is
taken.

The compiler names most static data by its section and a distance, so
the tool looks for the object there (`diff.ObjInfo.section_target()`).
A place that no object covers is told by `owner_of()`: the end of an
array, where a loop over it stops, is that array's, and with
`-fdata-sections` a section mostly has one object, whose every place it
is. In read-only data only an end counts so, because constants and
tables without a name lie there, which are copied into the patch. What
is still nobody's in a section with named objects has the patch
refused.

Which objects a patch goes into, and how each is compiled, comes from
the build itself. A kernel built in meta mode (`WITH_META_MODE`) keeps
for every target a `.meta` file with the commands bmake ran and, with
filemon(4), the files they read; without filemon the compiler's
`.depend.*` files name the headers. `kpb/bmeta.py` reads them and
`build` picks the objects that read a file of the patch, before the
tree is touched: the exact commands, no dependence on timestamps. A
target that is not compiled but reads a patched file (a header
generated from an interface file, the linked kernel and its linker
script) makes the patch one the tool cannot build, and it says so.
When the meta files cannot tell (none, written elsewhere, an object
newer than its meta file, no dependency data for a header), `make -n`
on the patched tree is asked, as for a kernel built without meta mode
(`--commands auto|meta|make`).

The modules built with the kernel have build directories of their own
(`modules/` in the kernel's), each with the meta files of its targets
when the kernel was built in meta mode; they are read in the same way,
and all of them or none: a module directory without meta files sends
the whole question to make. Make is asked about the modules like this:
`make -n modules-all` in the kernel build directory prints the
make it would run in `sys/modules`; that one is run with `-n` and names
each directory (`===> cc/cc_dctcp (all)`) before the commands it would
run there. An object found either way belongs to the one `.ko` of its
directory and is patched there (4.8); `--only kernel` leaves the
modules out, `--only foo.ko` everything else.

The tree has to be the one the kernel was built from. The diff of the
two compiles shows which functions the patch changes, not what else is
in them: with a tree that was updated after the build (or has another
fix in it), the new code of those functions would carry the update too,
and no message would say so. So `build` compiles the original source of
each object the patch changes once more, with the flags of its build
and none of the tool's own, and compares every function of it with the
bytes in `kernel.full` (in `foo.ko` for a module), leaving out what the
linker fills in, then the object as a whole with the one the build left
there: its loaded sections, what its relocations name, its symbols
(`check_in_tree()`; not its debug information, and not what
`ctfconvert(1)` does to an object). A difference stops the build. On a
kernel of 1068 C files with 17231 functions the comparison named the
four files whose sources had been changed after the build, and no
other (2026-12-21). A directory from a snapshot has no objects; there
the sources themselves are compared (`kpb/snapshot.py`), and the
functions here. `--skip-build-check` leaves it all out.

`kpatch-build` writes modules for either kernel side: the upstream
branch or `kernel/`. With `--buildpatch` it can still hand the last step
to the branch's `buildpatch(8)`; both produce the same records (checked
by the test suite).

## 3. Module format

A live patch is an ordinary `.ko` with a global symbol `kpatch_info` and
four sections (a fifth for a patch that changes a module, a sixth for a
cumulative patch that names the sets it replaces, a seventh for hooks
for a module, an eighth for static data, a ninth for states; a patch
whose set is switched thread by thread, or that changes a module of
arm64, also brings room for code, 4.9 and 4.13):

| Record | Section | Contents |
|---|---|---|
| `struct livepatch_md` (80 bytes) | `.kpatch.info` | version 0, kernel build-id (up to 32 bytes), sets, relocs |
| `struct livepatch_md_set` (64) | `.kpatch.sets` | name (`kern.patch.<name>`), functions, four optional hooks |
| `struct livepatch_md_func` (32) | `.kpatch.funcs` | new function, old symbol name, object (`kernel`, or the file name of a module), sympos, flags |
| `struct livepatch_md_reloc` (24) | `.kpatch.relocs` | symbol the patch uses by position: name, object, sympos, flags |
| `struct livepatch_md_obj` (16) | `.kpatch.objs` | `kernel/` only, behind the global symbol `livepatch_objs`: a module the patch changes and what identifies its build (4.8) |
| `struct livepatch_md_replace` (16) | `.kpatch.replaces` | `kernel/` only, behind the global symbol `livepatch_replaces`: a cumulative set of the patch and the name of a set it replaces (4.6) |
| `struct livepatch_md_state` (24) | `.kpatch.states` | `kernel/` only, behind the global symbol `livepatch_states`: a set of the patch, and the name and the version of something it does beside its functions (4.6) |
| `struct livepatch_md_objhook` (32) | `.kpatch.objhooks` | `kernel/` only, behind the global symbol `livepatch_objhooks`: a set of the patch, a module it changes, and two optional hooks for that module's coming and going (4.8) |
| `struct livepatch_md_objcheck` (32) | `.kpatch.objchecks` | `kernel/` only, behind the global symbol `livepatch_objchecks`: the same with a hook that can refuse the module's coming, and one that undoes what that has done (4.8) |
| `struct livepatch_md_data` (64) | `.kpatch.data` | `kernel/` only, behind the global symbol `livepatch_data`: a place in static data that a set changes, with the old bytes and the new ones, which are in `.kpatch.values` (4.14) |
| 48 bytes for each function record, filled with `int3` | `.text.livepatch_stubs` | `kernel/` only, behind the global symbol `livepatch_stubs`: executable room in which the kernel writes the stubs of a switch thread by thread (4.9); the records are not changed. On arm64 96 bytes, filled with `brk #0`: the stub and two veneers (4.13) |

A new function usually refers to static functions and variables of the
running kernel, which the module linker cannot find by name (they are
local, and names repeat). Such a reference is an undefined symbol with
`st_shndx == SHN_FREEBSD_KPATCH` (`SHN_LOOS + 1`), `st_value` = index into
the relocs, binding `GLOBAL` (local relocations are applied before the
records can be read). `kpatch-build finalize` marks these symbols after
the module is linked; `kpatch-build inspect` prints and checks the result.

Symbol positions (`sympos`): among the kernel's symbols with that name
and a non-zero value, in symbol table order, the zero-based index. The
tool computes it from `kernel.full`; the kernel counts the same way
(finding C1 is about the upstream tool counting differently). In a
module the symbols with that name that the module defines are counted
(4.8).

Whether a function or a variable is static is what the original object
says, not the patched one: the running kernel has the original. A patch
may make a global function static (then its record names the global one)
or take `static` away, for another file to use it. That file's object
has it as an undefined symbol then, and the tool makes a reloc of it,
with the file it was static in: the module linker would find no symbol
of the name, or take a static one of a third file for it.

A file may be compiled for more than one of the kernel and its modules
(`linux.ko` and `linux64.ko` share most of theirs). A global function
that the patch adds there is made once for each, with the static
references of that module in it, and all of them are linked into one
patch module. So each gets a name of its own (`__kpb_linux64_ko_foo`,
`extract.shared_globals()`): new code of `linux64.ko` calls that one,
code of a module that has none calls the kernel's, and code that could
mean either of two modules' is refused. A hook for a module
(`--obj-coming linux64.ko=foo`) is found under the plain name.

## 4. Kernel side

### 4.1 Linker hooks

`kernel/patches/link_elf_obj.c.diff` adds four calls to the module
linker, and two functions that the live-patching code calls, all under
`#ifdef LIVEPATCH`:

| Hook | When | Does |
|---|---|---|
| `livepatch_link_prepare()` | after the module's local relocations, before its dependencies and external relocations (load and preload paths) | finds `kpatch_info`; checks version, build-id, every pointer and string (must lie in the module; names are printable ASCII without spaces), set names (unique, `[A-Za-z0-9_]`), limits; finds the modules the patch names and checks that those that are loaded are the builds it was made for (4.8); resolves every reloc and old function; checks the old functions |
| `livepatch_link_lookup()` | from `elf_obj_lookup()` for `SHN_FREEBSD_KPATCH` symbols | returns the address resolved in prepare |
| `livepatch_link_finish()` | after all relocations, before constructors and SYSINITs | checks that every new function and hook is the start of a function of the module (a function symbol with that address), builds the `jmp` for each function (range check); for any other module: binds the records of the loaded patches that name it, checks their new functions and hooks again (the relocations are applied again then, 4.8), and redirects what an enabled set patches, before the module's code runs (4.8) |
| `livepatch_link_unload()` | start of `link_elf_unload_file()` | removes the sysctls and frees the state; for any other module: unbinds the records that name it |
| `link_elf_obj_livepatch_relocate()` (called by this code) | when a module comes that a loaded patch names | applies once more the relocations of the patch against `SHN_FREEBSD_KPATCH` symbols, with the text made writable for it |
| `link_elf_obj_livepatch_sum()` (called by this code) | in finish, for every module | goes on with the checksum that tells the module's build over its code and data (4.8) |

On arm64 the modules are shared objects, and `link_elf.c` has the same
hooks (`kernel/patches/link_elf.c.diff`, 4.13).

Errors in prepare and finish fail `kldload` before any module code runs
(finding D2). The checks are there for damaged or mis-built records: with
a module that passes them, this code reads nothing outside the module
and redirects or calls nothing but functions of the module. They are not a defence
against a hostile module, which is kernel code like any other. `link_elf_lookup_symbol1()` also skips `SHN_FREEBSD_KPATCH`
symbols, so a name lookup never returns a reloc index as an address. A
kernel without `options LIVEPATCH` refuses such symbols instead of using
their index as an address.

Nothing else in the linker or the scheduler changes: no fields in
`struct linker_file` or `struct thread`.
(`linker_file_unload()` tells when it leaves a file loaded that the
handlers of `kld_unload_try` had let go: one call,
`livepatch_link_stays()`, in a frame around the function that looks at
what it returns, `kernel/patches/kern_linker.c.diff`. The other writers of kernel text
get a question to ask before they write, 4.10: a few lines in three
DTrace providers. The trap path asks
about a breakpoint only while entries are written with the other CPUs
running, 4.4, and a new thread asks whether the threads are being
marked, 4.9: a few lines each.) The rest
uses existing interfaces: the `kld_load` event (sysctls appear once the
module is fully loaded), the `kld_unload_try` event (veto while a set is
enabled), a SYSINIT for
modules preloaded by the loader, the symbol tables of the kernel and of
loaded modules through the linker methods.

### 4.2 Interface

```
kern.patch.transition_tries   attempts before EBUSY (tunable, default 20)
kern.patch.trampolines        enabled redirections: "old:sympos old -> new (set)"
kern.patch.<set>.enable       0/1 (write needs root, securelevel <= 0)
kern.patch.<set>.syms         functions of the set (name:sympos)
kern.patch.<set>.file         module that holds the set
kern.patch.<set>.data         static data it changes: name+offset:size=state (4.14)
kern.patch.<set>.replace      1: a cumulative set (4.6), read-only
kern.patch.<set>.replaces     the sets it replaces: their names, or "*"
kern.patch.<set>.states       what it does beside its functions: name=version (4.6)
kern.patch.shadow_count       shadow variables in use (4.7)
kern.patch.shadow_chains      chains of their hash table
kern.patch.shadow_followed    ids whose variables are freed with their objects
kern.patch.shadow_freed       variables that were
kern.patch.shadow_within      variables that go with other memory
kern.patch.<set>.per_thread   1: the set is switched thread by thread (4.9)
kern.patch.<set>.transition   1: such a switch of the set is under way
kern.patch.transition         that switch: direction, scans, who is left
kern.patch.transition_period  milliseconds between its scans (default 1000)
kern.patch.transition_wake    write 1: wake the threads that sleep in its way
kern.patch.woken              threads that were woken so
kern.patch.crossed            threads that changed sides on their way to user mode
kern.patch.stops              times that every CPU was stopped (4.9)
kern.patch.stop_stacks        stacks that were read meanwhile
kern.patch.stop_time          microseconds that they were stopped for, in all
kern.patch.ahead_wait         milliseconds between reading ahead and a stop (4.3; tests; default 0)
kern.patch.transition_poke    0: such a start stops the CPUs even when it reads no stack (default 1)
kern.patch.pokes              starts whose entries were written with the CPUs running (4.4)
kern.patch.poke_traps         breakpoints of those writes that a CPU met
kern.patch.poke_wait          milliseconds those breakpoints stand (tests; default 0)
kern.text_claims              entries DTrace is kept out of now (4.10)
kern.text_refusals            times it was
kern.text_left                functions fbt left out so, whose probes wait
kern.patch.probe_sites        sdt sites of new code written for a probe that was on before
kern.patch.probe_follows      writes of such sites that followed one of the module's
```

The names follow the upstream branch, so its tests and habits carry
over; `replace`, `replaces`, `states`, `shadow_count`, the ones of 4.9
and 4.4 and those of 4.10 are additions. A function
can be patched by one enabled set at a time; enabling a second one fails
with `EBUSY` and names the first, unless the second is a cumulative set
(4.6) that takes the place of the first.

Hooks, all optional: `pre_patch()` and `pre_unpatch()` run before a
transition and can refuse it (non-zero); `post_patch(error)` and
`post_unpatch(error)` run after it with its result.

### 4.3 Transition

Enabling or disabling a set is one synchronous step in the thread that
writes the sysctl:

1. Take the `livepatch` sx lock and read ahead: with nothing stopped, scan
   the stacks of the threads that are off the CPUs, one by one, as step 3
   does, and note who is outside the code (below). Then take
   `allproc_lock` (shared) and pin to the current CPU.
2. `smp_rendezvous()`: every CPU records its current thread and the frame
   it is stopped in; all but one then spin with interrupts disabled until
   released.
3. The remaining CPU looks at every thread, and scans the live part of the
   kernel stack of each that was not noted as outside or has run since
   then, from the saved stack pointer (or the recorded frame) to the top,
   word by word, for a thread inside the affected code:
   - enabling: inside an old function;
   - disabling: inside any function of the module (from its first to the
     end of its last function symbol), so that after a later `kldunload`
     no thread can return into freed memory (finding A2).
   A word counts only if it is a **return address** (the bytes before it
   are a `call`, `e8 rel32` or `ff /2`, lying in the same code) or the
   **interrupted program counter** of a trap frame (the next words are a
   kernel `%cs` and a plausible `%rflags`, as every interrupt, exception
   and the rendezvous IPI leave them). In the first bytes of a function,
   which the jump at its entry may have overwritten, the call is looked
   for in the bytes the function had (`livepatch_retaddr()`; 4.9 has
   calls there). So the scan sees return addresses
   and the program counters saved by interrupts and preemption alike, and
   a thread stopped between the first and the fifth byte of a function is
   found too (finding A1); but stale data and function pointers, which an
   idle kernel thread can keep on its stack for good, do not block a
   switch. A return address that a call long over has left is told from
   a live one by the frame pointers, where they can tell (4.12). When
   enabling, a thread interrupted exactly at an old entry
   does not count: it runs the jump when it resumes.
4. If nothing is found, it checks the text (enabling: no `int3` at the
   entry, see 4.5; disabling: the entry still holds our `jmp`), saves the
   original bytes and writes `jmp rel32`, then releases the others. Every
   CPU executes `cpuid` (serializing) before it leaves the rendezvous; no
   `wbinvd` (finding A5).
5. If something is found, everything is released, the thread pauses
   100 ms and tries again from step 1, up to `transition_tries` times. Then
   the write fails with `EBUSY` and the console names the thread:
   `livepatch: <set>: thread 100123 (pid 42, sleep) is in kern_clock_nanosleep`.

**Reading ahead** (`livepatch_ahead()`) keeps the stop short. At any moment
almost every thread sleeps, most of them for long, and the stack of a
thread that does not run does not change. So it is read before the stop,
while the thread's lock keeps it off the CPUs, as in a scan of 4.9. A
thread that is outside the code then gets a mark (`TDF_LIVEPATCH`, which is
free while no set is switched thread by thread), and its `td_generation` is
noted, which `mi_switch()` counts up each time the thread leaves a CPU. In
the stop a thread that is off the CPUs, has the mark and still has that
`td_generation` has not run since, so it is where it was: outside. Both are
needed. A thread that has run has another count, and one that was created
since, even with the number of one that has gone, was created without the
mark. Every other thread is scanned in the stop: the ones on the CPUs,
those that have run or are new, and those that were found in the code,
which may have left it. What decides is the stop alone; reading ahead only
tells it what it need not read again.

Before each further attempt the threads that have run since are read
again. When a thread is found in the code that was there before the last
attempt too and has not run since, this attempt would fail like the last
one, and the CPUs are not stopped for it: a thread asleep in a function
costs one stop, not twenty.

On `LIVEPATCH-MINI` in QEMU (no hardware virtualization, three CPUs) one
stop took, on average of ten:

| Threads | Functions of the patch | Stacks read in the stop, before and now | Time stopped, before and now |
|---|---|---|---|
| 84 | 1 | 82 and 3 | 1.1 ms and 0.5 ms |
| 84 | 49 | 82 and 3 | 3.9 ms and 1.5 ms |
| 1084 | 1 | 1082 and 3 | 8.5 ms and 2.6 ms |
| 1084 | 49 | 1082 and 3 | 35 ms and 1.9 ms |

A patch may be unloaded while another set is switched thread by thread, and
the unload reads the stacks when data have led into the patch (4.14). The
mark belongs to that switch then: nothing is read ahead, and the stop reads
every stack. `ahead.vm` tries all this; `kern.patch.ahead_wait` keeps the
kernel waiting between the reading and the stop there, so that threads go
into the code and out of it, and are created, at that moment.

**Stacks that are out of memory.** FreeBSD 14 may take the kernel stacks
of a process that sleeps out of memory when memory is short
(`vm.swap_enabled`, which is on), or once it has slept for a while
(`vm.swap_idle_enabled`). There is nothing to read then where the stack
was. The walk that reads ahead, and the one of 4.9, bring the stacks of
such a process back (`faultin()`, as ptrace(2) does) and read them before
they let go of the process's lock, which keeps them in memory. When they
are out again by the time of the stop, that does not matter: the thread has
not run. A thread that has to be read in the stop and whose stack is out
makes the attempt fail like a process lock that is held, and the next one
finds it.

No stack is brought back twice for a thread that has not run since. For
one that was found in the code the walk notes where, with its
`td_generation` (`struct livepatch_note`), and goes by the note from then
on. The scans of 4.9 come every second for as long as a thread sleeps in
the way, and FreeBSD 14 takes its stack out again each time. That is more
than a waste: for ten seconds after somebody has called `faultin()` the
swapper brings back no process of its own accord, so with such scans it
would never get to the others, and whoever was out of memory would stay
there until the switch ended (the first run of `swapped.vm` hung that way,
in a `sleep 3`).

Until 2026-12-29 nothing looked for stacks that are out, and a switch at
such a moment ended in a page fault, which is a panic. FreeBSD 15 leaves
the stacks where they are.

Details that keep the scan honest without changing lock semantics
(unlike `scheduler_stopped` in D59491, finding A4):

- A process whose lock is held is not walked in that attempt (its thread
  list may be half updated on a stopped CPU); the attempt is retried.
  When the last attempt fails so and an earlier one found a thread in
  the code, the message names that thread: it is what keeps the switch
  from being made, and a held lock is a moment.
- New (`PRS_NEW`) processes and inactive threads are skipped (a
  process that has exited keeps its last thread, which may still be on
  its way out, so zombies are walked); a thread that is on a CPU is
  always scanned from its recorded frame, whatever its process state.
- That frame is the one of `livepatch_rv_action()`, whose return address
  is the first that is under way. The words between the stack pointer
  and the frame are variables of that function and are not read: one not
  set yet holds what was there before.
- What a try found is kept in the record of the switch
  (`struct livepatch_busy`), never in a variable of the thread that
  tries: the next try reads the stack of that thread, and looks for this
  very address. Until 2026-12-22 `livepatch_rendezvous_tries()` had it
  in a variable, on both architectures. Where the rules of 4.12 could
  not tell the word for one left over (an arm64 kernel with
  `INVARIANTS`), every try after the first found it there: the message
  named the thread that had asked for the switch, and the switch failed
  even when the thread in the way had left meanwhile.
- The requesting thread's own frames, below the frame of the sysctl
  handler, are not matched against the code of a module that is being
  left: they hold pointers to the hooks the transition ran and what
  those left behind. Of the old functions, only the addresses these
  frames return to are looked for there, the words behind the links of
  the chain of frames (so a set still cannot patch what the transition
  itself runs). The other words are variables of the switch and
  registers its functions saved. One held the end of a function that is
  left, which looks like a return address when that function ends in a
  call: `stale.vm` with `unwind=0` named the thread that asked, and
  whether it did was up to the compiler. Where the chain is lost, every
  word counts, as before.
- The requesting thread is looked at first. Functions on the way of the
  request, from `amd64_syscall()` or `do_el0_sync()` to `sysctl_root()`,
  are always on its stack, so a switch of all threads at once can never
  enable a set with one of them, and waiting does not help: there is one
  try, and the message says that a patch built with `--per-thread` gets
  past that (4.9: the thread changes sides when it goes back to user
  mode). `kpatch-build build` refuses such a patch without the option
  (`REQUEST_PATH` in `kpb/kernel.py`). One of the fixes of FreeBSD 15.1
  is of this kind (ptrace(2), with the end of a system call inlined into
  `amd64_syscall()`).

### 4.4 Writing the text (amd64)

Kernel text is read-only. The writing CPU clears `CR0.WP` for the write
and restores it; interrupts are disabled and every other CPU spins, so
nothing can run the bytes half written. When the five bytes fit in one
aligned quadword they are written with one store. The jump needs 5 bytes
and nothing else: no `push %rbp` at the entry, no compiler options
(finding B3 does not apply), any function of at least 5 bytes qualifies.

**Without a stop.** One write is made while the other CPUs run: the
start of a switch thread by thread that reads no stack (4.9). It is
made as Linux makes its writes (`text_poke_bp()`), by
`livepatch_md_poke()`: an `int3` over the first byte of each entry,
then the rest of the jump, then its first byte, and between the steps
a round in which every CPU takes an interrupt and executes a
serializing instruction (`smp_rendezvous()` with no barrier but the
one that gathers the CPUs: a moment of each CPU, not a stop for a
piece of work). A CPU that meets one of those breakpoints meanwhile
goes on where the jump leads (`livepatch_md_bpt()`), as it would
after the write. The trap code asks that before any other handler of
breakpoints, which could itself run a function being written (DTrace's
does), and only while such a write is made: otherwise it costs one
compare of a pointer with 0 (`kernel/patches/exception.S.diff`, and
`trap.c.diff` for a CPU with FRED). A breakpoint is handled with
interrupts disabled, so after the round that follows the removal of
the table no CPU reads it any more, and it can be freed. NMIs and
machine checks are put off meanwhile as in a stop (4.11): the handler
of an NMI that met such a breakpoint would return with `iretq`, which
lets the next NMI in before the first one is over. The thread that
writes is not preempted meanwhile (a critical section), so that they
never wait for another thread. Each step that changes the first byte
is made twice, the second time after its round and with the same
byte. That changes nothing on hardware; it is for QEMU's TCG, which
translates the text into code of its own and may finish, after the
byte was written, a translation of the entry that it began before,
and keep it: in the DEBUG suite (4 CPUs) a CPU met the breakpoint of
an entry once the write was over, when no table was left to find it
in (ddb could stop the other CPUs, which it cannot while their NMIs
are held). The round waits for such a translation to be finished, and
a write to its page makes QEMU throw it away.
`kern.patch.pokes` counts these writes and `kern.patch.poke_traps`
the breakpoints that were met; `kern.patch.poke_wait` (milliseconds,
for tests) leaves the breakpoints in place that long, so that a test
sees them met. The other writes stay in a stop that is made anyway: a
switch with all threads at once has to see every thread outside the
code at one moment (4.3), which only stopped threads can show, and the
other writes of a switch thread by thread are made by the stops that
read the stacks of the threads on the CPUs.

### 4.5 Checks that keep it safe

- Build-id of the module equals the running kernel's.
- Old functions are `STT_FUNC` (finding B9), at least 5 bytes long, not
  `livepatch_*`, not listed twice; new functions lie in the module and
  are within `jmp rel32` range.
- No enable over a probe of DTrace in the bytes the `jmp` replaces (a
  breakpoint of fbt or kinst, the jump of an enabled sdt tracepoint),
  and no probe written there afterwards (4.10); no disable if the entry
  no longer holds our `jmp` (`EIO`).
- `kldunload` is refused while any set of the module is enabled; once
  the unload goes ahead the sets cannot be enabled again. A module in
  the file may still refuse it then, or a handler that runs later: the
  sets can be used again (`livepatch_link_stays()`), unless another
  module of the file is gone already (section 6). The question is asked
  before that of DTrace, which takes the probes of a file away in its
  own handler and does not give them back: sdt drops the sites in the
  file from its lists without turning them off, and turns a probe off
  by its list and its number, so a site left on would call DTrace with
  the number 0. Until 2026-12-24 a refused `kldunload` of an enabled
  patch left its sites so. Where the refusal comes after sdt's handler,
  the sites that are on are turned off in a stop and none is written
  again: the probes in the code of that patch are silent until it is
  loaded again, and the console says so.
- A record never points outside its module; counts are bounded
  (32 sets, 1024 functions per set, 64 modules, 4096 relocs).

### 4.6 Cumulative sets (atomic replace)

A set whose flags have `LIVEPATCH_SET_REPLACE` (`kpatch-build build
--replace`) is a cumulative patch: it holds every change the running
kernel should have, and enabling it disables every other enabled set in
the same stop of the CPUs. There is no moment in which neither or both
are in effect, which enabling one set and disabling another cannot
give. The module format has no set flags upstream (the field is there
and ignored), so the bit is an extension: the upstream kernel side
loads such a module and treats it as a plain set.

The transition is the one of 4.3 with more to check and more to write:

- Ranges: the old functions of the new set (as for an enable) and the
  code of every module that holds a replaced set (as for a disable).
  One thread in either makes the attempt fail and be retried.
- Text: a function that a replaced set redirects must hold that set's
  `jmp`; any other function of the new set must pass the checks of an
  enable; every function of a replaced set must hold its `jmp`.
- Writes: each function of the new set gets the new `jmp` (for one that
  was redirected already, the original bytes are taken over from the
  replaced set, not read from the text); a function that only a
  replaced set patched gets its original bytes back.

Afterwards the replaced sets are disabled (`livepatch: old: replaced by
new` on the console) and their modules can be unloaded. Their
`pre_unpatch`/`post_unpatch` hooks do **not** run: the new set takes
their state over (a shadow variable of the old code is found by the new
code under the same id), and its own hooks see the transition as an
enable. Disabling the cumulative set gives every function it patches
its original code back; the replaced sets stay disabled.

With nothing else enabled, a cumulative set is enabled like any other.
The conflict rule of 4.2 does not apply to it; it applies to a plain
set enabled after it.

**Chosen sets.** By default a cumulative set replaces every other
enabled set: one line of fixes, each patch holding all before it. Fixes
that have nothing to do with each other do not fit that: updating one
would mean rebuilding it together with all the others. A patch can
therefore name the sets it replaces (`build --replace-set NAME`,
repeatable): the global symbol `livepatch_replaces` points to an array
of `struct livepatch_md_replace` (a set of the patch, the name of a set
it replaces), ended by an entry without a set. A cumulative set with
entries replaces the enabled sets they name and no other; the
transition is the same, over fewer sets. The conflict rule of 4.2 then
holds between it and every set it does not replace: a function that
both change stays with the one enabled first. A name that no loaded
set has, or whose set is not enabled, is nothing to replace; the names
are not checked against what is loaded, since the older patch may be
loaded later or never. The list is an extension like the flag: the
upstream side does not look for the symbol. The reader refuses a list
without an end or with more than 64 entries, an entry whose set is not
a cumulative set of the patch, a set that names itself, and a pair
listed twice.

**States** (2026-12-30). The hooks of a set can do more than prepare for
its code: set a variable of the kernel and keep the value to give back,
turn something on, make memory for it. When a cumulative set takes its
place, nothing undoes that, and the new set has to know that it is there
and what it is like. So a set can say what it does beside its functions,
by a name and a version (`build --state NAME=VERSION`, repeatable;
version 1 when none is given): the global symbol `livepatch_states`
points to an array of `struct livepatch_md_state` (a set of the patch,
the name, the version, flags that must be 0), ended by an entry without
a set, with 64 entries at most. Two rules hold when a set is enabled,
before any of its hooks runs:

- A cumulative set must have every state of every enabled set it
  replaces, in the same version or a later one. Else the enable fails
  with `EINVAL`, and the console names the state and the versions. A new
  patch that does the same in another way gets a higher number; then
  an older patch cannot come back over it.
- Two enabled sets never have the same state: when an enabled set that
  is not replaced has it, in whatever version, the enable fails with
  `EBUSY`. The one disabled first would undo what the other still needs.

The first is the rule of `klp_state` in Linux; the second is stricter
than there. The hooks ask what they have found:

```c
int livepatch_state_prev(const char *name);
```

It returns the version in which a replaced set has the state, 0 when
none has it, and -1 when the set has no state of that name or no set is
being enabled. It answers the hooks of one enable from `pre_patch` to
`post_patch`, also when the set is switched thread by thread and
`post_patch` runs later or after the switch was turned back. Until
`post_patch(0)` the older set is in effect and what it has made is its
own: `pre_patch` only prepares, and `post_patch` takes over, or gives
back what was prepared when the switch has failed. There is no pointer
to data in the record, as there is in Linux: the module of the older
set may be unloaded as soon as it is replaced. What has to be kept
belongs in a shadow variable of the object `NULL` (4.7), one for the
whole kernel, which goes with no memory that is freed; a new version
takes the value out of the old variable and frees that. When the last of
these sets is disabled, its `post_unpatch` undoes the state, whichever
set has made it. `kpatch-build hooks-template --state NAME` writes the
hooks to start from, and `tests/realkernel/state-hooks.c` has two
versions of one state. The list is an extension like the others: the
tool refuses `--state` for another kernel side.

### 4.7 Shadow variables

A fix that needs new per-object state cannot add a field to a structure
of a running kernel. `<sys/livepatch.h>` gives patched code a variable
attached to an existing object instead, found by the object's address
and an id the patch picks:

```c
void *livepatch_shadow_get(const void *obj, uintptr_t id);
void *livepatch_shadow_alloc(const void *obj, uintptr_t id, size_t size, int mflags);
void *livepatch_shadow_get_or_alloc(const void *obj, uintptr_t id, size_t size, int mflags);
void  livepatch_shadow_free(const void *obj, uintptr_t id, livepatch_shadow_dtor_t *dtor);
void  livepatch_shadow_free_all(uintptr_t id, livepatch_shadow_dtor_t *dtor);
```

`alloc` returns zeroed memory, or `NULL` when the object already has the
variable (or `M_NOWAIT` fails); `get_or_alloc` returns the one that is
there, so that two threads that get there together end up with the
same variable. The memory is aligned for any type. A hash of the
object's address finds it under a spin mutex, so a lookup works
wherever the patched code runs; memory is allocated and freed outside
the mutex (`alloc` with `M_WAITOK` may sleep, the others do not). The
data itself is the patch's to lock, as a field would be.

The hash table starts with 1024 chains, gets more when the variables
are many (2026-12-15; before, the chains only got longer) and fewer
again when they are few (2026-12-19). With two variables a chain on
average, `alloc` allocates a table with four times the chains, up to
2^20 of them (`kern.patch.shadow_chains`; with `M_NOWAIT` and no
memory the old table goes on). With fewer variables than one in 32
chains, a table with four, sixteen or more times fewer chains: the
smallest that still has no more than 32 chains a variable, and never
fewer than 1024. `free_all` makes it when it is done, and
`livepatch_shadow_free()` and `alloc` make it when they find the
table too big (`free_all` and `livepatch_shadow_free()` without
waiting for memory). Between the two limits the number of variables
changes sixteen times or more before the table changes back. Nobody
holds the mutex while a whole table is moved: every call that takes
it for one object anyway moves eight chains of the old table over
first, and `free_all`, which has to see every chain, walks 4096 of
them at a time and lets go of the mutex in between (the id stays
followed until the walk is over, so an object freed meanwhile takes
its variable along; a table that is begun meanwhile means another
walk), and fills a table it begins itself in pieces of the same size.
The tables are in a malloc type of their own (`livepatch_shtab`), so
that `livepatch_shadow` counts the variables and nothing else. A
table that is done with, outgrown or too big, is freed by the next
call that may sleep (`alloc` with `M_WAITOK`, `free_all`, `follow`,
`unfollow`, the unload of a patch module), when no free can still be
reading it (below); the first table is not allocated and stays.

A variable has to go when its object does: left behind, it is found
again by whatever is allocated at that address next. The patch can
free it where the object is freed (`livepatch_shadow_free()` in a
patched destructor), but that place is often out of its reach: code
the fix has no other reason to touch, or a `free()` in many callers.
So the patch can have an id *followed* instead, and the allocators
tell:

```c
void  livepatch_shadow_follow(uintptr_t id, livepatch_shadow_dtor_t *dtor);
void  livepatch_shadow_unfollow(uintptr_t id);
```

`free(9)`, `zfree(9)`, `uma_zfree(9)`, `uma_zfree_smr(9)` and
`kmem_free(9)` report the address they are given
(`LIVEPATCH_OBJECT_FREED()`, put there by
`kernel/patches/kern_malloc.c.diff`, `uma_core.c.diff` and
`vm_kern.c.diff`), a page that is freed reports its `struct vm_page`
(`LIVEPATCH_PAGE_FREED()`, `vm_page.c.diff`), and a
variable of a followed id at that address is freed, after `dtor`, if
there is one, has seen it. What that costs every free in the kernel:

- with no id followed, one read of a variable that hardly ever
  changes (`livepatch_shadow_followed`);
- with one followed, a read of the head of the address's hash chain,
  without a lock (the pointer to the table, its size, the head), in a
  critical section (an increment and a decrement of a counter of the
  thread); the spin mutex is taken only when some variable hashes
  there: with 334 variables left in 4096 chains, the table `free_all`
  leaves them, about one free in 12 (the host test counts it). An
  item of a malloc(9)
  zone is looked up twice, by `free()` under the address its caller
  knows (a debugging allocator may hand another one on) and by
  `uma_zfree()`; an allocation larger than those zones by `free()`
  and by `kmem_free()`, which gives its pages back, as it does the
  slabs of uma(9) zones whose items went by `uma_zfree()`.

That read is of a table that may be on its way out, and three rules
keep it right for a variable that is there for the whole of the free
(one made for an object while it is freed is the patch's mistake
either way). The table a free reads is the old one until its last
chain is moved. A chain that was moved gets a head that says so, in
one store, never an empty one: the free takes the mutex and is led to
the new table. And a new variable goes into the old table's chain as
long as that chain was not moved. A free that read the pointer to a
table just before its last chain was moved finds only heads that say
"moved" in it, as long as the table is there. So the free reads the
pointer and the head in a critical section, and a table that is done
with is freed only after `cpus_fence_seq_cst()`, an interrupt on every
CPU, which makes such a section seen there, and
`quiesce_all_critical()`, which waits until each CPU has been seen
outside a critical section; lock profiling (`subr_lock.c`) frees its
records the same way. The wait is the cost of the call that frees,
once for the tables that are done with; the free itself pays for no
atomic instruction. The host test stops a free on another CPU between
its two reads, around the calls that fill and free tables, and empties
the heads of a table when it is freed.

What "its object" means here is the address that is freed, and a
`realloc(9)` that moves an object frees its variables. An object that
is not the start of its memory is named with that memory:

```c
int   livepatch_shadow_within(const void *obj, uintptr_t id,
          const void *base, int mflags);
```

A member of a structure goes when the structure does (`base` is the
outer one), and an item of a per-CPU zone, which its users know by an
offset, when the zone frees its base (`zpcpu_offset_to_base()` of the
item: `uma_zfree_pcpu()` hands that to `uma_zfree()`). The variable
stays in the chain of `obj`, where every lookup finds it, and gets a
*link*, a record with no data in the chain of `base`, which is what a
free reads; the two point at each other and leave the table together
(`livepatch_shadow_take()`), so the variable goes with `base`, with
`obj` if that is ever freed itself, or by `livepatch_shadow_free()`,
whichever comes first, and its link with it. A second call moves the
link, one with `obj` as `base` drops it; `kern.patch.shadow_within`
counts the links, and the table's size counts them with the
variables. A walk of a chain that takes a variable steps over its
partner when that is the next record (`livepatch_shadow_after()`). The
fuzz test of the table puts variables inside other objects, moves
them and frees them every way, also on other CPUs in the middle of an
operation; `follow.vm` does it with a member of a structure from
`malloc(9)` and the items of a per-CPU zone.
`kmem_free()` reports before it unmaps the memory, so the memory of
`kmem_malloc(9)` and `kmem_alloc_contig(9)` goes with its variables as
well (`follow.vm`). A page is known by its `struct vm_page`, which
`vm_page_free_prep()` reports: every page goes through it on its way
back to the free pages (`vm_page_free(9)`, the pages of an object,
those of `kmem_free()`); a fictitious page, which is not memory, does
not. Its thread may hold the VM's locks there, the lock of the page's
object, of `kernel_object` for a page of `kmem_malloc(9)`; and
`free(9)` of a record larger than the zones of `malloc(9)` gives its
pages back with the lock of `kernel_object`, which does not recurse,
and whose order with the others this code cannot know. So the
destructor runs where the page is freed, and the record of a variable
that goes with a page waits in a list for a call that may sleep
(`livepatch_shadow_reap()`: every call with `M_WAITOK`, `follow`,
`unfollow`, `free_all`, the unload of a module;
`kern.patch.shadow_late` counts what waits). A patch that makes its
variables with `M_NOWAIT` only leaves those records there until one of
the others. `follow.vm` frees pages of `vm_page_alloc_noobj(9)` and
the pages of `kmem_malloc(9)` with variables larger than those zones,
whose destructors run under the lock of `kernel_object`. Objects that
a subsystem keeps and hands out again without freeing them are not
seen at all. In an SMR zone the variable goes when the item is handed
to `uma_zfree_smr()`; a reader that still sees the item finds no
variable and must not make one.

The destructor runs in the thread that frees, before the memory goes,
so it can read the object; it cannot sleep and may run with that
thread's locks held. Its code is in a patch module, which must not be
unloaded under it: every variable on its way out is counted in the
record of its id, and `unfollow`, a second `follow` (which replaces
the destructor with no gap) and `free_all` wait for that count to
reach zero. A set that is replaced by a cumulative one leaves without
its hooks; when its module is unloaded, the ids whose destructor lies
in that module are followed no longer (a line in the log says so),
and their variables are left to the set that took them over.

Whatever is left the patch frees with `free_all` in its `post_unpatch`
hook when the transition succeeded, where no thread runs the new code
any more; that also ends the following of the id.
`kpatch-build hooks-template --shadow` writes the hooks: `pre_patch`
has the id followed, `post_patch` takes that back when the switch
failed, `post_unpatch` frees; the id is made from the name (CRC-32).
A cumulative set keeps the id of the set it replaces and so takes its
variables over. `kern.patch.shadow_count` and the malloc type
`livepatch_shadow` show what is in use, `kern.patch.shadow_followed`
how many ids are followed and `kern.patch.shadow_freed` how many
variables went with their objects; variables left behind by an
unloaded patch stay allocated, and a later patch that uses the same
id finds them.

#### Members kept beside their objects

The members that `build --keep-layout` takes out of a structure (section
2) are variables of a second kind in the same table (2026-12-30):

```c
struct livepatch_member {
	const char	*name;		/* for messages */
	uintptr_t	id;
	size_t		size;
};
int   livepatch_members_add(const struct livepatch_member *m, size_t n);
void  livepatch_members_remove(const struct livepatch_member *m, size_t n);
void *livepatch_member_ref(const void *obj, uintptr_t id, size_t size);
const void *livepatch_member_peek(const void *obj, uintptr_t id);
```

The code that uses them was written for a member that is simply there, so
two things are different from the variables above:

- **`livepatch_member_ref()` cannot fail**, wherever the code runs: with a
  spin lock held, in an interrupt, not in an NMI. It takes memory without
  waiting, with the reserves of the allocator (`M_NOWAIT |
  M_USE_RESERVE`), or, where `malloc(9)` must not be called, one of the
  64 records that are kept ready for each member. When there is none left
  it gives out memory that nobody keeps, zeroed for each call, counts that
  in `kern.patch.member_lost` and says so once in the log: the value is
  lost, the kernel goes on. The same is given to code that runs when the
  patch is disabled already, because something has kept the address of a
  function that only the patch has.
- **Nobody says what the object is inside of.** The new code has a pointer
  to a structure, which may be the member of another one, the item of an
  array, a part of a page. So a free asks for every member that lies in
  the memory that goes. A member is in the chain of the 1024 bytes its
  object begins in, not of the object's address; a free of a small object
  looks at one chain or two, one of a page at four, each with the read
  without a lock of above. The allocators report the size for it, and a
  page that is freed is looked for by the address the kernel reaches it
  at, too. That costs the frees of the kernel something only while a patch
  with such members is enabled (`kern.patch.members`).

An object on the stack of the running thread has no free that would take
its members away, so it gets the memory that nobody keeps. The tool
refuses the ones it can see (section 2). An object that is freed under SMR
keeps the memory of its members for the readers that are still there: it
becomes one of the 64, not free memory.

`livepatch_members_add()` runs in the patch's `pre_patch` hook, which
`build` writes, before that of the user, and `livepatch_members_remove()`
in `post_unpatch`, or in `post_patch` when the switch failed. A member has
the number that its name gives, and is kept as long as one patch that has
it is enabled: a cumulative patch finds the values of the one it
replaces, and one with another size under the same name is refused. The
module of a replaced patch, whose hooks do not run, gives its members up
when it is unloaded. The last one that goes takes the values with it.

`keep.vm` has a structure in the data of a module, inside another one from
`malloc(9)`, in an array there and from a UMA zone, frees and makes them
again hundreds of times, also while the patch is switched thread by
thread; and `struct loginclass` of the kernel, whose uses are in two
files.

### 4.8 Modules as targets

A function of a loaded module is patched like a function of the kernel;
the record names the module's file (`cc_dctcp.ko`) as its object
instead of `kernel`. This is an extension: the upstream side accepts
only `kernel`. What is different about a module:

- **Symbols.** A module is a relocatable object. The linker keeps its
  symbol table and writes into it where each symbol was loaded, so the
  kernel side finds static functions and data there as it does in the
  kernel. `sympos` counts the symbols with the name that the module
  defines (`st_shndx` names a section); a non-zero value is no test,
  since the first function of a section has the value 0 in the file,
  where the tool counts.
- **Everything of the module is reached by position.** The linker of a
  patch module looks names up in the kernel and in the modules the
  patch depends on, not in any loaded module; and the build of a module
  makes its global symbols local unless they are exported
  (`EXPORT_SYMS`). So the new code refers to the functions and data of
  its own module, static in the source or not, through relocs with the
  module as their object. What the module itself takes from the kernel
  stays an ordinary undefined symbol. Per-vnet and per-CPU variables of
  the module need nothing special: the linker gives their symbols the
  address in the vnet or DPCPU area, which is what the code expects.
- **Symbols of a module that the patched one depends on.**
  `alias_smedia.ko` takes functions and data from `libalias.ko`, and so
  does its new code: these are relocs, too, with the other module as
  their object. An undefined symbol would not do, because the patch
  depends on the kernel only, and must be loadable without the modules.
  The other module is there whenever the patched one is: the kernel
  loads it first and lets it go last. The tool finds it among the
  modules built with the kernel, and those next to a target that was
  built elsewhere (`OtherModules`): it is the one module that defines
  the name as a global symbol and that the target takes a symbol from
  already. When the name is one of those symbols, any module that
  defines it will do. With two answers, or none, the name stays
  undefined and the build warns that the patch will not load.
- **Names that mean the module itself.** The linker of modules gives some
  undefined names a value of its own for each file it links:
  `__this_linker_file` is the file (`THIS_MODULE` of LinuxKPI, the owner
  of what a driver registers), and `__start_set_NAME` and
  `__stop_set_NAME` are the ends of the file's linker set
  (`SET_FOREACH()`). Left undefined in the patch, the first would be the
  patch, which can be unloaded before the module; the ends, weak
  symbols, would make an empty set or that of the kernel, if it has one
  of the name. They are relocs with the module as their object, too. The
  ends are symbols of the module once it is linked, so any `kernel/`
  finds them (`ModuleImage.set_end()`); the file it gives itself
  (`livepatch_sym_file()`), and for a kernel without this function
  `build` refuses the patch. Both change as the module goes and comes
  back. On amd64 the code of a module has 32 bits for an address and
  the linker file is not near it: there `THIS_MODULE` is cut to its
  lower half, in the new code as in the old, and only a pointer in data
  is whole. The sets of the kernel have the same trouble the other way
  round: a patch that brings a sysctl or a per-vnet variable has a set of
  that name itself, and the linker would take its ends in the new code of
  `vnet_alloc()`. So these are relocs to the kernel. (`own.vm`)
- **Which build.** The kernel keeps no build-id of a module. The patch
  lists the modules it changes or refers to: `livepatch_objs`, an array
  of `struct livepatch_md_obj` that ends with an entry without a name.
  Each entry holds the file name, the number of function symbols the
  module defines and a CRC-32 over the names and sizes of these and of
  its variables in symbol table order and then over the module's code and
  data. They are those of the file: for every section that is loaded its
  relocations (place, type, addend and the name of the symbol), then its
  bytes, with those that a relocation fills in as 0. So a rebuild with
  another constant, another call, another layout of a structure or
  another first value of a variable is another build, also where nothing
  has changed its size. The strings that the compiler keeps in sections
  of their own are not in the sum: some of them are the names of source
  files, and the module may be built again in another directory. (A name
  of another length moves the strings behind it, and what refers to them
  is in the sum: build in the same place.) An arm64 module is a linked
  file: there it is all its relocations, then the bytes that each symbol
  of a function or a variable names, where a string without a name is not.
  The kernel side computes the same when the module is linked, once,
  before the jumps of a set or the probes of DTrace are in that code and
  before any of it has run and written to its data
  (`livepatch_obj_id()`; `tests/fuzz/test_fuzz_modid.py` runs it on the
  host next to the tool's `ModuleImage.func_id()`). A kernel with an
  older `kernel/` sums up the code alone, and the tool tells it by the
  name of `livepatch_md_module_sum()`. The kernel takes
  only the two together that fit: a patch is refused next to a loaded
  module of another build (`EFTYPE`: `built for another cc_dctcp.ko`),
  and a module of another build is refused next to a loaded patch
  (`cc_dctcp.ko does not fit the loaded patch fix.ko and is not
  loaded; unload the patch first`). The kernel's build-id is checked
  as always; the list tells apart builds of a module for the same
  kernel.
- **Coming and going.** The module need not be loaded when the patch
  is, and may be unloaded and loaded again while the patch stays (as
  with Linux livepatch). Records that name a module that is not loaded
  are unbound: they have no addresses, their functions are not
  redirected (`kern.patch.<set>.pending` counts them), and the code of
  the patch that refers to the module, which only the module's
  functions lead to, cannot be reached. When the module is linked,
  `livepatch_link_finish()` runs for it before any of its code does
  (constructors, SYSINITs, the module event handler): the records are
  resolved, the relocations of the patch against them are applied
  again by the linker (`link_elf_obj_livepatch_relocate()`: the first
  time they were computed with the address 0; only relocations with an
  addend, the kind amd64 has, can be applied twice, and a module is
  kept out by a patch with others), and the functions of
  every enabled set are redirected at once. What the relocations
  write a second time may also be a pointer of the records: a hook
  that takes its address from a symbol of the module is NULL, no
  hook, when the patch is loaded, and an address in the module once
  the module is there. No tool makes such a record, a damaged file
  can hold one. So the new functions and the hooks are checked again
  after the relocations (`livepatch_pointers_ok()`: each still the
  start of a function of the patch, the new functions the ones the
  patch was loaded with); a patch that fails keeps the module out
  (`hook for cc_dctcp.ko is not a function of the module`, then the
  message above), and the relocations are applied once more without
  the module, which makes the pointer NULL again. Nobody is in them yet, so
  no CPU is stopped and nothing can be busy; the module never runs
  them unpatched. When the module is unloaded, the hook at the start
  of `link_elf_unload_file()`, after its last code has run, unbinds
  the records; the jumps go with the text. Until then a patched
  function of the module runs the patch's code, also during the
  module's own unload handlers. A set can be enabled and disabled
  whether its modules are there or not. Two enabled sets cannot hold
  the same function of an absent module either: unbound records are
  compared by module, name and position. The hooks of a set run when
  the set is enabled or disabled, not when a module comes or goes (a
  hooks file is ordinary module code and has no records of its own, so
  it does not refer to a module that may be absent).
- For what must happen as a module comes and goes, a set can have
  hooks for a module (`build --obj-coming foo.ko=FUNC`, `--obj-going
  foo.ko=FUNC`; `livepatch_objhooks`, an array of `struct
  livepatch_md_objhook`: set, module, two functions, at least one).
  `coming()` runs when the set's functions in the module have come
  into effect: after an enable with the module loaded (after
  `post_patch`, which sees the result of the switch first), and after
  the module's functions are redirected when it is loaded under the
  enabled set, before any of its code. `going()` runs when they go:
  after a disable with the module loaded (before `post_unpatch`, so
  that the set's own hooks are the outer pair), and when the module
  is unloaded under the enabled set, after its last code and before
  its records are unbound. Neither runs for a failed switch, for a
  module that is absent, or for a set that a cumulative set replaces
  (4.6: the new set takes the state over). Neither can refuse: they
  tell of something that has happened.
- What has to be there first is for `check()` (`--obj-check`), as
  Linux's `pre_patch()` of a `klp_object` can keep a module out:
  memory for the module's objects, or a look at what the module
  finds. It runs before the functions come into effect, on an enable
  after `pre_patch` and before anything is switched, on a load before
  the module's functions are redirected, and a value other than 0
  refuses the enable, or the load. `cancel()` (`--obj-cancel`) is
  called for a module whose `check()` has returned 0 when the
  functions do not come into effect after all: the check for another
  module, or of another set of the patch, has refused, a thread was in
  the way (`EBUSY`), a switch thread by thread was turned back; the
  last one asked is told first. After `coming()` it is `going()` that
  runs. The two are a list of their own (`livepatch_objchecks`,
  `struct livepatch_md_objcheck`), of the same form as the other and
  read by the same code; a kernel that does not know it would
  overlook it, so the tool refuses such a patch for a kernel without
  `livepatch_objhooks_check()`.
- All of them are given the module, its `linker_file_t`: one function can
  serve several modules, and find their symbols with
  `linker_file_lookup_symbol()`. They run under the lock of the
  subsystem, as the hooks of a set do. The lists are read with the
  module's records: a set that is not of the patch, a module the patch
  does not list, a record without a function or a pair listed twice
  refuses the patch, and so does a hook that is not the start of a
  function of the patch module.
- A live patch is not a target itself.

The transition is the one of 4.3: the old functions are ranges of text
like any other, and the jump from a module to the patch is as short as
one from the kernel (both lie within 2 GB).

On the tool's side `kernel.ModuleImage` stands for the module as
`KernelImage` does for the kernel. It reads `foo.ko` for the symbols
and the identity (the file that is loaded), `foo.ko.full` for the files
of the static symbols (the module's build strips the file symbols), and
the objects next to the module for the names that were global before
the build made them local: such a symbol is the last local one with its
name, since the build moves it behind the others. `inspect` resolves
the records of a module with `--target foo.ko`, or finds the module in
the build directory of `--kernel`. A patch with a module in it is
refused with `--buildpatch` and for a kernel without `kernel/`.

**A module built outside the kernel build** (a port, a driver of one's
own) is given by the directory of its `Makefile`: `build --module-dir
DIR`. Nothing of it is under the kernel's build directory, and the
kernel's make knows nothing about it, so three things are different:

- The patches are for the module's sources. They apply in that
  directory (`--module-src` says in which, when there are several
  `--module-dir`), and the kernel's sources are left alone: neither
  the kernel's make nor its meta files are asked.
- A fix for the module and the kernel is two diffs, because the
  sources are in two places, and one patch module: `--kernel-patch
  PATCH` names the diff for the kernel's tree (`--kernel-strip` when
  its names are cut differently from `-p`). Each build is then asked
  for itself. The kernel's build answers for the kernel and the
  modules built with it, about the files of its own patches, from its
  meta files or by its make as without `--module-dir`; the module's
  make answers for the module, about the files of both, because a
  module may read a header that the kernel's diff changes (its
  `.depend` files or its meta files say so). One may answer from meta
  files and the other by make: they are two builds, and the rule that
  the kernel and its modules are asked the same way is about one. A
  side that has nothing to rebuild is named (`the patches change no
  object of ...`) and the build goes on with the other. The objects
  of both are linked into one patch module with one set, so the
  kernel's functions and the module's are switched together, and the
  new code of the module may call a function that the kernel's diff
  adds: the symbol is defined in the same module (the warning about
  an external that the kernel does not have is dropped for it).
- The module's own make says where the objects are (`make -V .OBJDIR`
  in the directory) and how they are compiled (`make -n` there after
  the patch is applied), with the arguments the module's build had:
  `SYSDIR=SRCDIR/sys` unless `--module-make-arg` names another, and
  whatever else that option gives (`KERNBUILDDIR=...`). The tool
  cannot see what the build was given, and with other arguments the
  new code would not be the module's code with the patch in it. So it
  compiles each affected object once more as the build did, from the
  unpatched source with the command of this make and no flag of its
  own, and compares the result with the module's object section by
  section, debug information aside: a difference stops the build
  (`... is not what its source gives with the commands of this make`;
  `--skip-build-check` leaves the comparison out). Sources changed
  since the module was built are caught the same way. A source that
  writes the date and time of its build into the object (`__DATE__`,
  `__TIME__`; the driver of `net/realtek-re-kmod` puts them into
  `.comment` by `__FBSDID()`) never compiles to the same bytes again:
  a section that is not loaded and differs only so does not count
  (a note names it), one that is loaded is refused unless the module
  and the patch are built with one `SOURCE_DATE_EPOCH`. Every compile
  of one run gets the same `SOURCE_DATE_EPOCH` unless the environment
  has its own, so the original and the patched object of such a
  source do not differ by the second in which each was made. Meta files of
  such a module are read like those of a module built with the
  kernel, when its directory has them.
- Such a module is usually built without debug information, and then
  there is no `foo.ko.full` to tell the files of the static symbols:
  `objcopy --strip-debug` took the file symbols out of `foo.ko`. The
  linker keeps the local symbols of each object together and in the
  object's order, so the tool fits the objects next to the module to
  the module's local symbols as runs (name, size and type of each
  symbol in a row). A symbol's file is known when every fit agrees on
  it; two objects with the same run of symbols leave theirs unknown,
  and a patch that needs one of those by position is refused
  (`symbol ... is ambiguous`) instead of guessed. A module built with
  `DEBUG_FLAGS` has its `foo.ko.full`, and nothing is fitted.

The identity of the module (the count and CRC of its functions) and
everything on the kernel side are the same: the kernel does not know
how a module was built.

### 4.9 A switch thread by thread

The transition of 4.3 needs one moment at which no thread is in the
code it changes. A function that some thread always sleeps in
(`kern_clock_nanosleep()` on a system with a `sleep 300` somewhere, the
main loop of a kernel thread) never has that moment, and the switch
fails with `EBUSY` however often it is tried (finding A6). A set built
with `build --per-thread` (`LIVEPATCH_SET_PERTHREAD`, bit 1 of the set
flags) is switched differently: every thread moves to the other code at
a moment that is safe for that thread, and the switch is complete when
the last one has moved. This is the consistency model of Linux
livepatch, in the form that fits here:

- **A bit for each thread.** `TDF_LIVEPATCH` (the unused bit
  `TDF_UNUSED12` of `td_flags`) marks a thread that still runs the code
  the switch leaves. It is changed with every CPU stopped in the
  rendezvous (`td_flags` is otherwise changed under spin locks, with
  interrupts off, so no CPU is stopped half-way through an update of
  the word), or under the thread lock, which is the lock the word is
  changed under anyway: of a thread that is off the CPUs, when a scan
  moves it, and of every thread, when a start without a stop marks
  them all. A new thread starts without the bit: it runs the code the
  switch goes to. One that is made while such a start marks the
  threads gets the bit too (`LIVEPATCH_THREAD_NEW()`: in
  `thread_link()`, and for the first thread of a new process where
  `fork()` makes the process one that the marking sees;
  `kernel/patches/kern_thread.c.diff`, `kern_fork.c.diff`).
- **A stub for each function.** While the switch is under way, the
  entry of each function holds a `jmp` to a stub, 48 bytes of the room
  the patch module brings (`livepatch_stubs`, one for each function
  record):

  ```
  mov  %gs:pc_curthread, %r11
  testl $TDF_LIVEPATCH, td_flags(%r11)
  jnz  <the code the switch leaves>     ; or jz to the one it goes to
  <the function's first instructions>   ; when one of the two is the
  jmp  <function + their length>        ; function's own code
  ```

  `%r11` is free at the entry of a function (the ABI gives it to
  nobody), and the flags are dead there. When one of the two is the
  function's own code, its first instructions, which the jump at the
  entry has overwritten, run in the stub; so they must be instructions
  that do the same anywhere, or can be made to (`endbr64`,
  `push`/`pop` of a register, `mov`, `movzx`, `lea`, arithmetic and
  tests between registers or a register and memory, the same with an
  immediate, `sub $imm,%rsp`, `testb $1,4(%rdi)` and the like, on 16
  bits too, `inc`, `dec`, `not`, `neg`, shifts and rotations, `imul`,
  `xchg`, the tests of a bit, `setcc`, `cmovcc` and `cdqe`, and with a
  `lock` prefix where memory is written; a `push` of an immediate,
  `bswap`, `pause`, `rdtsc`, `rdtscp` and the three fences, which have
  no operand to get wrong; a `nop` of any length, the long ones that
  align the head of a loop included; memory addressed by registers, at
  a fixed offset in `%gs`, as the load of `curthread` is, or by
  `%rip`, as a global variable is: the stub is elsewhere, so
  `livepatch_md_stub()` gives such an instruction the displacement
  that reaches the same place from there, and refuses the function
  when 32 bits cannot hold it; a jump, of which the stub gets a copy
  with 32 bits of distance that aims at the same place in the
  function, never at one of the instructions that the stub runs;
  `ret`; and `call rel32`, see below), whole instructions that cover
  the five bytes of the jump within sixteen, also as the stub has them
  (a short jump on a condition is four bytes longer there, one without
  three), with more of the function behind them, and no jump of the
  function may aim into them. A `ret` and a jump without a condition
  have to be the last of them: what stands behind one is reached from
  elsewhere, perhaps by the table of a switch, where no search for
  jumps finds it. On the test kernel (`LIVEPATCH-MINI`, frame
  pointers) 17139 of the 17159 patchable functions start so, 99.9%
  (13116, 76%, before memory operands were taken, 15755, 92%, without
  those relative to `%rip`, 16301, 95%, before the tests of a byte,
  the 16-bit operations and the jumps, 16972, 98.9%, before the long
  nops and the instructions without operands, 17017 before the tests
  of a bit, and 17025, 99.2%, before calls, returns and jumps without
  a condition; 2026-12-28), and 39632 of the 39661 in
  `LIVEPATCH-GENERIC`. In the modules of a GENERIC kernel of 15.1 it is
  93%, 10460 of 11266: the others are routines for SSE and AVX, whose
  registers a stub has no business with. In the kernel the others start
  with what only the kernel's own low code does (moves of control and
  debug registers, `fxsave`, `wbinvd`, `sti`, `pushf`), which is left
  alone on purpose: where the interrupt flag or a control register changes,
  a thread must not be found in a stub in between. (Eight more, with
  `sbb`, `bt`, `bsr`, a rotation, `cdqe` or a locked `or` of a byte,
  were left out for as long as nobody wanted to change one of them;
  then a security fix of 15.1 did, for `rack_update_pcm_ack()` of
  tcp_rack.ko, which starts with a `bt`.) A call within the first five
  bytes (113 functions of `LIVEPATCH-MINI`, nearly all with a frame
  before it) is not made from the stub: that would leave a return
  address into the stub on the stack of a thread that may sleep for as
  long as it likes. The stub pushes the address behind the call in the
  function and jumps to the function that is called, which returns
  there, behind the jump at the entry, as if the function had called
  it. These are ten bytes, as many as the call and the jump back,
  which is not needed then. (A `push` extends the sign of its 32 bits:
  a function outside the top 2 GB, where the kernel and its modules
  are, would be switched with all threads at once.) While the entry
  leads to the stub, no `call` stands before that address in memory
  any more, for a thread that made the call before the switch began no
  less than for one whose stub did. So the scan looks for the call in
  the bytes the function had (4.3), and `livepatch_stale()` (4.12)
  reads there which function it names. A call through a pointer is not
  taken (no function of the test kernels starts with one), nor one
  that the function ends with. `perthread.vm` has threads asleep below
  both kinds of such a call. A function that starts with a loop used
  to be refused too: the compiler puts a `nop` of twelve bytes behind
  the frame so that the head of the loop is aligned, sixteen bytes
  with the frame, which is all a stub has room for and one more than
  was taken. `kpatch-build` checks both rules when it builds the patch
  (`kpb/x86.py`, held to the kernel's own decoder by a test that
  compiles `livepatch_machdep.c` on the host) and refuses
  `--per-thread` for a function that fails them. The kernel checks
  both again: the first on the entry, the second by reading the
  function from those instructions to its end with a decoder of
  instruction lengths of its own (`livepatch_md_insn()`,
  `livepatch_md_entry_jumps()`; the tables are those of `kpb/x86.py`,
  and a test compares the two decoders on every pair of first bytes,
  on random bytes and on compiled code). A function that fails either,
  or whose code cannot be read so (a breakpoint of kinst in the middle
  of it), is switched with all threads at once instead. In the test
  kernels no function has such a jump (0 of 38053 in
  `LIVEPATCH-GENERIC`) and every one can be read: compilers do not
  jump into a prologue, so the check guards against a patch built by
  something else.
- **The start**: nothing may be stopped inside the first instructions
  of a function whose own code is one of the two (it would resume in
  the middle of the jump); the text is checked as in 4.3; every thread
  is marked, the stubs are written, the entries get their jumps to the
  stubs. The stacks are read for the first of these only, and only
  when some entry has more than one instruction under the jump: a
  thread cannot be stopped inside one instruction. Then it takes one
  rendezvous. Without that, nothing is stopped
  (`livepatch_tr_poke()`): the claims on the entries are published
  first (4.10) and every CPU takes an interrupt, after which DTrace
  writes nothing there and the text that is checked stays as it is;
  the threads are marked one by one under their locks, the stubs are
  written (no thread runs them: the switch before ended only when all
  had been seen outside), and the entries are written a breakpoint
  first (4.4). A thread that runs an entry meanwhile goes to its stub,
  as it does afterwards. Then the claims are worked out once more, as
  the end of a stop would (the entries no longer hold the jumps to the
  replacements), and a round lets the old list be freed. This is every start of a disable (each entry
  holds one jump then) and of an enable on a kernel built for it (see
  below); `kern.patch.transition_poke=0` has them stop the CPUs as
  before. The first scan follows at once.
- **A scan** stops the CPUs only for what cannot be done otherwise.
  It first goes through the threads with nothing stopped. A thread
  that is off the CPUs stays off them while its thread lock is held,
  and what it saved when it left its CPU is complete: its stack can be
  read and its bit changed there and then. At any moment that is
  almost every thread. A marked thread whose stack shows none of the
  code the switch leaves (4.3: return addresses and the program
  counters of trap frames; the stubs count as that code too) loses its
  mark. From its next call of a patched function on, it runs the other
  code; a thread cannot run old and new functions of one set mixed,
  because it moves only while it is in none of them. When this pass
  finds a thread in the code, the scan is over: the switch cannot end
  now, and nothing was stopped. Only when it finds none are the CPUs
  stopped, for the threads that were on a CPU when the pass came by
  (the one that scans, the idle threads, whoever was running): a
  handful of stacks, whatever the number of threads. A stop that finds
  the lock of a process held reads no stack (4.3); the thread of the
  switch stops the CPUs again at its next scan, so even a switch with
  nobody in its code can end a moment after the write to `enable` has
  returned (`kern.patch.<set>.transition` reads 1 until then).
- **The end** has two parts. When no thread is marked, the entries get
  their final contents in that rendezvous: the `jmp` to the new
  function, or the original bytes. From then on no thread enters a
  stub, but one may still be inside (it lost its CPU between two
  instructions of the stub), on its way to the code the switch ended
  on. The stubs are free when every thread has been seen outside them:
  the scans go on in the same way, for the stubs alone, and the bit,
  which no stub reads any more, now tells the threads that were seen
  from the rest. The threads on the CPUs are looked at in the
  rendezvous that writes the entries, so the pass that follows usually
  finds all the others, and the switch is complete without another
  stop. Because every switch ends so, the next one can write the stubs
  without looking for threads inside them.

What a switch costs the rest of the system can be read:
`kern.patch.stops` counts the times that every CPU was stopped,
`kern.patch.stop_stacks` the stacks that were read meanwhile and
`kern.patch.stop_time` the microseconds that it took. A switch
that waits for a sleeper stops nothing while it waits
(`perthread.vm` checks that over two seconds of scans).

**A kernel built for it.** `makeoptions
CONF_CFLAGS="-fpatchable-function-entry=5"` makes the compiler start
every C function with one `nop` of five bytes, and the rule for first
instructions takes `nop` in all its forms. On such a kernel
(`tests/realkernel/LIVEPATCH-NOP`) the jump replaces one instruction
at every entry: the start of a switch reads no stack at all, and
every function with such an entry can be switched thread by thread,
whatever it goes on with: 17115 of the 17164 patchable functions of
that kernel, where the same kernel without the option has 13116 (the
49 that are left are routines written in assembly, which the option
does not reach; `kernel-info --functions` counts both). There,
enabling a patch for a function nobody is in read 4 stacks of 83
threads with the CPUs stopped (`nop.vm`). The price is five bytes and
one `nop` for each function, 1% more text on the test kernel, and
eight bytes for each in a table of the entries
(`__patchable_function_entries`), which nothing here reads. The
upstream branch cannot use such a kernel as it is: its rule wants
`push %rbp` as the first byte (finding A1).

So the start of such a switch stops nothing: its entries are written
a breakpoint first while the other CPUs run, as Linux writes its text
(4.4). That costs four rounds of an interrupt to every CPU where the
stop was one, and a hook in the trap path, a compare while no such
write is made; what it saves is the moment in which every CPU waits
for the slowest to arrive, whatever it was doing (an NMI, a long
section with interrupts disabled). The end is written in a stop all
the same: it is the stop that reads the stacks of the threads on the
CPUs, which a switch needs anyway.

If the first scan already ends it, the write to `enable` returns with
the switch complete, exactly as before. If not, it returns 0 all the
same; the console says `livepatch: <set>: enabling thread by thread, 2
thread(s) to go`, and a kernel thread (`livepatch <set>`) scans again
every `kern.patch.transition_period` milliseconds until the switch is
complete (`livepatch: <set>: enabled`), then runs the `post_` hook and
the hooks for modules, and exits. Meanwhile:

```
# sysctl kern.patch.transition
kern.patch.transition: fix: enabling, scan 7, 1 thread(s) to go: 100097 (pid 1436, sleep) in kern_clock_nanosleep
```

- `kern.patch.<set>.enable` reads the state the switch is heading for
  and `kern.patch.<set>.transition` reads 1. Writing the same value
  scans once more at once; writing the other value **turns the switch
  round**: the threads that have moved move back, one by one in the
  same way, and the end is the state before the switch (`turned back,
  not enabled`; the `post_` hook gets `ECANCELED`). That is the way
  out when a thread never leaves.
- One switch at a time: enabling or disabling any other set fails with
  `EBUSY` (`set <name> is being switched; try again later`), the patch
  module and the modules it changes cannot be unloaded, and a module
  the patch changes cannot be loaded (its functions would have to join
  a switch that is half done).
- A cumulative set (4.6) that is switched thread by thread replaces
  the sets it replaces in the same switch: a marked thread runs the
  code of the replaced sets, an unmarked one the new set's, and a
  function the new set no longer has, its original code. The stub of
  such a function is one of the replaced set's patch: if that patch
  was built without `--per-thread`, the replace is done as in 4.6, all
  threads at once.

When a function of the set cannot be done this way on the running
kernel (its first instructions, a stub out of reach of a `jmp`, room
that is not executable), the set is switched as in 4.3, all threads at
once, and the console says why (`not switched thread by thread (...);
all threads at once instead`).

**The edge of the kernel.** A thread that returns to user mode is
outside every function of the kernel, whatever the switch changes. A
scan that cannot move a thread (it is in the way, or on a CPU) asks it
to look for itself there: an AST (`TDA_LIVEPATCH`, one of the numbers
`<sys/proc.h>` keeps for code outside the base system), in whose
handler the thread reads its own stack, which holds only the frames
that brought it there, and changes sides (`kern.patch.crossed`). So a
thread that leaves the function and comes straight back, as one in a
loop of short system calls does, is not missed by scans that come
once a second; when as many threads have crossed as the last scan
found in the way, the next scan is made at once (never more than a
hundred a second). Threads of the kernel do not get there.

**Sleepers.** A thread that sleeps in a function of the set for good
keeps the switch open. `sysctl kern.patch.transition_wake=1` has the
next scan wake the threads it finds in the way, when their sleep is
one a signal may end (`PCATCH`) and they are not threads of the
kernel: the sleep ends as for a signal whose handler does nothing
(`sleepq_abort()` with `ERESTART`), the thread comes to the edge of
the kernel, changes sides, and its system call starts again, in the
code the switch leads to. This is what the fake signal of Linux does,
and it has the same price: a program sees it where a system call does
not start again by itself (`nanosleep(2)`, `select(2)`, `poll(2)`
return `EINTR`), which is why it happens on request only and for the
threads in the way only (`kern.patch.woken`). A sleep that no signal
ends, a thread of the kernel, and a call that goes back to sleep in
the same function without leaving the kernel (`sigsuspend(2)` waits
for a real signal) stay; for those the way out is still to turn the
switch round.

The model protects a thread from seeing
two versions of the set's functions in one call chain, not data: a
patch that changes what a shared structure means must still be
written so that old and new code can run side by side, here for as
long as the switch takes.

### 4.10 Other writers of kernel text

A live patch is not the only code that changes the kernel's text while
it runs. DTrace's fbt puts a breakpoint over the first byte of
`push %rbp` at the entry of a function and over its `ret`; kinst puts
one over any instruction; sdt writes a jump over the five bytes of a
tracepoint when a probe is enabled, and nops when it is disabled (one of
five bytes since the end of 2026, five of one byte before). Each
remembers the bytes it replaced and puts them back later, and each
takes for granted that nobody wrote there in between. Two writers at
one place break that (finding A3): a breakpoint over the first byte of
our jump, after which the provider does the work of the instruction it
saved and goes on in the middle of the displacement; a saved byte
written back over the jump; our saved bytes written back over a probe
that its owner believes gone.

Both orders are closed.

- **A probe first.** With the CPUs stopped and before it writes, the
  kernel side looks at the bytes a jump would replace: a breakpoint
  where an instruction starts refuses the function (the instructions
  are told apart with the rule of 4.9; from the first one that rule
  does not know, a breakpoint byte anywhere refuses it), and so does an
  sdt tracepoint in those bytes that is a jump at that moment (the
  tracepoints of a function are noted when its record is bound, from
  the linker set sdt itself reads). Nothing is saved that is not the
  function's own code. A patch that is loaded while a probe sits on the
  first byte of one of its functions does not load.

  A probe of kinst further inside hides something else: on a `call` its
  breakpoint stands over the byte that tells a return address on a
  stack (4.3), and kinst makes the call itself, with the return address
  the instruction would leave. Until 2026-12-22 a thread asleep below
  such a call was not seen, and the function was switched under it.
  A breakpoint byte in place of the first byte of a call counts as one
  now, unless the four bytes behind it are breakpoints as well, which
  is the filling between functions (`livepatch_md_retaddr()`;
  `dtrace.vm`).

  And kinst runs most other instructions elsewhere: a copy in memory of
  its own, a trampoline, with the way back behind it. A thread that is
  interrupted there, or asleep in a page fault that the copy caused, has
  a program counter in the trampoline and nothing on its stack that
  names the function. So kinst says which memory holds its trampolines
  (`text_copies_add()`, `text_copies_gone()`; `kern.text_copies` counts
  the pages), and the scan asks about the program counter of a saved
  context that is in no known code (`livepatch_hit_copy()`). On amd64
  the way back is `jmp *0(%rip)` and the address behind the original
  instruction: it is looked for within the length of an instruction
  from the program counter on, and when it leads into the code that is
  left, the thread is inside (`livepatch_md_copy()`). What a trampoline
  holds changes with every probe that fires in its thread, but a
  context that goes on runs what is there now, so what is there now
  answers for it; a context left over on a stack may find the address
  of a later copy, which is the usual doubt and counts as a thread
  inside. On arm64 a breakpoint stands behind the copy and only kinst
  knows the way back, so a saved context in a trampoline counts as one
  in any function that is asked about. It is a rare one there: kinst has
  the copy run with interrupts masked, which leaves a page fault, and
  a kernel with `INVARIANTS` panics in that by itself
  (`data_abort()`). kinst gives a page of trampolines back only after
  every CPU has taken an interrupt, and the scan reads it with
  interrupts disabled. Until 2026-12-23 such a thread was not seen.
- **The patch first.** `sys/kern/subr_textown.c` (in every kernel, with
  or without `options LIVEPATCH`) keeps a list of claims: ranges of text that their owner has
  changed and will restore itself. `text_claimed(addr, len)` asks. The
  three providers ask before each write, with interrupts disabled as
  they already are there, and leave a claimed place alone, for setting
  a probe and for removing it alike. fbt and kinst also make no probes
  for a function whose entry is claimed at that moment: its first bytes
  are not instructions of its own, and the walk over them would end
  anywhere.

  kinst makes its probes when a consumer asks for them, so it has them
  again once the patch is gone. fbt makes its probes once, when a file
  is loaded (or fbt is), and never asks again: the functions it leaves
  out are noted in `subr_textown.c` (`text_claimed_func()`;
  `kern.text_left`), and fbt gets the blanket provider operation that
  DTrace calls whenever it wants probes (`dtps_provide`, which fbt
  leaves empty): `text_provide_left()` gives it the noted functions
  whose entries are no longer claimed, and it makes their probes then,
  with the name it would have given them at the load. A note is
  forgotten when its function is given, when the file is walked again
  and the function is not claimed, when fbt is unloaded
  (`text_provide_forget()`), and when its file is unloaded: at
  `kld_unload_try`, before DTrace takes the probes of the file away,
  so that no probe is made for a file that is going. One sx lock
  keeps the notes, and keeps fbt's walk of a file
  (`text_provide_file()`, in place of `linker_file_function_listall()`)
  apart from the walk of the notes, which comes from another thread: it
  is taken after DTrace's provider lock and the linker's, never before
  them. The handler of `kernel/` runs before that one, so an unload
  that it refuses costs nothing; one that is refused later leaves its
  file without notes: those functions have probes again only when fbt
  is loaded again.

  They ask with `text_claimed_write()`, which says what they would have
  written. The last such write for a place is noted (64 places of at
  most 8 bytes, under a spin mutex; `kern.text_deferred`,
  `kern.text_deferred_lost` for one that found no room), and made by
  the owner of the claim at the end of the stop after which the place
  is no longer claimed: the entry is the function's own code again, and
  a probe that was enabled meanwhile belongs in it. One that was
  enabled and disabled again left its own bytes as the last write,
  which are there already. Then the order is the first one: with the
  probe in the entry, the set is not enabled again until the probe is
  off. What is noted for the text of a module is forgotten when the
  module is unloaded.

The claims are every entry that holds a jump of ours: of a function
record whose set is enabled, and of a switch thread by thread while its
entries lead to stubs. They are worked out from the text itself, at the
end of every stop of the CPUs, whatever the stop was for and however it
went, and replaced as a whole. That is what makes the question safe to
ask without a lock: the list changes only while every CPU is stopped,
which cannot happen while the asker has interrupts disabled, so the
answer holds until its write is done. The old list is freed after the
stop. One start adds claims with nothing stopped (4.9): its list is
published by one store, ends with an empty claim instead of a count,
and only adds to the one before, and its owner waits until every CPU
has taken an interrupt before it reads the text; from then on no CPU
is still on its way to write there, and the old list can be freed.
Such a start makes the writes that were left out, and those of probe
sites in new code, at the next stop. A module that comes with an enabled patch for it has its entries
written in such a stop for that reason (4.8; the stop reads no stack,
nobody runs the module yet), and one that goes is followed by one, so
that no claim is left on addresses that another module may get.

What a user of DTrace sees: a probe in the first bytes of a patched
function can be enabled and does not fire (`kern.text_refusals` counts
the writes that were left out, `kern.text_claims` the entries claimed).
That is what the probe would do anyway: the code there no longer runs.
Probes further into the old function are written as before and are not
reached either. When the patch is disabled, the probe is in the entry
and fires. fbt loaded while a function was patched has no probes for it
until the patch is gone and DTrace asks for probes (`dtrace -l` does).
The replacement in the patch module has fbt
and kinst probes of its own, under the module's name.

**The sdt probes of the new code.** A probe site of `sys/sdt.h` is a
nop in its function and a record of the linker set
`sdt_tracepoint_set`: the probe, the nop, and the code that calls the
probe. sdt reads that set of every file that is loaded, and from then
on writes each site as its probe is enabled and disabled. The tool
copies the records of the functions a patch replaces or adds into the
patch object, bound to the new code (`extract.carry_sites()`), so the
patch module has the set like any module with probes, on any kernel
side. It carries a record whose probe is a global symbol of the
kernel, which the linker binds by name at the load.

sdt does not write the sites of a file that is loaded while their probe
is enabled already. `kernel/` does it for the patch: at the end of
every stop, a site in the code of a patch that still holds the nop it
was compiled with (one instruction, so a thread in the new code is
before it or after it) is made the jump sdt would have written when a
site of the same probe in the kernel is a jump (`livepatch_sites()`,
`kern.patch.probe_sites`), or when the last write noted for such a
site in a claimed entry is one. sdt puts nops back itself when the
probe is disabled: the record is in its list by then. A probe of the
kernel with no site in the kernel that could tell (all of them in
modules) is written by sdt the next time it is enabled. The upstream
sides have nothing of this: there the carried sites are written when
their probe is enabled after the patch module was loaded, and stay
silent for one that was on before, until it is enabled again
(`sdt-upstream.vm`, on both upstream codes).

**The probes of a module.** A module that a patch changes may define
the probe itself (`kpbmod:::odd` of the test module; `sdt:::set-error`
of zfs has sites all over it). sdt keeps the sites of a probe in a list
whose head is in the probe, and refuses to unload a module as long as
such a list has a site of another file. A site of the patch must
therefore not be in it: the patch stays when the module goes, and a
record that sdt had read would keep the module loaded for as long as
the patch is, or point into it afterwards. The tool puts these records
into a linker set of its own, `livepatch_sites`, which sdt does not
read; each names its probe by position (`PATCH_RELOC`), as everything
of a module is named.

The kernel side looks after them. When the module has been linked, each
of these sites is given one of the same probe in the module's own code
(`livepatch_modsites()`), and it does from then on what that one does:
sdt asks `text_claimed_write()` before it writes, and the first thing
that does is to tell the live-patching code the place and the bytes
(`text_write_seen`). For a site that others follow
`livepatch_write_seen()` writes those as well, the jump to their own
code or the nop. It may: sdt writes from a rendezvous with all other
CPUs waiting in it, so nobody is inside the site, and the lists it goes
through are changed only with interrupts disabled. A write made in any
other way is not followed: on arm64 kinst, when a probe is disabled,
puts back an instruction that can be a branch or a nop as long as sdt's,
with the other CPUs running. `livepatch_write_seen()` runs before the
question whether the place is claimed, so a probe whose only site is in
the bytes of the patch's own jump works in the new code while sdt is
kept from writing the old one. Off, the site becomes the single nop of
the compiler again, not the five of sdt. A probe that was on before the
patch came is seen at the end of the stop, like one of the kernel. When
the module goes the sites forget it, and when it comes again they follow
its new probe. `kern.patch.probe_follows` counts the writes.

Two kinds of sites stay out, and the build says so: those of a probe
that the module defines and has no site of (nothing there would show
that it is on), and those of a probe that yet another module defines.

On a kernel with a nop at every entry (4.9) the jump replaces that nop
and nothing else. fbt's entry probe and a tracepoint at the start of a
function come after it: they and a patch do not meet at all.

`kernel/apply.sh` puts the question into the providers. fbt and kinst
are under the CDDL, so no diff of them is kept here: it inserts its own
lines next to lines it finds (the store, the place where the
function's range is known, and where kinst gets and gives back the
memory of its trampolines), and stops if a file is not as expected.
FreeBSD 14 has no tracepoints: a probe of `sys/sdt.h` is a test of
`sdt_probes_enabled` and of the probe's number, in the code of every
kernel and of every patch. sdt writes no code there, there is no set of
sites to move with a function, and `kernel/` leaves out what it does for
them. The probes fire in new code as they do in the kernel's.

For sdt (`sys/x86/x86/sdt_machdep.c`, BSD-2-Clause) there is
`kernel/patches/sdt_machdep.c.diff`. The upstream branch has no
counterpart; a registry like this one is what finding A3 suggests.

### 4.11 NMIs and machine checks during a switch

An NMI does not wait for the CPUs to be released. Its handlers run on a
stack of their own (IST 2 on amd64) over whatever the CPU was doing:
also over the loop a stopped CPU spins in, and over the CPU that writes
the text. A function that a handler calls could be entered while its
jump is half written, one handler could run the old code of one
function and the new code of another, and the stack it runs on is not
one the scan reads. Profiling with hwpmc(4) raises NMIs by the thousand
a second, so "during the stop" is not a rare moment.

`kernel/` holds the NMIs of that time back:

- `nmi_handle_intr()`, which every NMI comes through (from `trap()`
  and from the entry functions of FRED), first calls
  `livepatch_md_nmi_enter()` (`kernel/patches/cpu_machdep.c.diff`). It
  notes that a handler runs on this CPU, then asks whether NMIs are
  being held back. If they are, it notes that one came and returns:
  nothing else of the handler runs. `trap()` asks the same before it
  does anything (`kernel/patches/trap-nmi.c.diff`).
- The CPU that does the work of a stop, once all others have arrived,
  declares the hold and waits until no other CPU is in a handler that
  began before (`livepatch_md_nmi_hold()`). Each side writes its note
  and then reads the other's, with a full barrier in between, so one of
  the two sees the other. The working CPU's own handlers still run
  until that wait is over: one of them may be the request of a debugger
  or of a panic to stop. From then until the text is written and every
  CPU has dropped its old copy of it, no handler of an NMI runs
  anywhere.
- After the release each CPU that has put an NMI off sends itself one,
  through its local APIC and by its own id
  (`livepatch_md_nmi_resend()`). The handlers find the source as they
  would have, because they ask the sources: a performance counter still
  shows its overflow, a request to stop is still pending, and an NMI
  that nobody claims is treated as it would have been. Several NMIs put
  off on one CPU come back as one, which is what the processor does
  with NMIs that come while one is handled.

So the NMI stacks need no scan: while stacks are read and text is
written, no CPU is in a handler on one.

In FreeBSD 14 there is no list of handlers, and `nmi_handle_intr()` gets
only what is left: `trap()` itself hands an NMI to the debugger's stop
and to hwpmc(4) before it. There `trap()` alone asks; from 15 on both do
(an NMI that the first question lets go on can be put off by the
second: the switch waits for a handler that has begun, and this one
ends there). The function that asks in `trap()` is exempt from the
sanitizers, because it reads the registers before the rest has told them
that it may.

A start without a stop (4.4, 4.9) holds them back in the same way,
from the first breakpoint at an entry until the round after the last
byte of the jumps is written: the thread that writes declares the
hold and waits for the handlers that began before, and the last round
sends the NMIs that were put off. Here it is for another reason: a
handler that met one of those breakpoints would return from it with
`iretq`, and the processor takes that as the end of the NMI, so the
next one could come in on the same stack.

What an NMI runs before that question is answered cannot be held back,
so it has to be as little as possible. The functions that ask do nothing
else. They stand before those of FreeBSD's sources and have their names;
the bodies in the sources are called `trap1()` and `nmi_handle_intr1()`
from there on, by a macro of the file, and are functions of their own
(`__noinline`: the compiler would put a function with one caller into
it). So the sources below stay as they are, a fix for `trap()` applies
as it would without `kernel/`, and the function that it changes is
`trap1()`, which is held back like any other. (Until 2026-12-30 the
bodies were in the functions that asked, and `trap()` asked in 14 only:
none of them could be patched.) The tool reads such a macro when it asks
which lines of a source are a function's (`kpb/patchmap.py`).

What is left are the functions that ask, `trap()` and
`nmi_handle_intr()`, and the entries of FRED, `trap_fred_k()` and
`trap_fred_u()`, which nothing stands before: neither QEMU nor any
machine this was tried on has FRED. (The answer comes from `livepatch_*`
functions, which are never patched, and the code before `trap()` is
assembly, which this tool does not patch.) The reader refuses a patch
for one of them (`livepatch_md_untouchable()`), and the tool refuses to
build one (`kernel.NMI_PATH`; a test holds the two lists together).

A machine check (IST 3) is held back in the same way, by the same
state, with two differences:

- Nothing can send it again. `mca_intr()`, which every machine check
  comes through, asks `livepatch_md_mc_enter()` first
  (`kernel/patches/mca.c.diff`) and counts among the handlers that the
  working CPU waits for. After the stop the thread that made it goes
  to each CPU that has put a machine check off (`sched_bind()`) and
  calls `mca_intr()` there (`livepatch_mc_again()`,
  `livepatch_md_mc_again()`): the handler reads what the processor
  recorded in its banks, which is still there, however many machine
  checks it was. Not in the stop itself: the handler queues a task for
  what it has recorded, and the action of a rendezvous must not make a
  thread runnable. For one that is put off
  the mark of a machine check in progress (`MCIP` of `MCG_STATUS`) is
  cleared, as the handler does at its end: the processor shuts down at
  a second machine check while the mark stands.
- Not every machine check can wait. One after which the interrupted
  code cannot go on (`MCG_STATUS` without `RIPV`) is not put off: its
  handler stops the kernel, and does so at once, over whatever the
  switch was doing. One that can be returned from but turns out to be
  fatal when the banks are read is put off like the rest, and the
  kernel stops for it after the switch, some milliseconds later than
  it would have (the time of the stop and of one change of CPU). A
  second error in the same bank meanwhile sets the
  bank's overflow bit, as it does while a handler runs.

`mca_intr()` is a function that only asks, too; the body of FreeBSD's
sources is `mca_intr1()` behind it, and can be patched, as can what it
calls.

The other stacks of this kind: a double fault (IST 1) ends in a panic.
A debug exception in the kernel (IST 4) is handled with interrupts off,
so it is over before its CPU can be stopped, and a stopped CPU does
nothing that raises one.

`kern.patch.nmi_held` counts the NMIs that were put off and
`kern.patch.nmi_resent` the times a CPU sent itself one;
`kern.patch.mc_held` the machine checks that were put off,
`kern.patch.mc_again` the times a CPU ran the handler for them, and
`kern.patch.mc_seen` the times the handler asked (those calls
included). `tests/realkernel/nmi.vm` has QEMU send the guest hundreds
of NMIs a second while it switches sets, and `mce.vm` machine checks
(8). The upstream branch has no counterpart; Linux does not need one,
because its text is written with a breakpoint first, which any context
can run into.

### 4.12 Return addresses left over on a stack

The scan of 4.3 takes a word for a thread inside the code when it is a
return address into it. A function that has called and returned leaves
such a word behind, and it stays until something is written over it. A
later function whose frame covers the place and that has a buffer it
never fills keeps it for as long as it sleeps there: the thread is not
in the code, the scan says it is, and every attempt fails with `EBUSY`.
(The first stress run met this with a pointer into data, the reason
for the filter of 4.3; with a return address the filter does not help.)

The kernel is compiled with frame pointers: a function pushes `%rbp`
and points it at that word before anything else, so the frames of a
stack form a chain, and the word above each link is the return address
of a call that is under way. `livepatch_stale()` uses the chain to
find words that cannot be that. A return address `v` into the code
that is left, found at `w`, is taken for left over when all of this
holds:

1. The chain reaches past `w`, starting from the frame pointer of the
   thread (`pcb_rbp` of one that is switched out; the frame of the
   rendezvous action of one on a CPU), and `w` is not the place of a
   return address in it. Each link must lie higher than the one before,
   inside the stack, and return to kernel code. The outermost frame of
   a thread that came from user mode keeps the program's `%rbp` (the
   entry code saves it in the trap frame and leaves it in the
   register), so a link can hold any value: the end of a frame is
   compared without a sum, which could wrap. Until 2026-12-19 it was
   `up + 16 > top`, and a program whose `%rbp` was -8 could have the
   scan read address 0 when a word above that frame looked like a
   return address into the code that is left (`test_fuzz_stale.py`
   found it, `stale.vm` panicked a kernel with it, `UPSTREAM.md`).
2. No context saved by an interrupt or a trap lies between the two
   links around `w` (the same test as for an interrupted program
   counter, 4.3). What was interrupted may be the first or the last
   instructions of a function, where it has no frame of its own.
3. The call before `v` names its function (`call rel32`, and the bytes
   cannot be read as a call through a pointer as well), and that
   function makes its frame, `push %rbp; mov %rsp,%rbp`, before it calls
   (below). Where an enabled patch has put its jump there, the bytes it
   replaced must do so by themselves, and the code it leads to must, too.

The argument: had the call before `v` not returned, the function it
called would have a frame, the frame would be a link of the chain, and
`w` the word above it. Everything else counts as before: a call
through a pointer, a call of a function without a frame (assembly: it
may call on, and the chain shows only what it called), the innermost
function of a stack (but see below), a stack without a chain (a thread
that never ran), a program counter in a trap frame. So does a function with a probe of
fbt or kinst at its entry, whose first byte is a breakpoint then.

**Before it calls.** Most functions make their frame first. A compiler
that shrink-wraps makes it later in some, on the way that needs it: a
test and an early return come before it. `livepatch_framed()` follows
every way from the first instruction and stops each where the frame is
made or the function returns (or stops the kernel: `ud2`). When no way
calls or jumps through a pointer before that, and one of them makes the
frame, a call of the function that is under way has its frame, as if it
had made it first; and a thread that was interrupted on the way there
has the context saved on its stack, which item 2 looks for.

Some functions leave by a jump to another one before they make a frame:
a test, and what is left to do is a call at the end, which the compiler
makes a jump. The stack is as the caller left it then, so the other
function answers the call that is under way, and its frame lies where
that of the first would have been. `livepatch_entry_framed()` follows it
like the first, eight functions at most. What a jump leads to has to be
the start of a function that the symbols know, or make the frame in its
first bytes; in a module that is a shared object it may be an entry of
the procedure linkage table, which names the function. For the code that
called (below) such a jump says nothing against the function it leaves:
an address inside that function is of a call that it has made itself.

Everything else is a doubt: a jump through a pointer, a breakpoint, an
instruction that is not known (those of the stubs of 4.9 are, and `in`
and `out`), on amd64 one that moves the stack pointer or has `%rsp` or
`%rbp` as an operand (the frame has to stand right below the return
address and name the caller's), more than 256 instructions or 16 places
jumped to in one function. The first bytes are asked first; only when
they do not say it, the symbols are asked how long the function is. Until
2026-12-28 only functions that make their frame before anything else
counted: 92.7% of those of `LIVEPATCH-MINI` that call others; with the
ways followed inside each it was 98.5%. Since 2026-12-29, with the jumps
to others, it is 12491 of 12554 (99.5%), and 99.6% of a kernel with all
drivers (`GENERIC` of 15.2). Of the rest 24 jump through a pointer (the
table of a switch), and the others are assembly, use an instruction that
is not known (a division), or jump to more places than are followed.

**The code that called** (`kern.patch.unwind=2`, the default). Items 2
and 3 give up more often than they must. The words of a context that
an interrupt saved stay on a stack like any others once it is over,
and a buffer that nobody fills keeps them as it keeps a return address
(`stale.vm` met that in a run of the suite, `UPSTREAM.md`); and a call
through a pointer names no function. A second test needs neither. The
lower of the two links around `w` is the frame of a function that is
running or waiting, and the word above that link is the return address
of the call that entered it. When that address lies inside a function
that makes its frame before it calls, the upper link is the frame of
that function: it had its frame when it called, and what was called
saved that very pointer. Every word between the two links is then that
function's own storage, and no call from the code that is left is
under way there. A context that is saved between two links and still
live had its handler called by the entry code of interrupts and traps,
which is assembly and inside no such function; so what reads as a
saved context there was left over as well. The function is looked up
in the symbol tables of the kernel and of every module that is loaded
(a function symbol with a size around the address before the return
address; the entry code has symbols without a size: looked at for the
four test kernels). The kernel side hears of every module from the
linker, which calls it when one is linked and when one goes, and keeps
them in a list (`livepatch_mods`); until 2026-12-15 only the patches
and the modules they change were asked, so a thread that slept in a
driver nobody patched kept its left-over words. Where the calling code
is not known (assembly, or a symbol table without the function),
items 2 and 3 decide as before.

**Below the innermost frame** (`kern.patch.unwind=2`). The words
between the lowest word of a stack and its first link belong to the
innermost function, which neither test looked at. On a thread that is
switched out that is the function that called `cpu_switch()`, on
amd64 the scheduler's `sched_ule_sswitch()`, whose frame is large
(256 bytes on `LIVEPATCH-NOP`) and whose variables are written on some
paths and not on others. `mce.vm` met it in a run of the suite on
`LIVEPATCH-NOP` (`UPSTREAM.md`, 2026-12-16): the taskqueue thread of
`mca(4)` had scanned the banks with the patch's `mca_scan()`, whose
call through `mca_msr_ops` left its return address where, asleep in
`msleep_spin_sbt()`, the thread had the variables of
`sched_ule_sswitch()`; all 500 attempts to disable the patch failed.
The argument above covers it, with the call of the switch as the
lower link. `cpu_switch()` saves the stack pointer it was called
with, at which its return address lies, and that address as the
program counter (`pcb_rsp`, `pcb_rip`; `livepatch_md_switch_ret()`
takes the word only where the two agree, which they do not for a
thread that has never run). When the address lies inside a function
that makes its frame before it calls, the frame pointer that
`cpu_switch()` saved is that function's frame, the words between the
return address and that frame are the function's own storage, and its
one call under way is the switch. A context that an interrupt saved
lies above the frames of its handler, so above that frame. A thread on
a CPU has no such word: its innermost frames are those of the
rendezvous or of its way to user mode, and the words below the frame
its CPU noted count as before.

What is taken on trust: a function with a frame does not end in a jump
to a function without one that calls further (a tail call to assembly
that calls C; in the amd64 kernel the assembly that calls C is entered
from interrupts and traps or, like `cpu_switch()`, called by name: read
in the sources, not proved by a tool); a function does not call any more
once it has given its frame up (a script that followed every way through
the 12296 functions of `LIVEPATCH-MINI` and the 16744 of
`LIVEPATCH-ARM64` that count as such found no such call; it does not see
what lies behind a jump through a pointer); and code without a frame
does not leave in `%rbp` a value that reads as a higher frame of the
same stack with a kernel address above it.

`kern.patch.stale` counts the words that were found to be left over;
`kern.patch.unwind=0` turns the test off and `1` leaves it to the
three items, which is how
`tests/realkernel/stale.vm` shows the differences (8). The upstream
branch walks the frame pointers only (`stack_save_td()`), which has no
such words but misses what an interrupt cut short (A1); Linux asks the
same question of its unwinder ("reliable" stack traces), with the
assembly checked by objtool at build time, which FreeBSD has not.

### 4.13 arm64

`sys/arm64/arm64/livepatch_machdep.c` is the counterpart of the amd64
file; `kern_livepatch.c` is the same for both. A patch for the kernel or
its modules is switched with all threads at once (4.3) or thread by
thread (4.9), with cumulative sets, hooks and shadow variables; section 6
lists what is not there yet.

**The linker.** An arm64 module is a shared object, which `link_elf.c`
loads, so `kernel/patches/link_elf.c.diff` puts the four hooks and the
two functions of 4.1 there, too. The kernel relocates such a module by the
addresses its relocations carry; the static data and functions of the
kernel that a patch names by position are undefined symbols with
`SHN_FREEBSD_KPATCH`, as on amd64.

**Distance.** A `b` or `bl` reaches 128 MB, `adrp` 4 GB, and the kernel
puts a module many gigabytes from itself (first seen at
`0xffff0000c32114e0`). The tool therefore gives the patch no direct
reference to the kernel: calls go through the veneers that the module's
linker makes (its PLT), and an `adrp` with its `add` or `ldr` that
addresses the kernel's data becomes a load of the address from a table
next to the code (`kpb/a64.py`, `extract.process_arm64()`). In the
other direction the entry of a patched function of the kernel gets one
instruction, a `b` to a veneer in the kernel's own text:

```
autiasp            (or autibsp, or nop: see below)
ldr  x16, 1f
br   x16           (or ret x16)
brk  #0
1: .quad <the new function>
```

`x16` is what the calling convention leaves to veneers (AAPCS64: IP0),
so it holds nothing at the entry of a function. There are 1024 veneers
of 24 bytes, one for each function record of the loaded patches
(`kern.patch.veneers`); a free one is filled with breakpoints. A thread
in a veneer is a thread in the code: the scan of 4.3 looks for it there.

**Functions of modules** (4.8). A module is as far from the kernel's
veneers as a patch is, but it is near the patch: the kernel loads one
module next to the other (those seen in the logs of the VM lay within 7
MB). So a patch for a module brings, behind the 48 bytes for a stub, 48
more for two veneers, one to the replacement and one to the stub
(`LIVEPATCH_STUB_ROOM`; `kern.patch.veneers_patch` counts those in use),
and the entry of a function of a module gets the one `b`, too. It does
so without `--per-thread` as well (`module.brings_stubs()`): the option
says how the patch itself is switched, the room is what lets a later one
replace it thread by thread. A patch for the kernel alone needs no room
for that and brings it with the option only: with it each function takes
a second one of the kernel's veneers.
A module that the boot loader has put behind the kernel is in reach of
the kernel's own veneers and gets those. A patch without that room, or
one that is not within 128 MB of the module after all, has what the
veneer holds written into the function itself, behind its landing pad:

```
paciasp            (or pacibsp, bti c; not there when the function has none)
autiasp            (or autibsp; only after paciasp, pacibsp)
ldr  x16, 1f
br   x16           (or ret x16)
1: .quad <the new function>
```

That takes 16 bytes, 20 with a `bti c` and 24 with a `paciasp`
(`livepatch_md_need()`, `a64.entry_len()`); a shorter function of a
module is refused, with the room as well, because where the module
will be is not known when the patch is loaded or built. Of the
functions of `LIVEPATCH-ARM64` itself, taken for a module's, that
would be 54 of 23144. The module is a shared object, whose symbol
table has the marks of the assembler between code and data (`$x`,
`$d`; the tool leaves them out) and whose pointers to its own data are
relocations of addresses, not of symbols (`ModuleImage`,
`kpb/kernel.py`). `link_elf.c` leaves the symbols of a module's
per-CPU and VNET variables where the file has them, although the
variables are elsewhere, and corrects the address when it relocates;
the hook in `elf_lookup()` does the same for a reference by position.

A patch is such a shared object, too, and the boot loader of FreeBSD 14.5,
15.1 and before takes one without a set of module metadata for a damaged
file ("input/output error"): it looks for the two ends of
`set_modmetadata_set` in the symbol table and goes no further without
them. A patch has no module in it, so the tool gives it a set that is
empty (`module.render_no_modules()`).

**Landing pads.** With branch target identification (BTI) a call
through a pointer may land on `bti c`, or on the `paciasp` that signs
the return address, and on nothing else. That instruction stays, and
the branch is written behind it. A replacement that starts with neither
is reached with `ret x16`, which may land anywhere. And because
`paciasp` was executed by then, the veneer of such a function takes the
signature back (`autiasp`), so that the new function finds the return
address as the caller left it and signs it itself.

**One instruction** is replaced where the entry leads to a veneer, and a
store of one instruction is seen whole, so no thread can be stopped in
the middle of what the branch replaces. In a function of a module with
no veneer up to five are; a thread stopped behind the first of them is
in the function, or, on the way back, in the redirection, which counts
as code that is left (`livepatch_range_jumps()`), and there is no switch
then. A thread stopped on the first replaced instruction runs the branch
when it goes on, as it would after a call. That leaves one doubt: a
function that branches back to that instruction (a loop over its first
one) would come to the branch with its registers changed.
`livepatch_md_check()` reads the function when the patch is loaded and
refuses it, and so does the tool (`a64.entry_problem()`). A function of
one instruction, or of a landing pad and nothing else, is refused, too.
Of the 23144 functions of `LIVEPATCH-ARM64` 23015 (99.4%) can be
patched; 8 are too small, none branches to its entry, and the rest are
the live-patching code's own and those of the writes below.

**Writing.** Kernel text is read-only for the processor, and it is
written through the direct map, as DTrace and the debugger do it
(`arm64_get_writable_addr()`); then the instruction cache is cleaned
for the place, and every CPU executes an `isb` before it leaves the
stop. The functions that do this cannot be patched
(`livepatch_md_untouchable()`, `kernel.SWITCH_PATH_ARM64` in the tool):
the switch calls them between its writes. The one that cleans the
instruction cache is chosen at boot by what the processor needs, and
all of them are on the list.

**The stacks.** A call leaves its return address in a register (`x30`),
and only a function that calls on puts it on the stack. So the scan of
4.3 has three things to read: the words of the stack that are return
addresses (the instruction before is a `bl`, a `blr`, or a breakpoint,
which kinst may have put over a call); the program counter of a trap
frame, told by the program status behind it and, because a small number
can look like one, by the stack pointer saved in front of it, which has
to be one of this stack; and, for a thread that is
switched out, the saved `x30` in its `pcb`, which `cpu_switch()` keeps
there and not on the stack. The `x30` of an interrupted function that
has not saved it is a word of its trap frame. A signed return address
has its signature in the high bits; it is taken off before a word is
looked at (`LIVEPATCH_ADDR()`).

**Instructions elsewhere.** Kernels are linked with
`--fix-cortex-a53-843419`: where a load or a store comes near an `adrp`
at the end of a page, `ld.lld` moves that instruction behind the text
(`__CortexA53843419_*`) and leaves a branch in its place; a branch
behind the instruction leads back. `LIVEPATCH-ARM64` has 39 of them, in
`msleep_spin_sbt()` and `bpfwrite()` among others, its modules none. A
thread can be interrupted there, or sleep there in a page fault, and
then its program counter is in no function. So a saved program counter
that is outside the code that is left, at an unconditional branch or at
the instruction before one, is also looked at where that branch leads
(`livepatch_hit_moved()`, `livepatch_md_branch()`): inside the code that
is left, the thread is. A function that ends in a branch into its own
middle looks the same and is a thread inside anyway; one that ends in a
jump to an old entry is a call that has not begun, as before. The code
of modules is left out: what branches into a patch there are its
veneers, which hold nobody's frame. Until 2026-12-24 such a thread was
not seen, and its function was switched under it; `busy.vm` keeps a
thread asleep in an instruction laid out so by hand (`kpbmod_fault.c`).

**Return addresses left over** (4.12). The first run of the suite
stopped at `nanosleep.vm`: on the kernel stack of the `sysctl` that made
the switch lay a return address into `kern_clock_nanosleep()`, from a
thread that had had the stack before, and each of the 20 tries found it
again. So the rules of 4.12 hold here, too, with another argument for
the frames. The frame of an arm64 function is a record of two words, the
caller's frame pointer and the return address, which clang lays above
the function's variables or below them; what lies between two records
belongs to the functions of both. But compiled code saves its return
address in that record and nowhere else (the kernel is built with
`-fno-omit-frame-pointer` and `-mno-omit-leaf-frame-pointer`), and until
it has, the address is in `x30`: in the `pcb` of a thread that is
switched out, in the trap frame of one that was interrupted. So a return
address on the stack that is under way is the second word of a record of
the chain, or was put there by assembly. The frame is made by an `stp
x29, x30` to the stack and an instruction that points `x29` at the pair,
with nothing between the two but other registers saved and, for a stack
that is aligned further, an address worked out in a register. The ways
to it are followed as on amd64 (`livepatch_framed()` asks
`livepatch_md_step()` of the architecture about each instruction), and
here `x29` and `x30` have to be the caller's until then: 16933 of the
16968 functions of `LIVEPATCH-ARM64` that call others (99.8%); 15722
(92.7%) make it before anything else but room on the stack. For the
rest, and for assembly, every word counts as before. A call that a patch
or a module makes goes through the procedure linkage table of the shared
object; the function it names is the one whose address the table's entry
loads (`livepatch_md_plt()`).

The entry code of interrupts and traps makes no record. It leaves in
`x29` the address behind the context it saves, where the words hold
anything (`exception.S`), so the chain ends there
(`livepatch_md_frame_up()`), and every return address above a saved
context of the kernel counts. The words below the innermost record of a
thread that is switched out are those of the function that called
`cpu_switch()`, which keeps all it needs in the `pcb`.

**A switch thread by thread** (4.9). A function record of such a set has
a second veneer, which leads to its stub, and while the switch is under
way the entry holds the branch to that one. The stub, in the same 48
bytes:

```
ldr  x16, [x18, #pc_curthread]
ldr  w16, [x16, #td_flags]
tbnz w16, #<TDF_LIVEPATCH>, 1f     ; or tbz
b    <the new function>
1: paciasp                         ; if the veneer took it back
<the function's first instruction>
ldr  x16, 2f
ret  x16
2: .quad <function + what the branch covers>
```

The way back into the function is a `ret` for the sake of BTI: no
landing pad is there. When both sides are replacements (a cumulative set
over another), two addresses with their branches take the place of what
follows the test, for the other patch may be anywhere. One instruction
is all a stub runs of a function, so none can be jumped into, nobody can
be stopped in the middle of what the branch replaces, and the start of a
switch reads no stack.

The instruction has to do the same in the stub: arithmetic, loads and
stores by registers, `nop` and the barrier `dmb`; no other system
instruction, no half of an exclusive access, and none that names `x16`
or `x17`, of which the stub needs the first. Of the instructions that take the program counter the
stub has another way to do two kinds. The address of a page or of a
place near by (`adrp`, `adr`) it loads. A test of a register that
branches (`cbz`, `cbnz`, `tbz`, `tbnz`), as in a function that returns
at once when an argument is `NULL`, it turns round, and either skips or
does the step from the one address to the other:

```
ldr  xN, 3f                        ldr  x16, 2f
ldr  x16, 2f                       cbnz xN, 1f         ; for cbz
ret  x16                           add  x16, x16, #<how far it branches>
2: .quad <function + 4 or 8>       1: ret x16
3: .quad <the address>             2: .quad <function + 4 or 8>
```

A test that branches back, or by more than an `add` holds (4 KB), stays
where it is, and so do `b`, `bl` and the load of a literal
(`livepatch_md_movable()`, `livepatch_md_moved()`, `a64.movable()`; a
test compares the rules on random words and with the assembler's
instructions, and another one runs the stubs step by step next to what
the instruction does). 23007 of the 23148 functions of `LIVEPATCH-ARM64`
start so (99.4%), all but 6 of those that can be patched: four read a
system register or write one, and two load vectors in a way of their
own. Before stubs had a way with the program counter it was 96.5%, and
three functions that the fixes of FreeBSD 15.1 change were among the
others.

A start still stops the CPUs once (`LIVEPATCH_MD_POKE`), where that of
amd64 stops nothing: the architecture lets a CPU run an instruction
while another replaces it only when both are of a few kinds (branches,
`nop`, breakpoints), and the first instruction of a function is another.
A function that more than one instruction leads out of is not switched
so, because a thread could stand between them for as long as the switch
takes: a function of a module whose patch is out of reach of it, and one
that a set without room for veneers has redirected (a patch for a module
built without `--per-thread` by a tool from before 2026-12-26), when a
cumulative set replaces that. The kernel says so and switches all threads
at once. A cumulative set may change the length of a redirection in
such a switch, one way or the other: the replaced set's bytes go back
first (`livepatch_rv_master()`; `perthread-arm64.vm`). When all threads
at once is no way either, because the set changes what the request
itself runs in (4.3), the sets that it replaces have to be disabled
first.

**No NMIs and no machine checks to hold back** (4.11): FreeBSD uses no
NMI on arm64, and an SError stops the kernel. The counters of 4.11 do
not exist there.

**DTrace** (4.10). `apply.sh` puts the questions into the arm64 files
of fbt and kinst, and `kernel/patches/sdt_machdep-arm64.c.diff` into
sdt's. On amd64 the providers write with interrupts disabled already;
here the lines bring that along, for the same reason: the list of
claims changes in a stop, which such a CPU does not join in the middle
of asking and writing.

### 4.14 Static data that a patch changes

The new code is a copy next to the old one; data is not copied, because
the kernel has gone on with it since it started. Two kinds of change to
data that is there can still be made.

**Constants come along.** When a patch changes a constant that only
functions of the file read, the new functions can have a constant of
their own: the patch brings it, and every function that reads it goes
into the patch, changed or not (`data.own_constant()`). The constant may
get another size, a longer table for one. It has to be static,
read-only, reached from functions and from no other data, and without
the address of code or of writable data in it. The report says
`constant ring_states (the patch brings the new one, for
iflib_txd_db_check)`. No option is needed: nothing in the kernel is
written.

**Other data is written in place**, when the user names it: `build
--change-data NAME`. Without the option the tool refuses the patch and
says how to name the object. A first value is what the source says the
object starts with; what it holds later is the kernel's own, and only
the person who reads the fix can tell that nothing writes to it. A table
of methods is the usual case (10 of 288 real fixes of 14.5, 15.1 and 15.2
change such data).

The tool compares the object of the two builds in units of eight bytes
(less, when the alignment is less) and makes a record of each place that
differs, `struct livepatch_md_data`: set, object, offset, size, the old
bytes and the new. A pointer in either is a relocation like any other of
the patch; for the old one the tool reads in `kernel.full` or `foo.ko`
where it leads. The object must not get larger: what lies behind it
belongs to others. When it gets smaller, its new contents are written
and the rest stays: the new code does not look there.

The kernel writes the new values where no thread runs:

| Switch | When the values are written |
|---|---|
| all threads at once | in the stop that writes the jumps, before the CPUs go on; for a cumulative set the old values of the replaced sets are put back first, in the same stop |
| thread by thread | on, in a stop of its own when the last thread has moved to the new code; off, before the first goes back: the old code never meets the new values |
| a module that comes under an enabled set | when it is linked, before its code runs |

Before that it compares. A place that does not hold the old value has
been written to by something else since the kernel started: the set is
not enabled (`EFTYPE`, `the static data NAME no longer holds what it was
built with`), and nothing of it is written. When the set is disabled, a
place that no longer holds the new value is somebody else's: it stays,
and the console says so. `kern.patch.<set>.data` shows each place as
`old`, `new`, `changed` or `pending` (its module is not loaded).

New code may run with the old values for a while (thread by thread), and
a thread may have read an old value just before the switch and use it
after. A value is read once by most code; a fix whose values only work
together with each other or with the new code needs a look for that.

**Tables of vnode operations.** `struct vop_vector` is not what the
source says once the kernel runs: `vfs_vector_op_register()` fills each
operation that a table leaves out with that of the table it names in
`vop_default`. So a record with `LIVEPATCH_DATA_VOP` holds a null pointer
where the source has nothing, and the kernel puts there, or compares
with, what the registration would. For a table with a `vop_bypass` of its
own that is this one; a registered table does not show whose it is, so
the tool says so (`LIVEPATCH_DATA_BYPASS`). And a table that has taken an
operation from the changed one keeps its copy: `data.heirs()` looks
through the kernel and all its modules for tables that inherit the
operation, directly or through another, and each gets a record behind
that of the table it takes from. (FFS has its operations from
`ufs_vnodeops` in this way; `tmpfs_vnodeop_nonc_entries` from
`tmpfs_vnodeop_entries`.) `vop_fplookup_vexec` and
`vop_fplookup_symlink` have a rule of their own in the kernel
(`cache_vop_vector_register()`) and are refused where a null pointer is
involved. A module that the build does not know and that inherits the
operation keeps the old one.

**Tables of driver methods.** A driver is a class of `kobj(9)`
(`struct kobj_class`) with a pointer to its table of methods. Another
function for a method that is there is a change like any other: its entry
is written in place. The class remembers for each method the address of the
entry it has found, so the next call sees the new function.

A fix that adds a method, takes one away or puts them in another order
does not fit into the old table: it has another size, or an entry would
become that of another method while somebody reads it. So the patch brings
the whole new table (`data.other_methods()`), and the kernel turns the
pointer of the class to it, a record with `LIVEPATCH_DATA_KOBJ`:

- The table is named, not the class: `--change-data ua_chan_methods`. The
  tool finds the classes that have it. The table has to be static, and only
  classes may lead to it: what else does would go on with the old one.
- In the same stop the kernel empties what the class remembers
  (`livepatch_kobj_forget()`), so the next call looks in the new table. A
  thread that was just looking for a method notes in the class what it
  has found when it goes on, an entry of the table before. So the
  kernel empties it once more, in a stop of its own at which no thread
  is in `kobj_lookup_method()`; none sleeps there. When it cannot get
  such a stop, it says that a class may go on with a method it had before.
- A class that inherits methods (`DEFINE_CLASS_1`) remembers entries of the
  tables of those it inherits from. `data.class_heirs()` looks for such
  classes in the kernel and all its modules, and each gets a record that
  writes nothing and only has it look again. One in a module that the build
  does not know is not told; `build` warns when a changed class has heirs.
- An entry of the patch's table can be in a register or on the stack of a
  thread after the set is disabled, like the function in it; the unload
  looks for both (below).

The tool goes by the name of `livepatch_kobj_forget()` to tell whether the
kernel can do this.

**Leaving the patch.** The new value of a method table leads into the
patch module. After the set is disabled the kernel has no such pointer,
but a thread may have read it before and be on its way there. A disable
does not see it, because the thread is in none of the patch's code. So
the unload looks once more (`livepatch_left()`): every thread, for a
return address into the module as in a switch, and for the addresses
that the records have put into the data, in the registers a switch or an
interrupt has saved and in each word of the stacks. When one is found
`kldunload` fails with `EBUSY` and names the thread (`thread 100123 (pid
42, sysctl) may still use kpbmod_data_ops of it`). Here a word that is
left over counts as one in use: it only keeps the module loaded, and not
the set enabled.

A set may have data and no function: a fix that adds a function and
puts it into a table changes no other code. There is nothing to switch
thread by thread then, and `--per-thread` is refused.

What stays refused, with the option too: an object that gets larger and is
no table of methods, one that is read once, when the kernel starts or the
module is
loaded (what an entry of `SYSINIT` or `MODULE` points to), and the first
value of a variable of which every CPU or every network stack has a copy
(`DPCPU_DEFINE`, `VNET_DEFINE`). And in a module of amd64 a changed pointer to something without a name, a string
for one: the loader puts every section of such a module where it likes,
and the patch has no name to ask for.

`tests/realkernel/data.vm`, `tests/realkernel/methods.vm`,
`tests/test_data.py`, `tests/fuzz/test_fuzz_data.py`.

## 5. Why not the upstream branch's approach

| Branch / D59491 | Here | Reason |
|---|---|---|
| `int3` at the entry, a trap handler and an RB tree per call (per-task model, WIP) | direct `jmp`, one stop-the-world switch; for a set that asks for it, a `jmp` to a stub that tests a bit of the thread (4.9), whose start writes the entries a breakpoint first with nothing stopped (4.4) | no trap handler on the way of every call (B1, B2, B6): a breakpoint stands only while a jump is written, and its handler only goes where the jump leads; a finished, testable state |
| entry must be `push %rbp` (branch); needs `-enable-shrink-wrap=false`, without which 7.5% of the functions of `GENERIC-NODEBUG` are refused | any function of 5+ bytes | B3 |
| stack check by frame-pointer walk (`stack_save_td()`) | scan of the whole live stack for return addresses and trap-frame PCs | sees interrupted PCs (A1) |
| disable checks old functions only | disable checks the module's code | A2 |
| `scheduler_stopped = true` during the walk | process-lock check and retry | A4 |
| `wbinvd` | `cpuid` | A5 |
| fields in `struct linker_file`, code in `kern_linker.c` | four hooks and two functions in `link_elf_obj.c`, events, a private list | smaller footprint in the base system, easier to review |
| kthread at `SI_SUB_KLD` (boot panic B10) | no kernel thread | B10 |

The per-task consistency model of the branch (each thread switches to the
new code when it leaves the kernel) is the better model for functions
that are always on some stack. There it needs the `int3`-first text
protocol and safe trap handling first (A1, B1, B2). 4.9 is an experiment
with the same model in another form, for comparison: the choice between
old and new code is made in a stub the entry jumps to, not in a trap
handler, and a thread moves when a scan finds it outside the code, not
on its way out of the kernel. That costs a rule about the first
instructions of a function and a scan every second while a switch is
open; the branch's form has neither.

## 6. Limitations

- **What an NMI or a machine check runs before it can be held back**
  (4.11): the entries of FRED, `trap_fred_k()` and `trap_fred_u()`,
  cannot be patched. (`trap()`, `nmi_handle_intr()` and `mca_intr()`
  can: what comes before the question is a function of `kernel/`.) A
  machine check that the interrupted code cannot be returned to after
  is not held back: its handler runs during the switch, and ends in a
  panic. (There is no amd64 kernel without `options SMP`:
  `machdep.c` stops its build.) Machine checks were tried with the
  ones QEMU makes, not on a processor that reports a real error.
- **DTrace on a patched function** (4.10). A probe in the bytes of the
  jump does not fire while the function is patched. fbt and kinst
  loaded while a function is patched have no probes for it until the
  patch is gone. The sdt sites of a probe that a module defines are
  carried into a patch only when it is the module the function is in,
  and has a site of the probe in its own code. Only the three
  providers of the base system ask before they write; anything else
  that writes kernel text (a debugger's breakpoints, another module's
  hot patching) is not kept out.
- **What kinst itself loses.** The copy of an instruction with a probe
  is in a trampoline of the thread (4.10). When the copy causes a page
  fault and the code that handles the fault meets another probe of
  kinst, its copy takes the place of the first: the thread goes on in
  the wrong function then, with a patch or without, and a switch reads
  the second address. On arm64 kinst remembers one probe for each CPU,
  so a thread that sleeps in such a fault and goes on on another CPU
  ends in a panic. (Both read in kinst's code, not run.) Do not trace
  the instructions of a function that reads memory which may not be
  there together with the code of page faults.
- **Always-busy functions** (the scheduler, sleep queues, idle loops,
  long-lived kernel threads, the way of a system call and of the request
  itself) cannot be patched with a stop-the-world check (A6). A set built with `--per-thread` (4.9) is
  switched without that moment, for the functions that start with
  instructions a stub can run; but a function that a thread never
  leaves (the main loop of a kernel thread, an idle loop) keeps such a
  switch from ever completing, and nothing wakes a thread that sleeps
  in one. `build` warns of a changed function that has a loop and no way
  out, neither a return nor a jump to another function (`endless()` of
  `kpb/x86.py` and `kpb/a64.py`: 80 of the 37007 functions of a 14.5
  kernel); one that ends when it is told to is not known from one that
  does not. What the stubs themselves run (`curthread`, a flag test)
  cannot be patched in any way.
- **One switch thread by thread at a time**, and while it is under way
  no other set is switched and the modules it concerns neither come
  nor go (4.9). One bit of a thread says which side it is on, and the
  stubs of every function test that bit; two switches at once would
  need a bit each and an order between sets that share a function.
  Linux has one transition at a time too (a second patch gets
  `EBUSY` until the first is through). This stays so: the owner
  decided on 2026-12-17 to keep it as a limit.
- **Conservative scan.** A return address left by a call that has
  returned, in a slot the current frames do not overwrite, still counts
  where 4.12 cannot tell it: in the innermost frame of a thread that is
  on a CPU; in the frame of code that 4.12 does not know for a function
  with a frame (assembly, a function that jumps through a pointer
  before it makes its frame) after a call through a pointer or
  of a function without a frame, or next to a trap frame there; and as a
  program counter in a trap frame left over as a whole. It makes an
  attempt fail; the retries get past it unless a sleeping thread keeps
  it. Before the filter of 4.3, a stale pointer into the module's data
  on the stack of the idle `acpi_task_2` thread blocked every disable
  (stress run, `UPSTREAM.md`).
- **Interrupts are off on every CPU during the scan** of a switch with
  all threads at once (4.3). The stop looks at every thread, but reads
  only the stacks of those that ran a moment ago; the time grows slowly
  with the number of threads. An unload that has to read the stacks while
  another set is switched thread by thread still reads all of them.
  A switch thread by thread (4.9) stops the CPUs only to look at the
  threads that run on them.
- **One module, one set in practice.** Disabling a set checks all of the
  module's code, so with several sets in one module, disabling one waits
  for threads in the others.
- **A cumulative set waits for the threads in all the code it
  replaces at once**: the more it replaces (every enabled set, unless
  the patch names the ones it means, 4.6), the more attempts it can
  take. The code of a module is checked as a whole, so replacing one
  set of a module with several waits for threads in the others too.
  The hooks of the replaced sets do not run (4.6), so what they have
  done beside their functions must be taken over by the new set. The
  kernel refuses one that does not know it only when the older patch
  names it as a state (`--state`); else it is left behind.
- **Shadow variables go with their object only where it is given
  back** (4.7): by `free(9)`, `zfree(9)`, `uma_zfree(9)`,
  `uma_zfree_smr(9)` or `kmem_free(9)`, or as a page through
  `vm_page_free_prep()`, and only while the patch follows their id.
  An object that a subsystem keeps and hands out again without
  freeing it keeps its variables; the patch has to free those itself.
  The same goes for the members of `--keep-layout`: the next user of such
  an object finds what the last one has left in them, unless the code
  that hands it out sets each member.
- **A member beside its object is not in it** (section 2, 4.7). A copy or
  a clear of the whole object does not reach it, an object that is there
  begins with zeros, and each use is a call that takes a lock. In code
  that runs for every packet that is to be measured.
- **A module of another build keeps the patch out, or is kept out by
  it** (4.8): there is no way to load both and leave that module
  unpatched. A patch for a file that is part of the kernel and of
  modules names all of them unless `build --only` limits it.
- **A module that is built again is the same only in the same place**
  (4.8). In another directory the names of its source files, which
  assertions and locks of a debug kernel have in their messages, can have
  another length, and then the module does not fit the patch. A rebuild
  in which only the text of a string differs, and not its length, passes
  the check.
- **A module built on its own is not found, it is named** (`build
  --module-dir`, 4.8), with the arguments its make was given; the
  tool needs its build directory as that make left it (`foo.ko`, the
  objects). One patch module for the kernel and such a module is
  made from a diff for each (`--kernel-patch`); one diff cannot name
  files of both, because they have no directory in common. A binary
  module without its objects cannot be a target.
- **The tool compares layouts, not meanings.** A structure that gets
  another layout is refused, or keeps the old one with its new members
  beside it (section 2), for the objects that are there have no room for
  them, and a constant of an enumeration or a macro that gets another
  number is named in a warning. What else the same bytes stand for
  nothing says: a flag that is used for something else, a lock that now
  protects one member more. New
  code reads what old code has written, and the other way round after the
  patch is disabled, so look for such changes in the diff. Of an object
  whose debug information cannot be read `build` says so and goes on.
- **Static data is written, not converted** (4.14). `--change-data`
  replaces the first value of an object that still holds it. What the
  kernel has made of the old values since (a sum of a table, a copy in
  an allocated structure, an entry in a list) is not touched; that is a
  hook's work. An object that grows cannot be changed. A table of
  vnode operations of a module that was not built with the kernel does
  not follow the one it takes its operations from.
- **Pointers to what only the patch has.** A function or variable that a
  patch adds goes away with its module. If the kernel keeps a pointer
  to it (a callout, a handler, an item of a list), disabling the set
  does not take it back; that is a hook's work (`pre_unpatch`), as in
  Linux. The tool warns about functions whose address the new code
  takes, and about variables that have a link of a list (section 2).
  It says nothing of any other variable: new code takes the address of
  almost every one, and seldom is it kept. The head of a list is one of
  these: what the kernel's own objects are linked to is gone with it.
- **An unload that is refused half way.** A module in a patch's file
  that refuses its unload leaves the patch as usable as before
  (`veto.vm`), but not when another module of the file has been unloaded
  by then: what is left of the file may need that one. The sets of the
  file, which are disabled, cannot be enabled any more until it is
  unloaded and loaded again, and the kernel says so when one is tried.
- **The parts of gcc's functions.** `kernel/` tells which `foo.cold`
  belongs to `foo()` by a jump between them (section 2). A part that
  `foo()` enters only through a table of addresses, and that never comes
  back, is not found: a thread there, with nothing of `foo()` on its
  stack, goes on in the old code, which stays where it was (the patch does
  not write over it), and returns from there. For a disable nothing is
  missing: the code of the patch is left as a whole. FreeBSD's kernels are
  built with clang, which makes no parts.
- **arm64 has less** (4.13): a switch thread by thread stops the CPUs
  when it starts; a return address above the context of an interrupt is
  never told to be left over (4.12); a function of a module needs 16 to
  24 bytes. It has been run in QEMU only, without KVM. Other
  architectures have nothing.

## 7. Roadmap

1. VM tests of the consistency check and of static data (done for the
   first cases: `tests/realkernel/nanosleep.vm`; under load on a debug
   kernel: `stress.vm`).
2. Walk the frame-pointer chain where it is intact, so that a stale
   return address in an unused slot no longer blocks a switch, and keep
   the filtered scan for the parts the walk cannot see (done: 4.12,
   with the function behind a call through a pointer found from the
   frame below it, in the kernel and in every loaded module); what is
   left: a word in the frame of code that is not known for a function
   with a frame (assembly).
3. `-fpatchable-function-entry` NOPs (done: 4.9, `LIVEPATCH-NOP`) and
   scans that do not stop every CPU (done for a switch thread by
   thread), and the `int3`-first protocol (`text_poke_bp` in Linux)
   for the writes (done for the start of a switch thread by thread
   that reads no stack, 4.4; the owner's decision, 2026-12-16). Not
   planned (the owner's decision, 2026-12-17): a switch with all
   threads at once without the stop, which is what that model is (no
   thread may be in the code, and only stopped threads can be asked),
   and the last write of a switch thread by thread without one (it is
   made in the stop that reads the threads on the CPUs, which is
   there anyway).
4. Per-task consistency model, asynchronous transitions (done: 4.9,
   `build --per-thread`; threads change sides at the edge of the
   kernel and sleepers are woken on request; the first instructions
   may read memory, also by `%rip`, and may jump, call and return);
   what is left of it: unloading by reference count instead of a
   stack check.
5. Text ownership shared with DTrace fbt, kinst and sdt, the sdt probe
   sites of a changed function in the patch module, and probes that
   come back by themselves when a patch goes, also those fbt left out
   when it was loaded under the patch (done: 4.10).
6. Atomic replace (a cumulative patch replaces all earlier ones), shadow
   variables for new data, freed with their objects when the patch
   asks, in a table that grows and shrinks with their number, also
   for objects inside other memory and for pages, and the new members of
   a structure as such variables (done: 4.6, 4.7);
   what is left: objects a subsystem keeps and hands out again
   without freeing them.
7. Functions of modules as targets (done: 4.8); arm64 (done: 4.13; what
   is left: a machine that is not QEMU).
8. NMIs and machine checks held back while a switch is made (done:
   4.11); what is left: both on real hardware (hwpmc(4) sampling, a
   processor's own machine checks).

## 8. How it is tested

- `python3 -m unittest discover -s tests`: the tool, the module format
  (also against the upstream `buildpatch(8)`), the x86 decoder against
  llvm-objdump; `tests/test_modules.py` builds a module the way the
  kernel's make does (objects in a directory of their own, global
  symbols made local, file symbols stripped) and patches it;
  `tests/test_units.py` takes the error paths one by one
  (99% of the lines of `kpb/` run in the suite), `tests/test_bmeta.py`
  builds from meta files (hand-written, those of a real bmake, and
  those a bmake with filemon(4) wrote on FreeBSD),
  `tests/fuzz/` feeds damaged objects, kernel images, modules, diffs
  and meta files to every reader and to the command line: each must
  end in one of the tool's own one-line errors. It also compiles C
  code of `kernel/` on the host with AddressSanitizer and
  UndefinedBehaviorSanitizer and runs it on random input: the shadow
  variables (4.7) under random operations, with readers and frees on
  other CPUs in the middle of a step (`test_fuzz_shadow.py`), and
  `livepatch_stale()` (4.12) on random stacks against the three
  arguments worked out on their own (`test_fuzz_stale.py`), and
  `livepatch_entry_framed()` of both architectures on random functions
  whose ways are known and that jump to each other
  (`test_fuzz_frames.py`), and the code that writes static
  data (4.14) in random switches of sets whose data something else writes
  to as well (`test_fuzz_data.py`); each also builds the code with
  known mistakes put in and must find them.
- `tools/vmtest/run-cycle.sh --overlay`: applies `kernel/` to a stock
  tree, builds `LIVEPATCH-MINI`, a patch, and runs a script in QEMU:
  - `tests/realkernel/hostname.vm`: enable, observe, disable, unload;
  - `tests/realkernel/nanosleep.vm`: enabling fails with `EBUSY` while
    a thread sleeps in the old function and succeeds once it is gone;
    the new code returns `EDOM` and writes a kernel static with an
    immediate store; unloading is refused while enabled;
  - `tests/realkernel/callout.vm`: a patch for `loadav()`, a callout
    that sets itself again, is disabled and unloaded while the callout
    is pending, and the callout still runs (section 2);
  - `tests/realkernel/veto.vm`: a module in the patch refuses the
    unload that `kernel/` had agreed to, when it is asked and when it is
    told; the set can be enabled again after both. When the second of
    two modules refuses and the first is gone, it cannot, the console
    says why, and loaded again it works (section 6);
  - `tests/realkernel/stress.vm` on `LIVEPATCH-DEBUG` (`WITNESS`,
    `INVARIANTS`) with `SMP=4`: 200 switches while two processes read the
    patched sysctl, then 30 load-enable-disable-unload cycles; no report
    of the debug kernel may name `kern_livepatch.c`;
  - `tests/realkernel/shadow.vm`: a patch counts the reads of a jail's
    host name in a shadow variable of its prison (two jails count
    apart; a removed jail leaves its variable); the `post_unpatch` hook
    of `shadow-hooks.c` (the text of `hooks-template --shadow`) frees
    them, and nothing stays allocated;
  - `tests/realkernel/follow.vm`: the same patch with the template's
    `pre_patch` hook, which has the variables followed: the variable
    of a jail goes when the jail does, 40 jails that come and go leave
    none; then a destructor (`follow-hooks.c`) that names the prison
    it sees freed and the count in its variable, and whose module is
    unloaded after a cumulative patch took its set's place: the id is
    followed no longer, and a jail removed afterwards leaves its
    variable to the new set; in between, three threads at once with
    40000 objects each and a variable for every one, for which the
    table gets its 65536 chains, half freed with their objects and
    half with `free_all`, after which it has 1024 again and the
    tables done with are freed;
  - `tests/realkernel/methods.vm`: patches that give drivers other methods
    (4.14). Two classes of the test module, one inheriting from the other,
    gain a method and lose one: both see the change at once, though they
    have kept what they found before; 100 switches while three threads look
    for the methods all the time, 20 thread by thread; a thread that
    sleeps with an entry of the patch's table in hand keeps the patch from
    being unloaded; the module goes and comes under the enabled set. And
    a method is taken from the class of PCI buses, a table of the kernel
    whose class others inherit from;
  - `tests/realkernel/keep.vm`: patches that add members to a structure,
    built with `--keep-layout` (4.7). Five objects of the test module,
    in its data, inside others, in an array and from a zone, begin with
    zeros, keep what the new code puts into the members, and lose it with
    their memory, when they are freed or the module goes; a cumulative
    patch with one member more finds the values of the first; 100
    switches with all threads at once and 40 thread by thread under a
    loop that frees the objects and makes them again leave nothing
    behind. For `struct loginclass` of the kernel a callback sets the new
    member of an object that is there;
  - `tests/realkernel/replace.vm`: a cumulative patch takes the place of
    two enabled sets (one function redirected anew with its shadow
    variable taken over, one given back its code), the replaced modules
    unload, a plain set cannot take a function the cumulative set has;
    then 60 enable-replace-disable rounds while two processes read the
    patched sysctl;
  - `tests/realkernel/replace-set.vm`: the same cumulative patch built
    with `--replace-set`: it takes the place of the set it names and
    leaves another enabled set alone; a set it does not name keeps a
    function they both change (`EBUSY`); with the named set disabled
    or unloaded it is enabled like a plain one;
  - `tests/realkernel/state.vm`: two cumulative patches whose hooks set
    the limit of processes per user and keep the old value, the state
    `proc_limit` in version 1 and in version 2. A cumulative patch that
    does not know the state, one with an older version and a plain patch
    that has it too are refused; the second takes it over thread by
    thread, leaves it alone when that is turned back, and gives back the
    value from before the first, whose module is gone by then;
  - `tests/realkernel/sysctl.vm`: a patch that adds a node and a tunable
    (`new-sysctl.patch`). They are there while the patch is loaded, the
    new code reads the value, `kenv` sets it before the load; the same
    patch under a second name leaves the first one's sysctl alone, and
    the sysctl goes with the first;
  - `tests/realkernel/module.vm`: a patch for `cc_dctcp.ko`, a module
    the test kernels are built with (a static sysctl handler that
    reads and writes a per-vnet variable of the module): loaded and
    enabled before the module, it patches the module when that comes;
    the new code runs and writes the module's variable; the module
    goes and comes again, with the set enabled and disabled; a second
    patch with a function of the module and one of the kernel in one
    set (`module-kernel.patch`) switches both, and its kernel part
    stays in effect without the module; another module under the
    name of the first (`cc_htcp.ko`) and the patch do not load
    together, in either order;
  - `tests/realkernel/twomodules.vm`: `kpbmod.ko`, a test module of
    two source files that `run-cycle.sh` puts into the tree
    (`tests/realkernel/kpbmod`); each file has a static variable, a
    static function and a static sysctl handler of the same names, and
    the second calls a global of the first that the build made local.
    A patch for the second file's handler is bound to the second
    symbol of that name, and its new code reads and calls that file's
    statics; a patch for the first file's handler and for a function
    of `cc_dctcp.ko` is one set with records for two modules, loaded
    and enabled before either: each half works when its module comes,
    stays when the other goes, and one switch takes the set out of
    both. `kpbuse.ko` (`tests/realkernel/kpbuse`) takes a function from
    `kpbmod.ko`, and a patch for it reads a variable of that module
    that it had nothing to do with: with both loaded, after both have
    gone and come back, and with the other one there first;
  - `tests/realkernel/extmod.vm`: `kpbext.ko`, a test module of two
    source files with the same static names
    (`tests/realkernel/extmod`), which `run-cycle.sh` builds outside
    the kernel build as a port would: a copy of the directory, its
    own make with `SYSDIR`, no debug information and so no
    `kpbext.ko.full`. The patch (`build --module-dir`) changes the
    second file's handler: it is bound to the second symbol of that
    name and reads and calls that file's statics, which only the
    objects next to the module could tell; the module goes and comes
    back patched, and the patch loaded first waits for it. A second
    patch module is made from a diff for that file and one for
    `kern_mib.c` of the tree (`--kernel-patch`), which adds a function
    that the new code of both calls: the kernel's function is switched
    at once and the module's when the module comes, one write to
    `enable` takes both back, and the kernel's half stays when the
    module goes;
  - `tests/realkernel/busy.vm`: a write to a sysctl of `kpbmod.ko`
    keeps its thread asleep in a function of the module until the
    script lets it go.  With the thread in the old function the set
    that changes it is not enabled; with a thread in the set's new
    code (code of the patch module) a cumulative patch does not
    replace the set and the set is not disabled: `EBUSY` each time,
    the console names the thread and the function or the patch
    module, and nothing has changed, a function that only the
    cumulative patch has included.  With more attempts
    (`kern.patch.transition_tries`) the same replace waits and goes
    through once the thread has left. On arm64 a thread asleep in an
    instruction that is not in its function (4.13) refuses the enable
    and the disable as well;
  - `tests/realkernel/cold.vm`: a function of `kpbmod.ko` in two parts, as
    gcc makes them (section 2), written by hand (`kpbmod_cold.c`). With a
    thread asleep below the second part the set is not enabled, and the
    console names `kpbmod_cold.cold`; a switch thread by thread waits for
    it, also when a disable is turned round over it;
  - `tests/realkernel/stale.vm` (4.12): the other half. A write to a
    sysctl of `kpbmod.ko` calls a function of the module and then
    sleeps in another one whose buffer, never written, lies over the
    return address that the first one's call left (the module clears
    the stack first, and makes the sleeper again when an interrupt
    wrote there before it slept: `debug.kpbmod.stale_again`). `procstat -kk` does
    not show the first function; with `kern.patch.unwind=0` the set
    that changes it is refused as busy all the same, and with the
    frame pointers followed it is enabled and `kern.patch.stale`
    counts the word. The same for the way back, with a second sleeper
    that has run the new code: an address of the patch module on its
    stack no longer keeps the set from being disabled or the module
    from being unloaded. Then two sleepers that the frames alone
    (`kern.patch.unwind=1`) do not get past: one whose call was made
    through a pointer, one with the words of a saved context in its
    buffer (the module writes them); with the code that called looked
    up as well (`2`) the set is switched past both. Last a sleeper
    of that second kind that has called a function of the kernel
    (`priv_check_cred()`), with a patch for the kernel and none for
    the test module loaded: the calling code is in a module that no
    patch changes, and the set is switched past it as well. And one
    that sleeps under a frame whose saved frame pointer is -8, as a
    program's `%rbp` may be in the outermost frame of a thread, with a
    return address into the changed function above it: the chain ends
    there without a read outside the stack, the word counts as a
    thread inside with `unwind` 1 and 2, and the set is enabled once the
    sleeper is gone (before 2026-12-19 the scan read address 0). Then
    functions written by hand that test something before they make their
    frame: the set is switched past a sleeper whose call was one of such
    a function (`unwind` 1), and past one that sleeps below one after a
    call through a pointer (`2`); while such a call is under way, it is
    refused. The same with functions that jump to another one before they
    make a frame;
  - `tests/realkernel/objhooks.vm`: a patch for `kpbmod.ko` and
    `cc_dctcp.ko` with hooks for the first, which count their calls:
    none while that module is absent or the other one comes; `coming`
    after the module's load under the enabled set, with its function
    redirected first, and after an enable with the module loaded;
    `going` before the unload under the enabled set and after a
    disable; neither under a disabled set, nor when a cumulative set
    replaces theirs. Then a patch for the same modules, switched thread
    by thread, with all four hooks for both: a check that refuses keeps
    the set from being enabled, and the module out under the enabled
    set, and the one that had said yes is told, as both are when an
    enable is turned round;
  - `tests/realkernel/data.vm`: patches that change static data (4.14):
    a function in a table and a limit in `kpbmod.ko`, switched on and off
    100 times; data that holds something else keeps the set from being
    enabled, and data written to under the enabled set stays; a set of
    data alone takes the place of another; a thread that has taken the
    new function from the table keeps the patch loaded; a module that
    comes under the enabled set; a switch thread by thread; a vnode
    operation of UFS, which the tables of FFS have from it, 50 times
    under the file system that the system runs from;
  - `tests/realkernel/vars.vm`: patches that add variables of
    `DPCPU_DEFINE()` and `VNET_DEFINE()` to `ip_input()` and to
    `kpbmod.ko`, which have such variables already. Each CPU and each
    network stack begins with the first values, a stack made before the
    patch was loaded and one made after it; what one counts the others do
    not have; a patch that finds no room for its per-CPU variables is not
    loaded; the room comes back with the unload, ten times;
  - `tests/realkernel/own.vm`: a patch for a function of `kpbmod.ko` that
    shows the module's linker file and counts two of its linker sets, one
    of which the kernel has too. The new code sees what the old one saw,
    also after the module has gone and come back and when the patch was
    there first. A second patch brings a sysctl and counts those of the
    kernel in a function of the kernel;
  - `tests/realkernel/perthread.vm`: the patches of `busy.vm` built
    with `--per-thread`. With a thread asleep in the old function the
    enable returns and the switch stays open: other threads run the
    new code, the sleeper the old, `kern.patch.transition` names it,
    no other set is switched, the patch and its module do not go; the
    switch completes by itself when the thread leaves. A disable over
    a thread in the new code is turned round and ends as enabled; a
    cumulative patch replaces a set thread by thread; an enable is
    turned round and ends as not enabled; a module the patch changes
    cannot be loaded during the switch; a `sleep 300` in the way of
    an enable and then of the disable is woken on request, sleeps on
    in the other code, and both switches complete with it still
    there; a function of the test module with a jump that a sysctl
    points into its first instructions is switched with all threads
    at once, both ways, and thread by thread with the jump back
    where it was. Then the hostname patch is
    switched 120 times under four reading loops (every read is the old
    or the new name; a disable, and on `LIVEPATCH-NOP` the enable
    too, leaves the breakpoints of its write without a stop at the
    entry for half a second, and the loops meet them), and the patch
    of `nanosleep.vm` is enabled while
    a `sleep 300` sleeps in the function (a new `sleep` runs the new
    code at once, and two seconds of scans stop no CPU) and switched
    80 times among four loops of short sleeps; last, a patch for
    three functions whose first instructions read memory (the running
    thread through `%gs`, a field of an argument, a global variable
    by `%rip`) is switched over a sleeper both ways, and the threads
    that run those instructions in the stubs meanwhile get the
    functions' own answers; the same for seven functions of the test
    module that are written by hand and start with a test of a byte,
    jumps on a condition of both lengths, a store of 16 bits and a
    locked count of a global behind a jump, with a frame and a `nop`
    of twelve bytes before a loop, with `rdtsc` and `lfence`, with
    a `push` of an immediate, `pause` and `bswap`, and with a test of
    a bit and a `setb` of what it found (`kpbmod_entry.c`), each
    called through its stub, the first three and the last both ways;
    and for four that start with a call behind the frame, with a call,
    with a return and with a jump (`kpbmod_call.c`): threads asleep in
    what the first two called, before the switch or from a stub, keep
    it open, and their stacks name the functions; nothing stays
    allocated and no thread is left. The parts that arm64 runs too
    are scripts of their own, `perthread-module.vm` (the switches with a sleeper) and
    `perthread-kernel.vm`;
  - `tests/realkernel/perthread-arm64.vm` (4.13): a set without room
    for veneers and one with it replace each other for the same
    function of a module, both ways, and the function has its own code
    back after either; a set built without `--per-thread`, but with the
    room, is replaced thread by thread; the veneers are counted, and go
    and come with the module;
  - `tests/realkernel/nop.vm`, for `LIVEPATCH-NOP` (a kernel built
    with `-fpatchable-function-entry=5`; not part of the suite): a
    whole switch of a function nobody is in reads fewer stacks with
    the CPUs stopped than a quarter of the threads (4 of 83 in the
    first run), and its start, both ways, stops no CPU and writes the
    entries a breakpoint first (`kern.patch.pokes`), unless
    `kern.patch.transition_poke` is 0; the start of one over a sleeper
    and two seconds of its scans stop nothing; then all of
    `perthread.vm`;
  - `tests/realkernel/dtrace.vm` (4.10), with the guest's `dtrace` and
    the DTrace modules the `LIVEPATCH-*` configs build: a patch is
    refused over an enabled kinst probe at the entry of its function
    (at the load) and over an fbt probe enabled after the load (at the
    enable); with the patch enabled first a kinst probe at the entry
    is not made, an fbt probe is enabled and neither written nor
    fired, the patched function keeps working and the patch can be
    disabled under the probe; fbt loaded under the patch has no probe
    for the function and notes it (`kern.text_left`, forgotten when fbt
    is unloaded), and makes it once the patch is gone, without a new
    load, as kinst does; the note of a module's function goes with the
    module; the
    same two orders for an sdt tracepoint at the entry of
    `cache_purge()`; `kern.text_claims` follows the enabled entries
    and `kern.text_refusals` counts each write kept out; an fbt and an
    sdt probe enabled over a patched entry fire in the function's own
    code once the set is disabled under them (`kern.text_deferred`);
    the sdt probe of `cache_purge()` fires in its new code; a probe of
    `priv_check_cred()`, whose sites are in its middle, that is enabled
    before the patch fires in the new code after the stop that enables
    the set (`kern.patch.probe_sites`), one enabled after it does too,
    and the patch is unloaded under an enabled probe. An unload that
    `kernel/` refuses leaves these sites to sdt; one that a module of
    the patch refuses later has the site that is on turned off, and the
    set works without them (4.5). A patch for the
    test module carries the sites of two probes the module defines,
    one of them with its only site in the bytes of the patch's jump:
    they fire in the new code whether the probe or the patch comes
    first, sdt's writes are followed (`kern.patch.probe_follows`), the
    module is refused its unload while its probe is on and goes and
    comes with the patch enabled when it is off, and its new probes
    fire in the new code too. A thread asleep in a page fault of a
    function (`debug.kpbmod.fault`) keeps the set from being enabled,
    and one in the new code from being disabled, without a probe and
    with one of kinst on the instruction that faults, when the thread
    is in kinst's copy (then the unload is tried too);
    `kern.text_copies` is 0 again once kinst is gone. On
    `LIVEPATCH-NOP` the jump takes the nop only, and the script
    expects the probes behind it to work;
  - `tests/realkernel/nmi.vm` (4.11): QEMU sends every CPU of the
    guest NMIs, 400 a second (`@nmi` of `vm.py`: `inject-nmi` over
    QMP), and the test module takes them (`debug.kpbmod.nmi`) and
    counts them in a function of its own. A set is switched 300 times
    under them: some NMIs fall into a stop, are put off and come
    again (187 of them in the first run, each sent again). Then the
    function the handler counts in is patched and switched 100 times
    each way under the NMIs: its new code and its old code both count
    (8353 and 7930 in the first run), and after the patch is disabled
    only the old. Without the module's handler the guest stopped
    answering at this rate, with no live patch in it too
    (`UPSTREAM.md`);
  - `tests/realkernel/mce.vm` (4.11): QEMU sends the CPUs of the
    guest machine checks, one after the other, 200 a second (`@mce` of
    `vm.py`: the monitor's `mce` command): an uncorrected error whose
    reporting is not enabled, which the kernel's handler returns from,
    leaving the record in the bank for the next scan. A set is
    switched 2000 times under them: some fall into a stop, are put off
    and handled after it (41 of 631 in one run). Then
    `mca_scan()`, which the handler runs, is patched so that its new
    code clears such a record, and switched 500 times each way under
    the machine checks: with the set enabled a scan of the banks
    finds nothing, with it disabled the records are there again.
    A machine check must not come to a CPU that is still in the
    handler of the one before (QEMU resets the guest, as a processor
    shuts down), and QEMU's handling of its translated code made that
    happen: `VM.settle()` of `vm.py` and `UPSTREAM.md` say how the
    test keeps clear of it;
  - `tests/realkernel/nmi-bodies.vm` (4.11): a diff against FreeBSD's own
    `trap()`, `nmi_handle_intr()` and `mca_intr()` that makes them count.
    Page faults, NMIs and machine checks run the new code; the set is
    switched 100 times each way under 400 NMIs a second while programs
    start and fault all the time, 200 times under machine checks, and
    built with `--per-thread` 50 times more; once it is disabled the
    counters stand still;
  - `tests/realkernel/preload.vm`: the boot loader loads the patch,
    alone and enabled by `sysctl.conf` (the module comes later), and
    together with its module, next to one for another kernel, which stays
    out while the boot goes on;
  - `--suite` (`tests/realkernel/suite.vm`): all of them in one run of the VM
    (one boot, then two more for `preload.vm`); also
    on `LIVEPATCH-GENERIC` (`GENERIC`: every driver, DTrace hooks);
  - `tests/fuzz/fuzz.vm` on `LIVEPATCH-DEBUG`: 300 damaged copies
    of each of nine modules, one of them the patch for `cc_dctcp.ko`
    with its list of modules, tried with the module loaded before it
    and after it, one a patch that is switched thread by thread (4.9),
    one with SDT probe sites in its code, one with those of probes
    that a module defines, one that switches a function of a module
    thread by thread, one that changes static data of a module and one that
    gives a class there other methods, these four tried twice as well
    (`tests/fuzz/fuzzmod.py`: record fields, counters, build-id, the
    relocations and symbols of the records, the symbol of the room for
    stubs, strings; the file stays a well-formed object, so the checks
    of `kernel/` are tested and not the stock linker's trust in section
    headers). Each is given to `kldload`. One that differs only in
    ignored fields must work when enabled (a set whose flag for 4.9
    is among them, either way); one whose replacement or hook
    no longer points to the start of a function must be refused; one
    whose hook takes its address from the module must be refused when
    the module is loaded, and must keep the module out when it is
    loaded first; any
    other may load, has its sysctls read and is unloaded. No panic, no
    report naming `kern_livepatch.c`, nothing left loaded, malloc type
    `livepatch` back to 0, and the undamaged modules still work.

Results are logged in `UPSTREAM.md`.

## 9. License and upstreaming

`kernel/` is under the BSD 2-Clause license (`kernel/LICENSE`), the
license the FreeBSD license guide asks for in new contributions; the rest
of the repository stays BSD 3-Clause (`LICENSE`). The files follow the
guide's template for new files:

```
/*
 * Copyright (c) 2026 Vladyslav V. Prodan
 *
 * SPDX-License-Identifier: BSD-2-Clause
 */
```

That is the SPDX identifier `BSD-2-Clause` (not the obsolete
`BSD-2-Clause-FreeBSD`), no "All rights reserved", and no full license
text in each file (SPDX-only marking is the preferred form; in the
FreeBSD tree the text lives in the top-level license directory, here in
`kernel/LICENSE`). The repository's own header (author, version, credit)
is a separate comment below it, so it can be dropped when the files are
submitted. The changes to `link_elf_obj.c` and `elf_common.h` (both
BSD-2-Clause) are contributed under those files' terms, without a
copyright line of their own, as the guide expects for small changes to
existing files. Nothing here is
posted upstream on the owner's behalf; drafts for discussion with the
author of the GSoC work are prepared separately.
