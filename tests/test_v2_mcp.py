"""OZ-022: MCP server (stdio JSON-RPC 2.0)."""
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from helpers import RepoTestCase, coupled_repo, rmtree_force

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))

from gitseismo import mcp_server as M  # noqa: E402


def rpc(id_, method, params=None):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return json.dumps(msg)


def run_serve(lines, root):
    data = "".join(l + "\n" for l in lines).encode("utf-8")
    out = io.BytesIO()
    M.serve(io.BytesIO(data), out, root)
    return [json.loads(l) for l in out.getvalue().decode("utf-8").splitlines() if l.strip()]


INIT = rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "t", "version": "0"}})


class ProtocolTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        coupled_repo(self.repo)

    def test_initialize_version_negotiation(self):
        r = run_serve([INIT], self.repo.path)[0]
        self.assertEqual(r["id"], 1)
        res = r["result"]
        self.assertEqual(res["protocolVersion"], "2025-06-18")
        self.assertEqual(res["serverInfo"]["name"], "gitseismo")
        from gitseismo import __version__
        self.assertEqual(res["serverInfo"]["version"], __version__)
        self.assertIn("tools", res["capabilities"])
        r = run_serve([rpc(2, "initialize", {"protocolVersion": "1999-01-01"})], self.repo.path)[0]
        self.assertEqual(r["result"]["protocolVersion"], M.SUPPORTED_VERSIONS[0])
        r = run_serve([rpc(3, "initialize", {})], self.repo.path)[0]
        self.assertEqual(r["error"]["code"], -32602)

    def test_notifications_get_no_reply(self):
        out = run_serve([json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                         json.dumps({"jsonrpc": "2.0", "method": "no/such"}),
                         json.dumps({"jsonrpc": "2.0", "method": "ping"}), rpc(5, "ping")], self.repo.path)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0], {"jsonrpc": "2.0", "id": 5, "result": {}})

    def test_errors(self):
        out = run_serve(["{not json", rpc(2, "no/such"), rpc(3, "tools/call", {}),
                         rpc(4, "tools/call", {"name": "nope"}),
                         rpc(5, "tools/call", {"name": "summary", "arguments": [1]}),
                         rpc(6, "server/discover"), "[]", "42", rpc("s", "ping"),
                         "\xff".encode("latin-1").decode("latin-1")], self.repo.path)
        self.assertEqual(out[0]["error"]["code"], -32700)
        self.assertIsNone(out[0]["id"])
        self.assertEqual(out[1]["error"]["code"], -32601)
        self.assertEqual(out[1]["id"], 2)
        for i in (2, 3, 4):
            self.assertEqual(out[i]["error"]["code"], -32602)
        self.assertEqual(out[5]["error"]["code"], -32601)
        self.assertEqual(out[6]["error"]["code"], -32600)
        self.assertEqual(out[7]["error"]["code"], -32600)
        self.assertEqual(out[8]["id"], "s")
        self.assertEqual(out[9]["error"]["code"], -32700)

    def test_invalid_utf8_bytes(self):
        out = io.BytesIO()
        M.serve(io.BytesIO(b'\xff\xfe{"a"\n' + (rpc(1, "ping") + "\n").encode()), out, self.repo.path)
        lines = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["result"], {})

    def test_tools_list(self):
        res = run_serve([rpc(1, "tools/list")], self.repo.path)[0]["result"]["tools"]
        names = {t["name"] for t in res}
        self.assertTrue({"companions", "check_changes", "hotspots", "who_knows", "summary"} <= names)
        for t in res:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertIn("repo", t["inputSchema"]["properties"])
            self.assertTrue(t["description"])
        self.assertEqual(next(t for t in res if t["name"] == "companions")["inputSchema"]["required"], ["path"])
        has_review = "review" in names
        try:
            from gitseismo import review  # noqa: F401
            self.assertTrue(has_review)
        except ImportError:
            self.assertFalse(has_review)

    def call(self, name, **args):
        r = run_serve([rpc(1, "tools/call", {"name": name, "arguments": args})], self.repo.path)[0]
        return r["result"]

    def test_companions(self):
        res = self.call("companions", path="src/schema.sql")
        self.assertFalse(res["isError"])
        self.assertEqual(res["content"][0]["type"], "text")
        paths = [c["path"] for c in res["structuredContent"]["companions"]]
        self.assertEqual(paths, ["src/models.py"])
        self.assertIn("src/models.py", res["content"][0]["text"])
        res = self.call("companions", path="./src\\schema.sql")
        self.assertEqual(res["structuredContent"]["path"], "src/schema.sql")
        res = self.call("companions", path=os.path.join(self.repo.path, "src", "schema.sql"))
        self.assertEqual(res["structuredContent"]["path"], "src/schema.sql")
        self.assertTrue(self.call("companions", path="/etc/passwd")["isError"])
        self.assertTrue(self.call("companions")["isError"])
        self.assertFalse(self.call("companions", path="nope.txt")["isError"])

    def test_check_changes_and_others(self):
        res = self.call("check_changes", files=["src/schema.sql"])
        self.assertEqual([m["path"] for m in res["structuredContent"]["missing"]], ["src/models.py"])
        self.repo.write("src/schema.sql", "x\n")  # uncommitted edit
        res = self.call("check_changes")
        self.assertEqual([m["path"] for m in res["structuredContent"]["missing"]], ["src/models.py"])
        self.assertTrue(self.call("check_changes", files="x")["isError"])
        res = self.call("hotspots", top=2)
        self.assertLessEqual(len(res["structuredContent"]["hotspots"]), 2)
        self.assertTrue(self.call("hotspots", top="2")["isError"])
        res = self.call("summary")
        self.assertEqual(res["structuredContent"]["commits"], 15)
        res = self.call("who_knows", path="src/models.py")
        self.assertEqual(res["structuredContent"]["people"][0].get("author", res["structuredContent"]["people"][0].get("name")), "Alice")
        self.assertTrue(res["structuredContent"]["people"][0]["active"])
        res = self.call("who_knows", path="src")
        self.assertTrue(res["structuredContent"]["people"])

    def test_repo_argument_and_not_a_repo(self):
        elsewhere = M._resolve  # noqa: F841
        res = run_serve([rpc(1, "tools/call", {"name": "summary", "arguments": {"repo": self.repo.path}})],
                        os.path.dirname(self.repo.path))[0]["result"]
        self.assertFalse(res["isError"])
        import tempfile
        d = tempfile.mkdtemp(prefix="gitseismo-nogit-")
        self.addCleanup(rmtree_force, d)
        res = run_serve([rpc(1, "tools/call", {"name": "summary", "arguments": {"repo": d}})], d)[0]["result"]
        self.assertTrue(res["isError"])

    def test_warming_up_is_not_an_error(self):
        with mock.patch.object(M, "_hook_model", return_value=None):
            r = run_serve([rpc(1, "tools/call", {"name": "summary", "arguments": {}})], self.repo.path)[0]["result"]
        self.assertFalse(r["isError"])
        self.assertIn("warming up", r["content"][0]["text"])

    def test_tool_crash_does_not_kill_server(self):
        with mock.patch.object(M.A, "summary", side_effect=RuntimeError("boom")):
            out = run_serve([rpc(1, "tools/call", {"name": "summary", "arguments": {}}), rpc(2, "ping")],
                            self.repo.path)
        self.assertTrue(out[0]["result"]["isError"])
        self.assertEqual(out[1]["result"], {})
        with mock.patch.object(M, "_handle", side_effect=RuntimeError("boom")):
            out = run_serve([rpc(1, "ping")], self.repo.path)
        self.assertEqual(out[0]["error"]["code"], -32603)

    def test_review_tool_listed_only_with_review_module(self):
        fake = mock.Mock()
        fake.review_change.return_value = {"score": 12, "misses": [], "reviewers": ["Alice"]}
        with mock.patch.dict(sys.modules, {"gitseismo.review": fake}):
            names = {t["name"] for t in run_serve([rpc(1, "tools/list")], self.repo.path)[0]["result"]["tools"]}
            self.assertIn("review", names)
            self.repo.write("src/models.py", "y\n")
            res = run_serve([rpc(1, "tools/call", {"name": "review", "arguments": {}})],
                            self.repo.path)[0]["result"]
            self.assertEqual(res["structuredContent"]["score"], 12)
        with mock.patch.dict(sys.modules, {"gitseismo.review": None}):
            names = {t["name"] for t in run_serve([rpc(1, "tools/list")], self.repo.path)[0]["result"]["tools"]}
            self.assertNotIn("review", names)


