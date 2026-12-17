"""Extra coverage for behaviours the reviews found untested. Each test names its OZ id."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from gitseismo import agent
from gitseismo import analysis as A
from gitseismo.config import Config, ConfigError, DEFAULT_RELEASE_PATTERNS, PathFilter, load_config
from gitseismo.gitlog import changed_files, read_commits
from gitseismo.html import render_html
from gitseismo.model import build_model, cache_path, has_cache, load_model

from helpers import Repo, RepoTestCase, coupled_repo, rmtree_force, run_cli, run_cli_bytes

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
SRC = os.path.join(ROOT, "src")
POSIX = os.name != "nt"


def cfg(**kw):
    c = Config()
    c.min_revisions = kw.pop("min_revisions", 3)
    c.min_shared = kw.pop("min_shared", 2)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def tmpdir(testcase):
    d = tempfile.mkdtemp(prefix="gitseismo-test-")
    testcase.addCleanup(rmtree_force, d)
    return d


def fake_popen(**kw):
    """Replace only agent's view of subprocess, so git helpers elsewhere still run for real."""
    popen = mock.MagicMock(**kw)
    fake = types.SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE)
    return mock.patch.object(agent, "subprocess", fake), popen


def chdir(testcase, path):
    old = os.getcwd()
    os.chdir(path)
    testcase.addCleanup(os.chdir, old)


# ------------------------------------------------------------------ OZ-001

class GitlogExtraTests(RepoTestCase):
    """OZ-001"""

    def test_staged_rename_returns_old_and_new_path(self):
        """OZ-001: staged rename lists both the old and the new path."""
        r = self.repo
        r.commit(["a.py", "keep.py"])
        r.git("mv", "a.py", "b.py")
        self.assertEqual(sorted(changed_files(r.path, staged=True)), ["a.py", "b.py"])

    def test_name_reused_after_rename_is_a_different_file(self):
        """OZ-001: a.py renamed to b.py, then a new a.py: histories stay apart."""
        r = self.repo
        r.commit(["a.py"])
        r.git("mv", "a.py", "b.py")
        r.commit([])
        r.commit(["a.py"])
        m = build_model(r.path, cfg())
        self.assertEqual(m.files["b.py"].revisions, 2)
        self.assertEqual(m.files["a.py"].revisions, 1)

    @unittest.skipIf(not POSIX, "these characters are not valid in Windows file names")
    def test_z_parsing_survives_odd_path_characters(self):
        """OZ-001: -z parsing keeps tabs, quotes, newlines and non-ASCII intact."""
        names = ["tab\there.txt", 'quote"d.txt', "new\nline.txt", "ünï 日本.txt", "back\\slash.txt"]
        self.repo.commit(names)
        got = {f.path for f in read_commits(self.repo.path)[0].files}
        self.assertEqual(got, set(names))

    def test_topo_order_is_used_for_log(self):
        """OZ-001: history is read with --topo-order (rename following needs children first)."""
        with mock.patch("gitseismo.gitlog.run_git", return_value="") as rg, \
                mock.patch("gitseismo.gitlog.head_sha", return_value="abc"):
            read_commits(self.repo.path)
        self.assertIn("--topo-order", rg.call_args[0][0])


# ------------------------------------------------------------------ OZ-002

class ConfigExtraTests(RepoTestCase):
    """OZ-002"""

    def write_cfg(self, data, bom=False):
        raw = (data if isinstance(data, str) else json.dumps(data)).encode("utf-8")
        with open(os.path.join(self.repo.path, ".gitseismo.json"), "wb") as fh:
            fh.write((b"\xef\xbb\xbf" if bom else b"") + raw)

    def test_gitignore_trailing_slash(self):
        """OZ-002: 'logs/' means the directory at any depth; the file named logs stays."""
        f = PathFilter(["logs/"])
        self.assertTrue(f.ignored("logs/a.txt"))
        self.assertTrue(f.ignored("x/y/logs/a.txt"))
        self.assertFalse(f.ignored("logs"))
        self.assertFalse(f.ignored("catalogs/a.txt"))

    def test_gitignore_middle_slash_anchors(self):
        """OZ-002: a slash in the middle anchors the pattern to the root."""
        f = PathFilter(["src/gen"])
        self.assertTrue(f.ignored("src/gen/x.py"))
        self.assertFalse(f.ignored("lib/src/gen/x.py"))
        f = PathFilter(["src/gen/**"])
        self.assertTrue(f.ignored("src/gen/a/b/c.py"))
        self.assertFalse(f.ignored("lib/src/gen/x"))
        self.assertFalse(f.ignored("src/other/x"))

    def test_gitignore_no_slash_matches_any_depth(self):
        """OZ-002: '*.log' matches at every depth."""
        f = PathFilter(["*.log"])
        self.assertTrue(f.ignored("a.log"))
        self.assertTrue(f.ignored("x/y/a.log"))
        self.assertFalse(f.ignored("a.logx"))

    def test_out_of_range_values_are_errors(self):
        """OZ-002: values outside their range raise ConfigError."""
        for bad in ({"min_confidence": 2}, {"max_changeset": 1}, {"fail_confidence": -0.1},
                    {"min_revisions": 0}, {"half_life_days": 0}, {"max_commits": -1}):
            self.write_cfg(bad)
            with self.assertRaises(ConfigError, msg=str(bad)):
                load_config(self.repo.path)

    def test_bom_is_accepted(self):
        """OZ-002: a UTF-8 BOM in .gitseismo.json is tolerated."""
        self.write_cfg({"min_revisions": 9}, bom=True)
        self.assertEqual(load_config(self.repo.path).min_revisions, 9)

    def test_int_is_accepted_for_float_options(self):
        """OZ-002: min_confidence: 1 (an int) is fine."""
        self.write_cfg({"min_confidence": 1})
        self.assertEqual(load_config(self.repo.path).min_confidence, 1.0)


# ------------------------------------------------------------------ OZ-003

