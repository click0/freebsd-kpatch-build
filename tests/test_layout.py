"""test_layout.py — structures to which a patch gives another layout (kpatch-build)

Pairs of small files, compiled with debug information for amd64 and arm64
and in the versions of DWARF that clang writes, that differ in what a
structure holds.  The tests look at what the tool sees in them
(kpb/dwarf.py, kpb/layout.py), at what it lets pass, and at the refusal of
build and its option --layout-ok.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.4.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import test_pipeline as tp  # noqa: E402
import test_units as tu  # noqa: E402
from kpb import build, cli, diff, dwarf, elf, layout  # noqa: E402

FLAGS = ["-O2", "-ffreestanding", "-fno-pic", "-ffunction-sections",
         "-fdata-sections", "-Wno-everything", "-c"]
TARGETS = {"amd64": "--target=x86_64-unknown-freebsd15.0",
           "arm64": "--target=aarch64-unknown-freebsd15.0"}

# One structure of everything a member can be.  Each test puts something
# else in the place of one line.
FILE = """
typedef unsigned int u_int;
typedef unsigned long uint64_t;
struct other; struct third;
struct inner { int i_a; char i_b; };
typedef struct { int q_first; void *q_last; } queue_t;
struct mtx { const char *mtx_name; volatile unsigned long mtx_lock; };
struct softc {
	struct mtx sc_mtx;
	int sc_flags;
	/* four bytes of nothing */
	void *sc_arg;
	struct other *sc_other;
	void (*sc_done)(void *, int);
	u_int sc_low:3, sc_high:5;
	struct inner sc_inner[2];
	queue_t sc_queue;
	union { int u_int_; char u_text[8]; };
	struct { short n_one; short n_two; } sc_named;
	uint64_t sc_spare[4];
	long sc_last;
};
struct holder { int h_a; struct softc h_sc; struct softc *h_ptr; };
struct outer { struct holder o_holder[2]; };
struct lonely { struct softc *l_sc; int l_b; };
struct counted { int c_n; struct inner c_item[]; };

