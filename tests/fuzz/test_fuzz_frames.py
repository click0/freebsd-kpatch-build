"""test_fuzz_frames.py — which functions make their frame before they call (kpatch-build)

livepatch_framed() of kernel/sys/kern/kern_livepatch.c, with
livepatch_md_step() of both architectures, follows the ways from the
start of a function to see whether one of them calls before the frame
is made (docs/DESIGN.md 4.12).  Here it runs on the host
(frames-harness.c) on programs of a few instructions whose kinds are
known, so that the right answer comes from the program and not from its
bytes; on random bytes, for the reads (AddressSanitizer) and the end of
the walk; on both sides of its two limits; and on functions a compiler
makes.  Then mistakes are put into the kernel's code one by one, and the
programs have to find each.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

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
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402

sys.path.insert(0, fuzzlib.ROOT)

from kpb import elf  # noqa: E402

SYS = os.path.join(fuzzlib.ROOT, "kernel", "sys")
MI = os.path.join(SYS, "kern", "kern_livepatch.c")
MD = os.path.join(SYS, "amd64", "amd64", "livepatch_machdep.c")
MD64 = os.path.join(SYS, "arm64", "arm64", "livepatch_machdep.c")
HEADER = os.path.join(SYS, "sys", "livepatch.h")
HARNESS = os.path.join(HERE, "frames-harness.c")
PROGRAMS = 20           # programs an input of the campaign

FUNCTIONS = {
    MD: ("livepatch_md_pad", "livepatch_md_modrm", "livepatch_md_movable",
         "livepatch_md_stack_reg", "livepatch_md_step"),
    MD64: ("livepatch_md_b_target", "livepatch_md_cond_target",
           "livepatch_md_record", "livepatch_md_step"),
}

# Mistakes the programs must find: the code as it is, and with the mistake.
KNOWN = (
    ("a call taken for any other instruction", MD,
     "if (*len == 0 || p[0] == LIVEPATCH_CALL)", "if (*len == 0)"),
    ("a push before the frame", MD,
     "livepatch_md_stack_reg(p) ? LIVEPATCH_STEP_DOUBT", "false ? "
     "LIVEPATCH_STEP_DOUBT"),
    ("a jump always taken for one on a condition", MD,
     "LIVEPATCH_STEP_JUMP : LIVEPATCH_STEP_COND",
     "LIVEPATCH_STEP_COND : LIVEPATCH_STEP_COND"),
    ("one way of a jump on a condition", MI,
     "while (step == LIVEPATCH_STEP_ON ||\n\t\t    step == "
     "LIVEPATCH_STEP_COND);", "while (step == LIVEPATCH_STEP_ON);"),
    ("the other way of it", MI, "nplaces = MAX(nplaces, i + 1);", ";"),
    ("no frame at all", MI, "return (framed);", "return (true || framed);"),
)
KNOWN64 = (
    ("a call taken for any other instruction", MD64,
     "if ((i & A64_B_MASK) == A64_BL ||", "if ("),
    ("a jump through a pointer", MD64,
     "(i & 0xfe000000U) == 0xd6000000U ||", "false ||"),
    ("a frame made with another x30", MD64,
     "(i & 31) == 29 || (i & 31) == 30 ||", "(i & 31) == 29 ||"),
    ("a record that x29 is not made to name", MD64,
     "return (((i >> 10) & 0xfff) == off);",
     "return (((i >> 10) & 0xfff) == off || true);"),
)


def text(path):
    with open(path) as f:
        return f.read()


def body(md, mutate=None):
    """frames-body.c for one architecture."""
    sources = {p: text(p) for p in (md, MI)}
    if mutate is not None:
        _, path, old, new = mutate
        if sources[path].count(old) != 1:
            raise AssertionError("not once in %s: %r" % (path, old))
        sources[path] = sources[path].replace(old, new)
    code, mi, header = sources[md], sources[MI], text(HEADER)
    i = header.index("enum livepatch_step {\n")
    parts = re.findall(r"(?m)^#define\t(?:LIVEPATCH|A64)_(?:[^\\\n]|\\\n)*$",
                       code)
    parts.append(header[i:header.index("\n};\n", i) + 4])
    for name in FUNCTIONS[md]:
        m = re.search(r"(?m)^[a-z][a-z_0-9 *]*\n%s\(" % name, code)
        parts.append(code[m.start():code.index("\n}\n", m.start()) + 3])
    i = mi.index("#define\tLIVEPATCH_FRAME_STEPS")
    parts.append(mi[i:mi.index("\n}\n", i) + 3])
    return "\n".join(parts)


# -- programs whose way is known ------------------------------------------

def hexes(line):
    return [bytes.fromhex(h) for h in line.split()]


def words(*values):
    return [struct.pack("<I", v) for v in values]


class Amd64:
    MD = MD
    KNOWN = KNOWN
    FRAME = hexes("554889e5 554889e54157 554889e5e800000000")
    # xor, mov, cmp, test, lea, add to memory, shr, movzx, nop, endbr64,
    # mov %gs:0, mov (%rip), mov 8(%rsp), sub $n of %r12, cmov, pushes none
    ON = hexes("31c0 4889f8 4883ff10 85ff 488d4708 48ff4710 48c1e803 0fb607"
               " 90 0f1f4000 f30f1efa 65488b042500000000 488b0500100000"
               " 488b442408 4983ec08 480f44c7 f04883471001 66837f0800"
               " c7470801000000 41bc01000000")
    END = hexes("c3 0f0b")
    # call, call and jmp through a pointer, push, pop, sub of %rsp, mov to
    # %rbp and from %rsp, a breakpoint, cli, hlt, leave, iret, in
    DOUBT = hexes("e810000000 ffd0 ffe0 41ffe3 ff15e0ffffff 53 4157 6a01"
                  " 5b 5d 4883ec18 4889fd 4889e0 cc fa f4 c9 48cf ec"
                  " ff7710 488d6424f8 0f05")

    @staticmethod
    def jump(rng, always, dist):
        """The bytes of a jump by dist from its end, None when it does not
        reach; a jump's size is fixed before the places are known."""
        size, dist = dist
        if size == 1:
            return bytes([0xeb if always else 0x70 | rng & 15]) + \
                struct.pack("<b", dist) if -128 <= dist < 128 else None
        return (b"\xe9" if always else bytes([0x0f, 0x80 | rng & 15])) + \
            struct.pack("<i", dist)

    @staticmethod
    def jump_size(always, size):
        return 2 if size == 1 else 5 if always else 6


