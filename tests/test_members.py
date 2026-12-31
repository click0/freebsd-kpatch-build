"""test_members.py — members kept beside their objects (kpatch-build)

kpb/members.py: definitions of structures in C source, what a patch does to
one, how a use of a new member is written, what is refused; and whole builds
with 'build --keep-layout' in the fake tree.  tests/fuzz/test_fuzz_members.py
runs random programs that are rewritten so.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import json
import os
import re
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import test_pipeline as tp  # noqa: E402
import test_units as tu  # noqa: E402
from kpb import build, members, module  # noqa: E402
from kpb.elf import ElfFile  # noqa: E402

OLD = """\
struct box {
	int		b_size;		/* bytes */
	struct box	*b_next, **b_prev;
	union { int b_u1; char b_u2; };
#ifdef DEBUG
	int		b_debug;
#endif
#define	B_OPEN	1
	int		b_flags;
};
"""


def with_body(*lines, **kw):
    """OLD with other lines before its last member."""
    return OLD.replace("	int		b_flags;\n",
                       "".join(x + "\n" for x in lines) +
                       kw.get("last", "	int		b_flags;\n"))


def definition(text, name="box"):
    return members.definitions(members.tokens(text), name)[0]


def change(new, old=OLD):
    return members.compare(definition(old), definition(new))


class DefinitionTest(unittest.TestCase):
    """The definitions of a structure in a source."""

    def names(self, text, name):
        return [(d.tag, len(members.statements(d.body())))
                for d in members.definitions(members.tokens(text), name)]

    def test_forms(self):
        self.assertEqual(self.names(OLD, "box"), [("box", 6)])
        self.assertEqual(self.names("struct box;\nextern struct box *b;\n"
                                    "struct box *f(struct box *);\n",
                                    "box"), [])
        for text in ("typedef struct { int a; } box_t;",
                     "typedef struct box { int a; } box_t, *box_p;",
                     "struct __packed box_t { int a; };",
                     "struct box_t { int a; } __attribute__((packed));",
                     "static struct box_t { int a; } one = { 1 };"
                     .replace(" = { 1 }", "")):
            self.assertEqual([n for _t, n in self.names(text, "box_t")],
                             [1], text)
        self.assertEqual(self.names("typedef struct box { int a; } *box_p;",
                                    "box_p"), [])

    def test_only_at_the_outermost_level(self):
        text = "struct a { struct box { int x; } in; };\n" \
            "int f(void) { struct box { int y; } v; return (v.y); }\n" + OLD
        self.assertEqual(self.names(text, "box"), [("box", 6)])

    def test_not_in_a_comment_or_a_string(self):
        self.assertEqual(self.names(
            "/* struct box { int a; }; */\n// struct box { int a; };\n"
            "const char *s = \"struct box { int a; };\";\n"
            "#define X struct box { int a; };\n", "box"), [])

    def test_branches_of_an_if(self):
        """A bracket that two branches of an #if open, one closes."""
        text = "int f(int x) {\n#ifdef A\n\tif (x) {\n#else\n\tif (!x) {\n" \
            "#endif\n\t\treturn (1);\n\t}\n\treturn (0);\n}\n" + OLD
        self.assertEqual(self.names(text, "box"), [("box", 6)])

    def test_declarators(self):
        for text, names in (
                ("int a", ["a"]),
                ("struct s *a, **b, c[3]", ["a", "b", "c"]),
                ("int (*f)(int, struct s *)", ["f"]),
                ("int (*f[2])(void)", ["f"]),
                ("struct { int x; } in", ["in"]),
                ("union { int x; }", [None]),
                ("unsigned int a:3, b:5", ["a", "b"]),
                ("struct mtx m __aligned(64)", ["m"]),
                ("const char *a __guarded_by(b)", ["a"]),
                ("LIST_HEAD(, box) a", ["a"]),
                ("TAILQ_ENTRY(box) a", ["a"]),
                ("volatile u_int a", ["a"]),
                ("enum { A, B } a", ["a"])):
            got = members.declarators(members.tokens(text))
            self.assertEqual([n for n, _d in got], names, text)
        got = members.declarators(members.tokens("struct s *a, **b, c[3]"))
        self.assertEqual([" ".join(members.words(d)) for _n, d in got],
                         ["struct s * a", "struct s * * b",
                          "struct s c [ 3 ]"])