class ModelExtraTests(RepoTestCase):
    """OZ-003"""

    def test_shared_mailbox_is_not_merged(self):
        """OZ-003: one e-mail used by 3 different names stays 3 people."""
        r = self.repo
        for name in ("Anna Berg", "Boris Kuhn", "Carla Ito"):
            r.commit(["a.py"], author=name, email="shared@corp.io")
        m = build_model(r.path, cfg())
        self.assertEqual(set(m.authors), {"Anna Berg", "Boris Kuhn", "Carla Ito"})

    def test_two_spellings_of_one_person_merge(self):
        """OZ-003: 2 spellings with the same e-mail become one author."""
        r = self.repo
        r.commit(["a.py"], author="Dana Doe", email="dana@corp.io")
        r.commit(["a.py"], author="Dana Doe", email="dana@corp.io")
        r.commit(["a.py"], author="D. Doe", email="dana@corp.io")
        m = build_model(r.path, cfg())
        self.assertEqual(list(m.authors), ["Dana Doe"])
        self.assertEqual(m.authors["Dana Doe"].commits, 3)

    def test_cache_key_follows_mailmap(self):
        """OZ-003: editing .mailmap changes the cache key."""
        r = self.repo
        r.commit(["a.py"])
        c = cfg()
        k0 = cache_path(r.path, c)
        write_text(os.path.join(r.path, ".mailmap"), "Alice <alice@example.org>\n")
        k1 = cache_path(r.path, c)
        self.assertNotEqual(k0, k1)
        write_text(os.path.join(r.path, ".mailmap"), "Alicia <alice@example.org>\n")
        self.assertNotEqual(k1, cache_path(r.path, c))

    def test_cache_key_follows_config_and_head(self):
        """OZ-003: HEAD and config are part of the cache key."""
        r = self.repo
        r.commit(["a.py"])
        base = cache_path(r.path, cfg())
        self.assertNotEqual(base, cache_path(r.path, cfg(min_revisions=9)))
        r.commit(["a.py"])
        self.assertNotEqual(base, cache_path(r.path, cfg()))

    def test_has_cache(self):
        """OZ-003: has_cache is False before the first load and True after."""
        r = self.repo
        r.commit(["a.py"])
        c = cfg()
        self.assertFalse(has_cache(r.path, c))
        load_model(r.path, c)
        self.assertTrue(has_cache(r.path, c))

    def test_cache_write_leaves_no_temp_files(self):
        """OZ-003: the atomic write leaves only the model file."""
        r = self.repo
        r.commit(["a.py"])
        c = cfg()
        load_model(r.path, c)
        names = os.listdir(os.path.dirname(cache_path(r.path, c)))
        self.assertEqual([n for n in names if n.startswith(".tmp-")], [])


# ------------------------------------------------------------------ OZ-005

class CouplingHeuristicTests(unittest.TestCase):
    """OZ-005"""

    def setUp(self):
        self.rx = [re.compile(p, re.I) for p in DEFAULT_RELEASE_PATTERNS]

    def is_release(self, subject):
        return any(r.search(subject) for r in self.rx)

    def test_release_subjects_are_skipped(self):
        """OZ-005: version chores are not coupling evidence."""
        for s in ["release: v3.5.47", "chore(release): 1.2.0", "chore(misc): publish 10.1.3",
                  "Release 4.0", "v2.0.0-rc.1", "1.2.3", "chore: bump version to 2.1.0"]:
            self.assertTrue(self.is_release(s), s)

    def test_normal_subjects_are_kept(self):
        """OZ-005: ordinary commits that merely start with release-like words stay."""
        for s in ["Release lock in parser", "Publish events to queue", "chore(deps): bump glob from 1.0 to 2.0",
                  "Version the API", "fix: release the file handle"]:
            self.assertFalse(self.is_release(s), s)

    def test_is_test_path(self):
        """OZ-005: test file heuristic."""
        for p in ["OrderTest.java", "foo_test.go", "a.spec.ts", "tests/x.py", "src/__tests__/a.js",
                  "test_models.py", "conftest.py"]:
            self.assertTrue(A.is_test_path(p), p)
        for p in ["latest.py", "contest.py", "src/attest.py", "protest/x.py", "main.py"]:
            self.assertFalse(A.is_test_path(p), p)


# ------------------------------------------------------------------ OZ-007 / OZ-008