class Arm64:
    MD = MD64
    KNOWN = KNOWN64
    # stp x29, x30, [sp, #-16]!; mov x29, sp, and with two saves and room
    FRAME = [struct.pack("<2I", 0xa9bf7bfd, 0x910003fd),
             struct.pack("<4I", 0xa9bd7bfd, 0xa90157f6, 0xf90013f4,
                         0x910003fd),
             struct.pack("<2I", 0xa9027bfd, 0x910083fd)]
    # mov, cmp, ldr, add, nop, bti c, paciasp, sub sp, str, ldp, adrp,
    # csel, dmb, mrs, stp of others, mov x0, x30
    ON = words(0xaa0003e8, 0xf100401f, 0xf9400008, 0x91000508, 0xd503201f,
               0xd503245f, 0xd503233f, 0xd10043ff, 0xf9000808, 0xa9402408,
               0x90000008, 0x9a8903e8, 0xd5033bbf, 0xd538d088, 0xa9012408,
               0xaa1e03e0)
    END = words(0xd65f03c0, 0xd4200020)
    # bl, blr, br, ret x3, brk, svc, eret, udf, mov x30, mov x29, ldp to
    # x30, ldr to x30, a record x29 is not made to name
    DOUBT = words(0x94000010, 0xd63f0100, 0xd61f0120, 0xd65f0060, 0xd42081a0,
                  0xd4000001, 0xd69f03e0, 0x00000000, 0xaa0303fe, 0xd280001d,
                  0xa9407803, 0xf940041e) + \
        [struct.pack("<2I", 0xa9027bfd, 0x910043fd),
         struct.pack("<2I", 0xa9bf7bfd, 0xaa0003e8)]

    @staticmethod
    def jump(rng, always, dist):
        size, dist = dist
        words_ = (dist + 4) // 4
        if always:
            return struct.pack("<I", 0x14000000 | words_ & 0x3ffffff)
        kind = rng % 3
        if kind == 0:
            insn = 0x54000000 | (words_ & 0x7ffff) << 5 | rng >> 2 & 15
        elif kind == 1:
            insn = 0x34000000 | (rng >> 2 & 1) << 31 | (rng >> 3 & 1) << 24 \
                | (words_ & 0x7ffff) << 5 | rng >> 4 & 31
        else:
            insn = 0x36000000 | (rng >> 3 & 1) << 24 \
                | (words_ & 0x3fff) << 5 | rng >> 4 & 31
        return struct.pack("<I", insn)

    @staticmethod
    def jump_size(always, size):
        return 4


