# Draft: FreeBSD bug report about virtio_p9fs

**Status: sent.** The owner filed it on 2026-12-30 as
[bug 302730](https://bugs.freebsd.org/bugzilla/show_bug.cgi?id=302730), with
the text below word for word. Answers there are the owner's to give; nobody
else posts anything on their behalf.

- Where: <https://bugs.freebsd.org/bugzilla/enter_bug.cgi?product=Base%20System>
- Fields: Component `kern`; Version `15.2-RELEASE`; Hardware `Any`;
  OS `Any`; Severity `Affects Some People`; Keywords `crash`;
  See Also `295453`.
- Summary field: `virtio_p9fs: kldunload panics 15.2, 14.5 and 14.4; the fix in main (3fe5069ce2bf) was not merged`
- Done when? The report asks for a merge of two commits of `main`: look
  whether
  [stable/15](https://cgit.freebsd.org/src/log/sys/dev/virtio/p9fs/virtio_p9fs.c?h=stable/15)
  has "virtio_p9fs: Fix kernel panic on module unload" by now. On
  2026-12-30 it had not, `stable/14` neither, and no report of it was
  found in Bugzilla ([295453](https://bugs.freebsd.org/bugzilla/show_bug.cgi?id=295453)
  is the nearest one).
- An AI assistant made the runs and wrote the text; the report does not
  say so.
- The runs: official BASIC-CI images, checked against their
  `CHECKSUM.SHA256`; the 14.3 kernel from `update.freebsd.org`, checked
  against the signed list of the release (the archive of old images could
  not be reached). Lines that QEMU itself printed are left out.
- Drafted 2026-12-30.

The text for the Description field:

```text
Unloading virtio_p9fs panics the kernel. No 9P device and no mount are
needed: "kldload virtio_p9fs; kldunload virtio_p9fs" is enough. The kernel
is an unmodified GENERIC from the official release images.

main has the fix since 2026-05-07 (3fe5069ce2bf and 1ed2ef42e017, both
"MFC after: 1 week"), but neither commit is in stable/15 or stable/14, so
15.2, 14.5 and 14.4 all have the panic. Please merge them.

  15.2-RELEASE   panics (5 of 5 runs)
  15.1-RELEASE   has the same code (not run)
  14.5-RELEASE   panics (2 of 2 runs)
  14.4-RELEASE   panics (2 of 2 runs)
  14.3-RELEASE   not affected: it has no virtio_p9fs and no p9fs module


1. How to repeat, FreeBSD 15.2-RELEASE
======================================

Image: FreeBSD-15.2-RELEASE-amd64-BASIC-CI-ufs.raw.xz from
https://download.freebsd.org/releases/CI-IMAGES/15.2-RELEASE/amd64/Latest/

  qemu-system-x86_64 -m 2048 -smp 2 -nographic -snapshot -nic none \
      -drive file=FreeBSD-15.2-RELEASE-amd64-BASIC-CI-ufs.raw,format=raw,if=virtio

Log in as root, then:

  kldload virtio_p9fs
  kldunload virtio_p9fs

Console output (note that vmstat -z shows the fid, req and buf zones twice
after a single kldload):

root@freebsd:~ # freebsd-version -ku
15.2-RELEASE
15.2-RELEASE
root@freebsd:~ # uname -a
FreeBSD freebsd 15.2-RELEASE FreeBSD 15.2-RELEASE releng/15.2-n286809-188a89823921 GENERIC amd64
root@freebsd:~ # kldload virtio_p9fs
root@freebsd:~ # kldstat
Id Refs Address                Size Name
 1   11 0xffffffff80200000  215df70 kernel
 2    1 0xffffffff82a18000     3220 intpm.ko
 3    1 0xffffffff82a1c000     2178 smbus.ko
 4    1 0xffffffff82a1f000     2510 virtio_p9fs.ko
 5    1 0xffffffff82a22000     b888 p9fs.ko
root@freebsd:~ # vmstat -z | egrep 'ITEM|p9fs'
ITEM                   SIZE   LIMIT     USED     FREE      REQ FAIL SLEEP XDOM
p9fs pbuf zone:        2400,     32,       0,       0,       0,   0,   0,   0
p9fs node zone:         312,      0,       0,       0,       0,   0,   0,   0
p9fs getattr zone:      160,      0,       0,       0,       0,   0,   0,   0
p9fs setattr zone:       56,      0,       0,       0,       0,   0,   0,   0
p9fs io_buffer zone:   8192,      0,       0,       0,       0,   0,   0,   0
p9fs fid zone:           56,      0,       0,       0,       0,   0,   0,   0
p9fs req zone:           16,      0,       0,       0,       0,   0,   0,   0
p9fs buf zone:         8224,      0,       0,       0,       0,   0,   0,   0
p9fs fid zone:           56,      0,       0,       0,       0,   0,   0,   0
p9fs req zone:           16,      0,       0,       0,       0,   0,   0,   0
p9fs buf zone:         8224,      0,       0,       0,       0,   0,   0,   0
root@freebsd:~ # kldunload virtio_p9fs

Fatal trap 12: page fault while in kernel mode
cpuid = 0; apic id = 00
fault virtual address	= 0x488
fault code		= supervisor read data, page not present
instruction pointer	= 0x20:0xffffffff80bb6ec9
stack pointer	        = 0x28:0xfffffe0053f97b90
frame pointer	        = 0x28:0xfffffe0053f97c20
processor eflags	= interrupt enabled, IOPL = 0
current thread		= 1205/100111 (kldunload/kldunload)
rdi: fffff8004106fd18 rsi: 0000000000000004 rdx: 0000000000000000
rcx: fffff8004106fd00  r8: 0000000000000018  r9: 0000000000000001
rax: 0000000000000000 rbx: fffff8004106fe80 rbp: fffffe0053f97c20
r10: fffff80003ea3c80 r11: fffff80003af8180 r12: 0000000000000000
r13: fffff80002e3a000 r14: fffffe0053f97be0 r15: fffff8004106fd18
panic: page fault
cpuid = 0
time = 1798640179
KDB: stack backtrace:
#0 0xffffffff80c2ef05 at kdb_backtrace+0x75
#1 0xffffffff80bdd049 at vpanic+0x149
#2 0xffffffff80bdcef3 at panic+0x43
#3 0xffffffff81127d18 at trap_pfault+0x3a8
#4 0xffffffff810faea8 at calltrap+0x8
#5 0xffffffff80fa0fcf at bucket_cache_reclaim_domain+0x3df
#6 0xffffffff80f9b3a5 at zone_dtor+0x295
#7 0xffffffff80f9c0e0 at zone_free_item+0x80
#8 0xffffffff80f9bcb9 at uma_zdestroy+0x59
#9 0xffffffff82a22990 at p9_destroy_zones+0x10
#10 0xffffffff82a1f02e at vt9p_modevent+0x2e
#11 0xffffffff80bb60d9 at module_unload+0x39
#12 0xffffffff80ba659f at linker_file_unload+0x22f
#13 0xffffffff80ba7dc1 at kern_kldunload+0x161
#14 0xffffffff81128576 at amd64_syscall+0x136
#15 0xffffffff810fb79b at fast_syscall_common+0xf8
Uptime: 50s
Dumping 132 out of 2011 MB:..13%..25%..37%..49%..61%..73%..85%..97%
Dump complete
Automatic reboot in 15 seconds - press a key on the console to abort
Rebooting...

With a virtio-9p device in the machine the module is loaded at boot, and
"kldunload virtio_p9fs" panics the same way after a mount and umount that
work.


2. FreeBSD 14
=============

14.3-RELEASE is not affected. p9fs came to stable/14 on 2025-07-04
(615fba7c6b39), after releng/14.3 was branched. Output with the
14.3-RELEASE-p16 GENERIC kernel and its modules as freebsd-update
distributes them (in /boot/k143; the userland is the one of the 14.4
image), on a machine that has a virtio-9p device:

root@freebsd:~ # uname -a
FreeBSD freebsd 14.3-RELEASE-p16 FreeBSD 14.3-RELEASE-p16 #0 -dirty: Tue Jun 30 11:19:56 UTC 2026     root@amd64-builder.daemonology.net:/usr/obj/usr/src/amd64.amd64/sys/GENERIC amd64
root@freebsd:~ # sysctl kern.osreldate kern.bootfile
kern.osreldate: 1403000
kern.bootfile: /boot/k143/kernel
root@freebsd:~ # ls /boot/k143 | egrep 'virtio|p9fs'
virtio.ko
virtio_balloon.ko
virtio_blk.ko
virtio_console.ko
virtio_pci.ko
virtio_random.ko
virtio_scsi.ko
root@freebsd:~ # kldload virtio_p9fs; echo "rc $?"
kldload: can't load virtio_p9fs: No such file or directory
rc 1
root@freebsd:~ # kldload p9fs; echo "rc $?"
kldload: can't load p9fs: No such file or directory
rc 1
root@freebsd:~ # kldunload virtio_p9fs; echo "rc $?"
kldunload: can't find file virtio_p9fs
rc 1
root@freebsd:~ # kldstat
Id Refs Address                Size Name
 1    5 0xffffffff80200000  1f41790 kernel
 2    1 0xffffffff82818000     3220 intpm.ko
 3    1 0xffffffff8281c000     2178 smbus.ko
root@freebsd:~ # mount -t p9fs share /mnt; echo "rc $?"
mount: share: Invalid fstype: Invalid argument
rc 1

14.4-RELEASE and 14.5-RELEASE, the first releases of this branch with the
module, panic. Output of the steps above on
FreeBSD-14.5-RELEASE-amd64-BASIC-CI-ufs.raw:

root@freebsd:~ # freebsd-version -ku
14.5-RELEASE
14.5-RELEASE
root@freebsd:~ # uname -a
FreeBSD freebsd 14.5-RELEASE FreeBSD 14.5-RELEASE releng/14.5-n274872-4099b5c82880 GENERIC amd64
root@freebsd:~ # kldload virtio_p9fs
root@freebsd:~ # kldstat
Id Refs Address                Size Name
 1   11 0xffffffff80200000  1f46640 kernel
 2    1 0xffffffff82818000     3220 intpm.ko
 3    1 0xffffffff8281c000     2178 smbus.ko
 4    1 0xffffffff8281f000     24e0 virtio_p9fs.ko
 5    1 0xffffffff82822000     b888 p9fs.ko
root@freebsd:~ # vmstat -z | egrep 'ITEM|p9fs'
ITEM                   SIZE   LIMIT     USED     FREE      REQ FAIL SLEEP XDOM
p9fs pbuf zone:        2360,     32,       0,       0,       0,   0,   0,   0
p9fs node zone:         312,      0,       0,       0,       0,   0,   0,   0
p9fs getattr zone:      160,      0,       0,       0,       0,   0,   0,   0
p9fs setattr zone:       56,      0,       0,       0,       0,   0,   0,   0
p9fs io_buffer zone:   8192,      0,       0,       0,       0,   0,   0,   0
p9fs fid zone:           56,      0,       0,       0,       0,   0,   0,   0
p9fs req zone:           16,      0,       0,       0,       0,   0,   0,   0
p9fs buf zone:         8224,      0,       0,       0,       0,   0,   0,   0
p9fs fid zone:           56,      0,       0,       0,       0,   0,   0,   0
p9fs req zone:           16,      0,       0,       0,       0,   0,   0,   0
p9fs buf zone:         8224,      0,       0,       0,       0,   0,   0,   0
root@freebsd:~ # kldunload virtio_p9fs

Fatal trap 12: page fault while in kernel mode
cpuid = 0; apic id = 00
fault virtual address	= 0x458
fault code		= supervisor read data, page not present
instruction pointer	= 0x20:0xffffffff80b6cb99
stack pointer	        = 0x28:0xfffffe0065186b80
frame pointer	        = 0x28:0xfffffe0065186c10
code segment		= base 0x0, limit 0xfffff, type 0x1b
			= DPL 0, pres 1, long 1, def32 0, gran 1
processor eflags	= interrupt enabled, IOPL = 0
current process		= 758 (kldunload)
rdi: fffff8000d22dd18 rsi: 0000000000000004 rdx: 0000000000000000
rcx: 0000000000000001  r8: 000000000000004b  r9: fffff8000d1e3e01
rax: 0000000000000000 rbx: fffff8000d22de80 rbp: fffffe0065186c10
r10: 0000000000000000 r11: fffff8000d1e3e03 r12: 0000000000000000
r13: fffff8000d1b4740 r14: fffffe0065186bd0 r15: fffff8000d22dd18
trap number		= 12
panic: page fault
cpuid = 0
time = 1798640959
KDB: stack backtrace:
#0 0xffffffff80be3d65 at kdb_backtrace+0x75
#1 0xffffffff80b92cb6 at vpanic+0x136
#2 0xffffffff80b92b73 at panic+0x43
#3 0xffffffff810ada50 at trap_pfault+0x400
#4 0xffffffff810834b8 at calltrap+0x8
#5 0xffffffff80f2fd7f at bucket_cache_reclaim_domain+0x3df
#6 0xffffffff80f29eb5 at zone_dtor+0x295
#7 0xffffffff80f2abf0 at zone_free_item+0x80
#8 0xffffffff80f2a7c9 at uma_zdestroy+0x59
#9 0xffffffff82822990 at p9_destroy_zones+0x10
#10 0xffffffff8281f02e at vt9p_modevent+0x2e
#11 0xffffffff80b6bf59 at module_unload+0x39
#12 0xffffffff80b5c0fa at linker_file_unload+0x23a
#13 0xffffffff80b5d911 at kern_kldunload+0x161
#14 0xffffffff810ae3d4 at amd64_syscall+0x124
#15 0xffffffff81083dab at fast_syscall_common+0xf8
Uptime: 42s
Dumping 133 out of 2013 MB:..12%..24%..36%..48%..60%..72%..84%..96%
Dump complete
Automatic reboot in 15 seconds - press a key on the console to abort
Rebooting...

14.4-RELEASE gives the same backtrace; only the addresses and offsets
differ:

panic: page fault
cpuid = 0
time = 1798641141
KDB: stack backtrace:
#0 0xffffffff80bb434d at kdb_backtrace+0x5d
#1 0xffffffff80b65bb1 at vpanic+0x161
#2 0xffffffff80b65a43 at panic+0x43
#3 0xffffffff8105ad60 at trap_pfault+0x3e0
#4 0xffffffff81031538 at calltrap+0x8
#5 0xffffffff80ee597f at bucket_cache_reclaim_domain+0x3df
#6 0xffffffff80edfcb5 at zone_dtor+0x295
#7 0xffffffff80ee0962 at zone_free_item+0x72
#8 0xffffffff80ee0549 at uma_zdestroy+0x59
#9 0xffffffff82822940 at p9_destroy_zones+0x10
#10 0xffffffff8281f02e at vt9p_modevent+0x2e
#11 0xffffffff80b403d9 at module_unload+0x39
#12 0xffffffff80b30c2a at linker_file_unload+0x21a
#13 0xffffffff80b32371 at kern_kldunload+0x161
#14 0xffffffff8105b6a7 at amd64_syscall+0x117
#15 0xffffffff81031e2b at fast_syscall_common+0xf8


3. Cause
========

VIRTIO_DRIVER_MODULE() (sys/dev/virtio/virtio.h) expands to two
DRIVER_MODULE()s, for virtio_mmio and for virtio_pci, so the event handler
vt9p_modevent() (sys/dev/virtio/p9fs/virtio_p9fs.c) runs twice for one
kldload and twice for one kldunload:

	case MOD_LOAD:
		p9_init_zones();
		p9_register_trans(&vt9p_trans);
		break;
	case MOD_UNLOAD:
		p9_destroy_zones();
		break;

On load the UMA zones are created twice (the first set is leaked) and the
transport is put on the list twice. On unload the second
p9_destroy_zones() calls uma_zdestroy() on zones that are already
destroyed, which is the page fault above.


4. Fix
======

In main:

  3fe5069ce2bf  virtio_p9fs: Fix kernel panic on module unload
                https://reviews.freebsd.org/D56497
  1ed2ef42e017  p9fs: Move UMA zone initialization to VFS module lifecycle
                https://reviews.freebsd.org/D56492

Both patches apply to the current stable/15 and stable/14 (2026-12-30) with
line offsets only.

Tested: virtio_p9fs.ko and p9fs.ko built from the 15.2 and 14.5 sources with
these two commits, loaded into the release GENERIC kernels. Each zone exists
once, and repeated kldload/kldunload of virtio_p9fs works on both. On 15.2
with a virtio-9p device, the fixed modules in /boot/kernel:

root@freebsd:~ # mount -t p9fs share /mnt; echo "rc $?"; cat /mnt/file
rc 0
hello from the host
root@freebsd:~ # kldunload virtio_p9fs; echo "rc $?"; cat /mnt/file; umount /mnt; echo "rc $?"
kldunload: can't unload file: Device busy
rc 1
hello from the host
rc 0
root@freebsd:~ # kldunload virtio_p9fs; echo "rc $?"
virtio_p9fs0: detached
rc 0
root@freebsd:~ # kldload virtio_p9fs; mount -t p9fs share /mnt; cat /mnt/file; umount /mnt; kldunload virtio_p9fs; echo "rc $?"
virtio_p9fs0: <VirtIO 9P Transport> on virtio_pci0
virtio_p9fs0: Mount tag: share
hello from the host
virtio_p9fs0: detached
rc 0


Related: bug 295453. Its commit (b39457bb1566, 8af9d5e04a21 in stable/15)
refuses to unload while a file system is mounted. It is in 15.2 and does
not prevent this panic, because here nothing is mounted.
```