class TerminalExtraTests(RepoTestCase):
    """OZ-007"""

    def test_shallow_clone_warning(self):
        """OZ-007: a --depth 2 clone makes the summary warn."""
        r = self.repo
        for _ in range(4):
            r.commit(["a.py", "b.py"])
        dest = os.path.join(tmpdir(self), "shallow")
        url = "file://" + r.path.replace(os.sep, "/") if POSIX else "file:///" + r.path.replace(os.sep, "/")
        subprocess.run(["git", "clone", "-q", "--depth", "2", url, dest], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        code, out, err = run_cli("summary", "-C", dest, "--color", "never")
        self.assertEqual(code, 0, err)
        self.assertIn("shallow clone", out)

    def test_singular_and_plural_counts(self):
        """OZ-007: 1 bot commit / 1 author / 1 file read naturally; 2 stay plural."""
        from gitseismo import text as T
        from gitseismo.model import Model

        def render(n_bots, n):
            fake = {"commits": n, "bot_commits_skipped": n_bots, "authors": n, "active_authors": n,
                    "files": n, "loc": n, "first_ts": 0, "last_ts": 0, "truncated": False,
                    "truck_factor": 1, "key_people": []}
            with mock.patch.object(T.A, "summary", return_value=fake), \
                    mock.patch.object(T, "model_warnings", return_value=[]), \
                    mock.patch.object(T, "render_hotspots", return_value=""), \
                    mock.patch.object(T, "render_coupling", return_value=""), \
                    mock.patch.object(T, "render_owners", return_value=""):
                return T.render_summary(mock.MagicMock(spec=Model, root="/x/r"), Config(), T.Style(False))
        one = render(1, 1)
        self.assertIn("1 bot commit ignored", one)
        for bad in ("1 bot commits", "1 commits", "1 authors", "1 files", "1 lines"):
            self.assertNotIn(bad, one)
        self.assertIn("1 commit · 1 author (1 active) · 1 file · 1 line", one)
        two = render(2, 2)
        self.assertIn("2 bot commits ignored", two)
        self.assertIn("2 commits · 2 authors", two)

    def test_since_with_no_commits_warns(self):
        """OZ-007: --since after the last commit prints a warning."""
        self.repo.commit(["a.py"])
        code, out, err = run_cli("summary", "-C", self.repo.path, "--since", "2099-01-01", "--color", "never")
        self.assertEqual(code, 0, err)
        self.assertIn("no commits matched --since", out)

    def test_top_zero_is_an_argparse_error(self):
        """OZ-007: --top 0 exits through argparse (SystemExit 2)."""
        self.repo.commit(["a.py"])
        for argv in (["hotspots", "--top", "0"], ["summary", "--top", "-3"], ["owners", "--depth", "0"]):
            with self.assertRaises(SystemExit) as cm:
                run_cli(*argv, "-C", self.repo.path)
            self.assertEqual(cm.exception.code, 2, argv)

    def test_repo_path_that_is_a_file_is_exit_2(self):
        """OZ-007: -C pointing at a file is a clean error."""
        self.repo.commit(["a.py"])
        code, _, err = run_cli("-C", os.path.join(self.repo.path, "a.py"))
        self.assertEqual(code, 2)
        self.assertIn("gitseismo:", err)
        self.assertNotIn("Traceback", err)

    @unittest.skipIf(not POSIX, "control characters cannot be used in Windows file names")
    def test_terminal_output_strips_control_characters(self):
        """OZ-007: escape sequences in file names never reach the terminal."""
        evil = "x\x1b[31mred\x07.txt"
        for _ in range(4):
            self.repo.commit([evil, "b.py"])
        for argv in (["hotspots"], ["coupling"], ["summary"]):
            code, out, err = run_cli(*argv, "-C", self.repo.path, "--color", "never")
            self.assertEqual(code, 0, err)
            self.assertNotIn("\x1b", out, argv)
            self.assertNotIn("\x07", out, argv)


class HtmlExtraTests(RepoTestCase):
    """OZ-008"""

    def test_report_json_has_warnings(self):
        """OZ-008: the report JSON carries a warnings list."""
        self.repo.commit(["a.py"])
        out = os.path.join(self.repo.path, "r.json")
        run_cli("report", "-C", self.repo.path, "-o", out, "--json")
        with open(out, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["warnings"], [])
        run_cli("report", "-C", self.repo.path, "-o", out, "--json", "--since", "2099-01-01")
        with open(out, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertTrue(any("--since" in w for w in data["warnings"]), data["warnings"])

    def test_placeholder_text_in_folder_name_does_not_break_page(self):
        """OZ-008: a repository folder called __DATA__ __TITLE__ cannot corrupt the HTML."""
        repo = Repo(prefix="__DATA__-__TITLE__-")
        self.addCleanup(repo.cleanup)
        repo.commit(["a.py", "b.py"])
        html = render_html(build_model(repo.path, Config()), Config())
        name = os.path.basename(repo.path)
        self.assertIn(f"<title>gitseismo · {name}</title>", html)
        self.assertEqual(html.count('<script id="gitseismo-data"'), 1)
        script = html.split('<script id="gitseismo-data" type="application/json">', 1)[1].split("</script>", 1)[0]
        self.assertEqual(json.loads(script)["name"], name)
        self.assertNotIn("__DATA__</script>", html)

    def test_report_makes_no_external_requests(self):
        """OZ-008: nothing in the page loads a remote resource."""
        self.repo.commit(["a.py", "b.py"])
        html = render_html(build_model(self.repo.path, Config()), Config())
        for needle in ('src="http', "src='http", 'href="http://', "@import", "url(http", "fetch(",
                       "XMLHttpRequest", "WebSocket", "sendBeacon"):
            self.assertNotIn(needle, html, needle)
        for tag in re.findall(r"<(?:script|link|img|iframe)\b[^>]*>", html):
            self.assertNotRegex(tag, r"(?:src|href)=[\"']?(?:https?:)?//", tag)


# ------------------------------------------------------------------ OZ-009

class CheckExtraTests(RepoTestCase):
    """OZ-009"""

    def test_relative_paths_resolve_against_dash_c(self):
        """OZ-009: with cwd elsewhere, `check src/schema.sql -C repo` uses the repo as base."""
        coupled_repo(self.repo)
        parent, name = os.path.split(self.repo.path)
        chdir(self, parent)
        code, out, err = run_cli("check", os.path.join("src", "schema.sql"), "-C", name, "--fail", "--color", "never")
        self.assertEqual(code, 1, err)
        self.assertIn("src/models.py", out)

    def test_path_outside_repo_is_exit_2(self):
        """OZ-009: a file outside the repository is an error, not a pass."""
        coupled_repo(self.repo)
        other = tmpdir(self)
        code, _, err = run_cli("check", os.path.join(other, "x.py"), "-C", self.repo.path)
        self.assertEqual(code, 2)
        self.assertIn("not inside", err)

    def test_unknown_base_is_exit_2(self):
        """OZ-009: a typo in --base is an error."""
        coupled_repo(self.repo)
        code, _, err = run_cli("check", "--base", "no-such-ref", "-C", self.repo.path)
        self.assertEqual(code, 2)
        self.assertIn("no-such-ref", err)

    def test_fail_open_turns_broken_config_into_exit_0(self):
        """OZ-009: --fail-open maps errors to 0 (and still prints a warning); without it the exit is 2."""
        coupled_repo(self.repo)
        write_text(os.path.join(self.repo.path, ".gitseismo.json"), "{broken")
        args = ("check", "--staged", "--fail", "-C", self.repo.path)
        code, _, err = run_cli(*args, "--fail-open")
        self.assertEqual(code, 0)
        self.assertIn("warning", err)
        self.assertEqual(run_cli(*args)[0], 2)

    def test_fail_open_also_covers_unexpected_errors(self):
        """OZ-009: even an unexpected exception exits 0 under --fail-open."""
        coupled_repo(self.repo)
        with mock.patch("gitseismo.cli.load_model", side_effect=RuntimeError("boom")):
            code, _, err = run_cli("check", "--fail", "--fail-open", "-C", self.repo.path)
        self.assertEqual(code, 0)
        self.assertIn("boom", err)

    def test_fail_open_keeps_exit_1_for_a_strong_miss(self):
        """OZ-009: --fail-open does not hide a real finding."""
        coupled_repo(self.repo)
        code, _, _ = run_cli("check", os.path.join(self.repo.path, "src", "schema.sql"), "-C", self.repo.path,
                             "--fail", "--fail-open")
        self.assertEqual(code, 1)

    def test_github_workspace_prefix(self):
        """OZ-009: a checkout in a sub-folder gets that folder as annotation path prefix."""
        coupled_repo(self.repo)
        r = self.repo.path
        sub = os.path.basename(os.path.realpath(r))
        args = ("check", os.path.join(r, "src", "schema.sql"), "-C", r, "--format", "github")
        with mock.patch.dict(os.environ, {"GITHUB_WORKSPACE": os.path.dirname(os.path.realpath(r))}):
            _, out, _ = run_cli(*args)
        self.assertIn(f"file={sub}/src/schema.sql", out)
        with mock.patch.dict(os.environ, {"GITHUB_WORKSPACE": os.path.realpath(r)}):
            _, out, _ = run_cli(*args)
        self.assertIn("::warning file=src/schema.sql", out)
        self.assertNotIn(f"file={sub}/", out)
        with mock.patch.dict(os.environ, {"GITHUB_WORKSPACE": tmpdir(self)}):  # unrelated workspace
            _, out, _ = run_cli(*args)
        self.assertIn("::warning file=src/schema.sql", out)

    @unittest.skipIf(not POSIX, "newlines, ':' and '|' are not valid in Windows file names")
    def test_hostile_file_names_cannot_inject(self):
        """OZ-009: newline, '::', ',', '|' and backtick in names stay inside their field."""
        r = self.repo
        hostile = "a\n::error::pwn,b|c`d::e.sql"
        for _ in range(12):
            r.commit([hostile, "plain.py"])
        for _ in range(3):
            r.commit(["other.txt"], author="Bob")
        for staged, missing in ((hostile, "plain.py"), ("plain.py", hostile)):
            r.git("reset", "-q")
            r.write(staged, "edit\n")
            r.git("add", "--", staged)
            code, out, err = run_cli("check", "--staged", "-C", r.path, "--format", "github", "--fail")
            self.assertEqual(code, 1, err)
            annotations = [ln for ln in out.split("\n") if ln.startswith("::")]
            self.assertEqual(len(annotations), 1, out)
            self.assertTrue(annotations[0].startswith("::error file="), annotations[0])
            self.assertFalse(any(ln.startswith("::error::pwn") for ln in out.split("\n")), out)
            rows = [ln for ln in out.split("\n") if ln.startswith("|")]
            self.assertEqual(len(rows), 3, out)  # header, separator, exactly one data row
            self.assertEqual(rows[2].count("`"), 4, rows[2])
            code, md, _ = run_cli("check", "--staged", "-C", r.path, "--format", "markdown")
            self.assertEqual(len([ln for ln in md.split("\n") if ln.startswith("|")]), 3, md)
        self.assertIn("%0A", annotations[0])  # the newline of the name was escaped


# ------------------------------------------------------------------ OZ-010

def _hook_payload(repo, **kw):
    base = {"session_id": "s1", "cwd": repo.path, "hook_event_name": "PostToolUse", "tool_name": "Edit",
            "tool_input": {"file_path": os.path.join(repo.path, "src", "schema.sql")}}
    base.update(kw)
    return base


class HookExtraTests(RepoTestCase):
    """OZ-010"""

    def test_stop_is_silent_when_session_made_no_edits(self):
        """OZ-010: a dirty tree the session never touched does not block."""
        coupled_repo(self.repo)
        self.repo.write("src/schema.sql", "user edit\n")  # the user's own change
        stop = {"session_id": "s1", "cwd": self.repo.path, "stop_hook_active": False}
        self.assertEqual(run_cli("hook", "claude-stop", stdin=json.dumps(stop))[1], "")
        # edits of another session do not count either
        run_cli("hook", "claude-post", stdin=json.dumps(_hook_payload(self.repo, session_id="other")))
        self.assertEqual(run_cli("hook", "claude-stop", stdin=json.dumps(stop))[1], "")

    def test_stop_without_session_id_is_silent(self):
        """OZ-010: no session id means nothing to attribute: stay quiet, exit 0."""
        coupled_repo(self.repo)
        self.repo.write("src/schema.sql", "x\n")
        code, out, _ = run_cli("hook", "claude-stop", stdin=json.dumps({"cwd": self.repo.path}))
        self.assertEqual((code, out), (0, ""))

    @unittest.skipIf(not POSIX, "non-ASCII file names are unreliable on some Windows setups")
    def test_stdin_is_read_as_utf8_bytes(self):
        """OZ-010: non-ASCII paths arrive intact even if the text codec of stdin is wrong."""
        r = self.repo
        for _ in range(12):
            r.commit(["src/schéma.sql", "src/modèls.py"])
        payload = _hook_payload(r, tool_input={"file_path": os.path.join(r.path, "src", "schéma.sql")})
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        code, out, _ = run_cli_bytes("hook", "claude-post", stdin_bytes=raw)
        self.assertEqual(code, 0)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("src/modèls.py", ctx)
        out.encode("ascii")  # the answer itself is ASCII-only JSON

    def test_invalid_utf8_bytes_do_not_crash(self):
        """OZ-010: a stray invalid byte is replaced; the hook still works and exits 0."""
        coupled_repo(self.repo)
        raw = json.dumps(_hook_payload(self.repo, junk="@@")).encode("utf-8").replace(b"@@", b"\xff\xfe")
        code, out, _ = run_cli_bytes("hook", "claude-post", stdin_bytes=raw)
        self.assertEqual(code, 0)
        self.assertIn("src/models.py", out)
        self.assertEqual(run_cli_bytes("hook", "claude-post", stdin_bytes=b"\xff\xfe\x00")[:2], (0, ""))

    def test_big_cold_repo_builds_in_background_and_returns_none(self):
        """OZ-010: above HOOK_INLINE_BUILD_COMMITS and without cache: spawn once, return None."""
        coupled_repo(self.repo, 3)
        c = Config()
        patcher, popen = fake_popen()
        with mock.patch.object(agent, "HOOK_INLINE_BUILD_COMMITS", 1), patcher:
            self.assertIsNone(agent._hook_model(self.repo.path, c))
            self.assertEqual(popen.call_count, 1)
            self.assertIn("cache", popen.call_args[0][0])
            self.assertIn("--release-lock", popen.call_args[0][0])
            lock = os.path.join(agent.git_dir(self.repo.path), "gitseismo", "build.lock")
            self.assertTrue(os.path.isfile(lock))
            # a build is "running": a second hook does not start another one
            self.assertIsNone(agent._hook_model(self.repo.path, c))
            self.assertEqual(popen.call_count, 1)
        self.assertFalse(has_cache(self.repo.path, c))  # nobody waited for the analysis

    def test_failed_spawn_releases_the_lock(self):
        """OZ-010: if the background process cannot start, the next hook may try again."""
        coupled_repo(self.repo, 3)
        patcher, _ = fake_popen(side_effect=OSError("no exec"))
        with patcher:
            self.assertFalse(agent.start_background_build(self.repo.path))
        lock = os.path.join(agent.git_dir(self.repo.path), "gitseismo", "build.lock")
        self.assertFalse(os.path.exists(lock))

    def test_hooks_do_not_wait_on_cold_big_repo(self):
        """OZ-010: PostToolUse and Stop just return nothing while the build runs."""
        coupled_repo(self.repo)
        post = json.dumps(_hook_payload(self.repo))
        patcher, popen = fake_popen()
        with mock.patch.object(agent, "HOOK_INLINE_BUILD_COMMITS", 1), patcher:
            self.assertEqual(run_cli("hook", "claude-post", stdin=post)[:2], (0, ""))
            self.repo.write("src/schema.sql", "x\n")
            stop = {"session_id": "s1", "cwd": self.repo.path, "stop_hook_active": False}
            self.assertEqual(run_cli("hook", "claude-stop", stdin=json.dumps(stop))[:2], (0, ""))
            self.assertEqual(popen.call_count, 1)

    def test_warm_cache_is_used_even_for_a_big_repo(self):
        """OZ-010: with a cache the hook answers at once."""
        coupled_repo(self.repo)
        c = load_config(self.repo.path)
        load_model(self.repo.path, c)
        patcher, popen = fake_popen()
        with mock.patch.object(agent, "HOOK_INLINE_BUILD_COMMITS", 1), patcher:
            self.assertIsNotNone(agent._hook_model(self.repo.path, c))
            self.assertEqual(popen.call_count, 0)

    def test_first_time_is_true_once_under_parallel_calls(self):
        """OZ-010: 16 parallel hooks, one key: exactly one of them is first."""
        folder = tmpdir(self)
        session = agent._Session(folder)
        barrier = threading.Barrier(16)
        results = []

        def work():
            barrier.wait()
            results.append(session.first_time("post:src/a.py"))

        threads = [threading.Thread(target=work) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)
        self.assertEqual(len(results), 16)
        self.assertTrue(session.first_time("another key"))


# ------------------------------------------------------------------ OZ-011

class ContextExtraTests(RepoTestCase):
    """OZ-011"""

    BLOCK = f"{agent.CONTEXT_START}\nnew\n{agent.CONTEXT_END}\n"

    def damaged(self):
        s, e = agent.CONTEXT_START, agent.CONTEXT_END
        return {
            "reversed": f"# Mine\n{e}\ntext\n{s}\n",
            "only start": f"# Mine\n{s}\nuser text\n",
            "only end": f"# Mine\nuser text\n{e}\n",
            "duplicate": f"{s}\na\n{e}\n{s}\nb\n{e}\n",
            "two starts": f"{s}\n{s}\nx\n{e}\n",
        }

    def test_damaged_markers_raise_and_keep_the_file(self):
        """OZ-011: reversed, single or repeated markers: ValueError, file byte-identical."""
        for label, text in self.damaged().items():
            path = os.path.join(self.repo.path, "AGENTS.md")
            write_text(path, text)
            before = read_bytes(path)
            with self.assertRaises(ValueError, msg=label):
                agent.write_context(path, self.BLOCK)
            self.assertEqual(read_bytes(path), before, label)
            self.assertEqual([n for n in os.listdir(self.repo.path) if n.startswith(".gitseismo-")], [], label)

    def test_cli_reports_damaged_markers_cleanly(self):
        """OZ-011: `context --write` on a damaged file ends with a clean error and an untouched file."""
        coupled_repo(self.repo)
        path = os.path.join(self.repo.path, "AGENTS.md")
        write_text(path, f"# Mine\n{agent.CONTEXT_START}\nuser text\n")
        before = read_bytes(path)
        try:
            code, _, err = run_cli("context", "-C", self.repo.path, "--write", path)
        except ValueError as exc:  # src bug: cli.main lets the ValueError escape as a traceback
            self.fail(f"ValueError escaped from main(): {exc}")
        self.assertNotEqual(code, 0)
        self.assertIn("gitseismo:", err)
        self.assertEqual(read_bytes(path), before)

    def test_non_utf8_file_is_left_alone(self):
        """OZ-011: a file that is not UTF-8 is not rewritten."""
        path = os.path.join(self.repo.path, "AGENTS.md")
        with open(path, "wb") as fh:
            fh.write(b"caf\xe9\n")
        with self.assertRaises(ValueError):
            agent.write_context(path, self.BLOCK)
        self.assertEqual(read_bytes(path), b"caf\xe9\n")

    def test_block_replaced_in_place_and_user_text_kept(self):
        """OZ-011: a valid block is replaced; text before and after survives; second run is a no-op."""
        path = os.path.join(self.repo.path, "AGENTS.md")
        write_text(path, f"top\n{agent.CONTEXT_START}\nold\n{agent.CONTEXT_END}\nbottom\n")
        self.assertTrue(agent.write_context(path, self.BLOCK))
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertEqual(text, f"top\n{self.BLOCK}bottom\n")
        self.assertFalse(agent.write_context(path, self.BLOCK))


# ------------------------------------------------------------------ OZ-012

def _hook_env():
    return {"PYTHONPATH": SRC, "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")}


class InstallExtraTests(RepoTestCase):
    """OZ-012"""

    def claude_path(self, name="settings.json"):
        return os.path.join(self.repo.path, ".claude", name)

    # --- git hook behaviour in a real commit
    @unittest.skipIf(not POSIX, "shell hooks are exercised on Windows in CI only")
    def test_git_hook_exit_contract(self):
        """OZ-012: broken config does not block a commit; a strong missing companion does."""
        coupled_repo(self.repo)
        r = self.repo.path
        self.assertEqual(run_cli("install", "git", "-C", r)[0], 0)
        cfg_path = os.path.join(r, ".gitseismo.json")
        write_text(cfg_path, "{broken")
        self.repo.write("notes.txt", "x\n")
        self.repo.git("add", "-A")
        res = self.repo.git("commit", "-m", "broken config", env=_hook_env(), check=False)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        os.remove(cfg_path)
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "remove broken config", env=_hook_env(), check=False)
        self.repo.write("src/schema.sql", "y\n")
        self.repo.git("add", "-A")
        res = self.repo.git("commit", "-m", "strong miss", env=_hook_env(), check=False)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(b"src/models.py", res.stdout + res.stderr)

    @unittest.skipIf(not POSIX, "shell hooks are exercised on Windows in CI only")
    def test_git_hook_passes_when_gitseismo_is_unavailable(self):
        """OZ-012: no gitseismo on PATH and no importable module: the commit goes through."""
        coupled_repo(self.repo)
        self.assertEqual(run_cli("install", "git", "-C", self.repo.path)[0], 0)
        self.repo.write("src/schema.sql", "x\n")
        self.repo.git("add", "-A")
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": ""}
        res = self.repo.git("commit", "-m", "no tool", env=env, check=False)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    # --- hooks folder resolution
    @unittest.skipIf(not POSIX, "worktree paths are compared with POSIX semantics")
    def test_worktree_install_writes_common_hooks(self):
        """OZ-012: installing from a linked worktree writes to the main repository's hooks."""
        self.repo.commit(["a.py"])
        wt = os.path.join(tmpdir(self), "wt")
        self.repo.git("worktree", "add", "-q", wt, "-b", "side")
        code, out, err = run_cli("install", "git", "-C", wt)
        self.assertEqual(code, 0, err)
        main_hook = os.path.join(self.repo.path, ".git", "hooks", "pre-commit")
        self.assertTrue(os.path.isfile(main_hook))
        self.assertFalse(os.path.exists(os.path.join(wt, ".git", "hooks")))
        self.assertEqual(os.path.realpath(main_hook), os.path.realpath(out.split("(", 1)[1].split(")")[0]))
        code, out, _ = run_cli("uninstall", "git", "-C", wt)
        self.assertFalse(os.path.exists(main_hook))

    @unittest.skipIf(not POSIX, "HOME based expansion is POSIX only")
    def test_tilde_hooks_path_is_expanded(self):
        """OZ-012: core.hooksPath starting with ~ resolves through HOME."""
        home = tmpdir(self)
        with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            self.repo.git("config", "core.hooksPath", "~/my-hooks")
            code, _, err = run_cli("install", "git", "-C", self.repo.path)
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isfile(os.path.join(home, "my-hooks", "pre-commit")))
        self.assertFalse(os.path.exists(os.path.join(self.repo.path, "~")))
        self.assertIn("outside this repository", err)  # warning reaches stderr

    def test_install_all_prints_hookspath_warning(self):
        """OZ-012: `install all` shows the shared-hooksPath warning on stderr."""
        outside = tmpdir(self)
        self.repo.git("config", "core.hooksPath", outside)
        code, out, err = run_cli("install", "all", "-C", self.repo.path)
        self.assertEqual(code, 0, err)
        self.assertIn("warning", err)
        self.assertIn("outside this repository", err)
        self.assertIn("claude:", out)
        self.assertIn("git:", out)

    # --- foreign hooks
    def foreign_hook(self, text="#!/bin/sh\n# runs gitseismo-like checks of mine\necho mine\n"):
        path = os.path.join(self.repo.path, ".git", "hooks", "pre-commit")
        write_text(path, text)
        return path, text

    def test_foreign_hook_mentioning_gitseismo_is_not_overwritten(self):
        """OZ-012: a hook that merely contains the word 'gitseismo' is still foreign."""
        path, text = self.foreign_hook()
        code, _, err = run_cli("install", "git", "-C", self.repo.path)
        self.assertEqual(code, 1)
        self.assertIn("--force", err)
        self.assertEqual(read_bytes(path), text.encode())
        self.assertEqual(run_cli("uninstall", "git", "-C", self.repo.path)[0], 0)
        self.assertEqual(read_bytes(path), text.encode())  # uninstall leaves foreign hooks alone too

    def test_uninstall_git_messages_are_truthful(self):
        """OZ-012: foreign hook -> 'left alone'; no hook -> 'not installed'; ours -> removed."""
        code, out, _ = run_cli("uninstall", "git", "-C", self.repo.path)
        self.assertEqual(code, 0)
        self.assertIn("git: not installed", out)
        path, text = self.foreign_hook()
        code, out, _ = run_cli("uninstall", "git", "-C", self.repo.path)
        self.assertEqual(code, 0)
        self.assertIn("left alone", out)
        self.assertIn("was not installed by gitseismo", out)
        self.assertNotIn("already up to date", out)
        self.assertEqual(read_bytes(path), text.encode())
        os.remove(path)
        self.assertEqual(run_cli("install", "git", "-C", self.repo.path)[0], 0)
        code, out, _ = run_cli("uninstall", "git", "-C", self.repo.path)
        self.assertIn("removed", out)

    def test_force_makes_a_backup_and_never_reuses_names(self):
        """OZ-012: --force saves the old hook first; a second backup gets a new name."""
        path, text = self.foreign_hook()
        code, _, err = run_cli("install", "git", "-C", self.repo.path, "--force")
        self.assertEqual(code, 0, err)
        self.assertIn("backed up", err)
        backup = os.path.join(os.path.dirname(path), agent.BACKUP_NAME)
        self.assertEqual(read_bytes(backup), text.encode())
        run_cli("uninstall", "git", "-C", self.repo.path)
        text2 = "#!/bin/sh\necho second\n"
        write_text(path, text2)
        self.assertEqual(run_cli("install", "git", "-C", self.repo.path, "--force")[0], 0)
        self.assertEqual(read_bytes(backup), text.encode())  # first backup untouched
        self.assertEqual(read_bytes(backup + ".2"), text2.encode())

    # --- Claude settings
    def test_local_install_adds_exclude_entry_once(self):
        """OZ-012: install --local lists settings.local.json in .git/info/exclude exactly once."""
        for _ in range(3):
            self.assertEqual(run_cli("install", "claude", "--local", "-C", self.repo.path)[0], 0)
        exclude = os.path.join(self.repo.path, ".git", "info", "exclude")
        with open(exclude, encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh.read().splitlines()]
        self.assertEqual(lines.count("/.claude/settings.local.json"), 1)
        self.assertNotIn("?? .claude", self.repo.git("status", "--porcelain").stdout.decode())

    def test_uninstall_removes_empty_file_and_empty_folder(self):
        """OZ-012: uninstall leaves no empty settings file or empty .claude/."""
        for local, name in ((False, "settings.json"), (True, "settings.local.json")):
            args = ["-C", self.repo.path] + (["--local"] if local else [])
            run_cli("install", "claude", *args)
            self.assertTrue(os.path.isfile(self.claude_path(name)))
            code, out, _ = run_cli("uninstall", "claude", *args)
            self.assertEqual(code, 0)
            self.assertFalse(os.path.exists(self.claude_path(name)), name)
            self.assertFalse(os.path.exists(os.path.join(self.repo.path, ".claude")), name)

    def test_uninstall_keeps_folder_with_other_files(self):
        """OZ-012: other files keep .claude/ alive."""
        write_text(self.claude_path("notes.txt"), "mine")
        run_cli("install", "claude", "-C", self.repo.path)
        run_cli("uninstall", "claude", "-C", self.repo.path)
        self.assertFalse(os.path.exists(self.claude_path()))
        self.assertTrue(os.path.isfile(self.claude_path("notes.txt")))

    def test_event_value_that_is_not_a_list_is_an_error(self):
        """OZ-012: hooks.Stop = "oops" -> exit 1 and the file is not touched."""
        for bad in ('{"hooks": {"Stop": "oops"}}', '{"hooks": {"PostToolUse": {"a": 1}}}', '{"hooks": []}'):
            write_text(self.claude_path(), bad)
            code, _, err = run_cli("install", "claude", "-C", self.repo.path)
            self.assertEqual(code, 1, bad)
            self.assertIn("gitseismo:", err)
            self.assertEqual(read_bytes(self.claude_path()), bad.encode(), bad)

    def test_settings_with_bom_is_read(self):
        """OZ-012: a settings.json saved with a BOM is merged, not rejected."""
        os.makedirs(os.path.dirname(self.claude_path()))
        with open(self.claude_path(), "wb") as fh:
            fh.write(b"\xef\xbb\xbf" + json.dumps({"permissions": {"allow": ["Bash(ls)"]}}).encode())
        code, _, err = run_cli("install", "claude", "-C", self.repo.path)
        self.assertEqual(code, 0, err)
        with open(self.claude_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["permissions"], {"allow": ["Bash(ls)"]})
        self.assertIn("Stop", data["hooks"])