def program(rng, arch):
    """A function of a few instructions: (its bytes, the answer)."""
    count = rng.randrange(2, 17)
    items = []
    for _ in range(count):
        kind = rng.choices(("on", "cond", "jump", "end", "frame", "doubt"),
                           (40, 25, 8, 9, 14, 4))[0]
        items.append([kind, None])
        if kind in ("cond", "jump"):
            # Now and then out of the function, behind or before it.
            to = rng.randrange(count) if rng.random() < 0.97 else \
                rng.choice((-1, count))
            items[-1][1] = (to, rng.choice((1, 4)), rng.getrandbits(16))
        else:
            items[-1][1] = rng.choice({
                "on": arch.ON, "end": arch.END, "frame": arch.FRAME,
                "doubt": arch.DOUBT}[kind])
    at = [0]
    for kind, what in items:
        at.append(at[-1] + (arch.jump_size(kind == "jump", what[1])
                            if kind in ("cond", "jump") else len(what)))
    code = b""
    for k, (kind, what) in enumerate(items):
        if kind in ("cond", "jump"):
            to, size, bits = what
            place = -8 if to < 0 else at[to]
            what = arch.jump(bits, kind == "jump", (size, place - at[k + 1]))
            if what is None:
                return program(rng, arch)
        code += what
    # The ways from the first one.
    seen, todo, framed = set(), [0], False
    while todo:
        k = todo.pop()
        if not 0 <= k < count or items[k][0] == "doubt":
            return code, False
        if k in seen:
            continue
        seen.add(k)
        kind, what = items[k]
        framed |= kind == "frame"
        if kind in ("cond", "jump"):
            todo.append(what[0])
        if kind in ("on", "cond"):
            todo.append(k + 1)
    return code, framed


