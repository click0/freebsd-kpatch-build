"""test_kernel_side.py — consistency of kernel/ with the tool (kpatch-build)

kernel/ is built only inside a FreeBSD source tree (tools/vmtest/run-cycle.sh
--overlay does that and tests it in a VM).  These checks run anywhere:

  1. the record structs of kernel/sys/sys/livepatch.h have the layout
     kpb/module.py writes (compiled with clang, _Static_assert);
  2. every hook the module linker diff calls is declared in the header and
     defined in kern_livepatch.c, and every file has the repository header
     and the FreeBSD BSD-2-Clause template (kernel/LICENSE);
  3. kernel/apply.sh refuses a directory that is not a source tree;
  4. the functions of the machine-dependent file that a switch thread by
     thread rests on, compiled here with a few definitions in place of
     the kernel's headers: which instructions at the entry of a function
     can run in a stub (the tool has the same rule in kpb/x86.py), and
     the code of a stub.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import errno
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from kpb import a64, build, elf, module, x86  # noqa: E402

KERNEL = os.path.join(ROOT, "kernel")
HEADER = os.path.join(KERNEL, "sys", "sys", "livepatch.h")
MI = os.path.join(KERNEL, "sys", "kern", "kern_livepatch.c")
MD = os.path.join(KERNEL, "sys", "amd64", "amd64", "livepatch_machdep.c")
MD64 = os.path.join(KERNEL, "sys", "arm64", "arm64", "livepatch_machdep.c")
DIFF = os.path.join(KERNEL, "patches", "link_elf_obj.c.diff")
DIFF64 = os.path.join(KERNEL, "patches", "link_elf.c.diff")
CTF_DIFF = os.path.join(KERNEL, "patches", "link_elf-ctf.c.diff")
SDT_DIFF = os.path.join(KERNEL, "patches", "sdt_machdep.c.diff")
SDT64_DIFF = os.path.join(KERNEL, "patches", "sdt_machdep-arm64.c.diff")
NMI_DIFF = os.path.join(KERNEL, "patches", "cpu_machdep.c.diff")
NMI14_DIFF = os.path.join(KERNEL, "patches", "trap-nmi.c.diff")
MC_DIFF = os.path.join(KERNEL, "patches", "mca.c.diff")
KLD_DIFF = os.path.join(KERNEL, "patches", "kern_linker.c.diff")
FREE_DIFFS = tuple((rel, os.path.join(KERNEL, "patches", os.path.basename(
    rel) + ".diff")) for rel in ("sys/kern/kern_malloc.c",
                                 "sys/vm/uma_core.c", "sys/vm/vm_kern.c",
                                 "sys/vm/vm_page.c"))
# The trap code and the creation of threads (livepatch_md_poke()).
POKE_DIFFS = tuple((rel, os.path.join(KERNEL, "patches", os.path.basename(
    rel) + ".diff")) for rel in ("sys/amd64/amd64/exception.S",
                                 "sys/amd64/amd64/trap.c",
                                 "sys/kern/kern_thread.c",
                                 "sys/kern/kern_fork.c"))
TEXTOWN_H = os.path.join(KERNEL, "sys", "sys", "textown.h")
TEXTOWN_C = os.path.join(KERNEL, "sys", "kern", "subr_textown.c")
APPLY = os.path.join(KERNEL, "apply.sh")
CC = os.environ.get("CC", "clang")

# Tool name (kpb/module.py) -> kernel struct.
STRUCTS = {"info": "livepatch_md", "set": "livepatch_md_set",
           "func": "livepatch_md_func", "reloc": "livepatch_md_reloc",
           "obj": "livepatch_md_obj", "replace": "livepatch_md_replace",
           "state": "livepatch_md_state",
           "objhook": "livepatch_md_objhook",
           "objcheck": "livepatch_md_objcheck", "data": "livepatch_md_data"}


def read(path):
    with open(path) as f:
        return f.read()


def frame_steps():
    """The answers of livepatch_md_step(), from the header."""
    header = read(HEADER)
    i = header.index("enum livepatch_step {\n")
    return header[i:header.index("\n};\n", i) + 4]


def frame_walk():
    """livepatch_framed() of the shared file, which asks for the steps."""
    mi = read(MI)
    i = mi.index("#define\tLIVEPATCH_FRAME_STEPS")
    end = mi.index("\n}\n", mi.index("\nlivepatch_framed(", i)) + 3
    return ("#ifndef MAX\n#define MAX(a, b) ((a) > (b) ? (a) : (b))\n#endif\n"
            + mi[i:end])


class KernelSideTest(unittest.TestCase):

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_header_layout_matches_module_writer(self):
        # FreeBSD's <sys/types.h> has uint8_t; a Linux host's does not.
        lines = ["#include <stdint.h>", "#include <sys/livepatch.h>",
                 "#include <stddef.h>"]
        for key, (size, fields) in sorted(module.LAYOUT.items()):
            t = "struct " + STRUCTS[key]
            lines.append("_Static_assert(sizeof(%s) == %d, \"%s\");" %
                         (t, size, t))
            for name, off in sorted(fields.items()):
                lines.append("_Static_assert(offsetof(%s, %s) == %d, "
                             "\"%s.%s\");" % (t, name, off, t, name))
        lines.append('_Static_assert(sizeof(LIVEPATCH_MD_SYMBOL) == '
                     'sizeof("%s"), "symbol");' % module.METADATA_SYMBOL)
        lines.append('_Static_assert(sizeof(LIVEPATCH_OBJS_SYMBOL) == '
                     'sizeof("%s"), "objs");' % module.OBJS_SYMBOL)
        lines.append('_Static_assert(sizeof(LIVEPATCH_REPLACES_SYMBOL) == '
                     'sizeof("%s"), "replaces");' % module.REPLACES_SYMBOL)
        lines.append('_Static_assert(sizeof(LIVEPATCH_STATES_SYMBOL) == '
                     'sizeof("%s"), "states");' % module.STATES_SYMBOL)
        lines.append("_Static_assert(LIVEPATCH_SET_REPLACE == %d, \"r\");"
                     % module.SET_REPLACE)
        lines.append("_Static_assert(LIVEPATCH_SET_PERTHREAD == %d, \"t\");"
                     % module.SET_PERTHREAD)
        lines.append('_Static_assert(sizeof(LIVEPATCH_STUBS_SYMBOL) == '
                     'sizeof("%s"), "stubs");' % module.STUBS_SYMBOL)
        lines.append('_Static_assert(sizeof(LIVEPATCH_DATA_SYMBOL) == '
                     'sizeof("%s"), "data");' % module.DATA_SYMBOL)
        lines.append("_Static_assert(LIVEPATCH_DATA_VOP == %d, \"vop\");"
                     % module.DATA_VOP)
        lines.append("_Static_assert(LIVEPATCH_DATA_BYPASS == %d, \"by\");"
                     % module.DATA_BYPASS)
        lines.append("_Static_assert(LIVEPATCH_STUB_SIZE == %d, \"s\");"
                     % module.STUB_SIZE)
        lines.append("#ifdef __aarch64__")
        lines.append("_Static_assert(LIVEPATCH_STUB_ROOM == %d, \"o\");"
                     % module.stub_room(elf.EM_AARCH64))
        lines.append("#else")
        lines.append("_Static_assert(LIVEPATCH_STUB_ROOM == %d, \"o\");"
                     % module.stub_room(elf.EM_X86_64))
        lines.append("#endif")
        lines.append("_Static_assert(LIVEPATCH_MD_VERSION == %d, \"v\");" %
                     module.FORMAT_VERSION)
        lines.append("_Static_assert(LIVEPATCH_BUILD_ID_MAX == %d, \"id\");"
                     % module.BUILD_ID_MAX)
        lines.append("_Static_assert(LIVEPATCH_USING_SYMPOS == %d, \"f\");"
                     % module.PATCH_USING_SYMPOS)
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            src = os.path.join(tmp, "layout.c")
            with open(src, "w") as f:
                f.write("\n".join(lines) + "\n")
            p = subprocess.run(
                [CC, "--target=x86_64-unknown-linux-gnu", "-fsyntax-only",
                 "-std=c11", "-I", os.path.join(KERNEL, "sys"), src],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True)
            self.assertEqual(p.returncode, 0, p.stdout)
        finally:
            shutil.rmtree(tmp)
        self.assertIn('"%s"' % module.METADATA_SYMBOL, read(HEADER))
        self.assertIn('"%s"' % module.OBJS_SYMBOL, read(HEADER))
        self.assertRegex(read(MI), r"#define\tLIVEPATCH_MAX_OBJS\t+%d\s" %
                         module.MAX_OBJS)
        self.assertIn('"%s"' % module.REPLACES_SYMBOL, read(HEADER))
        self.assertIn('"%s"' % module.OBJHOOKS_SYMBOL, read(HEADER))
        self.assertIn('"%s"' % module.STUBS_SYMBOL, read(HEADER))
        self.assertRegex(read(HEADER), r"#define\tLIVEPATCH_TEXT_MAX\t%d\s"
                         % x86.ENTRY_MAX)
        self.assertRegex(read(MI), r"#define\tLIVEPATCH_MAX_OBJHOOKS\t+%d\s"
                         % module.MAX_OBJHOOKS)
        self.assertIn('"%s"' % module.DATA_SYMBOL, read(HEADER))
        self.assertRegex(read(MI), r"#define\tLIVEPATCH_MAX_DATA\t+%d\s"
                         % module.MAX_DATA)
        self.assertRegex(read(MI), r"#define\tLIVEPATCH_MAX_REPLACES\t+%d\s"
                         % module.MAX_REPLACES)
        self.assertRegex(read(MI), r"#define\tLIVEPATCH_MAX_STATES\t+%d\s"
                         % module.MAX_STATES)
        self.assertRegex(read(MI), r"#define\tLIVEPATCH_MAX_FUNCS\t+%d\s"
                         % module.MAX_FUNCS)
        self.assertRegex(read(MI), r"#define\tLIVEPATCH_MAX_RELOCS\t+%d\s"
                         % module.MAX_RELOCS)

    def test_hooks_declared_and_defined(self):
        header = read(HEADER)
        mi = read(MI)
        for path, again in ((DIFF, "link_elf_obj_livepatch_relocate"),
                            (DIFF64, "link_elf_livepatch_relocate")):
            diff = read(path)
            called = re.findall(r"^\+.*\b(livepatch_link_\w+)\(", diff,
                                re.M)
            self.assertEqual(set(called), {"livepatch_link_prepare",
                                           "livepatch_link_lookup",
                                           "livepatch_link_finish",
                                           "livepatch_link_unload"})
            # Loaded by the kernel and by the boot loader.
            for name in ("livepatch_link_prepare", "livepatch_link_finish"):
                self.assertEqual(called.count(name), 2, path)
            for name in set(called):
                self.assertRegex(header, r"\b%s\(" % name)
                self.assertRegex(mi, r"(?m)^%s\(" % name)
            self.assertRegex(diff, r"(?m)^\+%s\(linker_file_t lf\)$" % again)
            self.assertRegex(header, r"\b%s\(" % again)
            self.assertIn("SHN_FREEBSD_KPATCH", diff)
        self.assertIn("SHN_FREEBSD_KPATCH", read(CTF_DIFF))
        # An unload that is refused after it has begun: told whenever
        # linker_file_unload() returns an error.
        self.assertEqual(re.findall(r"(?m)^\+.*\b(livepatch_\w+)\(",
                                    read(KLD_DIFF)),
                         ["livepatch_link_stays"])
        self.assertRegex(header, r"\blivepatch_link_stays\(")
        self.assertRegex(mi, r"(?m)^livepatch_link_stays\(")
        # The live-patching code is asked before the notes of fbt go and
        # before DTrace takes the probes of the file away.
        self.assertIn("(kld_unload_try, livepatch_kld_unload_try, NULL,\n"
                      "\t    EVENTHANDLER_PRI_FIRST);", mi)
        self.assertIn("(kld_unload_try, text_left_unload, NULL,\n"
                      "\t    EVENTHANDLER_PRI_FIRST + 1);", read(TEXTOWN_C))
        # What the trap code of amd64 calls has no other caller.
        amd64 = {"livepatch_md_nmi_enter", "livepatch_md_nmi_exit",
                 "livepatch_md_mc_enter", "livepatch_md_mc_exit",
                 "livepatch_md_bpt", "livepatch_md_poke_first"}
        for path, but in ((MD, set()), (MD64, amd64)):
            md = read(path)
            for name in set(re.findall(r"\b(livepatch_md_\w+)\(",
                                       header)) - but:
                self.assertTrue(re.search(r"(?m)^%s\(" % name, md),
                                (path, name))
        # What a patch can call: declared, defined, and not static.
        shadow = set(re.findall(
            r"(?m)^(?:const )?(?:void\t\*?|void \*|int\t)"
            r"(livepatch_(?:shadow|members?)_\w+)\(", header))
        self.assertEqual(shadow, {
            "livepatch_shadow_get", "livepatch_shadow_alloc",
            "livepatch_shadow_get_or_alloc", "livepatch_shadow_free",
            "livepatch_shadow_free_all", "livepatch_shadow_within",
            "livepatch_shadow_follow", "livepatch_shadow_unfollow",
            "livepatch_shadow_object_freed", "livepatch_shadow_page_freed",
            "livepatch_shadow_memory_freed", "livepatch_shadow_item_freed",
            "livepatch_shadow_vmpage_freed",
            "livepatch_members_add", "livepatch_members_remove",
            "livepatch_member_ref", "livepatch_member_peek"})
        for name in shadow:
            self.assertRegex(
                mi, r"(?m)^(void|void \*|const void \*|int)\n%s\(" % name)
        self.assertRegex(header, r"#define\tLIVEPATCH_SET_REPLACE\t0x%x\b" %
                         module.SET_REPLACE)
        # SHN_LOOS + 1, as apply.sh defines it when the tree lacks it.
        self.assertEqual(module.SHN_FREEBSD_KPATCH, 0xff20 + 1)
        self.assertIn("SHN_FREEBSD_KPATCH\t(SHN_LOOS + 1)", read(APPLY))

    # -- other writers of kernel text (sys/textown.h) -------------------------

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_writes_that_were_kept_out(self):
        # subr_textown.c as it is in the kernel, over a buffer that stands
        # for the text.  A line is 'C LO HI ...' (the claims), 'W AT HEX'
        # (a writer asks), 'R' (the owner makes the noted writes: prints
        # them), 'B AT', 'F LO HI', 'N' (how many are noted, and lost) or
        # 'S' (how many writes text_write_seen was told, and of which
        # place last; the first 'S' sets it).
        # And for the functions a provider leaves out: 'P FILE' (it walks
        # file 0, the kernel, or 1, a module: prints the functions it
        # makes probes for), 'L' (it is given the functions it left out;
        # 'O': another provider is), 'U FILE' (the file is unloaded; 'V
        # FILE': an unload that was refused already), 'G' (the provider
        # goes) or 'M' (how many are noted, whether the lock is held,
        # whether a walk is under way).
        # And for the memory where kinst runs copies: 'A AT LEN' (it is
        # in use), 'X AT' (it is given back) or 'Q AT' (where the piece
        # with AT ends, whether there is any piece, how many, how many
        # rounds of interrupts have been waited for, whether the lock is
        # held).
        code = read(TEXTOWN_C)
        body = code[code.index("/*\n * A write that was kept out"):]
        tmp = tempfile.mkdtemp(prefix="kpb-textown.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "textown.c")
        with open(src, "w") as f:
            f.write("""\
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef unsigned int u_int;
typedef unsigned long u_long;
#include <sys/types.h>
#include <sys/param.h>
#include <sys/queue.h>
#ifndef LIST_FOREACH_SAFE
#define LIST_FOREACH_SAFE(var, head, field, tvar)			\\
	for ((var) = LIST_FIRST((head));				\\
	    (var) && ((tvar) = LIST_NEXT((var), field), 1);		\\
	    (var) = (tvar))
