<h1 align="center">gitseismo</h1>

<p align="center">
  <b>Find the fault lines in your codebase.</b><br>
  Hotspots, hidden coupling and knowledge risk from git history,<br>
  plus a risk score for every change and a guardrail that tells you and your AI agent which files you forgot to change.
</p>

<p align="center">
  <a href="https://github.com/atg06/gitseismo/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/atg06/gitseismo/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python 3.9+" src="https://img.shields.io/badge/python-3.9%2B-blue">
  <img alt="Zero dependencies" src="https://img.shields.io/badge/dependencies-0-brightgreen">
  <img alt="Windows | macOS | Linux" src="https://img.shields.io/badge/os-windows%20%7C%20macos%20%7C%20linux-lightgrey">
  <a href="LICENSE"><img alt="Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-green"></a>
</p>

<p align="center"><img src="docs/images/terminal.png" alt="gitseismo summary in a terminal" width="860"></p>

---

Every repository has rules nobody wrote down:

* *"If you change `schema.sql`, update `models.py` too."*
* *"`en.json`, `tr.json` and `de.json` always change together."*
* *"Only Jonas understood the billing code, and Jonas left."*

Those rules live in your git history. **gitseismo** reads that history and turns it into:

| | What you get |
|---|---|
| 🔥 **Hotspots** | Big files that keep changing. This is where bugs and refactoring payoff concentrate. Inside a file, `functions` shows which functions change most, and which change together. |
| 🔗 **Hidden coupling** | Files that change in the same commits even though nothing in the code links them. |
| 🧠 **Knowledge map** | Truck factor per area, `who` knows what, and code that nobody active knows any more. |
| 🛡️ **Forgotten-file guard** | `gitseismo check` warns when you change a file but not its usual companions. Works as a pre-commit hook, in CI and **inside Claude Code** while the agent edits. |
| ⚖️ **Change risk score** | `gitseismo review` scores a branch or pull request from 0 to 100, explains every part of the score, and suggests who should review it. `--fail-above` makes it a CI gate. |
| 🤖 **MCP server** | `gitseismo mcp` lets Claude Code, Cursor, Codex and VS Code call the same checks as tools. `gitseismo install mcp` sets it up. |
| 🕰️ **Time machine** | `gitseismo trend` re-measures the repository at evenly spaced moments: is it getting healthier or worse? |
| 📤 **Machine-readable output** | JSON for scripts, CSV for spreadsheets, SARIF for GitHub code scanning, Markdown for pull request comments. |
| ⚡ **Incremental cache** | The commit history is stored in `.git/gitseismo/`; after new commits only the new ones are read. |
| 📊 **Interactive report** | One self-contained HTML file: treemap, coupling graph, trend, people and function detail. Share it, attach it to a ticket, open it offline. |

It is a single Python package with **zero dependencies**. It runs locally and makes no network requests. It reads the git history, the line counts of the working-tree files, `.mailmap` and `.gitseismo.json`, and keeps its cache in `.git/gitseismo/`.

## Quick start

```bash
pipx install git+https://github.com/atg06/gitseismo      # or: pip install git+https://github.com/atg06/gitseismo
cd your-repo
gitseismo                    # summary in the terminal
gitseismo review             # risk score of your uncommitted changes
gitseismo report --open      # interactive HTML report
```

`git seismo` works too, because the package also installs a `git-seismo` command.

<p align="center"><img src="docs/images/report-overview.png" alt="HTML report overview" width="900"></p>

## Stop forgetting the other file

Humans forget companion files. AI coding agents forget them more, because they only see the files they opened. gitseismo learns the companions from history and checks every change against them:

```text
$ gitseismo check web/locales/en.json
! 2 files usually change with this edit but are not in it:
  ● web/locales/tr.json
      100% of the 73 commits that touched web/locales/en.json also touched it (73 times)
  ● web/locales/de.json
      82% of the 73 commits that touched web/locales/en.json also touched it (60 times)
  Update them, or pass them on if this change truly does not need them.
```

