"""MCP server (OZ-022): gitseismo as a tool for Claude Code, Cursor, Codex and other MCP clients.

Transport: stdio, one JSON-RPC 2.0 message per line (UTF-8). Zero dependencies.

Protocol: the handshake revisions of the Model Context Protocol (2025-11-25,
2025-06-18, 2025-03-26, 2024-11-05, from modelcontextprotocol.io). The newest
revision (2026-07-28) is stateless and has no ``initialize``; it is not
implemented, so ``server/discover`` answers -32601, which is the documented
signal for clients to fall back to the ``initialize`` handshake.

Rules:
* Nothing but protocol messages is written to stdout; diagnostics go to stderr.
* A notification (no ``id``) never gets a reply.
* An exception inside one request never ends the process.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import __version__
from . import analysis as A
from .agent import _hook_model, atomic_write, relpath_in_repo
from .config import load_config
from .gitlog import changed_files, range_skips, repo_root

SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_NAME = "gitseismo"
WARMING_TEXT = "gitseismo: analysis is warming up, try again in a minute."
MAX_LIST = 200
INSTRUCTIONS = (
    "gitseismo reads git history. Use `companions` before editing a file to see which files usually "
    "change with it, `check_changes` after editing to find companions you forgot, `hotspots` and "
    "`who_knows` to find risky code and the right reviewer."
)

# JSON-RPC error codes
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = (
    -32700, -32600, -32601, -32602, -32603)


def _review_module():
    """The optional review module, or None if it is missing or broken."""
    try:
        mod = importlib.import_module(__package__ + ".review")
    except Exception:
        return None
    return mod


def _log(msg: str) -> None:
    try:
        sys.stderr.write("gitseismo mcp: " + msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


class ToolError(Exception):
    """A problem the model should see (tool result with isError)."""


class _Warming(Exception):
    pass


# ----------------------------------------------------------------- helpers

def _jsonable(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: _jsonable(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        items = sorted(obj, key=str) if isinstance(obj, (set, frozenset)) else obj
        return [_jsonable(v) for v in items]
    if isinstance(obj, float):
        return round(obj, 4)
    if obj is None or isinstance(obj, (str, int, bool)):
        return obj
    return str(obj)


def _resolve(args: Dict[str, Any], default_root: str):
    repo = args.get("repo")
    if repo is not None and (not isinstance(repo, str) or not repo.strip()):
        raise ToolError("`repo` must be a non-empty string")
    start = os.path.abspath(repo) if repo else os.path.abspath(default_root)
    if not os.path.isdir(start):
        raise ToolError("not a directory: " + start)
    try:
        root = repo_root(start)
    except Exception as exc:
        raise ToolError("not a git repository: %s (%s)" % (start, exc))
    cfg = load_config(root)
    try:
        model = _hook_model(root, cfg)
    except Exception as exc:
        raise ToolError("could not analyse history: %s" % exc)
    if model is None:
        raise _Warming()
    return root, cfg, model


def _rel(root: str, path: str) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ToolError("`path` must be a non-empty string")
    p = path.strip()
    if os.path.isabs(p) or (len(p) > 1 and p[1] == ":"):
        rel = relpath_in_repo(root, p)
        if not rel:
            raise ToolError("path is outside the repository: " + path)
        return rel
    p = p.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/") if p != "/" else p


def _req_str(args: Dict[str, Any], key: str) -> str:
    v = args.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ToolError("missing required argument `%s` (string)" % key)
    return v


def _opt_int(args: Dict[str, Any], key: str, default: int, lo: int = 1, hi: int = MAX_LIST) -> int:
    v = args.get(key)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, int):
        raise ToolError("`%s` must be an integer" % key)
    return max(lo, min(hi, v))


def _date(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else "-"


# ------------------------------------------------------------------- tools

def _tool_companions(args, default_root):
    root, cfg, model = _resolve(args, default_root)
    rel = _rel(root, _req_str(args, "path"))
    comps = A.companions_of(model, cfg, rel, min_confidence=0.0)[:MAX_LIST]
    data = {
        "path": rel,
        "known": rel in model.files,
        "companions": [{"path": c.target, "confidence": round(c.confidence, 3),
                        "confidence_lower_bound": round(c.lower, 3), "shared_commits": c.shared,
                        "commits_touching_path": c.source_revisions,
                        "strong": c.lower >= cfg.fail_confidence} for c in comps],
    }
    if not comps:
        why = "not in the analysed history" if rel not in model.files else "no reliable companions"
        return data, "%s: %s." % (rel, why)
    lines = ["Files that usually change with %s:" % rel]
    for c in comps[:15]:
        lines.append("- %s: %d of %d commits (confidence >= %d%%)" % (
            c.target, c.shared, c.source_revisions, round(c.lower * 100)))
    if len(comps) > 15:
        lines.append("... and %d more (see structuredContent)" % (len(comps) - 15))
    return data, "\n".join(lines)


def _tool_check_changes(args, default_root):
    root, cfg, model = _resolve(args, default_root)
    files = args.get("files")
    if files is None:
        try:
            changed = changed_files(root)
        except Exception as exc:
            raise ToolError("could not read uncommitted changes: %s" % exc)
        source = "uncommitted changes"
    else:
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            raise ToolError("`files` must be an array of strings")
        changed = [_rel(root, f) for f in files if f.strip()]
        source = "given files"
    if not changed:
        return {"changed": [], "missing": []}, "No changed files (%s)." % source
    misses = A.missing_companions(model, cfg, changed, ignore=set(changed))
    suppressed_n = 0
    R = _review_module()
    if R is not None and hasattr(R, "filter_misses"):  # OZ-025: ignore_pairs and Gitseismo-Skip trailers
        skips = set()
        base = args.get("base")
        if isinstance(base, str) and base.strip():
            try:
                skips = range_skips(root, base)
            except Exception as exc:
                raise ToolError("could not read commits since %s: %s" % (base, exc))
        misses, sup = R.filter_misses(misses, cfg, skips)
        suppressed_n = len(sup)
    misses = misses[:MAX_LIST]
    data = {
        "suppressed": suppressed_n, "changed": changed[:MAX_LIST], "changed_count": len(changed),
        "missing": [{"path": m.target, "confidence": round(m.confidence, 3),
                     "confidence_lower_bound": round(m.lower, 3), "shared_commits": m.shared,
                     "strong": m.lower >= cfg.fail_confidence,
                     "because_of": [{"path": c.source, "shared_commits": c.shared,
                                     "commits_touching_path": c.source_revisions}
                                    for c in m.because_of[:3]]} for m in misses],
    }
    note = " (%d suppressed)" % suppressed_n if suppressed_n else ""
    if not misses:
        return data, "%d changed file(s) (%s): no usual companion is missing%s." % (len(changed), source, note)
    lines = ["%d changed file(s) (%s). Usually changed together, but not changed now:" % (len(changed), source)]
    for m in misses[:15]:
        c = m.because_of[0]
        lines.append("- %s%s: %d of %d commits touching %s" % (
            m.target, " (strong)" if m.lower >= cfg.fail_confidence else "", c.shared,
            c.source_revisions, c.source))
    return data, "\n".join(lines)


def _tool_hotspots(args, default_root):
    root, cfg, model = _resolve(args, default_root)
    top = _opt_int(args, "top", cfg.top)
    hs = A.hotspots(model, cfg, top)
    data = {"hotspots": [{"path": h.path, "score": round(h.score, 3), "revisions": h.revisions,
                          "loc": h.loc, "churn": h.churn, "authors": h.authors,
                          "last_change": _date(h.last_ts)} for h in hs]}
    if not hs:
        return data, "No hotspots found."
    lines = ["Top %d hotspots (big files that keep changing):" % len(hs)]
    for h in hs[:20]:
        lines.append("- %s: score %.2f, %d commits, %d lines, %d authors" % (
            h.path, h.score, h.revisions, h.loc, h.authors))
    return data, "\n".join(lines)


def _fallback_who_knows(model, cfg, rel: str, top: int) -> Dict[str, Any]:
    active = A.active_authors(model, cfg)
    if rel in model.files:
        authors = dict(model.files[rel].authors)
        scope = "file"
    else:
        prefix = rel.rstrip("/") + "/"
        authors: Dict[str, int] = {}
        for p, fs in model.files.items():
            if p.startswith(prefix):
                for a, n in fs.authors.items():
                    authors[a] = authors.get(a, 0) + n
        scope = "directory"
        if not authors:
            return {"path": rel, "known": False, "people": []}
    total = sum(authors.values()) or 1
    knowing = set(A.knowers(authors))
    people = sorted(authors.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
    return {"path": rel, "known": True, "scope": scope,
            "people": [{"author": a, "share": round(n / total, 3), "knows": a in knowing,
                        "active": a in active} for a, n in people],
            "nobody_active_knows": not any(a in active for a in knowing)}


def _tool_who_knows(args, default_root):
    root, cfg, model = _resolve(args, default_root)
    rel = _rel(root, _req_str(args, "path"))
    top = _opt_int(args, "top", 5, 1, 50)
    data: Any = None
    R = _review_module()
    fn = getattr(R, "who_knows", None) if R is not None else None
    if fn is not None:
        try:
            data = {"path": rel, "people": _jsonable(fn(model, cfg, rel, top))}
        except Exception as exc:
            _log("review.who_knows failed, using fallback: %r" % (exc,))
            data = None
    if data is None:
        data = _fallback_who_knows(model, cfg, rel, top)
    people = data.get("people") or []
    if not people:
        return data, "%s: no history found." % rel
    lines = ["Who knows %s:" % rel]
    for p in people[:top]:
        if isinstance(p, dict):
            name = p.get("author") or p.get("name") or p.get("person") or json.dumps(p, ensure_ascii=False)
            extra = []
            if "share" in p and isinstance(p["share"], (int, float)):
                extra.append("%d%% of changes" % round(p["share"] * 100))
            if p.get("active") is False:
                extra.append("inactive")
            lines.append("- %s%s" % (name, " (" + ", ".join(extra) + ")" if extra else ""))
        else:
            lines.append("- %s" % (p,))
    if data.get("nobody_active_knows"):
        lines.append("Warning: nobody who knows this is still active.")
    return data, "\n".join(lines)


def _tool_review(args, default_root):
    R = _review_module()
    if R is None or not hasattr(R, "review_change"):
        raise ToolError("the review module is not available")
    # OZ-020: validate every argument first, so a bad call is rejected even when the change set is empty
    unknown = sorted(k for k in args if k not in ("repo", "base", "author"))
    if unknown:
        raise ToolError("unknown argument(s): %s (allowed: repo, base, author)" % ", ".join(map(str, unknown)))
    base = args.get("base")
    if base is not None and (not isinstance(base, str) or not base.strip()):
        raise ToolError("`base` must be a non-empty string")
    author = args.get("author")
    if author is not None and not isinstance(author, str):
        raise ToolError("`author` must be a string")
    root, cfg, model = _resolve(args, default_root)
    try:
        changed = changed_files(root, base=base) if base else changed_files(root)
    except Exception as exc:
        raise ToolError("could not read the change set: %s" % exc)
    if not changed:
        return {"changed": [], "score": None}, "No changed files to review."
    skips = set()
    if base:
        try:
            skips = range_skips(root, base)
        except Exception as exc:
            raise ToolError("could not read commits since %s: %s" % (base, exc))
    res = _jsonable(R.review_change(model, cfg, changed, author or None, skips=skips))
    if not isinstance(res, dict):
        res = {"result": res}
    res.setdefault("changed", changed[:MAX_LIST])
    lines = ["Review of %d changed file(s)%s:" % (len(changed), " against " + base if base else "")]
    if "score" in res:
        lines.append("Risk score: %s/100" % res["score"])
    for m in (res.get("misses") or [])[:10]:
        lines.append("- missing: %s" % (m.get("path") or m.get("target") if isinstance(m, dict) else m))
    for r in (res.get("reviewers") or [])[:5]:
        lines.append("- reviewer: %s" % (r.get("author") or r.get("name") if isinstance(r, dict) else r))
    return res, "\n".join(lines)


def _tool_summary(args, default_root):
    root, cfg, model = _resolve(args, default_root)
    s = _jsonable(A.summary(model, cfg))
    s["first_change"], s["last_change"] = _date(model.first_ts), _date(model.last_ts)
    text = ("%d commits by %d authors (%d active), %d files, %d lines, %s to %s. Truck factor: %d%s.%s" % (
        s["commits"], s["authors"], s["active_authors"], s["files"], s["loc"],
        s["first_change"], s["last_change"], s["truck_factor"],
        " (" + ", ".join(s["key_people"]) + ")" if s["key_people"] else "",
        " History was truncated." if s["truncated"] else ""))
    return s, text


_REPO_PROP = {"type": "string", "description": "Path of the git repository. Defaults to the server's working repository."}


def _schema(props: Dict[str, Any], required: Sequence[str] = ()) -> Dict[str, Any]:
    p = dict(props)
    p["repo"] = _REPO_PROP
    s: Dict[str, Any] = {"type": "object", "properties": p, "additionalProperties": False}
    if required:
        s["required"] = list(required)
    return s


_TOOLS: List[Dict[str, Any]] = [
    {"name": "companions", "title": "Companion files", "fn": _tool_companions,
     "description": "List the files that usually change in the same commits as the given file, with how "
                    "often (shared commits) and a conservative confidence. Call before editing a file to "
                    "know what else to update.",
     "inputSchema": _schema({"path": {"type": "string", "description": "File path, relative to the repository root."}}, ["path"])},
    {"name": "check_changes", "title": "Check for forgotten companions", "fn": _tool_check_changes,
     "description": "Given changed files (default: all uncommitted changes in the work tree), list the files "
                    "that usually change together with them but are NOT changed. Call after editing, before finishing.",
     "inputSchema": _schema({"files": {"type": "array", "items": {"type": "string"},
                                       "description": "Changed files. Omit to use the uncommitted changes."},
                             "base": {"type": "string", "description": "Optional ref: Gitseismo-Skip trailers of commits since it silence warnings."}})},
    {"name": "hotspots", "title": "Hotspots", "fn": _tool_hotspots,
     "description": "Rank the riskiest files: large files that keep changing (recency weighted).",
     "inputSchema": _schema({"top": {"type": "integer", "minimum": 1, "maximum": MAX_LIST,
                                     "description": "How many files to return (default from config)."}})},
    {"name": "who_knows", "title": "Who knows this code", "fn": _tool_who_knows,
     "description": "Find the people who know a file or directory best from git history and whether they are "
                    "still active. Use it to pick a reviewer or to spot code nobody maintains.",
     "inputSchema": _schema({"path": {"type": "string", "description": "File or directory, relative to the repository root."},
                             "top": {"type": "integer", "minimum": 1, "maximum": 50, "description": "How many people (default 5)."}}, ["path"])},
    {"name": "review", "title": "Change risk review", "fn": _tool_review, "needs": "review",
     "description": "Score the risk of a change set (0-100) from history: forgotten companions, touched "
                    "hotspots, orphaned code and suggested reviewers. Default change set: uncommitted changes.",
     "inputSchema": _schema({"base": {"type": "string", "description": "Branch or commit to compare against (e.g. origin/main). Omit for uncommitted changes."},
                             "author": {"type": "string", "description": "Author of the change, excluded from suggested reviewers."}})},
    {"name": "summary", "title": "Repository summary", "fn": _tool_summary,
     "description": "Overview of the repository history: commits, authors, active authors, files, lines and truck factor.",
     "inputSchema": _schema({})},
]


def _available_tools() -> List[Dict[str, Any]]:
    out = []
    for t in _TOOLS:
        if t.get("needs") == "review":
            R = _review_module()
            if R is None or not hasattr(R, "review_change"):
                continue  # the tool is simply absent
        out.append(t)
    return out


def _public_tool(t: Dict[str, Any]) -> Dict[str, Any]:
    return {"name": t["name"], "title": t["title"], "description": t["description"],
            "inputSchema": t["inputSchema"],
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                            "openWorldHint": False}}


def call_tool(name: str, args: Dict[str, Any], default_root: str) -> Dict[str, Any]:
    """Run a tool and return an MCP tool result. Raises KeyError for an unknown tool."""
    tool = next((t for t in _available_tools() if t["name"] == name), None)
    if tool is None:
        raise KeyError(name)
    try:
        data, text = tool["fn"](args, default_root)
        return {"content": [{"type": "text", "text": text}], "structuredContent": _jsonable(data),
                "isError": False}
    except _Warming:
        return {"content": [{"type": "text", "text": WARMING_TEXT}],
                "structuredContent": {"status": "warming_up", "message": WARMING_TEXT}, "isError": False}
    except ToolError as exc:
        return {"content": [{"type": "text", "text": "gitseismo: %s" % exc}], "isError": True}
    except Exception as exc:  # a bug or a git problem must not kill the server
        _log("tool %s failed: %r" % (name, exc))
        return {"content": [{"type": "text", "text": "gitseismo: %s failed: %s" % (name, exc)}], "isError": True}


# ---------------------------------------------------------------- protocol

class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _error(id_: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _handle(method: str, params: Any, default_root: str) -> Dict[str, Any]:
    if params is not None and not isinstance(params, dict):
        raise _RpcError(INVALID_PARAMS, "params must be an object")
    params = params or {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        if not isinstance(asked, str) or not asked:
            raise _RpcError(INVALID_PARAMS, "protocolVersion (string) is required")
        version = asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        return {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": "gitseismo", "version": __version__},
                "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [_public_tool(t) for t in _available_tools()]}
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _RpcError(INVALID_PARAMS, "params.name (string) is required")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise _RpcError(INVALID_PARAMS, "params.arguments must be an object")
        try:
            return call_tool(name, args, default_root)
        except KeyError:
            raise _RpcError(INVALID_PARAMS, "unknown tool: " + name)
    raise _RpcError(METHOD_NOT_FOUND, "method not found: %s" % method)


def _process(msg: Any, default_root: str) -> Optional[Dict[str, Any]]:
    """Handle one decoded JSON-RPC object; returns the response or None."""
    if not isinstance(msg, dict):
        return _error(None, INVALID_REQUEST, "request must be an object")
    is_notification = "id" not in msg
    id_ = msg.get("id")
    if "method" not in msg:
        return None if ("result" in msg or "error" in msg) else _error(id_, INVALID_REQUEST, "method is required")
    method = msg["method"]
    if is_notification:
        return None  # notifications (initialized, cancelled, ...) never get an answer
    if isinstance(id_, bool) or not isinstance(id_, (str, int)) or msg.get("jsonrpc") != "2.0" \
            or not isinstance(method, str):
        return _error(id_ if isinstance(id_, (str, int)) and not isinstance(id_, bool) else None,
                      INVALID_REQUEST, "invalid JSON-RPC 2.0 request")
    try:
        return {"jsonrpc": "2.0", "id": id_, "result": _handle(method, msg.get("params"), default_root)}
    except _RpcError as exc:
        return _error(id_, exc.code, exc.message)
    except Exception as exc:
        _log("internal error in %s: %r" % (method, exc))
        return _error(id_, INTERNAL_ERROR, "internal error")


def _handle_line(line: bytes, default_root: str) -> Optional[str]:
    text = line.strip()
    if not text:
        return None
    try:
        msg = json.loads(text.decode("utf-8-sig") if text.startswith(b"\xef\xbb\xbf") else text.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):  # OZ-022: absurdly deep JSON is a parse error too
        return json.dumps(_error(None, PARSE_ERROR, "parse error"))
    if isinstance(msg, list):  # batch (2025-03-26 only)
        if not msg:
            return json.dumps(_error(None, INVALID_REQUEST, "empty batch"))
        out = [r for r in (_process(m, default_root) for m in msg) if r is not None]
        return json.dumps(out) if out else None
    resp = _process(msg, default_root)
    return json.dumps(resp) if resp is not None else None


def serve(stdin, stdout, default_root: str) -> None:
    """Serve MCP over line-delimited JSON-RPC until stdin closes. Bytes in, bytes out (UTF-8)."""
    rd = getattr(stdin, "buffer", stdin)
    wr = getattr(stdout, "buffer", stdout)
    while True:
        try:
            line = rd.readline()
        except (OSError, ValueError):
            return
        if not line:
            return
        if isinstance(line, str):
            line = line.encode("utf-8")
        try:
            reply = _handle_line(line, default_root)
        except Exception as exc:  # never die on one message
            _log("unexpected: %r" % (exc,))
            reply = json.dumps(_error(None, INTERNAL_ERROR, "internal error"))
        if reply is None:
            continue
        data = reply.encode("ascii") + b"\n"  # json.dumps escapes non-ASCII: no codec trouble on Windows
        try:
            try:
                wr.write(data)
            except TypeError:
                wr.write(data.decode("ascii"))
            wr.flush()
        except (OSError, ValueError):
            return  # client went away


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = os.getcwd()
    if len(args) >= 2 and args[0] in ("-C", "--root"):
        root = os.path.abspath(args[1])
    real_stdout = sys.stdout
    sys.stdout = sys.stderr  # stray prints can never corrupt the protocol stream
    try:
        serve(sys.stdin, real_stdout, root)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout = real_stdout
    return 0


# ------------------------------------------------------------ installation

SERVER_ENTRY = {"command": "gitseismo", "args": ["mcp"]}
MCP_FILE = ".mcp.json"


def _mcp_path(root: str, scope: str) -> str:
    if scope != "project":
        raise ValueError("unsupported scope %r (only 'project')" % scope)
    return os.path.join(root, MCP_FILE)


def _read_mcp(path: str) -> Tuple[Dict[str, Any], bool]:
    if not os.path.exists(path):
        return {}, False
    with open(path, "r", encoding="utf-8-sig") as fh:
        raw = fh.read()
    if not raw.strip():
        return {}, True
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError("%s is not valid JSON (%s); fix it and run again" % (path, exc))
    if not isinstance(data, dict):
        raise ValueError("%s must contain a JSON object" % path)
    servers = data.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        raise ValueError("%s: \"mcpServers\" must be an object" % path)
    return data, True


def _write_mcp(path: str, data: Dict[str, Any]) -> None:
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def install_mcp(root: str, scope: str = "project") -> Tuple[str, bool]:
    """Add the gitseismo server to ``.mcp.json``; keep other servers. Returns (path, changed)."""
    path = _mcp_path(root, scope)
    data, _ = _read_mcp(path)
    servers = data.setdefault("mcpServers", {})
    if servers.get(SERVER_NAME) == SERVER_ENTRY:
        return path, False
    servers[SERVER_NAME] = dict(SERVER_ENTRY, args=list(SERVER_ENTRY["args"]))
    _write_mcp(path, data)
    return path, True


def uninstall_mcp(root: str) -> Tuple[str, bool]:
    path = _mcp_path(root, "project")
    data, exists = _read_mcp(path)
    servers = data.get("mcpServers")
    if not exists or not isinstance(servers, dict) or SERVER_NAME not in servers:
        return path, False
    del servers[SERVER_NAME]
    if not servers:
        del data["mcpServers"]
    if data:
        _write_mcp(path, data)
    else:
        os.remove(path)
    return path, True


def client_snippets() -> Dict[str, Dict[str, str]]:
    """Copy-paste configuration for other MCP clients. Returns text only; writes nothing."""
    cursor = json.dumps({"mcpServers": {SERVER_NAME: SERVER_ENTRY}}, indent=2)
    vscode = json.dumps({"servers": {SERVER_NAME: dict(SERVER_ENTRY, type="stdio")}}, indent=2)
    codex = '[mcp_servers.gitseismo]\ncommand = "gitseismo"\nargs = ["mcp"]\n'
    return {
        "claude_code": {"path": ".mcp.json (or run the command)", "text": "claude mcp add gitseismo -- gitseismo mcp"},
        "cursor": {"path": ".cursor/mcp.json", "text": cursor},
        "codex": {"path": "~/.codex/config.toml", "text": codex},
        "vscode": {"path": ".vscode/mcp.json", "text": vscode},
    }
