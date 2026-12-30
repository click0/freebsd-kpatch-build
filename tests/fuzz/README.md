# Fuzz tests

Everything `kpatch-build` and its kernel side read comes from outside.
The tests here feed them damaged and random input. Idea of the kernel
live-patching work: Federico Angelilli (FreeBSD GSoC 2026).

## On the host

Part of the ordinary suite (`python3 -m unittest discover -s tests`);
alone, and longer:

```sh
python3 -m unittest discover -s tests/fuzz
KPB_FUZZ_N=3000 KPB_FUZZ_SEED=7 python3 -m unittest discover -s tests/fuzz
```

`KPB_FUZZ_N` is the number of inputs per target (default 300),
`KPB_FUZZ_SEED` the seed (default 1). The inputs are pseudo-random and
repeatable; a failure names the seed and the input number and keeps the
input in a directory it prints.

| File | Target | Must hold |
|---|---|---|
| `test_fuzz_elf.py` | objects, kernel image and patch module, damaged: `ElfFile`, `KernelImage`, `ModuleImage` (with `foo.ko.full`, and by the objects next to a module that has none), `PatchModule`, `finalize`, `diff`, `extract`, the command line | ends in one of the tool's own errors, printed as one line |
| `test_fuzz_a64.py` | the same for arm64, where a module is a linked file: object, kernel image and patch module, damaged; the instructions that are rewritten, on any word | the tool's own errors; nothing but the immediate of an instruction changes |
| `test_fuzz_elfwriter.py` | `ElfWriter` on random objects | what is written reads back the same |
| `test_fuzz_x86.py` | the instruction length decoder on random bytes and random encodings | contiguous instructions of 1 to 15 bytes or `DecodeError`; the lengths of llvm-objdump |
| `test_fuzz_patchmap.py` | line maps of random edits; damaged diffs and sources | the map of `difflib`; nothing but `ValueError` |
| `test_fuzz_bmeta.py` | damaged bmake meta files and `.depend` files | compile commands, or `MetaError` / `BuildError` |
| `test_fuzz_publish.py` | damaged manifests of snapshots (`kpb/snapshot.py`) and lists of patches (`kpb/index.py`) | `SnapshotError` / `IndexFileError`; what is accepted can be checked, selected from and written again |
| `test_fuzz_scripts.py` | random VM scripts for `tools/vmtest/vm.py`; damaged sources for `tools/b10-workaround.sh` | a message, no endless include, no half-done change |
| `test_fuzz_shadow.py` | the shadow variables of `kernel/` (`kern_livepatch.c` with smaller tables, compiled into `shadow-harness.c`) under random operations: variables made, looked up and freed, objects freed, ids followed, allocations that fail without waiting, and at an unlock now and then what another CPU does, a free stopped between its two reads among it | what the model says: no variable lost, kept or freed twice, destructors called once and right, no table freed while a free may read it, no head empty where a variable is; four copies with a known mistake fail |
| `test_fuzz_stale.py` | `livepatch_stale()` of `kernel/` with the two amd64 functions it calls, compiled into `stale-harness.c`, on random stacks: chains of frame pointers that loop, leave the stack or end in any value (-8 among them, as a program's `%rbp` may be), return addresses, contexts saved by interrupts, noise | nothing read outside the stack; the answer of each of the three arguments of docs/DESIGN.md 4.12, worked out by the harness on its own; five copies with a known mistake fail (the first fuzz run found a sum that wrapped in `livepatch_md_frame_up()`) |
| `test_fuzz_frames.py` | `livepatch_framed()` of `kernel/`, which finds the functions that make their frame before they call, with the machine code of amd64 and arm64, compiled into `frames-harness.c`, on random functions of a few instructions whose kinds are known, on random bytes and on what clang makes of functions that test something first | the answer that follows from the instructions; nothing read outside the function; an end on any bytes; ten copies with a known mistake fail |
| `test_fuzz_modid.py` | what tells a module's build: `livepatch_obj_id()` of `kernel/` with the function that `kernel/patches` adds to each module linker for it, compiled into `modid-harness.c`, which loads a module as they do; on modules of both kinds as clang makes them and with changes in their code, data and relocations | the number that `ModuleImage.func_id()` makes from the file; another one for a build that differs in a constant, a call, the order of two fields or the first value of a variable, and the same for one that differs in the text of a string; nothing read outside a section; thirteen copies with a known mistake fail |
| `test_fuzz_data.py` | the functions of `kernel/` that write the static data of a set, compiled into `data-harness.c`, on random data, tables of vnode operations that take from one another and classes of drivers that inherit methods: sets enabled, replaced, only tried and disabled at random, while a sysctl writes to the same bytes, the classes are asked for their methods and a module comes and goes | the memory that the sources of the enabled patch give, with what the sysctl wrote; a set refused exactly when a place does not hold the old value, and then nothing changed or forgotten; no class goes on with a method that its table no longer has; nine copies with a known mistake fail |
| `test_fuzz_macros.py` | the numbers of macros (`kpb/macros.py`): random constant expressions with casts, conditions and characters; sources made of pieces of directives, comments and quotes | the number that clang and gcc make of the same expression, wherever the tool has one; names only, soon |
| `test_fuzz_layout.py` | what the debug information says of structures (`kpb/dwarf.py`, `kpb/layout.py`): random structures with unions, arrays, bit-fields and members without a name, compiled by clang and gcc in DWARF 2 to 5; objects whose debug information is damaged | the sizes and offsets that the compiler gives for `sizeof` and `offsetof`, the same in every version; `DwarfError` or `ElfError`, and no endless walk through types that name each other |
| `test_fuzz_members.py` | `build --keep-layout` (`kpb/members.py`): random programs that use the members a patch adds to a structure, in macros, inline functions, arrays and inside one another, rewritten, compiled and run on the host with a table in place of the kernel's; damaged sources | the program prints what it prints when the structure has the members, the numbers of its lines too; `MemberError`, and soon |
| `test_fuzz_vm.py` | the pieces of the VM run below, checked on the host | mutants are repeatable, stay loadable objects and are sorted into the right kinds; `fuzz-guest.sh` counts right |

`fuzzlib.py` holds what they share: the seed, the mutation of binary
input, `FuzzCase`, which runs a function over generated inputs, and the
build of the C harnesses that run code of `kernel/` on the host, with
AddressSanitizer and UndefinedBehaviorSanitizer when one of the
compilers has their libraries (the first of `$CC`, clang, gcc, cc). A
new reader of the tool gets a target here.

## In a VM: the kernel side

`fuzz.vm` gives damaged copies of nine test modules to `kldload` on a
kernel with `kernel/` of this repository (best a debug kernel); one of
them is a cumulative patch that names the sets it replaces, so
that list is damaged too; another patches a kernel module
(`cc_dctcp.ko`) and has hooks for it, so the list of
target objects, the records that name a module and the list of those
hooks are damaged too.
The copies of that one are tried twice: with the module loaded before
them, and with the module loaded after each of them (`fuzz-guest.sh
DIR SET CHECK MODULE`), which is when the kernel binds the records and
applies the relocations of an already loaded patch. The fourth is built
with `--per-thread`: the symbol of its room for stubs is damaged too,
and its copies that are enabled are switched through stubs. The fifth
changes a function with DTrace SDT probes, so it carries the records of
the probe sites of its new code, which the kernel side reads at the end
of every stop: they are damaged too, and such a copy is enabled, which
makes that stop (without sdt in the kernel: it reads the same records
and trusts them, as the stock linker trusts a module). The sixth, a
patch for the test module `kpbmod.ko`, carries the sites of probes that
the module defines, which are in a set of their own and get a partner
in the module when the two meet; it is tried twice like the third. So is
the seventh, a patch for that module that is switched thread by thread:
on arm64 the kernel writes the ways out of the module's function into
the room for stubs when patch and module meet. The eighth, tried twice as
well, changes static data of that module: its list of places, sizes and
values is damaged. The ninth, tried twice too, gives a class of drivers in
that module a table of other methods, the pointers to which are damaged:

```sh
SRC=$WORK/src-lp SMP=4 tools/vmtest/run-cycle.sh --overlay \
    -k LIVEPATCH-DEBUG -s tests/fuzz/fuzz.vm
```

`run-cycle.sh` builds the modules, has `fuzzmod.py` write the copies
(300 of each; `KPB_FUZZ_N`, `KPB_FUZZ_SEED`) and puts them on the
transfer disk with `fuzz-guest.sh`, which loads them in the guest.

On arm64: `WORK`, `SRC` and `MAKEOBJDIRPREFIX` as in docs/CLOUD-TEST.md
and `--arch arm64` in the place of `-k LIVEPATCH-DEBUG`; the modules are
shared objects there.

`fuzzmod.py` keeps a copy a well-formed object and changes only what the
kernel side itself reads (record fields, counters, build-id, the list of
target objects, the list of replaced sets, the list of hooks for
modules, the relocations and symbols of the record sections, strings,
the records of probe sites but for the probe that one in sdt's set
names): the stock module linker trusts section headers and relocation
offsets of any module. Each copy is of one of four kinds, the first
letter of its file name:

- `e`: differs only in the records of probe sites or in fields the
  kernel side ignores (among them the
  flags of the set: of their two bits with a meaning, a cumulative set
  changes nothing while no other set is enabled, and a set switched
  thread by thread ends up enabled like any other; a patch that names
  the sets it replaces is refused without the first bit, one without
  room for stubs with the second). If it loads, the set is enabled,
  checked and disabled; a switch thread by thread is given ten seconds
  to complete.
- `r`: a replacement function or a hook no longer points to the start of
  a function (a hook for a module only when its list is still read as
  far as its record). It must be refused.
- `k`: a hook takes its address from something of the module the patch
  changes, and nothing else is changed. While that module is not loaded
  the address is 0, which is no hook: the copy must be refused in the
  first run, and in the second it may load but must then keep the
  module out.
- `l`: anything else. Loaded when the kernel takes it, its sysctls are
  read, and it is unloaded; never enabled.

In the second run a copy may also keep the module out (the load of
`cc_dctcp.ko` fails with the kernel's message), except one of kind
`e`, whose target must load and work patched; one of kind `k` that was
loaded must.

No copy may panic the kernel, fail a check, stay loaded or leave memory
behind, and the undamaged modules must still work afterwards. Results
are logged in `docs/UPSTREAM.md`.