# ------------------------------------------------------------------ OZ-013 / OZ-014

def _read(rel):
    path = os.path.join(ROOT, *rel.split("/"))
    if not os.path.isfile(path):
        raise unittest.SkipTest(f"{rel} is not part of this checkout")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _strip_comments(text):
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


class PackagingStructureTests(unittest.TestCase):
    """OZ-013 / OZ-014: plain-text structure checks (no YAML library needed)."""

    def test_pre_commit_hooks_file(self):
        """OZ-013: every hook entry has --fail-open and minimum_pre_commit_version."""
        text = _strip_comments(_read(".pre-commit-hooks.yaml"))
        blocks = [b for b in re.split(r"(?m)^- id:", text) if b.strip()]
        self.assertGreaterEqual(len(blocks), 2)
        for block in blocks:
            entry = re.search(r"(?m)^\s*entry:\s*(.+)$", block)
            self.assertIsNotNone(entry, block)
            self.assertIn("--fail-open", entry.group(1))
            self.assertIn("gitseismo check --staged", entry.group(1))
            self.assertRegex(block, r"(?m)^\s*minimum_pre_commit_version:\s*\S+")
            self.assertRegex(block, r"(?m)^\s*language:\s*python\s*$")
            self.assertRegex(block, r"(?m)^\s*pass_filenames:\s*false\s*$")

    def test_action_does_not_change_callers_python(self):
        """OZ-013: action.yml has no setup-python and builds an isolated venv."""
        text = _strip_comments(_read("action.yml"))
        self.assertNotIn("setup-python", text)
        self.assertIn("using: composite", text)
        self.assertIn("-m venv", text)
        self.assertIn("RUNNER_TEMP", text)

    def test_action_base_selection_and_subfolder(self):
        """OZ-013: base order is input, pull request base, push 'before'; path input supported."""
        text = _strip_comments(_read("action.yml"))
        self.assertLess(text.index("INPUT_BASE"), text.index("PR_BASE_SHA"))
        self.assertIn("github.event.before", text)
        self.assertIn("github.event.pull_request.base.sha", text)
        self.assertIn('cd "$INPUT_PATH"', text)
        self.assertIn("--format github", text)

    def test_ci_matrix(self):
        """OZ-014: 3 operating systems x Python 3.9 and 3.13."""
        text = _read(".github/workflows/ci.yml")
        for needle in ("ubuntu-latest", "macos-latest", "windows-latest", '"3.9"', '"3.13"'):
            self.assertIn(needle, text)

    def test_packaging(self):
        """OZ-014: zero dependencies, Python >= 3.9, console script."""
        text = _read("pyproject.toml")
        self.assertRegex(text, r"(?m)^dependencies\s*=\s*\[\s*\]")
        self.assertRegex(text, r'requires-python\s*=\s*">=3\.9"')
        self.assertIn("gitseismo", text.split("[project.scripts]", 1)[1])


