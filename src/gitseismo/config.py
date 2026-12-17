"""Configuration: sensible defaults, overridable by ``.gitseismo.json``."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Dict, List

CONFIG_FILE = ".gitseismo.json"

DEFAULT_IGNORE = [
    # lockfiles and generated manifests
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock",
    "bun.lockb", "Cargo.lock", "poetry.lock", "uv.lock", "Pipfile.lock", "pdm.lock",
    "composer.lock", "Gemfile.lock", "go.sum", "mix.lock", "pubspec.lock", "Podfile.lock",
    "packages.lock.json", "flake.lock", "deno.lock", "gradle.lockfile",
    # dependency folders (any depth) and build output at the repository root
    "node_modules/", "__pycache__/", ".venv/", "bower_components/",
    "/vendor/", "/third_party/", "/dist/", "/build/", "/out/", "/.next/", "/target/", "/coverage/",
    # generated / minified / snapshots
    "*.min.js", "*.min.css", "*.map", "*.snap", "*.pb.go", "*_pb2.py", "*.generated.*",
    "*.designer.cs",
    # binary-ish assets
    "*.png", "*.jpg", "*.jpeg", "*.gif", "*.ico", "*.webp", "*.svg", "*.pdf", "*.zip",
    "*.gz", "*.woff", "*.woff2", "*.ttf", "*.eot", "*.mp4", "*.mp3", "*.wav",
]

DEFAULT_BOTS = [
    "dependabot*", "renovate*", "github-actions*", "*[bot]", "*-bot", "pre-commit-ci*",
    "snyk-bot", "greenkeeper*", "allcontributors*", "semantic-release-bot",
]


VERSION = r"v?\d+\.\d+(\.\d+)?\S*"
DEFAULT_RELEASE_PATTERNS = [
    # "release: v3.5.1", "chore(release): publish v3.22.0", "chore: release v7.0.0-alpha.8",
    # "chore(misc): publish 10.1.3", "Released v1.2", "Release 4.0", "build: bump version to 2.1.0"
    r"^\s*(\w+(\([^)]*\))?!?:\s*)?(release[sd]?|publish(ed)?|bump(ed)?( the)?( version)?( to)?|version)\b\W*"
    + VERSION + r"\b",
    r"^\s*\w*\(release\)!?:\s*" + VERSION + r"\b",  # "chore(release): 1.2.0"
    r"^\s*" + VERSION + r"\s*$",  # "1.2.3", "v2.0.0-rc.1"
    r"^\s*(\w+(\([^)]*\))?!?:\s*)?(bump(ed)? (the )?version|version bump|prepare (for )?release)\s*\.?\s*$",
]


@dataclass
class Config:
    ignore: List[str] = field(default_factory=lambda: list(DEFAULT_IGNORE))
    extra_ignore: List[str] = field(default_factory=list)
    bots: List[str] = field(default_factory=lambda: list(DEFAULT_BOTS))
    # history window
    since: str = ""
    max_commits: int = 20000
    # coupling
    max_changeset: int = 30  # commits touching more files are refactors/format sweeps
    # commits whose subject matches one of these (case-insensitive regex) are release
    # chores; they still count as changes but not as evidence of coupling
    release_patterns: List[str] = field(default_factory=lambda: list(DEFAULT_RELEASE_PATTERNS))
    min_revisions: int = 5  # a file must have changed this often before we trust rules about it
    min_shared: int = 3  # pair must have changed together at least this often
    # Confidence thresholds apply to the 95% Wilson lower bound of shared/revisions,
    # so 3-out-of-3 does not count as "always" while 40-out-of-44 does.
    min_confidence: float = 0.5  # lowest companion confidence we report
    fail_confidence: float = 0.7  # `check --fail` exits 1 only at or above this
    # hotspots / ownership
    half_life_days: float = 365.0  # recency weighting for churn
    inactive_days: int = 180  # author counts as "gone" after this many days without commits
    top: int = 15
    # OZ-019: what "size" means in the hotspot score: "loc" (lines) or "complexity" (indentation)
    hotspot_size: str = "loc"
    # OZ-025: pairs of path globs. expected_pairs are labelled "expected" in coupling reports;
    # ignore_pairs never produce a missing-companion warning (both directions).
    expected_pairs: List[List[str]] = field(default_factory=list)
    ignore_pairs: List[List[str]] = field(default_factory=list)

    @property
    def all_ignores(self) -> List[str]:
        return list(self.ignore) + list(self.extra_ignore)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ConfigError(ValueError):
    pass


PAIR_KEYS = ("expected_pairs", "ignore_pairs")
HOTSPOT_SIZES = ("loc", "complexity")  # OZ-019

_RANGES = {
    "max_commits": (lambda v: v >= 0, "must be 0 (no limit) or more"),
    "max_changeset": (lambda v: v >= 2, "must be at least 2"),
    "min_revisions": (lambda v: v >= 1, "must be at least 1"),
    "min_shared": (lambda v: v >= 1, "must be at least 1"),
    "min_confidence": (lambda v: 0.0 <= v <= 1.0, "must be between 0 and 1"),
    "fail_confidence": (lambda v: 0.0 <= v <= 1.0, "must be between 0 and 1"),
    "half_life_days": (lambda v: v > 0, "must be greater than 0"),
    "inactive_days": (lambda v: v >= 1, "must be at least 1"),
    "top": (lambda v: v >= 1, "must be at least 1"),
}


def load_config(root: str) -> Config:
    cfg = Config()
    path = os.path.join(root, CONFIG_FILE)
    if not os.path.isfile(path):
        return cfg
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:  # tolerate a BOM (Windows editors)
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"{CONFIG_FILE}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG_FILE} must contain a JSON object")
    known = {f.name: f for f in fields(Config)}
    for key, value in data.items():
        if key.startswith("$") or key.startswith("_"):
            continue  # allow "$schema" / comments
        if key not in known:
            raise ConfigError(f"{CONFIG_FILE}: unknown option '{key}'")
        default = getattr(cfg, key)
        if isinstance(value, bool) or not isinstance(value, type(default)):
            if isinstance(default, float) and isinstance(value, int) and not isinstance(value, bool):
                value = float(value)
            elif isinstance(default, list) and isinstance(value, list):
                pass
            else:
                raise ConfigError(
                    f"{CONFIG_FILE}: '{key}' should be {type(default).__name__}, got {type(value).__name__}"
                )
        if key == "hotspot_size" and value not in HOTSPOT_SIZES:
            raise ConfigError(f"{CONFIG_FILE}: 'hotspot_size' must be \"loc\" or \"complexity\", got {value!r}")
        if key in PAIR_KEYS:  # OZ-025: list of [glob, glob]
            for item in value:
                if (not isinstance(item, list) or len(item) != 2
                        or not all(isinstance(x, str) and x.strip() for x in item)):
                    raise ConfigError(
                        f"{CONFIG_FILE}: '{key}' must be a list of [path, path] pairs, got {item!r}")
            value = [[x.strip().replace("\\", "/") for x in item] for item in value]
        elif isinstance(default, list) and not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{CONFIG_FILE}: '{key}' must be a list of strings")
        bad = _RANGES.get(key)
        if bad and not bad[0](value):
            raise ConfigError(f"{CONFIG_FILE}: '{key}' {bad[1]}")
        if key == "release_patterns":
            for rx in value:
                try:
                    re.compile(rx)
                except re.error as exc:
                    raise ConfigError(f"{CONFIG_FILE}: bad regex in release_patterns: {rx!r} ({exc})")
        setattr(cfg, key, value)
    return cfg


def glob_to_regex(pat: str) -> str:
    """Translate a gitignore-style glob. Only ``*``, ``**`` and ``?`` are special,
    so names such as ``pages/[id].tsx`` or ``app[bot]`` are matched literally."""
    out = []
    i = 0
    while i < len(pat):
        ch = pat[i]
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("/**", i) and i + 3 == len(pat):
            out.append("/.*")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


def _compile(patterns: List[str]):
    """Compile .gitignore-style patterns.

    * ``name`` (no slash) matches at any depth; ``a/b`` or ``/name`` is relative to the root.
    * A trailing ``/`` means "this directory": everything below it is matched.
    * A pattern that names a directory also matches everything below that directory.
    """
    regs = []
    for raw in patterns:
        pat = raw.strip().replace("\\", "/")
        if not pat or pat.startswith("#"):
            continue
        dir_only = pat.endswith("/")
        pat = pat.rstrip("/")
        if not pat:
            continue
        anchored = "/" in pat
        pat = pat.lstrip("/")
        rx = glob_to_regex(pat)
        rx += "/.*" if dir_only else "(?:/.*)?"
        regs.append(re.compile(r"\A" + ("" if anchored else r"(?:.*/)?") + rx + r"\Z", re.S))
    return regs


class PathFilter:
    def __init__(self, patterns: List[str]):
        self._regs = _compile(patterns)
        self._cache: Dict[str, bool] = {}

    def ignored(self, path: str) -> bool:
        hit = self._cache.get(path)
        if hit is None:
            p = path.replace("\\", "/")
            hit = any(r.match(p) for r in self._regs)
            self._cache[path] = hit
        return hit


class BotFilter:
    """Case-insensitive match on author name or email; only ``*`` is a wildcard."""

    def __init__(self, patterns: List[str]):
        self._regs = [
            re.compile(r"\A" + ".*".join(re.escape(part) for part in p.lower().split("*")) + r"\Z", re.S)
            for p in patterns if p.strip()
        ]
        self._cache: Dict[str, bool] = {}

    def is_bot(self, name: str, email: str) -> bool:
        key = name + "\0" + email
        hit = self._cache.get(key)
        if hit is None:
            n, e = name.lower(), email.lower()
            hit = any(r.match(n) or r.match(e) for r in self._regs)
            self._cache[key] = hit
        return hit
