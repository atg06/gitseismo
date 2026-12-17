"""Function-level history (OZ-017): which functions change often and which change together.

We let git find the enclosing function of every hunk: ``git log -p -U0`` prints the
nearest preceding "function line" after ``@@`` using the diff driver of the file
type (built-in drivers for most languages, our own regexes for JS/TS/Kotlin).
Because that context is the function ABOVE a change, definitions that are added or
removed in the hunk itself are read from the changed lines too.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
import time
from itertools import combinations
from typing import Dict, List, Optional, Set, Tuple

from .config import BotFilter, Config
from .gitlog import GitError

FS = "\x1f"
RS = "\x1e"

# extension -> (language, diff driver)
_EXT: Dict[str, Tuple[str, str]] = {}
for _exts, _lang, _drv in [
    (("py", "pyw"), "python", "python"),
    (("java",), "java", "java"),
    (("go",), "go", "golang"),
    (("rs",), "rust", "rust"),
    (("c", "h", "cpp", "hpp", "cc", "cxx", "hh", "hxx"), "cpp", "cpp"),
    (("cs",), "csharp", "csharp"),
    (("php",), "php", "php"),
    (("rb",), "ruby", "ruby"),
    (("kt", "kts"), "kotlin", "gskt"),
    (("m", "mm"), "objc", "objc"),
    (("ex", "exs"), "elixir", "elixir"),
    (("js", "jsx", "mjs", "cjs"), "javascript", "gsjs"),
    (("ts", "tsx", "mts", "cts"), "typescript", "gsjs"),
]:
    for _e in _exts:
        _EXT[_e] = (_lang, _drv)

_S = "[[:space:]]"
_ID = "[A-Za-z_$][A-Za-z0-9_$]*"
# git has no built-in JS/TS driver; ERE, whole line wrapped in group 1.
JS_XFUNCNAME = (
    "^(" + _S + "*("
    "((export" + _S + "+)?(default" + _S + "+)?(async" + _S + "+)?function[*]?" + _S + "*" + _ID + ")"
    "|((export" + _S + "+)?(default" + _S + "+)?(abstract" + _S + "+)?(class|interface|enum)" + _S + "+" + _ID + ")"
    "|((export" + _S + "+)?(const|let|var)" + _S + "+" + _ID + _S + "*(:[^=]+)?=" + _S + "*(async" + _S + "*)?"
    "(\\([^)]*\\)|" + _ID + ")" + _S + "*(:[^=]+)?=>)"
    "|(((public|private|protected|static|async|get|set|readonly|override|abstract)" + _S + "+)+[*]?" + _ID + _S + "*[(<][^;]*)"
    "))"
)
KT_XFUNCNAME = (
    "^(" + _S + "*(((public|private|protected|internal|open|abstract|override|suspend|inline|data|sealed|enum|"
    "companion|operator|tailrec)" + _S + "+)*(fun|class|interface|object)" + _S + "+[^;{=]*))"
)

_CONTROL = {"if", "for", "while", "switch", "catch", "return", "else", "sizeof", "do", "case", "new",
            "throw", "delete", "using", "typedef", "synchronized", "foreach", "elif", "when", "defined",
            "function", "lock", "fixed", "typeof", "await", "yield"}

_IDENT = r"[A-Za-z_$][\w$]*"
_RE_PY = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+(" + _IDENT + ")")
_RE_GO = re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?(" + _IDENT + r")|^\s*type\s+(" + _IDENT + r")\s+(?:struct|interface)")
_RE_RS = re.compile(
    r"\bfn\s+(" + _IDENT + r")|\b(?:struct|enum|trait|mod|union)\s+(" + _IDENT + r")"
    r"|^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+(?:[\w:<>,\s&']+?\s+for\s+)?(" + _IDENT + r")")
_RE_JS = re.compile(
    r"\bfunction\s*\*?\s*(" + _IDENT + r")|\b(?:class|interface|enum)\s+(" + _IDENT + r")"
    r"|\b(?:const|let|var)\s+(" + _IDENT + r")\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|" + _IDENT + r")\s*(?::[^=]+)?=>"
    r"|^\s*(?:(?:public|private|protected|static|async|get|set|readonly|override|abstract)\s+)+\*?(" + _IDENT + r")\s*[(<]")
_RE_KT = re.compile(r"\bfun\s+(?:<[^>]*>\s*)?(?:[\w.<>?]+\.)?(" + _IDENT + r")|\b(?:class|interface|object)\s+(" + _IDENT + ")")
_RE_RUBY = re.compile(r"^\s*def\s+(?:self\.)?([\w?!=]+)|^\s*(?:class|module)\s+(\w+)")
_RE_PHP = re.compile(r"\bfunction\s+&?\s*(" + _IDENT + r")|\b(?:class|interface|trait)\s+(" + _IDENT + ")")
_RE_EX = re.compile(r"^\s*(?:defp?|defmacrop?|defmodule)\s+([\w.?!]+)")
_RE_OBJC = re.compile(r"^\s*[-+]\s*\([^)]*\)\s*(\w+)|^\s*@(?:implementation|interface)\s+(\w+)")
_RE_CLASS = re.compile(r"\b(?:class|struct|interface|enum|record|namespace)\s+(" + _IDENT + ")")
# C-family: "<type> name(" / "name(" ; the last identifier before the first "(".
_RE_CALL = re.compile(r"(~?[A-Za-z_][\w]*(?:(?:::|\.)~?[A-Za-z_][\w]*)*)\s*\(")
_RE_CDEF = re.compile(r"^\s*(?:[\w:<>,\*&~\[\]\.]+\s+)*[\*&]*(~?[A-Za-z_][\w]*(?:::~?[A-Za-z_][\w]*)*)\s*\([^;]*$")


def language_of(path: str) -> Optional[Tuple[str, str]]:
    ext = path.rsplit(".", 1)[-1].lower() if "." in os.path.basename(path) else ""
    return _EXT.get(ext)


def _first(m) -> Optional[str]:
    if not m:
        return None
    for g in m.groups():
        if g:
            return g
    return None


def extract_name(lang: str, line: str) -> Optional[str]:
    """Function/class name from a definition-looking line (hunk context or added line)."""
    s = line.strip()
    if not s:
        return None
    rx = {"python": _RE_PY, "go": _RE_GO, "rust": _RE_RS, "javascript": _RE_JS, "typescript": _RE_JS,
          "kotlin": _RE_KT, "ruby": _RE_RUBY, "php": _RE_PHP, "elixir": _RE_EX, "objc": _RE_OBJC}.get(lang)
    if rx is not None:
        name = _first(rx.search(line))
        if name is None and lang in ("php", "kotlin"):
            return None
        return name if name and name not in _CONTROL else None
    # java, c/c++, c#
    if s.startswith(("//", "/*", "*", "#", "@")) or s.endswith(";"):
        return None
    m = _RE_CLASS.search(s)
    if m and "(" not in s[: m.start()]:
        return m.group(1)
    m = _RE_CDEF.match(line)
    if m:
        name = m.group(1)
        base = name.split("::")[-1].lstrip("~")
        first_word = s.split(None, 1)[0]
        if base not in _CONTROL and first_word not in _CONTROL:
            return name
    return None


def _is_def_line(lang: str, line: str) -> Optional[str]:
    return extract_name(lang, line)


def _attributes_text(langs: Set[str]) -> str:
    return "\n".join(f"*.{e} diff={d}" for e, (_l, d) in sorted(_EXT.items())) + "\n"


def _spawn_log(args: List[str], cwd: str, timeout: float) -> Tuple[str, bool]:
    """Run git, collect stdout; kill it after ``timeout`` seconds. Returns (text, truncated)."""
    try:
        proc = subprocess.Popen(["git", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:  # pragma: no cover
        raise GitError("git was not found on PATH. Install git and try again.") from exc
    chunks: List[bytes] = []
    err_chunks: List[bytes] = []

    def pump(stream, sink):
        for block in iter(lambda: stream.read(65536), b""):
            sink.append(block)

    t = threading.Thread(target=pump, args=(proc.stdout, chunks), daemon=True)
    t.start()
    # stderr is drained too: an undrained pipe would block git once its buffer (4-64 KB) is full
    te = threading.Thread(target=pump, args=(proc.stderr, err_chunks), daemon=True)
    te.start()
    deadline = time.monotonic() + max(0.0, timeout)
    truncated = False
    while t.is_alive():
        if time.monotonic() >= deadline:
            truncated = True
            proc.kill()
            break
        t.join(0.05)
    t.join(2)
    proc.wait()
    te.join(2)
    err = b"".join(err_chunks)
    for stream in (proc.stdout, proc.stderr):
        try:
            stream.close()
        except Exception:  # pragma: no cover
            pass
    if not truncated and proc.returncode != 0:
        raise GitError(err.decode("utf-8", "replace").strip() or "git log failed")
    return b"".join(chunks).decode("utf-8", errors="replace"), truncated


_HUNK = re.compile(r"^@@+ [^@]*@@+ ?(.*)$")
_SKIP_LEAD = re.compile(r"^\s*(#|//|@|/\*|\*|$)")


def _parse(text: str, lang: str, bots: BotFilter, releases: List["re.Pattern"]):
    funcs: Dict[str, dict] = {}
    pair_counts: Dict[Tuple[str, str], int] = {}
    commits = 0

    def flush(commit, hunks):
        nonlocal commits
        if commit is None:
            return
        _sha, ts, author, names_per_hunk = commit["sha"], commit["ts"], commit["author"], hunks
        touched: Set[str] = set()
        for names, churn in names_per_hunk:
            if not names:
                continue
            share = max(1, -(-churn // len(names)))
            for n in names:
                touched.add(n)
                f = funcs.setdefault(n, {"revs": set(), "churn": 0, "last_ts": 0, "authors": set()})
                f["churn"] += share
        for n in touched:
            f = funcs[n]
            f["revs"].add(commit["sha"])
            f["last_ts"] = max(f["last_ts"], ts)
            f["authors"].add(author)
        if touched:
            commits += 1
        ordered = sorted(touched)[:30]
        for a, b in combinations(ordered, 2):
            pair_counts[(a, b)] = pair_counts.get((a, b), 0) + 1

    commit = None
    hunks: List[Tuple[List[str], int]] = []
    skip = False
    cur: Optional[dict] = None  # current hunk: ctx, added, removed
    in_hunk = False

    def close_hunk():
        nonlocal cur
        if cur is None or skip:
            cur = None
            return
        names: List[str] = []
        defs_added = []
        leading_ok = True
        seen_def = False
        for ln in cur["added"]:
            nm = _is_def_line(lang, ln)
            if nm:
                seen_def = True
                defs_added.append(nm)
            elif not seen_def and not _SKIP_LEAD.match(ln):
                leading_ok = False
        defs_removed = [n for n in (_is_def_line(lang, ln) for ln in cur["removed"]) if n]
        ctx = extract_name(lang, cur["ctx"]) if cur["ctx"] else None
        if ctx and not (defs_added and leading_ok and not cur["removed"]):
            names.append(ctx)
        for n in defs_added + defs_removed:
            if n not in names:
                names.append(n)
        hunks.append((names, len(cur["added"]) + len(cur["removed"])))
        cur = None

    for line in text.split("\n"):
        if line.startswith(RS):
            close_hunk()
            flush(commit if not skip else None, hunks)
            hunks = []
            in_hunk = False
            parts = line[1:].split(FS)
            if len(parts) < 5:
                commit, skip = None, True
                continue
            sha, name, email, ts, subject = parts[0], parts[1], parts[2], parts[3], FS.join(parts[4:])
            try:
                tsi = int(ts)
            except ValueError:
                tsi = 0
            skip = bots.is_bot(name, email.lower()) or any(r.search(subject) for r in releases)
            commit = {"sha": sha, "ts": tsi, "author": email.lower() or name}
            continue
        if line.startswith("diff --git"):
            close_hunk()
            in_hunk = False
            continue
        if line.startswith("@@"):
            close_hunk()
            m = _HUNK.match(line)
            cur = {"ctx": m.group(1) if m else "", "added": [], "removed": []}
            in_hunk = True
            continue
        if not in_hunk or cur is None:
            continue
        if line.startswith("+"):
            cur["added"].append(line[1:])
        elif line.startswith("-"):
            cur["removed"].append(line[1:])
    close_hunk()
    flush(commit if not skip else None, hunks)
    return funcs, pair_counts, commits


def function_history(root: str, path: str, cfg: Config, max_commits: int = 2000, timeout: float = 20,
                     min_pair: int = 2, top: int = 200) -> dict:
    """OZ-017: per-function revisions/churn and functions that change together in one file."""
    path = path.replace("\\", "/")
    info = language_of(path)
    result = {"path": path, "functions": [], "pairs": [], "language": "", "supported": False,
              "truncated": False, "commits": 0}
    if info is None:
        return result
    lang, _drv = info
    result["language"], result["supported"] = lang, True
    fd, attr = tempfile.mkstemp(prefix="gitseismo-attr-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(_attributes_text({lang}))
        args = [
            "-c", "core.attributesFile=" + attr.replace("\\", "/"),  # git accepts C:/... on Windows
            "-c", f"diff.gsjs.xfuncname={JS_XFUNCNAME}",
            "-c", f"diff.gskt.xfuncname={KT_XFUNCNAME}",
            "log", "--follow", "-p", "-U0", "--no-color", "--no-ext-diff", "-M", f"-n{int(max_commits)}",
            f"--format={RS}%H{FS}%aN{FS}%aE{FS}%at{FS}%s", "--", path,
        ]
        text, truncated = _spawn_log(args, root, timeout)
    finally:
        try:
            os.unlink(attr)
        except OSError:
            pass
    releases = []
    for rx in cfg.release_patterns:
        try:
            releases.append(re.compile(rx, re.I))
        except re.error:
            continue
    funcs, pairs, commits = _parse(text, lang, BotFilter(cfg.bots), releases)
    result["truncated"] = truncated
    result["commits"] = commits
    result["functions"] = sorted(
        ({"name": n, "revisions": len(f["revs"]), "churn": f["churn"], "last_ts": f["last_ts"],
          "authors": len(f["authors"])} for n, f in funcs.items()),
        key=lambda d: (-d["revisions"], -d["churn"], d["name"]))[:top]
    result["pairs"] = [
        {"a": a, "b": b, "shared": n}
        for (a, b), n in sorted(pairs.items(), key=lambda kv: (-kv[1], kv[0])) if n >= min_pair][:100]
    return result
