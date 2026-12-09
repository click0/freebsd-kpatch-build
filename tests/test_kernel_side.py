"""test_kernel_side.py — consistency of kernel/ with the tool (kpatch-build)

kernel/ is built only inside a FreeBSD source tree (tools/vmtest/run-cycle.sh
--overlay does that and tests it in a VM).  These checks run anywhere:

  1. the record structs of kernel/sys/sys/livepatch.h have the layout
     kpb/module.py writes (compiled with clang, _Static_assert);
  2. every hook the module linker diff calls is declared in the header and
     defined in kern_livepatch.c, and every file has the repository header
     and the FreeBSD BSD-2-Clause template (kernel/LICENSE);
  3. kernel/apply.sh refuses a directory that is not a source tree.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from kpb import module  # noqa: E402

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

    def test_file_headers(self):
        rk = os.path.join(ROOT, "tests", "realkernel")
        for path in (HEADER, MI, MD, DIFF, APPLY,
                     os.path.join(rk, "LIVEPATCH-MINI"),
                     os.path.join(rk, "LIVEPATCH-DEBUG"),
                     os.path.join(rk, "LIVEPATCH-GENERIC"),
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