class ChangeTest(unittest.TestCase):
    """What a patch does to a definition."""

    def refused(self, new, said, old=OLD):
        with self.assertRaises(members.MemberError) as cm:
            change(new, old)
        self.assertIn(said, str(cm.exception))

    def test_new_members(self):
        ch = change(with_body("	int b_free, *b_where;",
                              "#ifdef DEBUG", "	long b_seen;", "#endif",
                              "#define	B_SHUT(b)	((b)->b_free)"))
        self.assertEqual(ch.struct, "struct box")
        self.assertEqual([(m.name, m.text, m.companion, m.title, m.scalar)
                          for m in ch.members],
                         [("b_free", "int b_free", "kpb_box__b_free",
                           "box.b_free", True),
                          ("b_where", "int * b_where", "kpb_box__b_where",
                           "box.b_where", True),
                          ("b_seen", "long b_seen", "kpb_box__b_seen",
                           "box.b_seen", True)])
        self.assertEqual([len(m.where) for m in ch.members], [0, 0, 1])
        self.assertEqual([s.define for s in ch.defines], ["B_SHUT"])
        self.assertEqual((ch.gone, ch.others), ([], []))

    def test_the_number_of_a_member(self):
        """The same declaration, written in another way and at another
        place, has the same number; another type has another."""
        def ids(line):
            return [m.id for m in change(with_body(line)).members]
        one = ids("	int b_free;")
        self.assertEqual(ids("	int	b_free;	/* bytes */"), one)
        self.assertEqual(ids("	int b_other, b_free;")[1:], one)
        self.assertNotEqual(ids("	long b_free;"), one)
        self.assertNotEqual(ids("	int b_full;"), one)

    def test_members_that_go_or_change(self):
        ch = change(OLD.replace("	int		b_flags;\n",
                                "	u_int b_flags;\n")
                    .replace("	int		b_size;		/* bytes */\n", ""))
        self.assertEqual(ch.gone, ["b_size"])
        self.assertEqual([(n, " ".join(members.words(b)))
                          for n, _a, b, _w in ch.others],
                         [("b_flags", "u_int b_flags")])
        self.assertEqual(ch.members, [])

    def test_a_member_in_another_place(self):
        """The order says nothing: the old one stays."""
        ch = change(OLD.replace("	int		b_flags;\n", "").replace(
            "struct box {\n", "struct box {\n	int b_new;\n"
            "	int		b_flags;\n"))
        self.assertEqual([m.name for m in ch.members], ["b_new"])
        self.assertEqual((ch.gone, ch.others), ([], []))

    def test_refused(self):
        self.refused(OLD.replace("};\n", "} __packed;\n"),
                     "what is written around the members")
        self.refused(OLD.replace("char b_u2;", "char b_u2; int b_u3;"),
                     "a part of the structure that has no name")
        self.refused(OLD.replace("b_flags", "b_state"),
                     "'b_flags' is gone and 'b_state' is declared as it was")
        self.refused(OLD.replace("#ifdef DEBUG\n", "").replace("#endif\n",
                                                               ""),
                     "the patch declares 'b_debug' under other conditions")
        self.refused(with_body("#ifdef DEBUG", "	int b_free;", "#else",
                               "	long b_free;", "#endif"),
                     "the new member 'b_free' is declared once for each of "
                     "several conditions")
        self.refused(with_body("	int b_free", "#ifdef DEBUG", "	    [2]",
                               "#endif", "	    ;"),
                     "the new member 'b_free' is declared once for each")
        self.refused(with_body("	int b_free;", "	long b_free;"),
                     "'b_free' is declared twice")
        self.refused(with_body("#include \"more.h\""),
                     "a directive #include")
        self.refused(with_body("	int b_free", last=""),
                     "a declaration that does not end")

    def test_the_old_body(self):
        new = with_body("	int b_free;", "#ifdef DEBUG", "	long b_seen;",
                        "#endif", "#define	B_SHUT	2") + "int after;\n"
        d, o = definition(new), definition(OLD)
        text = members.old_definition(new, d, OLD, o, change(new),
                                      lambda name: False)
        head, mark, tail = text.partition("/*kpb-line 15*/")
        self.assertTrue(mark, text)
        self.assertEqual(new.count("\n", 0, new.index("int after")), 15)
        self.assertEqual(tail, "\nint after;\n")
        self.assertEqual(head[:len(OLD) - 1], OLD[:-1])
        self.assertEqual(head[len(OLD):], """\
#undef B_SHUT
# define B_SHUT 2
struct kpb_box__b_free { int b_free; };
# ifdef DEBUG
struct kpb_box__b_seen { long b_seen; };
#endif
""")
        self.assertTrue(members.finished(text).endswith(
            "\n#line 15\n\nint after;\n"))


