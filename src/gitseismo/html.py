"""Self-contained interactive HTML report (no network, no dependencies)."""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict

from . import __version__
from . import analysis as A
from .config import Config
from .model import Model
from .text import model_warnings

MAX_FILES = 2500
MAX_PAIRS = 400
MAX_PEOPLE = 200
FUNC_FILES = 15  # OZ-026: hottest files that get embedded function detail
FUNC_FILE_TIMEOUT = 5.0  # seconds per file
FUNC_BUDGET = 20.0  # seconds in total; the rest is skipped
FUNC_ROWS = 25
FUNC_PAIRS = 12
TREND_POINTS = 10
PERSON_FILES = 12
PERSON_AREAS = 8
REVIEW_FILES = 25


def _trend_data(model: Model, cfg: Config) -> Dict[str, Any]:
    """OZ-018 snapshots for the Trend tab; any build failure -> {"available": False}."""
    try:
        from . import trend as T
        from .model import load_commits

        commits = load_commits(model.root, cfg)
        snaps = T.snapshots(commits, cfg, model.root, points=TREND_POINTS)
        if not snaps:
            return {"available": False, "reason": "no history to measure"}
        return {"available": True, "snapshots": snaps, "summary": T.summarize(snaps)}
    except Exception as exc:  # noqa: BLE001 - the tab must degrade, never break the report
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"[:200]}


def _function_data(model: Model, cfg: Config, hot) -> Dict[str, Any]:
    """OZ-017/019 for the hottest files, with a per-file timeout and a total budget."""
    out: Dict[str, Any] = {}
    meta = {"files": 0, "skipped": 0, "seconds": 0.0, "limit": FUNC_FILES}
    started = time.monotonic()
    try:
        from . import complexity as C
        from . import symbols as Sy
    except Exception:  # noqa: BLE001
        return {"items": out, "meta": meta}
    for h in hot[:FUNC_FILES]:
        left = FUNC_BUDGET - (time.monotonic() - started)
        if left <= 0.5:
            meta["skipped"] += 1
            continue
        entry: Dict[str, Any] = {}
        try:
            fh = Sy.function_history(model.root, h.path, cfg, timeout=min(FUNC_FILE_TIMEOUT, left))
            if fh.get("supported"):
                entry["lang"] = fh.get("language", "")
                entry["trunc"] = bool(fh.get("truncated"))
                entry["fn"] = [[f["name"], f["revisions"], f["churn"], f["last_ts"], f.get("authors", 0)]
                               for f in fh.get("functions", [])[:FUNC_ROWS]]
                entry["pairs"] = [[q["a"], q["b"], q["shared"]] for q in fh.get("pairs", [])[:FUNC_PAIRS]]
        except Exception:  # noqa: BLE001
            pass
        try:
            full = os.path.join(model.root, *h.path.split("/"))
            cx = C.file_complexity(full)
            if cx:
                entry["cx"] = {"total": cx["total"], "mean": cx["mean"], "max": cx["max"], "lines": cx["lines"]}
                entry["cxt"] = [[t["ts"], t["total"], t["mean"]]
                                for t in C.complexity_trend(model.root, h.path, points=6)]
        except Exception:  # noqa: BLE001
            pass
        if entry:
            out[h.path] = entry
        meta["files"] += 1
    meta["seconds"] = round(time.monotonic() - started, 2)
    return {"items": out, "meta": meta}


def _review_data(model: Model, cfg: Config) -> Any:
    """OZ-020/021 for uncommitted work-tree changes, or None when the tree is clean."""
    try:
        from . import review as R
        from .gitlog import changed_files

        changed = changed_files(model.root)
        if not changed:
            return None
        r = R.review_change(model, cfg, changed)
        if not r.get("changed"):
            return None
        return {
            "score": r["score"], "level": r["level"], "n": len(r["changed"]),
            "changed": r["changed"][:REVIEW_FILES],
            "comps": [[c["name"], c["score"], c["weight"], c["reason"]] for c in r["components"]],
            "reviewers": [{"name": v["name"], "share": v["share"], "reason": v.get("reason", "")}
                          for v in r["reviewers"]],
            "misses": [[m["target"], round(m["lower"], 3), m["shared"]] for m in r["misses"][:10]],
            "hot": [[h["path"], h["score"]] for h in r["touched_hotspots"][:10]],
            "orphaned": [o["path"] for o in r["orphaned"][:10]],
        }
    except Exception:  # noqa: BLE001
        return None


def _people_data(model: Model, cfg: Config) -> list:
    """People with what they know: files where they are a 'knower', grouped by area (OZ-026)."""
    active = A.active_authors(model, cfg)
    known: Dict[str, list] = {}
    for path, f in model.files.items():
        if f.loc <= 0:
            continue
        total = sum(f.authors.values()) or 1
        for a in A.knowers(f.authors):
            known.setdefault(a, []).append((path, f.loc, f.authors[a] / total))
    rows = []
    for n, a in model.authors.items():
        ks = known.get(n, [])
        areas: Dict[str, int] = {}
        for p, _l, _s in ks:
            ar = A.area_of(p, 2)
            areas[ar] = areas.get(ar, 0) + 1
        top = sorted(ks, key=lambda t: (-t[1] * t[2], t[0]))[:PERSON_FILES]
        rows.append({
            "name": n, "commits": a.commits, "lines": a.lines, "first": a.first_ts, "last": a.last_ts,
            "act": n in active, "kf": len(ks), "kl": sum(l for _p, l, _s in ks),
            "kt": [[p, round(s, 3)] for p, _l, s in top],
            "ka": sorted(areas.items(), key=lambda kv: (-kv[1], kv[0]))[:PERSON_AREAS],
        })
    rows.sort(key=lambda x: (-x["lines"], x["name"]))
    return rows[:MAX_PEOPLE]


