"""Command line interface."""

from __future__ import annotations

import argparse
import csv
import re
import io
import json
import os
import pathlib
import sys
import webbrowser
from dataclasses import asdict
from typing import List, Optional

from . import __version__
from . import agent
from . import analysis as A
from . import review as R
from .config import ConfigError, load_config
from .gitlog import GitError, changed_files, range_skips, repo_root, run_git
from .html import render_html
from .model import _write_cache, build_model, cache_path, clear_cache, load_commits, load_model
from .text import Style, color_enabled, render_coupling, render_functions, render_hotspots, \
    render_misses, render_owners, render_review, render_risk, render_summary, render_trend, \
    render_who

EPILOG = """examples:
  gitseismo                       overview of the current repository
  gitseismo report --open         interactive HTML report
  gitseismo coupling src/api.py   what usually changes with this file
  gitseismo check                 did my edit forget a usual companion file?
  gitseismo review --base origin/main   risk score of a branch + who should review it
  gitseismo who src/billing       who knows this code (and are they still here)?
  gitseismo functions src/app.py  which functions change most, and together
  gitseismo trend                 is the code base getting healthier over time?
  gitseismo install mcp           let AI tools ask gitseismo (MCP server)
  gitseismo install claude        give Claude Code these hints while it edits
  gitseismo context --write AGENTS.md
docs: https://github.com/atg06/gitseismo"""


class CliError(Exception):
    """A clean, user-facing failure: message to stderr, exit code 2 (OZ-007/OZ-009)."""


def _points(value: str) -> int:
    n = _pos_int(value)
    if n < 2:  # OZ-027: a trend needs at least two snapshots
        raise argparse.ArgumentTypeError(f"must be at least 2 (got {n})")
    return n


def _pos_int(value: str) -> int:
    # OZ-007: --top / --depth must be positive integers
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid positive integer: {value!r}")
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer (got {n})")
    return n


def _score(value: str) -> int:
    # OZ-027: --fail-above takes a risk score between 0 and 100
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {value!r}")
    if not 0 <= n <= 100:
        raise argparse.ArgumentTypeError(f"must be between 0 and 100 (got {n})")
    return n


def _nonneg_int(value: str) -> int:
    # OZ-007: --max-commits; 0 means unlimited
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {value!r}")
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or a positive integer (got {n})")
    return n


def _common(top: bool) -> argparse.ArgumentParser:
    # Sub-commands get the same options with SUPPRESS defaults so that
    # `gitseismo -C repo report` and `gitseismo report -C repo` both work.
    d = (lambda v: v) if top else (lambda v: argparse.SUPPRESS)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-C", "--repo", default=d("."), metavar="PATH", help="repository to analyse (default: .)")
    common.add_argument("--since", default=d(None), help='only history after this date, e.g. "2 years ago" or 2024-01-01')
    common.add_argument("--max-commits", type=_nonneg_int, default=d(None), metavar="N",
                        help="analyse at most N newest commits (0 = unlimited; default from config)")
    common.add_argument("--no-cache", action="store_true", default=d(False), help="always re-read history")
    common.add_argument("--color", choices=["auto", "always", "never"], default=d("auto"))
    return common