class UseTest(unittest.TestCase):
    """How a use of a new member is written."""

    HEAD = with_body("	int b_free; int b_more[2]; struct box *b_up;")

    def rewrite(self, code, *names, **kw):
        """The code when the compiler has named the members in it."""
        src = members.Source("/x/a.c", self.HEAD + code + "\n")
        rw = members.Rewriter([src], **kw)
        rw.keep("struct box", {"/x/a.c": OLD}, {"/x/a.c"})
        for _ in range(9):
            errors = []
            start = src.text.index("/*kpb-line")
            for t in src.toks:
                i = src.at[t.pos]
                if t.pos < start or t.text not in (names or ("b_free",)) or \
                        src.toks[i - 1].text not in ("->", ".") or \
                        self.done(src.toks, i):
                    continue
                line = src.text.count("\n", 0, t.pos) + 1
                errors += members.errors_of(
                    "a.c:%d:%d: error: no member named '%s' in 'struct box'"
                    % (line, t.pos - src.text.rfind("\n", 0, t.pos),
                       t.text), "/x")
            if not errors:
                break
            self.assertEqual(rw.step(errors), [])
        else:
            self.fail("no end: " + src.text[start:])
        return re.sub(r"0x[0-9a-f]+UL", "ID",
                      src.text[src.text.index("*/", start) + 2:]).strip()

    @staticmethod
    def done(toks, i):
        """Whether the use at i is written already: the bracket before it
        opens behind KPB_REF or KPB_PEEK."""
        i = members.back(toks, i - 2) if toks[i - 2].text == ")" else None
        return i is not None and toks[i - 1].text in ("KPB_REF", "KPB_PEEK")

    REF = "KPB_REF(struct box, kpb_box__b_free, ID, %s)->b_free"
    PEEK = "((void)0, KPB_PEEK(struct box, kpb_box__b_free, ID, %s)->b_free)"

    def test_written(self):
        for code, obj in (
                ("p->b_free = 1;", "(p)"), ("(*p).b_free = 1;", "&((*p))"),
                ("(p)->b_free = 1;", "((p))"), ("a.b.b_free++;", "&(a.b)"),
                ("a[i + f(x)]->q.b_free = 1;", "&(a[i + f(x)]->q)"),
                ("f(x, y)->b_free = 1;", "(f(x, y))"),
                ("((struct box *)x)->b_free = 1;", "(((struct box *)x))"),
                ("if (x) (p)->b_free = 1;", "((p))"),
                ("bump(&p->b_free);", "(p)"), ("++p->b_free;", "(p)"),
                ("p->b_free += 2;", "(p)"), ("f(p->b_free);", "(p)"),
                ("f(g)[2](p->b_free);", "(p)")):
            self.assertIn(self.REF % obj, self.rewrite(code))

    def test_only_read(self):
        for code in ("x = p->b_free;", "if (p->b_free) f();",
                     "if (!(p->b_free)) f();", "return (p->b_free);",
                     "x = a[p->b_free];", "x = p->b_free & 3;",
                     "x = p->b_free == 1;", "while (p->b_free) f();",
                     "return p->b_free;", "x = y ? p->b_free : 1;",
                     "if (y && p->b_free) f();", "x = (y == p->b_free);",
                     "f(p->b_free, 1);"):
            self.assertIn(self.PEEK % "(p)", self.rewrite(code), code)
            # Not when the first try did not compile.
            self.assertNotIn("PEEK", self.rewrite(code, peek=False))
        for code in ("p->b_free = 1;", "x = p->b_free++;", "x = --p->b_free;",
                     "x = &p->b_free;", "f(y, &p->b_free);",
                     "x = (p->b_free) = 2;", "p->b_free <<= 1;"):
            self.assertNotIn("PEEK", self.rewrite(code), code)
        # The place of an array is its value.
        self.assertNotIn("PEEK", self.rewrite("x = p->b_more[1];", "b_more"))
        self.assertIn("PEEK", self.rewrite("x = p->b_up->b_size;", "b_up"))

    def test_uses_in_uses(self):
        got = self.rewrite("x = p->b_up->b_up->b_free;", "b_up", "b_free")
        self.assertEqual(got.count("KPB_PEEK"), 3)
        self.assertEqual(got.count("(p)"), 1)

    def test_in_macros(self):
        self.assertIn("#define M(p) " + self.PEEK % "((p))" + " + 1",
                      self.rewrite("#define M(p) (p)->b_free + 1"))
        self.assertIn("#define M " + self.REF % "((sc))",
                      self.rewrite("#define M (sc)->b_free"))
        self.assertIn("\\\n\t" + self.REF % "((p))", self.rewrite(
            "#define M(p) do { \\\n\t(p)->b_free = 1; \\\n} while (0)"))

    def test_lines_stay(self):
        code = "int f(struct box *p) {\n\treturn (p->\n\t    b_free +\n" \
            "\t    p->b_free);\n}"
        self.assertEqual(self.rewrite(code).count("\n"), code.count("\n"))

    def test_places_from_the_compiler(self):
        """An error in a macro is that of its text; the lines behind it
        that say where the macro was used belong to it."""
        out = members.errors_of(
            "a.c:9:2: error: no member named 'x' in 'struct s'\n"
            "../h.h:4:20: note: expanded from macro 'M'\n"
            "../h.h:2:9: note: expanded from macro 'N'\n"
            "a.c:3:8: note: declared here\n"
            "b.c:1:1: fatal error: too bad\n2 errors\n", "/x/y")
        self.assertEqual([(e.places, e.text) for e in out], [
            ([("/x/y/a.c", 9, 2), ("/x/h.h", 4, 20), ("/x/h.h", 2, 9)],
             "no member named 'x' in 'struct s'"),
            ([("/x/y/b.c", 1, 1)], "too bad")])

    def refused(self, code, text, said):
        src = members.Source("/x/a.c", self.HEAD + code)
        rw = members.Rewriter([src])
        rw.keep("box", {"/x/a.c": OLD}, {"/x/a.c"})
        pos = src.text.rindex("b_free")
        errors = members.errors_of("a.c:%d:%d: error: %s" % (
            src.text.count("\n", 0, pos) + 1,
            pos - src.text.rfind("\n", 0, pos), text), "/x")
        with self.assertRaises(members.MemberError) as cm:
            rw.step(errors)
        self.assertIn(said, str(cm.exception))

    def test_refused(self):
        none = "no member named 'b_free' in 'struct box'"
        self.refused("struct box b = { .b_free = 1 };",
                     "field designator 'b_free' does not refer to any field "
                     "in type 'struct box'",
                     "an initializer gives the new member box.b_free its "
                     "value")
        self.refused("int x = offsetof(struct box, b_free);", none,
                     "is used in a way that cannot be written for one beside "
                     "its object (offsetof(), or its name is an argument of "
                     "a macro)")
        self.refused("int x = (T)(p)->b_free;", none,
                     "whether '(T)' is a cast there")
        self.refused("int x = 1 ->b_free;", none, "cannot tell the object")


