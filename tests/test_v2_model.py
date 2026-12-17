"""Sürüm 2, V1: OZ-023 (artımlı önbellek), OZ-025 (Gitseismo-Skip trailer), OZ-018 (zaman makinesi)."""
import glob
import gzip
import json
import os
import time
import unittest

from helpers import BASE_TS, Repo, RepoTestCase

from gitseismo import model as M
from gitseismo import trend
from gitseismo.config import Config
from gitseismo.gitlog import Commit, FileChange, range_skips, read_commits
from gitseismo.model import build_model, commits_cache_path, load_commits

DAY = 86400


def cfg(**kw):
    return Config(**kw)


def model_json(root, c=None):
    d = build_model(root, c or cfg()).to_json()
    d.pop("generated_at", None)
    return d


def full_json(root, c=None):
    """Reference: model built from a fresh full read, bypassing the cache."""
    c = c or cfg()
    d = build_model(root, c, commits=read_commits(root, since=c.since or None,
                                                  max_count=c.max_commits or None)).to_json()
    d.pop("generated_at", None)
    return d


class IncrementalCache(RepoTestCase):
    """OZ-023"""

    def seed(self, n=6):
        for i in range(n):
            self.repo.commit(["a.py", "b.py"] if i % 2 else ["a.py"], author="Alice" if i % 3 else "Bob")

    def test_oz023_cold_load_writes_gz_with_head(self):
        self.seed()
        c = cfg()
        got = load_commits(self.repo.path, c)
        path = commits_cache_path(self.repo.path, c)
        self.assertTrue(path.endswith(".json.gz"))
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["head"], got[0].sha)
        self.assertEqual(len(data["commits"]), len(got))

    def test_oz023_incremental_equals_full(self):
        self.seed()
        load_commits(self.repo.path, cfg())  # prime
        for i in range(3):
            self.repo.commit(["c.py", "a.py"], author="Carol")
        calls = []
        orig = M.read_commits
        def spy(*a, **kw):
            calls.append(kw.get("rev", "HEAD"))
            return orig(*a, **kw)
        M.read_commits = spy
        try:
            inc = model_json(self.repo.path)
        finally:
            M.read_commits = orig
        self.assertEqual(len(calls), 1)
        self.assertIn("..", calls[0])  # only OLD..HEAD was read
        self.assertEqual(inc, full_json(self.repo.path))

    def test_oz023_same_head_no_git_log(self):
        self.seed()
        load_commits(self.repo.path, cfg())
        orig = M.read_commits
        M.read_commits = lambda *a, **k: self.fail("git log should not run")
        try:
            self.assertEqual(len(load_commits(self.repo.path, cfg())), 6)
        finally:
            M.read_commits = orig

    def test_oz023_cache_not_mutated_by_build(self):
        self.repo.commit(["old.py"])
        self.repo.git("mv", "old.py", "new.py")
        self.repo.commit(["new.py"], msg="rename")
        build_model(self.repo.path, cfg())
        raw = load_commits(self.repo.path, cfg())
        self.assertIn("old.py", {f.path for c in raw for f in c.files})  # raw names survive

    def test_oz023_amend_triggers_full_read(self):
        self.seed()
        load_commits(self.repo.path, cfg())
        self.repo.git("commit", "-q", "--amend", "-m", "rewritten")
        self.repo.commit(["z.py"])
        self.assertEqual(model_json(self.repo.path), full_json(self.repo.path))
        subjects = [c.subject for c in load_commits(self.repo.path, cfg())]
        self.assertIn("rewritten", subjects)

    def test_oz023_rebase_reset_triggers_full_read(self):
        self.seed()
        load_commits(self.repo.path, cfg())
        self.repo.git("reset", "-q", "--hard", "HEAD~3")  # old HEAD no longer reachable from HEAD
        self.repo.commit(["other.py"], author="Dave")
        self.assertEqual(model_json(self.repo.path), full_json(self.repo.path))
        self.assertEqual(len(load_commits(self.repo.path, cfg())), 4)

    def test_oz023_corrupt_gzip_falls_back(self):
        self.seed()
        c = cfg()
        load_commits(self.repo.path, c)
        path = commits_cache_path(self.repo.path, c)
        for payload in (b"not gzip at all", gzip.compress(b"{broken json"), gzip.compress(b'{"schema":1}'),
                        gzip.compress(b"[]")):
            with open(path, "wb") as fh:
                fh.write(payload)
            self.repo.commit(["q.py"])
            self.assertEqual(model_json(self.repo.path), full_json(self.repo.path))
        with open(path, "rb") as fh:  # and a truncated real file
            blob = fh.read()
        with open(path, "wb") as fh:
            fh.write(blob[: len(blob) // 2])
        self.assertEqual(model_json(self.repo.path), full_json(self.repo.path))

    def test_oz023_max_commits_applied_incrementally(self):
        self.seed(6)
        c = cfg(max_commits=5)
        load_commits(self.repo.path, c)
        for _ in range(3):
            self.repo.commit(["n.py"])
        inc = load_commits(self.repo.path, c)
        self.assertEqual(len(inc), 5)
        self.assertEqual([x.sha for x in inc], [x.sha for x in read_commits(self.repo.path, max_count=5)])

    def test_oz023_different_settings_do_not_share(self):
        self.seed()
        self.assertNotEqual(commits_cache_path(self.repo.path, cfg()),
                            commits_cache_path(self.repo.path, cfg(max_commits=3)))

    def test_oz023_empty_repo(self):
        self.assertEqual(load_commits(self.repo.path, cfg()), [])
        self.assertEqual(build_model(self.repo.path, cfg()).commits_analyzed, 0)

    def test_oz023_prune_and_no_tmp_left(self):
        self.seed()
        for n in range(1, 8):
            c = cfg(max_commits=n)
            load_commits(self.repo.path, c)
        folder = os.path.dirname(commits_cache_path(self.repo.path, cfg()))
        self.assertLessEqual(len(glob.glob(os.path.join(folder, "commits-*.json.gz"))), 4)
        self.assertEqual(glob.glob(os.path.join(folder, ".tmp-*")), [])


class CommitFields(RepoTestCase):
    """OZ-023 / OZ-025: committer_ts and Gitseismo-Skip."""

    def test_oz023_committer_ts(self):
        self.repo.commit(["a.py"], days=3)
        c = read_commits(self.repo.path)[0]
        self.assertEqual(c.committer_ts, BASE_TS + 3 * DAY)
        self.assertEqual(c.timestamp, BASE_TS + 3 * DAY)

    def test_oz025_skip_trailers_parsed(self):
        self.repo.commit(["a.py"], msg="fix\n\nbody text\n\nGitseismo-Skip: src/a.py\nGitseismo-Skip: docs/x.md")
        self.repo.commit(["b.py"], msg="plain")
        by_subject = {c.subject: c for c in read_commits(self.repo.path)}
        self.assertEqual(by_subject["fix"].skips, ["src/a.py", "docs/x.md"])
        self.assertEqual(by_subject["plain"].skips, [])
        self.assertEqual([f.path for f in by_subject["fix"].files], ["a.py"])  # -z parsing intact

    def test_oz025_range_skips(self):
        self.repo.commit(["a.py"], msg="base\n\nGitseismo-Skip: old.py")
        self.repo.git("checkout", "-q", "-b", "feature")
        self.repo.commit(["b.py"], msg="one\n\nGitseismo-Skip: tests/t.py")
        self.repo.commit(["c.py"], msg="two\n\ngitseismo-skip: docs/d.md")
        first = self.repo.git("rev-parse", "HEAD~2").stdout.decode().strip()
        self.assertEqual(range_skips(self.repo.path, first), {"tests/t.py", "docs/d.md"})
        self.assertEqual(range_skips(self.repo.path, "HEAD"), set())

    def test_oz025_cache_roundtrip_keeps_fields(self):
        self.repo.commit(["a.py"], msg="m\n\nGitseismo-Skip: x.py")
        load_commits(self.repo.path, cfg())
        c = load_commits(self.repo.path, cfg())[0]
        self.assertEqual(c.skips, ["x.py"])
        self.assertTrue(c.committer_ts)


def mk(sha, author, day, files, subject="c", added=10):
    return Commit(sha, author, author.lower() + "@x.org", BASE_TS + day * DAY, 0, subject,
                  [FileChange(f, added, 0) for f in files])


class TimeMachine(unittest.TestCase):
    """OZ-018"""

    def history(self):
        """Newest first. Alice+Bob co-own 20 files for a year, then Bob leaves and Alice
        alone writes 60 new files: the truck factor must fall from 2 to 1."""
        cs, n = [], 0
        for d in range(0, 200, 10):  # phase 1: days 0-190
            n += 1
            cs.append(mk(f"a{n}", "Alice", d, [f"old/a{d}.py"]))
            n += 1
            cs.append(mk(f"b{n}", "Bob", d, [f"old/b{d}.py"]))
        for d in range(400, 460):  # phase 2: Alice alone, Bob gone
            n += 1
            cs.append(mk(f"c{n}", "Alice", d, [f"new/f{d}.py"]))
        return list(reversed(cs))

    def test_oz018_dates_monotonic_and_count(self):
        snaps = trend.snapshots(self.history(), cfg(), None, points=8)
        self.assertEqual(len(snaps), 8)
        dates = [s["date"] for s in snaps]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(len(set(dates)), 8)
        commits = [s["commits"] for s in snaps]
        self.assertEqual(commits, sorted(commits))
        self.assertEqual(commits[-1], 40 + 60)
        for k in ("date", "commits", "authors_active", "truck_factor", "orphan_share",
                  "hotspot_top", "coupling_pairs"):
            self.assertIn(k, snaps[0])

    def test_oz018_truck_factor_drop_detected(self):
        snaps = trend.snapshots(self.history(), cfg(), None, points=8)
        self.assertEqual(snaps[0]["truck_factor"], 2)
        self.assertEqual(snaps[-1]["truck_factor"], 1)
        summary = trend.summarize(snaps)
        self.assertEqual(summary["truck_factor"]["trend"], "worsening")
        self.assertEqual(summary["truck_factor"]["delta"], -1)
        # Bob leaves: orphan share at the end covers his old files
        self.assertGreater(snaps[-1]["orphan_share"], 0.0)
        self.assertEqual(snaps[-1]["authors_active"], 1)

    def test_oz018_summary_worsening(self):
        snaps = [
            {"date": 1, "truck_factor": 3, "orphan_share": 0.05, "coupling_pairs": 10},
            {"date": 2, "truck_factor": 1, "orphan_share": 0.40, "coupling_pairs": 25},
        ]
        s = trend.summarize(snaps)
        self.assertEqual(s["truck_factor"], {"first": 3, "last": 1, "delta": -2, "trend": "worsening"})
        self.assertEqual(s["orphan_share"]["trend"], "worsening")
        self.assertEqual(s["coupling_pairs"]["trend"], "worsening")
        better = trend.summarize(list(reversed(snaps)))
        self.assertEqual({better[k]["trend"] for k in ("truck_factor", "orphan_share", "coupling_pairs")},
                         {"improving"})
        flat = trend.summarize([snaps[0], dict(snaps[0], date=3)])
        self.assertEqual({flat[k]["trend"] for k in ("truck_factor", "orphan_share", "coupling_pairs")},
                         {"stable"})

    def test_oz018_hotspots_and_coupling(self):
        cs = [mk(f"s{i}", "Alice", i, ["src/a.py", "src/b.py"]) for i in range(12)]
        cs += [mk(f"t{i}", "Bob", 12 + i, ["README.md"]) for i in range(2)]
        snaps = trend.snapshots(list(reversed(cs)), cfg(), None, points=3)
        self.assertEqual(snaps[-1]["coupling_pairs"], 1)
        self.assertEqual(set(snaps[-1]["hotspot_top"][:2]), {"src/a.py", "src/b.py"})

    def test_oz018_renames_followed(self):
        c1 = mk("1", "Alice", 0, ["old.py"])
        c2 = Commit("2", "Alice", "alice@x.org", BASE_TS + DAY, 0, "mv", [FileChange("new.py", 0, 0, old_path="old.py")])
        c3 = mk("3", "Alice", 2, ["new.py"])
        snaps = trend.snapshots([c3, c2, c1], cfg(), None, points=2)
        self.assertEqual(snaps[-1]["hotspot_top"], ["new.py"])
        self.assertEqual(snaps[0]["hotspot_top"], ["new.py"])  # first commit counted under the newest name

    def test_oz018_does_not_mutate_input(self):
        c1 = mk("1", "Alice", 0, ["old.py"])
        c2 = Commit("2", "Alice", "alice@x.org", BASE_TS + DAY, 0, "mv", [FileChange("new.py", 0, 0, old_path="old.py")])
        trend.snapshots([c2, c1], cfg(), None)
        self.assertEqual(c1.files[0].path, "old.py")

    def test_oz018_empty_and_single(self):
        self.assertEqual(trend.snapshots([], cfg(), None), [])
        self.assertEqual(trend.summarize([])["points"], 0)
        one = trend.snapshots([mk("1", "Alice", 0, ["a.py"])], cfg(), None, points=8)
        self.assertEqual(len(one), 1)
        self.assertFalse(trend.summarize(one)["enough_data"])

    def test_oz018_bots_ignored(self):
        cs = [mk("1", "dependabot[bot]", 0, ["a.py"]), mk("2", "Alice", 1, ["a.py"])]
        snaps = trend.snapshots(list(reversed(cs)), cfg(), None, points=2)
        self.assertEqual(snaps[-1]["commits"], 1)

    def test_oz018_real_repo_and_empty_repo(self):
        r = Repo()
        self.addCleanup(r.cleanup)
        self.assertEqual(trend.snapshots(load_commits(r.path, cfg()), cfg(), r.path), [])
        for d in range(0, 100, 5):
            r.commit(["a.py", "b.py"], author="Alice" if d < 50 else "Bob", days=d)
        snaps = trend.snapshots(load_commits(r.path, cfg()), cfg(), r.path, points=5)
        self.assertEqual(len(snaps), 5)
        self.assertEqual(snaps[-1]["commits"], 20)

    def test_oz018_performance_20k_commits(self):
        cs = []
        for i in range(20000):
            a = ("Alice", "Bob", "Carol", "Dan")[i % 4]
            files = [f"d{(i * 7) % 40}/f{(i * 13) % 300}.py", f"d{(i * 3) % 40}/g{i % 150}.py", "README.md"]
            cs.append(mk(f"s{i}", a, i // 20, files))
        cs.reverse()
        t0 = time.time()
        snaps = trend.snapshots(cs, cfg(max_commits=0), None, points=8)
        elapsed = time.time() - t0
        self.assertEqual(snaps[-1]["commits"], 20000)
        self.assertLess(elapsed, 3.0 * 3)  # target 3 s; allow slack for slow CI machines
        print(f"\n[perf] 20k commits x 8 points: {elapsed:.2f}s")


if __name__ == "__main__":
    unittest.main()
