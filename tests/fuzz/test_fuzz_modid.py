"""test_fuzz_modid.py — the kernel and the tool tell a module's build alike (kpatch-build)

A patch for a module names the build it was made for by a number that
ModuleImage.func_id() makes from foo.ko and livepatch_obj_id() of
kernel/, with a function in each of the two module linkers, from what
has been loaded and relocated (struct livepatch_md_obj, docs/DESIGN.md
4.8).  When the two differ no patch for a module loads.  Here the
kernel's code runs on the host (modid-harness.c) on modules of both
kinds, as a compiler makes them and with changes in their code, data and
relocations, and has to give the tool's number; and builds of a module
that only differ in the layout of a structure, a constant, a call or the
first value of a variable have to have different ones, but not those that
only differ in the text of a string.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import os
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
import test_pipeline as tp  # noqa: E402

from kpb import elf  # noqa: E402
from kpb.kernel import LOADED, ModuleImage  # noqa: E402

KERNEL = os.path.join(fuzzlib.ROOT, "kernel")
MI = os.path.join(KERNEL, "sys", "kern", "kern_livepatch.c")
OBJ = os.path.join(KERNEL, "patches", "link_elf_obj.c.diff")
LINKED = os.path.join(KERNEL, "patches", "link_elf.c.diff")
HARNESS = os.path.join(HERE, "modid-harness.c")
VARIANTS = 10           # changed modules an input of the campaign

SOURCE = r"""
struct softc {
	long	used;
#ifdef FIELDS
	int	limit;
	int	unit;
#else
	int	unit;
	int	limit;
#endif
};
static struct softc table[4];
static int level[3] = { 1, LEVEL, 3 };
static const char name[] = "mod";
int	printf(const char *, ...);
int	uprintf(const char *, ...);
#ifdef CALL
#define	SAY	uprintf
#else
#define	SAY	printf
#endif
void	*hooks[2];

__attribute__((noinline)) static int
mod_get(struct softc *sc)
{
	return (sc->limit);
}

__attribute__((noinline)) static int
mod_static(void)
{
	return (table[2].unit);
}

int
mod_run(struct softc *sc)
{
	if (mod_get(sc) > LIMIT + level[sc->unit])
		SAY(TEXT);
	level[0] += name[sc->limit];
	hooks[1] = (void *)mod_static;
#ifdef __x86_64__
	/* A relocation of eight bytes in the code. */
	__asm __volatile("movabsq $hooks, %%rax" : : : "rax");
#endif
	return (mod_static() + table[1].limit);
}
int (*mod_ops[])(struct softc *) = { mod_run, mod_get };

