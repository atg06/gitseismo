"""OZ-018 Zaman makinesi: how the repository's health moved over time.

One pass over the stored commit list (oldest -> newest). Statistics are accumulated
incrementally and a lightweight :class:`Model` is read off at each snapshot time, so
the cost is one scan of the history plus ``points`` cheap evaluations, never a rescan
per point. Nothing here touches git history again or the working tree.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

from .analysis import couplings, hotspots, knowers, truck_factor
from .config import BotFilter, Config, PathFilter
from .gitlog import Commit, GitError, canonicalize_renames, head_sha, tracked_files
from .model import DAY, AuthorStats, FileStats, Model, copy_commit, resolve_identities

STABLE_ORPHAN = 0.02  # orphan_share moves less than 2 percentage points -> stable


def _current_files(root: Optional[str]) -> Optional[Set[str]]:
    """Paths that still exist at HEAD (deleted files are not part of the picture), or None."""
    if not root:
        return None
    try:
        if head_sha(root):
            return set(tracked_files(root))
    except (GitError, OSError):
        pass
    return None


def _times(first: int, last: int, points: int) -> List[int]:
    if points <= 1 or last <= first:
        return [last]
    step = (last - first) / (points - 1)
    out: List[int] = []
    for i in range(points):
        t = last if i == points - 1 else int(round(first + i * step))
        if not out or t > out[-1]:
            out.append(t)
    return out


def snapshots(commits: List[Commit], cfg: Config, root: Optional[str], points: int = 8) -> List[dict]:
    """Evenly spaced moments between the first and last commit, each measured with the
    commits made up to that moment (renames followed). ``commits`` is the raw
    newest-first list from :func:`gitseismo.model.load_commits`; it is not modified."""
    if not commits:
        return []
    work = [copy_commit(c) for c in commits]
    canonicalize_renames(work)
    bots = BotFilter(cfg.bots)
    identity = resolve_identities([c for c in work if not bots.is_bot(c.author, c.email)])
    path_filter = PathFilter(cfg.all_ignores)
    release_rx = [re.compile(p, re.I) for p in cfg.release_patterns]
    current = _current_files(root)

    chrono = [c for c in work if not bots.is_bot(c.author, c.email)]
    if not chrono:
        return []
    chrono.sort(key=lambda c: c.timestamp)  # stable: keeps git's order for equal times
    first_ts, last_ts = chrono[0].timestamp, chrono[-1].timestamp
    times = _times(first_ts, last_ts, max(1, int(points)))

    decay = math.log(2) / max(cfg.half_life_days * DAY, 1.0)
    files: Dict[str, FileStats] = {}
    authors: Dict[str, AuthorStats] = {}
    pairs: Dict[Tuple[str, str], int] = defaultdict(int)
    # A shared Model whose dicts grow as commits are applied.
    model = Model(root=root or "", head=None, generated_at=0, commits_analyzed=0,
                  commits_skipped_bots=0, first_ts=first_ts, last_ts=first_ts, files=files,
                  authors=authors, pairs=pairs, activity=[], monthly={})
    out: List[dict] = []
    idx = 0
    n = 0
    for t in times:
        while idx < len(chrono) and chrono[idx].timestamp <= t:
            c = chrono[idx]
            idx += 1
            n += 1
            name = identity.get(c.author or c.email or "unknown", c.author or c.email or "unknown")
            a = authors.get(name)
            if a is None:
                a = authors[name] = AuthorStats(0, c.timestamp, c.timestamp, 0)
            a.commits += 1
            a.last_ts = max(a.last_ts, c.timestamp)
            # exp(decay*age) kept relative to first_ts: only ratios matter for hotspot scores
            weight = math.exp(decay * (c.timestamp - first_ts))
            touched: List[str] = []
            seen = set()
            for fc in c.files:
                p = fc.path
                if fc.binary or p in seen or path_filter.ignored(p) or (current is not None and p not in current):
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
                fs.last_ts = max(fs.last_ts, c.timestamp)
                lines = max(1, fc.churn)
                fs.authors[name] = fs.authors.get(name, 0) + lines
                a.lines += lines
            if any(rx.search(c.subject) for rx in release_rx):
                continue
            if 1 < len(touched) <= cfg.max_changeset:
                touched.sort()
                for i, x in enumerate(touched):
                    files[x].coupling_revisions += 1
                    for y in touched[i + 1:]:
                        pairs[(x, y)] += 1
            elif len(touched) == 1:
                files[touched[0]].coupling_revisions += 1
        out.append(_measure(model, cfg, t, n))
    return out


def _measure(model: Model, cfg: Config, t: int, n: int) -> dict:
    files, authors = model.files, model.authors
    for fs in files.values():
        fs.loc = max(0, fs.added - fs.deleted)  # lines as of t, from history only
    model.last_ts = t
    model.commits_analyzed = n
    cutoff = t - cfg.inactive_days * DAY
    active = {a for a, s in authors.items() if s.last_ts >= cutoff}
    total_loc = orphan_loc = 0
    for fs in files.values():
        if fs.loc <= 0:
            continue
        total_loc += fs.loc
        ks = knowers(fs.authors)
        if ks and not any(k in active for k in ks):
            orphan_loc += fs.loc
    tf, _ = truck_factor(model)
    hot = hotspots(model, cfg, limit=5)
    return {
        "date": t,
        "commits": n,
        "authors_active": len(active),
        "truck_factor": tf,
        "orphan_share": round(orphan_loc / total_loc, 4) if total_loc else 0.0,
        "hotspot_top": [h.path for h in hot],
        "hotspot_top_score": round(sum(h.score for h in hot) / len(hot), 4) if hot else 0.0,
        "coupling_pairs": len(couplings(model, cfg)),
    }


def _direction(delta: float, higher_is_better: bool, tolerance: float) -> str:
    if abs(delta) <= tolerance:
        return "stable"
    return "improving" if (delta > 0) == higher_is_better else "worsening"


def summarize(snaps: List[dict]) -> dict:
    """First vs last snapshot: improving / worsening / stable for truck factor (higher is
    better), orphan share (lower is better) and coupling pairs (lower is better)."""
    if len(snaps) < 2:
        keys = ("truck_factor", "orphan_share", "coupling_pairs")
        one = snaps[0] if snaps else None
        return {"points": len(snaps), "enough_data": False,
                "from": one["date"] if one else None, "to": one["date"] if one else None,
                **{k: {"first": one[k] if one else None, "last": one[k] if one else None,
                       "delta": 0, "trend": "stable"} for k in keys}}
    a, b = snaps[0], snaps[-1]

    def entry(key: str, better_high: bool, tol: float, nd: Optional[int] = None) -> dict:
        d = b[key] - a[key]
        if nd is not None:
            d = round(d, nd)
        return {"first": a[key], "last": b[key], "delta": d, "trend": _direction(d, better_high, tol)}

    return {
        "points": len(snaps), "enough_data": True, "from": a["date"], "to": b["date"],
        "truck_factor": entry("truck_factor", True, 0),
        "orphan_share": entry("orphan_share", False, STABLE_ORPHAN, 4),
        "coupling_pairs": entry("coupling_pairs", False, max(1, 0.1 * a["coupling_pairs"])),
    }
