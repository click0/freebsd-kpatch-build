# Upstream tracking

The kernel live-patching work by **Federico Angelilli** evolves in public.
This file records which upstream state this repository was last checked
against. `tools/check-upstream.sh` compares it with the current state; a
weekly CI job opens an issue when something moves, and each change gets a
written analysis below.

## Tracked references

The machine-readable copy is [`upstream.lock`](upstream.lock).

| Reference | Value | Meaning |
|---|---|---|
| `fedang/freebsd-src` `gsoc-livepatch` | `4754573dd974` (2026-10-29) | latest work: per-task consistency (WIP) |
| `fedang/freebsd-src` `kpatch-backup` | `ff759c7605d1` (2026-09-08) | code of D59491 |
| `fedang/freebsd-src` `link-elf` | `bb501e5f8aba` (2026-10-06) | "linker: Harden checks for ELFs" |
| `fedang/freebsd-src` `link-set` | `0c9650ba35a3` (2026-10-29) | `linker_set.9`, cleanup of linker-set macros |
| `fedang/freebsd-src` `manpages` | `be76e5c2876c` (2026-10-29) | `smp_rendezvous.9` |
| Phabricator D59491 | Diff 186144, "Needs Review" | review of the subsystem |

Tests fetch upstream files at `gsoc-livepatch@4754573dd974`
(`tests/fetch_upstream.sh`). When the interface changes (`buildpatch.h`,
`sys/kpatch.h`, `SHN_FREEBSD_KPATCH`), bump the pin there and in
`upstream.lock` together with the code.

## Log

### 2026-12-04: initial review

Full review in [ANALYSIS.md](ANALYSIS.md). Compatibility: `kpatch-build`
0.1.0 generates metadata for the `buildpatch.h` interface of
`gsoc-livepatch@4754573dd974` and has been checked against the
`buildpatch(8)` from that commit.