class SizeTest(unittest.TestCase):
    """What the debug information of the new code says of its members."""

    @classmethod
    def setUpClass(cls):
        if not tp.have(tp.CC):
            raise unittest.SkipTest("needs clang")
        cls.tmp = tu.tempfile.mkdtemp(prefix="kpb-members.")
        cls.addClassCleanup(tu.shutil.rmtree, cls.tmp, True)

    def sizes(self, member, more="", flags=()):
        ch = change(with_body("	%s;" % member))
        path = os.path.join(self.tmp, "a.c")
        with open(path, "w") as fh:
            fh.write("typedef unsigned int u_int;\n%s\n%s\n"
                     "struct %s { %s; };\n"
                     "void *use(void *p) { struct %s *q = p; return (q + 1);"
                     " }\n" % (more, OLD, ch.members[0].companion,
                               ch.members[0].text, ch.members[0].companion))
        subprocess.check_call([tp.CC] + tp.KFLAGS + ["-g"] + list(flags) + [
            "-c", "-o", path[:-2] + ".o", path])
        got = members.sizes(ch.members, [path[:-2] + ".o"])
        return [(m.name, n) for m, n in got.items()]

    def refused(self, member, said, more=""):
        with self.assertRaises(members.MemberError) as cm:
            self.sizes(member, more)
        self.assertIn(said, str(cm.exception))

    def test_sizes(self):
        self.assertEqual(self.sizes("char b_name[7]"), [("b_name", 7)])
        self.assertEqual(self.sizes("struct in b_in", "struct in { long a[3];"
                                    " };"), [("b_in", 24)])
        self.assertEqual(self.sizes("char b_all[4096]"), [("b_all", 4096)])
        # An object that is not on the stack.
        self.assertEqual(self.sizes(
            "int b_free", "struct box { int x; } one;\n"
            "int f(void) { static struct box two; return (two.x + one.x); }"
            "\n#define box box2"), [("b_free", 4)])

    def test_refused(self):
        self.refused("char b_all[4097]", "box.b_all has 4097 bytes; the "
                     "kernel side keeps 4096 for a member at most")
        self.refused("struct { } b_none", "box.b_none has no size")
        for more, said in (
                ("struct in { struct { struct mtx *a; struct mtx m[2]; } b;"
                 " };", "has a struct mtx in it, which has to be made"),
                ("struct in { struct { void *tqh_first, **tqh_last; } b; };",
                 "has the head of a list that points to itself in it")):
            self.refused("struct in b_in", said,
                         "struct mtx { long l; };\n" + more)

    def test_on_the_stack(self):
        for what in ("struct box b", "struct { int x; struct box b[2]; } b"):
            self.refused(
                "int b_free", "has an object of struct box on the stack "
                "('b'), where the kernel keeps nothing beside it",
                "struct box { long l; };\nvoid g(void *);\n"
                "void f(void) { %s; g(&b); }\n#define box box2" % what)


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class KeepLayoutTest(tu.BuildCase):
    """build --keep-layout in the fake tree."""

    # What the kernel has of kernel/ here, by name.
    SIDE = """
#define NO __attribute__((__noinline__))
int livepatch_link_lookup(void) { return (0); }
NO void *livepatch_member_ref(const void *o, unsigned long i, unsigned long s)
{ return ((char *)o + i + s); }
NO const void *livepatch_member_peek(const void *o, unsigned long i)
{ return ((const char *)o + i); }
NO int livepatch_members_add(const void *m, unsigned long n)
{ return (m != (void *)n); }
volatile int livepatch_members_gone;
NO void livepatch_members_remove(const void *m, unsigned long n)
{ livepatch_members_gone += m != (void *)n; }
"""
    BOX = SIDE + """
struct box { int b_size; struct box *b_next; };
struct boxes { struct box all[4]; };
NO int
box_said(int line, int x)
{
	return (x == 3 ? line : x);
}

int
box_line(int x)
{
	return (box_said(__LINE__, x));
}
int box_size(struct box *b) { return (b->b_size + b->b_next->b_size); }
int boxes_size(struct boxes *b) { return (b->all[3].b_size); }
void box_put(struct box *b, int n) { b->b_size = n; }
"""
    MORE = SIDE + """
struct box { int b_size; struct box *b_next;
	int b_free;	/* bytes nobody uses */
	long b_seen[2];
};
struct boxes { struct box all[4]; };
NO int
box_said(int line, int x)
{
	return (x == 3 ? line : x);
}

int
box_line(int x)
{
	return (box_said(__LINE__, x));
}
int box_size(struct box *b) { return (b->b_size - b->b_free); }
int boxes_size(struct boxes *b) { return (b->all[3].b_size); }
void box_put(struct box *b, int n) { b->b_size = n;
	b->b_free = n & 7; b->b_next->b_seen[n & 1]++; }
"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rel = "sys/kern/kern_other.c"
        path = os.path.join(cls.srcdir, cls.rel)
        with open(path) as fh:
            cls.text = fh.read()
        with open(path, "w") as fh:
            fh.write(cls.text + cls.BOX)
        tp.sh(["make", "kernel.full"], cwd=cls.objdir)

    def box(self, more=MORE, keep=("box",), old=BOX, **kw):
        return self.build(patches=[self.write_patch(
            "box.patch", self.rel, self.text + old, self.text + more)],
            keep_layout=list(keep), **kw)

    def report(self):
        with open(os.path.join(self.tmp, "w%d" % self.count, "work",
                               "report.json")) as fh:
            return json.load(fh)

    def made(self, name):
        with open(os.path.join(self.tmp, "w%d" % self.count, "work", "kmod",
                               name)) as fh:
            return fh.read()

    def refused(self, said, *args, **kw):
        with self.assertRaises(build.BuildError) as cm:
            self.box(*args, **kw)
        self.assertIn(said, str(cm.exception))

    def test_build(self):
        ko, log = self.box()
        pm = module.PatchModule(ko)
        # Not boxes_size(), whose code is as it was, and not box_line():
        # only its line is another, and the compiler was told that one.
        self.assertEqual(sorted(f["old_sym"] for f in pm.sets[0]["funcs"]),
                         ["box_put", "box_size"])
        self.assertEqual(pm.sets[0]["hooks"], {
            "pre_patch": "kpb_members_pre_patch",
            "post_patch": "kpb_members_post_patch",
            "post_unpatch": "kpb_members_post_unpatch"})
        wanted = {s.name for s in ElfFile(ko).symbols if not s.defined and
                  s.name}
        self.assertLessEqual({"livepatch_member_ref", "livepatch_member_peek",
                              "livepatch_members_add",
                              "livepatch_members_remove"}, wanted)
        report = self.report()
        self.assertEqual([(m["name"], m["size"], m["uses"], m["only_read"])
                          for m in report["kept_members"]],
                         [("box.b_free", 4, 2, 1), ("box.b_seen", 16, 1, 0)])
        unit = [u for u in report["units"] if u["errors"] or
                u["changed_structures"]]
        self.assertEqual(unit, [])
        for m in report["kept_members"]:
            self.assertIn('{ "%s", 0x%sUL, %d },' % (
                m["name"], m["id"].lstrip("0"), m["size"]),
                self.made("kpb_members.c"))
        self.assertIn("struct box: 'b_free' (4 byte(s)) is kept beside each "
                      "object; 2 use(s), 1 of them only read it", log)
        self.assertIn("begins with zeros in box.b_free, box.b_seen", log)

    @unittest.skipUnless(tp.have("llvm-objdump"), "needs llvm-objdump")
    def test_the_lines_of_debug_kernels(self):
        """__LINE__ is that of the patched source."""
        _ko, _log = self.box(keep_line_only=True)
        unit = [u for u in self.report()["units"]
                if "box_line" in u["changed"]]
        self.assertEqual(len(unit), 1)
        path = os.path.join(self.tmp, "w%d" % self.count, "work", "patched")
        text = tp.sh(["llvm-objdump", "-d", "--no-show-raw-insn",
                      "--disassemble-symbols=box_line"] +
                     [os.path.join(path, n) for n in os.listdir(path)
                      if "other" in n])
        line = (self.text + self.MORE).split("__LINE__, x")[0].count(
            "\n") + 1
        self.assertIn("$0x%x" % line, text)

    def test_hooks_of_the_user(self):
        hooks = os.path.join(self.tmp, "hooks.c")
        with open(hooks, "w") as fh:
            fh.write('#include <sys/param.h>\n#include "kpb_members.h"\n'
                     "int my_pre(void) { return (0); }\n"
                     "extern int box_all[];\n"
                     "void my_post(int error) { if (error == 0)\n"
                     "*(int *)livepatch_member_ref(&error, "
                     "KPB_ID_box__b_free, 4) = 1; }\n")
        ko, _log = self.box(hooks=hooks, pre_patch="my_pre",
                            post_patch="my_post", pre_unpatch="my_pre")
        pm = module.PatchModule(ko)
        self.assertEqual(pm.sets[0]["hooks"], {
            "pre_patch": "kpb_members_pre_patch",
            "post_patch": "kpb_members_post_patch",
            "pre_unpatch": "my_pre",
            "post_unpatch": "kpb_members_post_unpatch"})
        text = self.made("kpb_members.c")
        self.assertIn("error = my_pre();", text)
        self.assertIn("\tmy_post(error);\n", text)

    def test_a_value_that_a_macro_sets(self):
        """What reads like a value and is none: the sources are written
        again, with no use as one that only reads."""
        more = self.MORE.replace("int box_size(struct box *b) {", """\
