# Changelog

## 1.0.0 - 2026-12-17

First public release.

- Summary, `hotspots`, `coupling`, `owners` and `risk` commands with text and JSON output (`--json`).
- Self-contained interactive HTML report: treemap, coupling graph, knowledge map, activity, light and dark mode. It makes no external requests.
- `check` for missing companion files, with `--staged`, `--base`, `--fail`, `--fail-open`, `--min-confidence` and text, JSON, Markdown and GitHub output. Exit codes: 0 clean, 1 strong miss with `--fail`, 2 error. Explicit paths are resolved against `-C`; paths outside the repository and unknown `--base` refs are errors. Staged renames check the old path too.
- Claude Code hooks via `gitseismo install claude` (`--local` also adds the file to `.git/info/exclude`): a `PostToolUse` hint after each edit, and a one-time `Stop` reminder that looks only at files the session edited. In repositories above 4,000 commits with no cache, the analysis runs in the background.
- `context --write` for AGENTS.md, CLAUDE.md and other agent instruction files. A damaged marker block is reported and the file is left untouched.
- Git pre-commit hook that blocks only on very strong misses (exit code 1). Configuration or git errors print a note and let the commit through. Worktrees and `core.hooksPath` are handled; `--force` saves an existing hook first.
- pre-commit framework hooks (`--fail-open`, pre-commit 3.2.0 or newer) and a GitHub Action that installs gitseismo into its own virtual environment instead of using `setup-python`.
- `cache build` and `cache clear`. Atomic analysis cache in `.git/gitseismo/`, keyed on HEAD, configuration, version and `.mailmap` (plus the day when `--since` is used).
- Rename following, bot filtering, author identity merging (shared mailboxes and generic addresses are not merged), release-chore filtering for version-bump commits only, and Wilson lower-bound confidence.
- Warnings for shallow clones and for a `--since` that matches no commit, in the summary and the report.
- Default build and output folders are ignored only at the repository root; `node_modules/`, `__pycache__/` and `.venv/` are ignored at any depth.
- Change risk score: `review` scores uncommitted changes, `--staged` or `--base REF` from 0 to 100. Six components are shown with their reasons, suggested reviewers are active people other than the author, and `--fail-above N` exits 1 above N. Output as text, JSON, Markdown, GitHub annotations or SARIF.
- `who` shows who knows a file or folder, active people first. `functions` shows the functions of one file that change most and the pairs that change together, using git's diff patterns and our own for JavaScript, TypeScript and Kotlin.
- `trend` re-measures truck factor, orphaned code, coupling pairs, hotspot heat and active people at evenly spaced moments, and summarises whether each is improving or worsening (`--points`, `--json`).
- Indentation-based complexity. `hotspot_size: "complexity"` in `.gitseismo.json` uses it as the size factor of the hotspot score instead of lines.
- MCP server: `gitseismo mcp` offers the tools `companions`, `check_changes`, `hotspots`, `who_knows`, `review` and `summary` over stdio. `install mcp` and `uninstall mcp` manage `.mcp.json`, and `install all` includes it. Protocol revisions 2024-11-05 to 2025-11-25 are supported.
- Incremental commit cache: when HEAD moves forward, only the new commits are read. A rewritten history is read again in full.
- SARIF 2.1.0 output for `check` and `review`, and CSV output for `check` and `hotspots`.
- Silencing known pairs: `expected_pairs` labels intended couplings, `ignore_pairs` removes warnings, and a `Gitseismo-Skip:` commit trailer silences a path for the commits in a `--base` range. Silenced warnings are still reported as suppressed.
- HTML report: Trend tab, a page per person, function detail in the file drawer, a review panel for uncommitted changes, and CSV export of the tables.
