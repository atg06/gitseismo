"""V5: CLI wiring of the v2 modules (OZ-019, OZ-024, OZ-025, OZ-027)."""
import csv
import io
import json
import os
import subprocess
import sys
import unittest

from helpers import BASE_TS, RepoTestCase, coupled_repo, run_cli

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))


class V2Base(RepoTestCase):
    def dirty(self):
        """coupled_repo + an uncommitted edit of schema.sql (models.py is its usual companion)."""
        coupled_repo(self.repo)
        self.repo.write("src/schema.sql", "edit\n")

    def config(self, **kw):
        with open(os.path.join(self.repo.path, ".gitseismo.json"), "w", encoding="utf-8") as fh:
            json.dump(kw, fh)

    def put(self, rel, text, msg=None):
        self.repo.n += 1
        full = os.path.join(self.repo.path, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        self.repo.git("add", "-A")
        ts = BASE_TS + self.repo.n * 100
        env = {"GIT_AUTHOR_NAME": "Alice", "GIT_AUTHOR_EMAIL": "alice@example.org",
               "GIT_COMMITTER_NAME": "Alice", "GIT_COMMITTER_EMAIL": "alice@example.org",
               "GIT_AUTHOR_DATE": f"@{ts} +0000", "GIT_COMMITTER_DATE": f"@{ts} +0000"}
        self.repo.git("commit", "-q", "-m", msg or f"c{self.repo.n}", env=env)


class OZ027Review(V2Base):
    def test_oz027_review_text(self):
        self.dirty()
        code, out, _ = run_cli("review", "-C", self.repo.path, "--color", "never")
        self.assertEqual(code, 0)
        for word in ("CHANGE RISK", "/100", "component", "companions", "src/models.py", "suggested reviewers"):
            self.assertIn(word, out)

    def test_oz027_review_json(self):
        self.dirty()
        code, out, _ = run_cli("review", "-C", self.repo.path, "--json")
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual({c["name"] for c in data["components"]},
                         {"hotspot", "knowledge", "truck_factor", "companions", "breadth", "new_files"})
        self.assertEqual(data["misses"][0]["target"], "src/models.py")
        self.assertIn("level", data)

    def test_oz027_review_fail_above_exit_codes(self):
        self.dirty()
        r = self.repo.path
        score = json.loads(run_cli("review", "-C", r, "--json")[1])["score"]
        self.assertGreater(score, 0)
        self.assertEqual(run_cli("review", "-C", r, "--fail-above", str(score))[0], 0)  # not above
        self.assertEqual(run_cli("review", "-C", r, "--fail-above", str(score - 1))[0], 1)
        self.assertEqual(run_cli("review", "-C", r, "--fail-above", "100")[0], 0)
        with self.assertRaises(SystemExit) as cm:  # contract: bad usage is exit 2
            run_cli("review", "-C", r, "--fail-above", "101")
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(run_cli("review", "-C", r, "--base", "no-such-ref")[0], 2)

    def test_oz027_review_files_and_author(self):
        coupled_repo(self.repo)
        code, out, _ = run_cli("review", "-C", self.repo.path, "src/schema.sql", "--author", "Alice", "--json")
        data = json.loads(out)
        self.assertEqual(data["changed"], ["src/schema.sql"])
        self.assertNotIn("Alice", [r["name"] for r in data["reviewers"]])
        self.assertEqual(run_cli("review", "-C", self.repo.path, "../outside.txt")[0], 2)

    def test_oz027_review_markdown_and_github(self):
        self.dirty()
        out = run_cli("review", "-C", self.repo.path, "--format", "markdown")[1]
        self.assertIn("### gitseismo review", out)
        self.assertIn("| Component |", out)
        out = run_cli("review", "-C", self.repo.path, "--format", "github")[1]
        self.assertIn("::warning file=src/schema.sql", out)


class OZ024Formats(V2Base):
    def sarif(self, *argv):
        code, out, _ = run_cli(*argv)
        return code, json.loads(out)

    def check_sarif_shape(self, log):
        self.assertIn("sarif-2.1.0", log["$schema"])
        self.assertEqual(log["version"], "2.1.0")
        drv = log["runs"][0]["tool"]["driver"]
        self.assertEqual(drv["name"], "gitseismo")
        for key in ("version", "informationUri", "rules"):
            self.assertTrue(drv[key])
        self.assertEqual([r["id"] for r in drv["rules"]], ["GS001", "GS002"])
        self.assertEqual([r["name"] for r in drv["rules"]], ["missing-companion", "high-risk-change"])
        for res in log["runs"][0]["results"]:
            self.assertIn(res["ruleId"], ("GS001", "GS002"))
            self.assertIn(res["level"], ("warning", "error", "note"))
            self.assertTrue(res["message"]["text"])
            loc = res["locations"][0]["physicalLocation"]
            self.assertTrue(loc["artifactLocation"]["uri"])
            self.assertEqual(loc["region"]["startLine"], 1)

    def test_oz024_check_sarif(self):
        self.dirty()
        code, log = self.sarif("check", "-C", self.repo.path, "--format", "sarif")
        self.assertEqual(code, 0)
        self.check_sarif_shape(log)
        res = log["runs"][0]["results"]
        self.assertEqual(res[0]["ruleId"], "GS001")
        self.assertIn("src/models.py", res[0]["message"]["text"])
        self.assertEqual(res[0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"], "src/schema.sql")
        code, log = self.sarif("check", "-C", self.repo.path, "--format", "sarif", "--fail")
        self.assertEqual(code, 1)
        self.assertEqual(log["runs"][0]["results"][0]["level"], "error")

    def test_oz024_review_sarif(self):
        self.dirty()
        code, log = self.sarif("review", "-C", self.repo.path, "--format", "sarif")
        self.check_sarif_shape(log)
        self.assertEqual(log["runs"][0]["results"][0]["ruleId"], "GS001")

    def test_oz024_review_sarif_high_risk_rule(self):
        from gitseismo import cli
        res = {"score": 80, "level": "high", "changed": ["a.py"], "misses": [], "touched_hotspots": [],
               "components": [{"name": "hotspot", "weight": 0.25, "score": 1.0, "reason": "hot"}]}
        results = cli._sarif_review(res, True)
        self.assertEqual(results[0]["ruleId"], "GS002")
        self.assertEqual(results[0]["level"], "error")
        self.check_sarif_shape(cli.sarif_log(results))

    def rows(self, *argv):
        code, out, _ = run_cli(*argv)
        self.assertEqual(code, 0)
        return list(csv.reader(io.StringIO(out)))

    def test_oz024_csv(self):
        self.dirty()
        r = self.repo.path
        rows = self.rows("check", "-C", r, "--format", "csv")
        self.assertEqual(rows[0], ["target", "source", "confidence", "lower_bound", "shared",
                                   "source_revisions", "strong"])
        self.assertEqual(rows[1][0], "src/models.py")
        rows = self.rows("hotspots", "-C", r, "--format", "csv")
        self.assertEqual(rows[0], ["path", "score", "revisions", "loc", "complexity", "churn", "authors", "last_change"])
        self.assertGreater(len(rows), 1)
        rows = self.rows("coupling", "-C", r, "--format", "csv")
        self.assertEqual(rows[0], ["a", "b", "shared", "degree", "strength", "conf_ab", "conf_ba",
                                   "cross_dir", "expected"])
        self.assertEqual(rows[1][:2], ["src/models.py", "src/schema.sql"])
        rows = self.rows("coupling", "src/schema.sql", "-C", r, "--format", "csv")
        self.assertEqual(rows[0][:2], ["source", "target"])


class OZ025Suppress(V2Base):
    def test_oz025_ignore_pairs_check(self):
        self.dirty()
        self.config(ignore_pairs=[["src/schema.sql", "src/models.py"]])
        code, out, _ = run_cli("check", "-C", self.repo.path, "--fail", "--color", "never")
        self.assertEqual(code, 0)
        self.assertIn("no usual companions missing", out)
        self.assertIn("1 suppressed", out)
        data = json.loads(run_cli("check", "-C", self.repo.path, "--format", "json")[1])
        self.assertEqual(data["missing"], [])
        self.assertEqual(data["suppressed"], ["src/models.py"])
        self.assertIn("1 suppressed", run_cli("check", "-C", self.repo.path, "--format", "markdown")[1])

    def hook_payload(self, kind="post", **kw):
        base = {"session_id": "s1", "cwd": self.repo.path}
        if kind == "post":
            base.update(tool_name="Edit", hook_event_name="PostToolUse",
                        tool_input={"file_path": os.path.join(self.repo.path, "src", "schema.sql")})
        else:
            base.update(hook_event_name="Stop", stop_hook_active=False)
        base.update(kw)
        return json.dumps(base)

    def test_oz025_ignore_pairs_claude_hooks(self):
        coupled_repo(self.repo)
        # control: without ignore_pairs both hooks speak
        self.assertIn("src/models.py", run_cli("hook", "claude-post", stdin=self.hook_payload())[1])
        self.repo.write("src/schema.sql", "edit\n")
        self.assertIn("block", run_cli("hook", "claude-stop", stdin=self.hook_payload("stop"))[1])
        # silenced pair: neither hook says anything
        self.config(ignore_pairs=[["src/schema.sql", "src/models.py"]])
        self.assertEqual(run_cli("hook", "claude-post", stdin=self.hook_payload(session_id="s2"))[1], "")
        self.assertEqual(run_cli("hook", "claude-stop", stdin=self.hook_payload("stop", session_id="s2"))[1], "")

    def test_oz025_skip_trailer_with_base(self):
        coupled_repo(self.repo)
        self.repo.commit(["src/schema.sql"], msg="tweak schema\n\nGitseismo-Skip: src/models.py")
        r = self.repo.path
        data = json.loads(run_cli("check", "-C", r, "--base", "HEAD~1", "--format", "json")[1])
        self.assertEqual(data["missing"], [])
        self.assertEqual(data["suppressed"], ["src/models.py"])
        # without --base there is no trailer range: the warning is back
        self.repo.write("src/schema.sql", "x\n")
        data = json.loads(run_cli("check", "-C", r, "--format", "json")[1])
        self.assertEqual([m["target"] for m in data["missing"]], ["src/models.py"])
        rv = json.loads(run_cli("review", "-C", r, "--base", "HEAD~1", "--json")[1])
        self.assertEqual(rv["misses"], [])
        self.assertEqual(len(rv["suppressed"]), 1)

    def test_oz025_expected_pairs_coupling(self):
        for _ in range(8):
            self.repo.commit(["src/api.py", "web/client.js"])
        self.config(expected_pairs=[["src/*.py", "web/*.js"]])
        rows = json.loads(run_cli("coupling", "-C", self.repo.path, "--json")[1])
        self.assertTrue(rows[0]["expected"])
        self.assertFalse(rows[0]["cross_dir"])
        out = run_cli("coupling", "-C", self.repo.path, "--color", "never")[1]
        self.assertIn("expected", out)
        self.assertNotIn("cross-dir", out)
        os.remove(os.path.join(self.repo.path, ".gitseismo.json"))
        rows = json.loads(run_cli("coupling", "-C", self.repo.path, "--json", "--no-cache")[1])
        self.assertFalse(rows[0]["expected"])
        self.assertTrue(rows[0]["cross_dir"])

    def test_oz025_mcp_check_changes_filters(self):
        from gitseismo import mcp_server
        coupled_repo(self.repo)
        self.config(ignore_pairs=[["src/schema.sql", "src/models.py"]])
        data, text = mcp_server._tool_check_changes({"files": ["src/schema.sql"], "repo": self.repo.path}, self.repo.path)
        self.assertEqual(data["missing"], [])
        self.assertEqual(data["suppressed"], 1)
        self.assertIn("1 suppressed", text)


class OZ027Commands(V2Base):
    def py(self, i):
        return ("class Store:\n    def load(self):\n        return %d\n\n    def save(self):\n"
                "        return %d\n\ndef helper():\n    return %d\n" % (i, i, 1 if i < 3 else 2))

    def test_oz027_who(self):
        coupled_repo(self.repo)
        r = self.repo.path
        out = run_cli("who", "src", "-C", r, "--color", "never")[1]
        self.assertIn("WHO KNOWS src", out)
        self.assertIn("Alice", out)
        data = json.loads(run_cli("who", "src/models.py", "-C", r, "--json")[1])
        self.assertEqual(data["people"][0]["name"], "Alice")
        self.assertEqual(data["people"][0]["share"], 1.0)
        # relative to -C, not to the cwd
        self.assertEqual(json.loads(run_cli("who", "src", "-C", r, "--json", "--top", "1")[1])["path"], "src")
        code, _, err = run_cli("who", "../elsewhere", "-C", r)
        self.assertEqual(code, 2)
        self.assertIn("not inside", err)
        self.assertEqual(json.loads(run_cli("who", ".", "-C", r, "--json")[1])["path"], ".")

    def test_oz027_functions(self):
        for i in range(4):
            self.put("lib/store.py", self.py(i))
        r = self.repo.path
        data = json.loads(run_cli("functions", "lib/store.py", "-C", r, "--json")[1])
        self.assertTrue(data["supported"])
        self.assertEqual(data["language"], "python")
        names = {f["name"] for f in data["functions"]}
        self.assertTrue({"load", "save"} <= {n.split(".")[-1] for n in names}, names)
        self.assertIn("complexity", data)
        self.assertIsNotNone(data["complexity"])
        self.assertIn("complexity_trend", data)
        out = run_cli("functions", "lib/store.py", "-C", r, "--color", "never")[1]
        self.assertIn("FUNCTIONS IN lib/store.py", out)
        self.assertIn("complexity", out)

    def test_oz027_functions_unsupported(self):
        coupled_repo(self.repo)
        code, out, _ = run_cli("functions", "src/schema.sql", "-C", self.repo.path)
        self.assertEqual(code, 0)
        self.assertIn("no function analysis", out)
        data = json.loads(run_cli("functions", "README.md", "-C", self.repo.path, "--json")[1])
        self.assertFalse(data["supported"])
        self.assertIn("not supported", data["message"])
        self.assertEqual(run_cli("functions", "../x.py", "-C", self.repo.path)[0], 2)

    def test_oz027_trend(self):
        for i in range(12):
            self.repo.commit(["a.py", "b.py"], days=i * 30, author="Alice" if i % 3 else "Bob")
        r = self.repo.path
        out = run_cli("trend", "-C", r, "--color", "never", "--points", "4")[1]
        self.assertIn("TREND", out)
        self.assertIn("truck factor", out)
        self.assertTrue(any(ch in out for ch in "▁▂▃▄▅▆▇█"))
        self.assertRegex(out, r"improving|worsening|stable")
        data = json.loads(run_cli("trend", "-C", r, "--json", "--points", "4")[1])
        self.assertEqual(len(data["snapshots"]), 4)
        self.assertIn("truck_factor", data["summary"])

    def test_oz027_sparkline(self):
        from gitseismo.text import sparkline
        self.assertEqual(sparkline([1, 2, 3, 4, 5, 6, 7, 8]), "▁▂▃▄▅▆▇█")
        self.assertEqual(sparkline([5, 5, 5]), "▁▁▁")
        self.assertEqual(sparkline([]), "")

    def test_oz027_install_all_three_targets_idempotent(self):
        coupled_repo(self.repo)
        r = self.repo.path
        code, out, _ = run_cli("install", "all", "-C", r)
        self.assertEqual(code, 0)
        for t in ("claude:", "git:", "mcp:"):
            self.assertIn(t, out)
        for token in ("Cursor", "Codex", "VS Code"):
            self.assertIn(token, out)
        with open(os.path.join(r, ".mcp.json"), encoding="utf-8") as fh:
            first = fh.read()
        self.assertIn("gitseismo", json.loads(first)["mcpServers"])
        code, out, _ = run_cli("install", "all", "-C", r)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("already up to date"), 3)
        with open(os.path.join(r, ".mcp.json"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), first)
        code, out, _ = run_cli("uninstall", "all", "-C", r)
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(os.path.join(r, ".mcp.json")))
        out = run_cli("install", "mcp", "-C", r)[1]
        self.assertIn("mcp: installed", out)

    def test_oz027_mcp_subprocess_initialize(self):
        coupled_repo(self.repo)
        env = dict(os.environ, PYTHONPATH=SRC)
        msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "t", "version": "0"}}}) + "\n"
        p = subprocess.run([sys.executable, "-m", "gitseismo", "mcp"], input=msg.encode(), env=env,
                           cwd=self.repo.path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        lines = [ln for ln in p.stdout.decode().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, p.stdout + p.stderr)  # nothing but protocol on stdout
        reply = json.loads(lines[0])
        self.assertEqual(reply["id"], 1)
        self.assertEqual(reply["result"]["serverInfo"]["name"], "gitseismo")
        self.assertEqual(p.returncode, 0)
        # `-C PATH mcp` order works too
        p = subprocess.run([sys.executable, "-m", "gitseismo", "-C", self.repo.path, "mcp"], input=msg.encode(),
                           env=env, cwd=SRC, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(json.loads(p.stdout.decode().splitlines()[0])["id"], 1)


class OZ019HotspotSize(V2Base):
    def test_oz019_config_validation(self):
        from gitseismo.config import ConfigError, load_config
        self.assertEqual(load_config(self.repo.path).hotspot_size, "loc")
        self.config(hotspot_size="complexity")
        self.assertEqual(load_config(self.repo.path).hotspot_size, "complexity")
        self.config(hotspot_size="bogus")
        with self.assertRaises(ConfigError):
            load_config(self.repo.path)
        self.assertEqual(run_cli("hotspots", "-C", self.repo.path)[0], 2)

    def test_oz019_hotspots_use_complexity(self):
        flat = "".join("line %d\n" % i for i in range(300))  # many lines, no nesting
        nested = "".join("    " * (i % 5) + "x%d\n" % i for i in range(60))  # few lines, deep nesting
        for i in range(6):
            self.repo.commit(["flat.txt", "nested.txt"])
        for name, text in (("flat.txt", flat), ("nested.txt", nested)):
            with open(os.path.join(self.repo.path, name), "w", encoding="utf-8") as fh:
                fh.write(text)
        self.repo.git("add", "-A")
        self.repo.commit(["flat.txt", "nested.txt"])
        for name, text in (("flat.txt", flat), ("nested.txt", nested)):
            with open(os.path.join(self.repo.path, name), "w", encoding="utf-8") as fh:
                fh.write(text)
        r = self.repo.path
        by_loc = {h["path"]: h for h in json.loads(run_cli("hotspots", "-C", r, "--json", "--no-cache")[1])}
        self.assertIsNone(by_loc["flat.txt"]["complexity"])
        self.config(hotspot_size="complexity")
        by_cx = {h["path"]: h for h in json.loads(run_cli("hotspots", "-C", r, "--json", "--no-cache")[1])}
        self.assertIsNotNone(by_cx["nested.txt"]["complexity"])
        self.assertEqual(by_cx["flat.txt"]["complexity"], 0)
        # complexity ranking differs from loc ranking: flat file loses, nested file wins
        self.assertGreater(by_cx["nested.txt"]["score"], by_cx["flat.txt"]["score"])
        out = run_cli("hotspots", "-C", r, "--color", "never", "--no-cache")[1]
        self.assertIn("complexity", out)

    def test_oz019_unreadable_falls_back_to_loc(self):
        from gitseismo import analysis
        from gitseismo.config import Config
        from gitseismo.model import load_model
        coupled_repo(self.repo)
        cfg = Config(hotspot_size="complexity")
        model = load_model(self.repo.path, cfg, use_cache=False)
        os.remove(os.path.join(self.repo.path, "src", "schema.sql"))
        hs = {h.path: h for h in analysis.hotspots(model, cfg)}
        self.assertIsNone(hs["src/schema.sql"].complexity)
        self.assertGreater(hs["src/schema.sql"].score, 0)


if __name__ == "__main__":
    unittest.main()