def report_data(model: Model, cfg: Config) -> Dict[str, Any]:
    hot = {h.path: h for h in A.hotspots(model, cfg)}
    nb = model.neighbors()
    files = []
    ranked = sorted(model.files.items(), key=lambda kv: (-kv[1].loc, kv[0]))[:MAX_FILES]
    for path, f in ranked:
        total = sum(f.authors.values()) or 1
        owners = sorted(f.authors.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        h = hot.get(path)
        files.append({
            "p": path, "loc": f.loc, "revs": f.revisions, "churn": f.churn,
            "score": round(h.score, 4) if h else 0.0, "last": f.last_ts,
            "own": [[a, round(n / total, 3)] for a, n in owners], "nauth": len(f.authors),
            "co": [[c.target, c.shared, c.source_revisions]
                   for c in A.companions_of(model, cfg, path, nb, min_confidence=0.0)[:12]],
        })
    pairs = [
        {"a": c.a, "b": c.b, "n": c.shared, "d": round(c.degree, 3), "s": round(c.strength, 3),
         "ab": round(c.conf_ab, 3), "ba": round(c.conf_ba, 3), "ra": c.revs_a, "rb": c.revs_b,
         "x": c.cross_dir, **({"ex": 1} if getattr(c, "expected", False) else {})}
        for c in A.couplings(model, cfg, MAX_PAIRS)
    ]
    areas = [
        {"area": o.area, "files": o.files, "loc": o.loc, "tf": o.truck_factor,
         "key": o.key_people[:5], "owners": [[a, round(s, 3)] for a, s in o.owners],
         "active": round(o.active_share, 3)}
        for o in A.ownership(model, cfg, depth=2, min_files=3)
    ]
    orphans = [
        {"p": o.path, "loc": o.loc, "who": o.knowers[:3], "seen": o.last_seen}
        for o in A.knowledge_risk(model, cfg)[:300]
    ]
    people = _people_data(model, cfg)
    hot_sorted = sorted(hot.values(), key=lambda h: (-h.score, -h.revisions, h.path))
    fdata = _function_data(model, cfg, hot_sorted)
    s = A.summary(model, cfg)
    return {
        "name": os.path.basename(model.root.rstrip("/\\")) or model.root,
        "version": __version__,
        "generated": int(time.time()),
        "head": model.head,
        "summary": s,
        "warnings": model_warnings(model, cfg),  # OZ-007
        "orphan_loc": sum(o.loc for o in A.knowledge_risk(model, cfg)),
        "files": files,
        "files_total": len(model.files),
        "pairs": pairs,
        "areas": areas,
        "orphans": orphans,
        "people": people,
        "activity": model.activity,
        "monthly": model.monthly,
        "trend": _trend_data(model, cfg),
        "functions": fdata["items"],
        "fn_meta": fdata["meta"],
        "review": _review_data(model, cfg),
        "cfg": {"inactive_days": cfg.inactive_days, "half_life_days": cfg.half_life_days,
                "min_revisions": cfg.min_revisions, "min_shared": cfg.min_shared,
                "max_changeset": cfg.max_changeset},
    }


def _embed(data: Dict[str, Any]) -> str:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    # Safe inside <script>: no "</script>", no HTML comment openers, no JS line separators.
    return (text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def render_html(model: Model, cfg: Config) -> str:
    data = report_data(model, cfg)
    title = f"gitseismo · {data['name']}"
    # OZ-008: split-based substitution; a repo name containing __DATA__/__TITLE__ cannot corrupt the page.
    head, rest = TEMPLATE.split("__TITLE__", 1)
    mid, tail = rest.split("__DATA__", 1)
    return head + _html_escape(title) + mid + _embed(data) + tail


def _html_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>__TITLE__</title>
<style>
:root{
  --bg:#f6f5f2;--panel:#ffffff;--ink:#1d1d1b;--muted:#6b6a65;--line:#e4e2dc;--soft:#efede8;
  --hot:#d9480f;--warm:#f08c00;--cool:#1c7ed6;--ok:#2b8a3e;--bad:#c92a2a;--accent:#5f3dc4;
  --t0:#e9ecef;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
}
@media (prefers-color-scheme:dark){:root{
  --bg:#141413;--panel:#1d1d1b;--ink:#ecebe6;--muted:#9c9a92;--line:#2f2e2b;--soft:#262523;
  --hot:#ff6b3d;--warm:#ffa94d;--cool:#4dabf7;--ok:#51cf66;--bad:#ff6b6b;--accent:#9775fa;--t0:#2b2b29;
}}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:var(--cool)}
header{padding:28px 32px 8px;max-width:1280px;margin:0 auto}
h1{font-size:26px;margin:0 0 2px;letter-spacing:-.01em}
h1 .logo{display:inline-block;width:26px;height:26px;vertical-align:-4px;margin-right:8px}
.sub{color:var(--muted);font-size:13px}
nav{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(6px);border-bottom:1px solid var(--line)}
nav .in{max-width:1280px;margin:0 auto;padding:0 24px;display:flex;gap:4px;overflow-x:auto}
nav button{background:none;border:0;color:var(--muted);padding:12px 12px;font:inherit;font-weight:600;cursor:pointer;border-bottom:2px solid transparent;white-space:nowrap}
nav button.on{color:var(--ink);border-color:var(--hot)}
main{max-width:1280px;margin:0 auto;padding:20px 32px 60px}
section{display:none}section.on{display:block}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:8px 0 20px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.card .k{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.06em}
.card .v{font-size:26px;font-weight:700;margin-top:2px}
.card .v .pill{font-size:22px;padding:0 14px}
.card .n{color:var(--muted);font-size:12px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin-bottom:18px}
.panel h2{font-size:17px;margin:0 0 4px}
.panel p.d{margin:0 0 12px;color:var(--muted);font-size:13px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:18px}
@media(max-width:900px){.grid2{grid-template-columns:1fr}main,header{padding-left:16px;padding-right:16px}}
table{width:100%;border-collapse:collapse;font-size:13.5px}
th{text-align:left;color:var(--muted);font-weight:600;font-size:12px;padding:6px 8px;border-bottom:1px solid var(--line);cursor:pointer;user-select:none;white-space:nowrap}
td{padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
tr:hover td{background:var(--soft)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.path{font-family:var(--mono);font-size:12.5px;word-break:break-all}
.clickable{cursor:pointer}
.bar{display:inline-block;height:8px;border-radius:4px;background:var(--hot);vertical-align:middle}
.pill{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:700}
.tf1{background:color-mix(in srgb,var(--bad) 18%,transparent);color:var(--bad)}
.tf2{background:color-mix(in srgb,var(--warm) 22%,transparent);color:var(--warm)}
.tf3{background:color-mix(in srgb,var(--ok) 18%,transparent);color:var(--ok)}
.tag{display:inline-block;font-size:11px;padding:0 6px;border-radius:4px;background:var(--soft);color:var(--muted);margin-left:6px}
input.search{width:100%;max-width:360px;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--panel);color:var(--ink);font:inherit;margin-bottom:10px}
#treemap{position:relative;width:100%;height:560px;border-radius:10px;overflow:hidden;background:var(--soft)}
#treemap .r{position:absolute;overflow:hidden;border:1px solid var(--bg);font-size:11px;line-height:1.2;padding:2px 3px;color:#111;cursor:pointer}
#treemap .d{position:absolute;border:1px solid color-mix(in srgb,var(--ink) 25%,transparent);pointer-events:none}
#treemap .dl{position:absolute;font-size:11px;font-weight:700;color:var(--ink);padding:1px 4px;pointer-events:none;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;background:color-mix(in srgb,var(--bg) 70%,transparent);border-radius:0 0 4px 0}
.legend{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--muted);margin-top:8px}
.legend .g{width:160px;height:10px;border-radius:5px;background:linear-gradient(90deg,var(--t0),#ffd8a8,#ff922b,#e8590c,#c92a2a)}
#tip{position:fixed;pointer-events:none;z-index:20;background:var(--panel);color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:12.5px;box-shadow:0 6px 24px rgba(0,0,0,.18);max-width:420px;display:none}
#tip b{font-family:var(--mono);font-size:12px;word-break:break-all}
#graph{width:100%;height:560px;display:block;border-radius:10px;background:var(--soft)}
.drawer{position:fixed;top:0;right:0;width:min(520px,100%);height:100%;background:var(--panel);border-left:1px solid var(--line);box-shadow:-8px 0 30px rgba(0,0,0,.15);z-index:30;transform:translateX(105%);transition:transform .2s;overflow:auto;padding:22px}
.drawer.on{transform:none}
.drawer .x{position:absolute;top:14px;right:16px;border:0;background:var(--soft);color:var(--ink);border-radius:8px;padding:4px 10px;cursor:pointer;font:inherit}
.drawer h3{font-family:var(--mono);font-size:14px;word-break:break-all;margin:0 34px 8px 0}
.kv{display:grid;grid-template-columns:auto 1fr;gap:4px 14px;font-size:13px;margin:10px 0 16px}
.kv div:nth-child(odd){color:var(--muted)}
svg text{fill:var(--muted);font-size:11px}
.heat td{padding:0;border:0}
.heat .c{width:100%;height:18px;border-radius:3px}
.muted{color:var(--muted)}
.empty{color:var(--muted);padding:18px 0}
footer{max-width:1280px;margin:0 auto;padding:0 32px 40px;color:var(--muted);font-size:12px}
details summary{cursor:pointer;font-weight:600}
code{font-family:var(--mono);font-size:12.5px;background:var(--soft);padding:1px 5px;border-radius:4px}
.tb{display:flex;gap:10px;align-items:flex-start;flex-wrap:wrap}
.tb input.search{flex:1 1 220px}
button.csv{border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:8px;padding:7px 12px;font:inherit;font-size:13px;font-weight:600;cursor:pointer}
button.csv:hover{background:var(--soft)}
.who{cursor:pointer;border-bottom:1px dotted var(--muted)}
.who:hover{color:var(--accent)}
.tag.ex{background:color-mix(in srgb,var(--ok) 18%,transparent);color:var(--ok)}
.trcards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin:8px 0 18px}
.tr-better{color:var(--ok)}.tr-worse{color:var(--bad)}.tr-same{color:var(--muted)}
.tr-badge{display:inline-block;padding:1px 9px;border-radius:999px;font-size:12px;font-weight:700;margin-left:6px;vertical-align:middle}
.tr-badge.tr-better{background:color-mix(in srgb,var(--ok) 18%,transparent)}
.tr-badge.tr-worse{background:color-mix(in srgb,var(--bad) 18%,transparent)}
.tr-badge.tr-same{background:var(--soft)}
.charts{display:grid;grid-template-columns:1fr 1fr;gap:18px}
@media(max-width:900px){.charts{grid-template-columns:1fr}}
.chart svg{width:100%;height:auto;display:block}
.chart h3{font-size:14px;margin:0 0 2px}
.chart .pt{cursor:pointer}
.chart .pt:focus{outline:none;stroke:var(--ink);stroke-width:2}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 10px}
.chips button{border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:999px;padding:3px 11px;font:inherit;font-size:12.5px;cursor:pointer}
.chips button.on{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.rv-score{font-size:44px;font-weight:800;line-height:1}
.rv-low{color:var(--ok)}.rv-medium{color:var(--warm)}.rv-high{color:var(--bad)}
.comp{display:grid;grid-template-columns:110px 1fr;gap:2px 12px;font-size:13px;margin:7px 0}
.comp .track{height:8px;border-radius:4px;background:var(--soft);align-self:center;overflow:hidden}
.comp .track i{display:block;height:100%;border-radius:4px}
.comp .why{grid-column:2;color:var(--muted);font-size:12px}
.drawer h4{margin:16px 0 6px;font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.spark{display:block;width:100%;height:auto}
</style>
</head>
<body>
<header>
  <h1><svg class="logo" viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="8" fill="#1d1d1b"/><path d="M3 17h5l3-8 4 15 4-19 3 12h7" fill="none" stroke="#ff6b3d" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg><span id="title"></span></h1>
  <div class="sub" id="subtitle"></div>
</header>
<nav><div class="in" id="tabs"></div></nav>
<main>
  <section id="s-overview"></section>
  <section id="s-hotspots"></section>
  <section id="s-coupling"></section>
  <section id="s-knowledge"></section>
  <section id="s-people"></section>
  <section id="s-trend"></section>
  <section id="s-activity"></section>
  <section id="s-method"></section>
</main>
<footer id="foot"></footer>
<div id="tip"></div>
<aside class="drawer" id="drawer"><button class="x" id="dx" aria-label="Close">✕</button><div id="dbody"></div></aside>
<script id="gitseismo-data" type="application/json">__DATA__</script>
<script>
"use strict";
const D = JSON.parse(document.getElementById("gitseismo-data").textContent);
const $ = (s, el) => (el || document).querySelector(s);
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmt = n => Number(n).toLocaleString("en-US");
const pct = x => Math.round(x * 100) + "%";
const day = ts => ts ? new Date(ts * 1000).toISOString().slice(0, 10) : "-";
const ago = ts => { if (!ts) return "-"; const d = (D.generated - ts) / 86400; if (d < 1) return "today"; if (d < 60) return Math.floor(d) + "d ago"; if (d < 730) return Math.floor(d / 30.4) + "mo ago"; return (d / 365.25).toFixed(1) + "y ago"; };
const S = D.summary;
const fileByPath = new Map(D.files.map(f => [f.p, f]));

function heatColor(t) {
  // 0 -> neutral, 1 -> deep red. Stops chosen to stay readable with dark text.
  const stops = [[233,236,239],[255,216,168],[255,146,43],[232,89,12],[201,42,42]];
  t = Math.max(0, Math.min(1, t)) * (stops.length - 1);
  const i = Math.min(stops.length - 2, Math.floor(t)), f = t - i;
  const c = stops[i].map((v, k) => Math.round(v + (stops[i + 1][k] - v) * f));
  return `rgb(${c[0]},${c[1]},${c[2]})`;
}
function who(n) { return `<span class="who" data-person="${esc(n)}" title="Show what ${esc(n)} knows">${esc(n)}</span>`; }
function tfPill(tf) { const cls = tf <= 1 ? "tf1" : tf === 2 ? "tf2" : "tf3"; return `<span class="pill ${cls}">${tf}</span>`; }
const tip = $("#tip");
function showTip(html, e) { tip.innerHTML = html; tip.style.display = "block"; moveTip(e); }
function moveTip(e) { const w = tip.offsetWidth, h = tip.offsetHeight; let x = e.clientX + 14, y = e.clientY + 14; if (x + w > innerWidth - 8) x = e.clientX - w - 14; if (y + h > innerHeight - 8) y = e.clientY - h - 14; tip.style.left = x + "px"; tip.style.top = y + "px"; }
function hideTip() { tip.style.display = "none"; }

// ------------------------------------------------------------------ tabs
const TABS = [["overview","Overview"],["hotspots","Hotspots"],["coupling","Hidden coupling"],["knowledge","Knowledge map"],["people","People"],["trend","Trend"],["activity","Activity"],["method","How it works"]];
const rendered = {};
function go(id) {
  document.querySelectorAll("nav button").forEach(b => b.classList.toggle("on", b.dataset.id === id));
  document.querySelectorAll("main section").forEach(s => s.classList.toggle("on", s.id === "s-" + id));
  if (!rendered[id]) { rendered[id] = true; RENDER[id](); }
  if (location.hash !== "#" + id) history.replaceState(null, "", "#" + id);
}
$("#tabs").innerHTML = TABS.map(([id, t]) => `<button data-id="${id}">${t}</button>`).join("");
$("#tabs").addEventListener("click", e => { const b = e.target.closest("button"); if (b) go(b.dataset.id); });

$("#title").textContent = D.name;
$("#subtitle").textContent = `${fmt(S.commits)} commits · ${day(S.first_ts)} → ${day(S.last_ts)} · generated ${new Date(D.generated * 1000).toLocaleString()} · gitseismo ${D.version}`;
$("#foot").innerHTML = `Generated locally by <a href="https://github.com/atg06/gitseismo">gitseismo</a> ${esc(D.version)} from git history only. No code or data left your machine.` + (D.head ? ` HEAD <code>${esc(D.head.slice(0, 10))}</code>` : "");

// -------------------------------------------------------------------- CSV
// RFC 4180 quoting; cells that a spreadsheet would run as a formula get a leading apostrophe.
function csvCell(v) {
  let s = v == null ? "" : String(v);
  if (typeof v !== "number" && /^[=+\-@\t\r]/.test(s)) s = "'" + s;
  return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}
function csvText(header, rows) { return "\ufeff" + [header].concat(rows).map(r => r.map(csvCell).join(",")).join("\r\n") + "\r\n"; }
function downloadCsv(name, header, rows) {
  const url = URL.createObjectURL(new Blob([csvText(header, rows)], {type: "text/csv;charset=utf-8"}));
  const a = document.createElement("a"); a.href = url; a.download = name; a.style.display = "none";
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 4000);
}

// ------------------------------------------------------------ table helper
function table(el, cols, rows, opts) {
  opts = opts || {};
  let key = opts.sort || null, dir = -1, filter = "", cur = rows;
  const wrap = document.createElement("div");
  if (opts.search || opts.csv) {
    wrap.innerHTML = `<div class="tb">` + (opts.search ? `<input class="search" placeholder="Filter by path or name…" aria-label="Filter">` : "") + (opts.csv ? `<button class="csv" type="button" title="Download the rows shown (after filtering) as a CSV file">CSV</button>` : "") + `</div>`;
  }
  const t = document.createElement("table"); wrap.appendChild(t); el.appendChild(wrap);
  const more = document.createElement("div"); more.className = "muted"; more.style.fontSize = "12px"; more.style.marginTop = "6px"; wrap.appendChild(more);
  const limit = opts.limit || 200;
  function draw() {
    let r = rows;
    if (filter) { const f = filter.toLowerCase(); r = r.filter(x => cols.some(c => c.search && String(c.search(x)).toLowerCase().includes(f))); }
    if (key) { const c = cols.find(c => c.key === key); r = r.slice().sort((a, b) => { const va = c.sortv(a), vb = c.sortv(b); return (va < vb ? -1 : va > vb ? 1 : 0) * dir; }); }
    cur = r;
    const head = "<tr>" + cols.map(c => `<th class="${c.num ? "num" : ""}" data-k="${c.key}">${c.label}${key === c.key ? (dir < 0 ? " ↓" : " ↑") : ""}</th>`).join("") + "</tr>";
    t.innerHTML = head + (r.length ? r.slice(0, limit).map((x, i) => `<tr data-i="${rows.indexOf(x)}">` + cols.map(c => `<td class="${c.num ? "num" : ""}">${c.html(x)}</td>`).join("") + "</tr>").join("") : `<tr><td colspan="${cols.length}" class="empty">Nothing here.</td></tr>`);
    more.textContent = r.length > limit ? `Showing ${limit} of ${fmt(r.length)} rows.` : "";
  }
  t.addEventListener("click", e => {
    if (e.target.closest("[data-person]")) return;
    const th = e.target.closest("th");
    if (th) { const c = cols.find(c => c.key === th.dataset.k); if (c && c.sortv) { if (key === c.key) dir = -dir; else { key = c.key; dir = c.num ? -1 : 1; } draw(); } return; }
    const tr = e.target.closest("tr[data-i]"); if (tr && opts.onRow) opts.onRow(rows[+tr.dataset.i]);
  });
  if (opts.search) wrap.querySelector("input").addEventListener("input", e => { filter = e.target.value.trim(); draw(); });
  if (opts.csv) wrap.querySelector("button.csv").addEventListener("click", () => downloadCsv(opts.csv.name, opts.csv.header, cur.map(opts.csv.row)));
  draw();
}

// ------------------------------------------------------------- file drawer
function openFile(path) {
  const f = fileByPath.get(path);
  const comps = f ? f.co.map(([o, n, r]) => ({o, n, r, c: n / r})) : [];
  let h = `<h3>${esc(path)}</h3>`;
  if (f) {
    h += `<div class="kv"><div>Hotspot score</div><div><span class="bar" style="width:${Math.max(4, f.score * 140)}px;background:${heatColor(f.score)}"></span> ${f.score.toFixed(2)}</div>
      <div>Commits</div><div>${fmt(f.revs)}</div><div>Lines now</div><div>${fmt(f.loc)}</div>
      <div>Lines changed</div><div>${fmt(f.churn)}</div><div>Last change</div><div>${day(f.last)} (${ago(f.last)})</div>
      <div>Authors</div><div>${f.nauth}</div></div>`;
    h += `<h4>Who knows it</h4><table>` + f.own.map(([a, s]) => `<tr><td>${who(a)}</td><td class="num">${pct(s)}</td><td style="width:45%"><span class="bar" style="width:${Math.max(3, s * 100)}%;background:var(--cool)"></span></td></tr>`).join("") + `</table>`;
  }
  h += `<h4>Changes together with</h4>`;
  h += comps.length ? `<table>` + comps.slice(0, 25).map(c => `<tr class="clickable" data-p="${esc(c.o)}"><td class="path">${esc(c.o)}</td><td class="num">${pct(c.c)}</td><td class="num muted">${c.n}/${c.r}</td></tr>`).join("") + `</table><p class="muted" style="font-size:12px">% = share of this file's commits that also touched the other file.</p>`
    : `<p class="muted">No strong co-change partners (needs ${D.cfg.min_revisions}+ commits and ${D.cfg.min_shared}+ shared).</p>`;
  h += functionPanel(path);
  $("#dbody").innerHTML = h;
  $("#drawer").classList.add("on");
}
function sparkline(pts) {
  // pts: [[ts, value], ...] oldest first
  const W = 440, H = 120, l = 44, r = 12, t = 12, b = 24;
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y1 = Math.max(...ys, 1), y0 = 0;
  const X = v => x1 === x0 ? (l + W - r) / 2 : l + (v - x0) / (x1 - x0) * (W - l - r);
  const Y = v => H - b - (v - y0) / (y1 - y0) * (H - b - t);
  let g = `<svg class="spark" viewBox="0 0 ${W} ${H}" role="img" aria-label="Indentation complexity over the last versions">`;
  [0, 0.5, 1].forEach(f => { const v = y1 * f; g += `<line x1="${l}" x2="${W - r}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)"/><text x="${l - 5}" y="${Y(v) + 4}" text-anchor="end">${fmt(Math.round(v))}</text>`; });
  g += `<polyline fill="none" stroke="var(--accent)" stroke-width="2" points="${pts.map(p => X(p[0]) + "," + Y(p[1])).join(" ")}"/>`;
  pts.forEach(p => { g += `<circle cx="${X(p[0])}" cy="${Y(p[1])}" r="3.5" fill="var(--accent)"><title>${day(p[0])}: complexity ${fmt(p[1])}</title></circle>`; });
  g += `<text x="${l}" y="${H - 6}">${day(x0)}</text><text x="${W - r}" y="${H - 6}" text-anchor="end">${day(x1)}</text></svg>`;
  return g;
}
function functionPanel(path) {
  const fd = (D.functions || {})[path];
  if (!fd) return "";
  let h = "";
  if (fd.fn) {
    h += `<h4>Functions that change most <span class="tag">${esc(fd.lang)}</span></h4>`;
    h += fd.fn.length ? `<table><tr><th>Function</th><th class="num">Changes</th><th class="num">Lines</th><th class="num">Last</th></tr>` + fd.fn.map(f => `<tr><td class="path">${esc(f[0])}</td><td class="num">${fmt(f[1])}</td><td class="num">${fmt(f[2])}</td><td class="num muted">${ago(f[3])}</td></tr>`).join("") + `</table>` + (fd.trunc ? `<p class="muted" style="font-size:12px">History was cut short by the time limit.</p>` : "") : `<p class="muted">No function-level changes found.</p>`;
    if (fd.pairs && fd.pairs.length) h += `<h4>Functions that change together</h4><table>` + fd.pairs.map(p => `<tr><td class="path">${esc(p[0])}</td><td class="muted">⇄</td><td class="path">${esc(p[1])}</td><td class="num">${fmt(p[2])}×</td></tr>`).join("") + `</table>`;
  }
  if (fd.cx) {
    h += `<h4>Complexity</h4><div class="kv"><div>Indentation complexity</div><div>${fmt(fd.cx.total)} total · ${fd.cx.mean.toFixed(2)} per line · deepest ${fd.cx.max}</div><div>Code lines</div><div>${fmt(fd.cx.lines)}</div></div>`;
    h += fd.cxt && fd.cxt.length > 1 ? sparkline(fd.cxt.map(p => [p[0], p[1]])) + `<p class="muted" style="font-size:12px">Last ${fd.cxt.length} versions. Rising means the file gets harder to read.</p>` : `<p class="muted" style="font-size:12px">Not enough versions for a trend.</p>`;
  }
  return h;
}
function openPerson(name) {
  const p = D.people.find(x => x.name === name);
  let h = `<h3 style="font-family:inherit">${esc(name)}</h3>`;
  if (!p) { h += `<p class="muted">No detail: ${esc(name)} is outside the ${fmt(D.people.length)} people listed.</p>`; }
  else {
    h += `<div class="kv"><div>Status</div><div>${p.act ? '<span class="pill tf3">active</span>' : '<span class="pill tf2">inactive</span>'}</div>
      <div>Commits</div><div>${fmt(p.commits)}</div><div>Lines changed</div><div>${fmt(p.lines)}</div>
      <div>First commit</div><div>${day(p.first)}</div><div>Last commit</div><div>${day(p.last)} (${ago(p.last)})</div>
      <div>Files they know</div><div>${fmt(p.kf)} (${fmt(p.kl)} lines)</div></div>`;
    h += `<h4>Areas they know</h4>` + (p.ka.length ? `<table>` + p.ka.map(a => `<tr><td class="path">${esc(a[0])}</td><td class="num">${fmt(a[1])} file${a[1] === 1 ? "" : "s"}</td></tr>`).join("") + `</table>` : `<p class="muted">None: no file where they wrote a fifth of the changes.</p>`);
    h += `<h4>Biggest files they know</h4>` + (p.kt.length ? `<table>` + p.kt.map(f => `<tr class="clickable" data-p="${esc(f[0])}"><td class="path">${esc(f[0])}</td><td class="num">${pct(f[1])}</td></tr>`).join("") + `</table><p class="muted" style="font-size:12px">% = their share of the changes to the file.</p>` : `<p class="muted">-</p>`);
  }
  $("#dbody").innerHTML = h;
  $("#drawer").classList.add("on");
}
document.addEventListener("click", e => { const w = e.target.closest && e.target.closest("[data-person]"); if (w) { e.stopPropagation(); openPerson(w.dataset.person); } }, true);
$("#dx").onclick = () => $("#drawer").classList.remove("on");
document.addEventListener("keydown", e => { if (e.key === "Escape") $("#drawer").classList.remove("on"); });
$("#dbody").addEventListener("click", e => { const tr = e.target.closest("tr[data-p]"); if (tr) openFile(tr.dataset.p); });

// ---------------------------------------------------------------- overview
const RENDER = {};
RENDER.overview = () => {
  const el = $("#s-overview");
  const lossShare = S.loc ? D.orphan_loc / S.loc : 0;
  const worst = D.files.slice().sort((a, b) => b.score - a.score)[0];
  const strong = D.pairs[0];
  const warn = (D.warnings || []).map(w => `<div class="panel" style="border-left:4px solid #d9a400;margin-bottom:10px"><strong>Warning:</strong> ${esc(w)}</div>`).join("");
  el.innerHTML = warn + `<div class="cards">
    <div class="card"><div class="k">Truck factor</div><div class="v">${tfPill(S.truck_factor)}</div><div class="n">${S.key_people.length ? esc(S.key_people.slice(0, 3).join(", ")) : "—"}</div></div>
    <div class="card"><div class="k">Active people</div><div class="v">${fmt(S.active_authors)}<span class="muted" style="font-size:15px"> / ${fmt(S.authors)}</span></div><div class="n">committed in the last ${D.cfg.inactive_days} days of history</div></div>
    <div class="card"><div class="k">Orphaned code</div><div class="v">${pct(lossShare)}</div><div class="n">${fmt(D.orphan_loc)} lines nobody active knows</div></div>
    <div class="card"><div class="k">Files</div><div class="v">${fmt(S.files)}</div><div class="n">${fmt(S.loc)} lines of text</div></div>
    <div class="card"><div class="k">Commits</div><div class="v">${fmt(S.commits)}</div><div class="n">${S.bot_commits_skipped ? fmt(S.bot_commits_skipped) + " bot commits ignored" : "no bot commits"}${S.truncated ? " · history truncated" : ""}</div></div>
  </div>
  <div class="grid2">
    <div class="panel"><h2>Where the ground shakes</h2><p class="d">Top hotspots: big files that keep changing. Refactoring here pays off most.</p><div id="ov-hot"></div></div>
    <div class="panel"><h2>Fault lines</h2><p class="d">Files that change together. Change one, check the other.</p><div id="ov-pairs"></div></div>
  </div>
  <div class="panel"><h2>Knowledge map</h2><p class="d">Areas with the lowest truck factor first.</p><div id="ov-areas"></div></div>`;
  if (D.review) el.insertAdjacentHTML("afterbegin", reviewPanel(D.review));
  const hot = D.files.slice().sort((a, b) => b.score - a.score).slice(0, 8);
  $("#ov-hot").innerHTML = hot.length ? "<table>" + hot.map(f => `<tr class="clickable" data-p="${esc(f.p)}"><td style="width:110px"><span class="bar" style="width:${Math.max(4, f.score * 100)}px;background:${heatColor(f.score)}"></span></td><td class="path">${esc(f.p)}</td><td class="num muted">${fmt(f.revs)}×</td></tr>`).join("") + "</table>" : `<div class="empty">No history yet.</div>`;
  $("#ov-pairs").innerHTML = D.pairs.length ? "<table>" + D.pairs.slice(0, 8).map(p => `<tr><td class="path clickable" data-p="${esc(p.a)}">${esc(p.a)}</td><td class="muted">⇄</td><td class="path clickable" data-p="${esc(p.b)}">${esc(p.b)}</td><td class="num">${pct(p.d)}</td></tr>`).join("") + "</table>" : `<div class="empty">Not enough history for reliable patterns yet.</div>`;
  $("#ov-areas").innerHTML = D.areas.length ? "<table><tr><th>Area</th><th class='num'>TF</th><th>Main people</th><th class='num'>Lines</th><th class='num'>By active people</th></tr>" + D.areas.slice(0, 8).map(a => `<tr><td class="path">${esc(a.area)}</td><td class="num">${tfPill(a.tf)}</td><td>${a.owners.slice(0, 3).map(o => who(o[0]) + " " + pct(o[1])).join(", ")}</td><td class="num">${fmt(a.loc)}</td><td class="num">${pct(a.active)}</td></tr>`).join("") + "</table>" : `<div class="empty">No areas with enough files.</div>`;
  el.addEventListener("click", e => { const t = e.target.closest("[data-p]"); if (t) openFile(t.dataset.p); });
};

function reviewPanel(r) {
  const col = {low: "var(--ok)", medium: "var(--warm)", high: "var(--bad)"}[r.level] || "var(--muted)";
  const comps = r.comps.map(c => `<div class="comp"><div>${esc(String(c[0]).replace(/_/g, " "))}</div><div class="track" title="${pct(c[1])} of its weight ${pct(c[2])}"><i style="width:${Math.max(2, c[1] * 100)}%;background:${col}"></i></div><div class="why">${esc(c[3])}</div></div>`).join("");
  const rv = r.reviewers.length ? "<table>" + r.reviewers.map(v => `<tr><td>${who(v.name)}</td><td class="num">${pct(v.share)}</td><td class="muted" style="font-size:12px">${esc(v.reason)}</td></tr>`).join("") + "</table>" : `<p class="muted">No active person knows these files.</p>`;
  const ms = r.misses.length ? "<table>" + r.misses.map(m => `<tr class="clickable" data-p="${esc(m[0])}"><td class="path">${esc(m[0])}</td><td class="num muted">${pct(m[1])} · ${m[2]}×</td></tr>`).join("") + "</table>" : `<p class="muted">Nothing usual is missing.</p>`;
  return `<div class="panel" id="review" style="border-left:4px solid ${col}"><h2>Review: uncommitted changes</h2><p class="d">${fmt(r.n)} changed file${r.n === 1 ? "" : "s"} in the working tree, scored 0-100 for review risk.</p>
    <div class="grid2"><div><div class="rv-score rv-${esc(r.level)}">${fmt(r.score)}<span class="muted" style="font-size:16px"> / 100 · ${esc(r.level)}</span></div>${comps}</div>
    <div><h4 style="margin:0 0 4px">Suggested reviewers</h4>${rv}<h4 style="margin:14px 0 4px">Usual companions not in the change</h4>${ms}</div></div></div>`;
}

// ---------------------------------------------------------------- hotspots
RENDER.hotspots = () => {
  const el = $("#s-hotspots");
  el.innerHTML = `<div class="panel"><h2>Hotspot map</h2><p class="d">Each box is a file. Size = lines of code, colour = hotspot score (recent change rate × size). Click a file for details.${D.files_total > D.files.length ? ` Showing the ${fmt(D.files.length)} largest of ${fmt(D.files_total)} files.` : ""}</p><div id="treemap" role="img" aria-label="Treemap of files"></div><div class="legend">cold <span class="g"></span> hot</div></div>
  <div class="panel"><h2>All files</h2><div id="hot-table"></div></div>`;
  drawTreemap();
  addEventListener("resize", debounce(drawTreemap, 150));
  const rows = D.files.slice().sort((a, b) => b.score - a.score);
  table($("#hot-table"), [
    {key: "score", label: "Score", num: true, sortv: x => x.score, html: x => `<span class="bar" style="width:${Math.max(3, x.score * 60)}px;background:${heatColor(x.score)}"></span> ${x.score.toFixed(2)}`},
    {key: "p", label: "File", sortv: x => x.p, search: x => x.p + " " + x.own.map(o => o[0]).join(" "), html: x => `<span class="path">${esc(x.p)}</span>`},
    {key: "revs", label: "Commits", num: true, sortv: x => x.revs, html: x => fmt(x.revs)},
    {key: "loc", label: "Lines", num: true, sortv: x => x.loc, html: x => fmt(x.loc)},
    {key: "nauth", label: "Authors", num: true, sortv: x => x.nauth, html: x => x.nauth},
    {key: "own", label: "Top owner", sortv: x => (x.own[0] || [""])[0], html: x => x.own[0] ? who(x.own[0][0]) + ` <span class="muted">${pct(x.own[0][1])}</span>` : "-"},
    {key: "last", label: "Last change", num: true, sortv: x => x.last, html: x => ago(x.last)},
  ], rows, {search: true, onRow: x => openFile(x.p), limit: 300,
    csv: {name: "hotspots.csv", header: ["path", "score", "commits", "lines", "lines_changed", "authors", "top_owner", "top_owner_share", "last_change"],
      row: x => [x.p, x.score, x.revs, x.loc, x.churn, x.nauth, x.own[0] ? x.own[0][0] : "", x.own[0] ? x.own[0][1] : "", day(x.last)]}});
};
function debounce(fn, ms) { let t; return () => { clearTimeout(t); t = setTimeout(fn, ms); }; }

function buildTree() {
  const root = {name: "", children: new Map(), size: 0};
  for (const f of D.files) {
    if (f.loc <= 0) continue;
    const parts = f.p.split("/");
    let node = root;
    for (let i = 0; i < parts.length - 1; i++) {
      if (!node.children.has(parts[i])) node.children.set(parts[i], {name: parts[i], path: parts.slice(0, i + 1).join("/") + "/", children: new Map(), size: 0});
      node = node.children.get(parts[i]);
    }
    node.children.set(parts[parts.length - 1], {name: parts[parts.length - 1], file: f, size: f.loc});
  }
  (function sum(n) { if (n.file) return n.size; n.size = 0; for (const c of n.children.values()) n.size += sum(c); return n.size; })(root);
  // collapse single-child directory chains: a/b/c -> "a/b/c"
  (function collapse(n) {
    if (n.file) return;
    for (const [k, c] of Array.from(n.children)) {
      let cur = c;
      while (!cur.file && cur.children.size === 1 && !Array.from(cur.children.values())[0].file) {
        const only = Array.from(cur.children.values())[0];
        cur = {name: cur.name + "/" + only.name, path: only.path, children: only.children, size: only.size};
      }
      n.children.set(k, cur); collapse(cur);
    }
  })(root);
  return root;
}
function squarify(items, x, y, w, h) {
  // items: [{size, ...}] sorted desc. Returns [{item, x, y, w, h}]
  const out = [], total = items.reduce((s, i) => s + i.size, 0);
  if (!total || w <= 0 || h <= 0) return out;
  const scale = (w * h) / total;
  let rest = items.map(i => ({item: i, area: i.size * scale}));
  while (rest.length) {
    const side = Math.min(w, h);
    let row = [], best = Infinity;
    for (const r of rest) {
      const test = row.concat([r]);
      const sum = test.reduce((s, t) => s + t.area, 0);
      const mx = Math.max(...test.map(t => t.area)), mn = Math.min(...test.map(t => t.area));
      const worst = Math.max(side * side * mx / (sum * sum), (sum * sum) / (side * side * mn));
      if (worst > best) break;
      best = worst; row = test;
    }
    const sum = row.reduce((s, t) => s + t.area, 0);
    if (w >= h) { const cw = sum / h; let cy = y; for (const r of row) { const ch = r.area / cw; out.push({item: r.item, x, y: cy, w: cw, h: ch}); cy += ch; } x += cw; w -= cw; }
    else { const ch = sum / w; let cx = x; for (const r of row) { const cw = r.area / ch; out.push({item: r.item, x: cx, y, w: cw, h: ch}); cx += cw; } y += ch; h -= ch; }
    rest = rest.slice(row.length);
  }
  return out;
}
function drawTreemap() {
  const el = $("#treemap"); if (!el || !el.offsetWidth) return;
  const W = el.clientWidth, H = el.clientHeight, parts = [];
  const tree = buildTree();
  if (!tree.size) { el.innerHTML = `<div class="empty" style="padding:20px">No text files with history.</div>`; return; }
  (function lay(node, x, y, w, h, depth) {
    const kids = Array.from(node.children.values()).filter(c => c.size > 0).sort((a, b) => b.size - a.size);
    for (const r of squarify(kids, x, y, w, h)) {
      const n = r.item;
      if (n.file) {
        const f = n.file, big = r.w > 46 && r.h > 16;
        parts.push(`<div class="r" data-p="${esc(f.p)}" style="left:${r.x}px;top:${r.y}px;width:${r.w}px;height:${r.h}px;background:${heatColor(f.score)};color:${f.score >= 0.62 ? "#fff" : "#111"}">${big ? esc(n.name) : ""}</div>`);
      } else {
        const label = r.w > 60 && r.h > 34;
        parts.push(`<div class="d" style="left:${r.x}px;top:${r.y}px;width:${r.w}px;height:${r.h}px"></div>`);
        const pad = label ? 16 : 1;
        lay(n, r.x + 1, r.y + pad, r.w - 2, r.h - pad - 1, depth + 1);
        if (label) parts.push(`<div class="dl" style="left:${r.x}px;top:${r.y}px;max-width:${r.w}px">${esc(n.name)}/</div>`);
      }
    }
  })(tree, 0, 0, W, H, 0);
  el.innerHTML = parts.join("");
}
document.addEventListener("mousemove", e => {
  const r = e.target.closest && e.target.closest("#treemap .r");
  if (!r) { if (tip.dataset.src === "tm") { hideTip(); tip.dataset.src = ""; } return; }
  const f = fileByPath.get(r.dataset.p); tip.dataset.src = "tm";
  showTip(`<b>${esc(f.p)}</b><br>score ${f.score.toFixed(2)} · ${fmt(f.revs)} commits · ${fmt(f.loc)} lines<br><span class="muted">${esc(f.own.map(o => o[0] + " " + pct(o[1])).join(", "))}</span>`, e);
});
document.addEventListener("click", e => { const r = e.target.closest && e.target.closest("#treemap .r"); if (r) openFile(r.dataset.p); });

// ---------------------------------------------------------------- coupling
RENDER.coupling = () => {
  const el = $("#s-coupling");
  el.innerHTML = `<div class="panel"><h2>Change-coupling graph</h2><p class="d">Lines join files that change in the same commits. Thicker = stronger. Purple lines cross directories: coupling that the folder structure hides. Drag to move, click a file for details.</p><canvas id="graph"></canvas></div>
  <div class="panel"><h2>All coupled pairs</h2><p class="d">Degree = shared commits / average commits of the two files. A→B = share of A's commits that also touched B. Ranked by the 95% lower bound, so pairs backed by more history come first.</p><div id="pair-table"></div></div>`;
  table($("#pair-table"), [
    {key: "s", label: "Evidence", num: true, sortv: x => x.s, html: x => `<span class="bar" style="width:${Math.max(3, x.d * 60)}px;background:var(--accent)"></span> ${pct(x.d)}`},
    {key: "a", label: "File A", sortv: x => x.a, search: x => x.a + " " + x.b, html: x => `<span class="path clickable" data-p="${esc(x.a)}">${esc(x.a)}</span>${x.x ? '<span class="tag">cross-dir</span>' : ""}${x.ex ? '<span class="tag ex" title="Listed as an expected pair in the configuration">expected</span>' : ""}`},
    {key: "b", label: "File B", sortv: x => x.b, html: x => `<span class="path clickable" data-p="${esc(x.b)}">${esc(x.b)}</span>`},
    {key: "n", label: "Together", num: true, sortv: x => x.n, html: x => fmt(x.n)},
    {key: "ab", label: "A→B", num: true, sortv: x => x.ab, html: x => pct(x.ab)},
    {key: "ba", label: "B→A", num: true, sortv: x => x.ba, html: x => pct(x.ba)},
  ], D.pairs, {search: true, limit: 400,
    csv: {name: "coupling.csv", header: ["file_a", "file_b", "shared_commits", "degree", "evidence", "a_to_b", "b_to_a", "commits_a", "commits_b", "cross_dir", "expected"],
      row: x => [x.a, x.b, x.n, x.d, x.s, x.ab, x.ba, x.ra, x.rb, x.x ? "yes" : "no", x.ex ? "yes" : "no"]}});
  el.addEventListener("click", e => { const t = e.target.closest("[data-p]"); if (t) openFile(t.dataset.p); });
  drawGraph();
};
function drawGraph() {
  const cv = $("#graph"), dpr = devicePixelRatio || 1;
  const W = cv.clientWidth, H = cv.clientHeight;
  cv.width = W * dpr; cv.height = H * dpr;
  const ctx = cv.getContext("2d"); ctx.scale(dpr, dpr);
  const edges = D.pairs.slice(0, 90);
  if (!edges.length) { ctx.fillStyle = getComputedStyle(document.body).color; ctx.font = "14px system-ui"; ctx.fillText("Not enough history for reliable coupling yet.", 20, 30); return; }
  const idx = new Map(), nodes = [];
  let seed = 42; const rnd = () => { seed = (seed + 0x6D2B79F5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
  const node = p => { if (!idx.has(p)) { idx.set(p, nodes.length); const a = rnd() * 6.283, r = 60 + rnd() * Math.min(W, H) / 3; nodes.push({p, x: W / 2 + Math.cos(a) * r, y: H / 2 + Math.sin(a) * r, vx: 0, vy: 0, deg: 0, f: fileByPath.get(p)}); } return idx.get(p); };
  const E = edges.map(e => ({s: node(e.a), t: node(e.b), w: e.d, x: e.x}));
  E.forEach(e => { nodes[e.s].deg++; nodes[e.t].deg++; });
  // seeded-ish layout: run a fixed number of force iterations
  function step(alpha) {
    for (let i = 0; i < nodes.length; i++) for (let j = i + 1; j < nodes.length; j++) {
      const a = nodes[i], b = nodes[j]; let dx = b.x - a.x, dy = b.y - a.y, d2 = dx * dx + dy * dy + 0.01;
      const f = 1800 / d2 * alpha, d = Math.sqrt(d2); dx /= d; dy /= d;
      a.vx -= dx * f; a.vy -= dy * f; b.vx += dx * f; b.vy += dy * f;
    }
    for (const e of E) {
      const a = nodes[e.s], b = nodes[e.t]; const dx = b.x - a.x, dy = b.y - a.y, d = Math.sqrt(dx * dx + dy * dy) + 0.01;
      const f = (d - 70) * 0.02 * (0.5 + e.w) * alpha; a.vx += dx / d * f; a.vy += dy / d * f; b.vx -= dx / d * f; b.vy -= dy / d * f;
    }
    for (const n of nodes) { n.vx += (W / 2 - n.x) * 0.004 * alpha; n.vy += (H / 2 - n.y) * 0.004 * alpha; n.x += n.vx; n.y += n.vy; n.vx *= 0.55; n.vy *= 0.55; n.x = Math.max(12, Math.min(W - 12, n.x)); n.y = Math.max(12, Math.min(H - 12, n.y)); }
  }
  for (let i = 0; i < 260; i++) step(1 - i / 300);
  const css = getComputedStyle(document.documentElement);
  const col = {accent: css.getPropertyValue("--accent").trim(), line: css.getPropertyValue("--muted").trim(), ink: css.getPropertyValue("--ink").trim()};
  let hover = -1, drag = -1;
  function draw() {
    ctx.clearRect(0, 0, W, H);
    for (const e of E) {
      const a = nodes[e.s], b = nodes[e.t], on = hover >= 0 && (e.s === hover || e.t === hover);
      ctx.globalAlpha = hover >= 0 && !on ? 0.12 : 0.75;
      ctx.strokeStyle = e.x ? col.accent : col.line; ctx.lineWidth = 0.6 + e.w * 5;
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
    }
    ctx.globalAlpha = 1;
    nodes.forEach((n, i) => {
      const r = 4 + Math.min(10, Math.sqrt(n.f ? n.f.revs : 4)) * 0.9;
      ctx.fillStyle = heatColor(n.f ? n.f.score : 0); ctx.strokeStyle = col.ink; ctx.lineWidth = i === hover ? 2 : 0.6;
      ctx.globalAlpha = hover >= 0 && i !== hover && !E.some(e => (e.s === hover && e.t === i) || (e.t === hover && e.s === i)) ? 0.25 : 1;
      ctx.beginPath(); ctx.arc(n.x, n.y, r, 0, 6.283); ctx.fill(); ctx.stroke();
    });
    ctx.globalAlpha = 1; ctx.fillStyle = col.ink; ctx.font = "11px system-ui";
    nodes.forEach((n, i) => { if (n.deg >= 3 || i === hover) { const name = n.p.split("/").pop(); ctx.fillText(name, n.x + 9, n.y + 4); } });
  }
  function pick(e) { const r = cv.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top; let best = -1, bd = 196; nodes.forEach((n, i) => { const d = (n.x - x) ** 2 + (n.y - y) ** 2; if (d < bd) { bd = d; best = i; } }); return [best, x, y]; }
  cv.onmousemove = e => {
    const [i, x, y] = pick(e);
    if (drag >= 0) { nodes[drag].x = x; nodes[drag].y = y; draw(); return; }
    if (i !== hover) { hover = i; draw(); }
    if (i >= 0) { const n = nodes[i]; showTip(`<b>${esc(n.p)}</b><br>${n.deg} coupled file${n.deg === 1 ? "" : "s"}${n.f ? " · " + fmt(n.f.revs) + " commits" : ""}`, e); cv.style.cursor = "pointer"; } else { hideTip(); cv.style.cursor = "default"; }
  };
  cv.onmousedown = e => { const [i] = pick(e); drag = i; cv._moved = false; };
  cv.onmouseup = e => { const [i] = pick(e); if (drag >= 0 && i === drag) openFile(nodes[i].p); drag = -1; };
  cv.onmouseleave = () => { hover = -1; drag = -1; hideTip(); draw(); };
  draw();
}

// --------------------------------------------------------------- knowledge
RENDER.knowledge = () => {
  const el = $("#s-knowledge");
  el.innerHTML = `<div class="panel"><h2>Areas and their truck factor</h2><p class="d">Truck factor = how many people could leave before more than half of the area's files have nobody left who knows them. 1 is a single point of failure.</p><div id="area-table"></div></div>
  <div class="grid2"><div class="panel"><h2>Orphaned knowledge</h2><p class="d">Files where everyone who knows them stopped committing (${D.cfg.inactive_days}+ days before the newest commit).</p><div id="orph-table"></div></div>
  <div class="panel"><h2>People</h2><p class="d">Lines changed across files that still exist.</p><div id="ppl-table"></div></div></div>`;
  table($("#area-table"), [
    {key: "tf", label: "TF", num: true, sortv: x => x.tf, html: x => tfPill(x.tf)},
    {key: "area", label: "Area", sortv: x => x.area, search: x => x.area + " " + x.owners.map(o => o[0]).join(" "), html: x => `<span class="path">${esc(x.area)}</span>`},
    {key: "files", label: "Files", num: true, sortv: x => x.files, html: x => fmt(x.files)},
    {key: "loc", label: "Lines", num: true, sortv: x => x.loc, html: x => fmt(x.loc)},
    {key: "owners", label: "Owners", sortv: x => (x.owners[0] || [""])[0], html: x => x.owners.slice(0, 3).map(o => `${who(o[0])} <span class="muted">${pct(o[1])}</span>`).join(", ")},
    {key: "active", label: "By active", num: true, sortv: x => x.active, html: x => pct(x.active)},
  ], D.areas, {search: true, sort: null,
    csv: {name: "areas.csv", header: ["area", "truck_factor", "files", "lines", "key_people", "owners", "share_by_active"],
      row: x => [x.area, x.tf, x.files, x.loc, x.key.join("; "), x.owners.map(o => o[0] + " " + pct(o[1])).join("; "), x.active]}});
  table($("#orph-table"), [
    {key: "p", label: "File", sortv: x => x.p, search: x => x.p + " " + x.who.join(" "), html: x => `<span class="path clickable" data-p="${esc(x.p)}">${esc(x.p)}</span>`},
    {key: "loc", label: "Lines", num: true, sortv: x => x.loc, html: x => fmt(x.loc)},
    {key: "who", label: "Knew it", sortv: x => x.who[0], html: x => x.who.map(who).join(", ")},
    {key: "seen", label: "Last seen", num: true, sortv: x => x.seen, html: x => day(x.seen)},
  ], D.orphans, {search: true, limit: 100,
    csv: {name: "orphans.csv", header: ["path", "lines", "knew_it", "last_seen"],
      row: x => [x.p, x.loc, x.who.join("; "), day(x.seen)]}});
  const active = D.summary.last_ts - D.cfg.inactive_days * 86400;
  table($("#ppl-table"), [
    {key: "name", label: "Person", sortv: x => x.name, search: x => x.name, html: x => who(x.name) + (x.last >= active ? "" : ' <span class="tag">inactive</span>')},
    {key: "commits", label: "Commits", num: true, sortv: x => x.commits, html: x => fmt(x.commits)},
    {key: "lines", label: "Lines", num: true, sortv: x => x.lines, html: x => fmt(x.lines)},
    {key: "last", label: "Last commit", num: true, sortv: x => x.last, html: x => day(x.last)},
  ], D.people, {search: true, limit: 60});
  el.addEventListener("click", e => { const t = e.target.closest("[data-p]"); if (t) openFile(t.dataset.p); });
};

// ------------------------------------------------------------------ people
RENDER.people = () => {
  const el = $("#s-people");
  el.innerHTML = `<div class="panel"><h2>People</h2><p class="d">Who knows what. A person "knows" a file when they wrote at least a fifth of its changes or are its top author. Click a name for their files and areas.</p><div id="people-table"></div></div>`;
  table($("#people-table"), [
    {key: "name", label: "Person", sortv: x => x.name, search: x => x.name, html: x => who(x.name) + (x.act ? "" : ' <span class="tag">inactive</span>')},
    {key: "kf", label: "Files known", num: true, sortv: x => x.kf, html: x => fmt(x.kf)},
    {key: "kl", label: "Lines known", num: true, sortv: x => x.kl, html: x => fmt(x.kl)},
    {key: "area", label: "Main area", sortv: x => (x.ka[0] || [""])[0], html: x => x.ka[0] ? `<span class="path">${esc(x.ka[0][0])}</span>` : "-"},
    {key: "commits", label: "Commits", num: true, sortv: x => x.commits, html: x => fmt(x.commits)},
    {key: "first", label: "First", num: true, sortv: x => x.first, html: x => day(x.first)},
    {key: "last", label: "Last", num: true, sortv: x => x.last, html: x => day(x.last)},
  ], D.people, {search: true, sort: "kl", limit: 200});
};

// ------------------------------------------------------------------- trend
const TR = {sel: -1};
function trendChart(snaps, key, title, f, opts) {
  const W = 560, H = 210, l = 52, r = 16, t = 14, b = 30;
  const xs = snaps.map(s => s.date), ys = snaps.map(s => s[key]);
  const x0 = xs[0], x1 = xs[xs.length - 1];
  let y1 = Math.max(...ys), y0 = Math.min(0, ...ys);
  if (y1 <= y0) y1 = y0 + 1;
  if (opts.int) { y1 = y0 + Math.ceil((y1 - y0) / 3) * 3; if (y1 - y0 < 3) y1 = y0 + 3; }
  const X = v => x1 === x0 ? (l + W - r) / 2 : l + (v - x0) / (x1 - x0) * (W - l - r);
  const Y = v => H - b - (v - y0) / (y1 - y0) * (H - b - t);
  let g = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(title)} over time">`;
  for (let i = 0; i <= 3; i++) { const v = y0 + (y1 - y0) * i / 3; g += `<line x1="${l}" x2="${W - r}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)"/><text x="${l - 6}" y="${Y(v) + 4}" text-anchor="end">${esc(f(v))}</text>`; }
  const tx = Math.min(snaps.length, 4);
  for (let i = 0; i < tx; i++) { const k = tx === 1 ? 0 : Math.round(i * (snaps.length - 1) / (tx - 1)); g += `<text x="${X(xs[k])}" y="${H - 8}" text-anchor="${i === 0 ? "start" : i === tx - 1 ? "end" : "middle"}">${day(xs[k])}</text>`; }
  g += `<line x1="${l}" x2="${l}" y1="${t}" y2="${H - b}" stroke="var(--muted)"/><line x1="${l}" x2="${W - r}" y1="${H - b}" y2="${H - b}" stroke="var(--muted)"/>`;
  g += `<polyline fill="none" stroke="${opts.color}" stroke-width="2.2" stroke-linejoin="round" points="${snaps.map(s => X(s.date) + "," + Y(s[key])).join(" ")}"/>`;
  if (TR.sel >= 0) g += `<line x1="${X(xs[TR.sel])}" x2="${X(xs[TR.sel])}" y1="${t}" y2="${H - b}" stroke="var(--ink)" stroke-dasharray="3 3"/>`;
  snaps.forEach((s, i) => { g += `<circle class="pt" data-i="${i}" tabindex="0" role="button" cx="${X(s.date)}" cy="${Y(s[key])}" r="${i === TR.sel ? 6 : 4.5}" fill="${opts.color}" stroke="var(--panel)" stroke-width="1.5"><title>${day(s.date)}: ${esc(f(s[key]))} ${esc(title.toLowerCase())} (${fmt(s.commits)} commits so far). Click for the top hotspots then.</title></circle>`; });
  return g + `</svg>`;
}
function trendCard(label, e, f, note) {
  const cls = e.trend === "improving" ? "tr-better" : e.trend === "worsening" ? "tr-worse" : "tr-same";
  const word = e.trend === "improving" ? "getting better" : e.trend === "worsening" ? "getting worse" : "steady";
  const arrow = e.trend === "improving" ? "▲" : e.trend === "worsening" ? "▼" : "■";
  return `<div class="card"><div class="k">${esc(label)}</div><div class="v ${cls}">${esc(f(e.first))} → ${esc(f(e.last))}</div><div class="n"><span class="tr-badge ${cls}">${arrow} ${word}</span> ${esc(note)}</div></div>`;
}
function drawTrend() {
  const sn = D.trend.snapshots, sm = D.trend.summary;
  const el = $("#s-trend");
  const f0 = v => String(Math.round(v)), fp = v => (v * 100).toFixed(v < 0.1 ? 1 : 0) + "%";
  let h = "";
  if (!sm.enough_data) h += `<div class="panel" style="border-left:4px solid #d9a400">Not enough history for a trend yet (${sm.points} snapshot${sm.points === 1 ? "" : "s"}).</div>`;
  h += `<div class="trcards">` + trendCard("Truck factor", sm.truck_factor, f0, "higher is better") + trendCard("Orphaned code", sm.orphan_share, fp, "lower is better") + trendCard("Coupled pairs", sm.coupling_pairs, f0, "lower is better") + `</div>`;
  h += `<div class="panel"><h2>Health over time</h2><p class="d">Each point re-measures the repository as it was on that day, using only the commits made up to then. Click a point to see the hottest files at that moment.</p><div class="charts">`
    + [["truck_factor", "Truck factor", f0, "var(--accent)"], ["authors_active", "Active people", f0, "var(--cool)"], ["orphan_share", "Orphaned code", fp, "var(--hot)"], ["coupling_pairs", "Coupled pairs", f0, "var(--warm)"]]
      .map(c => `<div class="chart"><h3>${c[1]}</h3>${trendChart(sn, c[0], c[1], c[2], {color: c[3], int: c[2] === f0})}</div>`).join("") + `</div></div>`;
  h += `<div class="panel"><h2>Top hotspots then</h2><div class="chips">` + sn.map((s, i) => `<button type="button" data-i="${i}" class="${i === TR.sel ? "on" : ""}">${day(s.date)}</button>`).join("") + `</div><div id="tr-hot"></div></div>`;
  el.innerHTML = h;
  const box = $("#tr-hot");
  if (TR.sel < 0) box.innerHTML = `<p class="muted">Pick a date above or click a point in a chart.</p>`;
  else {
    const s = sn[TR.sel];
    box.innerHTML = `<p class="d">${day(s.date)} · ${fmt(s.commits)} commits · truck factor ${s.truck_factor} · ${s.authors_active} active · hotspot score averages ${s.hotspot_top_score.toFixed(2)}</p>` + (s.hotspot_top.length ? "<table>" + s.hotspot_top.map((p, i) => `<tr class="clickable" data-p="${esc(p)}"><td class="num muted" style="width:28px">${i + 1}</td><td class="path">${esc(p)}</td></tr>`).join("") + "</table>" : `<p class="muted">No hotspots yet.</p>`);
  }
}
RENDER.trend = () => {
  const el = $("#s-trend");
  if (!D.trend || !D.trend.available) {
    el.innerHTML = `<div class="panel"><h2>Trend</h2><p class="empty">Trend is not available for this report${D.trend && D.trend.reason ? ": " + esc(D.trend.reason) : ""}.</p></div>`;
    return;
  }
  TR.sel = -1;
  drawTrend();
  el.addEventListener("click", e => {
    const pt = e.target.closest("[data-i]");
    if (pt) { TR.sel = TR.sel === +pt.dataset.i && pt.tagName === "BUTTON" ? -1 : +pt.dataset.i; drawTrend(); return; }
    const row = e.target.closest("tr[data-p]"); if (row) openFile(row.dataset.p);
  });
  el.addEventListener("keydown", e => { if ((e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches("circle.pt")) { e.preventDefault(); TR.sel = +e.target.dataset.i; drawTrend(); } });
};

// ---------------------------------------------------------------- activity
RENDER.activity = () => {
  const el = $("#s-activity");
  el.innerHTML = `<div class="panel"><h2>Commits per month</h2><p class="d">Bars = commits, line = lines changed.</p><div id="monthly"></div></div>
  <div class="panel"><h2>When work happens</h2><p class="d">Commits by weekday and hour, in each author's local time.</p><div id="heat"></div></div>`;
  const months = Object.keys(D.monthly);
  if (!months.length) { $("#monthly").innerHTML = `<div class="empty">No commits.</div>`; }
  else {
    // fill gaps so time is linear
    const all = []; let [y, m] = months[0].split("-").map(Number); const [ey, em] = months[months.length - 1].split("-").map(Number);
    while (y < ey || (y === ey && m <= em)) { const k = `${y}-${String(m).padStart(2, "0")}`; all.push([k, D.monthly[k] || [0, 0]]); m++; if (m > 12) { m = 1; y++; } }
    const W = Math.max(600, $("#monthly").clientWidth), H = 220, pad = 30, bw = (W - pad * 2) / all.length;
    const maxC = Math.max(...all.map(a => a[1][0])) || 1, maxL = Math.max(...all.map(a => a[1][1])) || 1;
    let svg = `<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" role="img" aria-label="Commits per month">`;
    all.forEach(([k, v], i) => { const h = (v[0] / maxC) * (H - 50); svg += `<rect x="${pad + i * bw}" y="${H - 25 - h}" width="${Math.max(1, bw - 1)}" height="${h}" fill="var(--hot)" opacity=".8"><title>${k}: ${v[0]} commits, ${fmt(v[1])} lines</title></rect>`; });
    svg += `<polyline fill="none" stroke="var(--cool)" stroke-width="1.5" points="${all.map(([k, v], i) => `${pad + i * bw + bw / 2},${H - 25 - (v[1] / maxL) * (H - 50)}`).join(" ")}"/>`;
    const step = Math.max(1, Math.ceil(all.length / 12));
    all.forEach(([k], i) => { if (i % step === 0) svg += `<text x="${pad + i * bw}" y="${H - 8}">${k}</text>`; });
    svg += `<text x="${pad}" y="14">${fmt(maxC)} commits max</text></svg>`;
    $("#monthly").innerHTML = svg;
  }
  const days = ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"], mx = Math.max(1, ...D.activity.flat());
  let h = `<table class="heat"><tr><td></td>` + Array.from({length: 24}, (_, i) => `<td class="muted" style="font-size:10px;text-align:center">${i % 3 === 0 ? i : ""}</td>`).join("") + "</tr>";
  D.activity.forEach((row, d) => { h += `<tr><td class="muted" style="font-size:12px;padding-right:8px">${days[d]}</td>` + row.map((v, hr) => `<td><div class="c" title="${days[d]} ${hr}:00 — ${v} commits" style="background:${v ? `color-mix(in srgb, var(--hot) ${Math.round(15 + 85 * v / mx)}%, transparent)` : "var(--soft)"}"></div></td>`).join("") + "</tr>"; });
  $("#heat").innerHTML = h + "</table>";
};

// ------------------------------------------------------------------ method
RENDER.method = () => {
  $("#s-method").innerHTML = `<div class="panel"><h2>How the numbers are made</h2>
  <p>Everything comes from <code>git log</code> of this repository. Merge commits and bot commits are skipped; lockfiles, generated, vendored and binary files are ignored; renames are followed to today's file name.</p>
  <ul>
  <li><b>Hotspot score</b> = (commits touching the file, each weighted by recency with a ${D.cfg.half_life_days}-day half-life) × log(lines of code). Each factor is scaled against the repository's maximum, so scores run from 0 to 1.</li>
  <li><b>Coupling</b> counts commits with at most ${D.cfg.max_changeset} files (bigger ones are usually sweeps or reformatting). Files need ${D.cfg.min_revisions}+ commits and pairs ${D.cfg.min_shared}+ shared commits before they are shown. Pairs are ranked by the 95% Wilson lower bound, so 40 of 44 beats 3 of 3.</li>
  <li><b>Knows a file</b>: wrote at least 20% of its changed lines, or is its top author.</li>
  <li><b>Truck factor</b>: remove the person who knows most files, again and again, until more than half the files have nobody left. The number of removals is the truck factor (after Avelino et al., 2016).</li>
  <li><b>Active</b>: committed within ${D.cfg.inactive_days} days of the newest commit in the analysed history.</li>
  </ul>
  <p class="muted">Git history shows who changed code, not who understands it. Use these numbers to start conversations, not to judge people.</p></div>`;
};

const start = location.hash.slice(1);
go(Object.prototype.hasOwnProperty.call(RENDER, start) ? start : "overview");
</script>
</body>
</html>
"""
