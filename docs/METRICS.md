# How gitseismo measures things

Every number gitseismo shows has a definition you can check by hand with `git log`. This page lists them.

## Input

gitseismo reads the history with one `git log` call, and lists the tracked files with `git ls-files`:

```
git log HEAD --no-merges --topo-order -M --numstat -z --use-mailmap [--since=…] [--max-count=N]
```

From its output:

| Step | Rule |
|---|---|
| Merges | Skipped (`--no-merges`). They repeat changes that are already counted. |
| Bots | Commits whose author name or e-mail matches `bots` are skipped completely. |
| Renames | Followed (`-M`). History of `old.py` is credited to the file's current name. Rename chains (`a → b → c`) are resolved. |
| Files reported | Only files tracked in the index (`git ls-files`). A deleted file does not appear. |
| Ignored paths | Lockfiles, `node_modules/`, `vendor/`, `dist/`, minified, generated and binary files (see `ignore`). |
| People | `.mailmap` is applied by git. Then names that differ only in case or spacing are merged, and so are names that share a non-generic e-mail address. An address used with three or more different names is treated as a shared mailbox and is not used for merging. Generic local parts such as `info`, `dev`, `team` or `noreply` never merge. The most used spelling is shown. |
| Lines of code | Lines in the working-tree file, read when the analysis is built. Binary, unreadable or larger-than-8 MiB files count as 0 and are left out of hotspots. |

### Cache

The analysis is cached in `.git/gitseismo/`. The key is made of `HEAD`, the configuration, the gitseismo version and the `.mailmap` file. When `--since` is used, the calendar day is part of the key too, because relative dates such as "2 years ago" move. Line counts come from the working tree at build time, so an uncommitted edit changes them only after the next commit, or with `--no-cache`.

The raw commit list is stored separately (gzip, `commits-*.json.gz`). When `HEAD` moves forward and the old `HEAD` is an ancestor of the new one, only `git log OLD..HEAD` is read and put in front of the stored list. Otherwise (rebase, amend, force push, unreadable file) the whole history is read again. The analysis itself is rebuilt from that list whenever `HEAD` changes, so the saving is the history read, not the model build.

## Hotspot score

```
weighted_revisions(f) = Σ over commits touching f of  0.5 ^ (age_days / half_life_days)
score(f) = weighted_revisions(f) / max(weighted_revisions) × log(1 + loc(f)) / log(1 + max(loc))
```

`age_days` is measured from the newest analysed commit, not from today, so an old archived repository still has hotspots. `half_life_days` defaults to 365. Each factor is scaled against the repository's maximum, so scores run from 0 to 1. Every non-bot commit counts here, including release chores and large commits.

