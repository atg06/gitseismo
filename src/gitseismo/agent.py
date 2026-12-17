"""Integrations for AI coding agents and git hooks.

Design rules:
* Hooks fail open. A bug or missing git must never block an agent or a commit
  except for the one thing the user asked for (missing companions).
* Installers are idempotent: running them twice gives the same files as once.
* Files are written atomically (temp file + rename).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import analysis as A
from .config import Config, load_config
from .gitlog import GitError, changed_files, git_dir, repo_root, run_git
from .model import Model, has_cache, load_model

HOOK_MARK_LINE = "managed by `gitseismo install git`"  # OZ-012: the only text that identifies our hook
BACKUP_NAME = "pre-commit.gitseismo-backup"  # OZ-012
LAST_WARNINGS: List[str] = []  # OZ-012: extra notes from the last install/uninstall call; cli prints them
CLAUDE_POST_CMD = "gitseismo hook claude-post"
CLAUDE_STOP_CMD = "gitseismo hook claude-stop"
CLAUDE_MATCHER = "Edit|MultiEdit|Write|NotebookEdit"
CONTEXT_START = "<!-- gitseismo:start -->"
CONTEXT_END = "<!-- gitseismo:end -->"
MAX_HINTS = 5


def _default_mode() -> int:
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def atomic_write(path: str, text: str, mode: Optional[int] = None) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    if mode is None:
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)  # keep an existing file's permissions
        except OSError:
            mode = _default_mode()
    fd, tmp = tempfile.mkstemp(prefix=".gitseismo-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def relpath_in_repo(root: str, path: str, cwd: Optional[str] = None) -> Optional[str]:
    if not path:
        return None
    if not os.path.isabs(path):
        path = os.path.join(cwd or root, path)
    path = os.path.realpath(path)
    real_root = os.path.realpath(root)
    try:
        rel = os.path.relpath(path, real_root)
    except ValueError:  # different drive on Windows
        return None
    if rel == os.curdir or rel.startswith(os.pardir + os.sep) or rel == os.pardir:
        return None
    return rel.replace(os.sep, "/")


# ------------------------------------------------------------- hint texts

def hint_for_file(model: Model, cfg: Config, rel: str) -> Optional[str]:
    comps = A.companions_of(model, cfg, rel)
    if cfg.ignore_pairs:  # OZ-025: silenced pairs never produce a hint
        from .review import pair_ignored

        comps = [c for c in comps if not pair_ignored(cfg, c.source, c.target)]
    comps = comps[:MAX_HINTS]
    if not comps:
        return None
    lines = [f"gitseismo: in this repo's history, `{rel}` usually changes together with:"]
    for c in comps:
        lines.append(f"- `{c.target}` (changed in {c.shared} of the {c.source_revisions} commits that touched it)")
    lines.append("Check whether this change needs matching updates there. Skip any that do not apply.")
    return "\n".join(lines)


def misses_text(misses: Sequence[A.Miss], limit: int = 8) -> str:
    lines = ["gitseismo: these files usually change together with files you edited in this session, but are unchanged:"]
    for m in misses[:limit]:
        why = m.because_of[0]
        lines.append(f"- `{m.target}` - changed in {why.shared} of {why.source_revisions} commits that touched `{why.source}`")
    lines.append("Update them if this change needs it. If not, it is fine to stop; say briefly why they were not needed.")
    return "\n".join(lines)


# ------------------------------------------------------------ claude hooks

def _read_stdin_json() -> Dict[str, Any]:
    try:
        # Claude Code sends UTF-8; do not let a Windows ANSI code page mangle paths.
        buf = getattr(sys.stdin, "buffer", None)
        raw = buf.read().decode("utf-8", "replace") if buf is not None else sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


HOOK_INLINE_BUILD_COMMITS = 4000  # bigger cold repos are analysed in the background


def _hook_model(root: str, cfg: Config) -> Optional[Model]:
    """Return the model quickly. On a cold cache of a big repository, start a
    background build and return None, so no edit ever waits for a long analysis."""
    if has_cache(root, cfg):
        return load_model(root, cfg)
    count = run_git(["rev-list", "--count", "--no-merges", "HEAD"], cwd=root, check=False).strip()
    try:
        n = int(count)
    except ValueError:
        return None  # no commits yet
    if n <= HOOK_INLINE_BUILD_COMMITS:
        return load_model(root, cfg)
    start_background_build(root)
    return None


def start_background_build(root: str) -> bool:
    """Start ``gitseismo cache build`` detached, at most once at a time per repository. (OZ-010)"""
    lock = ""
    created = False
    try:
        folder = os.path.join(git_dir(root), "gitseismo")
        lock = os.path.join(folder, "build.lock")
        os.makedirs(folder, exist_ok=True)
        try:
            if time.time() - os.path.getmtime(lock) >= 900:  # stale lock of a dead build
                os.remove(lock)
        except OSError:
            pass
        try:
            # O_EXCL: of several parallel hooks, exactly one gets the lock.
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            created = True
        except FileExistsError:
            return False  # a build is already running
        kwargs: Dict[str, Any] = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, cwd=root, close_fds=True)
        if os.name == "nt":  # pragma: no cover - Windows only
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen([sys.executable, "-m", "gitseismo", "cache", "build", "-C", root,
                          "--release-lock", lock], **kwargs)
        return True
    except (OSError, GitError, ValueError):
        if created:  # the build never started: do not block the next attempt for 15 minutes
            try:
                os.remove(lock)
            except OSError:
                pass
        return False


def claude_post(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """PostToolUse: after an edit, tell the agent which files usually change with it."""
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return None
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
    if not isinstance(path, str) or not path:
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not os.path.isdir(cwd):
        cwd = os.getcwd()
    start = os.path.dirname(path) if os.path.isabs(path) else cwd
    # A new file may sit in a folder that does not exist yet: walk up to one that does.
    while start and not os.path.isdir(start):
        parent = os.path.dirname(start)
        if parent == start:
            break
        start = parent
    try:
        root = repo_root(start if os.path.isdir(start) else cwd)
    except GitError:
        return None
    rel = relpath_in_repo(root, path, cwd)
    if not rel:
        return None
    session = _session(root, payload.get("session_id"))
    if session:
        session.record_edit(rel)
    cfg = load_config(root)
    model = _hook_model(root, cfg)
    if model is None:
        return None
    text = hint_for_file(model, cfg, rel)
    if not text:
        return None
    if session and not session.first_time("post:" + rel):
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}


def claude_stop(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Stop: block once if high-confidence companions of this session's edits are missing.

    Only files this session edited (recorded by the PostToolUse hook) count, so the
    agent is never asked about changes the user made.
    """
    if payload.get("stop_hook_active"):
        return None  # we already asked once in this turn: never loop
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not os.path.isdir(cwd):
        cwd = os.getcwd()
    try:
        root = repo_root(cwd)
    except GitError:
        return None
    session = _session(root, payload.get("session_id"))
    if session is None:
        return None
    edited = session.edits()
    if not edited:
        return None
    changed = changed_files(root)
    mine = [f for f in changed if f in edited]
    if not mine:
        return None
    cfg = load_config(root)
    model = _hook_model(root, cfg)  # cold big repo: background build, never wait at the end of a turn
    if model is None:
        return None
    from .review import filter_misses  # OZ-025

    kept, _suppressed = filter_misses(A.missing_companions(model, cfg, mine, ignore=set(changed)), cfg)
    misses = [m for m in kept if m.lower >= cfg.fail_confidence]
    if not misses:
        return None
    key = "stop:" + ",".join(sorted(m.target for m in misses)) + "|" + ",".join(sorted(mine))
    if not session.first_time(key):
        return None
    return {"decision": "block", "reason": misses_text(misses)}


