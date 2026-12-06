# Draft: note to the author about B10

**Status: draft, not sent.** The owner decides whether and when it is
sent; nobody else sends it or posts it anywhere.

- Finding: [ANALYSIS.md](../ANALYSIS.md), B10 (boot panic at the tip of
  `gsoc-livepatch`, commit `4754573`).
- Still present? `finding:B10` in [upstream.lock](../upstream.lock); the
  weekly `tools/check-upstream.sh` reports when the branch tip no longer
  has it. If it is gone, the note is not needed.
- Before sending: check the commit, the line numbers and the backtrace
  against the current branch tip, and the link to ANALYSIS.md.
- Drafted 2026-12-05.

---

**Subject:** gsoc-livepatch: kernel from 4754573 panics at boot (kthread_add too early)

Hi Federico,

I build live patches for your gsoc-livepatch branch with a small companion
tool (https://github.com/click0/freebsd-kpatch-build), and while testing it
on a real kernel I hit a boot panic at the current tip, 4754573 ("tmp"):

    panic: kthread_add called too soon
    kthread_add() at kthread_add+0x3a8
    kpatch_init() at kpatch_init+0x8f
    mi_startup() at mi_startup+0x1d7

kpatch_init() runs as SYSINIT(kpatch, SI_SUB_KLD, SI_ORDER_ANY) and calls
kthread_add() for the stack walker (kern_kpatch.c, around line 880).
SI_SUB_KLD (0x2000000) comes before SI_SUB_INTRINSIC (0x2200000), where
proc0 is set up, so kthread_add() panics while proc0.p_stats is still NULL
(kern_kthread.c:269). Since kern_kpatch.c is "standard", every kernel
configuration built from the tip is affected, GENERIC included.

Reproduced with MINIMAL-NODEBUG plus FFS and MSDOSFS, cross-built on Linux
with clang 18, booted in QEMU (TCG, 2 CPUs) from a FreeBSD 15.2-STABLE
BASIC-CI image.

What worked for me locally: keep kpatch_init() at SI_SUB_KLD for the
mutex, the cv and the message, and create the thread from a second
SYSINIT at SI_SUB_KTHREAD_INIT (SI_ORDER_ANY). With that the kernel boots
and a small patch (sysctl_hostname) goes through kldload, enable, disable
and kldunload. Creating the thread on first use with kproc_kthread_add()
would work too. Boot then also prints 'Kernel thread "[kpatch]" (pid 0)
exited prematurely', since kpatch_stack_walker() is still a stub, which I
assume you know about.

I also wrote up some other observations from reading D59491 and the
branch (symbol positions counted differently in buildpatch(8) and in
kpatch_resolve(), the int3 path and FRED, unload after disable, and a few
smaller ones), with suggestions:
https://github.com/click0/freebsd-kpatch-build/blob/main/docs/ANALYSIS.md
Happy to send any of them as separate reports or patches if that helps.

Thanks for the project!

Vladyslav Prodan
github.com/click0
