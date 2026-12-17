"""OZ-017 (function history) and OZ-019 (indent complexity) tests."""
import os
import unittest
from unittest import mock

from helpers import BASE_TS, RepoTestCase
from gitseismo import symbols
from gitseismo.complexity import complexity_trend, file_complexity, indent_complexity
from gitseismo.config import Config


class OZ019Indent(unittest.TestCase):
    def test_four_spaces(self):
        r = indent_complexity("def f():\n    if x:\n        y()\n    z()\n")
        self.assertEqual((r["total"], r["max"], r["lines"]), (0 + 1 + 2 + 1, 2, 4))
        self.assertAlmostEqual(r["mean"], 1.0)

    def test_two_spaces_same_levels(self):
        r2 = indent_complexity("f()\n  if x\n    y()\n  z()\n")
        r4 = indent_complexity("f()\n    if x\n        y()\n    z()\n")
        self.assertEqual(r2["total"], r4["total"])
        self.assertEqual(r2["max"], 2)

    def test_tabs_and_spaces_mixed(self):
        tabs = indent_complexity("a\n\tb\n\t\tc\n")
        spaces = indent_complexity("a\n    b\n        c\n")
        self.assertEqual(tabs["total"], spaces["total"])
        mixed = indent_complexity("a\n\tb\n        c\n")
        self.assertEqual(mixed["max"], 2)

    def test_blank_and_comment_lines_skipped(self):
        text = "a\n\n        # deep comment\n    // c\n    -- sql\n    ; asm\n    * doc\nb\n"
        r = indent_complexity(text)
        self.assertEqual(r["lines"], 2)
        self.assertEqual(r["total"], 0)

    def test_empty(self):
        self.assertEqual(indent_complexity(""), {"total": 0, "mean": 0.0, "max": 0, "lines": 0})

    def test_file_complexity_binary_and_missing(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            b = os.path.join(d, "x.bin")
            with open(b, "wb") as fh:
                fh.write(b"\x00\x01\x02    abc")
            self.assertIsNone(file_complexity(b))
            self.assertIsNone(file_complexity(os.path.join(d, "nope")))
            t = os.path.join(d, "a.py")
            with open(t, "w") as fh:
                fh.write("a\n    b\n")
            self.assertEqual(file_complexity(t)["total"], 1)
            with mock.patch("gitseismo.complexity.MAX_BYTES", 3):
                self.assertIsNone(file_complexity(t))


class SymRepo(RepoTestCase):
    def put(self, rel, text, author="Alice", msg=None, email=None):
        """Overwrite ``rel`` with ``text`` and commit."""
        self.repo.n += 1
        full = os.path.join(self.repo.path, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        self.repo.git("add", "-A")
        ts = BASE_TS + self.repo.n * 100
        email = email or f"{author.lower()}@example.org"
        env = {"GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": author,
               "GIT_COMMITTER_EMAIL": email, "GIT_AUTHOR_DATE": f"@{ts} +0000", "GIT_COMMITTER_DATE": f"@{ts} +0000"}
        self.repo.git("commit", "-q", "-m", msg or f"c{self.repo.n}", env=env)

    def hist(self, path, **kw):
        return symbols.function_history(self.repo.path, path, Config(), **kw)

    def by_name(self, res):
        return {f["name"]: f for f in res["functions"]}

    def pair_set(self, res):
        return {(p["a"], p["b"]): p["shared"] for p in res["pairs"]}

    def lang_case(self, path, template, bodies, names, new_def=None):
        """template.format(a=..., b=..., c=...) with a version counter; commits: 3 changes touching a+b, 1 touching c."""
        versions = []
        for i in range(4):
            versions.append(template(i))
        for v in versions:
            self.put(path, v)
        res = self.hist(path)
        self.assertTrue(res["supported"])
        got = self.by_name(res)
        for n in names:
            self.assertIn(n, got, f"{n} missing in {sorted(got)}")
        return res, got


def py_src(i):
    return (
        "class Store:\n"
        "    def load(self):\n"
        f"        return {i}\n"
        "\n"
        "    def save(self):\n"
        f"        return {i}\n"
        "\n"
        "def helper():\n"
        f"    return {1 if i < 3 else 2}\n"
    )


class OZ017Languages(SymRepo):
    def test_python_names_and_pairs(self):
        for i in range(4):
            self.put("a/mod.py", py_src(i))
        res = self.hist("a/mod.py")
        self.assertEqual(res["language"], "python")
        got = self.by_name(res)
        self.assertEqual(got["save"]["revisions"], 4)  # created in c1 + 3 edits
        self.assertEqual(got["load"]["revisions"], 4)
        self.assertEqual(got["helper"]["revisions"], 2)  # created + one edit
        self.assertEqual(got["load"]["authors"], 1)
        self.assertGreater(got["load"]["churn"], 0)
        pairs = self.pair_set(res)
        self.assertEqual(pairs[("load", "save")], 3 + 1)

    def test_new_def_line_counts_but_not_function_above(self):
        self.put("m.py", "def one():\n    return 1\n")
        self.put("m.py", "def one():\n    return 1\n\ndef two():\n    return 2\n")
        got = self.by_name(self.hist("m.py"))
        self.assertEqual(got["one"]["revisions"], 1)  # only its creation
        self.assertEqual(got["two"]["revisions"], 1)

    def test_go(self):
        def src(i):
            return ("package main\n\ntype Server struct{}\n\n"
                    f"func (s *Server) Start() int {{\n\treturn {i}\n}}\n\n"
                    f"func Stop(x int) int {{\n\treturn {i}\n}}\n")
        for i in range(3):
            self.put("srv.go", src(i))
        got = self.by_name(self.hist("srv.go"))
        self.assertEqual(got["Start"]["revisions"], 3)
        self.assertEqual(got["Stop"]["revisions"], 3)
        self.assertIn(("Start", "Stop"), self.pair_set(self.hist("srv.go")))

    def test_java(self):
        def src(i):
            return ("public class Svc {\n    public int run(int a) {\n"
                    f"        return {i};\n    }}\n\n    private void stop() {{\n        int x = {i};\n    }}\n}}\n")
        for i in range(3):
            self.put("Svc.java", src(i))
        got = self.by_name(self.hist("Svc.java"))
        self.assertEqual(got["run"]["revisions"], 3)
        self.assertEqual(got["stop"]["revisions"], 3)

    def test_javascript(self):
        def src(i):
            return (f"function alpha(a) {{\n  return a + {i};\n}}\n\n"
                    f"const beta = (x) => {{\n  return x * {i};\n}};\n\n"
                    f"class Gamma {{\n  async run() {{\n    return {i};\n  }}\n}}\n")
        for i in range(3):
            self.put("app.js", src(i))
        res = self.hist("app.js")
        got = self.by_name(res)
        self.assertEqual(got["alpha"]["revisions"], 3)
        self.assertEqual(got["beta"]["revisions"], 3)
        self.assertEqual(got["Gamma"]["revisions"], 1)
        self.assertEqual(got["run"]["revisions"], 3)
        self.assertEqual(self.pair_set(res)[("alpha", "beta")], 3)

    def test_typescript(self):
        def src(i):
            return (f"export async function load(id: string): Promise<number> {{\n  return {i};\n}}\n\n"
                    f"export const save = async (v: number): Promise<void> => {{\n  console.log({i});\n}};\n")
        for i in range(3):
            self.put("src/io.ts", src(i))
        got = self.by_name(self.hist("src/io.ts"))
        self.assertEqual(got["load"]["revisions"], 3)
        self.assertEqual(got["save"]["revisions"], 3)

    def test_rust(self):
        def src(i):
            return (f"pub struct P;\n\nimpl P {{\n    pub fn go(&self) -> i32 {{\n        {i}\n    }}\n}}\n\n"
                    f"fn helper() -> i32 {{\n    {i}\n}}\n")
        for i in range(3):
            self.put("lib.rs", src(i))
        got = self.by_name(self.hist("lib.rs"))
        self.assertEqual(got["go"]["revisions"], 3)
        self.assertEqual(got["helper"]["revisions"], 3)

    def test_cpp(self):
        def src(i):
            return ("#include <vector>\n\nint Widget::draw(int n) {\n"
                    f"    int v = {i};\n    return v + n;\n}}\n\n"
                    f"void render(int k) {{\n    int w = {i};\n}}\n")
        for i in range(3):
            self.put("w.cpp", src(i))
        got = self.by_name(self.hist("w.cpp"))
        self.assertEqual(got["Widget::draw"]["revisions"], 3)
        self.assertEqual(got["render"]["revisions"], 3)

    def test_ruby_php_csharp(self):
        for i in range(2):
            self.put("a.rb", f"class A\n  def go\n    {i}\n  end\nend\n")
            self.put("b.php", f"<?php\nfunction run() {{\n    return {i};\n}}\n")
            self.put("c.cs", f"class C {{\n    public int Go(int a) {{\n        return {i};\n    }}\n}}\n")
        self.assertIn("go", self.by_name(self.hist("a.rb")))
        self.assertIn("run", self.by_name(self.hist("b.php")))
        self.assertIn("Go", self.by_name(self.hist("c.cs")))

    def test_unsupported_extension(self):
        self.put("notes.txt", "hello\n")
        self.put("notes.txt", "hello\nworld\n")
        res = self.hist("notes.txt")
        self.assertFalse(res["supported"])
        self.assertEqual((res["functions"], res["pairs"]), ([], []))

    def test_follow_rename(self):
        self.put("old.py", py_src(0))
        self.put("old.py", py_src(1))
        self.repo.git("mv", "old.py", "new.py")
        self.repo.git("commit", "-q", "-m", "rename")
        self.put("new.py", py_src(2))
        got = self.by_name(self.hist("new.py"))
        self.assertEqual(got["save"]["revisions"], 3)

    def test_bots_and_release_commits_skipped(self):
        self.put("m.py", "def f():\n    return 0\n")
        self.put("m.py", "def f():\n    return 1\n", author="dependabot[bot]", email="bot@x.dev")
        self.put("m.py", "def f():\n    return 2\n", msg="release 1.2.3")
        self.put("m.py", "def f():\n    return 3\n", author="Bob")
        f = self.by_name(self.hist("m.py"))["f"]
        self.assertEqual(f["revisions"], 2)
        self.assertEqual(f["authors"], 2)


class OZ017Timeout(SymRepo):
    def test_timeout_returns_partial_truncated(self):
        fd = symbols.FS
        text = (f"{symbols.RS}aaa{fd}Al{fd}al@x.dev{fd}100{fd}c1\n@@ -1,0 +2,1 @@ def foo(x):\n+x\n")
        with mock.patch.object(symbols, "_spawn_log", return_value=(text, True)):
            res = symbols.function_history(self.repo.path, "m.py", Config())
        self.assertTrue(res["truncated"])
        self.assertEqual(res["functions"][0]["name"], "foo")

    def test_real_kill_path(self):
        for i in range(3):
            self.put("m.py", py_src(i))
        res = symbols.function_history(self.repo.path, "m.py", Config(), timeout=0)
        self.assertTrue(res["supported"])
        self.assertIn(res["truncated"], (True, False))  # must return, never hang or raise


class OZ019Trend(SymRepo):
    def test_points_order_and_rename(self):
        body = "a\n"
        for i in range(8):
            body += "    " * (i % 3) + f"line{i}\n"
            self.put("t.py", body)
        res = complexity_trend(self.repo.path, "t.py", points=6)
        self.assertEqual(len(res), 6)
        self.assertEqual([r["ts"] for r in res], sorted(r["ts"] for r in res))
        self.assertEqual(res[-1]["total"], indent_complexity(body)["total"])
        self.repo.git("mv", "t.py", "u.py")
        self.repo.git("commit", "-q", "-m", "mv")
        res2 = complexity_trend(self.repo.path, "u.py", points=20)
        self.assertEqual(len(res2), 9)  # 8 versions + the rename commit
        self.assertEqual(complexity_trend(self.repo.path, "missing.py"), [])


if __name__ == "__main__":
    unittest.main()
