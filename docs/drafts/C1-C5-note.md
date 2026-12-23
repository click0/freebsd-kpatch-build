# Draft: note to the author about buildpatch(8), C1 to C5

**Status: draft, not sent.** The owner decides whether and when it is
sent; nobody else sends it or posts it anywhere.

- Findings: [ANALYSIS.md](../ANALYSIS.md), C1 to C5, and C7 and C8, which
  the runs for this note found (`tools/tools/buildpatch/buildpatch.c`,
  commit `4754573` of `gsoc-livepatch`).
- Still present? `tools/check-upstream.sh` reports when the branch moves;
  then read `buildpatch.c` again before sending.
- The six diffs the note speaks of are not in this repository: they quote
  the author's file, which has no license (C6). The owner has them as
  files.
- Before sending: decide whether the diffs go with it. An AI assistant
  wrote them, and the note says so. Core wrote in the
  [status report](https://www.freebsd.org/status/report-2025-04-2025-06/core/)
  for the second quarter of 2025: "We currently tend to not use it to
  generate code because of license concerns", and that a policy was being
  worked on; no adopted one was found on 2026-12-23.
- B10 is not mentioned in the note; it has [one of its own](B10-note.md).
  The kernel of the QEMU runs had the workaround for it.
- Drafted 2026-12-23.

---

**Subject:** gsoc-livepatch: seven small problems in buildpatch(8), with fixes for six

Hi Federico,

I build live patches for your gsoc-livepatch branch with a small companion
tool (https://github.com/click0/freebsd-kpatch-build). While comparing its
output with that of buildpatch(8) at 4754573 I found a few problems in
buildpatch.c. Each was reproduced with small test modules, on Linux with
elfutils' libelf; number 1 also in QEMU, on a MINIMAL-based kernel of your
branch.

1. Symbol positions are counted differently from the kernel.
   find_kernel_symbol() counts STT_FUNC symbols only (line 180), while
   kpatch_resolve() counts every symbol of that name with a value. With a
   variable of the same name earlier in the symbol table, the kernel gets
   the variable:

     - PATCH_FUNC on map() of vm_map.c (cam_xpt.c has a variable "map"):
       kldload fails with "kpatch: Function map cannot be patched".
     - PATCH_RELOC on the same map(): the module loads without a message,
       and the reference points at the variable. Nothing checks this case.
     - PATCH_RELOC on a static variable: buildpatch never finds it and
       writes -1, so the load fails when the name is not unique, although
       the file was given ("Symbol ifnet_departure_event_tag is
       ambiguous").

   In GENERIC-NODEBUG this concerns 5 of 39345 functions (map and four
   scsi_* functions) and 707 of 29335 static variables.

2. index_map_set() writes past the end of idx_map (lines 273-278): it
   compares with ">" and grows by one slot. An input with more than 1024
   section headers is enough, e.g. built with -ffunction-sections; with
   1113 of them buildpatch aborts.

3. create_kpatch_sets() assumes that the functions of a set stand next to
   each other (lines 785-808). With PATCH_FUNC lines for the sets a, b, a,
   set a gets its first function and the one of b, and its second function
   is in no set.

4. A patch without PATCH_FUNC crashes buildpatch: parse_patch_funcs() is
   called without a .buildpatch.funcs section (line 604).

5. The symbols of the dropped .buildpatch.* sections stay in the output
   as undefined local symbols with their old names, values and sizes
   (lines 1034-1039). The kernel does not mind; it is only untidy.

6. NULL as the source file crashes buildpatch in the messages at lines 546
   and 587, although lines 724 and 901 accept it.

7. add_section_symbol() appends local symbols behind the global ones and
   moves sh_info past them (line 695). The kernel's loader does not look
   at that, but ld.lld refuses such a module as input ("non-local symbol
   (8) found at index < .symtab's sh_info (12)"). The entries that number
   5 leaves unused could hold the section symbols. I have no fix for this
   one.

I have a small diff for each of 1 to 6. With them all the cases above give
the right module, also under AddressSanitizer, and the map() and
ifnet_departure_event_tag modules load and work in QEMU. The diffs were
written with the help of an AI assistant; if you would rather not take
such code, the descriptions should be enough to fix these yourself.

One question about 1: with the diff, a name that still matches several
symbols, or a function that is not in the kernel, stops the build instead
of being left to the load. Is that what you want?

Thanks for the project!

Vladyslav Prodan
github.com/click0