<p align="center"><img src="docs/images/check.png" alt="gitseismo check output in a terminal" width="720"></p>

With no arguments, `check` looks at all your uncommitted changes. It can run in four places:

### 1. Claude Code (and other agents)

```bash
gitseismo install claude          # team-wide: .claude/settings.json
gitseismo install claude --local  # just you: .claude/settings.local.json
```

This adds two [hooks](https://code.claude.com/docs/en/hooks):

* **After every edit** (`PostToolUse`, for `Edit`, `MultiEdit`, `Write` and `NotebookEdit`), Claude gets a short note such as: *"`src/models/order.py` usually changes together with `migrations/versions.sql` (changed in 41 of the 52 commits that touched it)."* It shows each note once per session.
* **Before it stops** (`Stop`), only the files that this session edited are checked, so changes you made by hand never hold Claude back. If a very strong companion of those files (95% lower bound ≥ 0.7) is still missing, Claude is asked once to update it or explain why not. The hook never loops and never blocks twice for the same state.

In a repository with more than 4,000 commits and no cache yet, the analysis runs in the background (`gitseismo cache build` does the same on demand). Edits do not wait for it; the first notes arrive once it is ready.

The hooks fail open: if git is missing or anything goes wrong, the agent carries on undisturbed. Existing hooks and settings in the file are kept. `gitseismo uninstall claude` removes only what gitseismo added, and deletes the file and an empty `.claude/` folder when nothing else is left. With `--local`, the install also adds `.claude/settings.local.json` to `.git/info/exclude`; uninstall leaves that line in place.

For **Codex, Cursor, Copilot, Gemini CLI, Aider** and any agent that reads an instructions file, write the patterns into it:

```bash
gitseismo context --write AGENTS.md    # or CLAUDE.md, .github/copilot-instructions.md …
```

This inserts a block between `<!-- gitseismo:start -->` and `<!-- gitseismo:end -->` that lists the repository's strongest "change A, check B" rules (95% lower bound of at least 0.6) and its hotspots. Running it again updates the block in place and leaves the rest of the file alone. If the markers are damaged, the command stops with an error and does not touch the file.

Agents that support MCP can also ask gitseismo questions directly, see [MCP server](#mcp-server).

### 2. Git pre-commit hook

```bash
gitseismo install git
```

The hook runs `gitseismo check --staged --fail --fail-open`. It blocks a commit only when a very strong pattern is missing (95% lower bound ≥ 0.7, exit code 1). Weaker ones are printed as warnings and do not block. If the check itself fails (a configuration or git error), the commit goes through with a note. If gitseismo cannot be found at all, the hook does nothing. To skip it once, use `git commit --no-verify`.

* **Worktrees:** the hook is written to the hooks folder of the main repository, which all worktrees share.
* **`core.hooksPath`:** it is honoured, and `~` is expanded. The installer warns when that folder is outside the repository, because the hook then runs in every repository that uses it.
* **Existing hooks:** a `pre-commit` file that gitseismo did not write is not overwritten; the installer stops and shows the line to add yourself. `gitseismo install git --force` first saves the old file as `pre-commit.gitseismo-backup` (with a number if that name is taken). `gitseismo uninstall git` removes only a hook that gitseismo wrote.

With the [pre-commit](https://pre-commit.com) framework (version 3.2.0 or newer):

```yaml
repos:
  - repo: https://github.com/atg06/gitseismo
    rev: v1.0.0
    hooks:
      - id: gitseismo          # blocks on very strong patterns
      # - id: gitseismo-warn   # never blocks
```

Both hooks pass `--fail-open`, so a configuration or git error never blocks a commit.

### 3. GitHub Actions

```yaml
on: pull_request
jobs:
  gitseismo:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }          # full history is the whole point
      - uses: atg06/gitseismo@v1
        with:
          fail: false                     # set true to fail the check on strong misses
```

The action installs gitseismo into its own virtual environment, so the Python of your job is left alone. It compares against the `base` input, else the pull request base, else the commit before a push; if there is none, it prints a notice and skips the check. Set `path` if the repository is checked out into a subfolder. You get inline warnings on the changed files and a table in the job summary.

### 4. Anywhere else

`gitseismo check --base origin/main --format markdown` prints a Markdown table for any CI. `--format json` gives you a machine-readable result, `--format sarif` a SARIF 2.1.0 log for GitHub code scanning, and `--format csv` a spreadsheet-friendly list.

## Review a change

`review` answers "how risky is this change, and who should look at it?" for your uncommitted work, a staged commit, or a whole branch:

```bash
gitseismo review                              # uncommitted changes
gitseismo review --staged                     # what you are about to commit
gitseismo review --base origin/main           # a whole branch or pull request
```

Here is a real run on the fictional demo repository, with a change to `src/api/orders.py` and one locale file:

```text
$ gitseismo review --author "Arjun Rao"
CHANGE RISK  2 changed files
  ██████████████░░░░░░░░░░ 60/100  HIGH

  component      weight  score  why
  hotspot         0.25   0.99  hottest changed file is src/api/orders.py (hotspot score 0.99)
  knowledge       0.20   0.04  4% of the changed code was written by people who are no longer active
  truck_factor    0.15   0.67  area web/ has truck factor 2
  companions      0.20   0.99  2 usual companion file(s) missing, strongest web/locales/tr.json (lower bound 0.95)
  breadth         0.10   0.42  2 file(s) across 2 top-level area(s)
  new_files       0.10   0.00  0 of 2 changed file(s) have no history

! missing companions (2)
  ● web/locales/tr.json  73 of 73 commits touching web/locales/en.json
  ● web/locales/de.json  60 of 73 commits touching web/locales/en.json

touched hotspots
  0.99  src/api/orders.py
  0.45  web/locales/en.json

suggested reviewers
  Lena Ortiz  wrote part of 2 of 2 changed files: web/locales/en.json, src/api/orders.py
  Mira Kaya  wrote part of 1 of 2 changed files: src/api/orders.py
  Emre Demir  wrote part of 2 of 2 changed files: web/locales/en.json, src/api/orders.py
```

<p align="center"><img src="docs/images/review.png" alt="gitseismo review output in a terminal" width="860"></p>

The score is a weighted sum of six parts, each shown with its reason: the hottest file touched (0.25), the share of changed code written by people who are no longer active (0.20), the truck factor of the areas touched (0.15), usual companion files that are missing (0.20), how many folders and files the change spans (0.10), and how many changed files have no history yet (0.10). The levels are low below 30, medium from 30 to 59, and high from 60. The exact formula is in [docs/METRICS.md](docs/METRICS.md#change-risk-score-review).

Suggested reviewers are people who are still active and who wrote part of the changed files. The author is never suggested: gitseismo uses `--author`, or else `git config user.name`. Bots are never suggested.

* `--fail-above 60` exits with code 1 when the score is above 60, so a CI job can gate on it. Exit code 2 means an error, for example an unknown `--base`.
* `--format markdown` prints a table for a pull request comment; `--format github`, `sarif` and `json` are also available.
* `--json` prints the full result, including every component, missing companion and suppressed warning.

## Ask who knows

`who` lists the people who know a file or a folder, ordered by how much of its churn they wrote. Active people come first.

```text
$ gitseismo who src/billing
WHO KNOWS src/billing  share of the churn written in this file or folder
  ██████░░░░  64%  Kenji Sato                   3 files · active
  ████░░░░░░  36%  Jonas Weber                  3 files · inactive (last 2025-05-23)
```

Use it to pick a reviewer, or to find code that only someone who has left still understands. `--top N` and `--json` work as usual. The same question is available to AI tools as the `who_knows` MCP tool.

## Inside a file

`functions` looks inside one file. It finds the functions that change most, and the pairs of functions that change in the same commits.

Example output, produced on a tiny fictional repository with one `core.py` file (your numbers will differ; run it on any Python project):

```text
$ gitseismo functions core.py --top 5
FUNCTIONS IN core.py  python · 8 commits read
     4 revs       9 lines  parse                                        1 author · today
     4 revs       7 lines  load                                         1 author · today
     2 revs       5 lines  render                                       1 author · today
     2 revs       5 lines  save                                         1 author · today

change together
     2x  parse ⇄ save

complexity (indentation): total 4 · mean 0.5 · max depth 1
  last 6 versions ▁▁▁▁▁▁  4 → 4  stable
```

Git finds the function that contains each change, using its built-in patterns for languages such as Python, Java, Go, Rust, C/C++, C#, PHP, Ruby and Objective-C, and gitseismo's own patterns for JavaScript, TypeScript and Kotlin. Inside a JavaScript or TypeScript class, a method without a modifier such as `public` or `async` is not recognised, so its changes are credited to the class. The last line is an indentation-based complexity measure that works for any language; the report's file drawer shows the same detail for the hottest files.

<p align="center"><img src="docs/images/report-functions.png" alt="File detail with function changes in the HTML report" width="900"></p>

## Is it getting better?

`trend` measures the repository at evenly spaced moments in its history, each time using only the commits made up to that moment. It answers whether the risk is going down.

```text
$ gitseismo trend
TREND  8 snapshots · 2023-12-20 → 2026-12-04
  truck factor    ▁▅▅▆▆███  1 → 5  improving
  orphaned code   ▁▁▁▁█▇▅▅  0% → 3%  worsening
  coupling pairs  ▁▂▄▅▅▆▇█  0 → 68  worsening
  hotspot heat    █▁▁▂▅▄▂▃  1.00 → 0.79
  active people   ▁▆▇█▇▇▇▇  1 → 6
  commits         ▁▂▃▄▅▆▇█  1 → 1,028
```

The trend compares the first and last snapshot. Truck factor counts as improving when it rises, orphaned code and coupling pairs as improving when they fall. `--points N` changes the number of snapshots (default 8), and `--json` gives every snapshot. The HTML report has the same data on its Trend tab, where a click on a point shows the hottest files at that moment.

<p align="center"><img src="docs/images/trend.png" alt="gitseismo trend output in a terminal" width="860"></p>

## MCP server

`gitseismo mcp` runs gitseismo as a [Model Context Protocol](https://modelcontextprotocol.io) server over stdio. It has no dependencies and only answers questions about the repository; your AI tool starts it, you do not run it by hand.

```bash
gitseismo install mcp      # writes .mcp.json in the repository, keeps other servers
gitseismo uninstall mcp    # removes only the gitseismo entry
```

For Claude Code you can also run `claude mcp add gitseismo -- gitseismo mcp`. The server offers these tools:

| Tool | What it answers |
|---|---|
| `companions` | Files that usually change in the same commits as a given file, with how often |
| `check_changes` | Usual companions that are missing from the changed files (default: uncommitted changes) |
| `hotspots` | The riskiest files: large files that keep changing |
| `who_knows` | Who knows a file or folder best, and whether they are still active |
| `review` | Risk score (0-100) of the change set, with reasons and suggested reviewers |
| `summary` | Overview of the history: commits, authors, active authors, files and truck factor |

Cursor, Codex and VS Code use their own configuration files. These are the snippets printed by `gitseismo install mcp`:

Cursor, `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "gitseismo": {
      "command": "gitseismo",
      "args": [
        "mcp"
      ]
    }
  }
}
```

Codex, `~/.codex/config.toml`:

```toml
[mcp_servers.gitseismo]
command = "gitseismo"
args = ["mcp"]
```

VS Code, `.vscode/mcp.json`:

```json
{
  "servers": {
    "gitseismo": {
      "command": "gitseismo",
      "args": [
        "mcp"
      ],
      "type": "stdio"
    }
  }
}
```

The server accepts the MCP handshake revisions 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05. A bad request gets a JSON-RPC error and the server keeps running. Diagnostics go to stderr; stdout carries protocol messages only.

## Silencing known pairs

Some couplings are real but intended, and some warnings are false alarms. There are three ways to say so, all listed in `.gitseismo.json` or in the commit message:

* **`expected_pairs`** declares a coupling as intended. The pair still appears in the coupling report, marked `expected`.
* **`ignore_pairs`** never produces a missing-companion warning, in either direction. The warning is still counted as suppressed in `check` and `review`, so nothing disappears silently.
* **A `Gitseismo-Skip:` line in a commit message** silences the warning for the paths it names, for the commits in a range. Use it with `--base`, for example `gitseismo check --base origin/main`, or with the `base` argument of the MCP tools. Several paths are separated by commas.

```text
Fix locale fallback

Gitseismo-Skip: web/locales/de.json
```

## The report

`gitseismo report` writes one HTML file with no external requests. It works offline, in light and dark mode, and is safe to attach to a ticket. Tables can be filtered and exported as CSV.

<table>
<tr>
<td><img src="docs/images/report-hotspots.png" alt="Hotspot treemap with file details"></td>
<td><img src="docs/images/report-coupling.png" alt="Change-coupling graph"></td>
</tr>
<tr>
<td align="center"><b>Hotspot treemap.</b> Size = lines, colour = score. Click a file to see its owners, partners and functions.</td>
<td align="center"><b>Coupling graph.</b> Purple edges cross top-level folders: coupling that your folder structure hides.</td>
</tr>
</table>

<p align="center"><img src="docs/images/report-knowledge.png" alt="Knowledge map" width="760"><br><b>Knowledge map.</b> Truck factor per area, orphaned files and people.</p>

<table>
<tr>
<td><img src="docs/images/report-people.png" alt="People page for one person"></td>
<td><img src="docs/images/report-trend.png" alt="Trend tab of the report"></td>
</tr>
<tr>
<td align="center"><b>People.</b> Click a name to see the areas and files that person knows.</td>
<td align="center"><b>Trend.</b> Health over time, with the hottest files at any chosen point.</td>
</tr>
</table>

## Commands

| Command | What it does |
|---|---|
| `gitseismo` | Summary: truck factor, top hotspots, coupling and areas |
| `gitseismo report [-o file.html] [--open] [--json]` | Interactive HTML report, or its data as JSON |
| `gitseismo hotspots [--top N] [--format text\|json\|csv]` | Big files that keep changing |
| `gitseismo coupling [FILE]` | Strongest coupled pairs, or every partner of one file |
| `gitseismo owners [--depth N]` | Truck factor and owners per directory |
| `gitseismo risk` | Files whose every "knower" has stopped committing |
| `gitseismo who PATH [--top N]` | Who knows a file or folder, and whether they are still active |
| `gitseismo functions FILE [--top N]` | Functions of one file that change most, and which change together |
| `gitseismo trend [--points N]` | How truck factor, orphaned code, coupling and hotspots moved over time |
| `gitseismo review [FILES] [--staged \| --base REF] [--author NAME] [--fail-above N]` | Risk score of a change (0-100) with reasons and suggested reviewers. Formats: `--format text\|json\|markdown\|github\|sarif` |
| `gitseismo check [FILES] [--staged \| --base REF] [--fail] [--fail-open] [--min-confidence X]` | Missing companion files. Exit codes: 0 clean, 1 strong miss with `--fail`, 2 error (`--fail-open` turns errors into a warning and exit 0). Formats: `--format text\|json\|markdown\|github\|sarif\|csv` |
| `gitseismo context [--write FILE]` | Change-pattern block for AGENTS.md / CLAUDE.md |
| `gitseismo mcp` | Run the MCP server on stdio (started by your AI tool) |
| `gitseismo install claude\|git\|mcp\|all [--local] [--force]` | Install hooks and the MCP entry. `all` installs claude, git and mcp |
| `gitseismo uninstall claude\|git\|mcp\|all [--local]` | Remove what gitseismo installed |
| `gitseismo cache build` | Analyse now and store the result |
| `gitseismo cache clear` | Delete the cached analysis |

Options for every command: `-C PATH`, `--since "2 years ago"`, `--max-commits N`, `--no-cache`, `--color auto|always|never`. `--json` works with `summary`, `hotspots`, `coupling`, `owners`, `risk`, `report`, `review`, `who`, `functions` and `trend`. `report --json` writes the data to a file (`gitseismo-report.json`, or the `-o` path) instead of printing it. `check` uses `--format` instead.

## How the numbers are made

No machine learning and no magic. Every number can be explained:

* **History.** One `git log --numstat` call, plus `git ls-files` for the list of tracked files. Merge commits and bot authors (`dependabot`, `renovate`, `*[bot]` …) are skipped. Lockfiles, generated, vendored and binary files are ignored. Renames are followed, so `old.py → new.py` keeps its history. `.mailmap` is honoured, and spellings of the same person (`TJ Smith` / `Tj Smith`, or two names with one e-mail address) are merged. An address used with three or more different names is treated as a shared mailbox and is not used for merging, and generic addresses such as `info@`, `dev@` or `team@` never merge.
* **Hotspot score** = recency-weighted commit count (1-year half-life) × log(lines of code). Each factor is scaled against the repository's maximum, so scores run from 0 to 1. This is the classic *change frequency × complexity* idea from Adam Tornhill's *Your Code as a Crime Scene*. With `hotspot_size: "complexity"` the size is an indentation-based complexity instead of lines, which works for any language.
* **Coupling** counts pairs only in commits that touch 2 to 30 files, because larger ones are sweeps and reformatting. Release chores (`release: v1.2.0`, `bump version` …) are not used as coupling evidence, though they still count for hotspots. A file needs 5+ coupling commits and a pair needs 3+ shared commits before gitseismo trusts them.
* **Confidence** is "of the commits that touched A, how many also touched B". Thresholds use the **95% Wilson lower bound**, so *3 out of 3* (lower bound 0.44) is treated as weak evidence and *40 out of 44* (0.79) as strong.
* **Knows a file**: wrote ≥ 20% of its changed lines, or is its top author.
* **Truck factor**: repeatedly remove the person who knows the most files. The truck factor is the number of removals needed before more than half the files have nobody left who knows them. This is a simplified version of Avelino et al., *A novel approach for estimating truck factors* (ICPC 2016).
* **Active**: committed within 180 days of the newest commit, so old repositories are judged by their own timeline.
* **Change risk** is a weighted sum of six parts, each between 0 and 1, scaled to 0-100. The weights are published in [docs/METRICS.md](docs/METRICS.md).

More detail is in [docs/METRICS.md](docs/METRICS.md).

> Git history shows who *changed* code, not who *understands* it. Use these numbers to start conversations, never to rank people.

## Configuration

Optional. Put a `.gitseismo.json` in the repository root:

```json
{
  "extra_ignore": ["src/generated/**", "*.pb.ts"],
  "bots": ["dependabot*", "renovate*", "*[bot]", "our-ci-user"],
  "since": "3 years ago",
  "max_changeset": 30,
  "min_revisions": 5,
  "min_shared": 3,
  "min_confidence": 0.5,
  "fail_confidence": 0.7,
  "half_life_days": 365,
  "inactive_days": 180,
  "hotspot_size": "loc",
  "expected_pairs": [["src/api/*.py", "src/models/*.py"]],
  "ignore_pairs": [["docs/**", "src/**"]]
}
```

* `hotspot_size` is `"loc"` (lines, the default) or `"complexity"` (indentation). Complexity is read from the working-tree file at analysis time.
* `expected_pairs` and `ignore_pairs` take a list of `[path, path]` glob pairs, as described in [Silencing known pairs](#silencing-known-pairs).

Patterns follow `.gitignore` rules. A name with no slash in the middle or at the start (`*.log`, `node_modules/`) matches at any depth; a slash in the middle or at the start (`docs/generated`, `/dist`) anchors the pattern to the repository root; a trailing `/` means a folder. `*` stays inside one folder and `**` crosses folders. Brackets are literal, so `pages/[id].tsx` works as written. The default ignore list follows the same rules: `dist/`, `build/`, `out/`, `target/`, `vendor/`, `third_party/`, `coverage/` and `.next/` apply only at the root, while `node_modules/`, `__pycache__/` and `.venv/` apply at any depth. Unknown keys and wrong types are reported as errors rather than ignored. The full list of options, with defaults, is in [docs/METRICS.md](docs/METRICS.md#configuration).

## Performance

The commit history is cached in `.git/gitseismo/`, and so is the analysis built from it. The analysis is keyed on `HEAD`, the configuration, the gitseismo version and the `.mailmap` file (and, when `--since` is used, the calendar day, because relative dates move). It is rebuilt only when one of those changes. When `HEAD` moves forward, only the new commits are read and added to the stored list. If the old `HEAD` is no longer an ancestor (rebase, amend, force push), everything is read again. Line counts are read from the working tree at build time, so an uncommitted edit shows in them only after the next commit, or with `--no-cache`. `gitseismo cache build` stores the analysis ahead of time. The cache is written atomically, which makes it safe for several agents or terminals to run gitseismo at the same time. By default the newest 20,000 commits are analysed; change this with `max_commits`.

Measured on the fictional demo repository (`scripts/make_demo_repo.py`, 1,040 commits), in a Linux sandbox with Python 3.13. Each figure is the median of 7 runs of the command, with wall-clock time that includes Python start-up:

| Run | Median | Fastest |
|---|---|---|
| `summary --no-cache` (reads the whole history) | 0.16 s | 0.13 s |
| `summary` with a valid cache | 0.08 s | 0.07 s |
| `summary` after one new commit (incremental) | 0.22 s | 0.21 s |
| `check --staged --fail --fail-open` (the hook), 1,047 commits | 0.12 s | 0.11 s |

The cache pays off when nothing has changed, which is the usual case for a hook or an agent asking the same question twice. After a new commit, this run was not faster than a full read: the incremental step still rebuilds the analysis and writes both cache files. Larger histories were not measured, so no speed-up figure is claimed for them.

## FAQ

**Does it upload my code?** No. It runs `git` locally and makes no network requests. The MCP server talks to your AI tool over stdin and stdout only. It writes files only where you tell it to (the report, the hooks you install, the context block you write, `.mcp.json` when you install the MCP entry). Its own state lives in `.git/gitseismo/`: the analysis cache and, for the Claude hook, a small per-session record in `sessions/`.

**Shallow clones?** gitseismo needs history. In CI, use `fetch-depth: 0`. On a shallow clone, the summary and the HTML report show a warning that the results are unreliable, and a `--since` that matches no commit gets a warning too.

**Monorepos?** They work. Use `owners --depth 2` for per-package ownership, and `extra_ignore` for generated code.

**The tool says two files are coupled, but that is fine.** Coupling is not automatically bad. Code and its tests *should* change together. The report marks pairs that cross top-level folders and are not tests as the interesting ones. `check` is a reminder, not a judge. Use `expected_pairs` to say so once for the whole repository.

**Windows?** Yes. CI runs on Windows, macOS and Ubuntu with Python 3.9 and 3.13. Each job runs the unit tests, a smoke test on this repository, a check on a generated demo repository, and an end-to-end test of the real git pre-commit hook, which must block a commit that lacks a strong companion file.

## Contributing

Bug reports with a reproducible repository (or a `gitseismo report --json` excerpt) are very welcome. See [CONTRIBUTING.md](CONTRIBUTING.md). The test suite uses only the standard library:

```bash
cd tests && python -m unittest -v
```

Try it on a fictional repository without touching your own:

```bash
python scripts/make_demo_repo.py /tmp/acme-shop
gitseismo -C /tmp/acme-shop report --open
```

## License

[Apache-2.0](LICENSE) © ATG
