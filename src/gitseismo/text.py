"""Terminal rendering: plain, readable, coloured only when it is safe to."""

from __future__ import annotations

import os
import sys
import time
from typing import List, Optional, Sequence

from . import analysis as A
from .config import Config
from .model import Model


def plural(n: int, word: str) -> str:  # OZ-007: "1 file", "2 files"
    return f"{n:,} {word}" if n == 1 else f"{n:,} {word}s"


class Style:
    def __init__(self, enabled: bool):
        self.on = enabled

    def _w(self, code: str, s: str) -> str:
        return f"\033[{code}m{s}\033[0m" if self.on else s

    def bold(self, s): return self._w("1", s)
    def dim(self, s): return self._w("2", s)
    def red(self, s): return self._w("31", s)
    def green(self, s): return self._w("32", s)
    def yellow(self, s): return self._w("33", s)
    def cyan(self, s): return self._w("36", s)
    def magenta(self, s): return self._w("35", s)


def color_enabled(stream=None, force: Optional[bool] = None) -> bool:
    if force is not None:
        # OZ-007: --color always must also switch on ANSI processing on Windows consoles
        if force and os.name == "nt":
            _enable_windows_ansi()
        return force
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    stream = stream or sys.stdout
    if not hasattr(stream, "isatty") or not stream.isatty():
        return False
    if os.name == "nt":
        _enable_windows_ansi()
    return True


def _enable_windows_ansi() -> None:  # pragma: no cover - Windows only
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def bar(frac: float, width: int = 18) -> str:
    frac = min(1.0, max(0.0, frac))
    full = int(round(frac * width))
    return "█" * full + "░" * (width - full)


def ago(ts: int, now: Optional[int] = None) -> str:
    if not ts:
        return "-"
    now = now or int(time.time())
    d = max(0, now - ts) / 86400
    if d < 1:
        return "today"
    if d < 60:
        return f"{int(d)}d ago"
    if d < 730:
        return f"{int(d / 30.4)}mo ago"
    return f"{d / 365.25:.1f}y ago"


