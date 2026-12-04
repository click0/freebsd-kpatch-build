# Roadmap

Idea and kernel subsystem: Federico Angelilli. Items marked *(kernel)* depend
on the kernel side and are tracked, not implemented, here.

## Next

- [ ] Run on a real FreeBSD amd64 kernel (bhyve VM) built from the
      `gsoc-livepatch` branch: build, load, enable, disable, unload; record
      the result in this file.
- [ ] Measure how many kernel functions fail the `push %rbp` rule with and
      without `-enable-shrink-wrap=false` (`kpatch-build kernel-info` over
      all `STT_FUNC` symbols).
- [ ] Send findings C1–C5 of `docs/ANALYSIS.md` upstream with patches;
      offer A1/B3 (`-fpatchable-function-entry=5`) as a design proposal.
- [ ] Read compile commands from META_MODE `.meta` files when present
      (exact commands, no dependence on file timestamps).
- [ ] Detect `__LINE__`-only differences (kernels with `WITNESS` or
      `INVARIANTS`) and report them separately.

## Later

- [ ] Callback templates and shadow-variable helpers (state that a fix needs
      to add without touching existing structures).
- [ ] Patches for kernel modules (`.ko`) *(kernel: only the `kernel`
      object is a supported target today)*.
- [ ] Cumulative patches that replace a previous set atomically *(kernel)*.
- [ ] arm64 *(kernel)*.
- [ ] Integration with release builds: keep the kernel build directory of
      every published kernel, publish patches as release assets next to it.
- [ ] FreeBSD port (`sysutils/kpatch-build`).

## Kernel-side items worth tracking

From `docs/ANALYSIS.md`, in priority order: single-instruction patch site
(A1, B3), FRED entry and lock-free lookup (B1, B2), unload safety (A2, B7),
FBT/kinst coordination (A3), migration points for all threads (B4).