With `hotspot_size: "complexity"`, `size(f)` is the indentation complexity of the working-tree file (see [Indentation complexity](#indentation-complexity)) instead of its line count, and the formula is otherwise unchanged. If the file cannot be read or is binary, its line count is used.

## Change coupling

Pair counts use only commits that touch between 2 and `max_changeset` (30) files. Release chores, whose subject matches `release_patterns`, are never used as coupling evidence. Their file changes still count for hotspots. The `max_changeset` test is made after ignored paths are removed, so a commit that touches 40 files of which 15 are ignored counts as a 25-file commit.

Two counters are kept per file and pair:

* `revs(f)`: coupling commits that touched `f`. Single-file commits are included. Release chores and commits with more than `max_changeset` files are not.
* `shared(a, b)`: commits with 2 to `max_changeset` files that touched both.

| Measure | Formula | Meaning |
|---|---|---|
| Degree | `shared / ((revs(a) + revs(b)) / 2)` | How tightly two files move together (from code-maat). |
| Confidence a → b | `shared / revs(a)` | When `a` changes, how often `b` changes too. |
| Lower bound | 95% Wilson score lower bound of the confidence | The confidence after accounting for how much evidence there is. |

Pairs are shown only when both files have at least `min_revisions` (5) coupling commits and the pair has at least `min_shared` (3) shared commits.

The coupling list is ranked by the Wilson lower bound of the degree, so a pair seen 40 times outranks a pair seen 3 times with a slightly higher raw percentage.

A pair is marked **cross-dir** when the two files live in different top-level folders and neither is a test file. Those are the pairs your folder structure hides.

The hint text "N of the M commits" uses the same counts: M is `revs(a)`. Because release chores and large commits are left out of M, the number can be lower than `git log --follow` shows for the same file.

### Why the Wilson lower bound?

A raw percentage treats "3 out of 3" as 100% certain. The Wilson lower bound asks how low the true rate could plausibly be:

| Evidence | Raw | Lower bound |
|---|---|---|
| 3 / 3 | 100% | 44% |
| 5 / 5 | 100% | 57% |
| 10 / 10 | 100% | 72% |
| 13 / 13 | 100% | 77% |
| 40 / 44 | 91% | 79% |

`check` reports misses whose lower bound is at least `min_confidence` (0.5). It fails, with `--fail`, only at `fail_confidence` (0.7). This keeps false alarms rare.

## Missing companions (`check`)

For each changed file `s` that has at least `min_revisions` coupling commits, every partner `t` is reported when all of these hold:

* the pair has at least `min_shared` shared commits, and `t` also has at least `min_revisions` coupling commits;
* the lower bound for `s → t` reaches `min_confidence`;
* `t` is not part of the change.

When several changed files point to the same missing file, the strongest reason is shown.

The changed-file set is:

| Mode | Files |
|---|---|
| default | `git diff HEAD` (staged and unstaged changes) plus untracked files that are not ignored |
| `--staged` | the index only (for pre-commit) |
| `--base REF` | the working tree compared with `merge-base(REF, HEAD)`, plus untracked files (for CI) |
| explicit files | exactly the paths you pass; `--staged` and `--base` are not used |

For a rename, both the old and the new path are in the set, so the history of the old name counts too. Explicit paths are resolved against `-C` when it is given, otherwise against the current folder. A path outside the repository is an error (exit code 2). `--base` with a ref that does not exist is an error too.

## Knowledge and truck factor

* **Lines touched** by an author in a file: the sum of added and deleted lines over their commits, with at least 1 per commit.
* An author **knows** a file if they touched at least 20% of its lines, or are its top author.
* **Truck factor** (greedy, after Avelino et al., ICPC 2016): repeatedly remove the author who knows the most files, breaking ties alphabetically. The truck factor is the number of removals after which more than half of the files have no remaining knower. The removed people are listed as "key people".
* **Active**: an author whose last commit is within `inactive_days` (180) of the newest analysed commit.
* **Orphaned file**: every author who knows it is inactive.
* **By active people** (per area): the share of the area's touched lines written by authors who are still active.

## Activity

Commits per weekday and hour use each commit's own timezone offset, so they show local working hours. Monthly bars show commits, and the line shows changed lines.

The date range in the summary uses each commit's author date. `--since` filters by committer date, as git does.

## Change risk score (`review`)

`review` scores a change set: the uncommitted changes by default, the staged files with `--staged`, or everything since `merge-base(REF, HEAD)` with `--base REF`. Ignored paths are dropped first. Six components, each a sub-score between 0 and 1:

| Component | Weight | Sub-score |
|---|---|---|
| `hotspot` | 0.25 | Highest hotspot score among the changed files (0 if none is a measured hotspot). |
| `knowledge` | 0.20 | `Σ loc × (1 − active share) / Σ loc` over changed files with history. Active share is the part of a file's churn written by people who are still active. |
| `truck_factor` | 0.15 | Worst truck factor among the top-level areas that the change touches, counting only areas with at least 3 files: `1 − (TF − 1) / 3`, clipped to 0..1 (TF 1 → 1.0, 2 → 0.67, 3 → 0.33, 4+ → 0). 0 if no area qualifies. |
| `companions` | 0.20 | `1 − Π(1 − Lᵢ)` over the missing companions that remain after suppression, where `Lᵢ` is the 95% Wilson lower bound of that companion's confidence. |
| `breadth` | 0.10 | `0.5 × ln(1 + dirs) / ln(7) + 0.5 × ln(1 + files) / ln(51)`, clipped to 1. `dirs` is the number of distinct top-level folders, `files` the number of changed files. |
| `new_files` | 0.10 | Changed files with no history ÷ changed files. |

```
score = round(100 × Σ weight × sub-score / Σ weight)     (the weights add up to 1.0)
level = low (< 30), medium (< 60), high (≥ 60)
```

An empty change set scores 0 and is `low`. Worked example from the README demo, with a change to `src/api/orders.py` and `web/locales/en.json`: 0.25 × 0.99 + 0.20 × 0.04 + 0.15 × 0.67 + 0.20 × 0.99 + 0.10 × 0.42 + 0.10 × 0.00 = 0.596, which rounds to 60 (high).

Suppressed warnings (a pair listed in `ignore_pairs`, or a path named in a `Gitseismo-Skip:` trailer when `--base` is used) are removed from the companion list before `companions` is computed. They are listed as suppressed with the reason, and never lower the score without being shown.

## Who knows and reviewers (`who`, `review`)

* **`who PATH`** takes the file, or every file under a folder. `share` is the person's lines divided by all lines in scope, and `files` is the number of files in scope that they wrote to. Active people come first, then by share, then by name. Inactive people are shown with their last commit date.
* **Suggested reviewers** are active people only. For each changed file, a person's share is their part of that file's lines. Their score is the sum of those shares over the changed files they know, divided by the number of changed files they know. The top 3 are shown, with the files as the reason. The author is excluded, compared without case (`--author`, else `git config user.name`).
* Bots never appear, because bot commits are skipped before any analysis.

## Function level (`functions`)

Function history (OZ-017) comes from git itself:

1. `git log --follow -p -U0 -M -n 2000 -- FILE` runs with a temporary attributes file that maps the file's extension to a diff driver. The CLI allows 20 seconds; the report allows 5 seconds per file and 20 seconds in total, for the 15 hottest files.
2. For each hunk, git's `@@ … @@` context line is the nearest line above the change that matches the driver's function pattern. The name is read from it.
3. Definitions that are added or removed inside the hunk are also read from the changed lines, so a new function counts from the commit that creates it.
4. A hunk's churn (added plus deleted lines) is split evenly over the names it touches, rounded up per name.
5. Per function: `revisions` is the number of commits that touched it, `churn` the summed share, plus the last change and the number of authors.
6. Pairs: functions touched by the same commit (the first 30 names of each commit, in alphabetical order) count as "change together" when they share at least 2 commits. The top 100 pairs are kept.

Bot and release commits are skipped, as for files. Renames are followed.

Supported extensions and their name rules:

| Language | Extensions | Pattern |
|---|---|---|
| Python | `.py`, `.pyw` | git's `python` driver, plus our `def`/`class` reader |
| Java, Go, Rust, C#, PHP, Ruby, Objective-C | `.java`, `.go`, `.rs`, `.cs`, `.php`, `.rb`, `.m`, `.mm` | git's built-in drivers (depending on the git version), plus our reader |
| C and C++ | `.c`, `.h`, `.cpp`, `.hpp`, `.cc`, `.cxx`, `.hh`, `.hxx` | git's `cpp` driver, plus our reader |
| JavaScript and TypeScript | `.js`, `.jsx`, `.mjs`, `.cjs`, `.ts`, `.tsx`, `.mts`, `.cts` | our own pattern (git has no built-in driver) |
| Kotlin | `.kt`, `.kts` | our own pattern |
| Elixir | `.ex`, `.exs` | our reader |

Other extensions are reported as unsupported and get no function list.

Limits:

* **JavaScript and TypeScript classes:** a method is recognised only when it has a modifier (`public`, `private`, `protected`, `static`, `async`, `get`, `set`, `readonly`, `override` or `abstract`). A plain method such as `total(items) {` inside a class is not a function for gitseismo. Its changes are credited to the enclosing class. A test file with two plain methods in `class OrderService` confirmed this: both changes counted as `OrderService`.
* Module-level code outside any recognised function has no name and is not counted.
* Only the newest 2,000 commits of the file are read in the CLI. Older changes are not counted.
* Churn is an even split, so it is an estimate of each function's share of a hunk.

## Indentation complexity

Gitseismo measures complexity from indentation, following Adam Tornhill's observation that indentation depth tracks nesting in any language (`complexity.py`):

* Blank lines and lines that start with `#`, `//`, `--`, `;` or `*` after whitespace are ignored.
* A tab counts as 4 columns and a space as 1. Mixed indentation is measured in columns.
* The step is the most common indentation increase, with 2 or 4 preferred. A line's level is its width divided by the step, rounded.
* `total` is the sum of levels, `mean` the total divided by the number of lines, and `max` the highest level.
* Binary files (a NUL byte in the first 8 KiB), unreadable files and files over 8 MiB have no value. In `hotspot_size: "complexity"` such a file uses its line count instead.

The `functions` view also shows the last 6 versions of the file (`git log --follow`, at most 200 commits, oldest first), with the first and last totals and a trend word.

Limits: this measures indentation, not nesting, so long wrapped lines count as depth. Lines that begin with `*` are skipped even when they are code, which is rare.

## Trend (`trend`)

Each snapshot re-measures the repository as it was at one moment, using only the commits made up to then (`trend.py`):

* **Moments:** `points` evenly spaced moments (default 8, `--points`) from the first to the last non-bot commit. The last moment is the newest commit. All snapshots come from one pass over the stored history, so git is not called again.
* **Files:** only paths that still exist at `HEAD` count, and renames are followed as in the analysis.
* **Lines of code** at a moment are `Σ (added − deleted)` over the commits made up to then, never below 0 for a file. This is an approximation of the real file length at that moment, and it is not used in any exact figure.
* **Truck factor**, **orphaned code** (the share of those lines in files whose every knower is inactive at that moment), **active people** (authors whose last commit is within `inactive_days` of the moment), **hotspot heat** (mean score of the top 5 hotspots) and **coupling pairs** (pairs that pass the coupling thresholds) are computed with the same rules as the current analysis.

Summary: the first and last snapshots are compared.

| Measure | Better when | Tolerance for "stable" |
|---|---|---|
| Truck factor | higher | none: any change counts |
| Orphaned code | lower | a change under 2 percentage points |
| Coupling pairs | lower | a change up to `max(1, 10%)` of the first value |

## MCP server

`gitseismo mcp` (`mcp_server.py`) is a stdio server with no dependencies:

* **Framing:** one JSON-RPC 2.0 message per line, UTF-8. Only protocol messages go to stdout; diagnostics go to stderr.
* **Protocol revisions:** 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05. A client that asks for another revision in `initialize` is answered with the newest one, 2025-11-25.
* **Not implemented:** the newer stateless revision (2026-07-28), which has no `initialize`. Its `server/discover` request is answered with -32601 (method not found), which is the documented signal for clients to fall back to `initialize`. The stateless model is planned for a later release.
* **Tools:** `companions`, `check_changes`, `hotspots`, `who_knows`, `review` and `summary`. `review` is offered only when its module loads.
* **Errors:** an unknown method gets -32601, an unknown tool -32602, a line that is not JSON -32700. A missing argument returns a normal tool result with `isError: true`. A failing request never stops the process, and notifications (messages without an `id`) get no reply.

## Configuration

`.gitseismo.json` in the repository root. Every key is optional.

| Key | Default | Meaning |
|---|---|---|
| `ignore` | lockfiles, build and dependency folders, assets … | Replaces the default ignore list. Prefer `extra_ignore`. |
| `extra_ignore` | `[]` | Extra patterns to ignore. |
| `bots` | `dependabot*`, `renovate*`, `github-actions*`, `*[bot]` … | Author name or e-mail patterns to skip (`*` is the only wildcard). |
| `since` | `""` | Only history after this date (`git log --since` syntax). |
| `max_commits` | `20000` | Analyse at most this many newest commits. |
| `max_changeset` | `30` | Larger commits do not count as coupling evidence. |
| `release_patterns` | release/version-bump regexes | Commit subjects that do not count as coupling evidence (they still count for hotspots). |
| `min_revisions` | `5` | Coupling commits a file needs before rules about it are trusted. |
| `min_shared` | `3` | Shared commits a pair needs. |
| `min_confidence` | `0.5` | Lower bound needed to report a companion. |
| `fail_confidence` | `0.7` | Lower bound at which `check --fail` and the Claude Stop hook react. |
| `half_life_days` | `365` | Recency weighting for hotspots. |
| `inactive_days` | `180` | When an author counts as gone. |
| `top` | `15` | Reserved for list lengths. |
| `hotspot_size` | `"loc"` | Size factor of the hotspot score: `"loc"` (lines) or `"complexity"` (indentation complexity). Any other value is an error. |
| `expected_pairs` | `[]` | `[path, path]` glob pairs. The coupling is labelled `expected` in the coupling report; nothing else changes. |
| `ignore_pairs` | `[]` | `[path, path]` glob pairs that never produce a missing-companion warning, in either direction. The warning is counted as suppressed. |

Patterns (`ignore`, `extra_ignore`) follow `.gitignore` rules:

* A name with no slash in the middle or at the start (`*.log`, `node_modules/`, `root.md`) matches at any depth.
* A slash in the middle or at the start (`src/generated`, `/dist`) anchors the pattern to the repository root.
* A trailing `/` means a folder: everything below it is matched.
* `*` and `?` stay inside one folder, and `**` crosses folders. A pattern that names a folder also matches everything below it.
* Other characters, including `[` and `]`, are literal.

The default folder rules follow the same logic: `dist/`, `build/`, `out/`, `target/`, `vendor/`, `third_party/`, `coverage/` and `.next/` apply only at the root, while `node_modules/`, `__pycache__/`, `.venv/` and `bower_components/` apply at any depth.

## Limits worth knowing

* Squash-merge workflows hide co-changes inside one big commit. That is fine for coupling, because the files still appear together, but it credits all lines to one author.
* Vendored code that is not in the ignore list will look like a hotspot. Add it to `extra_ignore`.
* Lines changed are a rough proxy for knowledge. Reviews, pairing and design work are invisible to git.
* Function history and the trend's line counts are estimates (see their sections). Treat a change in them as a prompt to look, not as a measurement.
* The review score combines six heuristics into one number. Use it to decide where to look first; it is not a verdict on a change.
