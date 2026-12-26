"""test_fuzz_x86.py — the x86-64 length decoder on random input (kpatch-build)

On random bytes the decoder returns contiguous instructions of 1..15
bytes or raises DecodeError; on random encodings its lengths agree with
llvm-objdump.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.3.0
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
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
from kpb import elf, x86  # noqa: E402


class X86FuzzTest(fuzzlib.FuzzCase):

    def test_random_bytes(self):
        common = bytes((0x48, 0x89, 0x8B, 0xE8, 0xE9, 0x0F, 0x66, 0xC7,
                        0x55, 0xC3, 0x41, 0xB8, 0x83, 0xFF, 0xEB, 0x00))

        def generate(rng):
            n = rng.randrange(1, 80)
            if rng.random() < 0.5:
                return bytes(rng.randrange(256) for _ in range(n))
            return bytes(rng.choice(common) if rng.random() < 0.6 else
                         rng.randrange(256) for _ in range(n))

        def run(code):
            # Decoding from any offset: instruction by instruction first.
            pos = 0
            while pos < len(code):
                try:
                    n = x86.insn_length(code, pos)
                except x86.DecodeError:
                    pos += 1
                    continue
                self.assertTrue(1 <= n <= 15, (pos, n))
                self.assertLessEqual(pos + n, len(code))
                ins = x86.Insn(pos, n)
                for helper in (x86.load_imm32, x86.mov_reg, x86.branch):
                    r = helper(code, ins)
                    self.assertTrue(r is None or len(r) == 2)
                imm = x86.load_imm32(code, ins)
                if imm is not None:
                    self.assertTrue(pos < imm[0] <= pos + n - 4, (pos, imm))
                pos += n
            # What kernel/ may run in a stub: whole instructions, never
            # more than the code has, and the same from any offset.
            for start in range(min(len(code), 6)):
                n = x86.entry_len(code, start)
                self.assertTrue(n == 0 or x86.JMP_LEN <= n <= x86.ENTRY_MAX,
                                (start, n))
                self.assertLess(start + n, len(code) + (n == 0))
                self.assertEqual(n, x86.entry_len(code[start:]))
                # One instruction that makes room for the jump: then
                # it is all of the entry, and what the decoder sees.
                one = x86.entry_single(code, start)
                self.assertEqual(one, x86.entry_single(code[start:]))
                if one:
                    m = x86.movable(code, start,
                                    min(len(code), start + x86.ENTRY_MAX))
                    # (the longest: %gs, REX, c7, ModRM, SIB, two
                    # fields of four bytes)
                    self.assertTrue(x86.JMP_LEN <= m <= 13, (start, m))
                    self.assertIn(n, (0, m))
                    self.assertEqual(x86.insn_length(code, start), m)
            why = x86.per_thread_problem(code)
            self.assertTrue(why is None or isinstance(why, str))
            if why is None:
                self.assertGreaterEqual(x86.entry_len(code), x86.JMP_LEN)
            # What is told to have no way out has a jump back, and none
            # that a relocation could lead elsewhere.
            if x86.endless(code):
                self.assertFalse(x86.endless(code, range(len(code))))
                self.assertFalse(x86.endless(code + b"\xc3"))
            insns = x86.decode(code)        # the whole run, or DecodeError
            self.assertEqual(insns[0].start, 0)
            self.assertEqual(insns[-1].end, len(code))
            for a, b in zip(insns, insns[1:]):
                self.assertEqual(a.end, b.start)
            for ins in insns:
                t = x86.jump_target(code, ins)
                self.assertTrue(t is None or
                                -(1 << 31) - 16 <= t <= len(code) + (1 << 31))
            for off in range(len(code)):
                ins = x86.containing(insns, off)
                self.assertTrue(ins.start <= off < ins.end)
            self.assertIsNone(x86.containing(insns, len(code)))
        self.campaign("x86", generate, run, (x86.DecodeError,), n=fuzzlib.N * 10)


    @unittest.skipUnless(shutil.which("llvm-objdump"), "needs llvm-objdump")
    def test_lengths_agree_with_objdump(self):
        """Where both decode an instruction, the lengths are equal.

        Random prefixes, opcodes and operands, each at the start of a
        32-byte slot padded with nops (a symbol makes llvm-objdump start
        there).  Left out: encodings no compiler emits and on which the
        two disagree by design or llvm-objdump departs from the SDM: a
        REX byte that is not the last prefix, 0x66 with a rel32 branch
        (16-bit on AMD, ignored on Intel), SSE4a extrq/insertq, APX.
        """
        slot, count = 32, max(200, fuzzlib.N * 40)
        rng = random.Random("%d/x86-objdump" % fuzzlib.SEED)
        legacy = (0x66, 0xF2, 0xF3, 0x67, 0x2E, 0x65, 0x66, 0xF3)
        cands = []
        data = bytearray()
        for _ in range(count):
            b = bytearray()
            if rng.random() < 0.25:
                b += bytes(rng.choice(legacy)
                           for _ in range(rng.randrange(1, 3)))
            if rng.random() < 0.4:
                b.append(rng.randrange(0x40, 0x50))
            r = rng.random()
            if r < 0.35:
                b.append(0x0F)
                if rng.random() < 0.2:
                    b.append(rng.choice((0x38, 0x3A)))
            elif r < 0.45:
                b.append(rng.choice((0xC4, 0xC5, 0x62)))
            b += bytes(rng.randrange(256)
                       for _ in range(rng.randrange(1, 16)))
            c = bytes(b[:15])
            cands.append(c)
            data += c + b"\x90" * (slot - len(c))
        tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, tmp, True)
        obj = os.path.join(tmp, "x.o")
        w = elf.ElfWriter()
        sec = w.add_section(".text", elf.SHT_PROGBITS,
                            elf.SHF_ALLOC | elf.SHF_EXECINSTR, bytes(data),
                            16)
        for i in range(count):
            w.add_symbol("f%d" % i, i * slot, slot, elf.STB_GLOBAL,
                         elf.STT_FUNC, section=sec)
        w.write(obj)
        out = subprocess.run(["llvm-objdump", "-d", "--no-show-raw-insn",
                              obj], stdout=subprocess.PIPE,
                             universal_newlines=True).stdout
        prefixes = {"lock", "xacquire", "xrelease", "rep", "repne", "repe",
                    "data16", "data32", "addr32", "cs", "ds", "es", "ss",
                    "fs", "gs", "notrack"}

        def only_prefixes(text):
            return all(x in prefixes or x.startswith("rex")
                       for x in text.split())
        lines = []              # (address, text): prefix lines joined
        pending = False
        for line in out.splitlines():
            m = re.match(r"^\s*([0-9a-f]+):\s+(.*)$", line)
            if not m:
                continue
            addr, text = int(m.group(1), 16), m.group(2).strip()
            if pending:
                lines[-1] = (lines[-1][0], lines[-1][1] + " " + text)
            else:
                lines.append((addr, text))
            pending = only_prefixes(text)
        self.assertGreater(len(lines), count)
        ends = [a for a, _t in lines[1:]] + [count * slot]
        ref = {}
        for (addr, text), end in zip(lines, ends):
            if addr % slot == 0:
                ref[addr // slot] = (end - addr, text)
        apx = re.compile(r"%[re]?(1[6-9]|2[0-9]|3[01])[dwb]?\b|\{nf\}|"
                         r"\{evex\}")
        code = bytes(data)
        agree = 0
        for i, c in enumerate(cands):
            want, text = ref[i]
            if "<unknown>" in text or "(bad)" in text or \
                    "xacquire" in text or "xrelease" in text or \
                    apx.search(text):
                continue
            j = 0
            while j < len(c) and (c[j] in x86.PREFIXES or
                                  0x40 <= c[j] <= 0x4F):
                j += 1
            run, op = c[:j], c[j:j + 2]
            if any(0x40 <= x <= 0x4F for x in run[:-1]):
                continue        # a REX that is not the last prefix
            if 0x66 in run and (op[:1] in (b"\xe8", b"\xe9") or (
                    op[:1] == b"\x0f" and len(op) > 1 and
                    0x80 <= op[1] <= 0x8F)):
                continue
            if op == b"\x0f\x78" and (0x66 in run or 0xF2 in run):
                continue
            try:
                got = x86.insn_length(code, i * slot, (i + 1) * slot)
            except x86.DecodeError:
                continue        # not supported: reported, never guessed
            self.assertEqual(got, want, "%s: llvm-objdump reads '%s'" % (
                c[:max(got, want)].hex(), text))
            agree += 1
        self.assertGreater(agree, count // 2)

    def test_rex_must_be_the_last_prefix(self):
        # 66 b8 imm16; a REX.W before the 0x66 is ignored by the CPU.
        self.assertEqual(x86.insn_length(b"\x48\x66\xb8\x01\x02\x90", 0), 5)
        self.assertEqual(x86.insn_length(b"\x66\x48\xb8" + b"\x01" * 8, 0),
                         11)                # movabs: REX.W wins over 0x66
        self.assertEqual(x86.insn_length(b"\x45\x48\xbc" + b"\x01" * 8, 0),
                         11)                # the last REX counts


if __name__ == "__main__":
    unittest.main()