@unittest.skipUnless(fuzzlib.c_compilers(), "needs a C compiler")
class FramesFuzzTest(fuzzlib.FuzzCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-fuzz-frames.")
        cls.cc = fuzzlib.c_choose(cls.tmp)
        cls.exe = {a: cls.build(a.__name__, a) for a in (Amd64, Arm64)}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    @classmethod
    def build(cls, name, arch, mutate=None):
        return fuzzlib.c_build(cls.cc, HARNESS, os.path.join(cls.tmp, name),
                               {"frames-body.c": body(arch.MD, mutate)})

    def ask(self, exe, codes):
        p = subprocess.run([exe], input=b"".join(
            struct.pack("<I", len(c)) + c for c in codes),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=fuzzlib.SANITIZE_ENV, timeout=fuzzlib.TIMEOUT)
        out = p.stdout.decode(errors="replace")
        if p.returncode != 0 or len(out.strip()) != len(codes):
            raise AssertionError("%s: exit status %d\n%s" % (
                fuzzlib.c_describe(self.cc), p.returncode, out))
        return [c == "1" for c in out.strip()]

    def programs(self, arch, seed, n):
        rng = random.Random(seed)
        return [program(rng, arch) for _ in range(n)]

    def test_programs(self):
        for arch in (Amd64, Arm64):
            count = [0, 0]

            def one(seed):
                known = self.programs(arch, seed, PROGRAMS)
                got = self.ask(self.exe[arch], [c for c, _ in known])
                for (code, want), g in zip(known, got):
                    count[want] += 1
                    if g != want:
                        raise AssertionError("%s, not %s: %s" % (
                            g, want, code.hex()))

            self.campaign("frames " + arch.__name__,
                          lambda rng: rng.getrandbits(62), one, ())
            # Both answers come often enough to mean something.
            self.assertGreater(min(count), sum(count) // 10, count)

    def test_known_mistakes(self):
        for arch in (Amd64, Arm64):
            known = self.programs(arch, "known", 3000)
            for i, mistake in enumerate(arch.KNOWN):
                exe = self.build("%s-%d" % (arch.__name__, i), arch, mistake)
                got = self.ask(exe, [c for c, _ in known])
                self.assertNotEqual(got, [w for _, w in known], mistake[0])

    def test_random_bytes(self):
        def generate(rng):
            codes = []
            for _ in range(PROGRAMS):
                code = bytearray(rng.getrandbits(8)
                                 for _ in range(rng.randrange(1, 80)))
                # Between them bytes that mean something.
                for _ in range(rng.randrange(6)):
                    arch = rng.choice((Amd64, Arm64))
                    what = rng.choice(arch.ON + arch.FRAME + arch.END)
                    at = rng.randrange(len(code)) & ~3
                    code[at:at + len(what)] = what
                codes.append(bytes(code))
            return codes

        for arch in (Amd64, Arm64):
            self.campaign("frames bytes " + arch.__name__, generate,
                          lambda codes: self.ask(self.exe[arch], codes), ())

    def test_limits(self):
        frame, ret = Amd64.FRAME[0], Amd64.END[0]
        frame64, ret64 = Arm64.FRAME[0], Arm64.END[0]

        def fan(n):
            """n jumps on a condition, each to a ret of its own."""
            return b"".join(b"\x0f\x84" + struct.pack("<i", 6 * (n - 1 - k) +
                                                      len(frame) + k)
                            for k in range(n)) + frame + ret * n

        def fan64(n):
            return b"".join(struct.pack("<I", 0x54000000 |
                                        (n + 2) << 5) for k in range(n)) + \
                frame64 + ret64 * n

        for arch, codes in (
                (Amd64, [b"\x90" * 255 + frame, b"\x90" * 256 + frame,
                         fan(15), fan(16)]),
                (Arm64, [Arm64.ON[4] * 255 + frame64,
                         Arm64.ON[4] * 256 + frame64,
                         fan64(15), fan64(16)])):
            self.assertEqual(self.ask(self.exe[arch], codes),
                             [True, False] * 2, arch.__name__)

    SOURCE = """\
struct s { struct s *next; int state; int (*fn)(struct s *); };
extern int slow(struct s *, int);
extern void note(struct s *);
int straight(struct s *p) { note(p); return (slow(p, 1) + 1); }
int tested(struct s *p)
{
	if (p == 0 || p->state != 2)
		return (-1);
	note(p);
	return (slow(p, p->state) + 1);
}
int looked(struct s *p, int state)
{
	for (; p != 0; p = p->next)
		if (p->state == state)
			return (p->fn(p) + slow(p, 1));
	return (0);
}
"""

    def test_compiled_functions(self):
        """What clang makes of functions that test something first."""
        src = os.path.join(self.tmp, "f.c")
        with open(src, "w") as f:
            f.write(self.SOURCE)
        for arch, target, flags in (
                (Amd64, "x86_64", ["-mno-red-zone", "-mcmodel=kernel"]),
                (Arm64, "aarch64", ["-mgeneral-regs-only"])):
            obj = os.path.join(self.tmp, target + ".o")
            p = subprocess.run(
                [os.environ.get("CC", "clang"), "--target=" + target +
                 "-unknown-freebsd", "-O2", "-ffreestanding",
                 "-fno-omit-frame-pointer", "-c", "-o", obj, src] + flags,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True) if shutil.which(
                    os.environ.get("CC", "clang")) else None
            if p is None or p.returncode != 0:
                self.skipTest("needs clang for " + target)
            ef = elf.ElfFile(obj)
            code = {}
            for s in ef.symbols:
                if s.type == elf.STT_FUNC and s.size:
                    data = bytes(ef.sections[s.shndx].data)
                    code[s.name] = data[s.value:s.value + s.size]
            names = ("straight", "tested", "looked")
            got = self.ask(self.exe[arch], [code[n] for n in names])
            self.assertEqual(got, [True] * 3, target)
            # The first bytes alone say so of one of them only: the rest
            # needs the walk.
            first = self.ask(self.exe[arch], [
                code[n][:16 if arch is Amd64 else 40] for n in names])
            self.assertEqual((first[0], first[2]), (True, False), target)


if __name__ == "__main__":
    unittest.main()