class _Session:
    """Per-session memory under .git/gitseismo/sessions/<id>/.

    * edits.txt is append-only (one path per line): safe for parallel hooks.
    * "said" markers are created with O_EXCL, so two parallel hooks can never
      both decide that they are first.
    """

    def __init__(self, folder: str):
        self.folder = folder

    def record_edit(self, rel: str) -> None:
        try:
            with open(os.path.join(self.folder, "edits.txt"), "a", encoding="utf-8") as fh:
                fh.write(rel.replace("\n", " ") + "\n")
        except OSError:
            pass

    def edits(self) -> set:
        try:
            with open(os.path.join(self.folder, "edits.txt"), "r", encoding="utf-8") as fh:
                return {line.rstrip("\n") for line in fh if line.strip()}
        except OSError:
            return set()

    def first_time(self, key: str) -> bool:
        marker = os.path.join(self.folder, "said-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24])
        try:
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.close(fd)
            return True
        except FileExistsError:
            return False
        except OSError:
            return True


def _session(root: str, session_id: Any) -> Optional[_Session]:
    if not isinstance(session_id, str) or not session_id:
        return None
    safe = "".join(ch for ch in session_id if ch.isalnum() or ch in "-_")[:80]
    if not safe:
        return None
    try:
        base = os.path.join(git_dir(root), "gitseismo", "sessions")
        folder = os.path.join(base, safe)
        if not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
            _prune_sessions(base)
        return _Session(folder)
    except (OSError, GitError):
        return None


def _prune_sessions(base: str, max_age_days: float = 14) -> None:
    cutoff = time.time() - max_age_days * 86400
    try:
        for entry in os.scandir(base):
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry.path, ignore_errors=True)
    except OSError:
        pass


