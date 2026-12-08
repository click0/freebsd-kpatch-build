# Meta files written with filemon(4)

The `.meta` files here are what bmake wrote in meta mode, with
filemon(4), on a FreeBSD host for the two small trees of
`tests/test_bmeta.py`:

- `kernel/`: the tree of the pipeline test (`test_pipeline.fake_tree()`);
- `hdr/`: `header_tree()`, with headers (one behind a `machine` link), a
  header generated in another directory by a subshell, and an object
  compiled after a `cd`.

The trees stood in `/kpbtree` there; the tests put the files into their
own copy of a tree and replace that prefix. They check that the reader
(`kpb/bmeta.py`) takes the records as filemon writes them (`R`, `E`,
`C`, `F`), and that `build` gives the same module from them as from
`make -n`.

Written on FreeBSD 15.2-STABLE (amd64, BASIC-CI image), bmake 20251111,
FreeBSD clang 21.1.8.

`regen.sh` writes them again in a VM; run it after a change to the trees
or to the compiler flags of the tests
(`RealFilemonBuildTest.test_fixtures_are_current` fails then).

Idea of the kernel live-patching work: Federico Angelilli (FreeBSD
GSoC 2026).