int use(struct softc *sc, struct outer *o, struct lonely *l,
    struct counted *c)
{
	return (sc->sc_flags + sc->sc_high + sc->sc_inner[1].i_b +
	    sc->sc_queue.q_first + sc->u_text[2] + sc->sc_named.n_two +
	    (int)sc->sc_last + o->o_holder[1].h_sc.sc_flags + l->l_b +
	    c->c_item[2].i_a + (int)sc->sc_spare[1] ADD);
}
"""


@unittest.skipUnless(tp.have(tp.CC), "needs clang")
class LayoutTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-test.")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def compile(self, name, text, flags=("-g",), arch="amd64", cc=None):
        """name: a directory for the object, and the source's name when it
        is not demo.c ('old/other')."""
        d, _, base = name.partition("/")
        src = os.path.join(self.tmp, d, (base or "demo") + ".c")
        out = src[:-2] + ".o"
        os.makedirs(os.path.dirname(src), exist_ok=True)
        with open(src, "w") as fh:
            fh.write(text)
        subprocess.check_call([cc or tp.CC] + (
            [TARGETS[arch]] if cc is None else []) + FLAGS + list(flags) +
            ["-o", out, src])
        return out

    def findings(self, *changes, **how):
        """The findings for FILE with some of its lines changed, by name;
        the code that uses the structures changes with them."""
        text = FILE.replace("ADD", "+ 1")
        for old, new in changes:
            self.assertIn(old, text)
            text = text.replace(old, new)
        d = diff.diff_objects(
            diff.ObjInfo(self.compile("old", FILE.replace("ADD", ""), **how)),
            diff.ObjInfo(self.compile("new", text, **how)))
        self.assertIn("use", d.changed)
        self.found = layout.check([d])
        self.errors = d.errors
        self.assertEqual(d.typed, True)
        return {f.name: f for f in self.found}

    def one(self, *changes, **how):
        """What is said of struct softc, the only structure found."""
        got = self.findings(*changes, **how)
        self.assertEqual(list(got), ["struct softc"])
        return got["struct softc"].what

    def test_nothing_changed(self):
        for arch in TARGETS:
            self.assertEqual(self.findings(arch=arch), {})
        self.assertEqual(self.errors, [])

    def test_member_more(self):
        for arch in TARGETS:
            what = self.one(("\tlong sc_last;\n",
                             "\tlong sc_last;\n\tint sc_more;\n"), arch=arch)
            self.assertEqual(what, ["152 bytes instead of 144",
                                    "'sc_more' is new at byte 144"])

    def test_holders_are_named_with_it(self):
        """A structure that has the changed one inside is no finding of
        its own; one that has a pointer to it is not changed at all."""
        got = self.findings(("\tlong sc_last;\n",
                             "\tlong sc_last;\n\tint sc_more;\n"))
        f = got["struct softc"]
        self.assertEqual(f.holders, {"struct holder", "struct outer"})
        self.assertEqual(len(self.errors), 1)
        self.assertIn("struct softc has another layout with the patch: 152 "
                      "bytes instead of 144; 'sc_more' is new at byte 144, "
                      "and so has what holds it (struct holder, struct "
                      "outer).", self.errors[0])
        self.assertIn("--layout-ok softc if none of them gets to the new "
                      "code, and none that is made with the patch to the "
                      "old code when it is disabled", self.errors[0])
        self.assertFalse(f.holes)

    def test_holder_with_a_change_of_its_own(self):
        got = self.findings(
            ("\tlong sc_last;\n", "\tlong sc_last;\n\tint sc_more;\n"),
            ("struct holder { int h_a;", "struct holder { int h_a, h_b;"))
        self.assertEqual(sorted(got), ["struct holder", "struct softc"])
        self.assertEqual(got["struct holder"].holders, {"struct outer"})

    def test_member_in_a_hole(self):
        what = self.one(("\t/* four bytes of nothing */\n",
                         "\tint sc_hole;\n"))
        self.assertEqual(what, ["'sc_hole' is new at byte 20"])
        self.assertTrue(self.found[0].holes)
        self.assertIn("it is what their memory held, zero where that was "
                      "cleared", self.errors[0])

    def test_member_in_the_middle(self):
        what = self.one(("\tint sc_flags;\n", "\tlong sc_new;\n"
                         "\tint sc_flags;\n"))
        self.assertEqual(what[0], "152 bytes instead of 144")
        self.assertEqual(what[1], "'sc_new' is new at byte 16")
        self.assertRegex(what[2], r"^'sc_flags' and 1\d behind it have moved "
                                  r"from byte 16 to 24$")

    def test_spare_taken(self):
        """The size stays, and what the kernel has there is a spare."""
        what = self.one(("\tuint64_t sc_spare[4];\n",
                         "\tuint64_t sc_new;\n\tuint64_t sc_spare[3];\n"))
        self.assertIn("'sc_new' is new at byte 104", what)
        self.assertIn("'sc_spare' has another size", what)

    def test_member_gone(self):
        self.assertEqual(self.one(("\tstruct other *sc_other;\n", ""))[:2],
                         ["136 bytes instead of 144",
                          "'sc_other' is gone"])

    def test_new_name(self):
        self.assertEqual(
            self.one(("\tstruct other *sc_other;\n",
                      "\tstruct other *sc_mine;\n")),
            ["'sc_mine' is where 'sc_other' was"])

    def test_other_types(self):
        for old, new in (
                ("struct other *sc_other", "struct third *sc_other"),
                ("(*sc_done)(void *, int)", "(*sc_done)(void *, int, int)"),
                ("(*sc_done)(void *, int)", "(*sc_done)(void *, long)"),
                ("(*sc_done)(void *, int)", "(*sc_done)(void *, ...)"),
                ("struct other *sc_other", "struct other **sc_other"),
                ("struct other *sc_other", "uint64_t sc_other")):
            what = self.one((old, new))
            self.assertEqual(len(what), 1, what)
            self.assertRegex(what[0], "^'sc_(other|done)' has another type$")
            self.assertFalse(self.found[0].holes)

    def test_types_that_are_as_good(self):
        """Another name for the same bytes, and a pointer that says what it
        points to."""
        for old, new in (("\tint sc_flags;", "\tu_int sc_flags;"),
                         ("\tint sc_flags;", "\tconst volatile int sc_flags;"),
                         ("\tvoid *sc_arg;", "\tstruct third *sc_arg;"),
                         ("\tvoid *sc_arg;", "\tconst char *sc_arg;"),
                         ("uint64_t sc_spare[4]",
                          "unsigned long sc_spare[2 + 2]"),
                         ("(*sc_done)(void *, int)",
                          "(*sc_done)(char *, u_int)")):
            self.assertEqual(self.findings((old, new)), {}, new)

    def test_unions(self):
        """One more way to look at the same bytes changes nothing; one
        that is larger does."""
        self.assertEqual(self.findings(
            ("char u_text[8];", "char u_text[8]; long u_all;")), {})
        what = self.one(("char u_text[8];", "char u_text[8]; long u_two[2];"))
        self.assertEqual(what[:2], ["152 bytes instead of 144",
                                    "'u_two' is new at byte 88"])

    def test_bit_fields(self):
        """In every version of DWARF, which say it in two ways."""
        for version in (2, 3, 4, 5):
            flags = ("-g", "-gdwarf-%d" % version)
            for arch in TARGETS:
                self.assertEqual(self.findings(flags=flags, arch=arch), {})
                what = self.one(("sc_low:3, sc_high:5", "sc_low:4, sc_high:5"),
                                flags=flags, arch=arch)
                self.assertEqual(what, [
                    "'sc_low' has another size",
                    "'sc_high' has moved from byte 48, bit 3 to 48, bit 4"])
                what = self.one(("sc_high:5;", "sc_high:5, sc_top:1;"),
                                flags=flags, arch=arch)
                self.assertEqual(what, ["'sc_top' is new at byte 49"])

    def test_named_inside(self):
        """A structure without a name belongs to the one around it."""
        what = self.one(("short n_one; short n_two;",
                         "short n_two; short n_one;"))
        self.assertEqual(len(what), 1)
        self.assertRegex(what[0], "^'sc_named.n_two' and 1 behind it have "
                                  "moved from byte 98 to 96$")

    def test_typedef_without_a_tag(self):
        got = self.findings(("typedef struct { int q_first; void *q_last; }",
                             "typedef struct { int q_first, q_n; "
                             "void *q_last; }"))
        self.assertEqual(list(got), ["queue_t"])
        self.assertEqual(got["queue_t"].what, ["'q_n' is new at byte 4"])
        # It lies in a hole: nothing of what holds it has moved.
        self.assertEqual(got["queue_t"].holders, set())

    def test_inner_structure(self):
        got = self.findings(("struct inner { int i_a; char i_b; }",
                             "struct inner { int i_a; char i_b; int i_c; }"))
        self.assertEqual(list(got), ["struct inner"])
        self.assertEqual(got["struct inner"].holders,
                         {"struct softc", "struct holder", "struct outer",
                          "struct counted"} & got["struct inner"].holders)
        self.assertIn("struct softc", got["struct inner"].holders)

    def test_other_compilers_way(self):
        gcc = shutil.which("gcc")
        if gcc is None:
            self.skipTest("needs gcc")
        for flags in (("-g",), ("-g", "-gdwarf-2"), ("-g", "-gz")):
            self.assertEqual(self.findings(cc=gcc, flags=flags), {})
            what = self.one(("\tlong sc_last;\n",
                             "\tlong sc_last;\n\tint sc_more;\n"),
                            cc=gcc, flags=flags)
            self.assertEqual(what, ["152 bytes instead of 144",
                                    "'sc_more' is new at byte 144"])

    def test_types_of_functions(self):
        """A structure that a function defines for itself, and another one
        of that name in another function."""
        text = """
