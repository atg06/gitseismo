"""Change review: risk score, "who knows this code", reviewer suggestions (OZ-020, OZ-021, OZ-025).

Risk score (OZ-020). Six components, each a sub-score in 0..1 with a weight::

    hotspot        0.25  max hotspot score (analysis.hotspots) among the changed files
    knowledge      0.20  loc-weighted share of the changed code whose churn was written by
                         people who are no longer active (1 - active share)
    truck_factor   0.15  worst touched top-level area (>= 3 files): 1 - (TF - 1) / 3, clipped
                         to 0..1 (TF 1 -> 1.0, 2 -> 0.67, 3 -> 0.33, 4+ -> 0)
    companions     0.20  1 - prod(1 - L_i) over the missing companions that remain after
                         suppression, L_i = 95% Wilson lower bound of the confidence
    breadth        0.10  0.5 * ln(1+dirs)/ln(1+6) + 0.5 * ln(1+files)/ln(1+50), clipped to 1
                         (dirs = distinct top-level folders, files = changed files)
    new_files      0.10  share of changed files that have no history yet

    score = round(100 * sum(weight * sub_score) / sum(weight))
    level = low (< 30), medium (< 60), high (>= 60)

An empty change set scores 0 / low. Suppressed warnings (``ignore_pairs``, ``Gitseismo-Skip``
trailers) are counted and listed under ``suppressed``; they never lower the score silently
without being reported.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import asdict, replace
from functools import lru_cache
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import analysis as A
from .gitlog import split_skip_value
from .config import Config, PathFilter, glob_to_regex
from .model import Model

WEIGHTS: Dict[str, float] = {
    "hotspot": 0.25,
    "knowledge": 0.20,
    "truck_factor": 0.15,
    "companions": 0.20,
    "breadth": 0.10,
    "new_files": 0.10,
}
LEVEL_MEDIUM = 30
LEVEL_HIGH = 60
HOTSPOT_LISTED = 0.25  # changed files at or above this hotspot score are listed
AREA_MIN_FILES = 3

_SKIP_RX = re.compile(r"^[ \t]*gitseismo-skip[ \t]*:[ \t]*(.+?)[ \t]*$", re.I | re.M)


# ------------------------------------------------------------- pairs and skips (OZ-025)

@lru_cache(maxsize=2048)
def _rx(glob: str):
    return re.compile(r"\A" + glob_to_regex(glob.strip().replace("\\", "/").lstrip("/")) + r"\Z", re.S)


def _match(glob: str, path: str) -> bool:
    return bool(_rx(glob).match(path.replace("\\", "/")))


def _pair_hit(pairs: Sequence[Sequence[str]], a: str, b: str) -> bool:
    for p, q in pairs:
        if (_match(p, a) and _match(q, b)) or (_match(p, b) and _match(q, a)):
            return True
    return False


def pair_ignored(cfg: Config, a: str, b: str) -> bool:
    """True if ``ignore_pairs`` silences a missing-companion warning between a and b (either direction)."""
    return _pair_hit(cfg.ignore_pairs, a, b)


def pair_expected(cfg: Config, a: str, b: str) -> bool:
    """True if ``expected_pairs`` declares the coupling between a and b as intended."""
    return _pair_hit(cfg.expected_pairs, a, b)


def parse_skip_trailers(messages: Iterable[str]) -> Set[str]:
    """Collect paths from ``Gitseismo-Skip: path1, path2`` lines (key is case-insensitive)."""
    out: Set[str] = set()
    for msg in messages:
        for m in _SKIP_RX.finditer(msg or ""):
            out.update(split_skip_value(m.group(1)))
    return out


def _classify(cfg: Config, miss: A.Miss, skips: Set[str]) -> Tuple[Optional[A.Miss], str]:
    """Return (miss to keep or None, reason it was suppressed)."""
    if any(_match(s, miss.target) for s in skips):
        return None, "skip-trailer"
    remaining = [c for c in miss.because_of if not pair_ignored(cfg, c.source, miss.target)]
    if not remaining:
        return None, "ignore_pairs"
    if len(remaining) != len(miss.because_of):
        best = remaining[0]
        miss = replace(miss, because_of=remaining, confidence=best.confidence,
                       lower=best.lower, shared=best.shared)
    return miss, ""


def filter_misses(misses: Iterable[A.Miss], cfg: Config,
                  skips: Iterable[str] = ()) -> Tuple[List[A.Miss], List[A.Miss]]:
    """Split misses into (kept, suppressed). Suppressed ones are returned, never dropped."""
    skips = set(skips)
    kept: List[A.Miss] = []
    suppressed: List[A.Miss] = []
    for m in misses:
        k, why = _classify(cfg, m, skips)
        (kept if k is not None else suppressed).append(k if k is not None else m)
    return kept, suppressed


# ------------------------------------------------------------------ knowledge helpers

def _norm(paths: Iterable[str], cfg: Config) -> List[str]:
    flt = PathFilter(cfg.all_ignores)
    seen: Set[str] = set()
    out: List[str] = []
    for p in paths:
        p = p.strip().replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        if p and p not in seen and not flt.ignored(p):
            seen.add(p)
            out.append(p)
    return out


def _share_table(model: Model, paths: Sequence[str]) -> Tuple[Dict[str, float], Dict[str, List[str]], float]:
    """(author -> lines, author -> files they wrote, total lines) over ``paths``."""
    lines: Dict[str, float] = defaultdict(float)
    touched: Dict[str, List[str]] = defaultdict(list)
    total = 0.0
    for p in paths:
        fs = model.files.get(p)
        if fs is None:
            continue
        for a, n in fs.authors.items():
            lines[a] += n
            total += n
            touched[a].append(p)
    return lines, touched, total


def who_knows(model: Model, cfg: Config, path_or_dir: str, top: int = 5,
              exclude: Iterable[str] = ()) -> List[dict]:
    """Rank people by their share of the churn in a file or folder (OZ-021).

    share = author's lines / all lines in scope; ``files`` = files in scope they wrote to.
    Active people come first, inactive ones last with ``active: False``."""
    target = path_or_dir.strip().replace("\\", "/")
    while target.startswith("./"):
        target = target[2:]
    if target in model.files:
        scope = [target]
    else:
        prefix = target if target.endswith("/") else target + "/"
        scope = sorted(p for p in model.files if p.startswith(prefix)) if target not in ("", "/") \
            else sorted(model.files)
    lines, touched, total = _share_table(model, scope)
    if not total:
        return []
    active = A.active_authors(model, cfg)
    excl = {e.lower() for e in exclude}
    rows = []
    for a, n in lines.items():
        if a.lower() in excl:
            continue
        st = model.authors.get(a)
        rows.append({"name": a, "share": round(n / total, 4), "files": len(touched[a]),
                     "last_ts": st.last_ts if st else 0, "active": a in active})
    rows.sort(key=lambda r: (not r["active"], -r["share"], r["name"]))
    return rows[:top] if top else rows


def suggest_reviewers(model: Model, cfg: Config, changed: Iterable[str],
                      author: Optional[str] = None, top: int = 3) -> List[dict]:
    """Active people who know the changed files, author excluded (OZ-021).

    share = (sum over known changed files of the person's share of that file) / known files."""
    paths = [p for p in _norm(changed, cfg) if p in model.files]
    if not paths:
        return []
    active = A.active_authors(model, cfg)
    skip = (author or "").strip().lower()
    acc: Dict[str, float] = defaultdict(float)
    owned: Dict[str, List[Tuple[float, str]]] = defaultdict(list)
    for p in paths:
        fs = model.files[p]
        total = sum(fs.authors.values())
        if not total:
            continue
        for a, n in fs.authors.items():
            acc[a] += n / total
            owned[a].append((n / total, p))
    rows = []
    for a, s in acc.items():
        if a not in active or (skip and a.lower() == skip):
            continue
        fl = [p for _, p in sorted(owned[a], key=lambda t: (-t[0], t[1]))]
        shown = ", ".join(fl[:3]) + (f" (+{len(fl) - 3} more)" if len(fl) > 3 else "")
        rows.append({"name": a, "share": round(s / len(paths), 4), "files": fl,
                     "reason": f"wrote part of {len(fl)} of {len(paths)} changed files: {shown}"})
    rows.sort(key=lambda r: (-r["share"], r["name"]))
    return rows[:top] if top else rows


# ------------------------------------------------------------------------ review score

def _component(name: str, score: float, reason: str) -> dict:
    return {"name": name, "score": round(max(0.0, min(1.0, score)), 4),
            "weight": WEIGHTS[name], "reason": reason}


def _miss_dict(m: A.Miss, reason: str = "") -> dict:
    d = asdict(m)
    if reason:
        d["suppressed_by"] = reason
    return d


def review_change(model: Model, cfg: Config, changed: Iterable[str],
                  author: Optional[str] = None, skips: Iterable[str] = frozenset()) -> dict:
    """Risk of a change set: score 0-100 with an explained component list (OZ-020)."""
    paths = _norm(changed, cfg)
    skips = set(skips)
    if not paths:
        comps = [_component(n, 0.0, "no changed files") for n in WEIGHTS]
        return {"score": 0, "level": "low", "components": comps, "misses": [], "suppressed": [],
                "reviewers": [], "touched_hotspots": [], "orphaned": [], "changed": []}

    known = [p for p in paths if p in model.files]
    comps: List[dict] = []

    # hotspot
    hot = {h.path: h for h in A.hotspots(model, cfg)}
    touched = sorted((hot[p] for p in known if p in hot), key=lambda h: (-h.score, h.path))
    top_score = touched[0].score if touched else 0.0
    comps.append(_component("hotspot", top_score, (
        f"hottest changed file is {touched[0].path} (hotspot score {top_score:.2f})" if touched
        else "no changed file is a measured hotspot")))

    # knowledge risk
    active = A.active_authors(model, cfg)
    lost = weight = 0.0
    for p in known:
        fs = model.files[p]
        tot = sum(fs.authors.values())
        if not tot or not fs.loc:
            continue
        act = sum(n for a, n in fs.authors.items() if a in active) / tot
        lost += fs.loc * (1 - act)
        weight += fs.loc
    k_score = lost / weight if weight else 0.0
    comps.append(_component("knowledge", k_score, (
        f"{k_score * 100:.0f}% of the changed code was written by people who are no longer active"
        if weight else "no history for the changed files")))

    # truck factor of touched areas
    by_area: Dict[str, List[str]] = defaultdict(list)
    for p in model.files:
        by_area[A.area_of(p, 1)].append(p)
    worst_tf, worst_area = None, ""
    for area in sorted({A.area_of(p, 1) for p in known}):
        members = by_area.get(area, [])
        if len(members) < AREA_MIN_FILES:
            continue
        tf, _ = A.truck_factor(model, members)
        if tf >= 1 and (worst_tf is None or tf < worst_tf):
            worst_tf, worst_area = tf, area
    t_score = 0.0 if worst_tf is None else max(0.0, 1 - (worst_tf - 1) / 3.0)
    comps.append(_component("truck_factor", t_score, (
        f"area {worst_area} has truck factor {worst_tf}" if worst_tf is not None
        else "no touched area has enough files to rate")))

    # missing companions
    raw = A.missing_companions(model, cfg, paths)
    kept: List[A.Miss] = []
    suppressed: List[Tuple[A.Miss, str]] = []
    for m in raw:
        k, why = _classify(cfg, m, skips)
        if k is not None:
            kept.append(k)
        else:
            suppressed.append((m, why))
    prod = 1.0
    for m in kept:
        prod *= 1 - m.lower
    c_score = 1 - prod
    comps.append(_component("companions", c_score, (
        f"{len(kept)} usual companion file(s) missing, strongest {kept[0].target} "
        f"(lower bound {kept[0].lower:.2f})" if kept else "no usual companion is missing")
        + (f"; {len(suppressed)} warning(s) suppressed" if suppressed else "")))

    # breadth
    dirs = {A.area_of(p, 1) for p in paths}
    b_score = (0.5 * math.log1p(len(dirs)) / math.log1p(6)
               + 0.5 * math.log1p(len(paths)) / math.log1p(50))
    comps.append(_component("breadth", b_score,
                            f"{len(paths)} file(s) across {len(dirs)} top-level area(s)"))

    # new files
    new = [p for p in paths if p not in model.files]
    comps.append(_component("new_files", len(new) / len(paths),
                            f"{len(new)} of {len(paths)} changed file(s) have no history"))

    score = round(100 * sum(c["weight"] * c["score"] for c in comps) / sum(WEIGHTS.values()))
    level = "high" if score >= LEVEL_HIGH else "medium" if score >= LEVEL_MEDIUM else "low"

    orphaned = []
    for o in A.knowledge_risk(model, cfg):
        if o.path in set(known):
            orphaned.append(asdict(o))

    return {
        "score": score,
        "level": level,
        "components": comps,
        "misses": [_miss_dict(m) for m in kept],
        "suppressed": [_miss_dict(m, why) for m, why in suppressed],
        "reviewers": suggest_reviewers(model, cfg, paths, author=author),
        "touched_hotspots": [{"path": h.path, "score": round(h.score, 4)}
                             for h in touched if h.score >= HOTSPOT_LISTED],
        "orphaned": orphaned,
        "changed": paths,
    }