def date(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else "-"


_CONTROL = {i: "?" for i in list(range(0, 32)) + [127]}


def safe(text: str) -> str:
    """Strip control characters so file or author names cannot inject terminal escapes."""
    return str(text).translate(_CONTROL)


def short(path: str, width: int = 60) -> str:
    path = safe(path)
    if len(path) <= width:
        return path
    return "…" + path[-(width - 1):]


def pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def heading(st: Style, title: str, note: str = "") -> str:
    line = st.bold(title)
    if note:
        line += "  " + st.dim(note)
    return line


def model_warnings(model: Model, cfg: Config) -> List[str]:
    """OZ-007: plain-text warnings shared by the terminal summary and the HTML report."""
    out: List[str] = []
    if getattr(model, "shallow", False):
        out.append("shallow clone: history is incomplete, results are unreliable (git fetch --unshallow)")
    if cfg.since and not (model.commits_analyzed or model.commits_skipped_bots):
        out.append(f"no commits matched --since {cfg.since}")
    return out


def render_summary(model: Model, cfg: Config, st: Style, top: int = 5) -> str:
    s = A.summary(model, cfg)
    out: List[str] = []
    name = os.path.basename(model.root.rstrip("/\\")) or model.root
    out.append(st.bold(f"gitseismo · {name}"))
    out.append(st.dim(
        f"{plural(s['commits'], 'commit')} · {plural(s['authors'], 'author')} ({s['active_authors']} active) · "
        f"{plural(s['files'], 'file')} · {plural(s['loc'], 'line')} · {date(s['first_ts'])} → {date(s['last_ts'])}"
    ))
    if s["bot_commits_skipped"]:
        out.append(st.dim(f"{plural(s['bot_commits_skipped'], 'bot commit')} ignored"))
    if s["truncated"]:
        out.append(st.yellow(f"history truncated to the newest {cfg.max_commits:,} commits "
                             "(set max_commits in .gitseismo.json)"))
    for w in model_warnings(model, cfg):  # OZ-007
        out.append(st.yellow("! " + safe(w)))
    tf = s["truck_factor"]
    tf_txt = str(tf)
    if tf <= 1:
        tf_txt = st.red(tf_txt)
    elif tf == 2:
        tf_txt = st.yellow(tf_txt)
    else:
        tf_txt = st.green(tf_txt)
    key = safe(", ".join(s["key_people"][:4])) if s["key_people"] else "-"
    out.append(f"Truck factor: {tf_txt}  {st.dim('(' + key + ')')}")
    out.append("")
    out.append(render_hotspots(model, cfg, st, top))
    out.append("")
    out.append(render_coupling(model, cfg, st, top))
    out.append("")
    out.append(render_owners(model, cfg, st, top=top))
    out.append("")
    out.append(st.dim("Full interactive report: gitseismo report --open"))
    return "\n".join(out)


def render_hotspots(model: Model, cfg: Config, st: Style, top: int) -> str:
    rows = A.hotspots(model, cfg, top)
    out = [heading(st, "HOTSPOTS", "big files that keep changing · score = recent change rate × size")]
    if not rows:
        out.append(st.dim("  no history yet"))
        return "\n".join(out)
    for h in rows:
        out.append(
            f"  {st.red(bar(h.score, 12))} {h.score:4.2f}  {short(h.path, 56):<56} "
            + st.dim(f"{h.revisions:>4} {'commit ' if h.revisions == 1 else 'commits'} · {h.loc:>6,} {'line ' if h.loc == 1 else 'lines'} · {plural(h.authors, 'author')}{f' · complexity {h.complexity:,}' if h.complexity is not None else ''} · {ago(h.last_ts)}")
        )
    return "\n".join(out)


def render_coupling(model: Model, cfg: Config, st: Style, top: int, path: Optional[str] = None) -> str:
    if path:
        comps = A.companions_of(model, cfg, path, min_confidence=0.0)
        fs = model.files.get(path)
        out = [heading(st, f"CHANGES TOGETHER WITH {safe(path)}",
                       f"{plural(fs.coupling_revisions if fs else 0, 'commit')} considered")]
        if fs is None:
            out.append(st.dim("  file not found in analysed history"))
        elif fs.coupling_revisions < cfg.min_revisions:
            out.append(st.dim(f"  only {plural(fs.coupling_revisions, 'commit')} - need {cfg.min_revisions} "
                              "before rules are trusted"))
        elif not comps:
            out.append(st.dim("  no file changes with it often enough"))
        for c in comps[:top]:
            mark = st.red("●") if c.lower >= cfg.min_confidence else st.dim("○")
            out.append(f"  {mark} {pct(c.confidence):>4}  {short(c.target, 60):<60} "
                       + st.dim(f"{c.shared}/{c.source_revisions} {'commit' if c.source_revisions == 1 else 'commits'} · lower bound {pct(c.lower)}"))
        return "\n".join(out)
    rows = A.couplings(model, cfg, top)
    out = [heading(st, "HIDDEN COUPLING", "files that change together · ranked by evidence")]
    if not rows:
        out.append(st.dim("  nothing strong enough yet"))
    for c in rows:
        tag = st.magenta(" cross-dir") if c.cross_dir else ""
        if c.expected:  # OZ-025
            tag += st.green(" expected")
        out.append(f"  {st.cyan(bar(c.degree, 10))} {pct(c.degree):>4}  {short(c.a, 40)} ⇄ {short(c.b, 40)}"
                   + st.dim(f"  {c.shared} together") + tag)
    return "\n".join(out)


def render_owners(model: Model, cfg: Config, st: Style, depth: int = 1, top: int = 15) -> str:
    rows = A.ownership(model, cfg, depth=depth)
    out = [heading(st, "KNOWLEDGE MAP", "truck factor = people who could leave before half the area has no one who knows it")]
    if not rows:
        out.append(st.dim("  no areas with enough files"))
    for o in rows[:top]:
        tf = str(o.truck_factor)
        tf = st.red(tf) if o.truck_factor <= 1 else st.yellow(tf) if o.truck_factor == 2 else st.green(tf)
        owners = safe(", ".join(f"{a} {pct(s)}" for a, s in o.owners[:3]))
        active = pct(o.active_share)
        out.append(f"  TF {tf}  {short(o.area, 34):<34} {o.files:>5} files {o.loc:>8,} lines  "
                   + st.dim(f"{owners} · {active} by active people"))
    return "\n".join(out)


def render_risk(model: Model, cfg: Config, st: Style, top: int) -> str:
    rows = A.knowledge_risk(model, cfg)
    total = sum(f.loc for f in model.files.values()) or 1
    lost = sum(o.loc for o in rows)
    out = [heading(st, "ORPHANED KNOWLEDGE",
                   f"everyone who knows these files stopped committing {cfg.inactive_days}+ days before the last commit")]
    out.append(f"  {plural(len(rows), 'file')} · {plural(lost, 'line')} · {pct(lost / total)} of the code base")
    for o in rows[:top]:
        out.append(f"  {short(o.path, 60):<60} {o.loc:>7,} lines  "
                   + st.dim(f"{safe(', '.join(o.knowers[:3]))} · last seen {date(o.last_seen)}"))
    return "\n".join(out)


def _suppressed_note(n: int) -> str:
    return f"{n} suppressed" if n else ""


def render_misses(misses: Sequence[A.Miss], cfg: Config, st: Style, changed: Sequence[str],
                  suppressed: int = 0) -> str:
    note = f" ({_suppressed_note(suppressed)})" if suppressed else ""  # OZ-025
    if not misses:
        return st.green("✓ ") + f"no usual companions missing ({plural(len(changed), 'changed file')} checked){note}"
    out = [st.yellow("! ") + st.bold(("1 file usually changes with this edit but is not in it:" if len(misses) == 1 else
                                                    f"{len(misses)} files usually change with this edit but are not in it:"))]
    for m in misses:
        mark = st.red("●") if m.lower >= cfg.fail_confidence else st.yellow("●")
        why = m.because_of[0]
        out.append(f"  {mark} {safe(m.target)}")
        out.append(st.dim(f"      {pct(m.confidence)} of the {why.source_revisions} commits that touched "
                          f"{safe(why.source)} also touched it ({why.shared} times)"))
    # OZ-009: neutral closing line (no --no-verify advice)
    out.append(st.dim("  Update them, or pass them on if this change truly does not need them."))
    if suppressed:
        out.append(st.dim(f"  {_suppressed_note(suppressed)} (ignore_pairs / Gitseismo-Skip)"))
    return "\n".join(out)


# ----------------------------------------------------------------- v2 renderers (OZ-027)

SPARK = "▁▂▃▄▅▆▇█"


def sparkline(values: Sequence[float]) -> str:
    """OZ-027: one block character per value, scaled between the series minimum and maximum."""
    vals = [float(v) for v in values]
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-12:
        return SPARK[0] * len(vals)
    return "".join(SPARK[min(len(SPARK) - 1, int((v - lo) / (hi - lo) * (len(SPARK) - 1) + 0.5))] for v in vals)


def _level_color(st: Style, level: str, s: str) -> str:
    return st.red(s) if level == "high" else st.yellow(s) if level == "medium" else st.green(s)


def render_review(res: dict, cfg: Config, st: Style, base: Optional[str] = None) -> str:
    """OZ-027: score bar, level, component table with reasons, misses, suppressed, reviewers."""
    changed = res.get("changed", [])
    score, level = res["score"], res["level"]
    where = f" against {safe(base)}" if base else ""
    out = [heading(st, "CHANGE RISK", f"{plural(len(changed), 'changed file')}{where}")]
    out.append(f"  {_level_color(st, level, bar(score / 100.0, 24))} {_level_color(st, level, f'{score}/100')}  "
               + _level_color(st, level, level.upper()))
    out.append("")
    out.append(st.dim("  component      weight  score  why"))
    for c in res["components"]:
        out.append(f"  {c['name']:<13} {c['weight']:>6.2f}  {c['score']:>5.2f}  {safe(c['reason'])}")
    misses = res.get("misses", [])
    if misses:
        out.append("")
        out.append(st.yellow("! ") + st.bold(f"missing companions ({len(misses)})"))
        for m in misses[:8]:
            why = m["because_of"][0]
            out.append(f"  ● {safe(m['target'])}  " + st.dim(
                f"{why['shared']} of {why['source_revisions']} commits touching {safe(why['source'])}"))
    sup = res.get("suppressed", [])
    if sup:
        out.append("")
        out.append(st.dim(f"  {len(sup)} suppressed"
                          + " (" + ", ".join(sorted({x.get('suppressed_by', '') for x in sup} - {''})) + ")"))
    hot = res.get("touched_hotspots", [])
    if hot:
        out.append("")
        out.append(st.bold("touched hotspots"))
        for h in hot[:5]:
            out.append(f"  {h['score']:4.2f}  {short(h['path'], 70)}")
    revs = res.get("reviewers", [])
    out.append("")
    if revs:
        out.append(st.bold("suggested reviewers"))
        for r in revs:
            out.append(f"  {safe(r['name'])}  " + st.dim(safe(r["reason"])))
    else:
        out.append(st.dim("no active reviewer suggestions"))
    return "\n".join(out)


def render_who(rows: Sequence[dict], path: str, st: Style) -> str:
    out = [heading(st, f"WHO KNOWS {safe(path)}", "share of the churn written in this file or folder")]
    if not rows:
        out.append(st.dim("  no history for this path"))
        return "\n".join(out)
    for r in rows:
        state = st.green("active") if r["active"] else st.dim("inactive (last " + date(r["last_ts"]) + ")")
        out.append(f"  {st.cyan(bar(r['share'], 10))} {pct(r['share']):>4}  {safe(r['name']):<28} "
                   + st.dim(f"{plural(r['files'], 'file')} · ") + state)
    if not any(r["active"] for r in rows):
        out.append(st.red("  ! nobody who wrote this is still active"))
    return "\n".join(out)


def render_functions(res: dict, cx: Optional[dict], trend: Sequence[dict], st: Style, top: int) -> str:
    path = res["path"]
    out = [heading(st, f"FUNCTIONS IN {safe(path)}", "most often changed first")]
    if not res["supported"]:
        out.append(st.yellow(f"  no function analysis for this file type ({safe(os.path.splitext(path)[1] or path)}); "
                             "supported: python, js/ts, go, rust, java, c/c++, c#, php, ruby, kotlin, ..."))
        return "\n".join(out)
    out[0] = heading(st, f"FUNCTIONS IN {safe(path)}",
                     f"{res['language']} · {plural(res['commits'], 'commit')} read" + (" · truncated" if res.get("truncated") else ""))
    funcs = res["functions"][:top]
    if not funcs:
        out.append(st.dim("  no function-level changes found"))
    for f in funcs:
        out.append(f"  {f['revisions']:>4} revs  {f['churn']:>6} lines  {short(f['name'], 44):<44} "
                   + st.dim(f"{plural(f['authors'], 'author')} · {ago(f['last_ts'])}"))
    pairs = res["pairs"][:top]
    if pairs:
        out.append("")
        out.append(st.bold("change together"))
        for p in pairs:
            out.append(f"  {p['shared']:>4}x  {short(p['a'], 36)} ⇄ {short(p['b'], 36)}")
    if cx is not None:
        out.append("")
        out.append(st.bold("complexity") + st.dim(
            f" (indentation): total {cx['total']:,} · mean {cx['mean']} · max depth {cx['max']}"))
        if len(trend) >= 2:
            tot = [t["total"] for t in trend]
            arrow = "worsening" if tot[-1] > tot[0] else "improving" if tot[-1] < tot[0] else "stable"
            out.append(f"  last {len(trend)} versions {sparkline(tot)}  {tot[0]:,} → {tot[-1]:,}  {_trend_word(st, arrow)}")
    return "\n".join(out)


def _trend_word(st: Style, word: str) -> str:
    return st.green(word) if word == "improving" else st.red(word) if word == "worsening" else st.dim(word)


def render_trend(snaps: Sequence[dict], summ: dict, st: Style) -> str:
    out = [heading(st, "TREND", f"{len(snaps)} snapshots · {date(snaps[0]['date'])} → {date(snaps[-1]['date'])}"
                   if snaps else "")]
    if not snaps:
        out.append(st.dim("  no history yet"))
        return "\n".join(out)
    rows = [("truck factor", "truck_factor", "truck_factor", lambda v: f"{v:g}"),
            ("orphaned code", "orphan_share", "orphan_share", lambda v: pct(v)),
            ("coupling pairs", "coupling_pairs", "coupling_pairs", lambda v: f"{v:g}"),
            ("hotspot heat", "hotspot_top_score", None, lambda v: f"{v:.2f}"),
            ("active people", "authors_active", None, lambda v: f"{v:g}"),
            ("commits", "commits", None, lambda v: f"{v:,}")]
    for label, key, skey, fmt in rows:
        vals = [s[key] for s in snaps]
        word = ""
        if skey and summ.get("enough_data"):
            word = "  " + _trend_word(st, summ[skey]["trend"])
        out.append(f"  {label:<15} {sparkline(vals)}  {fmt(vals[0])} → {fmt(vals[-1])}{word}")
    if not summ.get("enough_data"):
        out.append(st.dim("  not enough history for a trend"))
    return "\n".join(out)
