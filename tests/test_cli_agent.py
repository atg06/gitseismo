import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from gitseismo import agent
from gitseismo.cli import main
from gitseismo.html import render_html
from gitseismo.config import Config
from gitseismo.model import build_model

from helpers import RepoTestCase, run_cli, coupled_repo

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))


class CliTests(RepoTestCase):
    """OZ-007/OZ-008/OZ-009/OZ-011: command line behaviour."""
    def test_summary_and_subcommands(self):
        """OZ-007: summary and subcommands."""
        coupled_repo(self.repo)
        r = self.repo.path
        for argv in (["-C", r], ["summary", "-C", r], ["hotspots", "-C", r], ["coupling", "-C", r],
                     ["owners", "-C", r], ["risk", "-C", r], ["-C", r, "--color", "always"],
                     ["coupling", os.path.join(r, "src", "models.py"), "-C", r]):
            code, out, err = run_cli(*argv)
            self.assertEqual(code, 0, (argv, err))
            self.assertTrue(out.strip(), argv)
        code, out, _ = run_cli("coupling", "-C", r, "--color", "never")
        self.assertIn("src/models.py ⇄ src/schema.sql", out)

    def test_json_outputs_parse(self):
        """OZ-007: json outputs parse."""
        coupled_repo(self.repo)
        r = self.repo.path
        for argv in (["summary", "--json"], ["hotspots", "--json"], ["coupling", "--json"],
                     ["owners", "--json"], ["risk", "--json"], ["check", "src/schema.sql", "--format", "json"]):
            code, out, err = run_cli(*argv, "-C", r)
            self.assertEqual(code, 0, err)
            json.loads(out)

    def test_not_a_repo(self):
        """OZ-007: not a repo."""
        import tempfile
        d = tempfile.mkdtemp()
        code, _, err = run_cli("-C", d)
        self.assertEqual(code, 2)
        self.assertIn("gitseismo:", err)

    def test_check_exit_codes(self):
        """OZ-009: check exit codes."""
        coupled_repo(self.repo)
        r = self.repo.path
        code, out, _ = run_cli("check", os.path.join(r, "src/schema.sql"), "-C", r, "--color", "never")
        self.assertEqual(code, 0)
        self.assertIn("src/models.py", out)
        code, _, _ = run_cli("check", os.path.join(r, "src/schema.sql"), "-C", r, "--fail")
        self.assertEqual(code, 1)
        code, out, _ = run_cli("check", os.path.join(r, "src/schema.sql"), os.path.join(r, "src/models.py"),
                               "-C", r, "--fail", "--color", "never")
        self.assertEqual(code, 0)
        self.assertIn("no usual companions missing", out)

    def test_check_staged_and_markdown(self):
        """OZ-009: check staged and markdown."""
        coupled_repo(self.repo)
        r = self.repo.path
        self.repo.write("src/schema.sql", "change\n")
        self.repo.git("add", "src/schema.sql")
        code, out, _ = run_cli("check", "--staged", "-C", r, "--format", "markdown")
        self.assertEqual(code, 0)
        self.assertIn("| `src/models.py` | `src/schema.sql` |", out)
        summary = os.path.join(r, "summary.md")
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary}):
            code, out, _ = run_cli("check", "--staged", "-C", r, "--format", "github", "--fail")
        self.assertEqual(code, 1)
        self.assertIn("::error file=src/schema.sql", out)
        with open(summary, encoding="utf-8") as fh:
            self.assertIn("src/models.py", fh.read())

    def test_report_html_and_json(self):
        """OZ-008: report html and json."""
        coupled_repo(self.repo)
        r = self.repo.path
        out_html = os.path.join(r, "rep.html")
        code, _, _ = run_cli("report", "-C", r, "-o", out_html)
        self.assertEqual(code, 0)
        with open(out_html, encoding="utf-8") as fh:
            html = fh.read()
        self.assertTrue(html.startswith("<!DOCTYPE html>"))
        self.assertIn("src/models.py", html)
        out_json = os.path.join(r, "rep.json")
        code, _, _ = run_cli("report", "-C", r, "-o", out_json, "--json")
        with open(out_json, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["summary"]["commits"], 15)

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_written_files_get_normal_permissions(self):
        """OZ-008: written files get normal permissions."""
        coupled_repo(self.repo, 3)
        out_html = os.path.join(self.repo.path, "rep.html")
        run_cli("report", "-C", self.repo.path, "-o", out_html)
        mode = os.stat(out_html).st_mode & 0o777
        self.assertTrue(mode & 0o044, oct(mode))  # readable by others, like any normal file
        os.chmod(out_html, 0o600)
        run_cli("report", "-C", self.repo.path, "-o", out_html)
        self.assertEqual(os.stat(out_html).st_mode & 0o777, 0o600)  # existing mode kept

    def test_report_escapes_hostile_names(self):
        """OZ-008: report escapes hostile names."""
        evil = "x</script><img src=x onerror=alert(1)>.txt"
        if os.name == "nt":
            self.skipTest("'<' and '>' are not allowed in Windows file names")
        self.repo.commit([evil, "a.py"], author="<b>Mallory</b>")
        html = render_html(build_model(self.repo.path, Config()), Config())
        script = html.split('<script id="gitseismo-data" type="application/json">', 1)[1].split("</script>", 1)[0]
        self.assertNotIn("<", script)
        data = json.loads(script)
        self.assertIn(evil, [f["p"] for f in data["files"]])
        self.assertEqual(html.count("</script>"), 2)

    def test_context_write_is_idempotent(self):
        """OZ-011: context write is idempotent."""
        coupled_repo(self.repo)
        r = self.repo.path
        target = os.path.join(r, "AGENTS.md")
        with open(target, "w", encoding="utf-8", newline="") as fh:
            fh.write("# Agents\r\n\r\nBe nice.\r\n")
        run_cli("context", "-C", r, "--write", target)
        with open(target, encoding="utf-8", newline="") as fh:
            first = fh.read()
        self.assertIn(agent.CONTEXT_START, first)
        self.assertIn("`src/schema.sql` → `src/models.py`", first)
        self.assertNotIn("\n", first.replace("\r\n", ""))  # line endings preserved
        self.assertTrue(first.startswith("# Agents\r\n\r\nBe nice.\r\n"))
        code, out, _ = run_cli("context", "-C", r, "--write", target)
        self.assertIn("unchanged", out)
        with open(target, encoding="utf-8", newline="") as fh:
            self.assertEqual(fh.read(), first)

    def test_cache_clear(self):
        """OZ-003: cache clear."""
        coupled_repo(self.repo, 3)
        r = self.repo.path
        run_cli("-C", r)
        code, out, _ = run_cli("cache", "clear", "-C", r)
        self.assertEqual(code, 0)
        self.assertRegex(out, r"removed [1-9]\d* cache file")  # OZ-023: model + commit-list caches


