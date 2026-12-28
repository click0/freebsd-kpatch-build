#!/usr/bin/env python3
"""relaxko.py — copy a kernel module without its GOT references (kpatch-build)

    relaxko.py IN.ko OUT.ko
    relaxko.py --in-place FILE.ko...

For the modules tools/vmtest/run-cycle.sh builds.  The
clang 18 of the cloud host reads __stack_chk_guard through the GOT
(R_X86_64_REX_GOTPCRELX); the kernel's module loader has no GOT and
refuses the file ("unexpected relocation type 42").  The copy has those
instructions rewritten into direct references, the way a static linker
rewrites them in the kernel itself and extract.py in a patch module
(extract.relax_gotpcrel, extract.relax_file).  Symbols and sizes stay as
they are, but a patch names the build of its module by the code, too
(ModuleImage.func_id()): one built for IN.ko is not for OUT.ko.
--in-place rewrites the files where they are, before a patch is built,
and keeps their times, for make.  A module without such references is
left, or copied, unchanged.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from kpb import elf, extract  # noqa: E402

def relax(src):
    """(bytes of the copy, number of references rewritten)."""
    return extract.relax_file(src)


def one(src, dst):
    """0, or 1 with a message; dst is src for a file rewritten in place."""
    try:
        data, count = relax(src)
        if dst != src:
            with open(dst, "wb") as fh:
                fh.write(data)
        elif count:
            st = os.stat(src)
            new = src + ".relaxed"
            with open(new, "wb") as fh:
                fh.write(data)
            os.chmod(new, st.st_mode & 0o7777)
            os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(new, src)
    except (OSError, elf.ElfError, extract.ExtractError) as e:
        sys.stderr.write("relaxko.py: %s: %s\n" % (src, e))
        return 1
    if count:
        sys.stderr.write("relaxko.py: %s: %d GOT reference(s) rewritten\n"
                         % (os.path.basename(src), count))
    return 0


def main(argv):
    if len(argv) > 1 and argv[0] == "--in-place":
        return max([one(ko, ko) for ko in argv[1:]])
    if len(argv) != 2 or argv[0].startswith("-"):
        sys.stderr.write("usage: relaxko.py IN.ko OUT.ko\n"
                         "       relaxko.py --in-place FILE.ko...\n")
        return 2
    return one(argv[0], argv[1])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
