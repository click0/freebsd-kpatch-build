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
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from kpb import module, x86  # noqa: E402

KERNEL = os.path.join(ROOT, "kernel")
HEADER = os.path.join(KERNEL, "sys", "sys", "livepatch.h")
MI = os.path.join(KERNEL, "sys", "kern", "kern_livepatch.c")
MD = os.path.join(KERNEL, "sys", "amd64", "amd64", "livepatch_machdep.c")
DIFF = os.path.join(KERNEL, "patches", "link_elf_obj.c.diff")
APPLY = os.path.join(KERNEL, "apply.sh")
CC = os.environ.get("CC", "clang")

# Tool name (kpb/module.py) -> kernel struct.
STRUCTS = {"info": "livepatch_md", "set": "livepatch_md_set",
           "func": "livepatch_md_func", "reloc": "livepatch_md_reloc",
           "obj": "livepatch_md_obj", "replace": "livepatch_md_replace",
           "objhook": "livepatch_md_objhook"}


def read(path):
    with open(path) as f:
        return f.read()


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
        lines.append("_Static_assert(LIVEPATCH_SET_REPLACE == %d, \"r\");"
                     % module.SET_REPLACE)
        lines.append("_Static_assert(LIVEPATCH_SET_PERTHREAD == %d, \"t\");"
                     % module.SET_PERTHREAD)
        lines.append('_Static_assert(sizeof(LIVEPATCH_STUBS_SYMBOL) == '
                     'sizeof("%s"), "stubs");' % module.STUBS_SYMBOL)
        lines.append("_Static_assert(LIVEPATCH_STUB_SIZE == %d, \"s\");"
                     % module.STUB_SIZE)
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
        self.assertRegex(read(MI), r"#define\tLIVEPATCH_MAX_REPLACES\t+%d\s"
                         % module.MAX_REPLACES)

    def test_hooks_declared_and_defined(self):
        diff = read(DIFF)
        header = read(HEADER)
        mi = read(MI)
        called = set(re.findall(r"^\+.*\b(livepatch_link_\w+)\(", diff,
                                re.M))
        self.assertEqual(called, {"livepatch_link_prepare",
                                  "livepatch_link_lookup",
                                  "livepatch_link_finish",
                                  "livepatch_link_unload"})
        for name in called:
            self.assertRegex(header, r"\b%s\(" % name)
            self.assertRegex(mi, r"(?m)^%s\(" % name)
        md = read(MD)
        for name in re.findall(r"\b(livepatch_md_\w+)\(", header):
            self.assertRegex(md, r"(?m)^%s\(" % name)
        # What a patch can call: declared, defined, and not static.
        shadow = set(re.findall(r"(?m)^void\t\*?(livepatch_shadow_\w+)\(",
                                header))
        self.assertEqual(shadow, {
            "livepatch_shadow_get", "livepatch_shadow_alloc",
            "livepatch_shadow_get_or_alloc", "livepatch_shadow_free",
            "livepatch_shadow_free_all"})
        for name in shadow:
            self.assertRegex(mi, r"(?m)^(void|void \*)\n%s\(" % name)
        self.assertRegex(header, r"#define\tLIVEPATCH_SET_REPLACE\t0x%x\b" %
                         module.SET_REPLACE)
        self.assertIn("SHN_FREEBSD_KPATCH", diff)
        # SHN_LOOS + 1, as apply.sh defines it when the tree lacks it.
        self.assertEqual(module.SHN_FREEBSD_KPATCH, 0xff20 + 1)
        self.assertIn("SHN_FREEBSD_KPATCH\t(SHN_LOOS + 1)", read(APPLY))

    # -- the machine-dependent part of a switch thread by thread -------------

    TD_FLAGS = 0x10c            # offsetof(struct thread, td_flags), here
    TDF = 0x00400000            # TDF_LIVEPATCH, here

    def md_harness(self, tmp):
        """Compile livepatch_md_entry() and livepatch_md_stub() as they
        are in the kernel file into a program that answers on stdin:
        'E HEX' with the length and whether one instruction makes it,
        'S AT ON OFF HEX RESUME' with the error and the code."""
        md = read(MD)
        defines = re.findall(r"(?m)^#define\tLIVEPATCH_\w+\t.*$", md)
        header = read(HEADER)
        defines += re.findall(
            r"(?m)^#define\tLIVEPATCH_(?:TEXT_MAX|STUB_SIZE)\t.*$", header)
        self.assertEqual(len(defines), 11, defines)
        body = md[md.index("static size_t\nlivepatch_md_movable("):]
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
static void le32enc(void *p, uint32_t v) { memcpy(p, &v, 4); }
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
	uint8_t in[64], code[LIVEPATCH_STUB_SIZE];
	unsigned long at, on, off, resume;
	size_t i, n;
	int error;

	while (fgets(line, sizeof(line), stdin) != NULL) {
		if (sscanf(line, "E %%255s", hex) == 1) {
			n = unhex(hex, in, sizeof(in));
			printf("%%zu %%d\\n", livepatch_md_entry(in, n),
			    (int)livepatch_md_entry_single(in, n));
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
""" % (self.TD_FLAGS, self.TDF, "\n".join(defines), body))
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
    def test_entry_rule_is_the_tool_s(self):
        # What the kernel takes as the start of a function that a stub
        # can run, and what the tool promises it will take.
        known = [("554889e5415790", 6), ("554889e553c3", 5),
                 ("554889e55dc3", 5), ("554889e5c3", 0),
                 ("f30f1efa554889e5", 5), ("4883ec184889f8c3", 7),
                 ("4881ec00010000c3", 7), ("e800000000c3", 0),
                 ("488b0500000000c3", 0), ("48b80000000000000000", 0),
                 ("b801000000c3", 5), ("b801000000", 0),
                 ("41b80100000090", 6), ("5531c031c0c3", 5),
                 ("554889e5", 0), ("55488b4508c3", 0), ("", 0),
                 ("554889e54157", 0), ("4055405540554055405590", 6),
                 ("4855", 0), ("ebfe9090909090", 0), ("cc4889e5415741", 0),
                 # nop: what -fpatchable-function-entry=5 puts first, and
                 # the other forms of it
                 ("0f1f440008554889e5", 5), ("0f1f440000c3", 5),
                 ("0f1f440000", 0), ("9090909090c3", 5), ("90909090c3", 0),
                 ("66900f1f00c3", 5), ("0f1f4000905d", 5),
                 ("660f1f440000c3", 6), ("0f1f8000000000c3", 7),
                 ("0f1f840000000000c3", 8), ("660f1f840000000000c3", 9),
                 ("66660f1f840000000000c3", 10), ("0f1f0500000000c3", 7),
                 ("0f1f042500000000c3", 8), ("0f1fc09090c3", 5),
                 ("0f1f4800909090", 0), ("6666669090909090c3", 0),
                 ("419090909090c3", 0), ("6689c8909090c3", 0),
                 ("0f1f44", 0), ("0f1f84000000", 0)]
        single = {"41b80100000090", "b801000000c3", "4881ec00010000c3",
                  "b801000000", "0f1f440000",
                  "0f1f440008554889e5", "0f1f440000c3", "660f1f440000c3",
                  "0f1f8000000000c3", "0f1f840000000000c3",
                  "660f1f840000000000c3", "66660f1f840000000000c3",
                  "0f1f0500000000c3", "0f1f042500000000c3"}
        rng = random.Random(1)
        pool = bytes.fromhex("55 48 89 e5 41 57 56 53 83 81 ec 31 c0 85 5d "
                             "c3 f3 0f 1e fa b8 e8 e9 8b 05 4c 4d 49 00 10 "
                             "0f 1f 44 66 90 0f 1f 84 80 40")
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
            "488b0500000000", "48890424", "48b80000000000000000", "cc",
            "65488b042500000000", "6690", "0f1f440008", "0f1f440000",
            "0f1f4000", "660f1f440000", "0f1f8000000000")]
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
            "S %x 0 %x 5548 %x" % (at, new, fn + 2)]
        tmp = tempfile.mkdtemp(prefix="kpb-ks.")
        try:
            got = [g.split() for g in self.md_harness(tmp)(asks)]
        finally:
            shutil.rmtree(tmp)
        import errno
        self.assertEqual([int(g[0]) for g in got],
                         [0, 0, 0, errno.ERANGE, errno.ERANGE, errno.EINVAL,
                          errno.EINVAL])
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
        for path in (HEADER, MI, MD, DIFF, APPLY,
                     os.path.join(rk, "LIVEPATCH-MINI"),
                     os.path.join(rk, "LIVEPATCH-DEBUG"),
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
        for path in (HEADER, MI, MD, APPLY):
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


if __name__ == "__main__":
    unittest.main()
