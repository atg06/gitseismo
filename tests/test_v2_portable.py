"""V7: portability (Windows / macOS), resource handling and scale checks for the v2 modules.

Windows and macOS cannot be run here, so the platform-specific behaviour is simulated:
backslash paths, CRLF streams, a locked target file for os.replace and symlinked temp roots.
"""
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from helpers import RepoTestCase, coupled_repo, run_cli

from gitseismo import cli, model as M, symbols, agent
from gitseismo import mcp_server
from gitseismo.complexity import complexity_trend
from gitseismo.config import Config
from gitseismo.model import load_commits


class SymbolsPortability(RepoTestCase):
    """OZ-017: the temporary attributes file and the git subprocess."""

    def test_oz017_attributes_path_uses_forward_slashes(self):
        """Git on Windows wants C:/Users/... in `-c core.attributesFile=`; a backslash path must be converted."""
        real_fd, real_path = tempfile.mkstemp(prefix="gitseismo-attr-test-")
        self.addCleanup(os.unlink, real_path)
        seen = {}

        def fake_spawn(args, cwd, timeout):
            seen["args"] = args
            return "", False

        with mock.patch.object(symbols.tempfile, "mkstemp", return_value=(real_fd, "C:\\Users\\me\\AppData\\gitseismo-attr-x")), \
                mock.patch.object(symbols, "_spawn_log", fake_spawn):
            symbols.function_history(self.repo.path, "m.py", Config())
        values = [a for a in seen["args"] if a.startswith("core.attributesFile=")]
        self.assertEqual(values, ["core.attributesFile=C:/Users/me/AppData/gitseismo-attr-x"])

    def test_oz017_temp_attributes_file_removed(self):
        private = tempfile.mkdtemp(prefix="gitseismo-tmproot-")  # private temp dir: safe in parallel runs
        self.addCleanup(shutil.rmtree, private, True)
        self.repo.commit(["m.py"])
        with mock.patch.object(tempfile, "tempdir", private):
            symbols.function_history(self.repo.path, "m.py", Config())
        self.assertEqual(os.listdir(private), [])

    def test_oz017_noisy_stderr_does_not_block(self):
        """A child that fills the stderr pipe must not deadlock (stderr is drained while stdout is read)."""
        code = "import sys; sys.stderr.write('x' * 2000000); sys.stderr.flush(); sys.stdout.write('ok')"
        real_popen = subprocess.Popen

        def fake_popen(argv, **kw):
            return real_popen([sys.executable, "-c", code], **kw)

        with mock.patch.object(symbols.subprocess, "Popen", fake_popen):
            t0 = time.monotonic()
            text, truncated = symbols._spawn_log(["log"], self.repo.path, 20)
        self.assertEqual((text, truncated), ("ok", False))
        self.assertLess(time.monotonic() - t0, 15)

    def test_oz017_kill_on_timeout_returns_quickly_and_reaps(self):
        code = "import time; time.sleep(60)"
        real_popen = subprocess.Popen
        started = []

        def fake_popen(argv, **kw):
            p = real_popen([sys.executable, "-c", code], **kw)
            started.append(p)
            return p

        with mock.patch.object(symbols.subprocess, "Popen", fake_popen):
            t0 = time.monotonic()
            text, truncated = symbols._spawn_log(["log"], self.repo.path, 0.3)
        self.assertTrue(truncated)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIsNotNone(started[0].returncode)  # the child was killed and waited for: no zombie, no leak


class ComplexityPortability(RepoTestCase):
    def test_oz019_non_ascii_file_name_followed(self):
        """Git quotes non-ASCII names ("d\\303\\266.py") unless core.quotepath=off; the trend must still find them."""
        name = "d\u00f6k\u00fcman_\u011f.py"
        for i in range(3):
            self.repo.write(name, "a\n" + "    " * (i % 2) + "b\n")
            self.repo.commit([])
        res = complexity_trend(self.repo.path, name, points=5)
        self.assertEqual(len(res), 3)

    def test_oz019_crlf_text_same_as_lf(self):
        from gitseismo.complexity import indent_complexity
        lf = "def f():\n    x = 1\n    if x:\n        y = 2\n"
        self.assertEqual(indent_complexity(lf), indent_complexity(lf.replace("\n", "\r\n")))


class CachePortability(RepoTestCase):
    """OZ-023: os.replace over a file that another process has open (Windows PermissionError)."""

    def tmp_files(self):
        folder = os.path.join(self.repo.path, ".git", "gitseismo")
        return [n for n in os.listdir(folder) if n.startswith(".tmp-")] if os.path.isdir(folder) else []

    def test_oz023_replace_retries_on_permission_error(self):
        coupled_repo(self.repo, n=4)
        real = os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError(13, "The process cannot access the file")
            return real(src, dst)

        with mock.patch.object(M.os, "replace", flaky):
            commits = load_commits(self.repo.path, Config())
        self.assertTrue(commits)
        self.assertTrue(os.path.isfile(M.commits_cache_path(self.repo.path, Config())))
        self.assertEqual(self.tmp_files(), [])

    def test_oz023_permanent_lock_leaves_no_temp_file_and_still_works(self):
        coupled_repo(self.repo, n=4)

        def locked(src, dst):
            raise PermissionError(13, "locked")

        with mock.patch.object(M.os, "replace", locked), mock.patch.object(M.time, "sleep", lambda s: None):
            commits = load_commits(self.repo.path, Config())
            M.load_model(self.repo.path, Config())
        self.assertTrue(commits)  # caching is best-effort: the analysis itself still works
        self.assertEqual(self.tmp_files(), [])

    def test_oz023_failed_write_removes_temp(self):
        coupled_repo(self.repo, n=3)
        with mock.patch.object(M.json, "dumps", side_effect=ValueError("boom")):
            with self.assertRaises(ValueError):
                M._write_commits_cache(M.commits_cache_path(self.repo.path, Config()), "k", "h", [])
        self.assertEqual(self.tmp_files(), [])