class SubprocessTests(RepoTestCase):
    def test_end_to_end_process(self):
        coupled_repo(self.repo)
        env = dict(os.environ, PYTHONPATH=SRC, PYTHONIOENCODING="latin-1")
        msgs = [INIT, json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                rpc(2, "tools/list"),
                rpc(3, "tools/call", {"name": "companions", "arguments": {"path": "src/schema.sql"}}),
                "this is not json", rpc(4, "does/not/exist"),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}),
                rpc(5, "ping")]
        p = subprocess.run([sys.executable, "-c", "from gitseismo.mcp_server import main; main()"],
                           input=("\n".join(msgs) + "\n").encode("utf-8"), cwd=self.repo.path, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        replies = [json.loads(l) for l in p.stdout.decode("ascii").splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, None, 4, 5])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "gitseismo")
        self.assertTrue(replies[1]["result"]["tools"])
        self.assertEqual(replies[2]["result"]["structuredContent"]["companions"][0]["path"], "src/models.py")
        self.assertEqual(replies[3]["error"]["code"], -32700)
        self.assertEqual(replies[4]["error"]["code"], -32601)
        self.assertEqual(replies[5]["result"], {})

    def test_stray_prints_do_not_reach_stdout(self):
        env = dict(os.environ, PYTHONPATH=SRC)
        code = ("import sys; from gitseismo import mcp_server as M\n"
                "orig = M._handle\n"
                "def h(*a):\n    print('noise')\n    return orig(*a)\n"
                "M._handle = h\nM.main()\n")
        p = subprocess.run([sys.executable, "-c", code], input=(rpc(1, "ping") + "\n").encode(),
                           cwd=self.repo.path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(json.loads(p.stdout), {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertIn(b"noise", p.stderr)


class InstallTests(RepoTestCase):
    def path(self):
        return os.path.join(self.repo.path, ".mcp.json")

    def read(self):
        with open(self.path(), encoding="utf-8") as fh:
            return json.load(fh)

    def raw(self, binary=True):
        if binary:
            with open(self.path(), "rb") as fh:
                return fh.read()
        with open(self.path(), encoding="utf-8") as fh:
            return fh.read()

    def test_install_idempotent_and_preserves_others(self):
        with open(self.path(), "w", encoding="utf-8") as fh:
            fh.write("\ufeff" + json.dumps({"other": 1, "mcpServers": {"x": {"command": "x"}}}))
        p, changed = M.install_mcp(self.repo.path)
        self.assertEqual((p, changed), (self.path(), True))
        first = self.raw()
        self.assertFalse(first.startswith(b"\xef\xbb\xbf"))
        p, changed = M.install_mcp(self.repo.path)
        self.assertFalse(changed)
        self.assertEqual(self.raw(), first)
        d = self.read()
        self.assertEqual(d["other"], 1)
        self.assertEqual(d["mcpServers"]["x"], {"command": "x"})
        self.assertEqual(d["mcpServers"]["gitseismo"], {"command": "gitseismo", "args": ["mcp"]})
        self.assertEqual(os.listdir(self.repo.path).count(".mcp.json"), 1)
        self.assertFalse([f for f in os.listdir(self.repo.path) if f.startswith(".gitseismo-")])

    def test_install_creates_and_uninstall(self):
        _, changed = M.install_mcp(self.repo.path)
        self.assertTrue(changed)
        _, changed = M.uninstall_mcp(self.repo.path)
        self.assertTrue(changed)
        self.assertFalse(os.path.exists(self.path()))
        self.assertFalse(M.uninstall_mcp(self.repo.path)[1])
        with open(self.path(), "w", encoding="utf-8") as fh:
            json.dump({"mcpServers": {"x": {"command": "x"}, "gitseismo": {"command": "old"}}}, fh)
        M.install_mcp(self.repo.path)
        self.assertEqual(self.read()["mcpServers"]["gitseismo"]["args"], ["mcp"])
        M.uninstall_mcp(self.repo.path)
        self.assertEqual(self.read(), {"mcpServers": {"x": {"command": "x"}}})

    def test_broken_json_untouched(self):
        for bad in ("{oops", "[1]", '{"mcpServers": []}'):
            with open(self.path(), "w", encoding="utf-8") as fh:
                fh.write(bad)
            with self.assertRaises(ValueError):
                M.install_mcp(self.repo.path)
            with self.assertRaises(ValueError):
                M.uninstall_mcp(self.repo.path)
            self.assertEqual(self.raw(binary=False), bad)
        with self.assertRaises(ValueError):
            M.install_mcp(self.repo.path, scope="user")

    def test_client_snippets(self):
        s = M.client_snippets()
        self.assertEqual(json.loads(s["cursor"]["text"])["mcpServers"]["gitseismo"]["command"], "gitseismo")
        self.assertEqual(s["cursor"]["path"], ".cursor/mcp.json")
        self.assertIn("[mcp_servers.gitseismo]", s["codex"]["text"])
        self.assertIn('args = ["mcp"]', s["codex"]["text"])
        self.assertEqual(json.loads(s["vscode"]["text"])["servers"]["gitseismo"]["type"], "stdio")
        self.assertEqual(os.listdir(self.repo.path).count(".cursor"), 0)


if __name__ == "__main__":
    unittest.main()