int f(int *p) { struct args { int a; int b; } x = { p[0], p[1] };
	struct args *volatile y = &x; return (y->a); }
int g(int *p) { struct args { char *t; } x = { (char *)p };
	struct args *volatile y = &x; return (y->t[1]); }
"""
        old = layout.Types(self.compile("old", text))
        new = layout.Types(self.compile("new", text))
        self.assertEqual(len(new.layouts("struct args")), 2)
        self.assertEqual(layout.compare(old, new), {})
        new = layout.Types(self.compile("new", text.replace(
            "char *t;", "char *t; int u;")))
        self.assertEqual(list(layout.compare(old, new)), ["struct args"])

    def check(self, pairs, allowed=()):
        diffs = [diff.diff_objects(diff.ObjInfo(o), diff.ObjInfo(p))
                 for o, p in pairs]
        return diffs, layout.check(diffs, allowed)

    USER = """
struct box { int b_a; %s};
int %s(struct box *b) { return (b->%s); }
"""
    BLIND = """
struct box; int other(struct box *);
int look(struct box *b) { return (other(b)%s); }
"""

    def test_structure_that_a_file_used_no_more_than_by_name(self):
        """The original of the changed file does not say how it is laid
        out; that of another file does, which is not changed itself."""
        blind = self.compile("old/look", self.BLIND % "")
        look = self.compile("new/look", self.USER % ("int b_new; ", "look",
                                                      "b_new"))
        same = self.compile("old/peek", self.USER % ("", "peek", "b_a"))
        more = self.compile("new/peek", self.USER % ("int b_new; ", "peek",
                                                     "b_a"))
        diffs, found = self.check([(blind, look), (same, more)])
        self.assertFalse(diffs[1].has_changes)
        self.assertEqual(found[0].files, ["look.c"])
        self.assertEqual([f.what for f in found],
                         [["8 bytes instead of 4", "'b_new' is new at "
                                                   "byte 4"]])
        # A structure of the same name in another file, in the layout that
        # the new code expects.
        _diffs, found = self.check([(blind, look), (same, same),
                                    (more, more)])
        self.assertEqual(found, [])
        # Nothing knows it: it is new.
        _diffs, found = self.check([(blind, look)])
        self.assertEqual(found, [])

    def test_many_files_with_the_name(self):
        """The search ends at the first that fits, after a few that do
        not, and is not made again for the next file; a file that does not
        have the name is not read."""
        pairs = [(self.compile("old/look%d" % i, self.BLIND % ""),
                  self.compile("new/look%d" % i, self.USER % (
                      "int b_new; ", "look", "b_new"))) for i in (1, 2)]
        for i in range(8):
            o = self.compile("old/other%d" % i, "int none%d(void) { return "
                             "(%d); }" % (i, i) if i < 2 else self.USER % (
                                 "char b_c[%d]; " % (8 * i), "u", "b_a"))
            pairs.append((o, o))
        read = []

        class Counted(layout.Types):
            def __init__(self, path):
                read.append(os.path.basename(path))
                super().__init__(path)

        with mock.patch.object(layout, "Types", Counted), \
                mock.patch.object(layout, "KEEP", 2):
            _diffs, found = self.check(pairs)
        self.assertEqual([(f.name, f.files) for f in found],
                         [("struct box", ["look1.c", "look2.c"])])
        # The two of the first file, the search, the two of the second.
        self.assertEqual(read, ["look1.o"] * 2 + ["look1.o", "look2.o"] +
                         ["other%d.o" % i for i in range(2, 7)] +
                         ["look2.o"] * 2)

    def test_names_from_a_damaged_file(self):
        """A name can be any string; it is not a format."""
        for holes in (False, True):
            f = layout.Finding("struct %s%d", ["'100%' is gone"], holes)
            f.files, f.holders = ["%n.c"], {"struct %(x)s"}
            text = layout.problem(f)
            for word in ("struct %s%d has", "'100%' is gone", "%n.c",
                         "(struct %(x)s)", "--layout-ok %s%d if"):
                self.assertIn(word, text)

    def test_types_in_a_circle(self):
        """A damaged file can say that a structure without a name has
        itself inside, twice."""
        types = layout.Types(self.compile("old", """