class ClaudeHookTests(RepoTestCase):
    """OZ-010: Claude Code hooks."""
    def payload(self, **kw):
        base = {"session_id": "s1", "cwd": self.repo.path, "hook_event_name": "PostToolUse",
                "tool_name": "Edit", "tool_input": {"file_path": os.path.join(self.repo.path, "src", "schema.sql")}}
        base.update(kw)
        return json.dumps(base)

    def test_post_hook_gives_context_once(self):
        """OZ-010: post hook gives context once."""
        coupled_repo(self.repo)
        code, out, _ = run_cli("hook", "claude-post", stdin=self.payload())
        self.assertEqual(code, 0)
        data = json.loads(out)
        ctx = data["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("src/models.py", ctx)
        # same session, same file: stay quiet
        code, out, _ = run_cli("hook", "claude-post", stdin=self.payload())
        self.assertEqual(out, "")
        # another session hears it again
        code, out, _ = run_cli("hook", "claude-post", stdin=self.payload(session_id="s2"))
        self.assertIn("src/models.py", out)

    def test_post_hook_relative_path_and_notebook(self):
        """OZ-010: post hook relative path and notebook."""
        coupled_repo(self.repo)
        out = run_cli("hook", "claude-post", stdin=self.payload(tool_input={"file_path": "src/schema.sql"}))[1]
        self.assertIn("src/models.py", out)
        out = run_cli("hook", "claude-post", stdin=self.payload(
            session_id="s9", tool_name="NotebookEdit", tool_input={"notebook_path": "src/schema.sql"}))[1]
        self.assertIn("src/models.py", out)

    def test_post_hook_fails_open(self):
        """OZ-010: post hook fails open."""
        coupled_repo(self.repo)
        for stdin in ["", "not json", "[]", json.dumps({"tool_input": "x"}),
                      json.dumps({"cwd": "/definitely/not/here", "tool_input": {"file_path": "/nope/x.py"}}),
                      self.payload(tool_input={"file_path": os.path.join(self.repo.path, "..", "outside.py")})]:
            code, out, err = run_cli("hook", "claude-post", stdin=stdin)
            self.assertEqual(code, 0, stdin)
            self.assertEqual(out, "", stdin)

    def test_stop_hook_blocks_once_then_never_loops(self):
        """OZ-010: stop hook blocks once then never loops."""
        coupled_repo(self.repo)
        # Stop only looks at edits this session recorded through PostToolUse
        run_cli("hook", "claude-post", stdin=self.payload())
        self.repo.write("src/schema.sql", "edit\n")
        stop = {"session_id": "s1", "cwd": self.repo.path, "hook_event_name": "Stop", "stop_hook_active": False}
        code, out, _ = run_cli("hook", "claude-stop", stdin=json.dumps(stop))
        data = json.loads(out)
        self.assertEqual(data["decision"], "block")
        self.assertIn("src/models.py", data["reason"])
        # the agent continues and Claude Code sets stop_hook_active
        out = run_cli("hook", "claude-stop", stdin=json.dumps(dict(stop, stop_hook_active=True)))[1]
        self.assertEqual(out, "")
        # a later stop in the same state is not blocked again
        out = run_cli("hook", "claude-stop", stdin=json.dumps(stop))[1]
        self.assertEqual(out, "")
        # once the companion is updated nothing is missing
        run_cli("hook", "claude-post", stdin=self.payload(session_id="s2"))
        self.repo.write("src/models.py", "edit\n")
        out = run_cli("hook", "claude-stop", stdin=json.dumps(dict(stop, session_id="s2")))[1]
        self.assertEqual(out, "")

    def test_stop_hook_ignores_weak_patterns(self):
        """OZ-010: stop hook ignores weak patterns."""
        for _ in range(4):
            self.repo.commit(["a.py", "b.py"])
        self.repo.commit(["a.py"])
        self.repo.write("a.py", "x\n")
        stop = {"session_id": "s1", "cwd": self.repo.path, "stop_hook_active": False}
        self.assertEqual(run_cli("hook", "claude-stop", stdin=json.dumps(stop))[1], "")


class InstallTests(RepoTestCase):
    """OZ-012: installers."""
    def settings(self, name="settings.json"):
        with open(os.path.join(self.repo.path, ".claude", name), encoding="utf-8") as fh:
            return json.load(fh)

    def test_claude_install_merges_and_is_idempotent(self):
        """OZ-012: claude install merges and is idempotent."""
        r = self.repo.path
        os.makedirs(os.path.join(r, ".claude"))
        existing = {"permissions": {"allow": ["Bash(ls)"]},
                    "hooks": {"PostToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "prettier"}]}]}}
        with open(os.path.join(r, ".claude", "settings.json"), "w", encoding="utf-8") as fh:
            json.dump(existing, fh)
        code, out, _ = run_cli("install", "claude", "-C", r)
        self.assertEqual(code, 0)
        s1 = self.settings()
        self.assertEqual(s1["permissions"], existing["permissions"])
        cmds = [h["command"] for g in s1["hooks"]["PostToolUse"] for h in g["hooks"]]
        self.assertEqual(cmds, ["prettier", agent.CLAUDE_POST_CMD])
        self.assertEqual(s1["hooks"]["Stop"][0]["hooks"][0]["command"], agent.CLAUDE_STOP_CMD)
        code, out, _ = run_cli("install", "claude", "-C", r)
        self.assertIn("already up to date", out)
        self.assertEqual(self.settings(), s1)
        code, out, _ = run_cli("uninstall", "claude", "-C", r)
        self.assertEqual(self.settings(), existing)

    def test_claude_local_settings(self):
        """OZ-012: claude local settings."""
        r = self.repo.path
        run_cli("install", "claude", "--local", "-C", r)
        self.assertIn("Stop", self.settings("settings.local.json")["hooks"])
        self.assertFalse(os.path.exists(os.path.join(r, ".claude", "settings.json")))

    def test_claude_install_rejects_bad_json(self):
        """OZ-012: claude install rejects bad json."""
        r = self.repo.path
        os.makedirs(os.path.join(r, ".claude"))
        with open(os.path.join(r, ".claude", "settings.json"), "w") as fh:
            fh.write("{oops")
        code, _, err = run_cli("install", "claude", "-C", r)
        self.assertEqual(code, 1)
        with open(os.path.join(r, ".claude", "settings.json")) as fh:
            self.assertEqual(fh.read(), "{oops")  # untouched

    def test_git_hook_install_respects_foreign_hooks(self):
        """OZ-012: git hook install respects foreign hooks."""
        r = self.repo.path
        hook = os.path.join(r, ".git", "hooks", "pre-commit")
        os.makedirs(os.path.dirname(hook), exist_ok=True)
        with open(hook, "w") as fh:
            fh.write("#!/bin/sh\necho mine\n")
        code, _, err = run_cli("install", "git", "-C", r)
        self.assertEqual(code, 1)
        self.assertIn("--force", err)
        code, _, _ = run_cli("install", "git", "-C", r, "--force")
        self.assertEqual(code, 0)
        code, out, _ = run_cli("install", "git", "-C", r)
        self.assertIn("already up to date", out)
        code, out, _ = run_cli("uninstall", "git", "-C", r)
        self.assertFalse(os.path.exists(hook))

    @unittest.skipIf(os.name == "nt", "shell hooks are exercised in CI on Windows via Git Bash only")
    def test_git_hook_blocks_real_commit(self):
        """OZ-012: git hook blocks real commit."""
        coupled_repo(self.repo)
        r = self.repo.path
        self.assertEqual(run_cli("install", "git", "-C", r)[0], 0)
        self.repo.write("src/schema.sql", "x\n")
        self.repo.git("add", "-A")
        env = {"PYTHONPATH": SRC, "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")}
        res = self.repo.git("commit", "-m", "only schema", env=env, check=False)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(b"src/models.py", res.stdout + res.stderr)
        self.repo.write("src/models.py", "x\n")
        self.repo.git("add", "-A")
        res = self.repo.git("commit", "-m", "both", env=env, check=False)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


class ModuleEntryTests(RepoTestCase):
    """OZ-007: python -m entry point."""
    def test_python_m(self):
        """OZ-007: python m."""
        coupled_repo(self.repo, 3)
        env = dict(os.environ, PYTHONPATH=SRC, NO_COLOR="1")
        res = subprocess.run([sys.executable, "-m", "gitseismo", "--version"], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(res.returncode, 0)
        self.assertTrue(res.stdout.decode().startswith("gitseismo "))
        res = subprocess.run([sys.executable, "-m", "gitseismo", "-C", self.repo.path], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("HOTSPOTS", res.stdout.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