def _parser() -> argparse.ArgumentParser:
    top_common = _common(True)
    common = _common(False)

    p = argparse.ArgumentParser(
        prog="gitseismo",
        description="Find the fault lines in your codebase: hotspots, hidden coupling and "
                    "knowledge risk from git history - and warn humans and AI agents about "
                    "files they forgot to change.",
        epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter, parents=[top_common],
    )
    p.add_argument("--version", action="version", version=f"gitseismo {__version__}")
    sub = p.add_subparsers(dest="cmd", metavar="command")

    s = sub.add_parser("summary", parents=[common], help="overview (default)")
    s.add_argument("--top", type=_pos_int, default=5)
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("report", parents=[common], help="write a self-contained interactive HTML report")
    s.add_argument("-o", "--output", default="gitseismo-report.html")
    s.add_argument("--open", action="store_true", help="open it in the browser")
    s.add_argument("--json", action="store_true", help="write the raw report data as JSON instead")

    s = sub.add_parser("hotspots", parents=[common], help="big files that keep changing")
    s.add_argument("--top", type=_pos_int, default=20)
    s.add_argument("--json", action="store_true")
    s.add_argument("--format", choices=["text", "json", "csv"], default="text")  # OZ-024

    s = sub.add_parser("coupling", parents=[common], help="files that change together")
    s.add_argument("file", nargs="?", help="show partners of this file only")
    s.add_argument("--top", type=_pos_int, default=20)
    s.add_argument("--json", action="store_true")
    s.add_argument("--format", choices=["text", "json", "csv"], default="text")  # OZ-024

    s = sub.add_parser("owners", parents=[common], help="knowledge map and truck factor per area")
    s.add_argument("--depth", type=_pos_int, default=1, help="directory depth of an area (default 1)")
    s.add_argument("--top", type=_pos_int, default=25)
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("risk", parents=[common], help="code nobody active knows any more")
    s.add_argument("--top", type=_pos_int, default=25)
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("check", parents=[common],
                       help="warn about files that usually change with your edit but are missing")
    s.add_argument("files", nargs="*", help="files to check (default: all uncommitted changes)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--staged", action="store_true", help="check the staged files (pre-commit)")
    g.add_argument("--base", metavar="REF", help="check everything changed since REF, e.g. origin/main (CI)")
    s.add_argument("--fail", action="store_true",
                   help="exit 1 when a miss reaches fail_confidence (default 0.7 lower bound)")
    s.add_argument("--fail-open", action="store_true",
                   help="on config, git or unexpected errors print a warning and exit 0 (never block a commit/CI)")
    s.add_argument("--min-confidence", type=float, metavar="X",
                   help="report threshold for the 95%% lower bound (default from config, 0.5)")
    s.add_argument("--format", choices=["text", "json", "markdown", "github", "sarif", "csv"], default="text")

    s = sub.add_parser("review", parents=[common],  # OZ-027
                       help="risk score of a change (PR/branch) and who should review it")
    s.add_argument("files", nargs="*", help="files to review (default: all uncommitted changes)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--staged", action="store_true", help="review the staged files")
    g.add_argument("--base", metavar="REF", help="review everything changed since REF, e.g. origin/main")
    s.add_argument("--author", metavar="NAME", help="author of the change, never suggested as reviewer "
                                                    "(default: git config user.name)")
    s.add_argument("--fail-above", type=_score, metavar="N",
                   help="exit 1 when the risk score is above N (0-100)")
    s.add_argument("--format", choices=["text", "json", "markdown", "github", "sarif"], default="text")
    s.add_argument("--json", action="store_true", help="same as --format json")

    s = sub.add_parser("who", parents=[common], help="who knows this file or folder?")  # OZ-027
    s.add_argument("path", help="file or folder (relative to -C)")
    s.add_argument("--top", type=_pos_int, default=5)
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("functions", parents=[common],  # OZ-027
                       help="which functions of a file change most and together")
    s.add_argument("file")
    s.add_argument("--top", type=_pos_int, default=10)
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("trend", parents=[common], help="how hotspots, truck factor and risk moved over time")  # OZ-027
    s.add_argument("--points", type=_points, default=8, help="number of snapshots (default 8)")
    s.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help="run the MCP server on stdio (for AI tools; see `install mcp`)", add_help=False)

    s = sub.add_parser("context", parents=[common],
                       help="generate a change-patterns block for AGENTS.md / CLAUDE.md")
    s.add_argument("--write", metavar="FILE", help="insert or update the block in FILE")
    s.add_argument("--top", type=_pos_int, default=10)

    s = sub.add_parser("install", parents=[common], help="install agent / git hooks")
    s.add_argument("target", choices=["claude", "git", "mcp", "all"])
    s.add_argument("--local", action="store_true",
                   help="claude: write .claude/settings.local.json (just you) instead of settings.json (team)")
    s.add_argument("--force", action="store_true", help="git: overwrite a pre-commit hook not made by gitseismo")

    s = sub.add_parser("uninstall", parents=[common], help="remove hooks installed by gitseismo")
    s.add_argument("target", choices=["claude", "git", "mcp", "all"])
    s.add_argument("--local", action="store_true")

    s = sub.add_parser("hook", help=argparse.SUPPRESS)
    s.add_argument("kind", choices=["claude-post", "claude-stop"])

    s = sub.add_parser("cache", parents=[common], help="manage the history cache")
    s.add_argument("action", choices=["clear", "build"], help="clear: delete cached models; build: build and cache the model now")
    s.add_argument("--release-lock", metavar="FILE", default=None,
                   help="build: delete this lock file when finished (even on error)")  # OZ-003
    return p