#endif
struct mtx { int held; };
struct sx { int held; };
#define _KERNEL
#include "textown.h"
struct linker_file { char *filename; };
typedef struct linker_symval {
	const char *name;
	caddr_t value;
	size_t size;
} linker_symval_t;
#define __unused __attribute__((unused))
#define MTX_SYSINIT(...) struct unused_a
#define SYSCTL_ULONG(...) struct unused_b
#define SYSCTL_UINT(...) struct unused_c
#define SX_SYSINIT(...) struct unused_d
#define MALLOC_DEFINE(type, ...) int type
#define M_WAITOK 0
#define malloc(size, type, flags) ((void)(type), calloc(1, (size)))
#define free(p, type) ((void)(type), (free)(p))
#define sx_xlock(s) ((s)->held++)
#define sx_xunlock(s) ((s)->held--)
#define sx_assert(s, what) assert((s)->held == 1)
#define atomic_load_int(p) (*(p))
static void (*unload_try)(void *, struct linker_file *, int *);
#define EVENTHANDLER_REGISTER(name, fn, arg, pri) (unload_try = (fn))
#define SYSINIT(name, sub, order, fn, arg) \\
	void (*sysinit_##name)(void *) = (fn)
/* Two files: offsets in the text, names. */
static struct linker_file files[2] = { { "kernel" }, { "mod.ko" } };
static const struct { int file; unsigned long off; const char *name; }
    funcs[] = { { 0, 16, "f16" }, { 0, 100, "f100" }, { 0, 100, "g100" },
    { 0, 200, "f200" }, { 1, 1000, "m1000" } };
static uint8_t text[4096];
static int
linker_file_function_listall(struct linker_file *lf,
    text_provide_t *provide, void *arg)
{
	linker_symval_t symval;
	size_t i;

	for (i = 0; i < sizeof(funcs) / sizeof(funcs[0]); i++) {
		if (&files[funcs[i].file] != lf)
			continue;
		symval.name = funcs[i].name;
		symval.value = (caddr_t)text + funcs[i].off;
		symval.size = 16;
		provide(lf, (int)i, &symval, arg);
	}
	return (0);
}
#define CK_SLIST_HEAD SLIST_HEAD
#define CK_SLIST_HEAD_INITIALIZER SLIST_HEAD_INITIALIZER
#define CK_SLIST_ENTRY SLIST_ENTRY
#define CK_SLIST_FOREACH SLIST_FOREACH
#define CK_SLIST_INSERT_HEAD SLIST_INSERT_HEAD
#define CK_SLIST_REMOVE SLIST_REMOVE
#define CK_SLIST_EMPTY SLIST_EMPTY
static int rounds;
#define smp_no_rendezvous_barrier NULL
static void smp_rendezvous(void (*setup)(void *), void (*action)(void *),
    void (*teardown)(void *), void *arg)
{

	assert(setup == NULL && teardown == NULL);
	action(arg);
	rounds++;
}
static int intr_off;
static register_t intr_disable(void) { return (intr_off++); }
static void intr_restore(register_t was) { intr_off = was; }
#define atomic_add_long(p, v) (*(p) += (v))
#define atomic_load_acq_ptr(p) (*(p))
#define atomic_store_rel_ptr(p, v) (*(p) = (v))
#define mtx_lock_spin(m) ((m)->held++)
#define mtx_unlock_spin(m) ((m)->held--)
%s
static int
provide(struct linker_file *lf, int symindx, linker_symval_t *symval,
    void *arg)
{

	assert(text_left_sx.held == 1 && text_walker == provide);
	if (text_claimed_func(lf, symindx, symval))
		return (0);
	printf(" %%s:%%s", (const char *)arg, symval->name);
	return (0);
}
static int
other(struct linker_file *lf, int symindx, linker_symval_t *symval,
    void *arg)
{

	printf(" other");
	return (0);
}
static u_long nseen, wrong;
static uintptr_t last;
/* Told before the write is looked at. */
static void seen(uintptr_t addr, const void *bytes, size_t len)
{

	nseen++;
	last = addr - (uintptr_t)text;
	wrong += len != 1 && len != 5;
}
static void put(uintptr_t addr, const uint8_t *bytes, size_t len)
{
	size_t i;

	printf(" %%zu:", (size_t)(addr - (uintptr_t)text));
	for (i = 0; i < len; i++)
		printf("%%02x", bytes[i]);
	memcpy((void *)addr, bytes, len);
}
int main(void)
{
	/* And one more: text_claims_set() ends them. */
	static struct text_claim claims[8 + 1];
	char line[256], hex[64];
	uint8_t bytes[32];
	unsigned long lo, hi;
	unsigned b;
	char *p;
	size_t i, n;
	int used;

	sysinit_text_left(NULL);
	while (fgets(line, sizeof(line), stdin) != NULL) {
		if (line[0] == 'C') {
			n = 0;
			p = line + 1;
			while (sscanf(p, "%%lu %%lu%%n", &lo, &hi, &used) == 2) {
				claims[n].lo = (uintptr_t)text + lo;
				claims[n++].hi = (uintptr_t)text + hi;
				p += used;
			}
			text_claims_set(claims, n);
			printf("%%zu\\n", n);
		} else if (sscanf(line, "W %%lu %%63s", &lo, hex) == 2) {
			for (n = 0; n < sizeof(bytes) && sscanf(hex + 2 * n,
			    "%%2x", &b) == 1; n++)
				bytes[n] = b;
			printf("%%d\\n", (int)text_claimed_write(
			    (uintptr_t)text + lo, bytes, n));
		} else if (line[0] == 'S') {
			text_write_seen = seen;
			printf("%%lu %%lu %%lu\\n", nseen, last, wrong);
		} else if (line[0] == 'R') {
			printf("run");
			text_deferred_run(put);
			printf("\\n");
		} else if (sscanf(line, "B %%lu", &lo) == 1) {
			n = text_deferred_bytes((uintptr_t)text + lo, bytes);
			for (i = 0; i < n; i++)
				printf("%%02x", bytes[i]);
			printf("%%s\\n", n == 0 ? "-" : "");
		} else if (sscanf(line, "F %%lu %%lu", &lo, &hi) == 2) {
			text_deferred_forget((uintptr_t)text + lo,
			    (uintptr_t)text + hi);
			printf("ok\\n");
		} else if (line[0] == 'N') {
			printf("%%u %%lu %%lu %%d %%d\\n", text_ndeferrals,
			    text_deferrals_lost, text_refusals, intr_off,
			    text_deferred_mtx.held);
		} else if (sscanf(line, "P %%lu", &lo) == 1) {
			printf("walk");
			text_provide_file(&files[lo], provide,
			    lo == 0 ? "kernel" : "mod");
			printf("\\n");
		} else if (line[0] == 'L' || line[0] == 'O') {
			printf("left");
			text_provide_left(line[0] == 'L' ? provide : other);
			printf("\\n");
		} else if (sscanf(line, "U %%lu", &lo) == 1 ||
		    sscanf(line, "V %%lu", &lo) == 1) {
			used = line[0] == 'V';
			unload_try(NULL, &files[lo], &used);
			printf("ok\\n");
		} else if (line[0] == 'G') {
			text_provide_forget(provide);
			printf("ok\\n");
		} else if (line[0] == 'M') {
			printf("%%u %%d %%d\\n", text_nleft, text_left_sx.held,
			    text_walker == NULL);
		} else if (sscanf(line, "A %%lu %%lu", &lo, &hi) == 2) {
			text_copies_add((uintptr_t)text + lo, hi);
			printf("ok\\n");
		} else if (sscanf(line, "X %%lu", &lo) == 1) {
			text_copies_gone((uintptr_t)text + lo);
			printf("ok\\n");
		} else if (sscanf(line, "Q %%lu", &lo) == 1) {
			hi = text_copies_end((uintptr_t)text + lo);
			printf("%%lu %%d %%u %%d %%d\\n", hi == 0 ? 0 :
			    hi - (uintptr_t)text, (int)text_copies_any(),
			    text_ncopies, rounds, text_copies_sx.held);
		}
	}
	return (0);
}
""" % body)
        exe = os.path.join(tmp, "textown")
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-I", os.path.dirname(TEXTOWN_H), "-o", exe,
                            src], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        jump, nops = "e901020304", "9090909090"
        script = [
            # Nothing is claimed: the writer writes, nothing is noted.
            ("W 16 " + jump, "0"), ("N", "0 0 0 0 0"),
            # Whoever asks to be told of writes is, claimed or not.
            ("S", "0 0 0"), ("W 40 " + jump, "0"), ("S", "1 40 0"),
            # A claimed place: kept out and noted; the last write counts.
            ("C 16 21 100 105", "2"),
            ("W 16 " + jump, "1"), ("B 16", jump), ("N", "1 0 1 0 0"),
            ("S", "2 16 0"),
            ("W 16 " + nops, "1"), ("B 16", nops), ("N", "1 0 2 0 0"),
            ("W 16 " + jump, "1"),
            # A byte of another writer at the same place is one more.
            ("W 16 cc", "1"), ("W 100 cc", "1"), ("N", "3 0 5 0 0"),
            # One that overlaps a claim without starting in it.
            ("W 14 " + jump, "1"), ("B 14", jump), ("B 15", "-"),
            # Still claimed: nothing is made.
            ("R", "run"), ("N", "4 0 6 0 0"),
            # One claim goes: its writes are made, the other waits.
            ("C 100 105", "1"),
            ("R", "run 16:%s 14:%s 16:cc" % (jump, jump)),
            ("N", "1 0 6 0 0"), ("B 16", "-"), ("B 100", "cc"),
            # What is there already is not written again, and forgotten.
            ("C 16 21 100 105", "2"), ("W 16 cc", "1"), ("C 100 105", "1"),
            ("R", "run"), ("N", "1 0 7 0 0"),
            # Text that goes away takes its notes along.
            ("C 100 105 200 205", "2"), ("W 200 cc", "1"),
            ("F 100 101", "ok"), ("N", "1 0 8 0 0"), ("B 200", "cc"),
            ("F 0 4096", "ok"), ("N", "0 0 8 0 0"),
            # More than a note holds: kept out, and counted as lost.
            ("W 200 " + "90" * 9, "1"), ("N", "0 1 9 0 0"),
        ]
        # No room for a 65th place.
        script.append(("C 1000 2000", "1"))
        script += [("W %d cc" % (1000 + i), "1") for i in range(65)]
        script += [("N", "64 2 74 0 0"), ("W 1000 90", "1"),
                   ("N", "64 2 75 0 0"), ("B 1000", "90"),
                   ("B 1064", "-"), ("C", "0")]
        script += [
            # A provider walks the kernel while two entries are claimed:
            # three functions are left out (two names of one), and noted
            # once however often it walks.
            ("C 16 21 100 105", "2"), ("P 0", "walk kernel:f200"),
            ("M", "3 0 1"), ("P 1", "walk mod:m1000"),
            ("P 0", "walk kernel:f200"), ("M", "3 0 1"),
            # Still claimed: nothing is given; nor to another provider.
            ("L", "left"), ("O", "left"), ("M", "3 0 1"),
            # A claim goes: the provider makes those probes then.
            ("C 100 105", "1"), ("L", "left kernel:f16"), ("M", "2 0 1"),
            ("C", "0"), ("L", "left kernel:f100 kernel:g100"),
            ("M", "0 0 1"), ("L", "left"),
            # A walk forgets what is no longer claimed.
            ("C 16 21", "1"),
            ("P 0", "walk kernel:f100 kernel:g100 kernel:f200"),
            ("M", "1 0 1"), ("C", "0"),
            ("P 0", "walk kernel:f16 kernel:f100 kernel:g100 kernel:f200"),
            ("M", "0 0 1"), ("L", "left"),
            # The name DTrace gives the probes of a module: no ".ko".
            ("C 1000 1005", "1"), ("P 1", "walk"), ("C", "0"),
            ("L", "left mod:m1000"),
            # An unloaded file takes its notes along, unless its unload
            # was refused before.
            ("C 1000 1005", "1"), ("P 1", "walk"), ("M", "1 0 1"),
            ("V 1", "ok"), ("M", "1 0 1"), ("U 1", "ok"), ("M", "0 0 1"),
            ("C", "0"), ("L", "left"),
            # So does a provider that goes.
            ("C 16 21", "1"),
            ("P 0", "walk kernel:f100 kernel:g100 kernel:f200"),
            ("U 1", "ok"), ("M", "1 0 1"), ("G", "ok"), ("M", "0 0 1"),
            ("C", "0"), ("L", "left"),
            # Memory for copies of instructions: none, two pieces, one
            # that goes from the middle, one that was never named.
            ("Q 512", "0 0 0 0 0"), ("A 512 64", "ok"),
            ("Q 512", "576 1 1 0 0"), ("Q 575", "576 1 1 0 0"),
            ("Q 576", "0 1 1 0 0"), ("Q 511", "0 1 1 0 0"),
            ("A 576 64", "ok"), ("A 1024 64", "ok"),
            ("Q 575", "576 1 3 0 0"), ("Q 576", "640 1 3 0 0"),
            ("X 576", "ok"), ("Q 576", "0 1 2 1 0"),
            ("Q 575", "576 1 2 1 0"), ("Q 1030", "1088 1 2 1 0"),
            ("X 520", "ok"), ("Q 520", "576 1 2 1 0"),
            ("X 512", "ok"), ("X 1024", "ok"), ("Q 512", "0 0 0 3 0")]
        q = subprocess.run([exe], input="".join(l + "\n" for l, _ in script),
                           stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(q.returncode, 0)
        self.assertEqual(q.stdout.split("\n")[:-1], [w for _, w in script])

    # -- the table of the shadow variables -----------------------------------

    SHADOW_HARNESS = r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/queue.h>
typedef unsigned int u_int;
typedef unsigned long u_long;
#ifndef LIST_FOREACH_SAFE
#define LIST_FOREACH_SAFE(var, head, field, tvar)			\
	for ((var) = LIST_FIRST((head));				\
	    (var) && ((tvar) = LIST_NEXT((var), field), 1);		\
	    (var) = (tvar))
#endif
#ifndef LIST_SWAP
#define LIST_SWAP(head1, head2, type, field) do {			\
	struct type *swap_tmp = LIST_FIRST((head1));			\
	LIST_FIRST((head1)) = LIST_FIRST((head2));			\
	LIST_FIRST((head2)) = swap_tmp;					\
	if ((swap_tmp = LIST_FIRST((head1))) != NULL)			\
		swap_tmp->field.le_prev = &LIST_FIRST((head1));		\
	if ((swap_tmp = LIST_FIRST((head2))) != NULL)			\
		swap_tmp->field.le_prev = &LIST_FIRST((head2));		\
} while (0)
#endif
#define MALLOC_DEFINE(type, name, desc)	int type
#define MTX_SYSINIT(a, b, c, d)	struct mtx_sysinit_ ## a
#define SYSCTL_UINT(...)	struct sysctl_none
#define SYSCTL_ULONG(...)	struct sysctl_none
#define __read_mostly
#define __aligned(n)	__attribute__((aligned(n)))
#define __DECONST(type, var)	((type)(uintptr_t)(const void *)(var))
#ifndef __always_inline
#define __always_inline	inline __attribute__((always_inline))
#endif
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#define M_NOWAIT 1
#define M_WAITOK 2
#define M_ZERO 0x100
#define MA_OWNED 1
struct mtx { int held; };
static u_long locks;
#define mtx_lock_spin(m)	do { assert(!(m)->held); (m)->held = 1; locks++; } while (0)
/* What another CPU does while nobody has the mutex. */
static void (*between)(void);
static void
mtx_unlock_spin(struct mtx *m)
{
	void (*fn)(void);

	assert(m->held);
	m->held = 0;
	if ((fn = between) != NULL) {
		between = NULL;
		fn();
		between = fn;
	}
}
#define mtx_assert(m, what)	assert((m)->held)
#define atomic_load_ptr(p)	(*(p))
#define atomic_store_ptr(p, v)	(*(p) = (v))
#define atomic_store_rel_ptr(p, v)	(*(p) = (v))
#define pause(wmesg, t)	abort()
#define atomic_load_int(p)	(*(p))
static int critnest;
#define critical_enter()	(critnest++)
#define critical_exit()	(assert(critnest > 0), critnest--)
#define atomic_thread_fence_rel()	do { } while (0)
/*
 * The fence on every CPU, and the wait for the critical sections that
 * were under way then: here, the one of the free that another CPU began
 * (reader_begin() below) ends.
 */
static u_long fences, quiesces;
static void reader_end(void);
static void
cpus_fence_seq_cst(void)
{
	fences++;
}
static void
quiesce_all_critical(void)
{
	assert(critnest == 0);
	assert(fences > quiesces);
	quiesces = fences;
	reader_end();
}
typedef void livepatch_shadow_dtor_t(void *obj, void *data);
static long in_use[2];		/* by malloc type: variables, tables */
static int tables_fail;		/* a table cannot be had without waiting */
static int M_LIVEPATCH_SHADOW, M_LIVEPATCH_SHTAB;
static void table_gone(void *p);
#define malloc(size, type, flags)	kmalloc(size, &type, flags)
#define free(p, type)	kfree(p, &type)
static void *
kmalloc(size_t size, int *type, int flags)
{
	assert((flags & M_ZERO) != 0);
	if (type == &M_LIVEPATCH_SHTAB && tables_fail &&
	    (flags & M_WAITOK) == 0)
		return (NULL);
	in_use[type == &M_LIVEPATCH_SHTAB]++;
	return (calloc(1, size));
}
static void
kfree(void *p, int *type)
{
	if (p == NULL)
		return;
	in_use[type == &M_LIVEPATCH_SHTAB]--;
	if (type == &M_LIVEPATCH_SHTAB)
		table_gone(p);
	else
		(free)(p);
}
%(body)s

/*
 * A table that is freed is kept, its heads made empty: a free that read
 * it afterwards would miss what is there.
 */
static struct livepatch_shadow_table *gone[64];
static int ngone;
static void
table_gone(void *p)
{
	struct livepatch_shadow_table *t = p;

	assert(t != livepatch_shadow_tab && t != livepatch_shadow_next &&
	    t != &livepatch_shadow_first);
	assert(ngone < 64);
	gone[ngone++] = t;
	memset(t->heads, 0, (t->mask + 1) * sizeof(t->heads[0]));
}
static bool
table_is_gone(struct livepatch_shadow_table *t)
{
	int i;

	for (i = 0; i < ngone; i++) {
		if (gone[i] == t)
			return (true);
	}
	return (false);
}

/*
 * A free on another CPU, for an object with a variable, stopped between
 * its two reads: it has entered its critical section and read the
 * pointer to the table.  When it goes on it must find the head of the
 * object's chain not empty, whatever has happened meanwhile.
 */
static struct livepatch_shadow_table *reader_t;
static const void *reader_obj;
static bool reader_in;
static u_long readers, reader_bad;
static void
reader_begin(const void *obj)
{
	assert(!reader_in);
	reader_in = true;
	reader_t = livepatch_shadow_tab;
	reader_obj = obj;
}
static void
reader_end(void)
{
	if (!reader_in)
		return;
	if (table_is_gone(reader_t) || LIST_FIRST(&reader_t->heads[
	    livepatch_shadow_hash(reader_obj) & reader_t->mask]) == NULL)
		reader_bad++;
	reader_in = false;
	readers++;
}

/*
 * What a free does before it takes the mutex, with a pointer to a table
 * it may have read at any time: true when it would go on to the mutex.
 * No free reads a table that is freed (reader_end() holds the kernel to
 * that).
 */
static bool
reader_locks(struct livepatch_shadow_table *t, const void *obj)
{
	if (table_is_gone(t))
		return (true);
	return (LIST_FIRST(&t->heads[livepatch_shadow_hash(obj) & t->mask]) !=
	    NULL);
}

#define	ID	0x1234
#define	OTHER	0x77
static u_long dtors, dtor_bad;
static void
dtor(void *obj, void *data)
{
	dtors++;
	if (*(void **)data != obj)
		dtor_bad++;
}

/*
 * livepatch_shadow_free_all() gives the mutex up between two pieces of
 * its walk.  Here another CPU uses the first of those moments to make
 * variables of another id until a table is begun, and "more" after that:
 * none, some (the table is being filled when the walk goes on) or enough
 * to have it filled.
 */
static void **others, **walked;
static u_long nothers, more, nwalked, late;
static int filling;		/* when the walk goes on */
static void
topup(void)
{
	void **data;
	u_long after, i;
	bool begun;

	if (nothers != 0)
		return;
	/*
	 * Objects of the id that is being freed go meanwhile, some from
	 * chains the walk has not come to: their variables go with them
	 * there and then, as the id is still followed.
	 */
	for (i = 0; i < nwalked; i += nwalked / 64) {
		livepatch_shadow_object_freed(walked[i]);
		if (livepatch_shadow_get(walked[i], ID) != NULL)
			late++;
	}
	for (after = 0, begun = false; !begun || after < more;) {
		if (livepatch_shadow_next != NULL)
			begun = true;
		if (begun)
			after++;
		others[nothers] = (malloc)(48);
		data = livepatch_shadow_alloc(others[nothers], OTHER,
		    sizeof(*data), M_WAITOK);
		assert(data != NULL);
		*data = others[nothers++];
		assert(nothers < 20000);
	}
	filling = livepatch_shadow_next != NULL;
	/* Another free, which reads the table now and the head later. */
	reader_begin(others[0]);
}

static int
walk(void)
{
	struct livepatch_shadow_table *first;
	u_long bad, i, n;
	void **objs, **data;

	n = 2 * 16384 - 8;
	objs = calloc(n, sizeof(*objs));
	others = calloc(20000, sizeof(*others));
	for (i = 0; i < n; i++) {
		objs[i] = (malloc)(48);
		data = livepatch_shadow_alloc(objs[i], ID, sizeof(*data),
		    M_WAITOK);
		*data = objs[i];
	}
	walked = objs;
	nwalked = n;
	livepatch_shadow_follow(ID, dtor);
	assert(livepatch_shadow_chains == 16384 &&
	    livepatch_shadow_next == NULL);
	first = livepatch_shadow_tab;
	bad = 0;
	between = topup;
	livepatch_shadow_free_all(ID, dtor);
	between = NULL;
	reader_end();
	/* The walk has filled what was begun. */
	if (livepatch_shadow_next != NULL)
		bad++;
	for (i = 0; i < n; i++) {
		if (livepatch_shadow_get(objs[i], ID) != NULL)
			bad++;
	}
	for (i = 0; i < nothers; i++) {
		data = livepatch_shadow_get(others[i], OTHER);
		if (data == NULL || *data != others[i] ||
		    !reader_locks(first, others[i]) ||
		    !reader_locks(livepatch_shadow_tab, others[i]))
			bad++;
	}
	printf("walk %%lu dtors %%lu wrong %%lu others %%lu left %%u chains %%lu "
	    "filling %%d freed %%lu late %%lu followed %%u bad %%lu\n", n, dtors,
	    dtor_bad, nothers, livepatch_shadow_count, livepatch_shadow_chains,
	    filling, livepatch_shadow_freed, late, livepatch_shadow_followed,
	    bad);
	livepatch_shadow_free_all(OTHER, NULL);
	printf("end %%u variables %%ld tables %%ld chains %%lu next %%d "
	    "readers %%lu rbad %%lu done %%d\n", livepatch_shadow_count,
	    in_use[0], in_use[1], livepatch_shadow_chains,
	    livepatch_shadow_next != NULL, readers, reader_bad,
	    livepatch_shadow_done != NULL);
	return (0);
}

int
main(int argc, char **argv)
{
	struct livepatch_shadow_table *seen[16];
	u_long bad, chains, i, j, n, nseen, mid, stop;
	void **objs, **data;
	int flags;

	if (strcmp(argv[1], "walk") == 0) {
		more = strtoul(argv[2], NULL, 0);
		return (walk());
	}
	n = strtoul(argv[1], NULL, 0);
	flags = argc > 2 && strcmp(argv[2], "nowait") == 0 ? M_NOWAIT :
	    M_WAITOK;
	tables_fail = argc > 3 && strcmp(argv[3], "fail") == 0;
	/* Go on to the rest as soon as a table is being filled after this. */
	stop = argc > 4 ? strtoul(argv[4], NULL, 0) : 0;
	objs = calloc(n, sizeof(*objs));
	bad = mid = nseen = 0;
	seen[nseen++] = livepatch_shadow_tab;
	livepatch_shadow_follow(ID, dtor);
	for (i = 0; i < n; i++) {
		objs[i] = (malloc)(48);
		data = livepatch_shadow_alloc(objs[i], ID, sizeof(*data),
		    flags);
		/* The free below goes on, if the call did not wait for it. */
		reader_end();
		if (data == NULL) {
			bad++;
			continue;
		}
		*data = objs[i];
		/*
		 * Another CPU frees an object with a variable: it reads the
		 * table now, before the lookups below may fill one, and the
		 * head after the next call that makes a variable.
		 */
		reader_begin(objs[i * 7 / 8]);
		/* A second one for the object is refused, or handed out. */
		if (i %% 1000 == 0 && (livepatch_shadow_alloc(objs[i], ID, 8,
		    flags) != NULL || livepatch_shadow_get_or_alloc(objs[i],
		    ID, 8, flags) != data))
			bad++;
		if (seen[nseen - 1] != livepatch_shadow_tab) {
			assert(nseen < 16);
			seen[nseen++] = livepatch_shadow_tab;
		}
		if (livepatch_shadow_next != NULL)
			mid++;
		if (stop != 0 && i >= stop && livepatch_shadow_next != NULL &&
		    livepatch_shadow_moved < 64) {
			n = i + 1;
			break;
		}
		/* Whatever table a free has read, it finds these. */
		for (j = 0; j < 8; j++) {
			u_long k = (i * 2654435761UL + j * 40503UL) %% (i + 1);
			u_long s;

			for (s = 0; s < nseen; s++) {
				if (!reader_locks(seen[s], objs[k]))
					bad++;
			}
			data = livepatch_shadow_get(objs[k], ID);
			if (data == NULL || *data != objs[k])
				bad++;
		}
	}
	reader_end();
	chains = livepatch_shadow_chains;
	printf("made %%u chains %%lu tables %%lu mid %%lu filling %%d bad %%lu\n",
	    livepatch_shadow_count, chains, nseen, mid,
	    livepatch_shadow_next != NULL, bad);
	/* Every one of them, and none under another id. */
	for (i = 0; stop == 0 && i < n; i++) {
		data = livepatch_shadow_get(objs[i], ID);
		if (data == NULL || *data != objs[i] ||
		    livepatch_shadow_get(objs[i], OTHER) != NULL)
			bad++;
	}
	/*
	 * A third goes with its object, as free(9) reports it; the first of
	 * them, with "stop", while most chains are still in the old table.
	 * Every other one is reported as a page is (vm_page_free_prep()):
	 * its record waits.
	 */
	for (i = 0; i < n; i += 3) {
		if (livepatch_shadow_next != NULL)
			mid++;
		if ((i / 3) %% 2)
			livepatch_shadow_page_freed(objs[i]);
		else
			livepatch_shadow_object_freed(objs[i]);
		for (j = 0; j < nseen; j++) {
			if (i + 1 < n && !reader_locks(seen[j], objs[i + 1]))
				bad++;
		}
	}
	for (i = 0; i < n; i += 3) {
		if (livepatch_shadow_get(objs[i], ID) != NULL)
			bad++;
	}
	printf("freed %%lu dtors %%lu left %%u late %%u bad %%lu\n",
	    livepatch_shadow_freed, dtors, livepatch_shadow_count,
	    livepatch_shadow_nlate, bad);
	/* A third one by one, some while a table is being filled. */
	for (i = 1; i < n; i += 3) {
		livepatch_shadow_free(objs[i], ID, dtor);
		if (livepatch_shadow_get(objs[i], ID) != NULL)
			bad++;
	}
	/* Some of another id among them; the rest all at once. */
	for (i = 2; i < n; i += 300) {
		data = livepatch_shadow_alloc(objs[i], OTHER, sizeof(*data),
		    flags);
		if (data == NULL)
			bad++;
	}
	j = livepatch_shadow_count;
	reader_begin(objs[2]);
	livepatch_shadow_free_all(ID, dtor);
	reader_end();
	printf("all %%lu dtors %%lu wrong %%lu left %%u followed %%u chains %%lu "
	    "waiting %%u bad %%lu\n", j, dtors, dtor_bad, livepatch_shadow_count,
	    livepatch_shadow_followed, livepatch_shadow_chains,
	    livepatch_shadow_nlate, bad);
	/*
	 * What a free costs that has nothing to find, with the few variables
	 * that are left: the times it took the mutex.  (Eight bytes into an
	 * object is no object's address.)
	 */
	locks = 0;
	for (i = 0; i < n; i++)
		livepatch_shadow_object_freed((char *)objs[i] + 0x4008);
	printf("frees %%lu locked %%lu left %%u chains %%lu\n", n, locks,
	    livepatch_shadow_count, livepatch_shadow_chains);
	/* A variable of the whole kernel does not go with free(NULL). */
	livepatch_shadow_follow(OTHER, NULL);
	data = livepatch_shadow_alloc(NULL, OTHER, sizeof(*data), flags);
	livepatch_shadow_object_freed(NULL);
	if (data == NULL || livepatch_shadow_get(NULL, OTHER) != (void *)data)
		printf("the variable of no object is gone\n");
	livepatch_shadow_free_all(OTHER, NULL);
	printf("end %%u variables %%ld tables %%ld chains %%lu next %%d "
	    "readers %%lu rbad %%lu done %%d\n", livepatch_shadow_count,
	    in_use[0], in_use[1], livepatch_shadow_chains,
	    livepatch_shadow_next != NULL, readers, reader_bad,
	    livepatch_shadow_done != NULL);
	return (0);
}
"""

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_shadow_table_grows(self):
        # The shadow variables of kern_livepatch.c as they are in the
        # kernel, over stand-ins for the mutex and malloc(9), in one
        # thread.  The program makes N objects with a variable each and
        # after every one asks, for some of those made so far and for
        # every table that has been the one a free reads and is not
        # freed, whether a free that read its pointer then would still go
        # on to the mutex; then the variables go in the three ways there
        # are.  A free on another CPU reads the table before each call
        # that makes a variable and the head after it, or when the call
        # waits for the critical sections (a table that is freed has its
        # heads made empty).  Arguments: N, wait or nowait, fail (no
        # table without waiting), and a count after which the rest
        # begins as soon as a table is being filled.
        code = read(MI)
        body = (code[code.index("static MALLOC_DEFINE(M_LIVEPATCH_SHADOW,"):
                     code.index("/*\n * A file is unloaded: the destructors")]
                + code[code.index(
                    "/*\n * The memory at obj is being given back."):
                       code.index("/*\n * Members that a patch adds to a "
                                  "structure")])
        self.assertIn("\nlivepatch_shadow_free_all(", body)
        tmp = tempfile.mkdtemp(prefix="kpb-shadow.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "shadow.c")
        with open(src, "w") as f:
            f.write(self.SHADOW_HARNESS % {"body": body})
        exe = os.path.join(tmp, "shadow")
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-Wno-unused-function", "-o", exe, src],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)

        def run(*args):
            # A walk that never ends is a failure too, not a hang.
            q = subprocess.run([exe] + [str(a) for a in args],
                               stdout=subprocess.PIPE,
                               universal_newlines=True, timeout=120)
            self.assertEqual(q.returncode, 0, args)
            got = {}
            for line in q.stdout.splitlines():
                # 'made 1500 chains 1024 ...': names and numbers in turn.
                words = line.split()
                got[words[0]] = dict(zip(words[0::2],
                                         (int(w) for w in words[1::2])))
            # No free read a table after it was freed, nor found an
            # empty head where a variable was; none is left unfreed.
            self.assertGreater(got["end"]["readers"], 0, args)
            self.assertEqual((got["end"]["rbad"], got["end"]["done"]),
                             (0, 0), (args, got))
            if args[0] == "walk":
                self.assertEqual(sorted(got), ["end", "walk"], args)
                self.assertEqual((got["end"]["end"], got["end"]["variables"],
                                  got["end"]["next"]), (0, 0, 0), got)
                return got
            self.assertEqual(sorted(got), ["all", "end", "freed", "frees",
                                           "made"], args)
            self.assertEqual(got["made"]["bad"], 0, (args, got))
            self.assertEqual(got["freed"]["bad"], 0, (args, got))
            # The records of the half reported as pages wait for a call
            # that may sleep, and are given back by the end (variables
            # 0 below).
            self.assertEqual(got["freed"]["late"],
                             got["freed"]["freed"] // 2, (args, got))
            self.assertEqual(got["all"]["waiting"], 0, (args, got))
            self.assertEqual(got["all"]["bad"], 0, (args, got))
            self.assertEqual(got["all"]["wrong"], 0, (args, got))
            self.assertEqual(got["all"]["followed"], 0, (args, got))
            # Nothing is left, and no table is half filled for good.
            self.assertEqual((got["end"]["end"], got["end"]["variables"],
                              got["end"]["next"]), (0, 0, 0), (args, got))
            return got

        # Few: the table the kernel starts with is enough.
        got = run(1500)
        self.assertEqual((got["made"]["made"], got["made"]["chains"],
                          got["made"]["tables"], got["end"]["tables"]),
                         (1500, 1024, 1, 0))
        self.assertEqual((got["freed"]["freed"], got["freed"]["dtors"],
                          got["all"]["dtors"]), (500, 500, 1500))
        # Many: three more tables, each four times the one before, and
        # some of the variables were made while one was being filled.
        # When most are gone the table gets smaller again, and the tables
        # done with are freed: those that a call which may wait finds,
        # the rest by free_all.
        for how in ("wait", "nowait"):
            got = run(100000, how)
            self.assertEqual((got["made"]["made"], got["made"]["chains"],
                              got["made"]["tables"]),
                             (100000, 65536, 4), how)
            self.assertGreater(got["made"]["mid"], 100, how)
            self.assertEqual((got["freed"]["freed"], got["all"]["dtors"]),
                             (33334, 100000), how)
            # 334 variables are left: the smallest table with no more
            # than 32 chains a variable, 4096; a free that has nothing to
            # find takes the mutex about once in 13 times.
            self.assertEqual((got["frees"]["left"], got["all"]["chains"],
                              got["frees"]["chains"]), (334, 4096, 4096))
            self.assertGreater(got["frees"]["locked"], 100000 // 20, how)
            self.assertLess(got["frees"]["locked"], 100000 // 8, how)
            # None left: the smallest there is, the one table allocated.
            self.assertEqual((got["end"]["tables"], got["end"]["chains"]),
                             (1, 1024), how)
        # No memory for a table and no waiting: everything as before on
        # the chains there are, and a free pays for it.
        got = run(100000, "nowait", "fail")
        self.assertEqual((got["made"]["chains"], got["made"]["tables"],
                          got["end"]["tables"], got["all"]["dtors"]),
                         (1024, 1, 0, 100000))
        self.assertGreater(got["frees"]["locked"], 100000 // 5)
        # The most chains there are; more variables make the chains long.
        # 2334 left fit 65536 chains, in one table, not four after
        # another.
        got = run(700000)
        self.assertEqual((got["made"]["chains"], got["made"]["tables"],
                          got["all"]["chains"], got["end"]["tables"],
                          got["end"]["chains"], got["all"]["dtors"]),
                         (1 << 20, 6, 65536, 1, 1024, 700000))
        # The three ways out while the fourth table is being filled; 110
        # left fit the smallest table.
        got = run(100000, "wait", "-", 30000)
        self.assertEqual((got["made"]["made"], got["made"]["chains"],
                          got["made"]["filling"], got["all"]["chains"],
                          got["end"]["tables"], got["all"]["dtors"]),
                         (32769, 65536, 1, 1024, 1, 32769))
        # free_all gives the mutex up between the pieces of its walk,
        # and another CPU begins a table just then: the walk starts
        # again and still frees every variable of its id, whether the
        # table is just begun, half filled (some chains ahead of the
        # walk are in it already) or complete when it goes on.
        for more, filling in ((0, 1), (100, 1), (5000, 0)):
            got = run("walk", more)["walk"]
            self.assertEqual((got["walk"], got["dtors"], got["wrong"],
                              got["bad"], got["chains"]),
                             (32760, 32760, 0, 0, 65536), more)
            self.assertEqual(got["left"], got["others"], more)
            # Objects freed in the middle of the walk: most from chains
            # it had not come to, none with a variable left behind, and
            # the id is followed no longer when the walk is over.
            self.assertGreater(got["freed"], 32, more)
            self.assertLess(got["freed"], 64, more)
            self.assertEqual((got["late"], got["followed"]), (0, 0), more)
            self.assertGreater(got["others"], 5000 + more, more)
            self.assertEqual(got["filling"], filling, more)

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_probe_site_as_compiled(self):
        # The kernel side writes a probe site of a patch only while it is
        # the instruction sys/sdt.h compiled there: the bytes it compares
        # with are that instruction's.
        md = read(MD)
        m = re.search(r"livepatch_md_made\[LIVEPATCH_JMP_LEN\] =\s*"
                      r"\{([^}]*)\}", md)
        at = m.start()
        made = bytes(int(x, 16) for x in m.group(1).replace(",", " ").split())
        name = re.search(r"_SDT_ASM_PATCH_INSTR \((.*?)\):", md[:at]).group(1)
        tmp = tempfile.mkdtemp(prefix="kpb-site.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "site.s")
        with open(src, "w") as f:
            f.write("\t.text\n\t%s\n" % name)
        subprocess.check_call([CC, "-c", "-o", src[:-2] + ".o", src])
        obj = elf.ElfFile(src[:-2] + ".o")
        self.addCleanup(obj.close)
        text = [s for s in obj.sections if s.name == ".text"][0]
        self.assertEqual(bytes(text.data), made)
        self.assertEqual(len(made), 5)

    SITES_HARNESS = r"""
#include <sys/queue.h>
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define	KASSERT(c, m)	assert(c)
#define	__XSTRING(x)	#x
#define	LIVEPATCH_TEXT_MAX	16
#define	LIVEPATCH_JMP		0xe9
#define	LIVEPATCH_JMP_LEN	5
#define	__unused	__attribute__((unused))
#define	smp_started	1
#define	mtx_owned(m)	((void)(m), inside)

struct sdt_tracepoint;
struct sdt_probe { STAILQ_HEAD(, sdt_tracepoint) tracepoint_list; };
struct sdt_tracepoint {
	struct sdt_probe *probe;
	uintptr_t patchpoint;
	uintptr_t target;
	STAILQ_ENTRY(sdt_tracepoint) tracepoint_entry;
};
struct text_claim { uintptr_t lo, hi; };
struct file { uint8_t *address; size_t size; struct sdt_tracepoint *set, *end;
    unsigned int modules; const char *filename; };
typedef struct file *linker_file_t;
typedef unsigned int u_int;
struct livepatch_file {
	TAILQ_ENTRY(livepatch_file) link;
	uintptr_t code_lo, code_hi;
	const void *sites, *sites_end, *modsites;
	uintptr_t *modsite_own;
	size_t nmodsites;
	linker_file_t lf;
	bool dying;
	u_int nmodules;
};
struct livepatch_target;
struct livepatch_rv { struct livepatch_file *file; };
static TAILQ_HEAD(, livepatch_file) livepatch_files =
    TAILQ_HEAD_INITIALIZER(livepatch_files);
static const struct sdt_tracepoint *livepatch_ksites, *livepatch_ksites_end;
static unsigned long livepatch_sites_followed, livepatch_sites_written;
static bool inside;
static int smp_ipi_mtx;

/* The write that sdt was kept from. */
static uintptr_t kept;
static int keptbyte;

#define	TEXT_DEFERRED_LEN	16
static size_t
text_deferred_bytes(uintptr_t addr, uint8_t bytes[TEXT_DEFERRED_LEN])
{
	if (addr != kept)
		return (0);
	memset(bytes, keptbyte, 5);
	if (keptbyte == 0x66)
		memcpy(bytes, "\x66\x0f\x1f\x04", 5);
	return (5);
}
static void
le32enc(void *p, uint32_t v)
{
	memcpy(p, &v, 4);
}
static void
livepatch_md_write(uintptr_t addr, const uint8_t *bytes, size_t len)
{
	assert(inside);
	memcpy((void *)addr, bytes, len);
}
/* As in sys/x86/x86/sdt_machdep.c, less the check of the distance. */
static bool
sdt_tracepoint_valid(uintptr_t patchpoint, uintptr_t target)
{
	return (patchpoint != 0 && target != 0);
}
static int
linker_file_lookup_set(linker_file_t lf, const char *name,
    struct sdt_tracepoint **start, struct sdt_tracepoint **stop, int *count)
{
	(void)name;
	(void)count;
	if (lf->set == NULL)
		return (1);
	*start = lf->set;
	*stop = lf->end;
	return (0);
}

/* For livepatch_link_stays(). */
static void probe_loaded(void) {}
static void sdt_probe_stub(void) {}
static void (*sdt_probe_func)(void) = sdt_probe_stub;
#define	sx_xlock(l)	((void)0)
#define	sx_xunlock(l)	((void)0)
static struct livepatch_file *livepatch_file_find(linker_file_t lf);
static u_int
livepatch_modules(linker_file_t lf)
{
	return (lf->modules);
}
static void livepatch_sites(const struct text_claim *c, size_t n);
static int
livepatch_rv_simple(int (*work)(struct livepatch_rv *),
    struct livepatch_file *f, struct livepatch_target *t, size_t *countp,
    const char **whatp)
{
	struct livepatch_rv rv = { f };
	int error;

	assert(t == NULL && countp == NULL && whatp == NULL);
	inside = true;
	error = work(&rv);
	livepatch_sites(NULL, 0);
	inside = false;
	return (error);
}

%(body)s

static struct livepatch_file *
livepatch_file_find(linker_file_t lf)
{
	struct livepatch_file *f;

	TAILQ_FOREACH(f, &livepatch_files, link) {
		if (f->lf == lf)
			return (f);
	}
	return (NULL);
}

/* A module with two probes, a patch with a site of each and one more. */
static union { uint8_t text[256]; struct sdt_probe probes[2]; } mod;
_Static_assert(sizeof(mod.probes) <= 32, "the probes are in the code");
static uint8_t patch[256], other[16];
#define	A(p)	((uintptr_t)(p))

static struct sdt_tracepoint modset[] = {
	/* One that sdt cannot write is not the one to follow. */
	{ &mod.probes[0], 0, 0, { NULL } },
	{ &mod.probes[0], A(mod.text + 32), A(mod.text + 60), { NULL } },
	{ &mod.probes[0], A(mod.text + 70), A(mod.text + 90), { NULL } },
};
static struct sdt_tracepoint ours[] = {
	{ &mod.probes[0], A(patch + 16), A(patch + 100), { NULL } },
	{ &mod.probes[1], A(patch + 32), A(patch + 110), { NULL } },
	{ &mod.probes[0], A(patch + 48), A(patch + 120), { NULL } },
	/* Damaged: a site and a target outside the code of the patch. */
	{ &mod.probes[0], A(other), A(patch + 120), { NULL } },
	{ &mod.probes[0], A(patch + 64), A(other), { NULL } },
};
#define	NOURS	(sizeof(ours) / sizeof(ours[0]))

/* sdt puts back one nop, as since December 2026, and not five. */
static bool single;

/* sdt's write at a site of the module. */
static void
sdt(size_t at, bool on)
{
	uint8_t b[5];

	if (on)
		livepatch_md_redirect(b, A(mod.text + at), A(mod.text + 60), 0);
	else if (single)
		livepatch_md_tracepoint_nop(b);
	else
		memset(b, 0x90, 5);
	inside = true;
	livepatch_write_seen(A(mod.text + at), b, 5);
	inside = false;
	memcpy(mod.text + at, b, 5);
}

/* The end of a stop. */
static void
stop(const struct text_claim *c, size_t n)
{
	inside = true;
	livepatch_sites(c, n);
	inside = false;
}

/* n: the nop, j: the jump of this site, x: anything else. */
static void
show(const char *what)
{
	uint8_t jump[16];
	size_t i;

	printf("%%s ", what);
	for (i = 0; i < NOURS; i++) {
		livepatch_md_redirect(jump, ours[i].patchpoint, ours[i].target,
		    0);
		putchar(livepatch_md_tracepoint_made(ours[i].patchpoint) ? 'n' :
		    memcmp((void *)ours[i].patchpoint, jump, 5) == 0 ? 'j' :
		    'x');
	}
	printf(" %%lu %%lu\n", livepatch_sites_followed,
	    livepatch_sites_written);
}

/* sdt's handler of kld_unload_try: the sites leave the lists. */
static void
forget(void)
{
	STAILQ_INIT(&mod.probes[0].tracepoint_list);
	STAILQ_INIT(&mod.probes[1].tracepoint_list);
}

/*
 * An unload of the patch that is refused half way.  Its sites are in the
 * lists of sdt here.  mode 0: sdt is not loaded; 1: refused before sdt was
 * asked; 2: after that; 3: when a module of the file is gone.
 */
static void
stays(const char *what, int mode)
{
	struct file lf = { patch, sizeof(patch), NULL, NULL, 2, "p.ko" };
	struct livepatch_file f = { .code_lo = A(patch),
	    .code_hi = A(patch) + sizeof(patch), .sites = ours,
	    .sites_end = ours + NOURS, .lf = &lf, .dying = true,
	    .nmodules = 2 };
	uint8_t jump[16];
	size_t i;

	TAILQ_INIT(&livepatch_files);
	TAILQ_INSERT_TAIL(&livepatch_files, &f, link);
	sdt_probe_func = mode == 0 ? sdt_probe_stub : probe_loaded;
	/* The probe is on, and so is its site in the kernel's code. */
	livepatch_ksites = &modset[1];
	livepatch_ksites_end = &modset[2];
	memcpy(mod.text + 32, "\xe9\0\0\0\0", 5);
	forget();
	for (i = 0; i < NOURS; i++) {
		(void)livepatch_md_tracepoint_nop((void *)ours[i].patchpoint);
		STAILQ_INSERT_HEAD(&ours[i].probe->tracepoint_list, &ours[i],
		    tracepoint_entry);
	}
	livepatch_md_redirect(jump, ours[0].patchpoint, ours[0].target, 0);
	memcpy((void *)ours[0].patchpoint, jump, 5);
	if (mode == 0 || mode >= 2)
		forget();
	if (mode == 3)
		lf.modules--;
	livepatch_sites_written = 0;
	fflush(stdout);
	livepatch_link_stays(&lf);
	stop(NULL, 0);
	printf("dying=%%d sites=%%d ", f.dying, f.sites != NULL);
	show(what);
}

int
main(int argc, char **argv __unused)
{
	struct file lf = { mod.text, sizeof(mod.text), modset, modset + 3,
	    1, "m.ko" };
	struct livepatch_file f = { .code_lo = A(patch),
	    .code_hi = A(patch) + sizeof(patch), .modsites = ours };
	struct text_claim claim = { A(mod.text + 32), A(mod.text + 37) };
	uintptr_t own[NOURS] = { 0 };
	uint8_t jump[16], trap = 0xcc;
	size_t i;

	single = argc > 1;
	for (i = 0; i < NOURS; i++)
		(void)livepatch_md_tracepoint_nop((void *)ours[i].patchpoint);
	(void)livepatch_md_tracepoint_nop(mod.text + 32);
	(void)livepatch_md_tracepoint_nop(mod.text + 70);
	f.modsite_own = own;
	f.nmodsites = NOURS;
	TAILQ_INSERT_TAIL(&livepatch_files, &f, link);

	sdt(32, true);
	show("unbound");
	sdt(32, false);
	livepatch_modsites(&f, &lf, true);
	printf("own %%d %%d %%d\n", own[0] == A(mod.text + 32), own[1] == 0,
	    own[2] == own[0]);
	sdt(70, true);			/* the probe's other site */
	sdt(70, false);
	livepatch_write_seen(A(mod.text + 32), &trap, 1);	/* fbt */
	/* kinst, which puts back a branch: no other CPU waits for it. */
	livepatch_md_redirect(jump, A(mod.text + 32), A(mod.text + 60), 0);
	livepatch_write_seen(A(mod.text + 32), jump, 5);
	show("others");
	sdt(32, true);
	show("on");
	sdt(32, true);
	stop(NULL, 0);
	show("again");
	sdt(32, false);
	show("off");
	sdt(32, false);
	show("off2");

	/* Enabled before the patch: at the end of the stop. */
	memcpy(mod.text + 32, "\xe9\0\0\0\0", 5);
	stop(NULL, 0);
	show("stop");
	sdt(32, false);
	show("off");
	/* The place in the bytes of our own jump tells nothing... */
	memcpy(mod.text + 32, "\xe9\0\0\0\0", 5);
	stop(&claim, 1);
	show("claimed");
	/* ...but by the write that was kept out of it. */
	kept = A(mod.text + 32);
	keptbyte = single ? 0x66 : 0x90;
	stop(&claim, 1);
	show("kept-off");
	keptbyte = 0xe9;
	stop(&claim, 1);
	show("kept-on");
	sdt(32, false);
	kept = 0;

	/* The module goes, and one without probes comes. */
	livepatch_modsites(&f, &lf, false);
	sdt(32, true);
	stop(NULL, 0);
	show("gone");
	lf.set = NULL;
	livepatch_modsites(&f, &lf, true);
	stop(NULL, 0);
	show("bare");
	livepatch_sites_followed = 0;
	stays("no-sdt", 0);
	stays("before", 1);
	stays("after", 2);
	stays("half", 3);
	return (0);
}
"""

    # Fail points as sys/kern/kern_fail.c has them: a setting stays in one
    # list for all of them until its fail point has another or none.
    FAIL_HARNESS = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define SYSCTL_HANDLER_ARGS	struct sysctl_oid *oidp
#define __noinline __attribute__((__noinline__))
typedef struct { void **start, **stop; } *linker_file_t;
struct setting;
struct fail_point { struct setting * volatile fp_setting; int gone; };
struct setting { struct setting *next; struct fail_point *parent; };
struct sysctl_oid { int (*oid_handler)(SYSCTL_HANDLER_ARGS); void *oid_arg1; };
static struct setting *garbage;
static int fail_point_sysctl(SYSCTL_HANDLER_ARGS) { return (0); }
static int fail_point_sysctl_status(SYSCTL_HANDLER_ARGS) { return (0); }
static int sysctl_handle_int(SYSCTL_HANDLER_ARGS) { return (0); }
static void
collect(void)
{
	struct setting **p, *s;

	for (p = &garbage; (s = *p) != NULL;) {
		if (s->parent->gone)
			printf("looked up in memory that is gone\n");
		if (s->parent->fp_setting != s) {
			*p = s->next;
			free(s);
		} else
			p = &s->next;
	}
}
static void
set(struct fail_point *fp)
{
	struct setting *s = malloc(sizeof(*s));

	s->parent = fp;
	s->next = garbage;
	garbage = s;
	fp->fp_setting = s;
	collect();
}
/* Its fail_point_drain() puts the setting back that it takes away. */
static void
fail_point_destroy(struct fail_point *fp)
{
	collect();
}
static int
linker_file_lookup_set(linker_file_t lf, const char *name, void *first,
    void *last, int *count)
{
	if (strcmp(name, "sysctl_set") != 0 || lf->start == NULL)
		return (2);
	memcpy(first, &lf->start, sizeof(void *));
	memcpy(last, &lf->stop, sizeof(void *));
	return (0);
}
%(body)s
int
main(int argc, char **argv)
{
	struct fail_point other = { 0 }, a = { 0 }, b = { 0 };
	int limit = 5, n;
	struct sysctl_oid oids[] = {
		{ sysctl_handle_int, &limit },
		{ fail_point_sysctl, &a },
		{ fail_point_sysctl_status, &a },
		{ fail_point_sysctl, &b },
	};
	void *entries[] = { &oids[0], &oids[1], &oids[2], &oids[3] };
	__typeof__(*(linker_file_t)0) lf = { entries, entries + 4 }, bare = { 0 };
	struct setting *s;

	set(&other);
	set(&a);
	livepatch_fail_points_gone(&bare);
	if (argc == 1)
		livepatch_fail_points_gone(&lf);
	a.gone = b.gone = 1;
	collect();
	for (n = 0, s = garbage; s != NULL; s = s->next)
		n++;
	printf("%%d left, %%d, %%d\n", n, other.fp_setting == garbage, limit);
	return (0);
}
"""

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_fail_points_go_with_the_patch(self):
        mi = read(MI)
        i = mi.index("static __noinline void\nlivepatch_fail_points_gone(")
        tmp = tempfile.mkdtemp(prefix="kpb-fail.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "fail.c")
        with open(src, "w") as f:
            f.write(self.FAIL_HARNESS % {
                "body": mi[i:mi.index("\n}\n", i) + 3]})
        exe = os.path.join(tmp, "fail")
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-o", exe, src], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        out = [subprocess.run([exe] + arg, stdout=subprocess.PIPE,
                              universal_newlines=True).stdout
               for arg in ([], ["without"])]
        self.assertEqual(out, ["1 left, 1, 5\n",
                               "looked up in memory that is gone\n"
                               "2 left, 0, 5\n"])
        # Not for a file that failed to load: its relocations may be
        # missing.  And after the lock is dropped.
        self.assertRegex(mi, r"(?s)\n\tsx_xunlock\(&livepatch_lock\);\n"
                         r"\tfree\(m, .{,300}\n\tif \(f->linked\)\n"
                         r"\t\tlivepatch_fail_points_gone\(lf\);\n"
                         r"\tlivepatch_file_free\(f\);\n}\n")
        # The tool knows such a kernel by the name.
        self.assertEqual(build._LETS_GO, "livepatch_fail_points_gone")

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_sites_of_a_module_s_probes(self):
        # livepatch_modsites(), livepatch_write_seen() and
        # livepatch_sites() as they are in the kernel: the sites of the
        # patch follow the one of their probe in the module.  And
        # livepatch_link_stays(): sites that sdt has forgotten are off.
        def body(path, name):
            code = read(path)
            m = re.search(r"^(static )?[a-z_ ]+\n%s\(" % name, code, re.M)
            return code[m.start():code.index("\n}\n", m.start()) + 3]

        md = read(MD)
        i = md.index("static const uint8_t livepatch_md_made[")
        parts = [md[i:md.index(";\n", i) + 2]]
        parts += [body(MD, n) for n in (
            "livepatch_md_tracepoint_on", "livepatch_md_tracepoint_made",
            "livepatch_md_tracepoint_nop", "livepatch_md_tracepoint_write",
            "livepatch_md_redirect", "livepatch_md_site_jump")]
        parts += [body(MI, n) for n in (
            "livepatch_in_file", "livepatch_modsites", "livepatch_site_jump",
            "livepatch_write_seen", "livepatch_site_on",
            "livepatch_probe_on", "livepatch_sites",
            "livepatch_sites_forgotten", "livepatch_rv_silence",
            "livepatch_link_stays")]
        tmp = tempfile.mkdtemp(prefix="kpb-sites.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "sites.c")
        with open(src, "w") as f:
            f.write(self.SITES_HARNESS % {"body": "\n".join(parts)})
        exe = os.path.join(tmp, "sites")
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-o", exe, src], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        # what, the five sites, writes that followed, writes by a stop
        expected = [
            "unbound nnnnn 0 0",
            "own 1 1 1",
            "others nnnnn 0 0",
            "on jnjnn 2 0",
            "again jnjnn 2 0",
            "off nnnnn 4 0",
            "off2 nnnnn 4 0",
            "stop jnjnn 4 2",
            "off nnnnn 6 2",
            "claimed nnnnn 6 2",
            "kept-off nnnnn 6 2",
            "kept-on jnjnn 6 4",
            "gone nnnnn 8 4",
            "bare nnnnn 8 4",
            "dying=0 sites=1 no-sdt jnjnn 0 1",
            "dying=0 sites=1 before jnjnn 0 1",
            "livepatch: p.ko stays loaded; the SDT probes in its code are "
            "silent until it is loaded again",
            "dying=0 sites=0 after nnnnn 0 0",
            # Its sets are not used again, but the sites are still sdt's.
            "dying=1 sites=1 half jnjnn 0 1"]
        for args in ([], ["one-nop"]):
            p = subprocess.run([exe] + args, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stdout)
            self.assertEqual(p.stdout.splitlines(), expected, args)

    # -- the machine-dependent part of a switch thread by thread -------------

    TD_FLAGS = 0x10c            # offsetof(struct thread, td_flags), here
    TDF = 0x00400000            # TDF_LIVEPATCH, here

    def md_harness(self, tmp):
        """Compile livepatch_md_entry() and livepatch_md_stub() as they
        are in the kernel file into a program that answers on stdin:
        'E HEX' with the length and whether one instruction makes it,
        'C SIZE LEN HEX' with the error of livepatch_md_check(),
        'U NAME' with livepatch_md_untouchable(),
        'R HEX' with livepatch_md_retaddr() of the address behind those
        bytes and where the call they end with goes, from there ('-':
        livepatch_md_call_target() gives none),
        'F HEX' with livepatch_framed(),
        'I HEX' with the length of the instruction there and where it
        jumps, from its start ('-': it is no jump),
        'J LEN HEX' with what livepatch_md_entry_jumps() says of a
        function whose first LEN bytes run in a stub ('-': nothing),
        'O FROM LO HI HEX' with where livepatch_md_copy() says that a
        context at byte FROM of those bytes goes on in (LO, HI],
        'S AT ON OFF HEX RESUME' with the error and the code."""
        md = read(MD)
        defines = re.findall(r"(?m)^#define\tLIVEPATCH_\w+\t.*$", md)
        header = read(HEADER)
        defines += re.findall(
            r"(?m)^#define\tLIVEPATCH_(?:TEXT_MAX\t16|STUB_SIZE\t.*)$",
            header)
        self.assertEqual(len(defines), 24, defines)
        body = md[md.index("uintptr_t\nlivepatch_md_copy("):]
        src = os.path.join(tmp, "md.c")
        with open(src, "w") as f:
            f.write("""\
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
struct thread { char pad[%d]; int td_flags; };
struct pcpu { struct thread *pc_curthread; };
#define TDF_LIVEPATCH %#x
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#define MAX(a, b) ((a) > (b) ? (a) : (b))
#define nitems(x) (sizeof(x) / sizeof((x)[0]))
#define __unused __attribute__((unused))
typedef unsigned int u_int;
static void le32enc(void *p, uint32_t v) { memcpy(p, &v, 4); }
static uint32_t le32dec(const void *p) { uint32_t v; memcpy(&v, p, 4); return (v); }
%s
%s
%s
%s
static size_t unhex(const char *s, uint8_t *out, size_t max)
{
	size_t n;
	unsigned b;

	for (n = 0; n < max && sscanf(s + 2 * n, "%%2x", &b) == 1; n++)
		out[n] = b;
	return (n);
}
int main(void)
{
	char line[512], hex[256];
	uint8_t in[64], code[LIVEPATCH_STUB_SIZE], *copy;
	unsigned long at, on, off, resume;
	const char *why;
	size_t i, len, n, size;
	long to;
	int error;

	while (fgets(line, sizeof(line), stdin) != NULL) {
		if (sscanf(line, "E %%255s", hex) == 1) {
			n = unhex(hex, in, sizeof(in));
			printf("%%zu %%d\\n", livepatch_md_entry(in, n),
			    (int)livepatch_md_entry_single(in, n));
		} else if (sscanf(line, "C %%zu %%zu %%255s", &size, &len,
		    hex) == 3) {
			memset(in, 0x90, sizeof(in));
			unhex(hex, in, sizeof(in));
			printf("%%d\\n", livepatch_md_check((uintptr_t)in, size,
			    len, &why));
		} else if (sscanf(line, "U %%255s", hex) == 1) {
			printf("%%d\\n", livepatch_md_untouchable(hex) !=
			    NULL);
		} else if (sscanf(line, "R %%255s", hex) == 1) {
			n = unhex(hex, in, sizeof(in));
			at = (unsigned long)in + n;
			on = livepatch_md_call_target(at, (uintptr_t)in);
			printf("%%d ", (int)livepatch_md_retaddr(at,
			    (uintptr_t)in));
			if (on == 0)
				printf("-\\n");
			else
				printf("%%ld\\n", (long)(on - at));
		} else if (sscanf(line, "I %%255s", hex) == 1) {
			n = unhex(hex, in, sizeof(in));
			len = livepatch_md_insn(in, n, &size);
			printf("%%zu ", len);
			if (size == 0) {
				printf("-\\n");
				continue;
			}
			to = size == 1 ? (int8_t)in[len - 1] :
			    (int32_t)le32dec(in + len - 4);
			printf("%%ld\\n", (long)len + to);
		} else if (sscanf(line, "J %%zu %%255s", &len, hex) == 2) {
			n = unhex(hex, in, sizeof(in));
			why = livepatch_md_entry_jumps(in, n, len);
			printf("%%s\\n", why == NULL ? "-" : why);
		} else if (sscanf(line, "F %%255s", hex) == 1) {
			n = unhex(hex, in, sizeof(in));
			printf("%%d\\n", (int)livepatch_framed(in, n));
		} else if (sscanf(line, "O %%zu %%lx %%lx %%255s", &len, &on,
		    &off, hex) == 4) {
			/* Right before the end of what can be read. */
			n = strlen(hex) / 2;
			copy = malloc(n);
			unhex(hex, copy, n);
			printf("%%lx\\n", (unsigned long)livepatch_md_copy(
			    (uintptr_t)copy + len, (uintptr_t)copy + n, on,
			    off));
			free(copy);
		} else if (sscanf(line, "S %%lx %%lx %%lx %%255s %%lx", &at, &on,
		    &off, hex, &resume) == 5) {
			n = unhex(hex, in, sizeof(in));
			error = livepatch_md_stub(code, at, on, off, in, n,
			    resume);
			printf("%%d ", error);
			for (i = 0; i < sizeof(code); i++)
				printf("%%02x", code[i]);
			printf("\\n");
		}
	}
	return (0);
}
""" % (self.TD_FLAGS, self.TDF, "\n".join(defines), frame_steps(), body,
       frame_walk()))
        exe = os.path.join(tmp, "md")
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-o", exe, src], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)

        def ask(lines):
            q = subprocess.run([exe], input="".join(l + "\n" for l in lines),
                               stdout=subprocess.PIPE,
                               universal_newlines=True)
            self.assertEqual(q.returncode, 0)
            out = q.stdout.split("\n")[:-1]
            self.assertEqual(len(out), len(lines))
            return out
        return ask

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_breakpoint_in_the_bytes_to_replace(self):
        # DTrace's fbt and kinst put a breakpoint over the first byte of
        # an instruction.  One in the bytes a jump would replace refuses
        # the function; the same byte inside an instruction does not, as
        # long as the instructions can be told apart.
        import errno
        cases = (
            (4, 0, "554889e5", errno.EINVAL),           # too short
            (64, 17, "554889e5", errno.EINVAL),         # more than fits
            (6, 7, "554889e5", errno.EINVAL),           # more than it has
            (64, 0, "554889e54157", 0),
            (64, 0, "cc4889e54157", errno.EBUSY),       # at the entry
            (64, 0, "55cc89e54157", 0),                 # first byte only
            (64, 5, "55cc89e54157", errno.EBUSY),       # second instruction
            (64, 5, "554889e5cc57", errno.EBUSY),       # third
            (64, 5, "554889e541cc", 0),         # the jump ends before it
            (64, 6, "554889e54157cc", 0),
            (64, 7, "554889e54157cc", errno.EBUSY),
            (6, 5, "b8cc000000c3", 0),                  # mov $0xcc, %eax
            (64, 5, "4881eccc000000", 0),               # sub $0xcc, %rsp
            (64, 5, "0f1f440000cc", 0),                 # after the nop
            (64, 6, "0f1f440000cc", errno.EBUSY),
            (64, 5, "55e8cc000000", 0),                 # call rel32
            (64, 5, "55e800000000cc", 0),
            (64, 7, "55e800000000cc", errno.EBUSY),
            # enter is not known here: every byte from there on.
            (64, 5, "55c8cc000000", errno.EBUSY),
            (64, 5, "55c800000000cc", 0),
        )
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            ask = self.md_harness(tmp)
            out = ask(["C %d %d %s" % c[:3] for c in cases])
            for c, got in zip(cases, out):
                self.assertEqual(int(got), c[3], c)
        finally:
            shutil.rmtree(tmp)

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_calls_and_frames(self):
        # What tells a return address left over on a stack from a live
        # one: the call before it must name a function (and not be
        # readable as a call through a pointer too), and that function
        # must make its frame before anything else.
        calls = (
            ("e800010000", 1, "256"),                   # call rel32
            ("90e8fbffffff", 1, "-5"),                  # backwards
            ("e8000100", 0, "-"),                       # too short
            ("ffd0", 1, "-"),                           # call *%rax
            ("41ffd3", 1, "-"),                         # call *%r11
            ("ff5510", 1, "-"),                         # call *0x10(%rbp)
            ("ff1500010000", 1, "-"),                   # call *(%rip)
            ("ff9424000100", 0, "-"),                   # one byte short
            ("ff942400010000", 1, "-"),                 # call *0x100(%rsp)
            ("b800010000", 0, "-"),                     # mov: no call
            # Both: a call of an address whose last bytes read as a
            # call through a pointer.  A return address, but not one
            # whose function is known.
            ("e80000ffd0", 1, "-"),
            ("e8ff5510", 1, "-"),
            ("e800ff5510", 1, "-"),
            ("e8ff942400010000", 1, "-"),
            # A probe of kinst on a call: the breakpoint is a call whose
            # function is not known.
            ("cc00010000", 1, "-"), ("ccd0", 1, "-"),
            ("41ccd3", 1, "-"), ("41ffd3", 1, "-"),
            ("cc1500010000", 1, "-"), ("cc942400010000", 1, "-"),
            ("e80000ccd0", 1, "-"),
            # On another instruction, or between functions.
            ("ccc3", 0, "-"), ("cc", 0, "-"), ("cc55", 0, "-"),
            ("cccccccccc", 0, "-"), ("90cccccccccc", 0, "-"),
        )
        frames = (
            ("554889e5", 1), ("554889e54157", 1),
            ("f30f1efa554889e5", 1),                    # endbr64
            ("0f1f440000554889e5", 1),                  # the nop of five
            ("f30f1efa0f1f440000554889e5", 1),
            ("9090554889e5", 1),
            ("554889", 0), ("", 0),
            ("55488bec", 0),                    # the other encoding: no
            ("4883ec18", 0),                            # sub $24, %rsp
            ("e900010000554889e5", 0),                  # a patch's jump
            ("cc4889e5", 0),                            # a probe
            # Something first, that no call is part of.
            ("31c0554889e5", 1), ("4889f8554889e5", 1),
            ("85ff7404554889e5c3", 1),                  # a test and a way
            ("85ff7504554889e5c3", 1),                  # out, both ways
            ("85ff7401c3554889e5", 1),
            ("eb0190554889e5", 1),
            ("85ff740590554889e50f0b", 1),              # ud2: none goes on
            ("85ff7406554889e5c3", 0),                  # leaves the bytes
            ("eb05554889e5", 0), ("ebf9554889e5", 0),
            ("e800000000554889e5", 0),                  # a call
            ("85ff740590554889e5e800000000", 0),
            ("ffd0554889e5", 0), ("ffe0554889e5", 0),   # by a pointer
            ("85ff7401cc554889e5", 0),                  # a probe
            ("0fa2554889e5", 0),                        # cpuid: not known
            ("c3", 0), ("31c0c3", 0), ("0f0b", 0),      # no frame at all
            # The frame would not stand below the return address, or not
            # name the caller's.
            ("53554889e5", 0), ("4153554889e5", 0), ("6a00554889e5", 0),
            ("ff37554889e5", 0), ("5b554889e5", 0),
            ("4883ec08554889e5", 0), ("488d6424f8554889e5", 0),
            ("4889fd554889e5", 0), ("bd01000000554889e5", 0),
            ("4987ec554889e5", 0), ("480fcd554889e5", 0),
            ("490fcd554889e5", 1),                      # bswap %r13
            ("41bd01000000554889e5", 1),                # mov $1, %r13d
            ("4889e0554889e5", 0),                      # mov %rsp, %rax
            ("488b442408554889e5", 1),                  # mov 8(%rsp), %rax
            ("4883670810554889e5", 1),                  # andq $16, 8(%rdi)
            ("49c1ec03554889e5", 1),                    # shr $3, %r12
            ("48c1ed03554889e5", 0),                    # shr $3, %rbp
            ("65488b042500000000554889e5", 1),          # mov %gs:0, %rax
        )
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            ask = self.md_harness(tmp)
            out = ask(["R " + c[0] for c in calls])
            for c, got in zip(calls, out):
                self.assertEqual(got, "%d %s" % c[1:], c)
            out = ask(["F " + (c[0] or "-") for c in frames])
            for c, got in zip(frames, out):
                self.assertEqual(int(got), c[1], c)
        finally:
            shutil.rmtree(tmp)

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_copies_of_kinst(self):
        # A context in kinst's copy of an instruction: the address behind
        # the jump that follows the copy says where it goes on.
        lo, hi = 0xffffffff80401000, 0xffffffff80401040

        def tramp(insn, to, fill=32):
            code = insn + "ff2500000000" + struct.pack("<Q", to).hex()
            return code + "cc" * (fill - len(code) // 2)

        load, far = "8b07", "2e" * 7 + "488b842400010000"   # 2 and 15 bytes
        self.assertEqual(len(far), 30)
        # A constant that reads as such a jump with an address behind it.
        false = "48b8ff2500000000" + "0000"
        cases = [
            # On the instruction, and on the jump behind it.
            (0, load, lo + 6, lo + 6), (2, load, lo + 6, lo + 6),
            (0, far, lo + 0x1f, lo + 0x1f), (15, far, lo + 0x1f, lo + 0x1f),
            # Behind the first instruction, and at the end of the last;
            # the start is behind the last of the function before.
            (0, "55", lo + 1, lo + 1), (0, "c3", hi, hi), (0, "c3", lo, 0),
            (0, load, hi + 1, 0), (0, load, 0, 0),
            (0, false, lo + 10, lo + 10), (0, "f3" * 9 + "a4", lo + 9,
                                           lo + 9),
        ]
        # Memory that holds no copy, and what is left of one there when a
        # shorter one has been written over it.
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        self.addCleanup(shutil.rmtree, tmp, True)
        ask = self.md_harness(tmp)
        lines = ["O %d %x %x %s" % (at, lo, hi, tramp(insn, to))
                 for at, insn, to, _ in cases]
        want = ["%x" % w for _, _, _, w in cases]
        lines += ["O %d %x %x %s" % (at, lo, hi, "cc" * n)
                  for at, n in ((0, 32), (31, 32), (0, 1), (0, 4096 // 64))]
        want += ["0"] * 4
        # Behind the jump of a shorter copy: another's, or nobody's.
        lines.append("O 7 %x %x %s" % (lo, hi, tramp(load, lo + 6)))
        want.append("0")
        # The jump at the very end of the memory, and one that is cut off.
        whole = tramp(load, lo + 6, 16)
        for cut, w in ((0, lo + 6), (1, 0), (8, 0), (9, 0), (15, 0)):
            lines.append("O 0 %x %x %s" % (
                lo, hi, whole[:len(whole) - 2 * cut]))
            want.append("%x" % w)
        self.assertEqual(ask(lines), want)

    STALE_HARNESS = r"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

/* Made-up code: three functions of the kernel, a leaf and a patch. */
#define	KERNBASE	0x10000UL
#define	F_SCHED		0x10000UL	/* makes its frame first */
#define	F_MI		0x10100UL	/* the same */
#define	F_ASM		0x10200UL	/* has no frame */
#define	LEAF		0x30000UL	/* makes its frame first */
#define	SWITCH_RET	(F_SCHED + 0x40)
#define	SWITCH_RET_ASM	(F_ASM + 0x40)
#define	NOT_A_RET	(F_SCHED + 0x50)
#define	RET_MI		(F_MI + 0x30)
#define	RET_ASM		(F_ASM + 0x30)
#define	V_DIRECT	0x20015UL	/* after a call of LEAF */
#define	V_PTR		0x20025UL	/* after a call through a pointer */
#define	TRAP		0x7777UL	/* where a saved context lies */

#define	LIVEPATCH_ADDR(v)	((uintptr_t)(v))
struct livepatch_range {
	uintptr_t lo, hi;
};
static int livepatch_unwind;

static bool
livepatch_md_trappc(const uintptr_t *w, uintptr_t top)
{
	(void)top;
	return (*w == TRAP);
}

static uintptr_t
livepatch_call_target(const struct livepatch_range *r, uintptr_t v)
{
	(void)r;
	return (v == V_DIRECT ? LEAF : 0);
}

static bool
livepatch_md_retaddr(uintptr_t v, uintptr_t lo)
{
	return (v > lo && (v == SWITCH_RET || v == SWITCH_RET_ASM ||
	    v == RET_MI || v == RET_ASM || v == V_DIRECT || v == V_PTR));
}

static uintptr_t
livepatch_func_of(uintptr_t a, size_t *size __attribute__((unused)))
{
	return (a >= KERNBASE && a < F_ASM + 0x100 ? a & ~0xffUL : 0);
}

static bool
livepatch_entry_framed(uintptr_t t)
{
	return (t == F_SCHED || t == F_MI || t == LEAF);
}

uintptr_t livepatch_md_frame_up(uintptr_t fp, uintptr_t top);
%(frame_up)s
%(stale)s

/*
 * A thread that is switched out, its stack from the lowest word: the
 * return address of the switch (0), the storage of F_SCHED (1-9), its
 * frame (10), what F_MI keeps (12-15), the frame of F_MI (16), what the
 * code without a frame keeps (18-23), the last frame (24), and a word
 * above the chain (26).  Each line: the word, kern.patch.unwind, where
 * the return address of the switch lies (-1: not known), what it is,
 * and whether saved contexts lie between the frames.
 */
int
main(void)
{
	struct livepatch_range r = { 0x20000, 0x20100 };
	uintptr_t st[32];
	char line[200], first[16];
	int w, unwind, inner, trap;

	while (fgets(line, sizeof(line), stdin) != NULL) {
		if (sscanf(line, "%%d %%d %%d %%15s %%d", &w, &unwind, &inner,
		    first, &trap) != 5)
			return (2);
		memset(st, 0, sizeof(st));
		st[0] = strcmp(first, "asm") == 0 ? SWITCH_RET_ASM :
		    strcmp(first, "none") == 0 ? NOT_A_RET : SWITCH_RET;
		st[4] = V_PTR;
		st[6] = V_DIRECT;
		st[10] = (uintptr_t)&st[16];
		st[11] = RET_MI;
		st[13] = V_PTR;
		st[14] = V_DIRECT;
		st[16] = (uintptr_t)&st[24];
		st[17] = RET_ASM;
		st[20] = V_PTR;
		st[21] = V_DIRECT;
		st[25] = RET_MI;
		st[26] = V_PTR;
		if (trap) {
			st[12] = TRAP;
			st[18] = TRAP;
		}
		livepatch_unwind = unwind;
		printf("%%d\n", (int)livepatch_stale(&r, (uintptr_t)&st[w],
		    st[w], (uintptr_t)&st[10], inner < 0 ? 0 : st[inner],
		    inner < 0 ? 0 : (uintptr_t)&st[inner + 1],
		    (uintptr_t)&st[0], (uintptr_t)&st[32]));
	}
	return (0);
}
"""

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_left_over_return_addresses(self):
        # livepatch_stale() as it is in the kernel, with the frames of
        # livepatch_md_frame_up(), on a made-up stack of a thread that is
        # switched out (STALE_HARNESS).  The three ways of docs/DESIGN.md
        # 4.12, and what each of them must not take.
        def body(path, start):
            code = read(path)
            i = code.index(start)
            return code[i:code.index("\n}\n", i) + 3]

        tmp = tempfile.mkdtemp(prefix="kpb-stale.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "stale.c")
        with open(src, "w") as f:
            f.write(self.STALE_HARNESS % {
                "frame_up": body(MD, "uintptr_t\nlivepatch_md_frame_up("),
                "stale": body(MI, "static bool\nlivepatch_stale(")})
        exe = os.path.join(tmp, "stale")
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-o", exe, src], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        cases = (
            # Below the innermost frame: the storage of the function the
            # switch returns to, when it makes its frame first.
            ((4, 2, 0, "ok", 0), 1), ((6, 2, 0, "ok", 0), 1),
            ((4, 2, 0, "ok", 1), 1),
            ((4, 1, 0, "ok", 0), 0), ((6, 1, 0, "ok", 0), 0),
            ((4, 0, 0, "ok", 0), 0),
            ((4, 2, -1, "ok", 0), 0),           # a thread on a CPU
            ((4, 2, 0, "asm", 0), 0),           # returns into assembly
            ((4, 2, 0, "none", 0), 0),          # no call before it
            ((4, 2, 12, "ok", 0), 0),           # not below the frame
            ((0, 2, 0, "ok", 0), 0),            # the switch's own
            # The innermost frame itself.
            ((10, 2, 0, "ok", 0), 0), ((11, 2, 0, "ok", 0), 0),
            # Between two frames: a call that names a function with a
            # frame (1), or the frame below called from inside one (2).
            ((14, 1, 0, "ok", 0), 1), ((14, 1, 0, "ok", 1), 0),
            ((14, 2, 0, "ok", 1), 1), ((14, 0, 0, "ok", 0), 0),
            ((13, 2, 0, "ok", 0), 1), ((13, 1, 0, "ok", 0), 0),
            # Above a frame that code without a frame called.
            ((20, 2, 0, "ok", 0), 0), ((21, 1, 0, "ok", 0), 1),
            ((21, 2, 0, "ok", 1), 0),
            # Above the end of the chain.
            ((26, 2, 0, "ok", 0), 0),
        )
        q = subprocess.run([exe], input="".join(
            "%d %d %d %s %d\n" % c for c, _ in cases),
            stdout=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(q.returncode, 0)
        got = [int(x) for x in q.stdout.split()]
        self.assertEqual(len(got), len(cases))
        for (c, want), g in zip(cases, got):
            self.assertEqual(g, want, c)

    # Real frames: f(n) calls itself and ends in walk(), as the functions
    # of a switch do.  Each keeps DEAD in its variables and in a register
    # that the next one has to save.
    OWN_RET_HARNESS = r"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#undef KERNBASE
#define KERNBASE 1
#define DEAD 0x5ead5ead5eadUL
%(code)s
static uintptr_t top;
static int depth;

static __attribute__((noinline)) int
walk(bool lose)
{
	uintptr_t link, w, base;
	int rets, deads, taken;

	base = link = (uintptr_t)__builtin_frame_address(0);
	if (lose)
		*(volatile uintptr_t *)*(uintptr_t *)link |= 1;
	rets = deads = taken = 0;
	for (w = base; w < top; w += sizeof(uintptr_t)) {
		if (*(volatile uintptr_t *)w == DEAD)
			deads++;
		if (!livepatch_own_ret(w, &link, top + 4096))
			continue;
		rets++;
		if (*(volatile uintptr_t *)w == DEAD)
			taken++;
	}
	if (lose)
		*(volatile uintptr_t *)*(uintptr_t *)base &= ~(uintptr_t)1;
	printf("%%d %%d %%d\n", rets - depth, deads >= 3 * depth, taken != 0);
	return (rets);
}

static __attribute__((noinline)) int
f(int n, bool lose)
{
	register uintptr_t kept = DEAD;
	volatile uintptr_t v[3] = { DEAD, DEAD, DEAD };
	int got;

	__asm__ volatile("" : "+r" (kept));
	got = n == 0 ? walk(lose) : f(n - 1, lose);
	__asm__ volatile("" : : "r" (kept));
	return (got + (v[0] == DEAD));
}

int
main(void)
{
	top = (uintptr_t)__builtin_frame_address(0);
	/* walk() and five times f() return below the frame of main(). */
	depth = 6;
	(void)f(4, false);
	(void)f(4, true);
	return (0);
}
"""

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_frames_of_the_switch_itself(self):
        # There only the words behind the links are return addresses,
        # whatever the others hold; where the chain is lost, every word may
        # be one.
        tmp = tempfile.mkdtemp(prefix="kpb-own.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "own.c")
        code = ""
        for path, start in ((MD, "uintptr_t\nlivepatch_md_frame_up("),
                            (MI, "static bool\nlivepatch_own_ret(")):
            text = read(path)
            i = text.index(start)
            code += text[i:text.index("\n}\n", i) + 3]
        with open(src, "w") as f:
            f.write(self.OWN_RET_HARNESS % {"code": code})
        for opt in ("-O0", "-O2"):
            exe = os.path.join(tmp, "own" + opt)
            p = subprocess.run([CC, "-std=gnu11", opt, "-Wall",
                                "-fno-omit-frame-pointer",
                                "-fno-optimize-sibling-calls",
                                "-o", exe, src], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            self.assertEqual(p.returncode, 0, p.stdout)
            q = subprocess.run([exe], stdout=subprocess.PIPE,
                               universal_newlines=True, timeout=60)
            self.assertEqual(q.returncode, 0)
            first, lost = q.stdout.splitlines()
            self.assertEqual(first, "0 1 0", opt)
            self.assertRegex(lost, r"^[1-9]\d* 1 1$", opt)

    OWN_HARNESS = r"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef unsigned int u_int;
#define	LIVEPATCH_INT3		0xcc
#define	LIVEPATCH_CALL		0xe8
#define	LIVEPATCH_CALL_LEN	5
#define	LIVEPATCH_GRP5		0xff
#define	LIVEPATCH_PLT_LEN	20
%(range)s

/* Every function starts with a landing pad of HEAD bytes. */
static size_t
livepatch_md_head(uintptr_t addr)
{
	(void)addr;
	return (HEAD);
}

static bool
livepatch_code_ok(uintptr_t addr, size_t len)
{
	(void)addr;
	(void)len;
	return (true);
}

static uintptr_t
livepatch_md_plt(uintptr_t at)
{
	(void)at;
	return (0);
}

%(code)s

/*
 * Each line: the bytes of a function, those it had before a jump was
 * written ("-": the range has none), and an offset in it.  Whether a
 * return address there is one, and where the call before it leads, from
 * the start of the function.
 */
int
main(void)
{
	static uint8_t text[64], own[64];
	struct livepatch_range r[2];
	char line[400], h[2][140];
	uintptr_t t, v;
	size_t i, k, n;
	unsigned int b, off;

	while (fgets(line, sizeof(line), stdin) != NULL) {
		if (sscanf(line, "%%139s %%139s %%u", h[0], h[1], &off) != 3)
			return (2);
		n = 0;
		for (k = 0; k < 2; k++) {
			n = strcmp(h[k], "-") == 0 ? 0 : strlen(h[k]) / 2;
			for (i = 0; i < n; i++) {
				if (sscanf(h[k] + 2 * i, "%%2x", &b) != 1)
					return (2);
				(k == 0 ? text : own)[i] = (uint8_t)b;
			}
		}
		memset(r, 0, sizeof(r));
		i = 0;
		livepatch_range_own(r, &i, (uintptr_t)text, sizeof(text), "f",
		    own, n);
		/* The same function again adds nothing. */
		livepatch_range_own(r, &i, (uintptr_t)text, sizeof(text), "g",
		    text, 1);
		if (i != 1 || r[0].lo != (uintptr_t)text + HEAD ||
		    strcmp(r[0].name, "f") != 0 || r[1].own != NULL)
			return (3);
		v = (uintptr_t)text + off;
		t = livepatch_call_target(&r[0], v);
		printf("%%d ", (int)livepatch_retaddr(&r[0], v));
		if (t == 0)
			printf("-\n");
		else
			printf("%%ld\n", (long)(intptr_t)(t - (uintptr_t)text));
	}
	return (0);
}
"""

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_calls_under_the_jump(self):
        # A return address whose call the jump to a stub has written
        # over: the bytes the function had tell, and where the call leads
        # counts from the function.  Behind the jump the two are the same.
        def body(path, start):
            code = read(path)
            i = code.index(start)
            return code[i:code.index("\n}\n", i) + 3]

        mi = read(MI)
        i = mi.index("struct livepatch_range {")
        harness = self.OWN_HARNESS % {
            "range": mi[i:mi.index("\n};\n", i) + 4],
            "code": "\n".join(
                [body(MD, "static bool\nlivepatch_md_call_indirect("),
                 body(MD, "bool\nlivepatch_md_retaddr("),
                 body(MD, "uintptr_t\nlivepatch_md_call_target("),
                 body(MI, "static bool\nlivepatch_retaddr("),
                 body(MI, "static uintptr_t\nlivepatch_through_plt("),
                 body(MI, "static uintptr_t\nlivepatch_call_target("),
                 body(MI, "static void\nlivepatch_range_add("),
                 body(MI, "static void\nlivepatch_range_func("),
                 body(MI, "static void\nlivepatch_range_own(")])}
        jmp = "e900001000"
        frame = "554889e5" + "e834120000" + "85c0" + "e800020000" + "c3"
        half = jmp + frame[10:]
        alone = "e834120000" + "5dc3" + "00" * 9
        cases = (
            (0, frame, "-", 9, "1 %d" % (9 + 0x1234)),
            (0, frame, frame, 9, "1 %d" % (9 + 0x1234)),
            # Under the jump: only what the function had tells.
            (0, half, "-", 9, "0 -"),
            (0, half, frame, 9, "1 %d" % (9 + 0x1234)),
            (0, half, frame, 16, "1 %d" % (16 + 0x200)),
            (0, half, frame, 11, "0 -"), (0, half, frame, 4, "0 -"),
            (0, jmp + alone[10:], alone, 5, "1 %d" % (5 + 0x1234)),
            (0, jmp + alone[10:], alone, 7, "0 -"),
            # Behind the bytes that are kept.
            (0, half, frame[:20], 9, "1 %d" % (9 + 0x1234)),
            (0, half, frame[:20], 16, "1 %d" % (16 + 0x200)),
            (0, half, frame[:16], 9, "0 -"),
            # The range starts behind a landing pad: so do the bytes.
            (4, "f30f1efa" + half, "f30f1efa" + frame, 13,
             "1 %d" % (13 + 0x1234)),
            (4, "f30f1efa" + jmp + alone[10:], "f30f1efa" + alone, 9,
             "1 %d" % (9 + 0x1234)),
            (4, "f30f1efa" + half, "f30f1efa", 13, "0 -"),
        )
        tmp = tempfile.mkdtemp(prefix="kpb-own.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "own.c")
        with open(src, "w") as f:
            f.write(harness)
        for head in (0, 4):
            exe = os.path.join(tmp, "own%d" % head)
            p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                                "-DHEAD=%d" % head, "-o", exe, src],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            self.assertEqual(p.returncode, 0, p.stdout)
            mine = [c for c in cases if c[0] == head]
            q = subprocess.run([exe], input="".join(
                "%s %s %d\n" % c[1:4] for c in mine),
                stdout=subprocess.PIPE, universal_newlines=True, timeout=60)
            self.assertEqual(q.returncode, 0)
            self.assertEqual(q.stdout.splitlines(), [c[4] for c in mine])

    # The next try reads the stack of the thread that makes it: here the
    # stub that stands for livepatch_rendezvous() does, after it has saved
    # every register its caller may keep a value in, as a function that
    # needs those does.
    TRIES_HARNESS = r"""
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef int lwpid_t;
#define MAXCOMLEN 19
#define MAX(a, b) ((a) > (b) ? (a) : (b))
#define SBT_1MS 1
#define free(p, type) free(p)
%(busy)s
struct livepatch_rv {
	struct livepatch_busy busy, seen;
	struct { void *v; } ahead;
};
static struct thread { lwpid_t td_tid; } self = { 7 }, *curthread = &self;
static volatile uintptr_t half = 0x7fffa000269e1e2eULL;
static int livepatch_tries = 3, livepatch_ahead_wait, hz = 1000;
static int calls, found;
static uintptr_t top;
static const char *script;

static __attribute__((noinline)) void
pause(const char *what, int ticks)
{
	__asm__ volatile("" : : "r" (what), "r" (ticks) : "memory");
}

static __attribute__((noinline)) void
scan(void)
{
	volatile uintptr_t *w;

	for (w = __builtin_frame_address(0); (uintptr_t)w < top; w++)
		if (*w - half == half)
			found++;
}

static __attribute__((noinline)) void
pause_sbt(const char *what, long t, long pr, int flags)
{
	__asm__ volatile("" : : "r" (what), "r" (t + pr + flags) : "memory");
}

/* A thread asleep in the way since the last try: no stop for that. */
static __attribute__((noinline)) int
livepatch_ahead(struct livepatch_rv *rv)
{
	__builtin_unwind_init();
	scan();
	if (*script != 'a')
		return (0);
	script++;
	rv->busy.tid = 300 + calls;
	strcpy(rv->busy.comm, "a sleeper");
	rv->busy.what = "a function";
	rv->busy.addr = half + half;
	return (EBUSY);
}

static __attribute__((noinline)) int
livepatch_rendezvous(struct livepatch_rv *rv)
{
	__builtin_unwind_init();
	scan();
	calls++;
	if (*script == 'b' || *script == 's') {
		rv->busy.tid = *script == 's' ? 7 : 100 + calls;
		rv->busy.pid = 200 + calls;
		strcpy(rv->busy.comm, "a sleeper");
		rv->busy.what = "a function";
		rv->busy.addr = half + half;
	} else if (*script == 'l') {
		rv->busy.tid = 1;
		rv->busy.pid = 2;
		strcpy(rv->busy.comm, "locked");
		rv->busy.what = "the process lock";
		rv->busy.addr = 0;
	}
	switch (*script++) {
	case 'b':
	case 's':
		return (EBUSY);
	case 'l':
		return (EAGAIN);
	case 'e':
		return (EIO);
	}
	return (0);
}

%(tries)s
int
main(int argc, char **argv)
{
	static struct livepatch_rv rv;
	int error;

	(void)argc;
	top = (uintptr_t)__builtin_frame_address(0);
	script = argv[1];
	error = livepatch_rendezvous_tries(&rv);
	printf("%%s %%d %%d %%d %%s %%s %%d\n", error == 0 ? "0" :
	    error == EBUSY ? "EBUSY" : error == EAGAIN ? "EAGAIN" :
	    error == EIO ? "EIO" : "?", calls, found, rv.busy.tid,
	    rv.busy.comm, rv.busy.what == NULL ? "-" : rv.busy.what,
	    rv.busy.addr == half + half);
	return (0);
}
"""

    # Threads as the walks with nothing stopped see them.  Each word of the
    # command line is one of thread a or b: r it ran, i it is in the code
    # when it is read, o it is outside, s its stack is out of memory, c it
    # is another thread with the same number, n it is on a CPU; "+" walks.
    NOTES_HARNESS = r"""
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/types.h>
typedef int lwpid_t;
#define MAXCOMLEN 19
#define NO_PID 100000
#define TDF_LIVEPATCH 0x1000
#define LIVEPATCH_TR_SHOWN 4
#define LIVEPATCH_SWAPPED(td) ((td)->swapped)
#define TD_IS_RUNNING(td) ((td)->running)
%(busy)s
struct proc { int p_pid; };
struct thread {
	lwpid_t td_tid;
	u_int td_generation;
	int td_flags;
	char td_name[MAXCOMLEN + 1];
	struct proc *td_proc;
	bool swapped, running, inside;
};
%(note)s
struct livepatch_tr {
	bool final, back, wake;
	u_int left, unseen;
	struct livepatch_notes notes;
	struct livepatch_busy busy[LIVEPATCH_TR_SHOWN];
};
struct livepatch_rv {
	bool live, ahead_stuck;
	struct livepatch_notes ahead;
	struct livepatch_busy busy;
	struct livepatch_tr *tr;
};
%(live)s
static int reads, woken;
#define strlcpy copy		/* a newer C library has one */
static size_t
copy(char *d, const char *s, size_t n)
{
	return (snprintf(d, n, "%%s", s));
}
%(busyfn)s
%(notefn)s
static int
livepatch_check_td(struct livepatch_rv *rv, struct thread *td, uintptr_t sp,
    uintptr_t own)
{
	reads++;
	if (td->swapped || td->running)
		return (printf("a stack that is not there\n"));
	return (td->inside ? livepatch_busy(rv, td, "f", 1 + sp + own) : 0);
}
static bool
livepatch_tr_want(const struct livepatch_tr *tr)
{
	return (tr->final ? !tr->back : tr->back);
}
static bool
livepatch_tr_try_td(struct livepatch_rv *rv, struct thread *td, uintptr_t sp,
    uintptr_t own)
{
	if (livepatch_check_td(rv, td, sp, own) != 0)
		return (false);
	td->td_flags ^= TDF_LIVEPATCH;
	return (true);
}
static void livepatch_tr_ask(struct thread *td) { (void)td; }
static bool
livepatch_tr_wake(struct thread *td)
{
	(void)td;
	woken++;
	return (true);
}
%(fns)s
int
main(int argc, char **argv)
{
	static struct proc p = { 5 };
	static struct thread t[2];
	static struct livepatch_note v[3];
	static struct livepatch_tr tr;
	static struct livepatch_rv rv;
	bool stop;
	int i, k, back;

	stop = strcmp(argv[1], "stop") == 0;
	rv.live = true;
	rv.tr = &tr;
	rv.ahead.v = tr.notes.v = v;
	rv.ahead.n = tr.notes.n = 3;
	for (k = 0; k < 2; k++) {
		t[k].td_tid = NO_PID + 1 + k;
		t[k].td_generation = 9;
		t[k].td_flags = stop ? 0 : TDF_LIVEPATCH;
		t[k].td_proc = &p;
		snprintf(t[k].td_name, sizeof(t[k].td_name), "%%c", 'a' + k);
	}
	for (i = 2; i < argc; i++) {
		k = argv[i][0] == 'b';
		switch (argv[i][argv[i][0] == '+' ? 0 : 1]) {
		case 'r':
			t[k].td_generation++;
			t[k].running = false;
			break;
		case 'n': t[k].running = true; break;
		case 'i': t[k].inside = true; break;
		case 'o': t[k].inside = false; break;
		case 's': t[k].swapped = true; break;
		case 'c': t[k].td_flags = 0; break;
		case 'w': tr.wake = true; break;
		case '+':
			reads = back = tr.left = tr.unseen = 0;
			rv.ahead_stuck = false;
			memset(&rv.busy, 0, sizeof(rv.busy));
			for (k = 0; k < 2; k++) {
				enum livepatch_live got;

				do {
					got = stop ?
					    livepatch_ahead_td(&rv, &t[k]) :
					    livepatch_tr_live_td(&rv, &t[k]);
					if (got != LIVEPATCH_LIVE_SWAPPED)
						break;
					back++;
					t[k].swapped = false;
				} while (1);
			}
			printf("%%d read %%d back %%s%%s", reads, back,
			    rv.busy.what == NULL ? "-" : rv.busy.comm,
			    rv.busy.what != NULL && rv.busy.addr != 1 ? "?" :
			    "");
			if (stop)
				printf(" %%s%%s%%s\n",
				    rv.ahead_stuck ? "stuck " : "",
				    (t[0].td_flags & TDF_LIVEPATCH) != 0 ?
				    "a" : ".",
				    (t[1].td_flags & TDF_LIVEPATCH) != 0 ?
				    "b" : ".");
			else
				printf(" left %%u unseen %%u woken %%d\n",
				    tr.left, tr.unseen, woken);
			break;
		}
	}
	return (0);
}
"""

    COPY_HARNESS = r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef long register_t;
struct livepatch_range {
	uintptr_t lo, hi;
	const char *name;
	bool module;
};
struct livepatch_rv {
	const struct livepatch_range *ranges;
	size_t nranges;
};
static int intr_off;
static register_t intr_disable(void) { return (intr_off++); }
static void intr_restore(register_t was) { intr_off = was; }
/* A saved context has 1 behind the program counter. */
static bool
livepatch_md_trappc(const uintptr_t *w, uintptr_t top)
{
	return ((uintptr_t)(w + 2) <= top && w[1] == 1);
}
/* Copies lie in [1000, 1100) and go on at the address after 1000. */
static uintptr_t
text_copies_end(uintptr_t addr)
{
	assert(intr_off == 1);
	return (addr >= 1000 && addr < 1100 ? 1100 : 0);
}
static uintptr_t
livepatch_md_copy(uintptr_t pc, uintptr_t end, uintptr_t lo, uintptr_t hi)
{
	assert(intr_off == 1 && end == 1100);
	pc -= 1000;
	return (pc > lo && pc <= hi ? pc : 0);
}
%s
int
main(void)
{
	static const struct livepatch_range r[] = {
		{ 10, 20, "old", false }, { 30, 40, "module", true },
	};
	struct livepatch_rv rv = { r, 2 };
	const struct livepatch_range *hit;
	uintptr_t st[2], v;
	unsigned long pc, ctx;
	int own;

	while (scanf("%%lu %%lu %%d %%zu", &pc, &ctx, &own, &rv.nranges) ==
	    4) {
		st[0] = pc;
		st[1] = ctx;
		v = 7;
		hit = livepatch_hit_copy(&rv, st, (uintptr_t)&st[2], own != 0,
		    &v);
		assert(intr_off == 0);
		printf("%%s %%lu\n", hit == NULL ? "-" : hit->name,
		    (unsigned long)v);
	}
	return (0);
}
"""

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_contexts_in_copies_of_kinst(self):
        # The part of the scan: which words are asked about, with
        # interrupts disabled, and which ranges.
        code = read(MI)
        i = code.index("static const struct livepatch_range *\n"
                       "livepatch_hit_copy(")
        body = code[i:code.index("\n}\n", i) + 3]
        tmp = tempfile.mkdtemp(prefix="kpb-copy.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src, exe = os.path.join(tmp, "copy.c"), os.path.join(tmp, "copy")
        with open(src, "w") as f:
            f.write(self.COPY_HARNESS % body)
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-o", exe, src], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT,
                           universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        cases = (("1015 1 0 2", "old 15"), ("1035 1 0 2", "module 35"),
                 # No saved context, no copy, another function's copy.
                 ("1015 0 0 2", "- 7"), ("15 1 0 2", "- 7"),
                 ("1025 1 0 2", "- 7"), ("1100 1 0 2", "- 7"),
                 # In the frames of the switch a module's hooks may have
                 # left it; nothing is asked about.
                 ("1015 1 1 2", "old 15"), ("1035 1 1 2", "- 7"),
                 ("1035 1 0 1", "- 7"), ("1015 1 0 0", "- 7"))
        q = subprocess.run([exe], input="".join(c + "\n" for c, _ in cases),
                           stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(q.returncode, 0)
        self.assertEqual(q.stdout.splitlines(), [w for _, w in cases])

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_contexts_in_moved_instructions(self):
        # An instruction that the linker has put behind all functions: at
        # it, and at the branch behind it that leads back.
        code = read(MI)
        i = code.index("static const struct livepatch_range *\n"
                       "livepatch_hit_moved(")
        body = code[i:code.index("\n}\n", i) + 3]
        start = self.COPY_HARNESS.index("/* Copies lie in ")
        end = self.COPY_HARNESS.index("%s\nint\nmain")
        harness = self.COPY_HARNESS[:start] + r"""
#define	LIVEPATCH_BRANCH_LEN	4
/*
 * Code is [1000, 1100).  Branches in it: at 1004 to 14, at 1012 to 10
 * (the start), at 1020 to 20 (behind the end), at 1028 to 34 (a module
 * that is left), at 1096 to 19, and at 1100, which cannot be read.
 */
static bool
livepatch_code_ok(uintptr_t addr, size_t len)
{
	return (addr >= 1000 && addr + len <= 1100);
}
static uintptr_t
livepatch_md_branch(uintptr_t at)
{
	assert(livepatch_code_ok(at, LIVEPATCH_BRANCH_LEN));
	switch (at) {
	case 1004: return (14);
	case 1012: return (10);
	case 1020: return (20);
	case 1028: return (34);
	case 1096: return (19);
	default: return (0);
	}
}
""" + self.COPY_HARNESS[end:].replace(
            "livepatch_hit_copy(&rv, st, (uintptr_t)&st[2], own != 0,",
            "livepatch_hit_moved(&rv, st, (uintptr_t)&st[2],").replace(
            "	int own;", "	int own __attribute__((unused));")
        tmp = tempfile.mkdtemp(prefix="kpb-moved.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src, exe = os.path.join(tmp, "moved.c"), os.path.join(tmp, "moved")
        with open(src, "w") as f:
            f.write(harness % body)
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-Wno-unused-function", "-o", exe, src],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        cases = (("1000 1 0 2", "old 14"), ("1004 1 0 2", "old 14"),
                 # No saved context, no code, no branch, none of a function.
                 ("1000 0 0 2", "- 7"), ("996 1 0 2", "- 7"),
                 ("1100 1 0 2", "- 7"), ("1040 1 0 2", "- 7"),
                 ("1000 1 0 0", "- 7"),
                 # Its start is where a call or a jump goes that is no way
                 # back; and what leads into a module is its redirection.
                 ("1008 1 0 2", "- 7"), ("1012 1 0 2", "- 7"),
                 ("1020 1 0 2", "- 7"), ("1024 1 0 2", "- 7"),
                 ("1028 1 0 2", "- 7"),
                 # The last branch there is, and nothing behind it.
                 ("1096 1 0 2", "old 19"), ("1092 1 0 2", "old 19"),
                 ("1097 1 0 2", "- 7"))
        q = subprocess.run([exe], input="".join(c + "\n" for c, _ in cases),
                           stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(q.returncode, 0)
        self.assertEqual(q.stdout.splitlines(), [w for _, w in cases])
        # Both are asked about every word that is not in a range itself.
        scan = code[code.index("\nlivepatch_scan("):]
        scan = scan[:scan.index("\n}\n")]
        self.assertIn("if (r == NULL && LIVEPATCH_BRANCH_LEN != 0) {", scan)
        self.assertEqual(re.findall(r"r = (livepatch_hit\w*)\(", scan), [
            "livepatch_hit", "livepatch_hit", "livepatch_hit_copy",
            "livepatch_hit_moved"])

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_tries_leave_no_address_on_the_stack(self):
        # What one try found is what the next one looks for, on the stack
        # of the thread that makes both.
        code = read(MI)

        def text(start, end):
            i = code.index(start)
            return code[i:code.index(end, i) + len(end)]

        tmp = tempfile.mkdtemp(prefix="kpb-tries.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "tries.c")
        with open(src, "w") as f:
            f.write(self.TRIES_HARNESS % {
                "busy": text("struct livepatch_busy {", "\n};\n"),
                "tries": text("static int\nlivepatch_rendezvous_tries(",
                              "\n}\n")})
        for opt in ("-O0", "-O2"):
            exe = os.path.join(tmp, "tries" + opt)
            p = subprocess.run([CC, "-std=gnu11", opt, "-Wall", "-Werror",
                                "-fno-omit-frame-pointer", "-o", exe, src],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            self.assertEqual(p.returncode, 0, p.stdout)
            for script, want in (
                    ("bbb", "EBUSY 3 0 103 a sleeper a function 1"),
                    ("b0", "0 2 0 101 a sleeper a function 1"),
                    # A held lock says less than a thread in the code.
                    ("bll", "EBUSY 3 0 101 a sleeper a function 1"),
                    ("lbl", "EBUSY 3 0 102 a sleeper a function 1"),
                    ("lll", "EAGAIN 3 0 1 locked the process lock 0"),
                    ("be", "EIO 2 0 101 a sleeper a function 1"),
                    # The requester stays in the way however long it waits.
                    ("s0", "EBUSY 1 0 7 a sleeper a function 1"),
                    ("bs0", "EBUSY 2 0 7 a sleeper a function 1"),
                    # One that sleeps on in the way costs no other stop.
                    ("baa", "EBUSY 1 0 301 a sleeper a function 1"),
                    ("ba0", "0 2 0 301 a sleeper a function 1"),
                    ("bal", "EBUSY 2 0 301 a sleeper a function 1"),
                    ("0", "0 1 0 0  - 0")):
                q = subprocess.run([exe, script], stdout=subprocess.PIPE,
                                   universal_newlines=True, timeout=60)
                self.assertEqual(q.stdout.strip("\n"), want, (opt, script))

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_threads_that_have_not_run(self):
        # A stack is read, and brought back into memory, once for a thread
        # that sleeps on, and again when it has run.
        code = read(MI)

        def text(start, end="\n}\n"):
            i = code.index(start)
            return code[i:code.index(end, i) + len(end)]

        tmp = tempfile.mkdtemp(prefix="kpb-notes.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "notes.c")
        exe = os.path.join(tmp, "notes")
        live = "static enum livepatch_live\n"
        with open(src, "w") as f:
            f.write(self.NOTES_HARNESS % {
                "busy": text("struct livepatch_busy {", "\n};\n"),
                "note": text("struct livepatch_note {", "\n};\n") +
                        text("struct livepatch_notes {", "\n};\n"),
                "live": text("enum livepatch_live {", "\n};\n"),
                "busyfn": text("static int\nlivepatch_busy("),
                "notefn":
                    text("static struct livepatch_note *\nlivepatch_note(") +
                    text("static const struct livepatch_note *\n"
                         "livepatch_noted("),
                "fns": text(live + "livepatch_ahead_td(") +
                       text("static void\nlivepatch_tr_busy(") +
                       text(live + "livepatch_tr_live_td(")})
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-Wno-unused-function", "-o", exe, src],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        for script, want in (
                # All at once.  Outside, both: read once, and again only
                # the one that has run.
                ("stop + + br +", ["2 read 0 back - ab", "0 read 0 back - ab",
                                   "1 read 0 back - ab"]),
                # On a CPU: nothing is known, whatever was before.
                ("stop + an + ar +", ["2 read 0 back - ab",
                                      "0 read 0 back - .b",
                                      "1 read 0 back - ab"]),
                # In the way: the second time nobody needs to look.
                ("stop ai + + ar ao +", ["2 read 0 back a .b",
                                         "0 read 0 back a stuck .b",
                                         "1 read 0 back - ab"]),
                # Stacks that go out again are left there.
                ("stop as bs bi + as bs + br bo +",
                 ["2 read 2 back b a.", "0 read 0 back b stuck a.",
                  "1 read 1 back - ab"]),
                # Another thread with the number of one that was outside.
                ("stop + ac +", ["2 read 0 back - ab", "1 read 0 back - ab"]),
                # Thread by thread: b goes, a stays and is told of.
                ("tr ai + + ar ao +",
                 ["2 read 0 back a left 1 unseen 0 woken 0",
                  "1 read 0 back a left 1 unseen 0 woken 0",
                  "1 read 0 back - left 0 unseen 0 woken 0"]),
                ("tr as ai bn + as + as + ar ao as +",
                 ["1 read 1 back a left 1 unseen 1 woken 0",
                  "0 read 0 back a left 1 unseen 1 woken 0",
                  "0 read 0 back a left 1 unseen 1 woken 0",
                  "1 read 1 back - left 0 unseen 1 woken 0"]),
                # To be woken it has to be in memory.
                ("tr ai + as + aw +",
                 ["2 read 0 back a left 1 unseen 0 woken 0",
                  "0 read 0 back a left 1 unseen 0 woken 0",
                  "1 read 1 back a left 1 unseen 0 woken 1"])):
            q = subprocess.run([exe] + script.split(), stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True, timeout=60)
            self.assertEqual(q.stdout.splitlines(), want, script)
            self.assertEqual(q.returncode, 0)

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_nmi_path_is_the_tool_s(self):
        # The functions an NMI or a machine check runs before it can be
        # held back: the kernel refuses a patch for one, and the tool
        # one before that.
        from kpb import kernel
        other = ["trap_pfault", "nmi_call_kdb", "trapx", "tra", "nmi",
                 "livepatch_md_nmi_enter", "sysctl_hostname", "mca_scan",
                 "trap1", "nmi_handle_intr1", "mca_intr1", "mca_int"]
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            ask = self.md_harness(tmp)
            out = ask(["U " + n for n in list(kernel.NMI_PATH) + other])
        finally:
            shutil.rmtree(tmp)
        self.assertEqual(out, ["1"] * len(kernel.NMI_PATH) +
                         ["0"] * len(other))
        md = read(MD)
        names = md[md.index("\nlivepatch_md_untouchable("):]
        names = names[names.index("{"):names.index("};")]
        self.assertEqual(tuple(re.findall(r'"(\w+)"', names)),
                         kernel.NMI_PATH)
        # The hook is where the kernel side says it is, and what it
        # calls is never patched.
        for diff, name, args, what in (
                (NMI_DIFF, "nmi_handle_intr", "struct trapframe *frame",
                 "nmi"),
                (NMI14_DIFF, "trap", "struct trapframe *frame", "nmi"),
                (MC_DIFF, "mca_intr", "void", "mc")):
            diff = read(diff)
            self.assertEqual(
                set(re.findall(r"^\+.*\b(livepatch_\w+)\(", diff, re.M)),
                {"livepatch_md_%s_enter" % what,
                 "livepatch_md_%s_exit" % what})
            self.assertIn(name, kernel.NMI_PATH)
            # The body of the file stays as it is, but gets a name of
            # its own, and is a function that a patch can redirect.
            self.assertNotRegex(diff, r"(?m)^-(?!-- a/)")
            self.assertNotIn("\n %s(" % name, diff)
            self.assertRegex(diff, r"\n\+static void\s%s1\(%s\) "
                             r"__noinline;\n" % (name, re.escape(args)))
            self.assertIn("\n+void\n+%s(%s)\n+{\n" % (name, args), diff)
            self.assertRegex(diff, r"\n\+}\n\+#define\t%s\((\w+)\)\t"
                             r"%s1\(\1\)\n\+#endif\n" % (name, name))

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_bodies_behind_the_question(self):
        # The four files' functions that ask, compiled before a file
        # that has them as FreeBSD does: the bodies are functions of
        # their own, the callers in the file go to the body, and what
        # was held back does not get there.
        from kpb import elf, patchmap

        def added(diff, name):
            text = read(diff)
            text = text[text.index("+static void", text.index(
                "\n+#include <sys/livepatch.h>\n")):]
            return "\n".join(ln[1:] for ln in text[:text.index(
                "\n+#endif\n")].split("\n")) + "\n"
        src = """
#include <stdbool.h>
#include <stdio.h>
#define __noinline __attribute__((__noinline__))
#define __nosanitizeaddress
#define __nosanitizememory
#define T_NMI 19
struct trapframe { int tf_trapno; };
void trap(struct trapframe *frame);
void trap_check(struct trapframe *frame);
void nmi_handle_intr(struct trapframe *frame);
void mca_intr(void);
static int hold, in, asked;
static bool livepatch_md_nmi_enter(void)
{ asked++; if (hold == 1) return (true); in++; return (false); }
static void livepatch_md_nmi_exit(void) { in--; }
static bool livepatch_md_mc_enter(void) { return (livepatch_md_nmi_enter()); }
static void livepatch_md_mc_exit(void) { in--; }
""" + added(NMI_DIFF, "nmi_handle_intr") + added(NMI14_DIFF, "trap") + \
            added(MC_DIFF, "mca_intr") + """
void
nmi_handle_intr(struct trapframe *frame)
{
	printf("nmi %d in %d\\n", frame->tf_trapno, in);
}

void
trap(struct trapframe *frame)
{
	printf("trap %d in %d\\n", frame->tf_trapno, in);
	if (hold == 2)
		hold = 1;
	if (frame->tf_trapno == T_NMI)
		(nmi_handle_intr)(frame);
}

void
trap_check(struct trapframe *frame)
{
	trap(frame);
}

/* Called when a machine check exception fires. */
void
mca_intr(void)
{
	printf("mc in %d\\n", in);
}

int
main(void)
{
	struct trapframe nmi = { T_NMI }, pf = { 12 };

	for (hold = 0; hold < 2; hold++) {
		printf("hold %d\\n", hold);
		(trap)(&nmi);
		(trap)(&pf);
		trap_check(&pf);
		(nmi_handle_intr)(&nmi);
		(mca_intr)();
	}
	/* Held back between the two questions. */
	printf("later\\n");
	hold = 2;
	(trap)(&nmi);
	printf("in %d asked %d\\n", in, asked);
	return (0);
}
"""
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            path = os.path.join(tmp, "t.c")
            with open(path, "w") as f:
                f.write(src)
            exe = os.path.join(tmp, "t")
            subprocess.run([CC, "-O2", "-Wall", "-Wextra", "-Werror",
                            "-Wmissing-prototypes", "-o", exe, path],
                           check=True)
            out = subprocess.run([exe], stdout=subprocess.PIPE, check=True,
                                 universal_newlines=True).stdout
            subprocess.run([CC, "-O2", "-c", "-o", exe + ".o", path],
                           check=True)
            funcs = {s.name for s in elf.ElfFile(exe + ".o").symbols
                     if s.type == elf.STT_FUNC}
        finally:
            shutil.rmtree(tmp)
        self.assertEqual(out.splitlines(), [
            "hold 0", "trap 19 in 1", "nmi 19 in 2", "trap 12 in 0",
            "trap 12 in 0", "nmi 19 in 1", "mc in 1",
            "hold 1", "trap 12 in 0", "trap 12 in 0",
            "later", "trap 19 in 1", "in 0 asked 9"])
        names = {"trap", "nmi_handle_intr", "mca_intr"}
        self.assertLessEqual(names | {n + "1" for n in names}, funcs)
        # The tool knows the lines of a body by the name in the object.
        ext = patchmap.function_extents(src)
        lines = src.split("\n")
        for n in names:
            self.assertRegex(lines[ext[n][0] - 1], r"^%s\(" % n)
            self.assertIn("livepatch_md_", "\n".join(
                lines[ext[n][0]:ext[n][1]]))
            self.assertRegex(lines[ext[n + "1"][0] - 1], r"^%s\(" % n)
            self.assertIn("printf", "\n".join(
                lines[ext[n + "1"][0]:ext[n + "1"][1]]))

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_entry_rule_is_the_tool_s(self):
        # What the kernel takes as the start of a function that a stub
        # can run, and what the tool promises it will take.
        known = [("554889e5415790", 6), ("554889e553c3", 5),
                 ("554889e55dc3", 5), ("554889e5c3", 0),
                 ("f30f1efa554889e5", 5), ("4883ec184889f8c3", 7),
                 ("4881ec00010000c3", 7), ("e800000000c3", 5),
                 ("488b0500000000c3", 7), ("48b80000000000000000", 0),
                 ("b801000000c3", 5), ("b801000000", 0),
                 ("41b80100000090", 6), ("5531c031c0c3", 5),
                 ("554889e5", 0), ("55488b4508c3", 5), ("", 0),
                 # memory addressed by registers, at a fixed place in
                 # %gs or by %rip
                 ("65488b042500000000c3", 9),
                 ("554889e565488b042500000000c3", 13),
                 ("654c8b042510000000c3", 9), ("488b47084889e5c3", 7),
                 ("488b4708c3", 0), ("48c7c700000000c3", 7),
                 ("48c7470800000000c3", 8), ("48c7cf00000000c3", 0),
                 ("48c74708000000", 0), ("0fb6470855c3", 5),
                 ("0fbe075555c3", 5), ("0fa2909090909090", 0),
                 ("488d0500000000c3", 7), ("488d47085dc3", 5),
                 ("488dc05555555555c3", 0), ("65488b0500000000c3", 0),
                 ("65488b470855c3", 0), ("6555555555555555", 0),
                 ("65b80100000090", 0), ("f6471d019090c3", 5),
                 ("803f005555c3", 5), ("4863c75555c3", 5),
                 ("c647080155c3", 5), ("c64f080155c3", 0),
                 ("488b042500000000c3", 8), ("488b04c500000000c3", 8),
                 ("488b842400010000c3", 8), ("488b8424000100", 0),
                 ("0fb605000000005555", 7), ("48833d0000000000c3", 8),
                 ("48c7050000000001000000c3", 11), ("8b0500000000c3", 6),
                 ("8b0500000000", 0), ("8b05000000", 0),
                 ("833d00000000", 0), ("55833d0000000000c3", 8),
                 ("654c8b0d00000000c3", 0), ("4c8b0d00000000c3", 7),
                 ("f0480fb10f9090c3", 5),
                 ("554889e54157", 0), ("4055405540554055405590", 6),
                 ("4855", 0), ("cc4889e5415741", 0),
                 # nop: what -fpatchable-function-entry=5 puts first, and
                 # the other forms of it
                 ("0f1f440008554889e5", 5), ("0f1f440000c3", 5),
                 ("0f1f440000", 0), ("9090909090c3", 5), ("90909090c3", 0),
                 ("66900f1f00c3", 5), ("0f1f4000905d", 5),
                 ("660f1f440000c3", 6), ("0f1f8000000000c3", 7),
                 ("0f1f840000000000c3", 8), ("660f1f840000000000c3", 9),
                 ("66660f1f840000000000c3", 10), ("0f1f0500000000c3", 7),
                 ("0f1f042500000000c3", 8), ("0f1fc09090c3", 5),
                 ("0f1f4800909090", 0), ("6666669090909090c3", 5),
                 ("419090909090c3", 0),
                 ("0f1f44", 0), ("0f1f84000000", 0),
                 # a test with an immediate, the short forms for %al
                 # and %eax, not and neg, but nothing that divides
                 ("f6050000000001c3", 7), ("f7470400010000c3", 7),
                 ("f737909090c3", 0), ("f7d89090905d", 5),
                 ("a8019090905d", 5), ("3d00010000c3", 5),
                 ("1500010000c3", 5),
                 # 16 bits: one 66, with an immediate of two bytes
                 ("6689c8909090c3", 5), ("66c70701009090", 5),
                 ("66b80100c3", 0), ("66b8010090c3", 5),
                 ("6681ec0001c3", 5), ("663d0001905d", 5),
                 ("66488b07909090", 0),
                 ("6566890425000000009090", 9),
                 # a lock where memory is written, and nowhere else
                 ("f0ff07909090", 5), ("f0ffc0909090", 0),
                 ("f08b079090c3", 0), ("f0833f009090", 0),
                 ("f083070190c3", 5), ("f0f6470401c3", 0),
                 # mov to a register of 8 and of 64 bits, shifts, inc
                 # and dec (not what else ff is: call, jmp, push), imul,
                 # xchg
                 ("b0019090905d", 5), ("48b8000000000000000090", 10),
                 ("c1e8029090c3", 5), ("c1c8029090c3", 5),
                 ("d1e89090905d", 5), ("ff07909090c3", 5),
                 ("ff17909090c3", 0), ("ff27909090c3", 0),
                 ("ff37909090c3", 5), ("6bc7039090c3", 5),
                 ("69c700010000c3", 6), ("0fafc79090c3", 5),
                 ("8707909090c3", 5),
                 # a bit of memory (rack_update_pcm_ack() of tcp_rack.ko
                 # starts so), adc and sbb, bytes, setcc and cmovcc, bsr,
                 # cltq, a push of memory, a shift by %cl
                 ("480fba67293d0f83c3", 6), ("480fba57293dc3", 0),
                 ("f0480fba2f01c3", 6), ("f0480fba2701c3", 0),
                 ("480fa337909090", 5), ("f0480fab37c3", 5),
                 ("f0480fa337c3", 0), ("f04811379090c3", 5),
                 ("f04813379090c3", 0), ("19f79090905d", 5),
                 ("223790909090c3", 5), ("f0083790905d", 5),
                 ("f0383790905d", 0), ("0f94c09090c3", 5),
                 ("0f4fc79090c3", 5), ("480f454708c3", 5),
                 ("0fbdc79090c3", 5), ("f30fbdc79090c3", 0),
                 ("4898909090c3", 5), ("6698909090c3", 0),
                 ("ff7710909090c3", 5), ("66ff77109090c3", 0),
                 ("65ff34250000000090c3", 0), ("fe37909090c3", 0),
                 ("48d3e09090c3", 5), ("c1d0029090c3", 0),
                 ("0f38909090c3", 0), ("0fa49090905d", 0),
                 # a jump on a condition: not into the instructions
                 # that run in the stub, and no more of them than the
                 # stub has room for with 32 bits of distance each
                 ("85ff7405b8110000005dc3", 9), ("85ff740055c3", 0),
                 ("85ff740155c3", 5), ("85ff74fa55c3", 5),
                 ("85ff74fc55c3", 5), ("85ff74fd55c3", 0),
                 ("0f8400010000c3", 6), ("0f84000100", 0),
                 ("0f84fbffffff55c3", 0), ("741074107410c3", 0),
                 ("7410741055c3", 5), ("554889e57410c3", 6),
                 ("741048c7050000000001000000c3", 0),
                 ("741048c7470800000000c3", 10), ("487410909090c3", 0),
                 ("e3109090909090", 0),
                 # sixteen bytes, all the stub has room for, when the
                 # function goes on: a frame and the nop before a loop
                 ("554889e56666662e0f1f840000000000c3", 16),
                 ("554889e56666662e0f1f840000000000", 0),
                 ("554889e5666666662e0f1f840000000000c3", 0),
                 ("6666666666662e0f1f84000000000055c3", 15),
                 ("666666666666662e0f1f84000000000055c3", 0),
                 ("7410662e0f1f840000000000c3", 12),
                 ("7410666666662e0f1f840000000000c3", 0),
                 ("666666909090c3", 5), ("2e909090909090", 0),
                 # pause, a push of an immediate, the time and what
                 # orders its reading, bswap
                 ("554889e5f3905dc3", 6), ("554889e50f315dc3", 6),
                 ("554889e50f01f95dc3", 7), ("554889e50faee80f315dc3", 7),
                 ("554889e50faef05dc3", 7), ("554889e50faef85dc3", 7),
                 ("554889e50fae075dc3", 0), ("554889e50f01f85dc3", 0),
                 ("554889e56a00ff7510c3", 6), ("6800000000c3", 5),
                 ("554889e50fce5dc3", 6), ("554889e5480fce5dc3", 7),
                 ("554889e5660fce5dc3", 0), ("554889e50f095dc3", 0),
                 ("554889e5fb5dc3", 0), ("554889e50f20c05dc3", 0),
                 # a return or a jump without a condition, which is
                 # the last of them, and does not aim at one of them;
                 # what stands behind one is reached from elsewhere
                 ("85c97401c383fa01c3", 5), ("554889e5c390", 5),
                 ("c39090909090", 0), ("5555c3909090", 0),
                 ("554889e5eb0c662e0f1f8400", 6), ("554889e5ebfa90", 6),
                 ("554889e5ebfc90", 0), ("554889e5eb00c3", 6),
                 ("554889e5eb10", 0), ("554889e5eb", 0),
                 ("ebfe9090909090", 0), ("9090eb0290c3", 0),
                 ("909090eb02c3", 5), ("e900000000c3", 5),
                 ("e9fbffffffc3", 5), ("e9fcffffffc3", 0),
                 ("e900000000", 0), ("e9000000", 0),
                 ("554889e5e900000000c3", 9), ("f3c3909090", 0),
                 ("554889e5f3c390", 0), ("554889e5ffe090", 0),
                 # no longer than the stub has room for: a short jump
                 # takes three bytes more there
                 ("85ff7405eb0290", 6), ("480fba67293deb0290", 6),
                 ("66ebfe909090", 0), ("48e90000000090", 0),
                 # a call by name, the last of them wherever it stands;
                 # not one that nothing follows (it does not return), one
                 # cut short, one with a prefix or through a pointer
                 ("554889e5e8000000005dc3", 9), ("5055e800000000c3", 7),
                 ("85ff7405e80000000090c3", 9), ("85ff7402e80000000090c3", 0),
                 ("554889e5e800000000", 0), ("554889e5e8000000", 0),
                 ("e800000000", 0), ("66e800000000c3", 0),
                 ("48e800000000c3", 0), ("554889e5ffd05dc3", 0),
                 ("554889e5ff15000000005dc3", 0)]
        single = {"e800000000c3", "e800000000", "e900000000c3",
                  "e9fbffffffc3", "e9fcffffffc3", "e900000000",
                  "480fba67293deb0290",
                  "48b80000000000000000", "f0480fb10f9090c3",
                  "1500010000c3", "480fba67293d0f83c3", "f0480fba2f01c3",
                  "f0480fab37c3", "480f454708c3",
                  "f6050000000001c3", "f7470400010000c3", "3d00010000c3",
                  "66c70701009090", "6681ec0001c3",
                  "6566890425000000009090", "48b8000000000000000090",
                  "69c700010000c3", "0f8400010000c3",
                  "0f84fbffffff55c3",
                  "6666666666662e0f1f84000000000055c3", "6800000000c3",
                  "41b80100000090", "b801000000c3", "4881ec00010000c3",
                  "b801000000", "0f1f440000",
                  "0f1f440008554889e5", "0f1f440000c3", "660f1f440000c3",
                  "0f1f8000000000c3", "0f1f840000000000c3",
                  "660f1f840000000000c3", "66660f1f840000000000c3",
                  "0f1f0500000000c3", "0f1f042500000000c3",
                  "65488b042500000000c3", "654c8b042510000000c3",
                  "48c7c700000000c3", "48c7470800000000c3",
                  "488b042500000000c3", "488b04c500000000c3",
                  "488b842400010000c3", "488b0500000000c3",
                  "488d0500000000c3", "0fb605000000005555",
                  "48833d0000000000c3", "48c7050000000001000000c3",
                  "8b0500000000c3", "8b0500000000", "4c8b0d00000000c3"}
        rng = random.Random(1)
        pool = bytes.fromhex("55 48 89 e5 41 57 56 53 83 81 ec 31 c0 85 5d "
                             "c3 f3 0f 1e fa b8 e8 e9 8b 05 4c 4d 49 00 10 "
                             "0f 1f 44 66 90 0f 1f 84 80 40 65 25 04 "
                             "47 c7 b6 8d 63 c6 08 24 74 75 7e f0 f6 f7 "
                             "fe ff c1 d1 a8 a9 3d 69 6b af b1 87 02 fc "
                             "01 b0 84 07 2e 66 66 6a 68 31 f9 ae f8 "
                             "ce c8 f3 90 ba a3 ab bb bc bd 94 45 11 13 1b "
                             "98 99 d3 22 67 f0 08")
        cases = [bytes.fromhex(h) for h, _n in known]
        for _ in range(3000):
            n = rng.randrange(0, 20)
            src = pool if rng.random() < 0.8 else bytes(range(256))
            cases.append(bytes(rng.choice(src) for _ in range(n)))
        # And sequences of whole instructions, of both kinds.
        parts = [bytes.fromhex(h) for h in (
            "55", "4889e5", "4157", "4156", "53", "50", "4883ec18",
            "4881ec00010000", "31c0", "4531c0", "85ff", "89fb", "4c89e7",
            "f30f1efa", "5d", "415f", "b801000000", "41b802000000",
            "4883e4f0", "c3", "90", "0f1f00", "e800000000", "eb02",
            "e900000000", "ebfa",
            "6666662e0f1f840000000000", "662e0f1f840000000000",
            "2e0f1f840000000000", "66666690", "f390", "6a00",
            "6800000000", "0f31", "0f01f9", "0faee8", "0faef0", "0fce",
            "480fce", "0f01f8", "0fae07",
            "488b0500000000", "48890424", "48b80000000000000000", "cc",
            "65488b042500000000", "6690", "0f1f440008", "0f1f440000",
            "0f1f4000", "660f1f440000", "0f1f8000000000",
            "488b4708", "48c7c700000000", "48c7470800000000", "0fb64708",
            "488d4708", "803f00", "4863c7", "c6470801",
            "65488b0c2500000000", "654c8b042510000000",
            "488b042500000000", "48c7cf00000000", "65488b4708",
            "488d0500000000", "0fb60500000000", "48897df8",
            "4c8b7424f0", "488b8700010000", "8b07", "0fb707",
            "48833d0000000000", "8b0500000000", "48c7050000000001000000",
            "803d0000000000", "65488b0500000000",
            "7405", "74fc", "75fe", "7e01", "0f8400010000",
            "0f85f0ffffff", "f6470401", "f6050000000001", "f7d8",
            "66c7070100", "6689c8", "66b80100", "66833f00", "f0ff07",
            "f083070100"[:8], "f00fb10f", "c1e802", "d1e8", "ff07", "ff17",
            "b001", "3d00010000", "a801", "6bc703", "0fafc7", "8707",
            "480fba67293d", "f0480fba2f01", "0fa337", "f00fb337", "1137",
            "19f7", "2237", "0f94c0", "0f4fc7", "0fbdc7", "4898", "4899",
            "ff7710", "48d3e0", "c1c002", "66c1c608")]
        for _ in range(3000):
            cases.append(b"".join(rng.choice(parts)
                                  for _ in range(rng.randrange(1, 7))))
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            got = self.md_harness(tmp)(["E " + (c.hex() or "-")
                                        for c in cases])
        finally:
            shutil.rmtree(tmp)
        got = [tuple(int(x) for x in g.split()) for g in got]
        for (h, want), g in zip(known, got):
            self.assertEqual(g, (want, int(h in single)), h)
        hits = ones = 0
        for c, (g, one) in zip(cases, got):
            self.assertEqual(x86.entry_len(c), g, c.hex())
            # One instruction that makes room for the jump: asked of any
            # start, it says so of the functions the rule takes.
            self.assertEqual(x86.entry_single(c), bool(one), c.hex())
            if g and one:
                ones += 1
                self.assertEqual(x86.decode(c, 0, g)[0].end, g, c.hex())
            g = str(g)
            if int(g):
                hits += 1
                # Whole instructions, as the tool's decoder sees them.
                ends = [i.end for i in x86.decode(c, 0, int(g))]
                self.assertEqual(ends[-1], int(g), c.hex())
                self.assertGreaterEqual(int(g), x86.JMP_LEN)
                self.assertLess(int(g), len(c))
        self.assertGreater(hits, 500)
        self.assertGreater(ones, 100)

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_instruction_lengths_are_the_tool_s(self):
        # The kernel's decoder of instruction lengths and the tool's:
        # every pair of first bytes with two tails, random bytes, and
        # the code of the test program itself, which a compiler made.
        rng = random.Random(2)
        cases = []
        tails = (bytes(14), bytes.fromhex("4424087856341200112233445566"))
        for a in range(256):
            for b in range(256):
                for tail in tails:
                    cases.append(bytes((a, b)) + tail)
        pool = bytes.fromhex("66 67 f0 f2 f3 2e 65 40 48 4c 41 0f 38 3a c4 "
                             "c5 62 8f e9 eb 74 0f 84 e3 f6 f7 05 25 04 44 "
                             "24 80 c7 a1 b8 77 01 e1 7d 08")
        for _ in range(20000):
            n = rng.randrange(1, 18)
            src = pool if rng.random() < 0.6 else bytes(range(256))
            cases.append(bytes(rng.choice(src) for _ in range(n)))
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            ask = self.md_harness(tmp)
            ef = elf.ElfFile(os.path.join(tmp, "md"))
            own = 0
            for sec in ef.sections:
                if sec.name != ".text":
                    continue
                code = bytes(sec.data)
                for ins in x86.decode(code):
                    cases.append(code[ins.start:ins.start + 15])
                    own += 1
            self.assertGreater(own, 1000)
            got = ask(["I " + c.hex() for c in cases])
            # What it says of a whole function.
            fn = "554889e5" + "31c0" + "85ff" + "7405" + "b811000000" + \
                "5dc3"
            asks = [(6, fn, "-"), (6, fn.replace("7405", "74fa"), "jump"),
                    (6, fn.replace("7405", "74fc"), "-"),      # to +6
                    (6, fn.replace("7405", "74f6"), "-"),      # to +0
                    (6, fn.replace("7405", "74f7"), "jump"),   # to +1
                    (6, fn.replace("7405", "0606"), "told apart"),
                    (6, fn.replace("7405", "0f84"), "-"),      # far away
                    (6, fn.replace("85ff7405b811000000",
                                   "e9f9ffffff90909090"), "jump"),
                    (6, fn.replace("85ff7405", "ebfacccc"), "jump"),
                    (6, fn.replace("85ff7405", "ebf8cccc"), "-"),  # +0
                    (6, fn.replace("b811000000", "e9f4ffffff"), "jump"),
                    (6, fn.replace("b811000000", "e8f4ffffff"), "-"),
                    (6, fn.replace("b8110000005d", "0f85f2ffffff"),
                     "jump"),
                    (6, fn + "06", "told apart"), (6, fn[:12], "-"),
                    (5, "0f1f440000" + "ebf9", "-"),
                    (5, "0f1f440000" + "ebfa", "jump")]
            said = ask(["J %d %s" % (n, h) for n, h, _w in asks])
        finally:
            shutil.rmtree(tmp)
        for (n, h, want), g in zip(asks, said):
            if want == "-":
                self.assertEqual(g, "-", h)
            else:
                self.assertIn(want, g, h)
        jumps = bad = 0
        for c, g in zip(cases, got):
            try:
                n = x86.insn_length(c, 0)
                to = x86.jump_target(c, x86.Insn(0, n))
            except x86.DecodeError:
                n, to = 0, None
                bad += 1
            jumps += to is not None
            self.assertEqual(g, "%d %s" % (n, "-" if to is None else to),
                             c.hex())
        self.assertGreater(jumps, 3000)
        self.assertGreater(bad, 3000)

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_jumps_written_a_breakpoint_first(self):
        # livepatch_md_poke() and livepatch_md_bpt() as they are in the
        # kernel file, over a buffer that stands for the text.  Each round
        # of interrupts is where another CPU may run an entry: it must find
        # the old instruction, a breakpoint that the table sends where the
        # jump leads, or the whole jump, never a mix.
        md = read(MD)
        header = read(HEADER)
        defines = re.findall(
            r"(?m)^#define\tLIVEPATCH_(?:JMP|JMP_LEN|INT3)\t.*$", md)
        defines += re.findall(r"(?m)^#define\tLIVEPATCH_TEXT_MAX\t16$",
                              header)
        self.assertEqual(len(defines), 4, defines)
        struct = re.search(r"(?ms)^struct livepatch_md_poke \{.*?^\};",
                           header).group(0)
        body = md[md.index("struct livepatch_md_poke *volatile "
                           "livepatch_md_pokes;"):
                  md.index("void\nlivepatch_md_stack(")]
        tmp = tempfile.mkdtemp(prefix="kpb-poke.")
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "poke.c")
        with open(src, "w") as f:
            f.write("""\
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef unsigned int u_int;
typedef unsigned long u_long;
typedef long register_t;
struct trapframe { uintptr_t tf_rip; };
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#define SYSCTL_ULONG(...) struct unused_a
#define SYSCTL_UINT(...) struct unused_b
#define atomic_load_acq_ptr(p) (*(p))
#define atomic_store_rel_ptr(p, v) (*(p) = (v))
#define atomic_add_long(p, v) (*(p) += (v))
#define atomic_load_int(p) (*(p))
#define DELAY(us) ((void)(us))
static uint32_t le32dec(const void *p) { uint32_t v; memcpy(&v, p, 4); return (v); }
static uint8_t text[256];
static int intr_off, held, pinned, writes, again;
static register_t intr_disable(void) { return (intr_off++); }
static void intr_restore(register_t was) { intr_off = was; }
static void critical_enter(void) { pinned++; }
static void critical_exit(void) { pinned--; }
static void livepatch_md_nmi_hold(void) { held = 1; printf("hold\\n"); }
static void livepatch_md_nmi_release(void) { held = 0; printf("release\\n"); }
static void livepatch_md_nmi_resend(void) { printf("resend\\n"); }
static void livepatch_md_sync(void) { }
static void livepatch_md_write(uintptr_t addr, const uint8_t *bytes, size_t len)
{
	if (intr_off == 0 || pinned == 0)
		printf("write with interrupts on, or not in a critical section\\n");
	writes++;
	if (memcmp((void *)addr, bytes, len) == 0)
		again++;
	memcpy((void *)addr, bytes, len);
}
static void smp_no_rendezvous_barrier(void *arg) { (void)arg; }
static void smp_rendezvous(void (*)(void *), void (*)(void *),
    void (*)(void *), void *);
%s
%s
%s
static uintptr_t sites[3];
static size_t nsites;
/* What a CPU that runs the entry does: where it goes, or 0 for a mix. */
static void
smp_rendezvous(void (*setup)(void *), void (*action)(void *),
    void (*teardown)(void *), void *arg)
{
	struct trapframe tf;
	size_t i;
	uint8_t *b;

	(void)setup;
	(void)teardown;
	printf("round%%s", held ? " held" : "");
	for (i = 0; i < nsites; i++) {
		b = (uint8_t *)sites[i];
		if (b[0] == LIVEPATCH_INT3) {
			tf.tf_rip = sites[i] + 1;
			if (livepatch_md_bpt(&tf) == 0)
				printf(" lost");
			else
				printf(" %%ld", (long)(tf.tf_rip - (uintptr_t)text));
		} else if (b[0] == LIVEPATCH_JMP)
			printf(" %%ld", (long)(sites[i] + 5 +
			    (int32_t)le32dec(b + 1) - (uintptr_t)text));
		else if (memcmp(b, "\\x0f\\x1f\\x44\\x00\\x00", 5) == 0)
			printf(" %%ld", (long)(sites[i] + 5 - (uintptr_t)text));
		else
			printf(" mix");
	}
	/* Some other breakpoint, not of the table. */
	tf.tf_rip = (uintptr_t)text + 201;
	printf(" %%d\\n", livepatch_md_bpt(&tf));
	action(arg);
}
static void
jump(uint8_t *b, uintptr_t at, uintptr_t to)
{
	int32_t rel = (int32_t)(to - (at + 5));

	b[0] = LIVEPATCH_JMP;
	memcpy(b + 1, &rel, 4);
}
int main(void)
{
	static const uint8_t nop[5] = { 0x0f, 0x1f, 0x44, 0x00, 0x00 };
	struct livepatch_md_poke v[4];
	uint8_t new[3][LIVEPATCH_TEXT_MAX];

	memset(text, 0xcc, sizeof(text));
	/* A nop of five bytes, a jump to an old replacement, a nop again. */
	sites[0] = (uintptr_t)text + 16;
	sites[1] = (uintptr_t)text + 48;
	sites[2] = (uintptr_t)text + 80;
	nsites = 3;
	memcpy(text + 16, nop, 5);
	jump(text + 48, sites[1], (uintptr_t)text + 112);
	memcpy(text + 80, nop, 5);
	text[85] = 0x55;
	jump(new[0], sites[0], (uintptr_t)text + 160);
	jump(new[1], sites[1], (uintptr_t)text + 176);
	jump(new[2], sites[2], (uintptr_t)text + 192);
	memset(new[2] + 5, 0x90, 1);
	memset(v, 0, sizeof(v));
	v[0].addr = sites[0]; v[0].bytes = new[0]; v[0].len = 5;
	v[1].addr = sites[1]; v[1].bytes = new[1]; v[1].len = 5;
	v[2].addr = sites[2]; v[2].bytes = new[2]; v[2].len = 6;
	/* Not a jump: nothing at all. */
	new[2][0] = 0x90;
	printf("%%d\\n", livepatch_md_poke(v, 3) == EINVAL);
	new[2][0] = LIVEPATCH_JMP;
	printf("%%d\\n", livepatch_md_poke(v, 3));
	printf("%%d %%d %%d %%lu %%d %%d %%d\\n", livepatch_md_pokes == NULL,
	    memcmp(text + 16, new[0], 5) == 0 &&
	    memcmp(text + 48, new[1], 5) == 0 &&
	    memcmp(text + 80, new[2], 6) == 0, intr_off + pinned + held,
	    livepatch_md_poke_traps, (int)livepatch_md_pokes_made, writes,
	    again);
	return (0);
}
""" % (struct, "\n".join(defines), body))
        exe = os.path.join(tmp, "poke")
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-Wno-unused-function", "-o", exe, src],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        q = subprocess.run([exe], stdout=subprocess.PIPE,
                           universal_newlines=True)
        self.assertEqual(q.returncode, 0)
        # The old places are 21 (after the nop), 112, 85; the new 160,
        # 176, 192.  The table is set before the first round and taken
        # away after the fifth; the NMIs are held from the first
        # breakpoint to the end of the fifth round.  Each first byte is
        # written twice, a round between (QEMU's translations): 15
        # writes, 6 of a byte that is there already.
        self.assertEqual(q.stdout.split("\n"), [
            "1",
            "round 21 112 85 0",
            "hold",
            "round held 160 176 192 0",
            "round held 160 176 192 0",
            "round held 160 176 192 0",
            "round held 160 176 192 0",
            "release",
            "round 160 176 192 0",
            "resend",
            "0",
            "1 1 0 6 1 15 6",
            ""])
        self.assertNotIn("interrupts on", q.stdout)

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_stub_code(self):
        at, new, old, fn = (0xffffffff82000040, 0xffffffff82001000,
                            0xffffffff82003000, 0xffffffff80abc000)
        entry = "554889e54157"
        asks = [
            # enable: marked threads run the function's own code
            "S %x 0 %x %s %x" % (at, new, entry, fn + 6),
            # disable: marked threads still run the replacement
            "S %x %x 0 %s %x" % (at, new, entry, fn + 6),
            # replace: from one replacement to another
            "S %x %x %x - 0" % (at, old, new),
            # out of reach, no target, no entry
            "S %x 0 %x %s %x" % (at, 0x7fff00001000, entry, fn + 6),
            "S %x 0 %x %s %x" % (at, new, entry, 0x7fff00000000),
            "S %x 0 0 %s %x" % (at, entry, fn + 6),
            "S %x 0 %x 5548 %x" % (at, new, fn + 2),
            # first instructions that address memory by %rip: a global
            # 0x1234 bytes behind the first, the second byte of the
            # function itself
            "S %x 0 %x 55488b0534120000 %x" % (at, new, fn + 8),
            "S %x %x 0 803dfaffffff0055 %x" % (at, new, fn + 8),
            # and one the stub cannot reach
            "S %x 0 %x 488b0500010080 %x" % (at, new, fn + 7),
            # jumps on a condition: a short one to +9, a long one to
            # +0x100, one before a global 0x1234 bytes behind the
            # function's first nine, and more than a stub has room for
            "S %x 0 %x 85ff740555 %x" % (at, new, fn + 5),
            "S %x %x 0 0f84fa000000 %x" % (at, new, fn + 6),
            "S %x 0 %x 7510488b0534120000 %x" % (at, new, fn + 9),
            "S %x 0 %x 741074107410 %x" % (at, new, fn + 6),
            # and one whose aim the stub cannot reach
            "S %x 0 %x 0f84000000805555 %x" % (at, new, fn + 8),
            # a call of what is 0x1234 bytes behind the function's first
            # nine, one alone that aims backwards, one behind a short
            # jump, and more instructions than a stub has room for
            "S %x 0 %x 554889e5e834120000 %x" % (at, new, fn + 9),
            "S %x %x 0 e8fbefffff %x" % (at, new, fn + 5),
            "S %x 0 %x 85ff7405e834120000 %x" % (at, new, fn + 9),
            "S %x 0 %x 554889e5e834120080 %x" % (at, new, fn + 9),
            # and a function that 32 bits with a sign cannot name
            "S %x 0 %x 554889e5e834120000 %x" % (
                0x7fff2000, 0x7fff3000, 0x80000009),
            # a short jump without a condition behind the frame, a long
            # one, a return behind a jump over it, and a jump whose aim
            # the stub cannot reach
            "S %x 0 %x 554889e5eb0c %x" % (at, new, fn + 6),
            "S %x %x 0 e9fb0f0000 %x" % (at, new, fn + 5),
            "S %x 0 %x 85c97401c3 %x" % (at, new, fn + 5),
            "S %x 0 %x e900000080 %x" % (at, new, fn + 5)]
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            got = [g.split() for g in self.md_harness(tmp)(asks)]
        finally:
            shutil.rmtree(tmp)
        import errno
        self.assertEqual([int(g[0]) for g in got],
                         [0, 0, 0, errno.ERANGE, errno.ERANGE, errno.EINVAL,
                          errno.EINVAL, 0, 0, errno.ERANGE, 0, 0, 0,
                          errno.EINVAL, errno.ERANGE, 0, 0, 0,
                          errno.ERANGE, errno.ERANGE, 0, 0, 0,
                          errno.ERANGE])
        head = "654c8b1c2500000000" + "41f783" + \
            self.TD_FLAGS.to_bytes(4, "little").hex() + \
            self.TDF.to_bytes(4, "little").hex()

        def rel(code, ins):
            return at + x86.jump_target(code, ins)

        for i, (jcc, first, tail) in enumerate((
                ("0f84", new, fn + 6), ("0f85", new, fn + 6),
                ("0f85", old, new))):
            code = bytes.fromhex(got[i][1])
            self.assertEqual(len(code), module.STUB_SIZE)
            self.assertTrue(code.hex().startswith(head + jcc), code.hex())
            end = code.index(b"\xcc" * 3) if i < 2 else 31
            insns = x86.decode(code, 0, end)
            self.assertEqual([n.length for n in insns][:3], [9, 11, 6])
            self.assertEqual(rel(code, insns[2]), first)
            self.assertEqual(rel(code, insns[-1]), tail)
            self.assertEqual(code[insns[-1].start], 0xe9)
            self.assertEqual(set(code[insns[-1].end:]), {0xcc})
            if i < 2:
                # The instructions of the entry, then the jump back.
                self.assertEqual(code[26:32].hex(), entry)
                self.assertEqual([n.length for n in insns[3:]], [1, 3, 2, 5])
            else:
                self.assertEqual(len(insns), 4)
        # A displacement from the program counter reaches from the stub
        # what it reached from the function, whatever follows it in the
        # instruction.
        for g, where, lens in ((got[7], fn + 8 + 0x1234, [1, 7]),
                               (got[8], fn + 7 - 6, [7, 1])):
            code = bytes.fromhex(g[1])
            insns = x86.decode(code, 26, 26 + 8)
            self.assertEqual([n.length for n in insns], lens)
            ins = [n for n in insns if n.length == 7][0]
            field = ins.start + (3 if lens[0] == 1 else 2)
            disp = int.from_bytes(code[field:field + 4], "little",
                                  signed=True)
            self.assertEqual(at + ins.end + disp, where, code.hex())
            # The rest of the eight bytes is as it was.
            own = bytes.fromhex("55488b0534120000" if lens[0] == 1 else
                                "803dfaffffff0055")
            self.assertEqual(code[26:field], own[:field - 26])
            self.assertEqual(code[field + 4:34], own[field - 26 + 4:])
            self.assertEqual(code[34], 0xe9)
        # A jump on a condition aims from the stub at what it aimed at
        # in the function, with 32 bits of distance, and what follows
        # it is that much further on.
        for g, lens, kind, where, back in (
                (got[10], [2, 6, 1, 5], 0x84, fn + 9, fn + 5),
                (got[11], [6, 5], 0x84, fn + 0x100, fn + 6),
                (got[12], [6, 7, 5], 0x85, fn + 2 + 0x10, fn + 9)):
            code = bytes.fromhex(g[1])
            end = code.index(b"\xcc" * 3)
            insns = x86.decode(code, 26, end)
            self.assertEqual([n.length for n in insns], lens, code.hex())
            jcc = [n for n in insns if n.length == 6][0]
            self.assertEqual(code[jcc.start:jcc.start + 2],
                             bytes((0x0f, kind)))
            self.assertEqual(rel(code, jcc), where, code.hex())
            self.assertEqual(code[insns[-1].start], 0xe9)
            self.assertEqual(rel(code, insns[-1]), back, code.hex())
            self.assertEqual(set(code[end:]), {0xcc})
        code = bytes.fromhex(got[10][1])
        self.assertEqual((code[26:28].hex(), code[34]), ("85ff", 0x55))
        # The global behind the jump: four bytes later in the stub than
        # in the function.
        code = bytes.fromhex(got[12][1])
        self.assertEqual(code[32:35].hex(), "488b05")
        disp = int.from_bytes(code[35:39], "little", signed=True)
        self.assertEqual(at + 39 + disp, fn + 9 + 0x1234)
        # A call: a push of the address behind it in the function, and a
        # jump to where it leads from there; nothing after that.
        for g, lens, to, back in (
                (got[15], [1, 3, 5, 5], fn + 9 + 0x1234, fn + 9),
                (got[16], [5, 5], fn + 5 - 0x1005, fn + 5),
                (got[17], [2, 6, 5, 5], fn + 9 + 0x1234, fn + 9)):
            code = bytes.fromhex(g[1])
            end = code.index(b"\xcc" * 3)
            insns = x86.decode(code, 26, end)
            self.assertEqual([n.length for n in insns], lens, code.hex())
            push, jmp = insns[-2:]
            self.assertEqual((code[push.start], code[jmp.start]),
                             (0x68, 0xe9))
            self.assertEqual(int.from_bytes(
                code[push.start + 1:push.end], "little", signed=True),
                back - (1 << 64))
            self.assertEqual(rel(code, jmp), to, code.hex())
            self.assertEqual(set(code[end:]), {0xcc})
        self.assertEqual(bytes.fromhex(got[15][1])[26:30].hex(), "554889e5")
        # A jump without a condition has 32 bits of distance there too; a
        # return is what it was.
        for g, lens, kind, to, back in (
                (got[20], [1, 3, 5, 5], 0xe9, fn + 18, fn + 6),
                (got[21], [5, 5], 0xe9, fn + 0x1000, fn + 5),
                (got[22], [2, 6, 1, 5], 0xc3, None, fn + 5)):
            code = bytes.fromhex(g[1])
            end = code.index(b"\xcc" * 3)
            insns = x86.decode(code, 26, end)
            self.assertEqual([n.length for n in insns], lens, code.hex())
            self.assertEqual(code[insns[-2].start], kind)
            if to is not None:
                self.assertEqual(rel(code, insns[-2]), to, code.hex())
            self.assertEqual(rel(code, insns[-1]), back, code.hex())
            self.assertEqual(set(code[end:]), {0xcc})
        code = bytes.fromhex(got[22][1])
        self.assertEqual(rel(code, x86.decode(code, 26, 40)[1]), fn + 5)
        # In words, where a disassembler is at hand.
        objdump = shutil.which("llvm-objdump") or shutil.which("objdump")
        if objdump is None:
            return
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            raw = os.path.join(tmp, "stub.bin")
            with open(raw, "wb") as f:
                f.write(bytes.fromhex(got[0][1]))
            if "llvm" in objdump:
                obj = os.path.join(tmp, "stub.o")
                subprocess.check_call(
                    ["llvm-objcopy" if shutil.which("llvm-objcopy") else
                     "objcopy", "-I", "binary", "-O", "elf64-x86-64",
                     "--rename-section", ".data=.text,code", raw, obj])
                argv = [objdump, "-d", "--no-show-raw-insn", obj]
            else:
                argv = [objdump, "-D", "-b", "binary", "-m", "i386:x86-64",
                        "--no-show-raw-insn", raw]
            text = subprocess.run(argv, stdout=subprocess.PIPE,
                                  universal_newlines=True).stdout
        finally:
            shutil.rmtree(tmp)
        text = re.sub(r"\s+", " ", text)
        self.assertRegex(text, r"movq? %gs:0(x0)?, ?%r11 ")
        self.assertRegex(text, r"testl \$(0x400000|4194304), ?"
                               r"(0x10c|268)\(%r11\) ")
        self.assertRegex(text, r"\bje? ")
        self.assertRegex(text, r"pushq? %rbp .*movq? %rsp, ?%rbp .*"
                               r"pushq? %r15 .*jmpq? ")

    def test_file_headers(self):
        rk = os.path.join(ROOT, "tests", "realkernel")
        for path in (HEADER, MI, MD, DIFF, APPLY, SDT_DIFF, NMI_DIFF,
                     MC_DIFF, os.path.join(rk, "mce.vm"),
                     TEXTOWN_H, TEXTOWN_C,
                     os.path.join(rk, "dtrace.vm"),
                     os.path.join(rk, "nmi.vm"),
                     os.path.join(rk, "LIVEPATCH-MINI"),
                     os.path.join(rk, "LIVEPATCH-DEBUG"),
                     os.path.join(rk, "LIVEPATCH-DEBUG14"),
                     os.path.join(rk, "LIVEPATCH-GENERIC"),
                     os.path.join(rk, "LIVEPATCH-NOP"),
                     os.path.join(rk, "KPATCH-DEBUG"),
                     os.path.join(ROOT, "tests", "fuzz", "fuzz-guest.sh"),
                     os.path.join(ROOT, "tests", "fuzz", "fuzzmod.py"),
                     os.path.join(ROOT, "tests", "stubs", "fakemake.py"),
                     os.path.join(rk, "stress.vm"),
                     os.path.join(rk, "shadow.vm"),
                     os.path.join(rk, "replace.vm"),
                     os.path.join(rk, "replace-set.vm"),
                     os.path.join(rk, "state.vm"),
                     os.path.join(rk, "state-hooks.c"),
                     os.path.join(rk, "busy.vm"),
                     os.path.join(rk, "objhooks.vm"),
                     os.path.join(rk, "obj-hooks.c"),
                     os.path.join(rk, "shadow-hooks.c"),
                     os.path.join(rk, "stress-upstream.vm")):
            text = read(path)[:3000]
            for field in ("Author: Vladyslav V. Prodan",
                          "Contact: github.com/click0", "Version: ",
                          "Idea: Federico Angelilli"):
                self.assertIn(field, text, path)

    def test_bsd2_license(self):
        # FreeBSD license guide: new files use BSD-2-Clause with the
        # template "Copyright (c) <year> <name>" + SPDX line, no "All
        # rights reserved", and not the obsolete BSD-2-Clause-FreeBSD.
        lic = read(os.path.join(KERNEL, "LICENSE"))
        self.assertTrue(lic.startswith("BSD 2-Clause License\n"))
        self.assertIn("\n2. Redistributions in binary form", lic)
        self.assertNotIn("\n3. ", lic)
        for path in (HEADER, MI, MD, APPLY, TEXTOWN_H, TEXTOWN_C):
            head = read(path)[:400]
            self.assertRegex(head, r"Copyright \(c\) 20\d\d Vladyslav V\. "
                             r"Prodan\n( \*|#)\n( \*|#) SPDX-License-"
                             r"Identifier: BSD-2-Clause\n", path)
            text = read(path)
            self.assertNotIn("All rights reserved", text, path)
            self.assertNotIn("BSD-2-Clause-FreeBSD", text, path)
            self.assertNotIn("BSD-3-Clause", text, path)
            self.assertNotIn("@", head, path)          # no e-mail address
        self.assertIn("BSD-2-Clause", read(DIFF)[:1200])
        self.assertIn("BSD-2-Clause", read(SDT_DIFF)[:1200])
        # Each change goes under the license of the file it changes.
        self.assertIn("BSD-3-Clause", read(FREE_DIFFS[0][1])[:1200])
        self.assertIn("BSD-2-Clause", read(FREE_DIFFS[1][1])[:1200])
        for _, diff in FREE_DIFFS[2:]:
            self.assertIn("contributed under BSD-3-Clause",
                          read(diff)[:1500])
        # The providers under the CDDL get their lines from apply.sh:
        # no text of theirs is kept here but the lines it looks for.
        for name in os.listdir(os.path.join(KERNEL, "patches")):
            self.assertNotIn("cddl", read(os.path.join(KERNEL, "patches",
                                                       name)), name)

    @unittest.skipUnless(shutil.which("sh"), "needs sh")
    def test_apply_refuses_other_directories(self):
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            p = subprocess.run(["sh", APPLY, "-n", tmp],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("not a FreeBSD source tree", p.stdout)
        finally:
            shutil.rmtree(tmp)


@unittest.skipUnless(shutil.which(CC), "needs clang")
class Arm64MachineTest(unittest.TestCase):
    """The code of kernel/sys/arm64/arm64/livepatch_machdep.c that reads
    and makes instructions, on the host: against the assembler and
    kpb/a64.py."""

    HARNESS = r"""
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
typedef unsigned int u_int;
#define nitems(x) (sizeof(x) / sizeof((x)[0]))
#define __unused __attribute__((unused))
#define KASSERT(c, m) do { if (!(c)) return KASSERT_FAILED; } while (0)
#define KASSERT_FAILED
#define powerof2(x) ((((x) - 1) & (x)) == 0)
/* sys/sys/proc.h */
#define TDF_UNUSED12 0x00400000
%(psr)s
%(defines)s
%(steps)s
/* What a stub reads: which side the running thread is on. */
struct thread {
	char td_pad[0x104];
	int td_flags;
};
struct pcpu {
	char pc_pad[0x18];
	struct thread *pc_curthread;
};
static struct livepatch_md_slot {
	uint32_t auth, load, jump, stop;
	uint64_t to;
} slots[LIVEPATCH_VENEERS];
/* Where the kernel has them: here, or out of reach of text[]. */
static struct livepatch_md_slot *livepatch_md_slots = slots;
static bool livepatch_md_taken[LIVEPATCH_VENEERS];
static u_int livepatch_md_ntaken, livepatch_md_nrooms;
static void
livepatch_md_slot_write(uintptr_t at, const struct livepatch_md_slot *slot)
{
	memcpy((void *)at, slot, sizeof(*slot));
}
size_t livepatch_md_head(uintptr_t addr);
/* Whether text[] is the kernel's, or a module's. */
static bool kernel = true;
static bool
livepatch_md_text(uintptr_t addr __unused, size_t len __unused)
{
	return (kernel);
}
%(body)s
%(walk)s
#undef KASSERT_FAILED
#define KASSERT_FAILED (-1)
%(stub)s
static _Alignas(4096) uint8_t text[8192], other[64];
static size_t unhex(const char *s, uint8_t *out, size_t max)
{
	size_t n;
	unsigned b;

	for (n = 0; n < max && sscanf(s + 2 * n, "%%2x", &b) == 1; n++)
		out[n] = b;
	return (n);
}
static void hex(const void *p, size_t n)
{
	size_t i;

	for (i = 0; i < n; i++)
		printf("%%02x", ((const uint8_t *)p)[i]);
	printf("\n");
}
/*
 * 'C LEN HEX': livepatch_md_check() of a function of these bytes.
 * 'R HEX': livepatch_md_retaddr() of the address behind them, and where
 * the call goes, from their start.  'J OFF HEX': the redirection of a
 * function to a place OFF bytes from its start.  'V FROM TO': a veneer.
 * 'F N': N veneers more, none given back: the errors.  'G': all given
 * back.  'T HEX': what sdt writes, a site as made, a site that is on.
 * 'P OFF SPSR': a program counter with that behind it, and OFF bytes from
 * it what would be the stack pointer, two words before; with the stack
 * ending behind the two, and one word earlier; and the same where a page
 * begins that has none before it.  'U NAME'.
 * 'M ROOM HEX HEX': the redirection of a function to another, with room
 * for a veneer ROOM bytes from it (0: none), and where its veneer is: 0
 * (none), S (one of the kernel's) or R (the room); then what is in it.
 * 'K 0|1|2': the text is a module's, the kernel's, or a module's that is
 * near the kernel.
 * 'B OFF HEX': livepatch_md_branch() at OFF of these bytes, from there.
 * 'E HEX': livepatch_framed() of these bytes.
 * 'L OFF HEX': livepatch_md_plt() of these bytes, OFF from the start of a
 * page, and from there.
 * 'Y HEX': livepatch_md_entry() of a function of these bytes.
 * 'S ON OFF HEX HEX HEX': a stub that leads the threads with the flag to
 * ON and the others to OFF (from the stub; 0: to the function itself, of
 * which these are the first bytes, and which is 4096 bytes away); what is
 * at ON and at OFF.  The addresses in it are printed as distances.
 */
int main(void)
{
	static char line[20000], a[9000], b[200], c[200];
	uint8_t code[LIVEPATCH_STUB_SIZE];
	uint8_t *pages;
	uint64_t *w;
	uintptr_t t, via;
	const char *why;
	unsigned long long v;
	uint8_t insn[LIVEPATCH_TEXT_MAX];
	uint32_t insn32, used;
	size_t k, len, n;
	long off, on;
	int error;

	pages = mmap(NULL, 2 * PAGE_SIZE, PROT_READ | PROT_WRITE,
	    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (pages == MAP_FAILED || mprotect(pages, PAGE_SIZE, PROT_NONE) != 0)
		return (4);
	while (fgets(line, sizeof(line), stdin) != NULL) {
		if (sscanf(line, "Y %%8999s", a) == 1) {
			n = unhex(a, text, sizeof(text));
			printf("%%zu\n", livepatch_md_entry(text, n));
		} else if (sscanf(line, "S %%ld %%ld %%199s %%199s %%199s", &on,
		    &off, a, b, c) == 5) {
			t = (uintptr_t)text;
			len = unhex(a, insn, sizeof(insn));
			if (on != 0)
				unhex(b, text + on, 4);
			if (off != 0)
				unhex(c, text + off, 4);
			error = livepatch_md_stub(code, t, on == 0 ? 0 : t + on,
			    off == 0 ? 0 : t + off, insn, len, t + 4096 + len);
			if (error != 0) {
				printf("%%d\n", error);
				continue;
			}
			/* An address stands where an 'ldr xN, .+k' reads. */
			for (n = 0, used = 0; n < sizeof(code); n += 4) {
				memcpy(&insn32, code + n, 4);
				if ((used >> n / 4 & 1) != 0 ||
				    insn32 >> 24 != 0x58)
					continue;
				k = n + (insn32 >> 5 & 0x7ffff) * 4;
				if (k + 8 > sizeof(code))
					return (6);
				used |= 3u << k / 4;
				memcpy(w, code + k, 8);
				w[0] -= t;
				memcpy(code + k, w, 8);
			}
			hex(code, sizeof(code));
		} else if (sscanf(line, "C %%zu %%8999s", &len, a) == 2) {
			n = unhex(a, text, sizeof(text));
			why = "-";
			error = livepatch_md_check((uintptr_t)text, n, len,
			    &why);
			printf("%%d %%s\n", error, error == 0 ? "-" : why);
		} else if (sscanf(line, "R %%8999s", a) == 1) {
			n = unhex(a, text, sizeof(text));
			t = livepatch_md_call_target((uintptr_t)text + n,
			    (uintptr_t)text);
			printf("%%d ", (int)livepatch_md_retaddr(
			    (uintptr_t)text + n, (uintptr_t)text));
			if (t == 0)
				printf("-\n");
			else
				printf("%%ld\n", (long)(t - (uintptr_t)text));
		} else if (sscanf(line, "J %%ld %%8999s", &off, a) == 2) {
			unhex(a, text, sizeof(text));
			len = livepatch_md_redirect(insn, (uintptr_t)text, 0,
			    (uintptr_t)text + off);
			printf("%%zu ", livepatch_md_head((uintptr_t)text));
			hex(insn, len);
		} else if (sscanf(line, "V %%8999s %%199s", a, b) == 2) {
			unhex(a, text, sizeof(text));
			unhex(b, other, sizeof(other));
			error = livepatch_md_veneer((uintptr_t)text,
			    (uintptr_t)other, 0, &via, &why);
			if (error != 0 || via !=
			    (uintptr_t)&livepatch_md_slots[0] ||
			    livepatch_md_slots[0].to != (uintptr_t)other)
				return (3);
			hex(&livepatch_md_slots[0], 16);
			livepatch_md_veneer_free(via);
		} else if (sscanf(line, "F %%zu", &n) == 1) {
			for (error = 0; n > 0; n--)
				error += livepatch_md_veneer((uintptr_t)text,
				    (uintptr_t)other, 0, &via, &why) != 0;
			printf("%%d %%u\n", error, livepatch_md_ntaken);
		} else if (line[0] == 'G') {
			for (n = 0; n < LIVEPATCH_VENEERS; n++) {
				via = (uintptr_t)&livepatch_md_slots[n];
				livepatch_md_veneer_free(via);
			}
			printf("%%u ", livepatch_md_ntaken);
			hex(&livepatch_md_slots[7], 24);
		} else if (sscanf(line, "T %%8999s", a) == 1) {
			n = unhex(a, text, sizeof(text));
			printf("%%d %%d %%d\n",
			    livepatch_md_tracepoint_write(text, n),
			    (int)livepatch_md_tracepoint_made((uintptr_t)text),
			    (int)livepatch_md_tracepoint_on((uintptr_t)text));
		} else if (sscanf(line, "P %%ld %%llx", &off, &v) == 2) {
			w = (uint64_t *)(pages + PAGE_SIZE + 64);
			w[-2] = (uintptr_t)w + off;
			w[1] = v;
			printf("%%d %%d", (int)livepatch_md_trappc(w,
			    (uintptr_t)w + 256),
			    (int)livepatch_md_trappc(w, (uintptr_t)&w[1]));
			w = (uint64_t *)(pages + PAGE_SIZE);
			w[1] = v;
			printf(" %%d\n", (int)livepatch_md_trappc(w,
			    (uintptr_t)w + 256));
		} else if (sscanf(line, "O %%llx", &v) == 1) {
			printf("%%llx\n", (unsigned long long)
			    livepatch_md_copy(v, v + 8, 16, 32));
		} else if (sscanf(line, "B %%zu %%8999s", &len, a) == 2) {
			unhex(a, text, sizeof(text));
			t = livepatch_md_branch((uintptr_t)text + len);
			if (t == 0)
				printf("-\n");
			else
				printf("%%ld\n",
				    (long)(t - (uintptr_t)text - len));
		} else if (sscanf(line, "E %%8999s", a) == 1) {
			n = unhex(a, text, LIVEPATCH_FRAME_MAX);
			printf("%%d\n", (int)livepatch_framed(text, n));
		} else if (sscanf(line, "L %%zu %%8999s", &len, a) == 2) {
			memset(text, 0, sizeof(text));
			unhex(a, text + len, sizeof(text) - len);
			t = livepatch_md_plt((uintptr_t)text + len);
			if (t == 0)
				printf("-\n");
			else
				printf("%%ld\n", (long)(t - (uintptr_t)text));
		} else if (sscanf(line, "K %%zu", &n) == 1) {
			kernel = n == 1;
			livepatch_md_slots = n != 0 ? slots :
			    (void *)((uintptr_t)slots + (1UL << 30));
			printf("-\n");
		} else if (sscanf(line, "M %%ld %%8999s %%199s", &off, a,
		    b) == 3) {
			unhex(a, text, sizeof(text));
			unhex(b, other, sizeof(other));
			t = off == 0 ? 0 : (uintptr_t)text + off;
			error = livepatch_md_veneer((uintptr_t)text,
			    (uintptr_t)other, t, &via, &why);
			len = livepatch_md_redirect(insn, (uintptr_t)text,
			    (uintptr_t)other, via);
			n = livepatch_md_long((uintptr_t)text, len);
			if (error != 0 || via == 0) {
				if (error == 0 && (len < 8 ||
				    (memcpy(&t, insn + len - 8, 8),
				    t != (uintptr_t)other)))
					return (3);
				printf("%%d 0 %%zu ", error, n);
				hex(insn, error == 0 ? len - 8 : 0);
				continue;
			}
			printf("%%d %%c %%zu ", error, via == t ? 'R' : 'S', n);
			if (via != t)
				via = (uintptr_t)text + 64;
			livepatch_md_redirect(insn, (uintptr_t)text, 0, via);
			for (n = 0; n < len; n++)
				printf("%%02x", insn[n]);
			if (via != t)
				via = (uintptr_t)&livepatch_md_slots[0];
			if (((struct livepatch_md_slot *)via)->to !=
			    (uintptr_t)other || livepatch_md_ntaken +
			    livepatch_md_nrooms != 1)
				return (3);
			printf(" ");
			for (n = 0; n < 16; n++)
				printf("%%02x", ((uint8_t *)via)[n]);
			livepatch_md_veneer_free(via);
			if (livepatch_md_ntaken + livepatch_md_nrooms != 0)
				return (3);
			printf(" ");
			hex((uint8_t *)via, LIVEPATCH_VENEER_SIZE);
		} else if (sscanf(line, "U %%8999s", a) == 1) {
			printf("%%d\n", livepatch_md_untouchable(a) != NULL);
		}
	}
	return (0);
}
"""
    # sys/arm64/include/armreg.h, as far as it is used.
    PSR = """\
#define PSR_T 0x20UL
#define PSR_M_EL1t 4UL
#define PSR_M_EL1h 5UL
#define PSR_M_EL2t 8UL
#define PSR_M_EL2h 9UL
#define PSR_M_32 0x10UL
#define PSR_M_MASK 0xfUL
#define STACKALIGNBYTES (16 - 1)
#define PAGE_SIZE 4096
#define PAGE_MASK (PAGE_SIZE - 1)"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-md64.")
        try:
            md = read(MD64)
            defines = re.findall(
                r"(?m)^#define\t(?:A64|LIVEPATCH)_(?:[^\\\n]|\\\n)*$", md)
            defines += re.findall(r"(?m)^#ifdef __aarch64__\n(#define\t"
                                  r"LIVEPATCH_(?:(?:TEXT|FRAME)_MAX|"
                                  r"VENEER_SIZE)\t.*)$", read(HEADER))
            defines += re.findall(r"(?m)^#define\t(?:LIVEPATCH_STUB_SIZE|"
                                  r"TDF_LIVEPATCH(?=\t+TDF_UNUSED12))\t.*$",
                                  read(HEADER))

            def body(name):
                m = re.search(r"(?m)^[a-z][a-z_0-9 *]*\n%s\(" % name, md)
                return md[m.start():md.index("\n}\n", m.start()) + 3]

            src = os.path.join(cls.tmp, "md.c")
            with open(src, "w") as f:
                f.write(cls.HARNESS % {
                    "psr": cls.PSR, "defines": "\n".join(defines),
                    "steps": frame_steps(), "walk": frame_walk(),
                    "body": "\n".join(body(n) for n in (
                        "livepatch_md_insn", "livepatch_md_b_target",
                        "livepatch_md_cond_target",
                        "livepatch_md_landing", "livepatch_md_head",
                        "livepatch_md_long", "livepatch_md_record",
                        "livepatch_md_step",
                        "livepatch_md_auth",
                        "livepatch_md_br", "livepatch_md_near",
                        "livepatch_md_need", "livepatch_md_site_jump",
                        "livepatch_md_tracepoint_on",
                        "livepatch_md_tracepoint_made",
                        "livepatch_md_tracepoint_write",
                        "livepatch_md_redirect", "livepatch_md_reach",
                        "livepatch_md_veneer",
                        "livepatch_md_veneer_free",
                        "livepatch_md_untouchable", "livepatch_md_trappc",
                        "livepatch_md_copy", "livepatch_md_branch",
                        "livepatch_md_check", "livepatch_md_retaddr",
                        "livepatch_md_call_target", "livepatch_md_plt",
                        "livepatch_md_ip", "livepatch_md_movable",
                        "livepatch_md_entry", "livepatch_md_quad",
                        "livepatch_md_far", "livepatch_md_moved")),
                    "stub": body("livepatch_md_stub")})
            cls.exe = os.path.join(cls.tmp, "md")
            p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                                "-fsanitize=undefined",
                                "-fsanitize-trap=undefined", "-o",
                                cls.exe, src], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               universal_newlines=True)
            if p.returncode != 0:
                raise AssertionError(p.stdout)
        except BaseException:
            shutil.rmtree(cls.tmp, True)
            raise

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def ask(self, lines):
        p = subprocess.run([self.exe], input="\n".join(lines) + "\n",
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout)
        out = p.stdout.splitlines()
        self.assertEqual(len(out), len(lines))
        return out

    def asm(self, text):
        """The bytes of some instructions, in hex."""
        src = os.path.join(self.tmp, "a.s")
        with open(src, "w") as f:
            f.write(".text\n" + "\n".join(text.split(";")) + "\n")
        obj = os.path.join(self.tmp, "a.o")
        p = subprocess.run([CC, "--target=aarch64-unknown-freebsd",
                            "-march=armv8.5-a", "-c", "-o", obj, src],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        if "unknown target" in p.stdout or "No available" in p.stdout:
            self.skipTest("needs clang for aarch64")
        self.assertEqual(p.returncode, 0, p.stdout)
        return bytes(elf.ElfFile(obj).section(".text").data).hex()

    def test_redirection(self):
        pads = {"bti c": 4, "bti jc": 4, "paciasp": 4, "pacibsp": 4,
                "bti j": 0, "nop": 0, "autiasp": 0}
        lines, want = [], []
        for pad, head in sorted(pads.items()):
            for rel in (0x1000, -0x2000, 0x7fffffc, -0x8000000):
                code = self.asm(pad + "; stp x29, x30, [sp, #-16]!")
                self.assertEqual(a64.landing_pad(bytes.fromhex(code)),
                                 head == 4)
                lines.append("J %d %s" % (head + rel, code))
                want.append("%d %s" % (head, self.asm(
                    "%sb .%+d" % (pad + "; " if head else "", rel))))
        # One instruction further than a branch goes, and between two.
        code = self.asm("nop; ret")
        lines += ["J %d %s" % (off, code)
                  for off in (0x8000000, -0x8000004, 0x1002)]
        want += ["0 "] * 3
        self.assertEqual(self.ask(lines), want)

    def test_veneers(self):
        take_back = {"paciasp": "autiasp", "pacibsp": "autibsp",
                     "bti c": "nop", "ret": "nop"}
        lines, want = [], []
        for old, back in sorted(take_back.items()):
            for new, jump in (("bti c", "br x16"), ("bti jc", "br x16"),
                              ("paciasp", "br x16"), ("bti j", "ret x16"),
                              ("mov x0, x1", "ret x16")):
                lines.append("V %s %s" % (self.asm(old), self.asm(new)))
                want.append(self.asm("%s; ldr x16, .+12; %s; brk #0" %
                                     (back, jump)))
        self.assertEqual(self.ask(lines), want)
        trap = self.asm("brk #0")
        self.assertEqual(self.ask(["F 1000", "F 30", "G", "F 1"]), [
            "0 1000", "6 1024", "0 " + trap * 6, "0 1"])

    def test_far_redirection(self):
        """A function of a module: a veneer in the room that the patch
        has, when that is in reach; else what one holds is written into
        it."""
        lines, want = ["K 0"], ["-"]
        brk = self.asm("; ".join(["brk #0"] * 6))
        for old, back in (("paciasp", "autiasp"), ("pacibsp", "autibsp"),
                          ("bti c", None), ("bti jc", None),
                          ("sub sp, sp, #16", "")):
            code = self.asm(old + "; ret; ret; ret; ret; ret")
            for new, jump in (("bti c", "br x16"), ("paciasp", "br x16"),
                              ("mov x0, x1", "ret x16")):
                insns = ([old] if back != "" else []) + (
                    [back] if back else []) + ["ldr x16, .+8", jump]
                for room in (0, 1 << 28, -(1 << 28), 4098):
                    lines.append("M %d %s %s" % (room, code, self.asm(new)))
                    want.append("0 0 1 " + self.asm("; ".join(insns)))
                head = [old] if back != "" else []
                slot = self.asm("%s; ldr x16, .+12; %s; brk #0" % (
                    back or "nop", jump))
                for room in (4096, 4096 + 24):
                    lines.append("M %d %s %s" % (room, code, self.asm(new)))
                    want.append("0 R 0 %s %s %s" % (self.asm("; ".join(
                        head + ["b .+%d" % (room - 4 * len(head))])), slot,
                        brk))
                # The kernel's own first, where they are in reach, as for
                # a module that the boot loader has loaded.
                lines += ["K 2", "M 4096 %s %s" % (code, self.asm(new)),
                          "K 0"]
                want += ["-", "0 S 0 %s %s %s" % (self.asm("; ".join(
                    head + ["b .+%d" % (64 - 4 * len(head))])), slot, brk),
                    "-"]
                self.assertEqual(
                    a64.entry_len(bytes.fromhex(code), far=True),
                    4 * len(insns) + 8)
        # The kernel's again: a veneer, and one instruction.
        got = self.ask(lines + ["K 1", "J 4096 " + self.asm("bti c")])
        self.assertEqual(got[:-2], want)
        self.assertEqual(got[-1], "4 " + self.asm("bti c; b .+4092"))

    def test_what_a_stub_may_run(self):
        """The first instruction that is replaced runs in the stub: by
        hand, then the rule of the tool on random instructions."""
        may = ("nop", "mov x8, x0", "mov w9, #7", "movk x0, #1, lsl #16",
               "movn x5, #0", "sub sp, sp, #0x40", "add x0, x1, #1, lsl #12",
               "and x2, x3, #0xff", "orr w8, wzr, #0xffff", "cmp x0, #0",
               "ubfx x0, x1, #3, #5", "extr x0, x1, x2, #3", "tst w1, #1",
               "add x0, x1, x2", "madd x0, x1, x2, x3", "udiv x0, x1, x2",
               "cset w0, ne", "csel x0, x1, x2, eq", "ccmp x0, x1, #4, ne",
               "clz x0, x0", "eor w0, w1, w2, lsr #4", "add x0, sp, w1, uxtw",
               "stp x29, x30, [sp, #-48]!", "stp x20, x19, [sp, #16]",
               "ldp w2, w1, [x0], #8", "stp q0, q1, [sp, #-32]!",
               "ldr x8, [x0]", "ldr w8, [x0, #0x40]", "str x30, [sp, #-16]!",
               "ldrb w0, [x0, x1]", "ldrsw x0, [x1, #4]", "ldur x0, [x1, #-8]",
               "prfm pldl1keep, [x0]", "ldadd x0, x1, [x2]",
               "ldr d0, [x0]", "str q1, [sp, #16]", "ldtr x0, [x1]",
               "dmb sy", "dmb ishld", "dmb osh",
               # Which the stub does in another way.
               "adr x0, .+8", "adr x30, .-1", "adrp x0, #4096",
               "adrp x8, #-4096", "cbz x0, .+8", "cbnz w3, .+4",
               "cbz w0, .+4096", "cbnz xzr, .+4096", "tbnz w0, #3, .+8",
               "tbz x9, #63, .+4096")
        not_ = ("ret", "b .", "bl .", "br x3", "blr x3", "b.eq .+8",
                "ldr x0, .+8", "ldrsw x0, .+8",
                "ldr q0, .+16", "prfm pldl1keep, .+8", "mrs x8, sp_el0",
                "msr daifset, #2", "isb", "dsb sy", "clrex", "sb", "svc #0", "brk #1",
                "hint #34", "xpaclri", "autiasp", "paciasp", "bti c",
                "wfi", "at s1e1r, x0",
                # Back, and further than an add reaches.
                "cbz x0, .", "cbz x0, .-4", "cbnz w3, .+4100",
                "tbz w0, #3, .", "tbnz x0, #40, .-32768",
                "tbz w0, #3, .+4100",
                # A pair of a read and a write that belong together.
                "ldxr x0, [x1]", "stxr w0, x1, [x2]", "ldaxr w0, [x1]",
                "ldar x0, [x1]", "ld1 { v0.16b }, [x0]", "udf #0",
                "fmov d0, x0", "fadd d0, d1, d2",
                # A signature made with the program counter (autiasppc,
                # paciasppc), or with a key at all.
                ".inst 0xf380001f", ".inst 0xdac1a3fe", "pacia x30, sp",
                # What the stub uses itself.
                "adr x16, .+8", "adrp x17, #4096", "cbz x16, .+8",
                "cbnz w17, .+8", "tbz w16, #3, .+8", "tbnz x17, #32, .+8",
                "mov x16, x0", "mov w17, #1", "movk x17, #1", "mov x0, x17",
                "add x0, x16, #1", "add x0, x1, w16, uxtw",
                "madd x0, x1, x2, x16", "extr x0, x1, x16, #3",
                "ldr x0, [x16]", "ldr x17, [x0]", "ldrb w0, [x0, x16]",
                "ldp x0, x17, [x1]", "stp x16, x17, [sp, #-16]!",
                "ldadd x16, x1, [x2]", "sub x16, sp, #16")
        for pad, head in (("", 0), ("paciasp; ", 4), ("bti c; ", 4)):
            got = self.ask(["Y " + self.asm(pad + i + "; ret")
                            for i in may + not_])
            for ins, g in zip(may + not_, got):
                if pad == "" and ins in ("paciasp", "bti c"):
                    want = "0"      # ret is what is replaced
                else:
                    want = str(head + 4) if ins in may else "0"
                self.assertEqual(g, want, (pad, ins))
        # Nothing behind it.
        self.assertEqual(self.ask(["Y " + self.asm(c) for c in (
            "bti c", "nop", "bti c; nop", "nop; nop", "bti c; nop; nop")]),
            ["0", "0", "0", "4", "8"])
        rng = random.Random(1600)
        codes = []
        for _ in range(20000):
            w = rng.getrandbits(32)
            if rng.random() < 0.7:      # the classes with a rule
                w = w & ~0x1E000000 | rng.choice((0x10, 0x12, 0x8, 0xA, 0xC,
                                                  0x18, 0x1A, 0x14, 0x16,
                                                  )) << 24
            if rng.random() < 0.3:      # tests that do not branch far
                w &= ~0xFE0000 | rng.getrandbits(24)
            if rng.random() < 0.02:     # barriers and others like them
                w = 0xD503301F | rng.getrandbits(7) << 5
            if rng.random() < 0.3:      # a name that must not be there
                at = rng.choice((0, 5, 10, 16))
                w = w & ~(31 << at) | rng.choice((16, 17)) << at
            code = w.to_bytes(4, "little") + bytes(4 * rng.randrange(3))
            codes.append(rng.choice((b"", b"\x3f\x23\x03\xd5")) + code)
        taken = 0
        for code, got in zip(codes, self.ask(["Y " + c.hex()
                                              for c in codes])):
            want = 0
            if a64.per_thread_problem(code) is None:
                want = a64.entry_len(code)
                taken += 1
            self.assertEqual(got, str(want), code.hex())
        self.assertGreater(taken, 4000)
        self.assertLess(taken, 16000)

    def test_stubs(self):
        from kpb import module
        bit = 22                    # TDF_UNUSED12 of the harness
        look = "ldr x16, [x18, #0x18]; ldr w16, [x16, #0x104]; "
        pads = (("bti c", "br x16"), ("paciasp", "br x16"),
                ("sub sp, sp, #16", "ret x16"), ("bti j", "ret x16"))
        lines, want = [], []

        def add(on, off, entry, at_on, at_off, text):
            lines.append("S %d %d %s %s %s" % (
                on, off, self.asm(entry), self.asm(at_on), self.asm(at_off)))
            code = self.asm(text)
            want.append(code + self.asm("brk #0") *
                        (module.STUB_SIZE // 4 - len(code) // 8))
        # One side is the function itself: an enable, a disable.
        for entry, again in (("stp x29, x30, [sp, #-32]!", ""),
                             ("mov x8, x0", ""),
                             ("bti c; mov w0, #1", ""),
                             ("paciasp; stp x29, x30, [sp, #-32]!",
                              "paciasp; "),
                             ("pacibsp; sub sp, sp, #64", "pacibsp; ")):
            own = "%s%s; ldr x16, .+8; ret x16; .quad %d" % (
                again, entry.split("; ")[-1],
                4096 + 4 * len(entry.split("; ")))
            for on, off, test, to in ((0, 256, "tbnz", 256),
                                      (512, 0, "tbz", 512)):
                add(on, off, entry, "nop", "nop",
                    "%s%s w16, #%d, .+8; b .+%d; %s" % (
                        look, test, bit, to - 12, own))
        # Its first instruction takes the program counter.
        load = "%sldr %s, .+20; ldr x16, .+8; ret x16; .quad %d; .quad %d"
        test = "%sldr x16, .+16; %s, .+8; add x16, x16, #%d; ret x16; " \
            ".quad %d"
        for pad, again in (("", ""), ("bti c; ", ""),
                           ("paciasp; ", "paciasp; ")):
            n = 4100 if pad == "" else 4104
            for ins, own in (
                    ("adr x9, .+16", load % (again, "x9", n, n + 12)),
                    ("adr x0, .-1", load % (again, "x0", n, n - 5)),
                    ("adrp x8, #0", load % (again, "x8", n, 4096)),
                    ("adrp x8, #0x7000", load % (again, "x8", n, 0x8000)),
                    ("adrp x3, #-0x3000", load % (again, "x3", n, -0x2000)),
                    ("cbz x3, .+24", test % (again, "cbnz x3", 20, n)),
                    ("cbnz w2, .+4", test % (again, "cbz w2", 0, n)),
                    ("cbz w0, .+4096", test % (again, "cbnz w0", 4092, n)),
                    ("tbz w1, #3, .+8", test % (again, "tbnz w1, #3", 4,
                                                n)),
                    ("tbnz x30, #63, .+4096", test % (
                        again, "tbz x30, #63", 4092, n))):
                add(0, 256, pad + ins, "nop", "nop",
                    "%stbnz w16, #%d, .+8; b .+244; %s" % (look, bit, own))
        # Both are replacements: of two patches, wherever they are.
        for (at_on, j_on) in pads:
            for (at_off, j_off) in pads:
                add(2048, 1024, "nop", at_on, at_off,
                    "%stbnz w16, #%d, .+20; ldr x16, .+8; %s; .quad 1024; "
                    "ldr x16, .+8; %s; .quad 2048" % (look, bit, j_off,
                                                      j_on))
        lines += ["S 0 0 1f2003d5 00 00",
                  # Not what livepatch_md_entry() says.
                  "S 0 256 " + "1f2003d5" * 3 + " 00 00", "S 0 256 zz 00 00",
                  "S 0 256 %s 00 00" % self.asm("cbz x0, .+4100"),
                  "S 0 256 %s 00 00" % self.asm("tbz x0, #1, .-4")]
        want += [str(errno.EINVAL)] * 3 + [str(errno.ERANGE)] * 2
        self.assertEqual(self.ask(lines), want)

    def run_stub(self, code, regs, flags):
        """What a stub of the harness does, an instruction at a time:
        where it goes, with x16 left out of the registers it changes."""
        regs = dict(regs)
        words = struct.unpack("<%dI" % (len(code) // 4), code)
        at = 0
        for _ in range(20):
            w = words[at // 4]
            rd = w & 31
            val = 0 if rd == 31 else regs[rd]
            if w == 0xF9400E50:         # ldr x16, [x18, #0x18]
                regs[16] = "thread"
            elif w == 0xB9410610:       # ldr w16, [x16, #0x104]
                self.assertEqual(regs[16], "thread")
                regs[16] = flags
            elif w >> 24 == 0x58:       # ldr xN, <literal>
                to = at + (w >> 5 & 0x7FFFF) * 4
                if rd != 31:
                    regs[rd] = struct.unpack_from("<q", code, to)[0]
            elif w & 0x7C000000 == 0x34000000:
                if w & 0x02000000:      # tbz, tbnz
                    val = val >> (w >> 26 & 32 | w >> 19 & 31) & 1
                    way = w >> 5 & 0x3FFF
                else:                   # cbz, cbnz
                    val &= (1 << (64 if w >> 31 else 32)) - 1
                    way = w >> 5 & 0x7FFFF
                if (val != 0) == bool(w >> 24 & 1):
                    at += way * 4
                    continue
            elif w & 0xFFC003FF == 0x91000210:
                regs[16] += w >> 10 & 0xFFF
            elif w in (a64.PACIASP, a64.PACIBSP):
                regs["signed"] = w
            elif w >> 26 == 5:          # b
                return at + (w & 0x3FFFFFF) * 4, regs
            elif w == 0xD65F0200:       # ret x16
                return regs[16], regs
            else:
                self.fail("%#x at %d" % (w, at))
            at += 4
        self.fail("no end")

    def test_stubs_do_what_the_instruction_does(self):
        rng = random.Random(1601)
        cases = []
        for _ in range(400):
            r = rng.choice([i for i in range(32) if i not in (16, 17, 18)])
            pad = rng.choice(("", "bti c; ", "paciasp; ", "pacibsp; "))
            here = 4096 + (4 if pad else 0)
            way = 4 * rng.choice((1, 2, 3, rng.randrange(1, 1025), 1024))
            kind = rng.choice(("cb", "tb", "adr", "adrp"))
            wide = rng.choice("xw")
            name = "%s%s" % (wide, "zr" if r == 31 else r)
            if kind == "cb":
                n = rng.randrange(2)
                text = "cb%sz %s, .+%d" % ("n" * n, name, way)
            elif kind == "tb":
                n = rng.randrange(2)
                b = rng.randrange(64 if wide == "x" else 32)
                text = "tb%sz %s, #%d, .+%d" % ("n" * n, name, b, way)
            elif kind == "adr":
                way = rng.randrange(-(1 << 20), 1 << 20)
                text = "adr %s, .%+d" % ("xzr" if r == 31 else "x%d" % r,
                                         way)
            else:
                way = rng.randrange(-(1 << 20), 1 << 20) << 12
                text = "adrp %s, #%d" % ("xzr" if r == 31 else "x%d" % r,
                                         way)
            for val in (0, 1 << rng.randrange(64), rng.getrandbits(64),
                        (1 << 64) - 1, 1 << 32):
                regs = {i: rng.getrandbits(64) for i in range(31)}
                regs[r] = 0 if r == 31 else val
                after, to = dict(regs), here + 4
                after.pop(31, None)
                if kind == "cb":
                    v = regs[r] & (1 << (64 if wide == "x" else 32)) - 1
                    if (v != 0) == bool(n):
                        to = here + way
                elif kind == "tb":
                    if regs[r] >> b & 1 == n:
                        to = here + way
                elif r != 31:
                    after[r] = here + way if kind == "adr" else \
                        (here & ~0xFFF) + way
                if pad.startswith("pac"):
                    after["signed"] = a64.PACIASP if "ia" in pad else \
                        a64.PACIBSP
                cases.append((pad + text, regs, after, to))
        texts = sorted({c[0] for c in cases})
        # Of twelve bytes at most: all at once.
        code = self.asm("; ".join(t + "; nop; .balign 16" for t in texts))
        codes = {t: code[32 * i:][:24 if ";" in t else 16]
                 for i, t in enumerate(texts)}
        want = {t: str(4 if t.count(";") == 0 else 8) for t in texts}
        got = self.ask(["Y " + codes[t] for t in texts])
        self.assertEqual(dict(zip(texts, got)), want)
        for on, off, flags in ((0, 256, 1 << 22), (512, 0, 0)):
            stubs = dict(zip(texts, self.ask(
                ["S %d %d %s 00 00" % (on, off, codes[t][:-8])
                 for t in texts])))
            for text, regs, after, to in cases:
                code = bytes.fromhex(stubs[text])
                regs.pop(31, None)
                end, left = self.run_stub(code, regs, flags)
                left[16] = after[16]
                self.assertEqual((end, left), (to, after), text)
                # Any other thread.
                end, left = self.run_stub(code, regs, flags ^ 1 << 22)
                left[16] = regs[16]
                self.assertEqual((end, left), (on or off, regs), text)

    def test_plt(self):
        # An entry of a module's PLT, and what is not one.
        asked, want = [], []

        def add(text, slot, off=0):
            asked.append("L %d %s" % (off, self.asm(text)))
            want.append("-" if slot is None else str(slot))
        entry = "adrp x16, #%d; ldr x17, [x16, #%d]; " \
            "add x16, x16, #%d; br x17"
        for page in (0x10000, 0, -0x1000, 0x7ffff000, -0x80000000):
            for low in (0, 0x958, 0xff8):
                add(entry % (page, low, low), page + low)
                add("bti c; " + entry % (page, low, low), page + low, 0xff0)
        add(entry % (0x1000, 8, 8) + "; nop; nop", 0x1008, 0x120)
        add("bti c; stp x16, x30, [sp, #-16]!; " + entry % (0, 0, 0), None)
        add("adrp x17, #0; ldr x17, [x16, #0]; add x16, x16, #0; br x17",
            None)
        add("adrp x16, #0; ldr x17, [x16, #0]; add x16, x16, #0; br x16",
            None)
        add("adrp x16, #0; ldr w17, [x16, #0]; add x16, x16, #0; br x17",
            None)
        add("adr x16, #0; ldr x17, [x16, #0]; add x16, x16, #0; br x17",
            None)
        add("paciasp; stp x29, x30, [sp, #-16]!; mov x29, sp; bl .", None)
        self.assertEqual(self.ask(asked), want)

    def test_frame_first(self):
        """Which functions save the link register in a frame record
        before they do anything else."""
        rec = "stp x29, x30, [sp, #%d]"
        cases = (
            ("paciasp; stp x29, x30, [sp, #-16]!; mov x29, sp; ret", 1),
            ("stp x29, x30, [sp, #-32]!; stp x20, x19, [sp, #16]; "
             "mov x29, sp; ret", 1),
            ("bti c; stp x29, x30, [sp, #-32]!; str x19, [sp, #16]; "
             "mov x29, sp", 1),
            ("paciasp; sub sp, sp, #112; " + rec % 16 +
             "; stp x28, x27, [sp, #32]; stp x26, x25, [sp, #48]"
             "; stp x24, x23, [sp, #64]; stp x22, x21, [sp, #80]"
             "; stp x20, x19, [sp, #96]; add x29, sp, #16", 1),
            ("sub sp, sp, #112; " + rec % 96 + "; add x29, sp, #96", 1),
            ("paciasp; stp x29, x30, [sp, #-96]!; sub x9, sp, #1056; "
             "stp x28, x27, [sp, #16]; mov x29, sp", 1),
            ("stp x29, x30, [sp, #-96]!; sub sp, sp, #1056; "
             "mov x29, sp", 0),
            ("stp x29, x30, [sp, #-96]!; sub x29, sp, #16; "
             "mov x29, sp", 0),
            # x29 is not made the address of the record, or not here.
            ("sub sp, sp, #112; " + rec % 96 + "; add x29, sp, #80", 0),
            ("paciasp; stp x29, x30, [sp, #-16]!; bl .", 0),
            ("stp x29, x30, [sp, #-16]!; add x29, sp, #16", 0),
            ("paciasp; stp x29, x30, [sp, #-16]!" + "; stp x20, x19, "
             "[sp, #16]" * 8 + "; mov x29, sp", 0),
            # Something else first, or no record.
            ("stp x30, x19, [sp, #-16]!; " + rec % 0 + "; mov x29, sp", 0),
            # Something first, that no call is part of.
            ("bti c; cbz x0, .+8; paciasp; stp x29, x30, [sp, #-16]!; "
             "mov x29, sp", 1),
            ("cbz x0, .+16; paciasp; " + rec % 0 + "; mov x29, sp; ret", 1),
            ("tbnz w0, #3, .+8; ret; " + rec % 0 + "; mov x29, sp", 1),
            ("ldr w8, [x0, #8]; cmp w8, #2; b.ne .+16; sub sp, sp, #16; " +
             rec % 0 + "; mov x29, sp; brk #1", 1),
            ("b .+8; nop; " + rec % 0 + "; mov x29, sp", 1),
            ("cbz x0, .+16; " + rec % 0 + "; mov x29, sp; bl .", 0),
            ("cbz x0, .+16; " + rec % 0 + "; mov x29, sp; blr x3", 0),
            ("cbz x0, .+16; " + rec % 0 + "; mov x29, sp; br x3", 0),
            ("cbz x0, .+16; " + rec % 0 + "; mov x29, sp; b .+64", 0),
            ("cbz x0, .+16; " + rec % 0 + "; mov x29, sp; retaa", 0),
            ("cbz x0, .+16; " + rec % 0 + "; mov x29, sp; brk #0x40d", 0),
            ("cbz x0, .+16; " + rec % 0 + "; mov x29, sp; .inst 0", 0),
            ("cbz x0, .-4; " + rec % 0 + "; mov x29, sp", 0),
            ("mov x0, #0; ret", 0),
            # x29 or x30 is not the caller's any more.
            ("mov x30, x3; " + rec % 0 + "; mov x29, sp", 0),
            ("ldp x3, x30, [x0]; " + rec % 0 + "; mov x29, sp", 0),
            ("mov x29, #0; " + rec % 0 + "; mov x29, sp", 0),
            ("add x0, x30, #4; " + rec % 0 + "; mov x29, sp", 1),
            ("stp x0, x1, [sp, #-16]!; mov x29, sp", 0),
            ("stp x29, x30, [x0, #16]; mov x29, sp", 0),
            ("ldp x29, x30, [sp], #16; ret", 0),
            ("stp x30, x29, [sp, #-16]!; mov x29, sp", 0),
            ("bti c", 0), ("bti c; sub sp, sp, #16", 0), ("ret", 0),
            # What the entry code of an interrupt does.
            ("stp x0, x1, [sp, #-368]!; stp x28, x29, [sp, #224]; "
             "add x29, sp, #288", 0),
        )
        got = self.ask(["E " + self.asm(c) for c, _ in cases] + ["E zz"])
        self.assertEqual(got, [str(w) for _, w in cases] + ["0"])

    def test_calls(self):
        cases = (("nop; bl .+64", "1 68"), ("bl .-8", "1 -8"),
                 ("blr x3", "1 -"), ("blraa x3, sp", "1 -"),
                 ("blrabz x9", "1 -"), ("b .+64", "0 -"), ("br x3", "0 -"),
                 ("ret", "0 -"), ("nop", "0 -"), ("svc #0", "0 -"),
                 # kinst's breakpoint over what may have been a call.
                 ("brk #0x40d", "1 -"), ("hlt #1", "0 -"))
        self.assertEqual(self.ask(["R " + self.asm(c) for c, _ in cases]),
                         [w for _, w in cases])

    def test_tracepoints(self):
        cases = (("b .+64", "1 0 1"), ("nop", "0 1 0"),
                 ("brk #0x40d", "-1 0 0"), ("bl .+64", "-1 0 0"),
                 ("nop; nop", "-1 1 0"))
        self.assertEqual(self.ask(["T " + self.asm(c) for c, _ in cases]),
                         [w for _, w in cases])

    def test_interrupted_contexts(self):
        ok = [0x4, 0x5, 0x8, 0x9, 0x3c5, 0x60000005, 0x80400009,
              0xa1c00c05]
        bad = [0, 0x10, 0x15, 0x1d3, 0x6, 0x7, 0xd, 0x25, 0x4005,
               0x08000005, 0xffff0000004c5c25, 0xffffffffffffffff]
        self.assertEqual(self.ask(["P 224 %x" % v for v in ok + bad]),
                         ["1 0 1"] * len(ok) + ["0 0 0"] * len(bad))
        # A small number behind an address is no program status when the
        # word before is no stack pointer: one of this stack, or below by
        # what a probe of DTrace can have moved it.
        sps = ((256, 1), (264, 0), (272, 0), (0, 1), (-4080, 1), (-4096, 1),
               (-4112, 0), (228, 0), (1 << 40, 0), (-1 << 40, 0))
        self.assertEqual(self.ask(["P %d 5" % off for off, _ in sps]),
                         ["%d 0 1" % is_one for _, is_one in sps])

    def test_copies_of_kinst(self):
        # kinst's copy does not say which function it is of: any one.
        self.assertEqual(self.ask(["O ffff0000deadb000"]),
                         ["ffff0000deadb000"])

    def test_ways_back_of_moved_instructions(self):
        # What ld makes for the erratum of the Cortex-A53, and what does
        # not lead back into a function or need not go there.
        cases = ((0, "ldr x8, [x8, #16]; b .-4096", "-"),
                 (4, "ldr x8, [x8, #16]; b .-4096", "-4096"),
                 (0, "b .+134217724", "134217724"),
                 (0, "b .-134217728", "-134217728"),
                 (2, "b .+64; b .+64", "-"), (0, "bl .+64", "-"),
                 (0, "b.eq .+64", "-"), (0, "cbz x0, .+64", "-"),
                 (0, "br x16", "-"), (0, "ret", "-"), (0, "nop", "-"))
        self.assertEqual(self.ask(["B %d %s" % (off, self.asm(c))
                                   for off, c, _ in cases]),
                         [w for _, _, w in cases])

    def test_check_is_the_tool_s(self):
        # By hand first: what each rule is for.
        back = "it branches back to its entry"
        short = "function too short to be redirected"
        brk = "breakpoint at the entry (DTrace probe?)"
        cases = (
            (0, "paciasp; mov x0, x1; ret", "0 -"),
            (8, "paciasp; mov x0, x1; ret", "0 -"),
            (4, "mov x0, x1; ret", "0 -"),
            (8, "mov x0, x1; ret", "%d more bytes to replace than can be" %
             errno.EINVAL),
            (0, "ret", "0 -"),
            (0, "bti c", "%d %s" % (errno.EINVAL, short)),
            (0, "bti c; brk #0x40d; ret", "%d %s" % (errno.EBUSY, brk)),
            (0, "brk #1; ret", "%d %s" % (errno.EBUSY, brk)),
            (0, "nop; brk #1; ret", "0 -"),
            # The landing pad itself may be branched to.
            (0, "bti c; ldr x0, [x0]; cbnz x0, .-8; ret", "0 -"),
            (0, "bti c; ldr x0, [x0]; cbnz x0, .-4; ret",
             "%d %s" % (errno.EINVAL, back)),
            (0, "ldr x0, [x0]; cbz w0, .-4; ret",
             "%d %s" % (errno.EINVAL, back)),
            (0, "nop; tbnz x0, #40, .-4", "%d %s" % (errno.EINVAL, back)),
            (0, "nop; nop; b.ne .-8", "%d %s" % (errno.EINVAL, back)),
            (0, "nop; nop; b .-8", "%d %s" % (errno.EINVAL, back)),
            (0, "nop; nop; bl .-8", "0 -"), (0, "b .", "%d %s" % (
                errno.EINVAL, back)))
        got = self.ask(["C %d %s" % (n, self.asm(c)) for n, c, _ in cases])
        for (n, c, want), g in zip(cases, got):
            self.assertEqual(g, want, (n, c))
        # Then random code, mostly branches: a64.entry_problem().
        rng = random.Random(64)
        codes = []
        for _ in range(3000):
            n = rng.randrange(1, 12)
            words = [rng.choice(sorted(a64.LANDING_PADS) + [0xd503201f] * 4)]
            for i in range(1, n):
                rel = rng.randrange(-i - 1, n - i + 1)
                words.append(rng.choice((
                    0x14000000 | rel & 0x3ffffff,
                    0x94000000 | rel & 0x3ffffff,
                    rng.choice((0x54000000, 0x34000000, 0xb5000000)) |
                    (rel & 0x7ffff) << 5 | rng.randrange(16),
                    rng.choice((0x36000000, 0xb7000000)) |
                    rng.randrange(32) << 19 | (rel & 0x3fff) << 5,
                    rng.getrandbits(32), 0xd503201f, 0xd503201f)))
            codes.append(b"".join(w.to_bytes(4, "little") for w in words))
        for far in (False, True):
            refused = 0
            for code, got in zip(codes, self.ask(
                    ["K %d" % (not far)] +
                    ["C 0 " + c.hex() for c in codes])[1:]):
                need = a64.entry_len(code, far)
                if len(code) < need:
                    want = "%d %s" % (errno.EINVAL, short)
                elif any(a64.word(code, i) & 0xffe0001f == 0xd4200000
                         for i in range(0, need, 4)):
                    want = "%d %s" % (errno.EBUSY, brk)
                elif a64.entry_problem(code):
                    want = "%d %s" % (errno.EINVAL, back)
                    refused += 1
                else:
                    want = "0 -"
                self.assertEqual(got, want, (far, code.hex()))
            self.assertGreater(refused, 400)
            self.assertLess(refused, 2500)
        # What is asked at the write: the longer redirection of a module's
        # function, or the one to a veneer, for which a breakpoint behind
        # it is in nobody's way.
        code = self.asm("paciasp" + "; nop" * 6)
        probed = self.asm("paciasp; nop; brk #1" + "; nop" * 4)
        self.assertEqual(self.ask(
            ["K 0"] + ["C %d %s" % (n, code) for n in (24, 20, 8)] +
            ["C %d %s" % (n, probed) for n in (24, 8)]), [
            "-", "0 -", "%d more bytes to replace than can be" %
            errno.EINVAL, "0 -", "%d %s" % (errno.EBUSY, brk), "0 -"])

    def test_what_the_switch_calls(self):
        from kpb import kernel
        names = list(kernel.SWITCH_PATH_ARM64)
        self.assertEqual(self.ask(["U " + n for n in names + [
            "pmap_klooku", "sysctl_hostname"]]), ["1"] * len(names) +
            ["0"] * 2)
        md = read(MD64)
        listed = md[md.index("\nlivepatch_md_untouchable("):]
        listed = listed[listed.index("{"):listed.index("};")]
        self.assertEqual(re.findall(r'"(\w+)"', listed), names)


class ColdPartTest(unittest.TestCase):
    """livepatch_cold_part(): which part of a function gcc has laid
    elsewhere, on functions written by hand for both architectures, two of
    them with one name, as statics of two files are."""

    HARNESS = r"""
#include <elf.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef unsigned long u_long;
typedef char *caddr_t;
typedef Elf64_Sym Elf_Sym;
typedef const Elf_Sym *c_linker_sym_t;
typedef void *linker_file_t;
typedef struct { caddr_t value; size_t size; } linker_symval_t;
#define	ELF_ST_TYPE(i)	ELF64_ST_TYPE(i)
#define	__noinline	__attribute__((noinline))

#include "image.h"
#define	LINKER_SYMTAB_GET(l, p)	(*(p) = syms, (long)(sizeof(syms) / \
    sizeof(syms[0])))
#define	LINKER_STRTAB_GET(l, p)	(*(p) = strs, (long)sizeof(strs))
#define	LINKER_DEBUG_SYMBOL_VALUES(l, s, v) ((v)->value = (caddr_t)text + \
    (s)->st_value, (v)->size = (s)->st_size, 0)

struct livepatch_func {
	const char	*name;
	uintptr_t	old_addr;
	size_t		old_size;
	const char	*cold_name;
	uintptr_t	cold;
	size_t		cold_size;
};

#include "body.c"

int
main(void)
{
	struct livepatch_func fn;
	size_t i;

	for (i = 0; i < sizeof(syms) / sizeof(syms[0]); i++) {
		if (ELF_ST_TYPE(syms[i].st_info) != STT_FUNC ||
		    strstr(strs + syms[i].st_name, ".") != NULL)
			continue;
		memset(&fn, 0, sizeof(fn));
		fn.name = strs + syms[i].st_name;
		fn.old_addr = (uintptr_t)text + syms[i].st_value;
		fn.old_size = syms[i].st_size;
		livepatch_cold_part(NULL, &fn);
		if (fn.cold == 0)
			printf("%s none\n", fn.name);
		else
			printf("%s %s %zu %zu\n", fn.name, fn.cold_name,
			    (size_t)(fn.cold - (uintptr_t)text), fn.cold_size);
	}
	return (0);
}
"""
    # (name, its code), {j}: a jump, {jc}: one on a condition, F<n>: the
    # n-th of them.
    CODE = (
        ("one.cold", "nop; {j} .Lone"),
        ("one", "nop; {jc} F0; nop; .Lone:; ret"),
        # Two of a name: each has a part of its own.
        ("two.cold", "nop; {j} .Ltwo_a"),
        ("two.cold", "nop; nop; {j} .Ltwo_b"),
        ("two", "{jc} F2; nop; .Ltwo_a:; ret"),
        ("two", "{jc} F3; nop; .Ltwo_b:; ret"),
        # One that never comes back, and one with a number that is only come
        # back from: the jump there has become something else.
        ("ends.cold", "ret"),
        ("ends", "nop; {jc} F6; ret"),
        ("back.cold.7", "nop; {j} .Lback"),
        ("back", "nop; nop; .Lback:; ret"),
        # Not one of its own: no jump leads from the one to the other.
        ("apart.cold", "ret"),
        ("apart", "nop; ret"),
        # Names that only begin like one, and jumps that lead there.
        ("like.colder", "ret"),
        ("like", "{jc} F12; ret"),
        ("lik", "{jc} F12; ret"),
        ("num.cold.x", "ret"),
        ("num", "{jc} F15; ret"),
        ("dot.cold.", "ret"),
        ("dot", "{jc} F17; ret"),
        ("alone", "{jc} F0; ret"),
    )
    PARTS = {4: 2, 5: 3, 1: 0, 7: 6, 9: 8}

    FUNCTIONS = {
        MD: ("livepatch_md_pad", "livepatch_md_modrm",
             "livepatch_md_movable", "livepatch_md_stack_reg",
             "livepatch_md_step"),
        MD64: ("livepatch_md_b_target", "livepatch_md_cond_target",
               "livepatch_md_record", "livepatch_md_step"),
    }

    def run_on(self, md, target, jump, cond):
        tmp = tempfile.mkdtemp(prefix="kpb-cold.")
        self.addCleanup(shutil.rmtree, tmp, True)

        def path(name):
            return os.path.join(tmp, name)

        lines = []
        for i, (_name, code) in enumerate(self.CODE):
            lines += [".p2align 4", ".type F%d, %%function" % i, "F%d:" % i]
            lines += code.format(j=jump, jc=cond).split(";")
            lines.append(".size F%d, . - F%d" % (i, i))
        with open(path("a.s"), "w") as f:
            f.write(".text\n" + "\n".join(lines) + "\n")
        p = subprocess.run([CC, "--target=" + target, "-c", "-o",
                            path("a.o"), path("a.s")],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        if "unknown target" in p.stdout or "No available" in p.stdout:
            self.skipTest("needs clang for " + target)
        self.assertEqual(p.returncode, 0, p.stdout)
        ef = elf.ElfFile(path("a.o"))
        self.addCleanup(ef.close)
        text = [x for x in ef.sections if x.name == ".text"][0]
        self.assertEqual(list(ef.relas_for(text.index)), [])
        code = bytes(text.data)
        at = {x.name: (x.value, x.size) for x in ef.symbols}
        places = [at["F%d" % i] for i in range(len(self.CODE))]
        strs, syms = b"\0", []
        # An undefined one, one without a size, and one that is no code,
        # with the name of a part, come first.
        for name, info, shndx, value, size in (
                ("one.cold", elf.STT_FUNC, 0) + places[0],
                ("one.cold", elf.STT_FUNC, 1, places[0][0], 0),
                ("one.cold", elf.STT_OBJECT, 1) + places[0]):
            syms.append((len(strs), info, shndx, value, size))
            strs += name.encode() + b"\0"
        for (name, _c), place in zip(self.CODE, places):
            syms.append((len(strs), elf.STT_FUNC, 1) + place)
            strs += name.encode() + b"\0"
        with open(path("image.h"), "w") as f:
            f.write("static const uint8_t text[] __attribute__((aligned("
                    "4096))) = {%s};\n" % ",".join(map(str, code)))
            f.write("static char strs[] = {%s};\n" %
                    ",".join(map(str, strs)))
            f.write("static const Elf_Sym syms[] = {%s};\n" % ",".join(
                "{%d,%d,0,%d,%d,%d}" % x for x in syms))
        md_text, mi = read(md), read(MI)
        parts = re.findall(
            r"(?m)^#define\t(?:LIVEPATCH|A64)_(?:[^\\\n]|\\\n)*$", md_text)
        parts.append(frame_steps())
        for name in self.FUNCTIONS[md]:
            m = re.search(r"(?m)^[a-z][a-z_0-9 *]*\n%s\(" % name, md_text)
            parts.append(md_text[m.start():
                                 md_text.index("\n}\n", m.start()) + 3])
        for name in ("sym_defined", "cold_suffix", "jumps_into",
                     "cold_part"):
            m = re.search(r"(?m)^static [a-z_ ]*\nlivepatch_%s\(" % name, mi)
            parts.append(mi[m.start():mi.index("\n}\n", m.start()) + 3])
        with open(path("body.c"), "w") as f:
            f.write("\n".join(parts))
        with open(path("h.c"), "w") as f:
            f.write(self.HARNESS)
        p = subprocess.run([CC, "-std=gnu11", "-O1", "-Wall", "-Werror",
                            "-Wno-unused-function",
                            "-fsanitize=undefined",
                            "-fsanitize-trap=undefined", "-o",
                            path("h"), path("h.c")], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        out = subprocess.check_output([path("h")], universal_newlines=True)
        want = []
        for i, (name, _c) in enumerate(self.CODE):
            if "." in name:
                continue
            j = self.PARTS.get(i)
            want.append(name + " none" if j is None else "%s %s %d %d" % (
                (name, self.CODE[j][0]) + places[j]))
        self.assertEqual(out.splitlines(), want)

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_amd64(self):
        self.run_on(MD, "x86_64-unknown-freebsd15", "jmp", "jne")

    @unittest.skipUnless(shutil.which(CC), "needs clang")
    def test_arm64(self):
        self.run_on(MD64, "aarch64-unknown-freebsd15", "b", "cbnz w0,")


class ApplyTest(unittest.TestCase):
    """kernel/apply.sh on a tree made up here: what it does to the other
    writers of kernel text (sys/sys/textown.h)."""

    FBT = "sys/cddl/dev/fbt/x86/fbt_isa.c"
    FBTC = "sys/cddl/dev/fbt/fbt.c"
    KINST = "sys/cddl/dev/kinst/amd64/kinst_isa.c"
    TRAMP = "sys/cddl/dev/kinst/trampoline.c"
    SDT = "sys/x86/x86/sdt_machdep.c"
    FBT64 = "sys/cddl/dev/fbt/aarch64/fbt_isa.c"
    KINST64 = "sys/cddl/dev/kinst/aarch64/kinst_isa.c"
    SDT64 = "sys/arm64/arm64/sdt_machdep.c"
    LINK64 = "sys/kern/link_elf.c"
    NMI = "sys/x86/x86/cpu_machdep.c"
    KLD = "sys/kern/kern_linker.c"
    MC = "sys/x86/x86/mca.c"
    # The functions that get another name, which the diffs do not show.
    BODIES = {NMI: "nmi_handle_intr(struct trapframe *frame)",
              MC: "mca_intr(void)"}
    # The lines apply.sh looks for, in something like their places.
    PROVIDER = """\
#include <sys/param.h>
#include <sys/other.h>

void
patch(struct probe *%(p)s, val_t val)
{
	intr = intr_disable();
	*%(p)s->%(f)s = val;
	intr_restore(intr);
}

int
%(fn)s
{
	instr = (uint8_t *)symval->value;
	limit = (uint8_t *)%(sp)ssymval->value + symval->size;
	return (walk(instr, limit));
}
"""
    # And for arm64, where the store goes through another address, with
    # interrupts enabled.
    PROVIDER64 = """\
#include <sys/param.h>
#include <sys/other.h>

void
patch(struct probe *%(p)s, %(t)s val)
{
	void *addr;

	if (!writable(%(p)s->%(f)s, &addr))
		panic("no");
	*(%(t)s *)addr = val;
	sync(%(p)s->%(f)s, 4);
}

int
%(fn)s
{
	instr = (%(i)s *)(symval->value);
	limit = (%(i)s *)(symval->value + symval->size);
	return (walk(instr, limit));
}
"""
    # Where kinst gets memory for its copies and gives it back.
    TRAMP_C = """\
#include <sys/param.h>
#include <sys/other.h>

static struct chunk *
get(void)
{
	kinst_trampoline_fill((uint8_t *)trampaddr, KINST_TRAMPCHUNK_SIZE);

	return (make(trampaddr));
}

static void
put(struct chunk *chunk)
{
	remove(chunk);
	kmem_unback(kernel_object, (vm_offset_t)chunk->addr,
	    KINST_TRAMPCHUNK_SIZE);
}
"""
    # And those of fbt's file of its own (sys/cddl/dev/fbt/fbt.c).
    FBT_C = """\
#include <sys/param.h>
#include <sys/systm.h>

static void	fbt_provide_module(void *, modctl_t *);

static dtrace_pops_t fbt_pops = {
	.dtps_provide =		NULL,
	.dtps_provide_module =	fbt_provide_module,
};

static void
fbt_provide_module(void *arg, modctl_t *lf)
{
	(void) linker_file_function_listall(lf, fbt_provide_module_function, modname);
}

static int
fbt_unload(void)
{
	if ((error = dtrace_unregister(fbt_id)) != 0)
		return (error);

	/* Free the probe table. */
	free(fbt_probetab, M_FBT);
	return (error);
}
"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-apply.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.put("sys/kern/link_elf_obj.c",
                 "/* link_elf_obj_livepatch_sum() is here */\n")
        self.put("sys/conf/files.amd64", "")
        self.put("sys/conf/files.arm64", "")
        self.put("sys/conf/files", "kern/subr_trap.c\t\tstandard\n")
        self.put("sys/conf/options", "")
        self.put("sys/sys/elf_common.h",
                 "#define\tSHN_LOOS\t0xff20\n"
                 "#define\tSHN_FREEBSD_CACHED\tSHN_LOOS\n"
                 "#define\tSHN_HIOS\t0xff3f\n")
        os.makedirs(os.path.join(self.tmp, "sys/amd64/amd64"))
        self.put(self.FBT, self.PROVIDER % {
            "p": "fbt", "f": "fbtp_patchpoint", "sp": " ",
            "fn": "fbt_provide_module_function(linker_file_t lf, "
                  "int symindx,\n    linker_symval_t *symval, "
                  "void *opaque)"})
        self.put(self.FBTC, self.FBT_C)
        self.put(self.TRAMP, self.TRAMP_C)
        self.put(self.KINST, self.PROVIDER % {
            "p": "kp", "f": "kp_patchpoint", "sp": "",
            "fn": "provide(linker_symval_t *symval)"})
        self.put(self.FBT64, self.PROVIDER64 % {
            "p": "fbt", "f": "fbtp_patchpoint", "t": "fbt_patchval_t",
            "i": "uint32_t",
            "fn": "fbt_provide_module_function(linker_file_t lf, "
                  "int symindx,\n    linker_symval_t *symval, "
                  "void *opaque)"})
        self.put(self.KINST64, self.PROVIDER64 % {
            "p": "kp", "f": "kp_patchpoint", "t": "kinst_patchval_t",
            "i": "kinst_patchval_t",
            "fn": "provide(linker_symval_t *symval)"})
        # The files the diffs were made against, as far as they show.
        for rel, diff in ((self.SDT, SDT_DIFF),
                          (self.SDT64, SDT64_DIFF),
                          (self.LINK64, DIFF64),
                          (self.NMI, NMI_DIFF),
                          (self.KLD, KLD_DIFF),
                          (self.MC, MC_DIFF)) + FREE_DIFFS + POKE_DIFFS:
            before = self.before(diff)
            if rel == POKE_DIFFS[1][0]:
                # The function that is changed, by which apply.sh tells
                # a kernel with FRED; and trap(), with a diff of its own.
                before = self.before(NMI14_DIFF) + before
                before += ["trap(struct trapframe *frame)",
                           "trap_fred_k(struct trapframe_fred *frame)"]
            elif rel in self.BODIES:
                before.append(self.BODIES[rel])
            elif rel == self.LINK64:
                # The lookup with a diff of its own.
                before += ["link_elf_lookup_debug_symbol_ctf(void)"]
                before += self.before(CTF_DIFF)
            self.put(rel, "\n".join(before) + "\n")

    @staticmethod
    def before(diff):
        """The lines that DIFF was made against, as far as it shows."""
        before = []
        for line in read(diff).split("\n"):
            if line[:1] in (" ", "-") and not line.startswith("--- "):
                before.append(line[1:])
            elif line.startswith("@@") and before:
                before.append("/* ... */")
        return before

    def put(self, rel, text):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def get(self, rel):
        return read(os.path.join(self.tmp, rel))

    def apply(self, *args):
        p = subprocess.run(["sh", APPLY] + list(args) + [self.tmp],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        return p.returncode, p.stdout

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_other_writers_of_text(self):
        rc, out = self.apply("-n")
        self.assertEqual(rc, 0, out)
        self.assertIn("DTrace sdt: todo, fbt: todo, kinst: todo; "
                      "NMI handler: todo; machine check handler: todo; "
                      "arm64: linker hooks: todo, ctf, sdt: todo, fbt: todo, "
                      "kinst: todo; kinst's copies: todo; "
                      "allocators: todo; refused unloads: todo; "
                      "breakpoints and new threads: "
                      "todo)", out)
        for rel in (self.FBT, self.FBT64, self.KINST64, self.SDT64,
                    self.TRAMP):
            self.assertNotIn("text_", self.get(rel))
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        for rel, ptr in ((self.FBT, "fbt->fbtp_patchpoint"),
                         (self.KINST, "kp->kp_patchpoint")):
            text = self.get(rel)
            self.assertIn("#include <sys/param.h>\n"
                          "#include <sys/textown.h>\n", text, rel)
            # The store is asked for, with interrupts off already, and
            # says what it would write.
            self.assertIn(
                "\tintr = intr_disable();\n"
                "\tif (!text_claimed_write((uintptr_t)%s, &val, "
                "sizeof(val)))\n"
                "\t\t*%s = val;\n\tintr_restore(intr);\n" % (ptr, ptr),
                text, rel)
            # No probes for a function whose entry is not its own; fbt
            # has the function noted.
            self.assertRegex(
                text, r"\tlimit = .*;\n\tif \(%s\)\n"
                r"\t\treturn \(0\);\n\treturn \(walk" % re.escape(
                    "text_claimed_func(lf, symindx, symval)"
                    if rel == self.FBT else
                    "text_claimed((uintptr_t)instr, 1)"), rel)
            self.assertFalse(os.path.exists(
                os.path.join(self.tmp, rel + ".orig")))
        # On arm64 interrupts are off from the question to the store.
        for rel, ptr, t in (
                (self.FBT64, "fbt->fbtp_patchpoint", "fbt_patchval_t"),
                (self.KINST64, "kp->kp_patchpoint", "kinst_patchval_t")):
            text = self.get(rel)
            self.assertIn("#include <sys/param.h>\n"
                          "#include <sys/textown.h>\n", text, rel)
            self.assertIn("{\n\tvoid *addr;\n\tregister_t intr;\n", text)
            self.assertIn(
                "\tintr = intr_disable();\n"
                "\tif (!text_claimed_write((uintptr_t)%s, &val, "
                "sizeof(val)))\n"
                "\t\t*(%s *)addr = val;\n\tintr_restore(intr);\n"
                "\tsync(" % (ptr, t), text, rel)
            self.assertRegex(
                text, r"\tlimit = .*;\n\tif \(%s\)\n"
                r"\t\treturn \(0\);\n\treturn \(walk" % re.escape(
                    "text_claimed_func(lf, symindx, symval)"
                    if rel == self.FBT64 else
                    "text_claimed((uintptr_t)instr, 1)"), rel)
            self.assertFalse(os.path.exists(
                os.path.join(self.tmp, rel + ".orig")))
        # kinst says where it runs its copies: once the memory can be
        # read, and until before it is taken away.
        text = self.get(self.TRAMP)
        self.assertIn("#include <sys/param.h>\n#include <sys/textown.h>\n",
                      text)
        self.assertIn("KINST_TRAMPCHUNK_SIZE);\n\ttext_copies_add(trampaddr, "
                      "KINST_TRAMPCHUNK_SIZE);\n\n\treturn", text)
        self.assertIn("\tremove(chunk);\n"
                      "\ttext_copies_gone((uintptr_t)chunk->addr);\n"
                      "\tkmem_unback(", text)
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp, self.TRAMP + ".orig")))
        self.assertEqual(self.get(self.SDT64).count(
            "\tif (text_claimed_write(patchpoint, &instr, sizeof(instr)))\n"
            "\t\treturn;\n"), 2)
        link = self.get(self.LINK64)
        self.assertIn("\nlink_elf_livepatch_relocate(linker_file_t lf)\n",
                      link)
        # Each lookup of a name passes the references of a patch by.
        self.assertGreaterEqual(link.count("!= SHN_FREEBSD_KPATCH"), 2)
        self.assertIn("!= SHN_FREEBSD_KPATCH",
                      link[link.index("link_elf_lookup_debug_symbol_ctf("):])
        self.assertIn("\n#define\tSHN_FREEBSD_KPATCH\t(SHN_LOOS + 1)\t"
                      "/* Live patch reference. */\n#define\tSHN_HIOS",
                      self.get("sys/sys/elf_common.h"))
        for arch in ("amd64", "arm64"):
            self.assertEqual(self.get("sys/conf/files." + arch).split(), [
                arch + "/%s/livepatch_machdep.c" % arch, "optional",
                "livepatch", "kern/kern_livepatch.c", "optional",
                "livepatch"])
            rel = "sys/%s/%s/livepatch_machdep.c" % (arch, arch)
            self.assertEqual(self.get(rel), read(os.path.join(KERNEL, rel)))
        # fbt makes their probes when DTrace asks it for probes, walks
        # files as the notes want it, and has them forgotten when it
        # goes.
        fbt = self.get(self.FBTC)
        self.assertIn("#include <sys/param.h>\n#include <sys/textown.h>\n"
                      "#include <sys/systm.h>\n", fbt)
        self.assertIn(
            "\nstatic void\nfbt_provide_left(void *arg __unused, "
            "dtrace_probedesc_t *desc __unused)\n{\n\n"
            "\ttext_provide_left(fbt_provide_module_function);\n}\n\n"
            "static dtrace_pops_t fbt_pops = {\n"
            "\t.dtps_provide =\t\tfbt_provide_left,\n", fbt)
        self.assertIn("\t(void) text_provide_file(lf, "
                      "fbt_provide_module_function, modname);\n", fbt)
        self.assertIn("\t\treturn (error);\n\n"
                      "\ttext_provide_forget(fbt_provide_module_function);\n"
                      "\n\t/* Free the probe table. */\n", fbt)
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp, self.FBTC + ".orig")))
        sdt = self.get(self.SDT)
        self.assertEqual(sdt.count(
            "\tif (text_claimed_write(patchpoint, instr, sizeof(instr)))\n"
            "\t\treturn;\n"), 1)
        # The other question is a function around the one that was there.
        self.assertIn(
            "\tif (!text_claimed_write(patchpoint, nop, sizeof(nop)))\n"
            "\t\tsdt_tracepoint_restore1(patchpoint);\n}\n\nstatic void\n"
            "sdt_tracepoint_restore1(uintptr_t patchpoint)\n{\n", sdt)
        self.assertIn("#include <sys/textown.h>\n", sdt)
        self.assertIn("\nkern/subr_textown.c\t\tstandard\n",
                      self.get("sys/conf/files"))
        for rel in ("sys/sys/textown.h", "sys/kern/subr_textown.c"):
            self.assertEqual(self.get(rel),
                             read(os.path.join(KERNEL, rel)))
        nmi = self.get(self.NMI)
        self.assertIn("\tif (livepatch_md_nmi_enter())\n\t\treturn;\n"
                      "\tnmi_handle_intr1(frame);\n"
                      "\tlivepatch_md_nmi_exit();\n", nmi)
        self.assertIn("\tif (nmi && livepatch_md_nmi_enter())\n"
                      "\t\treturn;\n\ttrap1(frame);\n",
                      self.get(POKE_DIFFS[1][0]))
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp, self.NMI + ".orig")))
        mc = self.get(self.MC)
        self.assertIn("\tif (livepatch_md_mc_enter())\n\t\treturn;\n"
                      "\tmca_intr1();\n\tlivepatch_md_mc_exit();\n", mc)
        self.assertIn('\n#include "opt_livepatch.h"\n\n#include '
                      '<sys/param.h>\n', mc)
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp, self.MC + ".orig")))
        # linker_file_unload() with a frame around it, which sees every
        # way out with the file loaded; without the option as it was.
        kld = self.get(self.KLD)
        self.assertIn("\terror = linker_file_unload1(file, flags);\n"
                      "\tif (error != 0)\n"
                      "\t\tlivepatch_link_stays(file);\n"
                      "\treturn (error);\n}\n\nstatic int\n"
                      "linker_file_unload1(linker_file_t file, int flags)\n"
                      "#else\nint\n"
                      "linker_file_unload(linker_file_t file, int flags)\n"
                      "#endif\n{\n\tmodule_t mod, next;\n", kld)
        self.assertIn('#include "opt_livepatch.h"\n', kld)
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp, self.KLD + ".orig")))
        # free(9) reports the address it was given, before a debugging
        # allocator can turn it into another; uma_zfree(9) its item.
        self.assertIn("\tLIVEPATCH_OBJECT_FREED(addr);\n#endif\n"
                      "#ifdef MALLOC_DEBUG\n",
                      self.get(FREE_DIFFS[0][0]))
        self.assertEqual(self.get(FREE_DIFFS[1][0]).count(
            "\tLIVEPATCH_OBJECT_FREED(item);\n"
            "\tLIVEPATCH_ITEM_FREED(item, zone->uz_size,\n"), 2)
        # kmem_free(9) before the memory is unmapped.
        self.assertIn("\tLIVEPATCH_OBJECT_FREED(addr);\n"
                      "\tLIVEPATCH_MEMORY_FREED(addr, size);\n#endif\n"
                      "\tsize = round_page(size);\n",
                      self.get(FREE_DIFFS[2][0]))
        # A page by its struct vm_page, once it is known not to be a
        # fictitious one.
        self.assertIn("\t\treturn (false);\n\t}\n\n#ifdef LIVEPATCH\n"
                      "\t/* The shadow variables of a live patch that go "
                      "with this page. */\n"
                      "\tLIVEPATCH_PAGE_FREED(m);\n#endif\n",
                      self.get(FREE_DIFFS[3][0]))
        for rel, _ in FREE_DIFFS:
            self.assertIn('#include "opt_livepatch.h"\n', self.get(rel))
            self.assertIn("#ifdef LIVEPATCH\n#include <sys/livepatch.h>\n"
                          "#endif\n", self.get(rel))
            self.assertFalse(os.path.exists(
                os.path.join(self.tmp, rel + ".orig")))
        # A breakpoint in kernel mode is asked about before DTrace's
        # handler, and only while a table is set; with FRED as well.
        trap = self.get(POKE_DIFFS[0][0])
        self.assertRegex(trap, r"\tcmpq\t\$0,livepatch_md_pokes\(%rip\)\n"
                         r"\tje\t1f\n(.*\n)*\tcall\tlivepatch_md_bpt\n"
                         r"(.*\n)*1:\n#endif\n#ifdef KDTRACE_HOOKS\n")
        self.assertIn("livepatch_md_bpt(&frame->tf_idt))\n\t\treturn;\n",
                      self.get(POKE_DIFFS[1][0]))
        # A new thread is marked while a switch marks all.
        self.assertIn("\ttd->td_flags    = TDF_INMEM;\n#ifdef LIVEPATCH\n"
                      "\t/* While a switch of live patches marks every "
                      "thread. */\n\tLIVEPATCH_THREAD_NEW(td, false);\n",
                      self.get(POKE_DIFFS[2][0]))
        self.assertIn("\tp2->p_state = PRS_NORMAL;\n\tPROC_SUNLOCK(p2);\n"
                      "#ifdef LIVEPATCH\n", self.get(POKE_DIFFS[3][0]))
        self.assertIn("\tLIVEPATCH_THREAD_NEW(td2, true);\n",
                      self.get(POKE_DIFFS[3][0]))
        for rel, _ in POKE_DIFFS:
            self.assertIn('#include "opt_livepatch.h"\n', self.get(rel))
            self.assertFalse(os.path.exists(
                os.path.join(self.tmp, rel + ".orig")))
        # Again: nothing changes.
        files = (self.FBT, self.FBTC, self.KINST, self.TRAMP, self.SDT,
                 self.NMI, self.KLD,
                 self.MC, self.FBT64, self.KINST64, self.SDT64,
                 self.LINK64, "sys/conf/files", "sys/conf/files.amd64",
                 "sys/conf/files.arm64") + tuple(
                     rel for rel, _ in FREE_DIFFS + POKE_DIFFS)
        first = [self.get(rel) for rel in files]
        rc, out = self.apply("-n")
        self.assertIn("DTrace sdt: done, fbt: done, kinst: done; "
                      "NMI handler: done; machine check handler: done; "
                      "arm64: linker hooks: done, sdt: done, fbt: done, "
                      "kinst: done; kinst's copies: done; "
                      "allocators: done; refused unloads: done; "
                      "breakpoints and new threads: "
                      "done)", out)
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        self.assertEqual([self.get(rel) for rel in files], first)
        # A tree with the question of an earlier version, which did not
        # say what would be written: those lines are changed in place.
        # (sdt's two looked the same then.)
        first[files.index(self.SDT)] = (
            "\tif (text_claimed_write(patchpoint, instr, sizeof(instr)))\n"
            "\t\treturn;\n" * 2)
        self.put(self.SDT, first[files.index(self.SDT)])
        for rel, what in ((self.FBT, "&val, "), (self.KINST, "&val, "),
                          (self.SDT, "instr, ")):
            text = self.get(rel)
            self.assertIn("text_claimed_write(", text)
            self.put(rel, re.sub(
                r"text_claimed_write\((.*), " + what + r"sizeof\(",
                r"text_claimed(\1, sizeof(", text))
            self.assertNotIn("text_claimed_write", self.get(rel))
        rc, out = self.apply("-n")
        self.assertIn("DTrace sdt: older, fbt: older, kinst: older; ", out)
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("says what it would have written"), 3)
        self.assertEqual([self.get(rel) for rel in files], first)
        # kinst as an earlier version left it, which did not say where
        # its copies are.
        self.put(self.TRAMP, self.TRAMP_C)
        rc, out = self.apply("-n")
        self.assertIn("kinst: done; kinst's copies: todo; ", out)
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        self.assertEqual([self.get(rel) for rel in files], first)
        # fbt as an earlier version left it, which did not note what it
        # left out: it does now.
        self.put(self.FBT, self.get(self.FBT).replace(
            "text_claimed_func(lf, symindx, symval)",
            "text_claimed((uintptr_t)instr, 1)"))
        self.put(self.FBTC, self.FBT_C)
        rc, out = self.apply("-n")
        self.assertIn("DTrace sdt: done, fbt: older, kinst: done; ", out)
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        self.assertIn("cddl/dev/fbt makes the probes it left out", out)
        self.assertNotIn("asks before it writes", out)
        self.assertEqual([self.get(rel) for rel in files], first)
        # The allocators of an earlier version, which did not say how much
        # memory goes: such a kernel would keep the members of what is
        # freed (livepatch_member_ref()).
        for rel, what in (
                ("sys/vm/uma_core.c", r"\tLIVEPATCH_ITEM_FREED\([^;]*;\n"),
                ("sys/vm/vm_kern.c", r"\tLIVEPATCH_MEMORY_FREED\([^;]*;\n")):
            now = self.get(rel)
            self.put(rel, re.sub(what, "", now))
            self.assertNotEqual(self.get(rel), now)
            for args in ("-n",), ():
                rc, out = self.apply(*args)
                self.assertEqual(rc, 1, out)
                self.assertIn(rel + " has the hooks of an older version; "
                              "restore the file", out)
            self.put(rel, now)
        # And the questions of an earlier version, which had the body of
        # the function in them: a patch for it would be refused.
        for rel, old, new in (
                (self.NMI, "\n#define\tnmi_handle_intr(", "\n#define\tnhi("),
                (self.MC, " __noinline;\n", ";\n"),
                (POKE_DIFFS[1][0], "\tif (nmi && ", "\tif ("),
                (POKE_DIFFS[1][0], "livepatch_md_nmi_e", "e")):
            now = self.get(rel)
            self.put(rel, now.replace(old, new))
            self.assertNotEqual(self.get(rel), now)
            rc, out = self.apply("-n")
            self.assertEqual(rc, 1, out)
            self.assertIn(rel + " has the hooks of an older version; "
                          "restore the file", out)
            self.put(rel, now)
        self.assertEqual(self.apply("-n")[0], 0)

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_no_guess_and_no_fred(self):
        # FreeBSD 15.1 has no trap_fred_k() in trap.c: only trap() is
        # changed there.
        trap = POKE_DIFFS[1][0]
        text = self.get(trap)
        self.assertRegex(text, r"(?m)^trap_fred_k\(")
        old = text.replace("trap_fred_k(", "trap_other(")
        self.put(trap, old)
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        self.assertIn("\ttrap1(frame);\n", self.get(trap))
        self.assertNotIn("livepatch_md_bpt", self.get(trap))
        self.assertIn("livepatch_md_bpt", self.get(POKE_DIFFS[0][0]))
        rc, out = self.apply("-n")
        self.assertIn("breakpoints and new threads: done)", out)
        # A place where only one line of the context is another: no
        # guess is made.
        mc = self.get(self.MC)
        os.unlink(os.path.join(self.tmp, self.MC))
        self.setUp()
        changed = self.get(self.MC).replace("enum scan_mode {\n",
                                            "enum scan_kind {\n")
        self.assertNotEqual(changed, self.get(self.MC))
        self.assertNotIn(changed, mc)
        self.put(self.MC, changed)
        for args in (("-n",), ()):
            rc, out = self.apply(*args)
            self.assertEqual(rc, 1, out)
            self.assertIn("mca.c.diff does not apply", out)

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_a_function_of_other_arguments(self):
        # The diffs do not touch the functions that they rename.
        for rel, name, diff in (
                (self.NMI, "nmi_handle_intr", "cpu_machdep.c"),
                (POKE_DIFFS[1][0], "trap", "trap-nmi.c"),
                (self.MC, "mca_intr", "mca.c")):
            text = self.get(rel)
            self.assertIn("\n%s(" % name, text)
            self.put(rel, text.replace("\n%s(" % name, "\n%s(int n, " % name))
            rc, out = self.apply()
            self.assertEqual(rc, 1, out)
            self.assertIn("patches/%s.diff does not apply" % diff, out)
            self.put(rel, text)

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_freebsd_14(self):
        # SDT probes that are no tracepoints, NMIs that trap() hands out,
        # no FRED, no lookup for the types of DDB, and another type in
        # the providers of arm64.
        os.unlink(os.path.join(self.tmp, self.SDT))
        os.unlink(os.path.join(self.tmp, self.SDT64))
        trap = POKE_DIFFS[1][0]
        self.put(trap, "\n".join(self.before(NMI14_DIFF) + [
            "trap(struct trapframe *frame)"]) + "\n")
        nmi = ("nmi_handle_intr(u_int type, struct trapframe *frame)\n"
               "{\n}\n")
        self.put(self.NMI, nmi)
        self.put(self.LINK64, "\n".join(self.before(DIFF64)) + "\n")
        self.put("sys/sys/elf_common.h",
                 "#define\tSHN_FBSD_CACHED\tSHN_LOOS\n"
                 "#define\tSHN_HIOS\t0xff3f\n")
        for rel in (self.FBT64, self.KINST64):
            self.put(rel, self.get(rel).replace("void *addr;",
                                                "vm_offset_t addr;"))
        rc, out = self.apply("-n")
        self.assertEqual(rc, 0, out)
        self.assertIn("DTrace sdt: none, fbt: todo, kinst: todo; "
                      "NMI handler: todo; machine check handler: todo; "
                      "arm64: linker hooks: todo, sdt: none, fbt: todo, "
                      "kinst: todo; ", out)
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        self.assertIn("patched sys/amd64/amd64/trap.c\n", out)
        self.assertNotIn("cpu_machdep.c", out)
        self.assertEqual(self.get(self.NMI), nmi)
        text = self.get(trap)
        self.assertIn("\tnmi = frame->tf_trapno == T_NMI;\n"
                      "\tif (nmi && livepatch_md_nmi_enter())\n"
                      "\t\treturn;\n\ttrap1(frame);\n\tif (nmi)\n"
                      "\t\tlivepatch_md_nmi_exit();\n", text)
        self.assertIn("\n__nosanitizeaddress __nosanitizememory\nvoid\n"
                      "trap(struct trapframe *frame)\n", text)
        self.assertIn("\n#define\ttrap(frame)\ttrap1(frame)\n", text)
        self.assertNotIn("livepatch_md_bpt", text)
        self.assertIn("(SHN_LOOS + 1)", self.get("sys/sys/elf_common.h"))
        for rel in (self.FBT64, self.KINST64):
            self.assertIn("{\n\tvm_offset_t addr;\n\tregister_t intr;\n",
                          self.get(rel))
        # Again: nothing changes.
        files = (trap, self.LINK64, self.FBT64, self.KINST64, self.KLD,
                 "sys/sys/elf_common.h")
        first = [self.get(rel) for rel in files]
        rc, out = self.apply("-n")
        self.assertEqual(rc, 0, out)
        self.assertIn("NMI handler: done; ", out)
        self.assertNotIn("todo", out)
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        self.assertEqual([self.get(rel) for rel in files], first)
        # A file that is another: no guess is made.
        os.unlink(os.path.join(self.tmp, trap))
        self.put(trap, "\n".join(self.before(NMI14_DIFF)).replace(
            "\nvoid dblfault_handler(", "\nint dblfault_handler(") + "\n")
        rc, out = self.apply("-n")
        self.assertEqual(rc, 1, out)
        self.assertIn("patches/trap-nmi.c.diff does not apply", out)

    @unittest.skipUnless(shutil.which("patch"), "needs patch")
    def test_a_tree_that_is_different(self):
        # No kinst, no sdt tracepoints: an older tree.  They are left out.
        os.unlink(os.path.join(self.tmp, self.KINST))
        os.unlink(os.path.join(self.tmp, self.SDT))
        rc, out = self.apply("-n")
        self.assertEqual(rc, 0, out)
        self.assertIn("DTrace sdt: none, fbt: todo, kinst: none", out)
        # fbt without the file of its own that the notes need, or with
        # one that is different: nothing is changed at all.
        fbtc = self.get(self.FBTC)
        for text in (None, fbtc.replace("NULL,", "fbt_provide,")):
            if text is None:
                os.unlink(os.path.join(self.tmp, self.FBTC))
            else:
                self.put(self.FBTC, text)
            for args in (("-n",), ()):
                rc, out = self.apply(*args)
                self.assertEqual(rc, 1, out)
                self.assertIn("cddl/dev/fbt/fbt.c is not as expected", out)
        self.put(self.FBTC, fbtc)
        # fbt that writes in another way: the same.
        self.put(self.FBT, self.get(self.FBT).replace(
            "*fbt->fbtp_patchpoint = val;", "poke(fbt, val);"))
        for args in (("-n",), ()):
            rc, out = self.apply(*args)
            self.assertEqual(rc, 1, out)
            self.assertIn("cddl/dev/fbt/x86/fbt_isa.c is not as expected",
                          out)
        # kinst that gets its memory in another way: the same.
        self.put(self.FBT, self.get(self.FBT).replace(
            "poke(fbt, val);", "*fbt->fbtp_patchpoint = val;"))
        for text in (None, self.TRAMP_C.replace("kmem_unback", "kva_free")):
            if text is None:
                os.unlink(os.path.join(self.tmp, self.TRAMP))
            else:
                self.put(self.TRAMP, text)
            for args in (("-n",), ()):
                rc, out = self.apply(*args)
                self.assertEqual(rc, 1, out)
                self.assertIn("cddl/dev/kinst/trampoline.c is not as "
                              "expected", out)
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp, "sys/kern/kern_livepatch.c")))
        # No kinst at all: nothing to say.
        os.unlink(os.path.join(self.tmp, self.KINST64))
        rc, out = self.apply("-n")
        self.assertEqual(rc, 0, out)
        self.assertIn("kinst: none; kinst's copies: none; ", out)


if __name__ == "__main__":
    unittest.main()