def run_claude_hook(kind: str) -> int:
    """Always returns 0; prints either one valid JSON object or nothing. (OZ-010)"""
    try:
        payload = _read_stdin_json()
        if kind == "claude-post":
            result = claude_post(payload)
        elif kind == "claude-stop":
            result = claude_stop(payload)
        else:
            result = None
        if result:
            sys.stdout.write(json.dumps(result))  # ASCII-only JSON: safe on any Windows code page
            sys.stdout.flush()
    except Exception as exc:  # fail open, but leave a trace for debugging
        if os.environ.get("GITSEISMO_DEBUG"):
            print(f"gitseismo hook error: {exc!r}", file=sys.stderr)
    return 0


# ---------------------------------------------------------------- context

def render_context(model: Model, cfg: Config, top: int = 10) -> str:
    """A compact block for AGENTS.md / CLAUDE.md: the repo's unwritten rules."""
    rules: List[Tuple[str, A.Companion]] = []
    nb = model.neighbors()
    for path in sorted(model.files):
        for c in A.companions_of(model, cfg, path, nb, min_confidence=max(cfg.min_confidence, 0.6)):
            rules.append((path, c))
    rules.sort(key=lambda pc: (-pc[1].lower, -pc[1].shared, pc[0], pc[1].target))
    hot = A.hotspots(model, cfg, top)
    lines = [
        CONTEXT_START,
        "## Change patterns (generated by gitseismo)",
        "",
        f"Mined from {model.commits_analyzed:,} commits. Regenerate with `gitseismo context --write <file>`.",
        "",
    ]
    if rules:
        lines.append("When you change the file on the left, check the file on the right too:")
        lines.append("")
        for path, c in rules[: top * 2]:
            lines.append(f"- `{path}` → `{c.target}` ({c.shared}/{c.source_revisions} commits)")
        lines.append("")
    if hot:
        lines.append("Hotspots (large, frequently changed; edit with extra care and run their tests):")
        lines.append("")
        for h in hot:
            lines.append(f"- `{h.path}` ({h.revisions} commits, {h.loc:,} lines)")
        lines.append("")
    if not rules and not hot:
        lines.append("Not enough history yet to find patterns.")
        lines.append("")
    lines.append(CONTEXT_END)
    return "\n".join(lines) + "\n"


def write_context(path: str, block: str) -> bool:
    """Insert or replace the generated block. Returns True if the file changed.

    Raises ValueError (and never touches the file) when the markers are damaged. (OZ-011)
    """
    old = ""
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8", newline="") as fh:
                old = fh.read()
        except UnicodeDecodeError:
            raise ValueError(f"{path}: the file is not valid UTF-8, so it was left untouched.") from None
    nl = "\r\n" if "\r\n" in old else "\n"
    body = block.replace("\r\n", "\n").replace("\n", nl)
    starts, ends = old.count(CONTEXT_START), old.count(CONTEXT_END)
    if starts == 1 and ends == 1 and old.index(CONTEXT_START) < old.index(CONTEXT_END):
        start = old.index(CONTEXT_START)
        end = old.index(CONTEXT_END) + len(CONTEXT_END)
        if old[end:end + len(nl)] == nl:
            end += len(nl)
        new = old[:start] + body + old[end:]
    elif starts or ends:
        if starts > 1 or ends > 1:
            problem = f"{CONTEXT_START} appears {starts} time(s) and {CONTEXT_END} appears {ends} time(s)"
        elif starts != ends:
            problem = f"only {CONTEXT_START if starts else CONTEXT_END} is present; its pair is missing"
        else:
            problem = f"{CONTEXT_END} comes before {CONTEXT_START}"
        raise ValueError(
            f"{path}: cannot update the gitseismo block ({problem}). "
            "The file was left untouched. Fix or delete the two marker lines by hand, then run again."
        )
    elif old:
        sep = "" if old.endswith(nl + nl) else (nl if old.endswith(nl) else nl + nl)
        new = old + sep + body
    else:
        new = body
    if new == old:
        return False
    atomic_write(path, new)
    return True