__attribute__((constructor)) static void
mod_begin(void)
{
	uprintf("begins");
}
"""
# What differs between two builds of the module; the names and sizes of
# its functions are the same in all of them.
BUILDS = {"base": [], "constant": ["-DLIMIT=32"], "fields": ["-DFIELDS"],
          "call": ["-DCALL"], "value": ["-DLEVEL=7"]}
# Not told from the first of them: the name of a source file in it is
# another one in another directory.
TEXTS = {"text": ['-DTEXT="too much"']}
GIVEN = {"LIMIT": "16", "LEVEL": "2", "TEXT": '"too many"'}
FLAGS = ["-O2", "-ffreestanding", "-fno-builtin", "-nostdinc", "-w",
         "-fno-omit-frame-pointer", "-fasynchronous-unwind-tables",
         "-fno-stack-protector"]
ARCHES = {
    "amd64": (["--target=x86_64-unknown-freebsd15.0", "-mcmodel=kernel",
               "-mno-red-zone", "-fno-pic"], ["-m", "elf_x86_64_fbsd", "-r"]),
    "arm64": (["--target=aarch64-unknown-freebsd15.0", "-fPIC",
               "-mgeneral-regs-only"],
              ["-m", "aarch64elf", "-shared", "-Bsymbolic", "-z",
               "max-page-size=4096"]),
}

# Mistakes the changed modules must find: the kernel's code as it is, and
# with the mistake.
KNOWN = (
    ("the values of the relocations in the code", OBJ,
     "memset(copy + val[0], 0, len);", ";"),
    ("a relocation of eight bytes", OBJ, "== R_X86_64_64 ? 8 : 4", "? 4 : 4"),
    ("the relocations of every section", OBJ,
     "if (ef->relatab[j].sec != ef->progtab[i].sec)", "if (0)"),
    ("without the names", OBJ, "name = ef->ddbstrtab +", "(void)"),
    ("the strings too", OBJ,
     "(ef->progtab[i].flags & SHF_STRINGS) != 0 || size == 0", "size == 0"),
    ("the code alone", OBJ,
     "(ef->progtab[i].flags & SHF_STRINGS) != 0 || size == 0",
     "(ef->progtab[i].flags & SHF_EXECINSTR) == 0 || size == 0"),
    ("without the names of the variables", MI,
     "(type != STT_FUNC && type != STT_OBJECT)", "type != STT_FUNC"),
    ("the variables counted", MI, "if (type == STT_FUNC)\n\t\t\tm->funcs++;",
     "m->funcs++;"),
    ("the calls of a shared object", LINKED, "for (i = 0; i < 2; i++) {\n",
     "for (i = 0; i < 1; i++) {\n"),
    ("without the names in a shared object", LINKED,
     "name = ef->strtab +", "(void)"),
    ("no bytes of a shared object", LINKED,
     "crc = livepatch_crc(buf, len, crc);", ";"),
    ("what the relocations of a shared object fill in", LINKED,
     "buf[k] = 0;", ";"),
    ("the functions of a shared object alone", LINKED,
     "ELF_ST_TYPE(sym->st_info) != STT_OBJECT", "1"),
)


def text(path):
    with open(path) as f:
        return f.read()


def added(diff, name):
    """A function that a diff adds, as the file will have it."""
    new = "".join(ln[1:] + "\n" for ln in diff.split("\n")
                  if ln[:1] == "+" and ln[:4] != "+++ ")
    i = new.index("uint32_t\n%s(" % name)
    return new[i:new.index("\n}\n", i) + 3]


def body(mutate=None):
    sources = {p: text(p) for p in (MI, OBJ, LINKED)}
    if mutate is not None:
        _, path, old, new = mutate
        if sources[path].count(old) != 1:
            raise AssertionError("not once in %s: %r" % (path, old))
        sources[path] = sources[path].replace(old, new)
    parts = [added(sources[OBJ], "link_elf_obj_livepatch_sum"),
             added(sources[LINKED], "link_elf_livepatch_sum")]
    for name in ("livepatch_sym_defined", "livepatch_obj_id"):
        m = re.search(r"(?m)^static [a-z]+\n%s\(" % name, sources[MI])
        parts.append(sources[MI][m.start():sources[MI].index(
            "\n}\n", m.start()) + 3])
    return "\n".join(parts)


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class ModIdFuzzTest(fuzzlib.FuzzCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kpb-fuzz-modid.")
        cls.cc = fuzzlib.c_choose(cls.tmp)
        cls.exe = cls.build("ok")
        src = os.path.join(cls.tmp, "mod.c")
        with open(src, "w") as f:
            f.write(SOURCE)
        cls.ko = {}
        for arch, (cflags, ldflags) in ARCHES.items():
            for name, defs in list(BUILDS.items()) + list(TEXTS.items()):
                defs = defs + ["-D%s=%s" % g for g in sorted(GIVEN.items())
                               if not any(d.startswith("-D%s=" % g[0])
                                          for d in defs)]
                d = os.path.join(cls.tmp, arch, name)
                os.makedirs(d)
                obj, ko = os.path.join(d, "mod.o"), os.path.join(d, "mod.ko")
                tp.sh([tp.CC, "-c"] + FLAGS + cflags + defs +
                      [src, "-o", obj])
                tp.sh([tp.LD] + ldflags + ["-o", ko, obj])
                cls.ko[arch, name] = ko

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    @classmethod
    def build(cls, name, mutate=None):
        return fuzzlib.c_build(cls.cc, HARNESS, os.path.join(cls.tmp, name),
                               {"modid-body.c": body(mutate)})

    def kernel(self, exe, paths):
        p = subprocess.run([exe] + paths, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env=fuzzlib.SANITIZE_ENV,
                           timeout=fuzzlib.TIMEOUT, universal_newlines=True)
        out = p.stdout.split("\n")[:-1]
        if p.returncode != 0 or len(out) != len(paths):
            raise AssertionError("%s: exit status %d\n%s" % (
                fuzzlib.c_describe(self.cc), p.returncode, p.stdout))
        return out

    @staticmethod
    def tool(path):
        return "%d %08x" % ModuleImage(path).func_id()

    def test_builds_of_a_module(self):
        for arch in ARCHES:
            paths = [self.ko[arch, b] for b in BUILDS]
            want = [self.tool(p) for p in paths]
            self.assertEqual(self.kernel(self.exe, paths), want)
            self.assertEqual(len(set(want)), len(want), want)
            # By the functions' names and sizes they are one.
            funcs = [[(s.name, s.size) for s in elf.ElfFile(p).symbols
                      if s.type == elf.STT_FUNC and s.defined]
                     for p in paths]
            self.assertEqual(len(funcs[0]), 4)
            self.assertEqual([f for f in funcs if f != funcs[0]], [])
            self.assertEqual({w.split()[0] for w in want}, {"4"})
            for path in [self.ko[arch, t] for t in TEXTS]:
                with open(path, "rb") as a, open(paths[0], "rb") as b:
                    self.assertNotEqual(a.read(), b.read())
                self.assertEqual(self.tool(path), want[0])
                self.assertEqual(self.kernel(self.exe, [path]), want[:1])
            # What a kernel with an older kernel/ compares: the code.
            old = [ModuleImage(p, by_data=False).func_id() for p in paths]
            self.assertEqual({n for n, _crc in old}, {4})
            self.assertEqual(old[list(BUILDS).index("value")], old[0])
            self.assertEqual(len(set(old)), len(old) - 1)

    def changed(self, rng, path):
        """The module with a change or two in its code or data or in what
        its relocations say; the bytes of the file."""
        e = elf.ElfFile(path)
        with open(path, "rb") as f:
            data = bytearray(f.read())
        code = [s for s in e.sections if s.is_alloc and s.size and
                s.type in LOADED and s.type != elf.SHT_NOBITS]
        tables = [(s, t) for s in e.sections for t in code
                  if s.type == elf.SHT_RELA and s.size and
                  (s.info == t.index or e.dynsym is not None)]
        syms = e.dynsymbols if e.dynsym is not None else e.symbols
        for _ in range(rng.choice((1, 1, 2, 3))):
            if not tables or rng.randrange(2):
                s = rng.choice(code)
                data[s.offset + rng.randrange(s.size)] = rng.randrange(256)
                continue
            s, t = rng.choice(tables)
            at = s.offset + rng.randrange(s.size // 24) * 24
            off, info, addend = struct.unpack_from("<QQq", data, at)
            how = rng.randrange(4)
            if how == 0:
                # Also at the end of the section and behind it.
                off = t.addr + rng.choice((rng.randrange(t.size),
                                           t.size - 4, t.size - 3,
                                           t.size + 4))
            elif how == 1:
                info = info >> 32 << 32 | rng.choice((1, 2, 4, 11))
            elif how == 2:
                info = rng.randrange(len(syms)) << 32 | \
                    info & 0xffffffff
            else:
                addend += rng.choice((-4, 4, 8))
            struct.pack_into("<QQq", data, at, off, info, addend)
        e.close()
        return bytes(data)

    def write(self, i, data):
        path = os.path.join(self.tmp, "changed-%d.ko" % i)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_changed_modules(self):
        def generate(rng):
            path = self.ko[rng.choice(sorted(ARCHES)), "base"]
            return [self.changed(rng, path) for _ in range(VARIANTS)]

        def run(modules):
            paths = [self.write(i, d) for i, d in enumerate(modules)]
            want = [self.tool(p) for p in paths]
            got = self.kernel(self.exe, paths)
            if got != want:
                raise AssertionError("kernel %s, tool %s" % (got, want))

        self.campaign("modid", generate, run, ())

    def test_known_mistakes(self):
        paths = [self.ko[a, "base"] for a in ARCHES]
        want = [self.tool(p) for p in paths]
        for i, mistake in enumerate(KNOWN):
            exe = self.build("mistake-%d" % i, mistake)
            self.assertNotEqual(self.kernel(exe, paths), want, mistake[0])


if __name__ == "__main__":
    unittest.main()
