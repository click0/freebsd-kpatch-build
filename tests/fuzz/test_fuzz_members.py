"""test_fuzz_members.py — members beside their objects (kpatch-build)

Two targets for kpb/members.py.  Random programs that use members which a
patch adds to a structure: compiled as the patched source has them, and as
'build --keep-layout' writes them, with a table in place of the kernel's
shadow variables, they print the same, the numbers of their lines too.  And
damaged sources, which must end in an error of the tool, soon.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.2
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import contextlib
import io
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fuzzlib  # noqa: E402
from kpb import build, members  # noqa: E402

CC = os.environ.get("CC", "clang")

HEADER = """\
#ifndef S_H
#define S_H
typedef unsigned char uint8_t; typedef unsigned int uint32_t;
struct inner { int i_x; int i_y; };
struct s;
struct t { int t_a; int n1; };
%(before)s
%(head)s {
%(body)s
}%(tail)s;
struct holder { int h_a; struct s h_one; struct s h_two[2]; };
#define GET1(p) ((p)->n1)
#define GET1B(p) (p)->n1
#define SET1(p, v) do { \\
	(p)->n1 = (v); \\
} while (0)
#define ADD3(p, i, v) (p)->n4[(i) & 3] += (v)
#define TWICE(x) ((x) + (x))
#define PUT(x, v) do { (x) = (v); } while (0)
#define CHECK(e, a) do { if (!(e)) out a; } while (0)
#define BOTH(p) (TWICE((p)->n1) - GET1(p))
static inline int s_get(struct s *p) { return (p->n1 * 2 + GET1(p)); }
static inline void s_set(struct s *p, int v) { p->n1 = v; p->n5.i_y ^= v; }
#endif
"""

OLD = ["	int a;		/* a comment */", "	struct s *next;",
       "	long arr[3];", "	struct inner in;",
       "	union { int u1; char u2[4]; };", "	uint8_t f1:3, f2:5;",
       "#ifdef NOTHING\n	int nothing;\n#endif",
       "#define S_FLAG 4\n	uint32_t flags;", "	int c1, *c2;"]
# Each new member is declared in one of these ways.
NEW = {"n1": ["	uint32_t n1;", "	int n1;	/* new */", "	unsigned int n1:20;",
              "#ifndef NOTHING\n	int n1;\n#endif",
              "#ifdef NOTHING\n	int n0;\n#else\n	int n1;\n#endif"],
       "n3": ["	struct s *n3;", "	struct s * n3 ;"],
       "n4": ["	int n4[4];", "	int n4[\n	    4];"],
       "n5": ["	struct inner n5;", "	struct { int i_x, i_y; } n5;"],
       "n6": ["	int (*n6)(int);"]}

MAIN = """\
#include "s.h"
int printf(const char *, ...);
static struct s g[4];
static struct holder h[2];
static struct t tt = { 1, 77 };
static struct s *all[8];
#define out(...) printf(__VA_ARGS__)
static int twice(int x) { return (x * 2); }
static int thrice(int x) { return (x * 3); }
static struct s *pick(int i) { return (all[i & 7]); }
static void bump(int *p) { *p += 5; }
static void poke(struct inner *p, int v) { p->i_x = v; p->i_y += v; }
%(bodies)s
int main(void)
{
	int i;

	for (i = 0; i < 8; i++)
		all[i] = i < 4 ? &g[i] : i < 6 ? &h[i & 1].h_one :
		    &h[i & 1].h_two[i & 1];
	for (i = 0; i < 8; i++) {
		all[i]->next = all[(i + 3) & 7];
		all[i]->n3 = all[(i + 5) & 7];
		all[i]->n6 = i & 1 ? twice : thrice;
		all[i]->a = i;
	}
%(calls)s
	for (i = 0; i < 8; i++)
		out("%%d: %%d %%d %%d %%d %%d %%d %%d\\n", i, (int)all[i]->n1,
		    all[i]->n4[0], all[i]->n4[3], all[i]->n5.i_x,
		    all[i]->n5.i_y, all[i]->a, (int)(all[i]->n3 == all[0]));
	return (0);
}
"""

# The kernel's part: a table of what was made for an object.
TABLE = """\
#include <stdio.h>
#include <stdlib.h>
static struct rec { const void *obj; unsigned long id, size; void *data;
} recs[4096];
static unsigned n;
static const char zeros[4096];
static void *find(const void *obj, unsigned long id, unsigned long size)
{
	unsigned i;
	for (i = 0; i < n; i++)
		if (recs[i].obj == obj && recs[i].id == id) {
			if (size != 0 && recs[i].size != size)
				abort();
			return (recs[i].data);
		}
	return (NULL);
}
void *livepatch_member_ref(const void *obj, unsigned long id,
    unsigned long size)
{
	void *p = find(obj, id, size);
	if (p == NULL) {
		if (n == 4096 || size == 0 || size > 4096)
			abort();
		recs[n].obj = obj; recs[n].id = id; recs[n].size = size;
		p = recs[n++].data = calloc(1, size);
	}
	return (p);
}
const void *livepatch_member_peek(const void *obj, unsigned long id)
{
	void *p = find(obj, id, 0);
	return (p != NULL ? p : zeros);
}
"""


class Program:
    """The text of a random program: header without and with the patch, and
    the source that uses the members (only there with the patch)."""

    def __init__(self, rng):
        self.rng = rng
        # A macro that gives its argument a value: no use is written as one
        # that only reads then.
        self.put = rng.random() < 0.2
        old = rng.sample(OLD[1:3] + OLD[3:], rng.randrange(1, 7))
        if OLD[1] not in old:
            old.append(OLD[1])
        old.append(OLD[0])
        rng.shuffle(old)
        new = list(old)
        for name in NEW:
            new.insert(rng.randrange(len(new) + 1), rng.choice(NEW[name]))
        if rng.random() < 0.3:
            new.insert(0, "#define S_NEW(x) ((x) + 1)")
        form = rng.choice((("struct s", "", ""), ("struct s", "", ""),
                           ("typedef struct s", " s_t, *s_p", ""),
                           ("struct s", " __attribute__((aligned(16)))",
                            "/* struct s { int no; }; */")))
        fill = dict(head=form[0], tail=form[1], before=form[2])
        self.old = HEADER % dict(fill, body="\n".join(old))
        self.new = HEADER % dict(fill, body="\n".join(new))
        self.bodies = []
        self.calls = []
        for i in range(rng.randrange(3, 7)):
            lines = [self.statement(0)
                     for _ in range(rng.randrange(4, 10))]
            self.bodies.append(
                "static int f%d(struct s *p, struct s *q, void *vp, int i)\n"
                "{\n\tint x = 0; (void)q; (void)vp; (void)i;\n%s\n"
                "\tout(\"%d %%d %%d\\n\", x, __LINE__);\n\treturn (x);\n}\n"
                % (i, "\n".join(lines), i))
            for _ in range(rng.randrange(1, 4)):
                a, b, c = (rng.randrange(8) for _ in range(3))
                self.calls.append("\tf%d(all[%d], all[%d], all[%d], %d);" % (
                    i, a, b, c, rng.randrange(8)))
        self.main = MAIN % {"bodies": "\n".join(self.bodies),
                            "calls": "\n".join(self.calls)}

    def object(self, depth=0):
        """(expression of an object or a pointer to one, '.' or '->')."""
        r = self.rng
        way = r.randrange(16 if depth < 2 else 5)
        if way < 5:
            return r.choice(("p", "q", "(p)", "all[i & 7]", "(&g[2])")), "->"
        if way < 7:
            return r.choice(("g[1]", "h[1].h_one", "(*q)",
                             "h[0].h_two[0]", "h[1].h_two[1]",
                             "g[%s & 3]" % self.value(depth + 1))), "."
        if way == 7:
            return "((struct s *)vp)", "->"
        if way == 8:
            return "pick(%s)" % self.value(depth + 1), "->"
        if way == 9:
            return "(i ? p : %s)" % self.pointer(depth + 1), "->"
        return self.pointer(depth + 1), "->"

    def pointer(self, depth):
        """An expression of a pointer to an object, by a member."""
        o, a = self.object(depth)
        return "%s%s%s" % (o, a, self.rng.choice(("next", "n3")))

    def member(self, name, depth=0):
        o, a = self.object(depth)
        blank = self.rng.choice(("", "", "", "", "\n\t    ", " /* - */ "))
        return "%s%s%s%s" % (o, a, blank, name)

    def value(self, depth=0):
        """An int that is read."""
        r = self.rng
        way = r.randrange(15 if depth < 2 else 6)
        if way < 2:
            return r.choice(("i", "x", "3", "tt.n1", "(&tt)->n1"))
        if way < 5:
            return "(int)" + self.member("n1", depth + 1)
        if way == 5:
            return self.member("n5", depth + 1) + ".i_x"
        if way == 6:
            return "%s[%s & 3]" % (self.member("n4", depth + 1),
                                   self.value(depth + 1))
        if way == 7:
            return "%s(%s)" % (r.choice(("GET1", "BOTH", "s_get", "GET1B")),
                               self.pointer(depth + 1))
        if way == 8:
            return "TWICE((int)%s)" % self.member("n1", depth + 1)
        if way == 9:
            return "(%s %s %s)" % (self.value(depth + 1), r.choice(
                ("+", "-", "^", "&", "|", "==", "<", "&&", "||")),
                self.value(depth + 1))
        if way == 10:
            return "%s(%s & 0xff)" % (self.member("n6", depth + 1),
                                      self.value(depth + 1))
        if way == 11:
            return "(%s ? %s : %s)" % tuple(self.value(depth + 1)
                                            for _ in range(3))
        if way == 12:
            return "(int)sizeof(%s)" % self.member(
                r.choice(("n4", "n5", "n3")), depth + 1)
        if way == 13:
            return "(%s%s)" % (r.choice(("!", "-", "~")),
                               self.member("n1", depth + 1))
        return "((%s))" % self.member("n1", depth + 1)

    def statement(self, depth):
        r = self.rng
        way = r.randrange((17 if self.put else 16) if depth < 2 else 7)
        n1 = self.member("n1")
        if way == 0:
            return "\t%s = %s;" % (n1, self.value())
        if way == 1:
            return "\t%s %s= %s;" % (n1, r.choice("+-^|&"), self.value())
        if way == 2:
            return "\tx += %s;" % self.value()
        if way == 3:
            return r.choice(("\t%s++;", "\t--%s;", "\tx += (%s)++;",
                             "\tx ^= ++(%s);")) % n1
        if way == 4:
            return "\t%s[%s & 3] = %s;" % (self.member("n4"), self.value(1),
                                           self.value())
        if way == 5:
            return "\t%s.i_y -= %s;" % (self.member("n5"), self.value())
        if way == 6:
            return "\tpoke((struct inner *)&%s, %s);" % (self.member("n5"),
                                                         self.value())
        if way == 7:
            return "\tif (%s)\n%s\n\telse\n%s" % (
                r.choice((self.value(), n1)), self.statement(depth + 1),
                self.statement(depth + 1))
        if way == 8:
            return "\tif (i) (p)->n1 = %s;" % self.value()
        if way == 9:
            return "\tbump(&%s[%d]);" % (self.member("n4"), r.randrange(4))
        if way == 10:
            return "\t%s = %s;" % (self.member("n3"), r.choice(
                (self.pointer(0), "pick(%s)" % self.value())))
        if way == 11:
            return "\t%s(%s, %s);" % (r.choice(("SET1", "s_set")),
                                      self.pointer(0), self.value())
        if way == 12:
            return "\tADD3(%s, %s, %s);" % (self.pointer(0), self.value(1),
                                            self.value())
        if way == 13:
            return "\tCHECK(%s == 0, (\"c %%d %%d\\n\", (int)%s, " \
                "__LINE__));" % (n1, self.member("n1"))
        if way == 14:
            return "\t%s = %s;" % (self.member("n5"), self.member("n5"))
        if way == 16:
            return "\tPUT(%s, %s);" % (n1, self.value())
        return "\tfor (int j%d = %d; j%d > 0 && !%s; j%d--)\n%s" % (
            depth, r.randrange(1, 4), depth, n1, depth,
            self.statement(depth + 1))


class Tree:
    """The files of a program; what build.keep_layouts() asks of a
    build.SourcePatch."""

    def __init__(self, d, program):
        self.dir = os.path.realpath(d)
        self.raws = {}
        for name, old, new in (("s.h", program.old, program.new),
                               ("main.c", "", program.main)):
            path = os.path.join(self.dir, name)
            self.raws[path] = (old.encode(), new.encode())
            self.rewrite(path, new.encode())

    @staticmethod
    def rewrite(path, data):
        with open(path, "wb") as fh:
            fh.write(data)

    def run(self, name, *more):
        exe = os.path.join(self.dir, name)
        subprocess.check_call([CC, "-O1", "-w", "-fwrapv",
                               "-fno-strict-aliasing", "-o", exe,
                               os.path.join(self.dir, "main.c")] +
                              list(more))
        return subprocess.run([exe], stdout=subprocess.PIPE, timeout=60,
                              universal_newlines=True, check=True).stdout


@unittest.skipUnless(shutil.which(CC), "needs clang")
class MembersFuzzTest(fuzzlib.FuzzCase):

    def test_random_programs(self):
        tmp = tempfile.mkdtemp(prefix="kpb-fuzz.")
        self.addCleanup(shutil.rmtree, tmp, True)
        table = os.path.join(tmp, "table.o")
        with open(os.path.join(tmp, "table.c"), "w") as fh:
            fh.write(TABLE)
        subprocess.check_call([CC, "-O1", "-c", "-o", table,
                               os.path.join(tmp, "table.c")])

        def run(program):
            tree = Tree(tmp, program)
            path = os.path.join(tree.dir, "main.c")
            want = tree.run("native")
            cmd = build.CompileCmd(path, "main.o", [
                CC, "-w", "-c", path, "-o", "main.o"], tree.dir)
            with contextlib.redirect_stderr(io.StringIO()):
                rw, header = build.keep_layouts(
                    ["struct s"], [tree], [cmd], tree.dir, tree.dir,
                    dict(os.environ), 1, None)
            self.assertEqual({m.name for m in rw.used()}, set(NEW))
            self.assertEqual(tree.run("beside", "-include", header, table),
                             want)

        self.campaign("members", Program, run, (), max(4, fuzzlib.N // 12))

    def test_damaged_sources(self):
        """tokens(), definitions(), compare(), and the places of uses."""
        def generate(rng):
            p = Program(rng)
            text = p.new + p.main
            for _ in range(rng.randrange(1, 6)):
                a = rng.randrange(len(text))
                text = text[:a] + rng.choice(
                    ("", "{", "}", "(", ")", ";", "\"", "/*", "\\\n",
                     "#if 0\n", "\n#endif\n", "'", "\0", "\xe9", ",",
                     text[a:a + 40])) + \
                    text[a + rng.randrange(3):]
            return p.old, text, rng.random()

        def run(item):
            old, new, seed = item
            rng = random.Random(seed)
            src = members.Source("/x/a.c", new)
            rw = members.Rewriter([src])
            rw.keep("s", {"/x/a.c": old}, {"/x/a.c"})
            uses = [t for t in src.toks if t.text in NEW]
            errors = []
            for t in rng.sample(uses, min(len(uses), 12)):
                line = src.text.count("\n", 0, t.pos) + 1
                col = t.pos - src.text.rfind("\n", 0, t.pos)
                errors += members.errors_of(
                    "a.c:%d:%d: error: no member named '%s' in 'struct s'" %
                    (line, col, t.text), "/x")
            # A name that the damaged structure does not declare is left.
            for e in rw.step(errors):
                self.assertNotIn(members.NO_MEMBER.search(e.text).group(1),
                                 [m.name for m in rw.members.values()])
            members.finished(src.text)

        self.campaign("damaged sources", generate, run,
                      (members.MemberError,))


if __name__ == "__main__":
    unittest.main()