#define PUT(x, v) do { (x) = (v); } while (0)
int box_size(struct box *b) { PUT(b->b_free, b->b_size);""")
        self.box(more)
        got = {m["name"]: (m["uses"], m["only_read"])
               for m in self.report()["kept_members"]}
        self.assertEqual(got, {"box.b_free": (3, 0), "box.b_seen": (1, 0)})

    def test_a_member_gone(self):
        more = self.BOX.replace("int b_size; ", "").replace(
            "b->b_size + b->b_next->b_size", "b->b_next != 0").replace(
            "b->all[3].b_size", "b->all[3].b_next != 0").replace(
            "b->b_size = n;", "b->b_next = 0; livepatch_members_gone = n;")
        _ko, log = self.box(more)
        self.assertIn("note: struct box keeps 'b_size', which the patch "
                      "takes out", log)
        self.assertEqual(self.report()["kept_members"], [])

    def test_refused(self):
        self.refused("the patch does not change the definition of a "
                     "structure bix", keep=["bix"])
        self.refused("'a b' is not the name of a structure", keep=["a b"])
        self.refused("an initializer gives the new member box.b_free its "
                     "value", self.MORE +
                     "struct box box_one = { .b_free = 1 };\n")
        self.refused("offsetof(), or its name is an argument of a macro",
                     self.MORE + "unsigned long box_off(void) { return ("
                     "__builtin_offsetof(struct box, b_free)); }\n")
        self.refused("a macro that uses a new member of struct box serves "
                     "another structure too",
                     self.MORE + """
struct bag { int b_free; };
#define FREE(x) ((x)->b_free)
int box_both(struct box *b, struct bag *g) { return (FREE(b) + FREE(g)); }
""")
        self.refused("the patched sources do not compile with the old "
                     "layout: ", self.MORE.replace(
                         "b->b_size - b->b_free", "b->b_siez - b->b_free"))
        self.refused("has an object of struct box on the stack ('b')",
                     self.MORE + """
int box_kept(void) { volatile struct box b; b.b_free = 1;
	return (b.b_free); }
""")
        self.refused("has a struct mtx in it, which has to be made by a call",
                     self.MORE.replace("\tlong b_seen[2];\n",
                                       "\tlong b_seen[2]; struct mtx b_m;\n")
                     .replace("struct box {", "struct mtx { long l; };\n"
                              "struct box {", 1) +
                     "long box_lock(struct box *b) { return (b->b_m.l); }\n")

    def test_another_type(self):
        """A member that the patch declares in another way must be one of
        the same size and class, when the new code uses it."""
        for new, ok in (("unsigned b_size", True), ("long b_size", False)):
            more = self.MORE.replace("int b_size", new, 1)
            if ok:
                self.box(more)
            else:
                self.refused("the patch gives box.b_size another type", more)

    def test_needs_the_kernel_side(self):
        with tu.mock.patch.object(build.KernelImage, "live_patch_side",
                                  new_callable=tu.mock.PropertyMock,
                                  return_value="kpatch"):
            self.refused("this one has the upstream code, which has no "
                         "shadow variables")
        with tu.mock.patch.object(members, "HAS_MEMBERS", "no_such"):
            self.refused("an older version of that code")
        self.refused("cannot be used with --buildpatch",
                     buildpatch="/bin/true")

    def test_without_the_option(self):
        """The refusal names the option."""
        self.refused("1 problem(s) found", keep=())
        errors = [e for u in self.report()["units"] for e in u["errors"]]
        self.assertEqual(len(errors), 1)
        self.assertIn("--keep-layout box builds the patch for the old one "
                      "and keeps what is new beside each object", errors[0])


class StubTest(unittest.TestCase):

    def test_the_stub_is_as_the_header(self):
        """tests/stubs/sys/livepatch.h has what kernel/ has."""
        with open(os.path.join(HERE, "stubs", "sys", "livepatch.h")) as fh:
            stub = fh.read()
        with open(os.path.join(os.path.dirname(HERE), "kernel", "sys", "sys",
                               "livepatch.h")) as fh:
            real = fh.read()
        body = stub[stub.index("struct livepatch_member {"):
                    stub.index("#endif")]
        for part in body.split("};\n"):
            self.assertIn(part.strip(), real)


if __name__ == "__main__":
    unittest.main()