struct a { struct { int x; int y; } u; int z; };
int f(struct a *a) { return (a->u.x + a->z); }
"""))
        inner = [e for e in types.dw.entries.values()
                 if e.tag == dwarf.TAG_STRUCT and e.name is None][0]
        for m in inner.children:
            m.attrs[dwarf.AT_TYPE] = inner.offset
        inner.children *= 4
        with self.assertRaisesRegex(dwarf.DwarfError, "without an end"):
            types.layouts("struct a")

    def test_said_once_for_all_files(self):
        a = [self.compile("%d/a" % i, self.USER % (m, "a", r))
             for i, (m, r) in enumerate((("", "b_a"),
                                         ("int b_n; ", "b_n")))]
        b = [self.compile("%d/b" % i, self.USER % (m, "b", r))
             for i, (m, r) in enumerate((("", "b_a"),
                                         ("int b_n; ", "b_n")))]
        diffs, found = self.check([a, b])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].files, ["a.c", "b.c"])
        self.assertEqual([len(d.errors) for d in diffs], [1, 0])
        for name in ("box", "struct box"):
            diffs, found = self.check([a, b], [name])
            self.assertEqual([f.allowed for f in found], [True])
            self.assertEqual([d.errors for d in diffs], [[], []])
        self.assertEqual(diffs[0].as_dict()["changed_structures"], [
            {"name": "struct box", "allowed": True, "inside": [],
             "files": ["a.c", "b.c"],
             "differences": ["8 bytes instead of 4",
                             "'b_n' is new at byte 4"]}])

    def test_without_debug_information(self):
        old = self.compile("old", FILE.replace("ADD", ""), flags=())
        new = self.compile("new", FILE.replace("ADD", "+ 1"), flags=())
        diffs, found = self.check([(old, new)])
        self.assertEqual((found, diffs[0].typed, diffs[0].errors),
                         ([], False, []))

    def test_unreadable_debug_information(self):
        """Nothing is refused for it, and it is said."""
        old = self.compile("old", FILE.replace("ADD", ""))
        new = self.compile("new", FILE.replace("ADD", "+ 1"))
        obj = elf.ElfFile(new)
        sec = [s for s in obj.sections if s.name == ".debug_info"][0]
        with open(new, "r+b") as fh:
            fh.seek(sec.offset + 4)
            fh.write(b"\x09\x00")               # the version
        diffs, found = self.check([(old, new)])
        self.assertEqual(found, [])
        self.assertIn("the debug information cannot be read", "".join(
            diffs[0].warnings))
        self.assertIn("DWARF version 9", "".join(diffs[0].warnings))
        with self.assertRaises(dwarf.DwarfError):
            layout.Types(new)


class CommandTest(unittest.TestCase):

    def test_debug_information_is_asked_for(self):
        """Only for the objects that are compared with each other, and
        only when the kernel's own flags do not."""
        def flags(argv, **how):
            c = build.CompileCmd("/s/" + argv[-3], "a.o", argv)
            return c.variant("x.o", **how)

        plain = ["cc", "-c", "-O2", "a.c", "-o", "a.o"]
        self.assertIn("-g", flags(plain))
        self.assertNotIn("-g", flags(plain, sections=False))
        self.assertNotIn("-g", flags(["cc", "-c", "a.S", "-o", "a.o"]))
        for given in ("-g", "-gdwarf-4", "-ggdb"):
            got = flags(plain[:2] + [given] + plain[2:])
            self.assertEqual([a for a in got if a.startswith("-g")], [given])
        got = flags(plain[:2] + ["-gz"] + plain[2:])
        self.assertIn("-g", got)


