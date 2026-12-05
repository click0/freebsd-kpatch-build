# Changelog

## Unreleased

- `tests/realkernel/KPATCH-MINI`: small kernel config (MINIMAL-NODEBUG
  without modules) for fast build and boot cycles under QEMU without KVM.
- `tools/vmtest/vm.py`: drives a FreeBSD BASIC-CI VM over the serial
  console (login, command scripts with `@expect`/`@expect-rc`/`@reboot`,
  ddb backtrace on panic).
- `tools/cloud-setup.sh`: install `time` and `flex`, which the FreeBSD
  cross-build on Ubuntu needs.
- `docs/CLOUD-TEST.md`: 15.2-STABLE CI image (no 16.0-CURRENT images on
  the mirror), `KPATCH-MINI`, `vm.py`, measured boot time.
- `docs/CLOUD-TEST.md`: step-by-step real-kernel test for a cloud session
  (cross-build with `make.py`, QEMU, BASIC-CI image); `tools/cloud-setup.sh`;
  `tests/realkernel/` with the `KPATCH` kernel config and a smoke-test patch.
- `build --make CMD`: run bmake with FreeBSD's `share/mk` on non-FreeBSD
  hosts.
- `CLAUDE.md` with project rules for AI agents (credits, conventions,
  upstream rules, next steps).
- Credits link the FreeBSD GSoC 2026 project page and Phabricator D59491.
- Phone number removed from file headers (public repository).

## 0.1.0 — 2026-12-04

First public version.

- `kpatch-build build`: full pipeline on a FreeBSD build host. It applies the
  patch, discovers affected objects and their compile commands with
  `make -n`, compiles patched and original sources with function/data
  sections, compares them, extracts the changed code, generates metadata for
  `buildpatch.mk`, and builds the `.ko`. The tree and its timestamps are
  restored afterwards.
- Object comparison with normalized relocations: string literals compared
  by contents, constants by bytes, jump tables by digest, section-relative
  references mapped back to symbols.
- Symbol positions computed with the kernel's own counting rules, always
  passed explicitly (`PATCH_USING_SYMPOS`).
- Pre-flight checks: build-id, compiler identity, target size and prologue,
  `kpatch_*` protection, refusal of data/linker-set/assembly changes,
  warnings for SYSINIT callbacks and unresolved externals.
- `diff`, `extract` and `kernel-info` subcommands for debugging.
- Tests against a synthetic kernel and the upstream `buildpatch(8)`, with an
  emulation of the kernel's resolution of the result.
- `docs/ANALYSIS.md`: review of D59491 and branch `gsoc-livepatch` (author of
  the kernel work and of the idea: Federico Angelilli).
