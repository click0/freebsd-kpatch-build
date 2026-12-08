#!/usr/bin/env python3
"""relaxko.py — copy a kernel module without its GOT references (kpatch-build)

    relaxko.py IN.ko OUT.ko

For the modules tools/vmtest/run-cycle.sh puts on the transfer disk.  The
clang 18 of the cloud host reads __stack_chk_guard through the GOT
(R_X86_64_REX_GOTPCRELX); the kernel's module loader has no GOT and
refuses the file ("unexpected relocation type 42").  The copy has those
instructions rewritten into direct references, the way a static linker
rewrites them in the kernel itself and extract.py in a patch module
(extract.relax_gotpcrel).  Symbols and sizes stay as they are, so a patch
built for IN.ko is one for OUT.ko.  A module without such references is
copied unchanged.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.2.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from kpb import elf, extract  # noqa: E402

RELA = struct.Struct("<QQq")        # r_offset, r_info, r_addend


def relax(src):
    """(bytes of the copy, number of references rewritten)."""
    ef = elf.ElfFile(src)
    with open(src, "rb") as fh:
        buf = bytearray(fh.read())
    count = 0
    for sec in ef.sections:
        if sec.type != elf.SHT_RELA:
            continue
        target = ef.sec(sec.info)
        code = None
        for i in range(sec.size // RELA.size):
            at = sec.offset + i * RELA.size
            offset, info, addend = RELA.unpack_from(buf, at)
            rtype = info & 0xFFFFFFFF
            if rtype not in elf.RELAXABLE_GOT_RELOCS:
                continue
            if code is None:
                code = bytearray(buf[target.offset:target.offset +
                                     target.size])
            rtype, offset = extract.relax_gotpcrel(code, offset, rtype)
            RELA.pack_into(buf, at, offset, (info & ~0xFFFFFFFF) | rtype,
                           addend)
            count += 1
        if code is not None:
            buf[target.offset:target.offset + target.size] = code
    return bytes(buf), count


def main(argv):
    if len(argv) != 2:
        sys.stderr.write("usage: relaxko.py IN.ko OUT.ko\n")
        return 2
    try:
        data, count = relax(argv[0])
        with open(argv[1], "wb") as fh:
            fh.write(data)
    except (OSError, elf.ElfError, extract.ExtractError) as e:
        sys.stderr.write("relaxko.py: %s: %s\n" % (argv[0], e))
        return 1
    if count:
        sys.stderr.write("relaxko.py: %s: %d GOT reference(s) rewritten\n"
                         % (os.path.basename(argv[0]), count))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
