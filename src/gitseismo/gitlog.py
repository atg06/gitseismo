"""Read commit history from git with one subprocess call and parse it robustly.

We use ``git log -z --numstat`` so that every path is NUL-terminated. That keeps
paths with spaces, tabs, quotes or non-ASCII characters intact on every OS.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

RECORD_SEP = "\x1e"
FIELD_SEP = "\x1f"
SKIP_KEY = "Gitseismo-Skip"
GROUP_SEP = "\x1d"
# OZ-023: %ct (committer time) and the Gitseismo-Skip trailers (OZ-025) sit BEFORE the
# subject, so a subject that happens to contain a field separator still parses.
# Trailer placeholders need git 2.22+; older git prints them literally and we ignore that.
TRAILER_FORMAT = f"%(trailers:key={SKIP_KEY},valueonly,separator=%x1d)"
LOG_FORMAT = f"%x1e%H%x1f%aN%x1f%aE%x1f%at%x1f%ai%x1f%ct%x1f{TRAILER_FORMAT}%x1f%s"
_SKIP_LINE = re.compile(r"^\s*" + SKIP_KEY + r"\s*:\s*(.+?)\s*$", re.I | re.M)


class GitError(RuntimeError):
    """Raised when git is missing or a git command fails."""


@dataclass
class FileChange:
    path: str
    added: int  # -1 for binary
    deleted: int  # -1 for binary
    old_path: Optional[str] = None

    @property
    def binary(self) -> bool:
        return self.added < 0

    @property
    def churn(self) -> int:
        return 0 if self.binary else self.added + self.deleted


@dataclass
class Commit:
    sha: str
    author: str
    email: str
    timestamp: int
    tz_minutes: int
    subject: str
    files: List[FileChange] = field(default_factory=list)
    committer_ts: int = 0  # OZ-023: %ct
    skips: List[str] = field(default_factory=list)  # OZ-025: Gitseismo-Skip trailer values


def run_git(args: Sequence[str], cwd: str, check: bool = True) -> str:
    if not os.path.isdir(cwd):
        raise GitError(f"{cwd} is not a directory")
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:  # pragma: no cover - depends on host
        raise GitError("git was not found on PATH. Install git and try again.") from exc
    out = proc.stdout.decode("utf-8", errors="replace")
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(err or f"git {' '.join(args)} failed with code {proc.returncode}")
    return out


def repo_root(path: str) -> str:
    out = run_git(["rev-parse", "--show-toplevel"], cwd=path).strip()
    if not out:
        raise GitError(f"{path} is not inside a git repository")
    return os.path.normpath(out)


def git_dir(root: str) -> str:
    out = run_git(["rev-parse", "--absolute-git-dir"], cwd=root).strip()
    return os.path.normpath(out)


def head_sha(root: str) -> Optional[str]:
    out = run_git(["rev-parse", "--verify", "-q", "HEAD"], cwd=root, check=False).strip()
    return out or None


def is_shallow(root: str) -> bool:
    return run_git(["rev-parse", "--is-shallow-repository"], cwd=root, check=False).strip() == "true"


def tracked_files(root: str) -> List[str]:
    out = run_git(["ls-files", "-z"], cwd=root)
    return [p for p in out.split("\0") if p]


def _parse_tz(date_iso: str) -> int:
    # "%ai" looks like "2026-12-17 02:54:54 +0300"
    try:
        tz = date_iso.strip().rsplit(" ", 1)[1]
        sign = -1 if tz[0] == "-" else 1
        return sign * (int(tz[1:3]) * 60 + int(tz[3:5]))
    except (IndexError, ValueError):
        return 0


def _to_int(value: str) -> int:
    return -1 if value == "-" else int(value)


def split_skip_value(value: str) -> List[str]:
    """OZ-025: one ``Gitseismo-Skip:`` value -> paths; commas and/or whitespace separate paths."""
    out: List[str] = []
    for part in re.split(r"[,\s]+", value or ""):
        part = part.strip().replace("\\", "/")
        if part and part not in out:
            out.append(part)
    return out


def _parse_skips(field_value: str) -> List[str]:
    """Split the trailer field into paths; old git prints the placeholder literally -> empty."""
    if field_value.startswith("%("):
        return []
    out: List[str] = []
    for v in field_value.split(GROUP_SEP):
        for p in split_skip_value(v):
            if p not in out:
                out.append(p)
    return out


def parse_log(raw: str) -> List[Commit]:
    """Parse output of ``git log -z --numstat --format=LOG_FORMAT``."""
    commits: List[Commit] = []
    for record in raw.split(RECORD_SEP):
        if not record.strip("\0\n"):
            continue
        header, _, body = record.partition("\0")
        parts = header.split(FIELD_SEP)
        if len(parts) < 6:
            continue
        sha, author, email, ts, date_iso = parts[:5]
        committer_ts, skips = 0, []
        if len(parts) >= 8:  # v2 layout: ..., %ct, trailers, subject
            subject = FIELD_SEP.join(parts[7:])
            try:
                committer_ts = int(parts[5])
            except ValueError:
                committer_ts = 0
            skips = _parse_skips(parts[6].strip())
        else:  # v1 layout (still accepted)
            subject = FIELD_SEP.join(parts[5:])
        try:
            timestamp = int(ts)
        except ValueError:
            continue
        commit = Commit(
            sha=sha.strip(),
            author=author.strip(),
            email=email.strip().lower(),
            timestamp=timestamp,
            tz_minutes=_parse_tz(date_iso),
            subject=subject.strip(),
            committer_ts=committer_ts or timestamp,
            skips=skips,
        )
        tokens = body.lstrip("\n").split("\0")
        i = 0
        while i < len(tokens):
            tok = tokens[i].lstrip("\n")
            i += 1
            if not tok:
                continue
            cols = tok.split("\t", 2)
            if len(cols) != 3:
                continue
            added_s, deleted_s, path = cols
            try:
                added, deleted = _to_int(added_s), _to_int(deleted_s)
            except ValueError:
                continue
            if path == "":
                # rename/copy: the next two tokens are old and new path
                old = tokens[i] if i < len(tokens) else ""
                new = tokens[i + 1] if i + 1 < len(tokens) else ""
                i += 2
                if not new:
                    continue
                commit.files.append(FileChange(new, added, deleted, old_path=old or None))
            else:
                commit.files.append(FileChange(path, added, deleted))
        commits.append(commit)
    return commits


def read_commits(
    root: str,
    since: Optional[str] = None,
    max_count: Optional[int] = None,
    rev: str = "HEAD",
    paths: Iterable[str] = (),
) -> List[Commit]:
    """Return non-merge commits, newest first."""
    if head_sha(root) is None:
        return []
    args = [
        "-c",
        "core.quotepath=off",
        "log",
        rev,
        "--no-merges",
        "--topo-order",  # children before parents: required for rename following
        "-M",
        "--numstat",
        "-z",
        "--use-mailmap",
        f"--format={LOG_FORMAT}",
    ]
    if since:
        args.append(f"--since={since}")
    if max_count:
        args.append(f"--max-count={int(max_count)}")
    paths = list(paths)
    if paths:
        args.append("--")
        args.extend(paths)
    return parse_log(run_git(args, cwd=root))


def is_ancestor(root: str, old: str, new: str = "HEAD") -> bool:
    """OZ-023: True when ``old`` is an ancestor of (or equal to) ``new``."""
    try:
        proc = subprocess.run(["git", "merge-base", "--is-ancestor", old, new], cwd=root,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (FileNotFoundError, OSError):
        return False
    return proc.returncode == 0


def range_skips(root: str, base: str) -> set:
    """OZ-025: Gitseismo-Skip paths in the commits of merge-base(base, HEAD)..HEAD."""
    if head_sha(root) is None:
        return set()
    mb = run_git(["merge-base", base, "HEAD"], cwd=root, check=False).strip()
    if not mb:
        run_git(["rev-parse", "--verify", "-q", base + "^{commit}"], cwd=root)  # typo -> error
        mb = base
    out = run_git(["log", f"{mb}..HEAD", "--no-merges", f"--format=%x1e{TRAILER_FORMAT}"], cwd=root)
    skips: set = set()
    if "%(trailers" in out:  # git older than 2.22: fall back to parsing the message body
        body = run_git(["log", f"{mb}..HEAD", "--no-merges", "--format=%B%x1e"], cwd=root)
        for m in _SKIP_LINE.finditer(body):
            skips.update(split_skip_value(m.group(1)))
        return skips
    for rec in out.split(RECORD_SEP):
        skips.update(_parse_skips(rec.strip()))
    return skips


def canonicalize_renames(commits: List[Commit]) -> Dict[str, str]:
    """Rewrite historical paths to the newest name of each file, in place.

    ``commits`` must be newest-first (as returned by :func:`read_commits`).
    Returns the alias map ``{old_path: current_path}``.
    """
    alias: Dict[str, str] = {}

    def canon(p: str) -> str:
        seen = 0
        while p in alias and seen < 64:
            p = alias[p]
            seen += 1
        return p

    for commit in commits:  # newest -> oldest
        renames: List[Tuple[str, str]] = []
        for fc in commit.files:
            fc.path = canon(fc.path)
            if fc.old_path and fc.old_path != fc.path:
                renames.append((fc.old_path, fc.path))
        # Register after rewriting so that this commit's own entries keep the new name
        for old, new in renames:
            if old != new and canon(new) != old:
                alias[old] = canon(new)
    return alias


def changed_files(
    root: str,
    staged: bool = False,
    base: Optional[str] = None,
) -> List[str]:
    """Files changed in the work tree, the index, or since ``base``.

    * ``staged=True``: only what is in the index (pre-commit use).
    * ``base``: everything that differs between merge-base(base, HEAD) and the
      working tree (PR / CI use).
    * default: staged + unstaged + untracked files (agent use).

    For renames both the old and the new path are returned, so the history of
    the old name still counts.
    """
    q = ["-c", "core.quotepath=off"]
    if staged:
        return _name_status(run_git(q + ["diff", "--cached", "--name-status", "-z", "-M"], cwd=root))
    files: List[str] = []
    if base:
        mb = run_git(["merge-base", base, "HEAD"], cwd=root, check=False).strip()
        if not mb:
            # verify the ref exists so a typo is an error, not a silent pass
            run_git(["rev-parse", "--verify", "-q", base + "^{commit}"], cwd=root)
            mb = base
        files += _name_status(run_git(q + ["diff", "--name-status", "-z", "-M", mb], cwd=root))
    elif head_sha(root):
        files += _name_status(run_git(q + ["diff", "HEAD", "--name-status", "-z", "-M"], cwd=root))
    else:
        files += _name_status(run_git(q + ["diff", "--cached", "--name-status", "-z"], cwd=root))
    files += _split_z(run_git(q + ["ls-files", "--others", "--exclude-standard", "-z"], cwd=root))
    return _dedupe(files)


def _name_status(out: str) -> List[str]:
    """Parse ``--name-status -z``: STATUS\0path\0 or R100\0old\0new\0."""
    toks = out.split("\0")
    files: List[str] = []
    i = 0
    while i < len(toks):
        status = toks[i]
        i += 1
        if not status:
            continue
        if status[0] in "RC":
            files.extend(t for t in toks[i:i + 2] if t)
            i += 2
        else:
            if i < len(toks) and toks[i]:
                files.append(toks[i])
            i += 1
    return _dedupe(files)


def _split_z(out: str) -> List[str]:
    return [p for p in out.split("\0") if p]


def _dedupe(items: Iterable[str]) -> List[str]:
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result