# ------------------------------------------------------------------ OZ-015

class DemoRepoTests(unittest.TestCase):
    """OZ-015"""

    def test_demo_repo_is_deterministic_and_fictional(self):
        """OZ-015: two runs in separate folders give identical histories; no real identities."""
        script = os.path.join(ROOT, "scripts", "make_demo_repo.py")
        if not os.path.isfile(script):
            self.skipTest("demo script missing")
        base = tmpdir(self)
        dirs = [os.path.join(base, "one"), os.path.join(base, "two")]
        procs = [subprocess.Popen([sys.executable, script, d], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for d in dirs]  # in parallel: the script takes ~10 s
        for p in procs:
            out, err = p.communicate(timeout=240)
            self.assertEqual(p.returncode, 0, err.decode())
        logs = []
        for d in dirs:
            res = subprocess.run(["git", "log", "--format=%H|%an|%ae|%at|%s", "--reverse"], cwd=d,
                                 stdout=subprocess.PIPE, check=True)
            logs.append(res.stdout.decode("utf-8"))
        self.assertEqual(logs[0], logs[1])
        lines = logs[0].splitlines()
        self.assertGreater(len(lines), 500)
        for ln in lines:
            email = ln.split("|")[2]
            self.assertTrue(email.endswith("@acme.test"), email)


# ------------------------------------------------------------------ V10 (QA findings)
class V10Tests(RepoTestCase):
    def test_oz025_skip_list_split_everywhere(self):
        from gitseismo import review as R
        from gitseismo.gitlog import range_skips, split_skip_value
        self.assertEqual(split_skip_value("a.json, b.json  c.json,,"), ["a.json", "b.json", "c.json"])
        self.assertEqual(R.parse_skip_trailers(["x\n\nGitseismo-Skip: a.json, b.json\n"]), {"a.json", "b.json"})
        r = self.repo
        for _ in range(12):
            r.commit(["src/a.py", "src/a.json", "src/b.json"])
        r.git("checkout", "-q", "-b", "feat")
        r.commit(["src/a.py"], msg="edit\n\nGitseismo-Skip: src/a.json, src/b.json")
        c = [c for c in read_commits(r.path) if c.subject == "edit"][0]
        self.assertEqual(c.skips, ["src/a.json", "src/b.json"])
        self.assertEqual(range_skips(r.path, "HEAD~1"), {"src/a.json", "src/b.json"})
        before = json.loads(run_cli("check", "-C", r.path, "--format", "json", "src/a.py")[1])
        self.assertEqual(sorted(m["target"] for m in before["missing"]), ["src/a.json", "src/b.json"])
        after = json.loads(run_cli("check", "-C", r.path, "--base", "HEAD~1", "--format", "json")[1])
        self.assertEqual(after["missing"], [])
        self.assertEqual(sorted(after["suppressed"]), ["src/a.json", "src/b.json"])

    def test_oz024_csv_formula_prefix(self):
        names = ["+1+1 x.py", "@SUM(1+1)|cmd.py", "-x.py", "=cmd.py", "ok.py"]
        for _ in range(4):
            self.repo.commit(names)
        code, out, _ = run_cli("hotspots", "-C", self.repo.path, "--format", "csv")
        self.assertEqual(code, 0)
        import csv as _csv
        import io as _io
        rows = list(_csv.reader(_io.StringIO(out)))
        cells = {r[0] for r in rows[1:]}
        self.assertEqual(cells, {"'+1+1 x.py", "'@SUM(1+1)|cmd.py", "'-x.py", "'=cmd.py", "ok.py"})
        for r in rows[1:]:  # numeric columns stay numbers
            self.assertEqual(r[2], "4")
        from gitseismo.cli import _csv_cell
        self.assertEqual(_csv_cell("-3"), "-3")
        self.assertEqual(_csv_cell("-0.5000"), "-0.5000")
        self.assertEqual(_csv_cell(-3), -3)
        self.assertEqual(_csv_cell("\tx"), "'\tx")
        self.assertEqual(_csv_cell("\rx"), "'\rx")

    def test_oz022_codex_snippet_is_toml(self):
        code, out, _ = run_cli("install", "mcp", "-C", self.repo.path)
        self.assertEqual(code, 0)
        lines = out.splitlines()
        i = next(n for n, l in enumerate(lines) if l.strip().startswith("Codex"))
        block = []
        for l in lines[i + 1:]:
            if not l.startswith("    "):
                break
            block.append(l.strip())
        text = "\n".join(block) + "\n"
        self.assertGreaterEqual(len(block), 3)
        from gitseismo.mcp_server import client_snippets
        self.assertEqual(text, client_snippets()["codex"]["text"])
        try:
            import tomllib
        except ImportError:
            self.skipTest("tomllib needs Python 3.11+")
        self.assertEqual(tomllib.loads(text)["mcp_servers"]["gitseismo"]["args"], ["mcp"])

    def test_oz027_functions_missing_and_directory(self):
        self.repo.commit(["src/a.py"], lines=3)
        code, _, err = run_cli("functions", "nope.py", "-C", self.repo.path)
        self.assertEqual(code, 2)
        self.assertIn("nope.py does not exist in the work tree or history", err)
        for arg in (".", "src"):
            code, _, err = run_cli("functions", arg, "-C", self.repo.path)
            self.assertEqual(code, 2, arg)
            self.assertIn("expects a file, got a directory", err)
        os.remove(os.path.join(self.repo.path, "src", "a.py"))  # deleted but in history: allowed
        self.assertEqual(run_cli("functions", "src/a.py", "-C", self.repo.path)[0], 0)

    def test_oz012_uninstall_all_twice_and_points(self):
        r = self.repo.path
        self.repo.commit(["a.py"])
        self.assertEqual(run_cli("install", "all", "-C", r)[0], 0)
        self.assertEqual(run_cli("uninstall", "all", "-C", r)[0], 0)
        code, out, _ = run_cli("uninstall", "all", "-C", r)
        self.assertEqual(code, 0)
        for t in ("claude", "git", "mcp"):
            self.assertIn(f"{t}: not installed", out)
        with self.assertRaises(SystemExit) as cm:
            run_cli("trend", "-C", r, "--points", "1")
        self.assertEqual(cm.exception.code, 2)

    def test_oz022_deep_json_is_parse_error(self):
        from gitseismo import mcp_server as M
        line = ("[" * 100000 + "]" * 100000).encode()
        reply = json.loads(M._handle_line(line, self.repo.path))
        self.assertEqual(reply["error"]["code"], -32700)

    def test_oz020_review_args_validated_with_empty_change_set(self):
        from gitseismo import mcp_server as M
        self.repo.commit(["a.py"])
        for args in ({"fail_above": "x"}, {"base": 5}, {"author": 3}, {"base": " "}):
            res = M.call_tool("review", args, self.repo.path)
            self.assertTrue(res["isError"], args)
        self.assertFalse(M.call_tool("review", {}, self.repo.path)["isError"])


if __name__ == "__main__":
    unittest.main()
