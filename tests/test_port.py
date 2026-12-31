"""test_port.py — the FreeBSD port in port/ (kpatch-build)

What can be checked without the ports framework: the port names a
released version and its files, installs what the tree has, and the tool
works from the directories the port puts it in, started by the port's
command.  tools/vmtest/port-check.sh stages, packages and installs the
port in a FreeBSD VM; its helper that fetches packages for the VM is
tested here on a made-up package site.

Author: Vladyslav V. Prodan
Contact: github.com/click0
Version: 0.5.0
Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)
"""

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PORT = os.path.join(ROOT, "port", "sysutils", "kpatch-build")
sys.path.insert(0, ROOT)

import kpb  # noqa: E402


def read(*path):
    with open(os.path.join(PORT, *path), encoding="utf-8") as fh:
        return fh.read()


def version_key(v):
    return tuple(int(x) for x in v.split("."))


class PortTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.makefile = read("Makefile")
        cls.vars = {}
        for m in re.finditer(r"(?m)^([A-Z_0-9a-z]+)\??=[ \t]*((?:.*\\\n)*.*)$",
                             cls.makefile):
            cls.vars[m.group(1)] = " ".join(
                m.group(2).replace("\\\n", " ").split())

    def test_files(self):
        self.assertEqual(sorted(os.listdir(PORT)),
                         ["Makefile", "distinfo", "files", "pkg-descr"])
        self.assertEqual(sorted(os.listdir(os.path.join(PORT, "files"))),
                         ["kpatch-build.in", "pkg-message.in"])
        self.assertEqual(self.vars["SUB_FILES"], "kpatch-build pkg-message")
        for name in ("Makefile", "distinfo", "pkg-descr"):
            text = read(name)
            self.assertTrue(text.endswith("\n"), name)
            for line in text.splitlines():
                self.assertEqual(line, line.rstrip(), name)

    def test_version_and_distinfo(self):
        # The port is for a release: never ahead of the tree, and its
        # checksum is that of the file the Makefile names.
        v = self.vars["DISTVERSION"]
        self.assertRegex(v, r"^\d+\.\d+\.\d+$")
        self.assertLessEqual(version_key(v), version_key(kpb.__version__))
        self.assertEqual(self.vars["DISTVERSIONPREFIX"], "v")
        self.assertEqual(self.vars["PORTNAME"], "kpatch-build")
        self.assertEqual(self.vars["CATEGORIES"], "sysutils")
        dist = "%s-%s-v%s_GH0.tar.gz" % (self.vars["GH_ACCOUNT"],
                                         self.vars["GH_PROJECT"], v)
        self.assertRegex(read("distinfo"),
                         r"\ATIMESTAMP = \d+\n"
                         r"SHA256 \(%s\) = [0-9a-f]{64}\n"
                         r"SIZE \(%s\) = \d+\n\Z" %
                         (re.escape(dist), re.escape(dist)))

    def test_what_it_says(self):
        # The credit and the labels of the project (CLAUDE.md), and no
        # address of a person.
        descr = read("pkg-descr")
        for text in (descr, read("files", "pkg-message.in")):
            self.assertIn("Federico Angelilli", text)
            self.assertIn("experimental", text)
            # One architecture on the author's subsystem, two on kernel/.
            self.assertRegex(text, r"\bamd64\b")
            self.assertRegex(text, r"\barm64\b")
            for line in text.splitlines():
                self.assertLessEqual(len(line.expandtabs(8)), 79, line)
        self.assertEqual(self.vars["ONLY_FOR_ARCHS"], "aarch64 amd64")
        said = " ".join(descr.split())
        self.assertIn("experimental reference implementation", said)
        self.assertIn("the author's subsystem is the primary target", said)
        self.assertLessEqual(len(self.vars["COMMENT"]), 70)
        self.assertNotRegex(self.vars["COMMENT"], r"^(A|An|The) |\.$")
        # The maintainer's address, which the owner gave for the port,
        # is in the Makefile and nowhere else.
        self.assertRegex(self.vars["MAINTAINER"],
                         r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")
        self.assertNotEqual(self.vars["MAINTAINER"].lower(),
                            "ports@freebsd.org")
        for name in ("Makefile", "pkg-descr", os.path.join("files",
                     "kpatch-build.in"), os.path.join("files",
                                                      "pkg-message.in")):
            addrs = re.findall(r"[\w.+-]+@[\w.-]+", read(name))
            self.assertEqual(addrs, [self.vars["MAINTAINER"]]
                             if name == "Makefile" else [], name)
        self.assertEqual(self.vars["LICENSE"], "BSD2CLAUSE BSD3CLAUSE")
        for var, path in (("LICENSE_FILE_BSD3CLAUSE", "LICENSE"),
                          ("LICENSE_FILE_BSD2CLAUSE", "kernel/LICENSE")):
            self.assertEqual(self.vars[var], "${WRKSRC}/" + path)
            self.assertTrue(os.path.isfile(os.path.join(ROOT, path)))

    def test_installs_what_the_tree_has(self):
        for doc in self.vars["KPB_DOCS"].split():
            self.assertTrue(os.path.isfile(os.path.join(ROOT, doc)), doc)
        # Texts for the owner to send are not documentation of a package.
        self.assertNotIn("drafts", self.vars["KPB_DOCS"])
        for needed in ("${WRKSRC}/kpatch-build ${STAGEDIR}${DATADIR}\n",
                       "${WRKSRC}/kpb/*.py ${STAGEDIR}${DATADIR}/kpb\n",
                       "${COPYTREE_SHARE} kernel ${STAGEDIR}${DATADIR}\n",
                       "${WRKDIR}/kpatch-build ${STAGEDIR}${PREFIX}/bin\n"):
            self.assertIn(needed, self.makefile)
        self.assertEqual(self.vars["SHEBANG_FILES"], "kpatch-build")
        with open(os.path.join(ROOT, "kpatch-build")) as fh:
            self.assertEqual(fh.readline(), "#!/usr/bin/env python3\n")
        # Nothing of the package is in a subdirectory of kpb/.
        self.assertEqual([n for n in os.listdir(os.path.join(ROOT, "kpb"))
                          if not n.endswith(".py") and n != "__pycache__"],
                         [])

    def test_the_tool_where_the_port_puts_it(self):
        tmp = tempfile.mkdtemp(prefix="kpb-port.")
        self.addCleanup(shutil.rmtree, tmp)
        data = os.path.join(tmp, "share", "kpatch-build")
        os.makedirs(os.path.join(tmp, "bin"))
        shutil.copytree(os.path.join(ROOT, "kpb"), os.path.join(data, "kpb"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(os.path.join(ROOT, "kpatch-build"), data)
        text = read("files", "kpatch-build.in")
        self.assertEqual(sorted(set(re.findall(r"%%(\w+)%%", text))),
                         ["DATADIR", "PYTHON_CMD"])
        # (USES=python does not put PYTHON_CMD on the list itself.)
        self.assertIn("PYTHON_CMD=${PYTHON_CMD}", self.vars["SUB_LIST"])
        self.assertRegex(self.vars["USES"], r"\bpython:[\d.+]+,run\b")
        cmd = os.path.join(tmp, "bin", "kpatch-build")
        with open(cmd, "w") as fh:
            fh.write(text.replace("%%PYTHON_CMD%%", sys.executable)
                     .replace("%%DATADIR%%", data))
        os.chmod(cmd, 0o755)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("PYTHON")}

        def run(*argv):
            return subprocess.run([cmd] + list(argv), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, cwd=tmp, env=env,
                                  universal_newlines=True)
        res = run("--version")
        self.assertEqual((res.returncode, res.stdout),
                         (0, "kpatch-build %s\n" % kpb.__version__))
        res = run("hooks-template", "-n", "a b")
        self.assertEqual(res.returncode, 1)
        self.assertRegex(res.stderr, r"^kpatch-build: error: ")
        # The command the build of a patch module runs to finish it is
        # the tool of the package, and it writes nothing there either.
        code = ("import sys; sys.path.insert(0, %r); from kpb import build; "
                "print(build.finalize_command())" % data)
        res = subprocess.run([sys.executable, "-B", "-c", code],
                             stdout=subprocess.PIPE, universal_newlines=True,
                             env=env)
        self.assertEqual(res.returncode, 0)
        self.assertTrue(res.stdout.endswith(
            os.path.join(data, "kpatch-build") + " finalize\n"), res.stdout)
        penv = dict(env, PYTHONDONTWRITEBYTECODE="1")
        res = subprocess.run(res.stdout.strip() + " --help", shell=True,
                             stdout=subprocess.PIPE, env=penv)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(sorted(os.listdir(os.path.join(data, "kpb"))),
                         sorted(n for n in os.listdir(os.path.join(ROOT,
                                                                   "kpb"))
                                if n.endswith(".py")))

    def test_scripts_of_the_check(self):
        # The files around the port carry the header of the project,
        # and the VM script asks for what port-check.sh provides.
        for path in (os.path.join(PORT, "files", "kpatch-build.in"),
                     os.path.join(ROOT, "tests", "port", "stage.vm"),
                     os.path.join(ROOT, "tests", "port", "package.vm"),
                     os.path.join(ROOT, "tools", "vmtest",
                                  "fetch-packages.py"),
                     os.path.join(ROOT, "tools", "port-distinfo.sh"),
                     os.path.join(ROOT, "tools", "vmtest", "port-check.sh")):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            for field in ("(kpatch-build)", "Author: Vladyslav V. Prodan",
                          "Contact: github.com/click0",
                          "Version: " + kpb.__version__,
                          "Idea: Federico Angelilli"):
                self.assertIn(field, text, path)
        with open(os.path.join(ROOT, "tests", "port", "stage.vm")) as fh:
            script = fh.read()
        with open(os.path.join(ROOT, "tools", "vmtest",
                               "port-check.sh")) as fh:
            check = fh.read()
        for name in ("ports.tar", "port.tar"):
            self.assertIn("/mnt/" + name, script)
            self.assertIn('"$XFER/%s"' % name, check)
        self.assertIn("${KPB_PORT_VERSION}", script)
        self.assertIn("KPB_PORT_VERSION=$VERSION", check)
        self.assertIn('"$KPB/tests/port/package.vm"', check)
        # Every make of the script runs without questions or network.
        for line in script.splitlines():
            if line.startswith("make ") and " -V " not in line and \
                    "clean >" not in line:
                self.assertIn("make -DBATCH -DNO_DEPENDS ", line)
        self.assertEqual(script.count("check-plist"), 2)
        with open(os.path.join(ROOT, "tests", "port", "package.vm")) as fh:
            script = fh.read()
        self.assertIn("\n@include stage.vm\n", script)
        for name in re.findall(r"\$\{(KPB_\w+)\}", script):
            self.assertIn(name + "=", check)
        # What it installs is on the disk.
        self.assertIn('"$XFER/pkgs"', check)
        names = re.search(r'fetch-packages\.py" --abi "\$ABI" "\$PKGS" '
                          r'\\\n +(.*)\)', check).group(1)
        self.assertEqual(names, 'pkg "${PY#lang/}" portlint')
        self.assertIn("/mnt/pkgs/pkg-[0-9]*.pkg", script)
        self.assertIn("pkg add python3*.pkg portlint-*.pkg", script)
        # vm.py puts the variables into what is expected, not into commands.
        for line in script.splitlines():
            if not line.startswith(("@expect ", "#")):
                self.assertNotIn("${KPB", line)
        # There the dependency is installed, so nothing is left out.
        for line in script.splitlines():
            if line.startswith("make "):
                self.assertTrue(line.startswith("make -DBATCH "), line)
                self.assertNotIn("NO_DEPENDS", line)

    def test_distinfo_helper(self):
        # tools/port-distinfo.sh on a copy: a new version and the sums
        # of its file, as 'make makesum' writes them.
        tmp = tempfile.mkdtemp(prefix="kpb-port.")
        self.addCleanup(shutil.rmtree, tmp)
        shutil.copytree(os.path.join(ROOT, "port"), os.path.join(tmp, "port"))
        os.mkdir(os.path.join(tmp, "tools"))
        script = shutil.copy(os.path.join(ROOT, "tools", "port-distinfo.sh"),
                             os.path.join(tmp, "tools"))
        dist = os.path.join(tmp, "release.tar.gz")
        with tarfile.open(dist, "w:gz") as tf:
            info = tarfile.TarInfo("freebsd-kpatch-build-9.8.7/LICENSE")
            info.size = 5
            tf.addfile(info, io.BytesIO(b"text\n"))
        with open(dist, "rb") as fh:
            data = fh.read()

        def run(*argv):
            return subprocess.run(["sh", script] + list(argv),
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,
                                  universal_newlines=True)
        port = os.path.join(tmp, "port", "sysutils", "kpatch-build")
        before = read("Makefile")
        for argv, rc, why in ((("9.8",), 2, "not a version"),
                              ((), 2, "usage:"),
                              (("9.8.6", dist), 1, "is not the archive of "
                               "v9.8.6"),
                              (("9.8.7", dist + ".no"), 1, "no file")):
            res = run(*argv)
            self.assertEqual(res.returncode, rc, res.stderr)
            self.assertIn(why, res.stderr)
            with open(os.path.join(port, "Makefile")) as fh:
                self.assertEqual(fh.read(), before)
        res = run("9.8.7", dist)
        self.assertEqual(res.returncode, 0, res.stderr)
        name = "click0-freebsd-kpatch-build-v9.8.7_GH0.tar.gz"
        self.assertEqual(res.stdout, "port: 9.8.7, %s, %d bytes\n" %
                         (name, len(data)))
        with open(os.path.join(port, "Makefile")) as fh:
            self.assertEqual(fh.read(), before.replace(
                "DISTVERSION=\t" + self.vars["DISTVERSION"],
                "DISTVERSION=\t9.8.7"))
        with open(os.path.join(port, "distinfo")) as fh:
            self.assertRegex(fh.read(), r"\ATIMESTAMP = \d+\n"
                             r"SHA256 \(%s\) = %s\nSIZE \(%s\) = %d\n\Z" %
                             (re.escape(name),
                              hashlib.sha256(data).hexdigest(),
                              re.escape(name), len(data)))
        self.assertEqual(sorted(os.listdir(port)),
                         ["Makefile", "distinfo", "files", "pkg-descr"])


class FetchPackagesTest(unittest.TestCase):
    """tools/vmtest/fetch-packages.py, with files in the place of the
    package site."""

    @classmethod
    def setUpClass(cls):
        path = os.path.join(ROOT, "tools", "vmtest", "fetch-packages.py")
        spec = importlib.util.spec_from_file_location("fetch_packages", path)
        cls.fp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.fp)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kpb-pkgs.")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.site, self.fetched = {}, []
        lines = []
        for name, deps in (("tool", ["lib", "lang"]), ("lang", ["lib"]),
                           ("lib", []), ("other", [])):
            data = ("package " + name).encode() * 50
            path = "All/Hashed/%s-1.0~2$abc.pkg" % name
            self.site["All/Hashed/%s-1.0~2%%24abc.pkg" % name] = data
            lines.append(json.dumps({
                "name": name, "version": "1.0", "repopath": path,
                "path": path, "pkgsize": len(data),
                "sum": self.fp.checksum(data),
                "deps": {d: {"version": "1.0"} for d in deps}}))
        self.catalogue = "\n".join(lines) + "\n"

        def curl(url, path):
            name = url.split("/latest/", 1)[1].replace("%7E", "~")
            self.fetched.append(name)
            with open(path, "wb") as fh:
                fh.write(self.site[name])

        def unpack(argv):
            self.assertEqual(argv[:2], ["bsdtar", "-xOf"])
            return self.catalogue.encode()
        self.site["packagesite.pkg"] = b"archive"
        for obj, name, new in ((self.fp, "curl", curl),
                               (self.fp.subprocess, "check_output", unpack)):
            self.addCleanup(setattr, obj, name, getattr(obj, name))
            setattr(obj, name, new)

    def fetch(self, *names):
        self.fetched[:] = []
        return self.fp.fetch("https://site/latest", self.tmp, names)

    def test_checksum(self):
        # BLAKE2b of nothing begins with 78 6a: the low five bits of 0x78
        # are 24, the next five 19.
        self.assertEqual(self.fp.checksum(b"")[:4], "2$" +
                         self.fp.BASE32[24] + self.fp.BASE32[19])
        self.assertEqual(len(self.fp.checksum(b"")), 2 + 103)
        self.assertEqual(sorted(self.fp.BASE32),
                         sorted("13456789abcdefghijkmnopqrstuwxyz"))

    def test_fetch(self):
        files = ["lang-1.0.pkg", "lib-1.0.pkg", "tool-1.0.pkg"]
        self.assertEqual(self.fetch("tool"), files)
        self.assertEqual(sorted(os.listdir(self.tmp)), files)
        self.assertEqual(len(self.fetched), 4)
        # A second run fetches the catalogue, and what has changed.
        self.fetch("tool")
        self.assertEqual(self.fetched, ["packagesite.pkg"])
        with open(os.path.join(self.tmp, "lib-1.0.pkg"), "ab") as fh:
            fh.write(b"x")
        self.fetch("tool")
        self.assertEqual(self.fetched, ["packagesite.pkg",
                                        "All/Hashed/lib-1.0~2%24abc.pkg"])

    def test_refused(self):
        with self.assertRaisesRegex(self.fp.PackageError, "no package nix"):
            self.fetch("nix")
        self.site["All/Hashed/lib-1.0~2%24abc.pkg"] = b"package lib"
        with self.assertRaisesRegex(self.fp.PackageError, "lib: not the"):
            self.fetch("lib")
        self.assertEqual(os.listdir(self.tmp), [])
        good = self.catalogue
        for bad in ("{", "[]", "3", '{"name": "a"}',
                    good.replace('"tool"', '"../tool"'),
                    good.replace('"tool"', "7"),
                    good.replace('"version": "1.0"', '"version": "1/0"'),
                    good.replace('"deps": {}', '"deps": 5')):
            with self.assertRaises(self.fp.PackageError, msg=bad[:40]):
                self.fp.read_catalogue(bad.splitlines())


if __name__ == "__main__":
    unittest.main()
