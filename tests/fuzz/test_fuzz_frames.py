"""test_fuzz_frames.py — which functions make their frame before they call (kpatch-build)

livepatch_framed() of kernel/sys/kern/kern_livepatch.c, with
livepatch_md_step() of both architectures, follows the ways from the
start of a function to see whether one of them calls before the frame
is made (docs/DESIGN.md 4.12), and livepatch_entry_framed() goes on into
the functions that one jumps to before that.  Here they run on the host
(frames-harness.c) on programs of a few instructions whose kinds are
known, so that the right answer comes from the program and not from its
bytes; on several functions that jump to each other; on random bytes, for the reads (AddressSanitizer) and the end of
the walk; on both sides of its two limits; and on functions a compiler
makes.  Then mistakes are put into the kernel's code one by one, and the
programs have to find each.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.1
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import collections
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
FRAME_MAX = {MD: 16, MD64: 40}  # LIVEPATCH_FRAME_MAX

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
    ("no frame at all", MI, "ways.nfuncs == 0 &&\n\t    ways.framed);",
     "ways.nfuncs == 0);"),
)
# Mistakes that several functions must show.
KNOWN_GROUPS = (
    ("a jump out of a function taken for its end",
     "if (!livepatch_way_out(ways,\n\t\t\t\t    (uintptr_t)p + to))",
     "if (false)"),
    ("the functions behind the first", "for (i = 0; i < ways.nfuncs; i++) {\n"
     "\t\tt = ", "for (i = 0; i < 1; i++) {\n\t\tt = "),
    ("the new code of a patched function",
     "livepatch_way_out(ways, fn->new_addr)", "true"),
    ("what the jump of a patch replaced", "\t\t\t\tif (!livepatch_framed("
     "entry, sizeof(entry)))", "\t\t\t\tif (false)"),
    ("the procedure linkage table", "t = livepatch_through_plt(ways.func[i]);",
     "t = ways.func[i];"),
    ("no frame anywhere", "\treturn (ways.framed);", "\treturn (true);"),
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
    parts += re.findall(r"(?m)^#define\tLIVEPATCH_(?:PLT_LEN\t.*|"
                        r"FRAME_MAX\t%d)$" % FRAME_MAX[md], header)
    for start, last in (("static uintptr_t\nlivepatch_through_plt(", ""),
                        ("#define\tLIVEPATCH_FRAME_STEPS",
                         "\nlivepatch_entry_framed(")):
        i = mi.index(start)
        parts.append(mi[i:mi.index("\n}\n", mi.index(last, i)) + 3])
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
    # mov %gs:0, mov (%rip), mov 8(%rsp), sub $n of %r12, cmov, pushes none,
    # in and out by %dx
    ON = hexes("31c0 4889f8 4883ff10 85ff 488d4708 48ff4710 48c1e803 0fb607"
               " 90 0f1f4000 f30f1efa 65488b042500000000 488b0500100000"
               " 488b442408 4983ec08 480f44c7 f04883471001 66837f0800"
               " c7470801000000 41bc01000000 ec ed ee ef 66ed 66ef")
    END = hexes("c3 0f0b")
    PAD, TRAP = b"\x90", b"\xcc"
    # call, call and jmp through a pointer, push, pop, sub of %rsp, mov to
    # %rbp and from %rsp, a breakpoint, cli, hlt, leave, iret, in by a number
    DOUBT = hexes("e810000000 ffd0 ffe0 41ffe3 ff15e0ffffff 53 4157 6a01"
                  " 5b 5d 4883ec18 4889fd 4889e0 cc fa f4 c9 48cf e440"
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
    PAD, TRAP = words(0xd503201f, 0xd42081a0)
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


# What a function of a group is (frames-harness.c).
UNKNOWN, PLT, PATCHED = 1, 2, 4


def group(rng, arch):
    """Several functions of which some jump to others: (the record for the
    harness, the least and the most that may be said of the first).  Most:
    on no way from its first instruction, wherever it leads, does a call
    come before a frame, and on one there is a frame.  Least: the same,
    seen by the rule, which wants to know each function it follows, and of
    a patched one sees the first bytes only."""
    nfuncs = rng.randrange(1, 7)
    funcs, kinds, others = [], [], []
    for f in range(nfuncs):
        kind = rng.choices((0, UNKNOWN, PLT, PATCHED), (80, 6, 7, 7))[0] \
            if f + 1 < nfuncs else 0
        # A new function is one that nothing else leads to a jump by.
        kinds.append(kind)
        others.append(rng.randrange(f + 1, nfuncs) if kind & (PLT | PATCHED)
                      else 0)
        items = []
        count = rng.randrange(1, 8)
        if kind == PATCHED:         # its first bytes, replaced by a jump
            items = [["frame", rng.choice(arch.FRAME)]] if \
                rng.random() < 0.6 else [["on", arch.PAD]] * 8
        elif kind == PLT:
            items = [["doubt", arch.TRAP]] * 5
        for _ in range(count if not items else 0):
            what = rng.choices(("on", "cond", "jump", "end", "frame",
                                "doubt"), (30, 14, 12, 12, 22, 2))[0]
            if what in ("cond", "jump"):
                r = rng.random()
                if r < 0.35:
                    to = (f, rng.randrange(count))
                elif r < 0.96:
                    to = (rng.randrange(nfuncs), 0)
                else:
                    to = (rng.randrange(nfuncs), None)      # in the middle
                items.append([what, (to, rng.getrandbits(16))])
            else:
                items.append([what, rng.choice({
                    "on": arch.ON, "end": arch.END, "frame": arch.FRAME,
                    "doubt": arch.DOUBT}[what])])
        # Behind it what no function runs into, as linkers pad.
        funcs.append(items)
    size = [[arch.jump_size(k == "jump", 4) if k in ("cond", "jump") else
             len(w) for k, w in items] for items in funcs]
    start, at = [], 0
    for s in size:
        start.append(at)
        at += (sum(s) + 15 & ~15) + 16
    total = at + 48
    code = bytearray(arch.TRAP * total)[:total]
    where = {}
    for f, s in enumerate(size):
        at = start[f]
        for k, n in enumerate(s):
            where[at] = (f, k)
            at += n
    saved = [b""] * nfuncs
    for f, items in enumerate(funcs):
        at = start[f]
        for k, (what, arg) in enumerate(items):
            if what in ("cond", "jump"):
                (g, i), bits = arg
                if i is None:
                    i = rng.randrange(len(funcs[g]))
                    arg = ((g, i), bits)
                    items[k][1] = arg
                to = start[g] + sum(size[g][:i])
                arg = arch.jump(bits, what == "jump",
                                (4, to - at - size[f][k]))
            code[at:at + len(arg)] = arg
            at += len(arg)
        if kinds[f] == PATCHED:
            n = arch.jump_size(True, 4)
            saved[f] = bytes(code[start[f]:start[f] + n])
            code[start[f]:start[f] + n] = arch.jump(
                0, True, (4, start[others[f]] - start[f] - n))

    def ways(strict):
        seen, todo, framed = set(), [(0, 0)], False
        while todo:
            f, k = at = todo.pop()
            if at in seen:
                continue
            seen.add(at)
            if k == len(funcs[f]) or funcs[f][k][0] == "doubt" and \
                    kinds[f] != PLT:
                return False
            if k == 0 and kinds[f] == PLT:
                # Of one entry that leads to another no linker knows.
                if strict and kinds[others[f]] == PLT:
                    return False
                todo.append((others[f], 0))
                continue
            if k == 0 and kinds[f] == PATCHED:
                if strict and funcs[f][0][0] != "frame":
                    return False
                todo.append((others[f], 0))
            if strict and kinds[f] == UNKNOWN and k == 0 and \
                    funcs[f][0][0] != "frame":
                return False
            what, arg = funcs[f][k]
            framed |= what == "frame"
            if what in ("cond", "jump"):
                to = arg[0]
                if strict and to[1] != 0 and to[0] != f:
                    return False
                todo.append(to)
            if what in ("on", "cond"):
                todo.append((f, k + 1))
        return framed

    record = struct.pack("<2I", 0, nfuncs)
    for f in range(nfuncs):
        record += struct.pack("<4I8sI", start[f], sum(size[f]), kinds[f],
                              others[f], saved[f], len(saved[f]))
    return record + struct.pack("<I", total) + bytes(code), ways(True), \
        ways(False)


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
        return self.records(exe, [struct.pack("<I", len(c)) + c
                                  for c in codes])

    def records(self, exe, codes):
        p = subprocess.run([exe], input=b"".join(codes),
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

    def groups(self, arch, exe, known):
        """The first group whose answer is not one it may have."""
        got = self.records(exe, [r for r, _least, _most in known])
        for (record, least, most), g in zip(known, got):
            if least > g or g > most:
                return "%s, not in %s to %s: %s" % (g, least, most,
                                                    record.hex())
        return None

    def test_groups(self):
        """Functions that go on in others."""
        for arch in (Amd64, Arm64):
            count = collections.Counter()

            def one(seed):
                rng = random.Random(seed)
                known = [group(rng, arch) for _ in range(PROGRAMS)]
                count.update((least, most) for _r, least, most in known)
                wrong = self.groups(arch, self.exe[arch], known)
                if wrong:
                    raise AssertionError(wrong)

            self.campaign("groups " + arch.__name__,
                          lambda rng: rng.getrandbits(62), one, ())
            total = sum(count.values())
            self.assertGreater(count[True, True], total // 10, count)
            self.assertGreater(count[False, False], total // 10, count)
            self.assertLess(count[False, True], total // 5, count)

    def test_known_mistakes_of_groups(self):
        for arch in (Amd64, Arm64):
            rng = random.Random("known")
            known = [group(rng, arch) for _ in range(6000)]
            self.assertIsNone(self.groups(arch, self.exe[arch], known))
            for i, (what, old, new) in enumerate(KNOWN_GROUPS):
                exe = self.build("%s-g%d" % (arch.__name__, i), arch,
                                 (what, MI, old, new))
                self.assertIsNotNone(self.groups(arch, exe, known), what)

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
static __attribute__((noinline)) int rest(struct s *p)
{
	note(p);
	return (slow(p, 2) + 1);
}
int handed(struct s *p)
{
	if (p == 0)
		return (-1);
	if (p->state == 9) {
		note(p);
		return (slow(p, 3) + 1);
	}
	return (rest(p));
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
            # One that goes on in another by a jump: alone it is in doubt.
            here = [s for s in ef.symbols if s.type == elf.STT_FUNC and
                    s.name in ("handed", "rest")]
            here.sort(key=lambda s: s.name)
            text_ = bytes(ef.sections[here[0].shndx].data) + b"\0" * 48
            self.assertEqual(self.ask(self.exe[arch], [code["handed"]]),
                             [False], target)
            self.assertEqual(self.records(self.exe[arch], [
                struct.pack("<2I", 0, 2) + b"".join(
                    struct.pack("<4I8sI", s.value, s.size, 0, 0, b"", 0)
                    for s in here) + struct.pack("<I", len(text_)) + text_]),
                [True], target)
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
