"""fuzzlib.py — what the fuzz tests share (kpatch-build)

The seed and the number of inputs (KPB_FUZZ_SEED, KPB_FUZZ_N), mutation
of binary inputs, and FuzzCase, which runs a function over generated
inputs and keeps the one that fails.  Importing it puts the repository,
tests/ and tools/vmtest on the module path.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.1.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
import random
import signal
import sys
import tempfile
import traceback
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TESTS = os.path.dirname(HERE)
ROOT = os.path.dirname(TESTS)
for _p in (os.path.join(ROOT, "tools", "vmtest"), TESTS, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from kpb import elf  # noqa: E402

SEED = int(os.environ.get("KPB_FUZZ_SEED", "1"))
N = int(os.environ.get("KPB_FUZZ_N", "300"))
TIMEOUT = 30            # seconds for one input

BOUNDARY = (0, 1, 0x7F, 0x80, 0xFF, 0xFF00, 0xFFF1, 0xFFFF, 0x7FFFFFFF,
            0x80000000, 0xFFFFFFFF, 0x7FFFFFFFFFFFFFFF, 0xFFFFFFFFFFFFFFFF)


def structure(path):
    """[(offset, size, entry size)] of the tables of an ELF file: section
    headers, symbols, relocations.  Mutations aimed there reach more code
    than uniform ones."""
    e = elf.ElfFile(path)
    shoff = int.from_bytes(e._raw[0x28:0x30], "little")
    spans = [(0, 64, 1), (shoff, 64 * len(e.sections), 64)]
    for s in e.sections:
        if s.type in (elf.SHT_SYMTAB, elf.SHT_RELA) and s.size:
            spans.append((s.offset, s.size, s.entsize or 8))
        elif s.name.startswith(".kpatch") or s.name == ".data":
            if s.size and s.type != elf.SHT_NOBITS:
                spans.append((s.offset, s.size, 8))
    e.close()
    return spans


def mutate(data, spans, rng):
    b = bytearray(data)
    for _ in range(rng.choice((1, 1, 1, 2, 3, 6))):
        if not b:
            b = bytearray(b"\x7f")
        how = rng.randrange(8)
        if how < 3 and spans:           # a field of a table entry
            off, size, ent = rng.choice(spans)
            width = rng.choice((1, 2, 4, 8))
            pos = off + rng.randrange(max(1, size // width)) * width
            if pos + width > len(b):
                continue
            if how == 0:
                v = rng.choice(BOUNDARY)
            elif how == 1:
                v = int.from_bytes(b[pos:pos + width], "little") + \
                    rng.choice((-1, 1, -ent, ent, 0x100))
            else:
                v = rng.getrandbits(8 * width)
            b[pos:pos + width] = (v & ((1 << 8 * width) - 1)).to_bytes(
                width, "little")
        elif how == 3:                  # one bit
            b[rng.randrange(len(b))] ^= 1 << rng.randrange(8)
        elif how == 4:                  # one byte
            b[rng.randrange(len(b))] = rng.choice((0, 0xFF, rng.randrange(256)))
        elif how == 5:                  # truncate
            b = b[:rng.randrange(1, len(b) + 1)]
        elif how == 6:                  # a run of random bytes
            pos = rng.randrange(len(b))
            n = rng.randrange(1, 33)
            b[pos:pos + n] = bytes(rng.randrange(256) for _ in range(n))
        else:                           # swap two table entries
            if not spans:
                continue
            off, size, ent = rng.choice(spans)
            if size < 2 * ent:
                continue
            i, j = (off + rng.randrange(size // ent) * ent for _ in "ab")
            if max(i, j) + ent <= len(b):
                b[i:i + ent], b[j:j + ent] = b[j:j + ent], b[i:i + ent]
    return bytes(b)


class _Alarm(Exception):
    pass


def _on_alarm(signum, frame):
    raise _Alarm()


class FuzzCase(unittest.TestCase):
    """Runs a function over generated inputs and reports the first that
    escapes with something else than the allowed exceptions."""

    def campaign(self, name, generate, run, allowed, n=None):
        rng = random.Random("%d/%s" % (SEED, name))
        n = N if n is None else n
        have_alarm = hasattr(signal, "SIGALRM")
        if have_alarm:
            old = signal.signal(signal.SIGALRM, _on_alarm)
        passed = 0
        try:
            for i in range(n):
                item = generate(rng)
                if have_alarm:
                    signal.alarm(TIMEOUT)
                try:
                    run(item)
                    passed += 1
                except allowed:
                    pass
                except _Alarm:
                    self.fail("%s: input %d (seed %d) took more than %d s%s"
                              % (name, i, SEED, TIMEOUT,
                                 self.keep(name, i, item)))
                except Exception:               # noqa: B902
                    self.fail("%s: input %d (seed %d)%s\n%s" % (
                        name, i, SEED, self.keep(name, i, item),
                        traceback.format_exc()))
                finally:
                    if have_alarm:
                        signal.alarm(0)
        finally:
            if have_alarm:
                signal.signal(signal.SIGALRM, old)
        return passed

    def keep(self, name, i, item):
        if not isinstance(item, (bytes, bytearray, str)):
            return ""
        d = tempfile.mkdtemp(prefix="kpb-fuzz-fail.")
        path = os.path.join(d, "%s-%d.bin" % (name.replace(" ", "_"), i))
        with open(path, "wb") as fh:
            fh.write(item.encode() if isinstance(item, str) else item)
        return ", kept as %s" % path