def _style(args) -> Style:
    force = {"always": True, "never": False}.get(getattr(args, "color", "auto"))
    return Style(color_enabled(sys.stdout, force))


def _dump(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=lambda o: asdict(o)))


def _mcp_argv(raw: List[str]) -> Optional[List[str]]:
    """`gitseismo mcp [-C PATH]` or `gitseismo -C PATH mcp`: the arguments for mcp_server.main, else None."""
    if raw[:1] == ["mcp"]:
        return raw[1:]
    if len(raw) >= 3 and raw[0] in ("-C", "--repo") and raw[2] == "mcp":
        return ["-C", raw[1]] + raw[3:]
    return None


def main(argv: Optional[List[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            # newline="\n": no CRLF translation on Windows, so JSON/CSV/SARIF bytes match on every OS
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover
            pass
    raw = list(sys.argv[1:] if argv is None else argv)
    mcp_args = _mcp_argv(raw)
    if mcp_args is not None:  # OZ-027: argparse must never print into the protocol stream
        from . import mcp_server

        return mcp_server.main(mcp_args)
    args = _parser().parse_args(argv)
    cmd = args.cmd or "summary"

    if cmd == "hook":
        return agent.run_claude_hook(args.kind)

    fail_open = cmd == "check" and getattr(args, "fail_open", False)
    lock = getattr(args, "release_lock", None) if (cmd == "cache" and args.action == "build") else None
    try:
        return _run(args, cmd)
    except CliError as exc:
        if fail_open:  # OZ-009
            print(f"gitseismo: warning: {exc} (not blocking)", file=sys.stderr)
            return 0
        print(f"gitseismo: {exc}", file=sys.stderr)
        return 2
    except (GitError, ConfigError) as exc:
        if fail_open:
            print(f"gitseismo: warning: {exc} (not blocking)", file=sys.stderr)
            return 0
        print(f"gitseismo: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        if not fail_open:
            raise
        print(f"gitseismo: warning: unexpected error: {exc.__class__.__name__}: {exc} (not blocking)",
              file=sys.stderr)
        return 0
    finally:
        if lock:  # OZ-003: always release the build lock
            try:
                if os.path.isfile(lock):
                    os.remove(lock)
            except OSError:
                pass


def _run(args, cmd: str) -> int:
    base_dir = os.path.abspath(args.repo)  # relative -C is relative to cwd; relative files to this dir (OZ-009)
    if not os.path.isdir(base_dir):
        raise CliError(f"{args.repo}: not a directory")  # OZ-007
    root = repo_root(base_dir)
    cfg = load_config(root)
    if args.since:
        cfg.since = args.since
    if getattr(args, "max_commits", None) is not None:
        cfg.max_commits = args.max_commits  # 0 = unlimited (OZ-007)
    st = _style(args)

    if cmd == "cache":
        if args.action == "build":  # OZ-003
            model = build_model(root, cfg)
            _write_cache(cache_path(root, cfg), model)
            print(f"cache built ({model.commits_analyzed:,} commits, {len(model.files):,} files)")
            return 0
        print(f"removed {clear_cache(root)} cache file(s)")
        return 0
    if cmd in ("install", "uninstall"):
        return _install(cmd, args, root)
    if cmd == "functions":
        return _functions(args, root, cfg, st, base_dir)
    if cmd == "trend":
        return _trend(args, root, cfg, st)

    model = load_model(root, cfg, use_cache=not args.no_cache)

    if cmd == "summary":
        if getattr(args, "json", False):
            _dump({"summary": A.summary(model, cfg), "hotspots": A.hotspots(model, cfg, args.top),
                   "coupling": A.couplings(model, cfg, args.top),
                   "owners": A.ownership(model, cfg)})
        else:
            print(render_summary(model, cfg, st, top=getattr(args, "top", 5)))
        return 0

    if cmd == "report":
        out = os.path.abspath(args.output)
        if args.json:
            from .html import report_data

            text = json.dumps(report_data(model, cfg), indent=2, ensure_ascii=False)
            if args.output == "gitseismo-report.html":
                out = os.path.abspath("gitseismo-report.json")
        else:
            text = render_html(model, cfg)
        agent.atomic_write(out, text)
        print(f"wrote {out}")
        if args.open:
            webbrowser.open(pathlib.Path(out).as_uri())  # OZ-008
        return 0

    if cmd == "hotspots":
        if args.json or args.format == "json":
            _dump(A.hotspots(model, cfg, args.top))
        elif args.format == "csv":  # OZ-024
            _csv(["path", "score", "revisions", "loc", "complexity", "churn", "authors", "last_change"],
                 [[h.path, f"{h.score:.4f}", h.revisions, h.loc, "" if h.complexity is None else h.complexity,
                   h.churn, h.authors, _iso(h.last_ts)] for h in A.hotspots(model, cfg, args.top)])
        else:
            print(render_hotspots(model, cfg, st, args.top))
        return 0

    if cmd == "coupling":
        path = None
        if args.file:
            path = agent.relpath_in_repo(root, args.file, base_dir)
            if path is None:
                raise CliError(f"{args.file} is not inside {root}")
        if args.json or args.format == "json":
            _dump(A.companions_of(model, cfg, path, min_confidence=0.0)[:args.top] if path
                  else A.couplings(model, cfg, args.top))
        elif args.format == "csv":  # OZ-024
            if path:
                _csv(["source", "target", "confidence", "lower_bound", "shared", "source_revisions"],
                     [[c.source, c.target, f"{c.confidence:.4f}", f"{c.lower:.4f}", c.shared, c.source_revisions]
                      for c in A.companions_of(model, cfg, path, min_confidence=0.0)[:args.top]])
            else:
                _csv(["a", "b", "shared", "degree", "strength", "conf_ab", "conf_ba", "cross_dir", "expected"],
                     [[c.a, c.b, c.shared, f"{c.degree:.4f}", f"{c.strength:.4f}", f"{c.conf_ab:.4f}",
                       f"{c.conf_ba:.4f}", str(c.cross_dir).lower(), str(c.expected).lower()]
                      for c in A.couplings(model, cfg, args.top)])
        else:
            print(render_coupling(model, cfg, st, args.top, path))
        return 0

    if cmd == "owners":
        rows = A.ownership(model, cfg, depth=args.depth)
        if args.json:
            _dump(rows[:args.top])
        else:
            print(render_owners(model, cfg, st, depth=args.depth, top=args.top))
        return 0

    if cmd == "risk":
        if args.json:
            _dump(A.knowledge_risk(model, cfg)[:args.top])
        else:
            print(render_risk(model, cfg, st, args.top))
        return 0

    if cmd == "check":
        return _check(args, root, cfg, model, st, base_dir)

    if cmd == "review":
        return _review(args, root, cfg, model, st, base_dir)

    if cmd == "who":
        return _who(args, root, cfg, model, st, base_dir)

    if cmd == "context":
        block = agent.render_context(model, cfg, top=args.top)
        if args.write:
            target = args.write if os.path.isabs(args.write) else os.path.join(os.getcwd(), args.write)
            try:  # OZ-011
                changed = agent.write_context(target, block)
            except (ValueError, OSError) as e:  # OZ-011 (UnicodeDecodeError is a ValueError)
                print(f"gitseismo: {e}", file=sys.stderr)
                return 2
            print(f"{'updated' if changed else 'unchanged'} {target}")
        else:
            sys.stdout.write(block)
        return 0
    return 0  # pragma: no cover


def _iso(ts: int) -> str:
    import time

    return time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else ""


_NUM_RX = re.compile(r"^[+-]?\d+(\.\d+)?$")


def _csv_cell(v):
    """OZ-024: text cells a spreadsheet would run as a formula get a leading apostrophe (same rule as html.py)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    s = "" if v is None else str(v)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r") and not _NUM_RX.match(s):
        return "'" + s
    return s


def _csv(header: List[str], rows: List[list]) -> None:
    """OZ-024: RFC 4180 CSV on stdout (stdlib csv, \\n line ends)."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows([[_csv_cell(v) for v in r] for r in rows])
    sys.stdout.write(buf.getvalue())


def _change_set(args, root: str, base_dir: str) -> List[str]:
    """Files named on the command line, or staged / since --base / uncommitted (OZ-009)."""
    if args.base and not run_git(["rev-parse", "--verify", "-q", args.base + "^{commit}"],
                                 cwd=root, check=False).strip():
        raise CliError(f"--base: unknown ref '{args.base}'")
    if args.files:
        changed = []
        for f in args.files:
            rel = agent.relpath_in_repo(root, f, base_dir)  # relative to -C, else cwd
            if rel is None:
                raise CliError(f"{f} is not inside the repository {root}")
            changed.append(rel)
        return changed
    return changed_files(root, staged=args.staged, base=args.base)


def _check(args, root, cfg, model, st, base_dir=None) -> int:
    if args.min_confidence is not None:
        cfg.min_confidence = args.min_confidence
    base_dir = base_dir or os.getcwd()
    changed = _change_set(args, root, base_dir)
    skips = range_skips(root, args.base) if args.base else set()  # OZ-025: Gitseismo-Skip trailers
    misses, suppressed = R.filter_misses(A.missing_companions(model, cfg, changed), cfg, skips)
    failing = [m for m in misses if m.lower >= cfg.fail_confidence]
    if args.format == "json":
        _dump({"changed": changed, "missing": misses, "fail_confidence": cfg.fail_confidence,
               "failing": [m.target for m in failing], "suppressed": [m.target for m in suppressed]})
    elif args.format == "sarif":  # OZ-024
        results = [_sarif_miss(m, args.fail and m in failing) for m in misses]
        _dump(sarif_log(results))
    elif args.format == "csv":  # OZ-024
        _csv(["target", "source", "confidence", "lower_bound", "shared", "source_revisions", "strong"],
             [[m.target, m.because_of[0].source, f"{m.confidence:.4f}", f"{m.lower:.4f}", m.shared,
               m.because_of[0].source_revisions, str(m in failing).lower()] for m in misses])
    elif args.format in ("markdown", "github"):
        md = _markdown(misses, changed, cfg, len(suppressed))
        print(md)
        if args.format == "github":
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with open(summary, "a", encoding="utf-8") as fh:
                    fh.write(md + "\n")
            prefix = _gh_prefix(root)
            for m in misses:
                why = m.because_of[0]
                level = "error" if (args.fail and m in failing) else "warning"
                msg = _gh_data(f"{m.target} usually changes with {why.source} "
                               f"({why.shared} of {why.source_revisions} commits) but was not changed")
                print(f"::{level} file={_gh_prop(prefix + why.source)},title={_gh_prop('gitseismo: missing companion file')}::{msg}")
    else:
        print(render_misses(misses, cfg, st, changed, suppressed=len(suppressed)))
    return 1 if (args.fail and failing) else 0


# ------------------------------------------------------------------ SARIF (OZ-024)

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
INFO_URI = "https://github.com/atg06/gitseismo"
SARIF_RULES = [
    {"id": "GS001", "name": "missing-companion",
     "shortDescription": {"text": "A file that usually changes with this change is missing"},
     "fullDescription": {"text": "Git history shows that another file changed in most commits that touched "
                                 "one of the changed files, but it is not part of this change."},
     "helpUri": INFO_URI, "defaultConfiguration": {"level": "warning"}},
    {"id": "GS002", "name": "high-risk-change",
     "shortDescription": {"text": "This change has a high risk score"},
     "fullDescription": {"text": "The change touches hotspots, code few active people know, or widely "
                                 "spread files (see docs/METRICS.md for the score)."},
     "helpUri": INFO_URI, "defaultConfiguration": {"level": "warning"}},
]


def _sarif_location(path: str) -> dict:
    return {"physicalLocation": {"artifactLocation": {"uri": path.replace("\\", "/"), "uriBaseId": "%SRCROOT%"},
                                 "region": {"startLine": 1}}}


def sarif_log(results: List[dict]) -> dict:
    """SARIF 2.1.0 log with one run (OZ-024)."""
    return {"$schema": SARIF_SCHEMA, "version": "2.1.0",
            "runs": [{"tool": {"driver": {"name": "gitseismo", "version": __version__,
                                          "informationUri": INFO_URI, "rules": SARIF_RULES}},
                      "results": results}]}


def _sarif_miss(m, error: bool) -> dict:
    why = m.because_of[0]
    return {"ruleId": "GS001", "ruleIndex": 0, "level": "error" if error else "warning",
            "message": {"text": f"{m.target} usually changes with {why.source} "
                                f"({why.shared} of {why.source_revisions} commits) but was not changed"},
            "locations": [_sarif_location(why.source)]}


def _sarif_review(res: dict, error: bool) -> List[dict]:
    results = []
    for m in res["misses"]:
        why = m["because_of"][0]
        results.append({"ruleId": "GS001", "ruleIndex": 0, "level": "warning",
                        "message": {"text": f"{m['target']} usually changes with {why['source']} "
                                            f"({why['shared']} of {why['source_revisions']} commits) but was not changed"},
                        "locations": [_sarif_location(why["source"])]})
    if res["level"] == "high" and res["changed"]:
        hot = res["touched_hotspots"]
        where = hot[0]["path"] if hot else res["changed"][0]
        worst = sorted(res["components"], key=lambda c: -c["weight"] * c["score"])[0]
        results.append({"ruleId": "GS002", "ruleIndex": 1, "level": "error" if error else "warning",
                        "message": {"text": f"risk score {res['score']}/100 ({res['level']}); "
                                            f"largest factor: {worst['name']} - {worst['reason']}"},
                        "locations": [_sarif_location(where)]})
    return results


# ------------------------------------------------------------- v2 commands (OZ-027)

def _git_user(root: str) -> Optional[str]:
    name = run_git(["config", "user.name"], cwd=root, check=False).strip()
    return name or None


def _review(args, root, cfg, model, st, base_dir) -> int:
    changed = _change_set(args, root, base_dir)
    skips = range_skips(root, args.base) if args.base else set()  # OZ-025
    author = args.author or _git_user(root)
    res = R.review_change(model, cfg, changed, author, skips=skips)
    over = args.fail_above is not None and res["score"] > args.fail_above
    fmt = "json" if args.json else args.format
    if fmt == "json":
        res = dict(res, fail_above=args.fail_above, failing=over)
        _dump(res)
    elif fmt == "sarif":  # OZ-024
        _dump(sarif_log(_sarif_review(res, over)))
    elif fmt in ("markdown", "github"):
        md = _review_markdown(res, args.base)
        print(md)
        if fmt == "github":
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with open(summary, "a", encoding="utf-8") as fh:
                    fh.write(md + "\n")
            prefix = _gh_prefix(root)
            for r in _sarif_review(res, over):
                loc = r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
                level = "error" if r["level"] == "error" else "warning"
                title = "missing companion file" if r["ruleId"] == "GS001" else "high-risk change"
                print(f"::{level} file={_gh_prop(prefix + loc)},title={_gh_prop('gitseismo: ' + title)}::"
                      f"{_gh_data(r['message']['text'])}")
    else:
        print(render_review(res, cfg, st, args.base))
    return 1 if over else 0


def _review_markdown(res: dict, base: Optional[str]) -> str:
    icon = {"low": "🟢", "medium": "🟡", "high": "🔴"}[res["level"]]
    lines = ["### gitseismo review", "",
             f"{icon} **Risk {res['score']}/100 ({res['level']})** - {len(res['changed'])} changed file(s)"
             + (f" against {_md_code(base)}" if base else ""), "",
             "| Component | Weight | Score | Why |", "|---|---|---|---|"]
    for c in res["components"]:
        lines.append(f"| {c['name']} | {c['weight']:.2f} | {c['score']:.2f} | {c['reason'].replace('|', '/')} |")
    if res["misses"]:
        lines += ["", f"**Missing companions ({len(res['misses'])}):**"]
        for m in res["misses"][:10]:
            why = m["because_of"][0]
            lines.append(f"- {_md_code(m['target'])} - {why['shared']} of {why['source_revisions']} commits "
                         f"touching {_md_code(why['source'])}")
    if res["suppressed"]:
        lines += ["", f"_{len(res['suppressed'])} suppressed_"]
    if res["reviewers"]:
        lines += ["", "**Suggested reviewers:** " + ", ".join(r["name"] for r in res["reviewers"])]
    return "\n".join(lines)


def _who(args, root, cfg, model, st, base_dir) -> int:
    full = args.path if os.path.isabs(args.path) else os.path.join(base_dir, args.path)
    if os.path.realpath(full) == os.path.realpath(root):
        rel = ""  # the whole repository
    else:
        rel = agent.relpath_in_repo(root, args.path, base_dir)
        if rel is None:
            raise CliError(f"{args.path} is not inside the repository {root}")
    rows = R.who_knows(model, cfg, rel, top=args.top)
    if args.json:
        _dump({"path": rel or ".", "people": rows,
               "nobody_active": bool(rows) and not any(r["active"] for r in rows)})
    else:
        print(render_who(rows, rel or ".", st))
    return 0


def _functions(args, root, cfg, st, base_dir) -> int:
    from . import complexity as C
    from . import symbols as S

    if os.path.isdir(os.path.join(base_dir, args.file)):  # OZ-027
        raise CliError(f"functions expects a file, got a directory: {args.file}")
    rel = agent.relpath_in_repo(root, args.file, base_dir)
    if rel is None:
        raise CliError(f"{args.file} is not inside the repository {root}")
    full = os.path.join(root, *rel.split("/"))
    if not os.path.isfile(full) and not run_git(["log", "-1", "--format=%H", "--", rel],
                                                cwd=root, check=False).strip():
        raise CliError(f"{args.file} does not exist in the work tree or history")
    res = S.function_history(root, rel, cfg)
    cx = C.file_complexity(full) if os.path.isfile(full) else None
    trend = C.complexity_trend(root, rel) if res["supported"] else []
    if args.json:
        out = dict(res, functions=res["functions"][:args.top], pairs=res["pairs"][:args.top],
                   complexity=cx, complexity_trend=trend)
        if not res["supported"]:
            out["message"] = f"function analysis is not supported for {rel}"
        _dump(out)
    else:
        print(render_functions(res, cx, trend, st, args.top))
    return 0


def _trend(args, root, cfg, st) -> int:
    from . import trend as T

    commits = load_commits(root, cfg, use_cache=not args.no_cache)
    snaps = T.snapshots(commits, cfg, root, points=args.points)
    summ = T.summarize(snaps)
    if args.json:
        _dump({"snapshots": snaps, "summary": summ})
    else:
        print(render_trend(snaps, summ, st))
    return 0


def _gh_prefix(root: str) -> str:
    """OZ-009: when the repo was checked out in a sub-folder of GITHUB_WORKSPACE, annotation paths
    must be relative to the workspace. Returns "sub/dir/" or "" ."""
    ws = os.environ.get("GITHUB_WORKSPACE")
    if not ws:
        return ""
    try:
        rel = os.path.relpath(os.path.realpath(root), os.path.realpath(ws))
    except ValueError:
        return ""
    if rel in (os.curdir, os.pardir) or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        return ""
    return rel.replace(os.sep, "/") + "/"


def _gh_data(text: str) -> str:
    """Escape a GitHub Actions workflow-command message."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _gh_prop(text: str) -> str:
    """Escape a GitHub Actions workflow-command property value."""
    return _gh_data(text).replace(":", "%3A").replace(",", "%2C")


def _md_code(text: str) -> str:
    """Inline code for Markdown tables: no pipes, backticks or newlines can break out."""
    clean = text.replace("\r", " ").replace("\n", " ").replace("|", "\\|").replace("`", "'")
    return f"`{clean}`"


def _markdown(misses, changed, cfg, suppressed: int = 0) -> str:
    note = f" ({suppressed} suppressed)" if suppressed else ""  # OZ-025
    if not misses:
        return f"### gitseismo\n\n✅ No usual companion files are missing ({len(changed)} changed files checked){note}."
    lines = ["### gitseismo", "",
             f"⚠️ **{len(misses)} file(s)** usually change together with this change but were not touched:", "",
             "| Missing file | Usually changes with | History |", "|---|---|---|"]
    for m in misses:
        why = m.because_of[0]
        lines.append(f"| {_md_code(m.target)} | {_md_code(why.source)} | {why.shared} of {why.source_revisions} commits "
                     f"({why.confidence * 100:.0f}%) |")
    if suppressed:
        lines += ["", f"_{suppressed} suppressed_"]
    lines += ["", "_Mined from git history. Ignore if this change really does not need them._"]
    return "\n".join(lines)


def _install(cmd: str, args, root: str) -> int:
    targets = ["claude", "git", "mcp"] if args.target == "all" else [args.target]
    code = 0
    any_changed = False

    def _flush_warnings() -> None:  # OZ-012: agent clears LAST_WARNINGS on every call
        for w in list(getattr(agent, "LAST_WARNINGS", [])):
            print(f"gitseismo: warning: {w}", file=sys.stderr)

    for t in targets:
        try:
            if t == "claude":
                fn = agent.install_claude if cmd == "install" else agent.uninstall_claude
                path, changed = fn(root, local=args.local)
            elif t == "mcp":  # OZ-027
                from . import mcp_server

                path, changed = (mcp_server.install_mcp(root) if cmd == "install"
                                 else mcp_server.uninstall_mcp(root))
            else:
                if cmd == "install":
                    path, changed = agent.install_git(root, force=args.force)
                else:
                    path, changed = agent.uninstall_git(root)
        except (OSError, ValueError) as exc:
            _flush_warnings()  # OZ-012
            print(f"gitseismo: {exc}", file=sys.stderr)
            code = 1
            continue
        _flush_warnings()  # OZ-012
        any_changed = any_changed or (changed and t == "claude")
        if cmd == "uninstall" and t == "git" and not changed:  # OZ-012: say why nothing was removed
            if not os.path.isfile(path):
                print("git: not installed")
            else:
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        ours = agent.HOOK_MARK_LINE in fh.read()
                except OSError:
                    ours = True
                if ours:
                    print(f"git: already up to date ({path})")
                else:
                    print(f"git: left alone ({path} was not installed by gitseismo)")
            continue
        if cmd == "uninstall" and not changed:  # OZ-012: same wording for every target
            print(f"{t}: not installed")
            continue
        verb = ("installed" if cmd == "install" else "removed") if changed else "already up to date"
        print(f"{t}: {verb} ({path})")
    if cmd == "install" and code == 0 and "mcp" in targets:
        _print_mcp_snippets()
    if cmd == "install" and code == 0 and "claude" in targets:
        if any_changed:  # OZ-012: only when something actually changed
            print("Claude Code will now get co-change hints after edits and one reminder before it "
                  "stops if a usual companion file was missed.")
        print("Make sure `gitseismo` is on PATH.")
    return code


def _print_mcp_snippets() -> None:
    """OZ-027: short copy-paste setup for the MCP clients that have no project file we write."""
    from . import mcp_server

    snips = mcp_server.client_snippets()
    print("MCP server ready for Claude Code (.mcp.json). Other clients:")
    for key, label in (("cursor", "Cursor"), ("codex", "Codex"), ("vscode", "VS Code")):
        snip = snips.get(key)
        if not snip:
            continue
        text = snip["text"]
        if key == "codex":  # OZ-022: TOML must stay multi-line to be valid
            print(f"  {label} ({snip['path']}):")
            print("".join("    " + ln + "\n" for ln in text.strip().splitlines()), end="")
            continue
        try:
            text = json.dumps(json.loads(text))
        except ValueError:
            text = " ".join(line.strip() for line in text.strip().splitlines())
        print(f"  {label} ({snip['path']}): {text}")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