@unittest.skipUnless(tp.have(tp.CC) and tp.have(tp.LD),
                     "needs clang and ld.lld")
class BuildLayoutTest(tu.BuildCase):
    """build with a patch for a structure of the fake tree."""

    BOX = """
struct box { int b_size; struct box *b_next; };
struct boxes { struct box all[4]; };
int box_size(struct box *b) { return (b->b_size + b->b_next->b_size); }
int boxes_size(struct boxes *b) { return (b->all[3].b_size); }
"""
    MORE = """
struct box { int b_size; struct box *b_next; int b_free; };
struct boxes { struct box all[4]; };
int box_size(struct box *b) { return (b->b_size - b->b_free); }
int boxes_size(struct boxes *b) { return (b->all[3].b_size); }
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

    def box_patch(self, more=MORE):
        return self.write_patch("box.patch", self.rel, self.text + self.BOX,
                                self.text + more)

    def report(self):
        """What the last build has written of kern_other.c."""
        with open(os.path.join(self.tmp, "w%d" % self.count, "work",
                               "report.json")) as fh:
            return json.load(fh)["units"][0]

    def test_refused(self):
        with self.assertRaises(build.BuildError) as cm:
            self.build(patches=[self.box_patch()])
        self.assertIn("1 problem(s) found", str(cm.exception))
        unit = self.report()
        self.assertEqual(len(unit["errors"]), 1)
        self.assertIn("struct box has another layout with the patch: 24 "
                      "bytes instead of 16; 'b_free' is new at byte 16, and "
                      "so has what holds it (struct boxes).",
                      unit["errors"][0])

    def test_allowed(self):
        ko, _log = self.build(patches=[self.box_patch()], layout_ok=["box"])
        self.assertTrue(os.path.exists(ko))
        unit = self.report()
        self.assertEqual(unit["errors"], [])
        self.assertEqual([(f["name"], f["allowed"], f["inside"]) for f in
                          unit["changed_structures"]],
                         [("struct box", True, ["struct boxes"])])

    def test_named_for_nothing(self):
        with self.assertRaises(build.BuildError) as cm:
            self.build(patches=[self.box_patch()],
                       layout_ok=["box", "struct boxes"])
        self.assertEqual(str(cm.exception),
                         "--layout-ok boxes: the patch does not change the "
                         "layout of a structure of that name (it does that "
                         "of box)")
        with self.assertRaises(build.BuildError) as cm:
            self.build(layout_ok=["box"])
        self.assertEqual(str(cm.exception),
                         "--layout-ok box: the patch does not change the "
                         "layout of a structure of that name")

    def test_the_commands_for_objects(self):
        """diff and extract say the same of a pair of objects."""
        objs = []
        for name, text in (("old", self.BOX), ("new", self.MORE)):
            src = os.path.join(self.tmp, name + ".c")
            with open(src, "w") as fh:
                fh.write(text)
            objs.append(src[:-2] + ".o")
            subprocess.check_call([tp.CC] + tp.KFLAGS + [
                "-g", "-ffunction-sections", "-c", "-o", objs[-1], src])
        for extra, status in ([], 1), (["--layout-ok", "box"], 0):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                got = cli.main(["diff"] + extra +
                               [":".join(["x.c"] + objs)])
            self.assertEqual(got, status, out.getvalue())
            self.assertIn("layout   struct box (24 bytes instead of 16; "
                          "'b_free' is new at byte 16; let pass by "
                          "--layout-ok)"
                          if extra else "ERROR: struct box has another "
                          "layout with the patch", out.getvalue())


if __name__ == "__main__":
    unittest.main()
