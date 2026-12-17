"""Analyses on top of the model. Every number here has a documented definition
(see docs/METRICS.md) so results can be explained, not just shown."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .config import Config
from .model import DAY, Model

KNOW_SHARE = 0.2  # an author "knows" a file if they wrote >= 20% of its churn (or are its top author)
Z95 = 1.959963984540054


def wilson_lower(successes: int, trials: int, z: float = Z95) -> float:
    """95% Wilson score lower bound of a proportion. Small samples are punished:
    3/3 -> 0.44, 10/10 -> 0.72, 40/44 -> 0.79."""
    if trials <= 0:
        return 0.0
    p = successes / trials
    denom = 1 + z * z / trials
    centre = p + z * z / (2 * trials)
    margin = z * math.sqrt(p * (1 - p) / trials + z * z / (4 * trials * trials))
    return max(0.0, (centre - margin) / denom)


# ------------------------------------------------------------------- hotspots

@dataclass
class Hotspot:
    path: str
    score: float  # 0..1
    revisions: int
    weighted: float
    loc: int
    churn: int
    authors: int
    last_ts: int
    complexity: Optional[int] = None  # OZ-019: indentation complexity total (only if hotspot_size = "complexity")


def _complexity_of(model: Model, path: str) -> Optional[int]:
    """OZ-019: indentation complexity of the working-tree file, None if unreadable."""
    import os
    from .complexity import file_complexity

    root = model.root
    if not root:
        return None
    c = file_complexity(os.path.join(root, *path.split("/")))
    return None if c is None else int(c["total"])


def hotspots(model: Model, cfg: Config, limit: Optional[int] = None) -> List[Hotspot]:
    """Change frequency (recency weighted) x size. Big files that keep changing."""
    rows = [(p, f) for p, f in model.files.items() if f.loc > 0]
    if not rows:
        return []
    use_cx = getattr(cfg, "hotspot_size", "loc") == "complexity"  # OZ-019
    cx: Dict[str, Optional[int]] = {}
    size: Dict[str, float] = {}
    for p, f in rows:
        if use_cx:
            cx[p] = _complexity_of(model, p)
            size[p] = float(cx[p]) if cx[p] is not None else float(f.loc)  # unreadable: fall back to loc
        else:
            size[p] = float(f.loc)
    max_w = max(f.weighted for _, f in rows) or 1.0
    max_l = math.log1p(max(size.values())) or 1.0
    result = [
        Hotspot(
            path=p,
            score=(f.weighted / max_w) * (math.log1p(size[p]) / max_l),
            revisions=f.revisions, weighted=f.weighted, loc=f.loc, churn=f.churn,
            authors=len(f.authors), last_ts=f.last_ts, complexity=cx.get(p),
        )
        for p, f in rows
    ]
    result.sort(key=lambda h: (-h.score, -h.revisions, h.path))
    return result[:limit] if limit else result


# ------------------------------------------------------------------- coupling

@dataclass
class Coupling:
    a: str
    b: str
    shared: int
    degree: float  # shared / mean(revs a, revs b)  (code-maat "degree")
    strength: float  # Wilson lower bound of degree; used for ranking
    conf_ab: float  # P(b changes | a changes)
    conf_ba: float  # P(a changes | b changes)
    revs_a: int
    revs_b: int
    cross_dir: bool
    expected: bool = False  # OZ-025: declared in expected_pairs


def _top_dir(p: str) -> str:
    return p.split("/", 1)[0] if "/" in p else ""


_TEST_DIRS = {"test", "tests", "spec", "specs", "__tests__", "testing", "e2e", "testdata", "fixtures"}


def is_test_path(p: str) -> bool:
    """Heuristic: test files and test folders in the common ecosystems."""
    parts = p.split("/")
    if any(d.lower() in _TEST_DIRS for d in parts[:-1]):
        return True
    name = parts[-1]
    stem = name.split(".", 1)[0]
    low = name.lower()
    return (
        stem.lower().startswith("test_") or stem.lower().endswith(("_test", "_tests", "-test", "-spec", "_spec"))
        or ".test." in low or ".spec." in low
        or (stem.startswith("Test") and stem[4:5].isupper())  # TestOrder.java
        or (stem.endswith(("Test", "Tests", "Spec")) and stem[:1].isupper() and stem not in ("Test", "Tests", "Spec"))  # OrderTest.java
        or stem.lower() in ("test", "tests", "conftest")
    )


def is_surprising(a: str, b: str) -> bool:
    """Coupling across top-level folders that is not simply code + its tests."""
    return _top_dir(a) != _top_dir(b) and not (is_test_path(a) or is_test_path(b))


def _pair_expected(cfg: Config, a: str, b: str) -> bool:
    from .review import pair_expected  # lazy: review imports this module

    return pair_expected(cfg, a, b)


def couplings(model: Model, cfg: Config, limit: Optional[int] = None,
              path: Optional[str] = None) -> List[Coupling]:
    out: List[Coupling] = []
    for (a, b), n in model.pairs.items():
        if n < cfg.min_shared:
            continue
        if path and path not in (a, b):
            continue
        fa, fb = model.files.get(a), model.files.get(b)
        if not fa or not fb:
            continue
        ra, rb = fa.coupling_revisions, fb.coupling_revisions
        if ra < cfg.min_revisions or rb < cfg.min_revisions:
            continue
        mean = (ra + rb) / 2.0
        expected = bool(cfg.expected_pairs) and _pair_expected(cfg, a, b)  # OZ-025
        out.append(Coupling(
            a=a, b=b, shared=n, degree=n / mean, strength=wilson_lower(n, int(round(mean))),
            conf_ab=n / ra, conf_ba=n / rb, revs_a=ra, revs_b=rb,
            cross_dir=is_surprising(a, b) and not expected, expected=expected,
        ))
    out.sort(key=lambda c: (-c.strength, -c.shared, c.a, c.b))
    return out[:limit] if limit else out


@dataclass
class Companion:
    source: str
    target: str
    confidence: float  # P(target changes | source changes) = shared / source_revisions
    lower: float  # 95% Wilson lower bound of confidence; thresholds use this
    shared: int
    source_revisions: int


def companions_of(model: Model, cfg: Config, path: str,
                  neighbors: Optional[Dict[str, Dict[str, int]]] = None,
                  min_confidence: Optional[float] = None) -> List[Companion]:
    fs = model.files.get(path)
    if fs is None or fs.coupling_revisions < cfg.min_revisions:
        return []
    nb = (neighbors if neighbors is not None else model.neighbors()).get(path, {})
    floor = cfg.min_confidence if min_confidence is None else min_confidence
    result = []
    for other, n in nb.items():
        of = model.files.get(other)
        if n < cfg.min_shared or of is None or of.coupling_revisions < cfg.min_revisions:
            continue
        lower = wilson_lower(n, fs.coupling_revisions)
        if lower >= floor:
            result.append(Companion(path, other, n / fs.coupling_revisions, lower, n,
                                    fs.coupling_revisions))
    result.sort(key=lambda c: (-c.lower, -c.shared, c.target))
    return result


@dataclass
class Miss:
    """A file that usually changes with the change set but is missing from it."""
    target: str
    confidence: float  # best raw confidence among the reasons
    lower: float  # best Wilson lower bound among the reasons
    shared: int
    because_of: List[Companion]


def missing_companions(model: Model, cfg: Config, changed: Iterable[str],
                       ignore: Optional[Set[str]] = None) -> List[Miss]:
    changed_set = {c.replace("\\", "/") for c in changed}
    nb = model.neighbors()
    by_target: Dict[str, List[Companion]] = defaultdict(list)
    for src in sorted(changed_set):
        for comp in companions_of(model, cfg, src, nb):
            if comp.target in changed_set or (ignore and comp.target in ignore):
                continue
            by_target[comp.target].append(comp)
    misses = []
    for t, cs in by_target.items():
        cs = sorted(cs, key=lambda c: (-c.lower, -c.shared, c.source))
        misses.append(Miss(t, cs[0].confidence, cs[0].lower, cs[0].shared, cs))
    misses.sort(key=lambda m: (-m.lower, -m.shared, m.target))
    return misses


# ------------------------------------------------------------------ ownership

def knowers(authors: Dict[str, int]) -> List[str]:
    total = sum(authors.values())
    if not total:
        return []
    top = max(authors.values())
    return sorted(a for a, n in authors.items() if n / total >= KNOW_SHARE or n == top)


def truck_factor(model: Model, paths: Optional[Sequence[str]] = None) -> Tuple[int, List[str]]:
    """Greedy truck factor (after Avelino et al., ICPC 2016, simplified).

    Repeatedly remove the author who knows the most files; the truck factor is the
    number of removals needed before more than half of the files have no one left
    who knows them. Returns (factor, removed authors in order).
    """
    paths = list(paths) if paths is not None else list(model.files)
    know: Dict[str, Set[str]] = {}
    for p in paths:
        fs = model.files.get(p)
        if fs and fs.authors:
            know[p] = set(knowers(fs.authors))
    if not know:
        return 0, []
    total = len(know)
    removed: List[str] = []
    alive = dict(know)
    while True:
        orphaned = sum(1 for s in alive.values() if not s)
        if orphaned * 2 > total:
            return len(removed), removed
        counts: Dict[str, int] = defaultdict(int)
        for s in alive.values():
            for a in s:
                counts[a] += 1
        if not counts:
            return len(removed), removed
        victim = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        removed.append(victim)
        alive = {p: s - {victim} for p, s in alive.items()}


@dataclass
class AreaOwnership:
    area: str
    files: int
    loc: int
    truck_factor: int
    key_people: List[str]
    owners: List[Tuple[str, float]]  # (author, share of churn)
    active_share: float  # share of churn written by still-active authors


def area_of(path: str, depth: int) -> str:
    parts = path.split("/")
    if len(parts) == 1:
        return "(root)"
    return "/".join(parts[:min(depth, len(parts) - 1)]) + "/"


def ownership(model: Model, cfg: Config, depth: int = 1, min_files: int = 3) -> List[AreaOwnership]:
    groups: Dict[str, List[str]] = defaultdict(list)
    for p in model.files:
        groups[area_of(p, depth)].append(p)
    active = active_authors(model, cfg)
    out = []
    for area, paths in groups.items():
        if len(paths) < min_files:
            continue
        lines: Dict[str, int] = defaultdict(int)
        for p in paths:
            for a, n in model.files[p].authors.items():
                lines[a] += n
        total = sum(lines.values()) or 1
        owners = sorted(((a, n / total) for a, n in lines.items()), key=lambda x: (-x[1], x[0]))
        tf, removed = truck_factor(model, paths)
        out.append(AreaOwnership(
            area=area, files=len(paths), loc=sum(model.files[p].loc for p in paths),
            truck_factor=tf, key_people=removed, owners=owners[:5],
            active_share=sum(n for a, n in lines.items() if a in active) / total,
        ))
    out.sort(key=lambda o: (o.truck_factor, -o.loc, o.area))
    return out


def active_authors(model: Model, cfg: Config) -> Set[str]:
    cutoff = model.last_ts - cfg.inactive_days * DAY
    return {a for a, s in model.authors.items() if s.last_ts >= cutoff}


@dataclass
class Orphan:
    path: str
    loc: int
    knowers: List[str]
    last_seen: int  # most recent commit by any of the knowers


def knowledge_risk(model: Model, cfg: Config) -> List[Orphan]:
    """Files whose every 'knower' has stopped committing to the repository."""
    active = active_authors(model, cfg)
    out = []
    for p, fs in model.files.items():
        ks = knowers(fs.authors)
        if ks and not any(k in active for k in ks):
            out.append(Orphan(p, fs.loc, ks, max(model.authors[k].last_ts for k in ks
                                                 if k in model.authors)))
    out.sort(key=lambda o: (-o.loc, o.path))
    return out


# ---------------------------------------------------------------- summary

def summary(model: Model, cfg: Config) -> Dict[str, object]:
    tf, key = truck_factor(model)
    return {
        "commits": model.commits_analyzed,
        "bot_commits_skipped": model.commits_skipped_bots,
        "authors": len(model.authors),
        "active_authors": len(active_authors(model, cfg)),
        "files": len(model.files),
        "loc": sum(f.loc for f in model.files.values()),
        "first_ts": model.first_ts,
        "last_ts": model.last_ts,
        "truck_factor": tf,
        "key_people": key,
        "truncated": model.truncated,
    }
