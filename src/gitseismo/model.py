"""Build an analysis model from git history and cache it inside the .git folder."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

from . import __version__
from .config import BotFilter, Config, PathFilter
from .gitlog import (Commit, FileChange, canonicalize_renames, git_dir, head_sha, is_ancestor,
                     is_shallow, read_commits, tracked_files)

CACHE_SCHEMA = 4
COMMITS_SCHEMA = 1  # OZ-023: raw commit list cache
DAY = 86400.0


@dataclass
class FileStats:
    revisions: int = 0  # commits that touched the file (any size)
    coupling_revisions: int = 0  # commits small enough to count for coupling
    weighted: float = 0.0  # revisions with exponential recency decay
    added: int = 0
    deleted: int = 0
    first_ts: int = 0
    last_ts: int = 0
    loc: int = 0
    authors: Dict[str, int] = field(default_factory=dict)  # author -> lines touched

    @property
    def churn(self) -> int:
        return self.added + self.deleted


@dataclass
class AuthorStats:
    commits: int = 0
    first_ts: int = 0
    last_ts: int = 0
    lines: int = 0


@dataclass
class Model:
    root: str
    head: Optional[str]
    generated_at: int
    commits_analyzed: int
    commits_skipped_bots: int
    first_ts: int
    last_ts: int
    files: Dict[str, FileStats]
    authors: Dict[str, AuthorStats]
    pairs: Dict[Tuple[str, str], int]
    activity: List[List[int]]  # [weekday 0=Mon][hour]
    monthly: Dict[str, List[int]]  # "YYYY-MM" -> [commits, churn]
    truncated: bool = False
    shallow: bool = False

    # ------------------------------------------------------------------ helpers
    def neighbors(self) -> Dict[str, Dict[str, int]]:
        nb: Dict[str, Dict[str, int]] = defaultdict(dict)
        for (a, b), n in self.pairs.items():
            nb[a][b] = n
            nb[b][a] = n
        return nb

    # ------------------------------------------------------------- persistence
    def to_json(self) -> dict:
        names = sorted(self.files)
        index = {n: i for i, n in enumerate(names)}
        return {
            "schema": CACHE_SCHEMA,
            "version": __version__,
            "root": self.root,
            "head": self.head,
            "generated_at": self.generated_at,
            "commits_analyzed": self.commits_analyzed,
            "commits_skipped_bots": self.commits_skipped_bots,
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "truncated": self.truncated,
            "shallow": self.shallow,
            "files": [
                [n, f.revisions, f.coupling_revisions, round(f.weighted, 4), f.added, f.deleted,
                 f.first_ts, f.last_ts, f.loc, f.authors]
                for n, f in ((n, self.files[n]) for n in names)
            ],
            "authors": {
                k: [a.commits, a.first_ts, a.last_ts, a.lines] for k, a in self.authors.items()
            },
            "pairs": [[index[a], index[b], n] for (a, b), n in self.pairs.items()],
            "activity": self.activity,
            "monthly": self.monthly,
        }

    @classmethod
    def from_json(cls, data: dict) -> "Model":
        if data.get("schema") != CACHE_SCHEMA:
            raise ValueError("cache schema mismatch")
        files: Dict[str, FileStats] = {}
        names: List[str] = []
        for row in data["files"]:
            n, revs, crevs, w, add, dele, fts, lts, loc, authors = row
            names.append(n)
            files[n] = FileStats(revs, crevs, w, add, dele, fts, lts, loc, dict(authors))
        authors = {k: AuthorStats(*v) for k, v in data["authors"].items()}
        pairs = {(names[a], names[b]): n for a, b, n in data["pairs"]}
        return cls(
            root=data["root"], head=data["head"], generated_at=data["generated_at"],
            commits_analyzed=data["commits_analyzed"],
            commits_skipped_bots=data["commits_skipped_bots"],
            first_ts=data["first_ts"], last_ts=data["last_ts"], files=files, authors=authors,
            pairs=pairs, activity=data["activity"], monthly=data["monthly"],
            truncated=data.get("truncated", False), shallow=data.get("shallow", False),
        )


def count_lines(path: str, limit_bytes: int = 8 * 1024 * 1024) -> int:
    """Count text lines; 0 for binary, unreadable or huge files."""
    try:
        size = os.path.getsize(path)
        if size > limit_bytes:
            return 0
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return 0
    if b"\0" in data[:8192]:
        return 0
    if not data:
        return 0
    n = data.count(b"\n")
    return n if data.endswith(b"\n") else n + 1


GENERIC_EMAIL_LOCALS = {"none", "noreply", "no-reply", "root", "user", "you", "email", "git",
                        "admin", "test", "unknown", "nobody", "localhost", "example", "dev",
                        "developer", "developers", "info", "team", "support", "ci", "build",
                        "bot", "github", "gitlab", "deploy", "office", "contact", "hello", "mail"}
SHARED_MAILBOX_NAMES = 3  # an address used by this many different names is a shared mailbox


def resolve_identities(commits: List[Commit]) -> Dict[str, str]:
    """Merge author spellings that are the same person.

    Two raw names are merged when they are equal ignoring case/whitespace, or when
    they used the same (non-generic) e-mail address. The display name is the most
    used spelling. ``.mailmap`` is already applied by git before this step.
    """
    parent: Dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    counts: Dict[str, int] = defaultdict(int)
    names_per_email: Dict[str, set] = defaultdict(set)
    for c in commits:
        name = c.author or c.email or "unknown"
        counts[name] += 1
        union("n:" + name, "k:" + " ".join(name.lower().split()))
        names_per_email[c.email].add(" ".join(name.lower().split()))
    for c in commits:
        name = c.author or c.email or "unknown"
        email = c.email
        local, _, domain = email.partition("@")
        generic = (not email or "@" not in email or local in GENERIC_EMAIL_LOCALS
                   or domain in ("example.com", "localhost", "localhost.localdomain")
                   or email == "noreply@github.com"
                   or len(names_per_email[email]) >= SHARED_MAILBOX_NAMES)
        if not generic:
            union("n:" + name, "e:" + email)
    groups: Dict[str, List[str]] = defaultdict(list)
    for name in counts:
        groups[find("n:" + name)].append(name)
    mapping: Dict[str, str] = {}
    for names in groups.values():
        display = sorted(names, key=lambda n: (-counts[n], n))[0]
        for n in names:
            mapping[n] = display
    return mapping


def build_model(root: str, cfg: Config, commits: Optional[List[Commit]] = None) -> Model:
    if commits is None:
        commits = load_commits(root, cfg)  # OZ-023: cached / incremental raw list
    # OZ-023: work on copies so the cached raw list is never mutated by canonicalisation
    commits = [copy_commit(c) for c in commits]
    truncated = bool(cfg.max_commits) and len(commits) >= cfg.max_commits
    canonicalize_renames(commits)
    bots0 = BotFilter(cfg.bots)
    identity = resolve_identities([c for c in commits if not bots0.is_bot(c.author, c.email)])
    for c in commits:
        c.author = identity.get(c.author or c.email or "unknown", c.author or c.email or "unknown")

    current = set(tracked_files(root)) if head_sha(root) else set()
    path_filter = PathFilter(cfg.all_ignores)
    bots = BotFilter(cfg.bots)
    release_rx = [re.compile(p, re.I) for p in cfg.release_patterns]

    files: Dict[str, FileStats] = {}
    authors: Dict[str, AuthorStats] = {}
    pairs: Dict[Tuple[str, str], int] = defaultdict(int)
    activity = [[0] * 24 for _ in range(7)]
    monthly: Dict[str, List[int]] = {}
    analyzed = skipped = 0
    first_ts = last_ts = 0
    newest = max((c.timestamp for c in commits), default=int(time.time()))
    decay = math.log(2) / max(cfg.half_life_days * DAY, 1.0)

    for c in commits:
        if bots.is_bot(c.author, c.email):
            skipped += 1
            continue
        analyzed += 1
        first_ts = c.timestamp if not first_ts else min(first_ts, c.timestamp)
        last_ts = max(last_ts, c.timestamp)
        a = authors.get(c.author)
        if a is None:
            a = authors[c.author] = AuthorStats(0, c.timestamp, c.timestamp, 0)
        a.commits += 1
        a.first_ts = min(a.first_ts, c.timestamp)
        a.last_ts = max(a.last_ts, c.timestamp)

        local = time.gmtime(c.timestamp + c.tz_minutes * 60)
        activity[local.tm_wday][local.tm_hour] += 1
        month = time.strftime("%Y-%m", local)
        m = monthly.setdefault(month, [0, 0])
        m[0] += 1

        weight = math.exp(-decay * max(0, newest - c.timestamp))
        touched: List[str] = []
        seen = set()
        for fc in c.files:
            p = fc.path
            if fc.binary or p in seen or p not in current or path_filter.ignored(p):
                continue
            seen.add(p)
            touched.append(p)
            fs = files.get(p)
            if fs is None:
                fs = files[p] = FileStats(first_ts=c.timestamp, last_ts=c.timestamp)
            fs.revisions += 1
            fs.weighted += weight
            fs.added += fc.added
            fs.deleted += fc.deleted
            fs.first_ts = min(fs.first_ts, c.timestamp)
            fs.last_ts = max(fs.last_ts, c.timestamp)
            lines = max(1, fc.churn)
            fs.authors[c.author] = fs.authors.get(c.author, 0) + lines
            a.lines += lines
            m[1] += fc.churn
        if any(rx.search(c.subject) for rx in release_rx):
            continue  # release chore: a change, but not evidence of coupling
        if 1 < len(touched) <= cfg.max_changeset:
            touched.sort()
            for i, x in enumerate(touched):
                files[x].coupling_revisions += 1
                for y in touched[i + 1:]:
                    pairs[(x, y)] += 1
        elif len(touched) == 1:
            files[touched[0]].coupling_revisions += 1

    for p, fs in files.items():
        fs.loc = count_lines(os.path.join(root, p))

    return Model(
        root=root, head=head_sha(root), generated_at=int(time.time()),
        commits_analyzed=analyzed, commits_skipped_bots=skipped,
        first_ts=first_ts, last_ts=last_ts, files=files, authors=authors,
        pairs=dict(pairs), activity=activity, monthly=dict(sorted(monthly.items())),
        truncated=truncated, shallow=is_shallow(root) if current else False,
    )


# ---------------------------------------------------------------------- cache

def copy_commit(c: Commit) -> Commit:
    """Cheap copy (files are copied, strings are shared)."""
    return Commit(c.sha, c.author, c.email, c.timestamp, c.tz_minutes, c.subject,
                  [FileChange(f.path, f.added, f.deleted, f.old_path) for f in c.files],
                  c.committer_ts, list(c.skips))


def _commit_to_row(c: Commit) -> list:
    return [c.sha, c.author, c.email, c.timestamp, c.tz_minutes, c.subject, c.committer_ts,
            c.skips, [[f.path, f.added, f.deleted, f.old_path] for f in c.files]]


def _commit_from_row(r: list) -> Commit:
    return Commit(r[0], r[1], r[2], int(r[3]), int(r[4]), r[5],
                  [FileChange(f[0], int(f[1]), int(f[2]), f[3]) for f in r[8]],
                  int(r[6]), list(r[7]))


def _commits_key(root: str, cfg: Config) -> str:
    """OZ-023: depends on since/max_commits (and mailmap, which git applies while reading)
    but NOT on HEAD: HEAD is stored inside the file so the file can be advanced."""
    blob = json.dumps({
        "since": cfg.since or "", "max": cfg.max_commits or 0, "s": COMMITS_SCHEMA,
        "mailmap": _file_digest(os.path.join(root, ".mailmap")),
        "day": time.strftime("%Y-%m-%d") if cfg.since else "",
    }, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def commits_cache_path(root: str, cfg: Config) -> str:
    return os.path.join(git_dir(root), "gitseismo", f"commits-{_commits_key(root, cfg)}.json.gz")


def _read_commits_cache(path: str, key: str) -> Optional[Tuple[str, List[Commit]]]:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("schema") != COMMITS_SCHEMA or data.get("key") != key or not data.get("head"):
            return None
        return data["head"], [_commit_from_row(r) for r in data["commits"]]
    except (OSError, EOFError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            json.JSONDecodeError):
        return None  # missing or corrupt (bad gzip, truncated, wrong shape): full read


def _replace_file(tmp: str, path: str) -> None:
    """os.replace with a short retry (Windows: the target may be open in another process for a moment);
    the temp file is removed when it still fails, so no ``.tmp-*`` litter is left behind."""
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                break
            time.sleep(0.05 * (attempt + 1))
        except OSError:
            break
    try:
        os.remove(tmp)
    except OSError:
        pass
    raise OSError("could not replace " + path)


def _write_commits_cache(path: str, key: str, head: str, commits: List[Commit]) -> None:
    folder = os.path.dirname(path)
    try:
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".gz", dir=folder)
        try:
            with os.fdopen(fd, "wb") as raw:
                with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=3, mtime=0) as gz:
                    payload = {"schema": COMMITS_SCHEMA, "key": key, "head": head,
                               "commits": [_commit_to_row(c) for c in commits]}
                    gz.write(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        _replace_file(tmp, path)
        _prune(folder, keep=os.path.basename(path), prefix="commits-")
    except OSError:
        pass  # caching is best-effort


def load_commits(root: str, cfg: Config, use_cache: bool = True) -> List[Commit]:
    """OZ-023: raw commit list (before rename canonicalisation), newest first.

    The list is stored gzip-compressed in .git/gitseismo. When HEAD moved forward only
    ``git log OLD..HEAD`` is read and prepended; if the old HEAD is not an ancestor
    (rebase, amend, force push) or the file is unreadable, everything is read again.
    Callers must not mutate the result in place if they want to keep the cache honest;
    the cache file itself is unaffected either way.
    """
    head = head_sha(root)
    since, max_count = cfg.since or None, cfg.max_commits or None
    if head is None:
        return []
    if not use_cache:
        return read_commits(root, since=since, max_count=max_count)
    key = _commits_key(root, cfg)
    path = commits_cache_path(root, cfg)
    cached = _read_commits_cache(path, key) if os.path.isfile(path) else None
    if cached is not None:
        old_head, old = cached
        if old_head == head:
            return old
        if is_ancestor(root, old_head, head):
            new = read_commits(root, since=since, max_count=max_count, rev=f"{old_head}..{head}")
            merged = new + old
            if max_count:
                merged = merged[:max_count]
            _write_commits_cache(path, key, head, merged)
            return merged
    commits = read_commits(root, since=since, max_count=max_count)
    _write_commits_cache(path, key, head, commits)
    return commits


def _file_digest(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()[:16]
    except OSError:
        return ""


def _cache_key(root: str, head: Optional[str], cfg: Config) -> str:
    blob = json.dumps({
        "head": head, "cfg": cfg.to_dict(), "v": __version__, "s": CACHE_SCHEMA,
        "mailmap": _file_digest(os.path.join(root, ".mailmap")),
        # relative --since values ("2 years ago") move every day
        "day": time.strftime("%Y-%m-%d") if cfg.since else "",
    }, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def cache_path(root: str, cfg: Config) -> str:
    return os.path.join(git_dir(root), "gitseismo", f"model-{_cache_key(root, head_sha(root), cfg)}.json")


def has_cache(root: str, cfg: Config) -> bool:
    return os.path.isfile(cache_path(root, cfg))


def load_model(root: str, cfg: Config, use_cache: bool = True) -> Model:
    """Load the model from cache when HEAD and config are unchanged; otherwise build it.

    Safe to run concurrently: each writer writes a private temp file and atomically
    renames it into place, so readers only ever see a complete file.
    """
    path = cache_path(root, cfg)
    if use_cache and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                model = Model.from_json(json.load(fh))
            if os.path.normcase(model.root) == os.path.normcase(root):
                return model
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass  # corrupt or old cache: rebuild
    model = build_model(root, cfg)
    if use_cache:
        _write_cache(path, model)
    return model


def _write_cache(path: str, model: Model) -> None:
    folder = os.path.dirname(path)
    try:
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(model.to_json(), fh, separators=(",", ":"))
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        _replace_file(tmp, path)
        _prune(folder, keep=os.path.basename(path))
    except OSError:
        pass  # caching is best-effort


def _prune(folder: str, keep: str, max_files: int = 4, prefix: str = "model-") -> None:
    try:
        entries = [e for e in os.scandir(folder) if e.name.startswith(prefix) and e.name != keep]
        entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
        for e in entries[max_files - 1:]:
            try:
                os.remove(e.path)
            except OSError:
                pass
        now = time.time()
        for e in os.scandir(folder):
            if e.name.startswith(".tmp-") and now - e.stat().st_mtime > 3600:
                try:
                    os.remove(e.path)
                except OSError:
                    pass
    except OSError:
        pass


def clear_cache(root: str) -> int:
    folder = os.path.join(git_dir(root), "gitseismo")
    removed = 0
    if os.path.isdir(folder):
        for e in os.scandir(folder):
            if e.is_file():
                try:
                    os.remove(e.path)
                    removed += 1
                except OSError:
                    pass
    return removed


def iter_dirs(path: str) -> Iterable[str]:
    parts = path.split("/")[:-1]
    for i in range(1, len(parts) + 1):
        yield "/".join(parts[:i])