# ------------------------------------------------------------- installers

def _load_json(path: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8-sig") as fh:  # tolerate a BOM
        text = fh.read()
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not contain a JSON object")
    return data


def _is_ours(handler: Any) -> bool:
    return isinstance(handler, dict) and isinstance(handler.get("command"), str) \
        and handler["command"].strip().startswith("gitseismo hook ")


def _reset_warnings() -> None:
    del LAST_WARNINGS[:]  # keep the same list object: cli holds a reference


def _claude_path(root: str, local: bool) -> str:
    return os.path.join(root, ".claude", "settings.local.json" if local else "settings.json")


def _common_git_dir(root: str) -> str:
    out = run_git(["rev-parse", "--git-common-dir"], cwd=root).strip()
    return os.path.normpath(out if os.path.isabs(out) else os.path.join(root, out))


def _exclude_local_settings(root: str) -> None:
    """Add .claude/settings.local.json to .git/info/exclude (shared by worktrees). Idempotent. (OZ-012)"""
    entry = "/.claude/settings.local.json"
    try:
        exclude = os.path.join(_common_git_dir(root), "info", "exclude")
        current = ""
        if os.path.isfile(exclude):
            with open(exclude, "r", encoding="utf-8", errors="replace", newline="") as fh:
                current = fh.read()
        lines = [ln.strip() for ln in current.splitlines()]
        if entry in lines or entry.lstrip("/") in lines:
            return
        nl = "\r\n" if "\r\n" in current else "\n"
        sep = "" if (not current or current.endswith("\n")) else nl
        atomic_write(exclude, current + sep + entry + nl)
    except (OSError, GitError) as exc:
        LAST_WARNINGS.append(f"could not add .claude/settings.local.json to .git/info/exclude: {exc}")


def install_claude(root: str, local: bool = False) -> Tuple[str, bool]:
    """Add PostToolUse + Stop hooks to .claude/settings(.local).json. Idempotent. (OZ-012)"""
    _reset_warnings()
    path = _claude_path(root, local)
    data = _load_json(path)
    before = json.dumps(data, sort_keys=True)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path}: 'hooks' must be an object")
    for event in ("PostToolUse", "Stop"):
        if event in hooks and not isinstance(hooks[event], list):
            raise ValueError(f"{path}: hooks.{event} must be a list, found {type(hooks[event]).__name__}. "
                             "The file was left untouched; fix it by hand and run again.")
    _remove_ours(hooks)
    hooks.setdefault("PostToolUse", []).append({
        "matcher": CLAUDE_MATCHER,
        "hooks": [{"type": "command", "command": CLAUDE_POST_CMD, "timeout": 30}],
    })
    hooks.setdefault("Stop", []).append({
        "hooks": [{"type": "command", "command": CLAUDE_STOP_CMD, "timeout": 30}],
    })
    changed = json.dumps(data, sort_keys=True) != before
    if changed:
        atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    if local:
        _exclude_local_settings(root)
    return path, changed


def uninstall_claude(root: str, local: bool = False) -> Tuple[str, bool]:
    """Remove our hooks; delete the file if it becomes ``{}`` and .claude/ if it becomes empty. (OZ-012)"""
    _reset_warnings()
    path = _claude_path(root, local)
    if not os.path.isfile(path):
        return path, False
    data = _load_json(path)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return path, False
    before = json.dumps(data, sort_keys=True)
    _remove_ours(hooks)
    if not hooks and json.dumps(data, sort_keys=True) != before:
        del data["hooks"]
    changed = json.dumps(data, sort_keys=True) != before
    if not changed:
        return path, False
    if not data:
        os.remove(path)
        try:
            os.rmdir(os.path.dirname(path))  # only succeeds when .claude/ is empty
        except OSError:
            pass
    else:
        atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return path, True