class McpStreams(RepoTestCase):
    """OZ-022: binary stdin/stdout, CRLF line ends, no newline translation."""

    def test_oz022_crlf_requests_and_lf_replies(self):
        init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "t", "version": "1"}}})
        ping = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        stdin = io.BytesIO((init + "\r\n" + ping + "\r\n").encode("utf-8"))
        stdout = io.BytesIO()
        mcp_server.serve(stdin, stdout, self.repo.path)
        data = stdout.getvalue()
        self.assertNotIn(b"\r", data)
        self.assertEqual([json.loads(x)["id"] for x in data.split(b"\n") if x], [1, 2])

    def test_oz022_text_wrapper_with_windows_newlines_gets_no_cr(self):
        """A text-mode stdout with Windows newline translation must be bypassed through its .buffer."""
        raw = io.BytesIO()
        text_out = io.TextIOWrapper(raw, encoding="cp1252", newline="\r\n")
        stdin = io.BytesIO(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode() + b"\n")
        mcp_server.serve(stdin, text_out, self.repo.path)
        text_out.flush()
        self.assertEqual(raw.getvalue(), b'{"jsonrpc": "2.0", "id": 7, "result": {}}\n')


class CliStreams(RepoTestCase):
    def test_oz027_stdout_newlines_not_translated(self):
        """On Windows a text stdout turns \\n into \\r\\n: JSON/CSV/SARIF must stay byte-identical across OSes."""
        coupled_repo(self.repo, n=4)
        raw = io.BytesIO()
        fake_out = io.TextIOWrapper(raw, encoding="cp1252", newline="\r\n")
        fake_err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", newline="\r\n")
        with mock.patch("sys.stdout", fake_out), mock.patch("sys.stderr", fake_err):
            code = cli.main(["hotspots", "-C", self.repo.path, "--json"])
        fake_out.flush()
        self.assertEqual(code, 0)
        data = raw.getvalue()
        self.assertTrue(data.strip())
        self.assertNotIn(b"\r", data)
        json.loads(data.decode("utf-8"))


@unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt", "needs symlinks")
class SymlinkedRoot(RepoTestCase):
    """macOS: tempfile paths live under /var, which is a symlink to /private/var."""

    def test_relpath_and_model_with_symlinked_root(self):
        coupled_repo(self.repo, n=4)
        base = tempfile.mkdtemp(prefix="gitseismo-link-")
        self.addCleanup(shutil.rmtree, base, True)
        link = os.path.join(base, "repo-link")
        os.symlink(self.repo.path, link)
        # path given through the link, root given as the real path (and the other way round)
        self.assertEqual(agent.relpath_in_repo(self.repo.path, os.path.join(link, "src", "models.py")), "src/models.py")
        self.assertEqual(agent.relpath_in_repo(link, os.path.join(self.repo.path, "src", "models.py")), "src/models.py")
        code, out, _ = run_cli("who", "src", "-C", link, "--json")
        self.assertEqual(code, 0)
        json.loads(out)


class Scale(RepoTestCase):
    """OZ-026: a report for ~2,500 files stays small enough to be fast, loads without errors."""

    def build(self):
        files = [f"pkg{i % 25}/mod{i}.py" for i in range(2500)]
        for chunk in range(5):
            batch = files[chunk::5]
            self.repo.n += 1
            for f in batch:
                self.repo.write(f, "x = %d\n" % chunk)
            self.repo.git("add", "-A")
            self.repo.commit([], author="Alice" if chunk % 2 else "Bob")
        coupled_repo(self.repo, n=6)

    def test_oz026_report_with_2500_files(self):
        from gitseismo import html as H
        self.build()
        cfg = Config()
        t0 = time.time()
        model = M.load_model(self.repo.path, cfg, use_cache=False)
        page = H.render_html(model, cfg)
        elapsed = time.time() - t0
        self.assertGreaterEqual(len(model.files), 2500)
        self.assertLess(len(page.encode("utf-8")), 12 * 1024 * 1024)
        self.assertLess(elapsed, 60)
        out = pathlib.Path(tempfile.mkdtemp(prefix="gitseismo-big-"))
        self.addCleanup(shutil.rmtree, str(out), True)
        report = out / "r.html"
        report.write_text(page, encoding="utf-8")
        try:
            from playwright.sync_api import sync_playwright
        except Exception:  # noqa: BLE001
            return
        chrome = "/usr/bin/google-chrome"
        if not os.path.exists(chrome):
            return
        with sync_playwright() as p:
            b = p.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
            pg = b.new_page()
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            t1 = time.time()
            pg.goto(report.as_uri())
            pg.wait_for_selector("#s-overview.on")
            for tab in ("hotspots", "knowledge", "people", "trend", "overview"):
                pg.click(f'nav button[data-id="{tab}"]')
            load = time.time() - t1
            b.close()
        self.assertEqual(errs, [])
        self.assertLess(load, 20)


if __name__ == "__main__":
    unittest.main()
