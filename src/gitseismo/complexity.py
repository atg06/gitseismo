"""Indentation-based complexity (OZ-019): language-independent "whitespace complexity".

Adam Tornhill's observation: the indentation depth of a line is a good proxy for
the logical nesting, so the sum of indentation levels tracks how hard a file is to
read without needing a parser for each language.
"""

from __future__ import annotations

import os
from collections import Counter
from typing import Dict, List, Optional

from .gitlog import GitError, run_git

MAX_BYTES = 8 * 1024 * 1024
COMMENT_PREFIXES = ("#", "//", "--", ";", "*")


def _indent_width(line: str, tab_width: int) -> int:
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += tab_width
        else:
            break
    return width


def _detect_step(widths: List[int]) -> int:
    deltas = Counter()
    prev = 0
    for w in widths:
        if w > prev:
            deltas[w - prev] += 1
        prev = w
    if not deltas:
        return 4
    c2, c4 = deltas.get(2, 0), deltas.get(4, 0)
    if c2 or c4:
        return 2 if c2 > c4 else 4
    return deltas.most_common(1)[0][0]


def indent_complexity(text: str, tab_width: int = 4) -> Dict[str, float]:
    """OZ-019: returns {"total", "mean", "max", "lines"} over the code lines of ``text``."""
    widths: List[int] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith(COMMENT_PREFIXES):
            continue
        widths.append(_indent_width(raw, tab_width))
    if not widths:
        return {"total": 0, "mean": 0.0, "max": 0, "lines": 0}
    step = _detect_step(widths)
    levels = [int(round(w / step)) for w in widths]
    total = sum(levels)
    return {"total": total, "mean": round(total / len(levels), 3), "max": max(levels), "lines": len(levels)}


def _measure_bytes(data: bytes) -> Optional[dict]:
    if len(data) > MAX_BYTES or b"\0" in data[:8192]:
        return None
    return indent_complexity(data.decode("utf-8", errors="replace"))


def file_complexity(path: str) -> Optional[dict]:
    """OZ-019: None for binary, unreadable or >8 MB files."""
    try:
        if os.path.getsize(path) > MAX_BYTES:
            return None
        with open(path, "rb") as fh:
            return _measure_bytes(fh.read())
    except OSError:
        return None


def complexity_trend(root: str, path: str, points: int = 6, max_commits: int = 200) -> List[dict]:
    """OZ-019: complexity of the last ``points`` versions of ``path`` (oldest first), renames followed."""
    try:
        out = run_git(
            ["-c", "core.quotepath=off", "log", "--follow", f"-n{int(max_commits)}", "--format=%x1e%H%x1f%at", "--name-only", "--", path],
            cwd=root,
        )
    except GitError:
        return []
    versions = []  # newest first: (sha, ts, path at that commit)
    for rec in out.split("\x1e"):
        if not rec.strip():
            continue
        head, _, rest = rec.partition("\n")
        parts = head.split("\x1f")
        names = [n for n in rest.split("\n") if n.strip()]
        if len(parts) < 2 or not names:
            continue
        try:
            versions.append((parts[0].strip(), int(parts[1]), names[0]))
        except ValueError:
            continue
    result: List[dict] = []
    for sha, ts, name in versions:
        if len(result) >= max(1, points):
            break
        try:
            text = run_git(["show", f"{sha}:{name}"], cwd=root)
        except GitError:  # the commit deleted the file
            continue
        if "\0" in text[:8192] or len(text) > MAX_BYTES:
            continue
        c = indent_complexity(text)
        result.append({"ts": ts, "sha": sha, "total": c["total"], "mean": c["mean"]})
    result.sort(key=lambda r: r["ts"])
    return result