def _remove_ours(hooks: Dict[str, Any]) -> None:
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept = []
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                handlers = [h for h in group["hooks"] if not _is_ours(h)]
                if not handlers:
                    continue
                if len(handlers) != len(group["hooks"]):
                    group = dict(group, hooks=handlers)
            kept.append(group)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]


# OZ-012: POSIX sh (also runs in Git for Windows). Only exit code 1 of `check` blocks the commit;
# any other failure (2, crash, missing tool) prints a note and lets the commit through.
GIT_HOOK = """#!/bin/sh
# gitseismo pre-commit hook (managed by `gitseismo install git`)
# Warns when files that usually change together with your staged files are missing.
# Blocks only for very strong patterns. Bypass once with: git commit --no-verify
gitseismo_check() {
  "$@" check --staged --fail --fail-open
  rc=$?
  if [ "$rc" -eq 1 ]; then
    echo "gitseismo: commit blocked: a file that almost always changes with your staged files is missing. Update it, or commit anyway with: git commit --no-verify" >&2
    exit 1
  elif [ "$rc" -ne 0 ]; then
    echo "gitseismo: check failed (exit code $rc); not blocking the commit." >&2
  fi
  exit 0
}
if command -v gitseismo >/dev/null 2>&1; then
  gitseismo_check gitseismo
elif command -v python3 >/dev/null 2>&1 && python3 -c "import gitseismo" >/dev/null 2>&1; then
  gitseismo_check python3 -m gitseismo
elif command -v python >/dev/null 2>&1 && python -c "import gitseismo" >/dev/null 2>&1; then
  gitseismo_check python -m gitseismo
fi
exit 0
"""


def _inside(path: str, folder: str) -> bool:
    path, folder = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(folder))
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def hooks_dir(root: str) -> str:
    """Where git itself looks for hooks: linked worktrees share the main .git/hooks and
    core.hooksPath (with ``~`` expanded) wins. (OZ-012)"""
    out = run_git(["rev-parse", "--git-path", "hooks"], cwd=root).strip()
    path = os.path.normpath(out if os.path.isabs(out) else os.path.join(root, out))
    try:
        if not _inside(path, root) and not _inside(path, _common_git_dir(root)):
            LAST_WARNINGS.append(
                f"hooks folder {path} is outside this repository (core.hooksPath): "
                "this hook will run in every repository that uses that hooksPath."
            )
    except GitError:
        pass
    return path


def _is_our_hook(text: str) -> bool:
    return any(HOOK_MARK_LINE in line for line in text.splitlines())


def _backup_path(path: str) -> str:
    base = os.path.join(os.path.dirname(path), BACKUP_NAME)
    candidate, n = base, 1
    while os.path.lexists(candidate):  # never overwrite an earlier backup
        n += 1
        candidate = f"{base}.{n}"
    return candidate


def install_git(root: str, force: bool = False) -> Tuple[str, bool]:
    _reset_warnings()
    path = os.path.join(hooks_dir(root), "pre-commit")
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
            current = fh.read()
        if current == GIT_HOOK:
            return path, False
        if not _is_our_hook(current):
            if not force:
                raise FileExistsError(
                    f"{path} already exists and was not written by gitseismo. "
                    "Add `gitseismo check --staged --fail --fail-open` to it yourself, or re-run with --force "
                    "(the old hook is saved first)."
                )
            backup = _backup_path(path)
            shutil.copy2(path, backup)
            LAST_WARNINGS.append(f"the existing pre-commit hook was backed up to {backup}")
    elif os.path.lexists(path):
        raise FileExistsError(f"{path} exists but is not a regular file; not touching it.")
    atomic_write(path, GIT_HOOK, mode=0o755)
    try:
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    return path, True


def uninstall_git(root: str) -> Tuple[str, bool]:
    _reset_warnings()
    path = os.path.join(hooks_dir(root), "pre-commit")
    if not os.path.isfile(path):
        return path, False
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        current = fh.read()
    if not _is_our_hook(current):
        return path, False
    os.remove(path)
    return path, True
