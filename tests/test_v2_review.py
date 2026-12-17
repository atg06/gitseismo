"""OZ-020 / OZ-021 / OZ-025: review score, who-knows, reviewers, pair config, skip trailers."""
import json
import os
import tempfile
import unittest

from gitseismo import review as R
from gitseismo.config import Config, ConfigError, load_config
from gitseismo.model import AuthorStats, FileStats, Model

from helpers import rmtree_force

NOW = 1_800_000_000
DAY = 86400


def mk_model(files, authors, pairs=None):
    """files: path -> (loc, weighted, revs, {author: lines}); authors: name -> days since last commit."""
    fs = {}
    for p, (loc, w, revs, au) in files.items():
        fs[p] = FileStats(revisions=revs, coupling_revisions=revs, weighted=w, added=loc, deleted=0,
                          first_ts=NOW - 400 * DAY, last_ts=NOW, loc=loc, authors=dict(au))
    am = {a: AuthorStats(10, NOW - 500 * DAY, NOW - d * DAY, 100) for a, d in authors.items()}
    return Model(root="/x", head="h", generated_at=NOW, commits_analyzed=10, commits_skipped_bots=0,
                 first_ts=NOW - 500 * DAY, last_ts=NOW, files=fs, authors=am,
                 pairs=dict(pairs or {}), activity=[[0] * 24 for _ in range(7)], monthly={})


def cfg(**kw):
    c = Config()
    c.min_revisions, c.min_shared = 3, 2
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def comp(res, name):
    return next(c for c in res["components"] if c["name"] == name)


def base_model():
    two = {"Alice": 50, "Bob": 50}
    return mk_model({
        "src/hot.py": (900, 10.0, 30, two),
        "src/cold.py": (20, 0.5, 5, two),
        "src/a.py": (100, 3.0, 12, two),
        "src/b.py": (100, 3.0, 12, two),
        "src/c.py": (100, 3.0, 12, two),
        "lib/x.py": (100, 3.0, 12, {"Gone": 100}),
        "lib/y.py": (100, 3.0, 12, {"Gone": 100}),
        "lib/z.py": (100, 3.0, 12, {"Gone": 100}),
        "docs/a.md": (50, 1.0, 12, {"Alice": 30, "Bob": 30, "Carol": 40}),
        "docs/b.md": (50, 1.0, 12, {"Alice": 30, "Bob": 30, "Carol": 40}),
        "docs/c.md": (50, 1.0, 12, {"Alice": 30, "Bob": 30, "Carol": 40}),
    }, {"Alice": 1, "Bob": 5, "Carol": 2, "Gone": 400},
        pairs={("src/a.py", "src/b.py"): 11, ("src/a.py", "src/c.py"): 11})


class ConfigPairs(unittest.TestCase):
    def load(self, obj):
        d = tempfile.mkdtemp()
        self.addCleanup(rmtree_force, d)
        with open(os.path.join(d, ".gitseismo.json"), "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        return load_config(d)

    def test_oz025_valid_pairs(self):
        c = self.load({"expected_pairs": [["src/a.py", "src/b.py"]],
                       "ignore_pairs": [["docs/**", "src/*.py"]]})
        self.assertEqual(c.expected_pairs, [["src/a.py", "src/b.py"]])
        self.assertEqual(len(c.ignore_pairs), 1)

    def test_oz025_default_empty(self):
        c = Config()
        self.assertEqual((c.expected_pairs, c.ignore_pairs), ([], []))
        json.dumps(c.to_dict())

    def test_oz025_invalid_pairs(self):
        for bad in ([["a"]], [["a", "b", "c"]], ["a", "b"], [["a", 1]], [[None, "b"]], "x", [["a", ""]]):
            for key in ("expected_pairs", "ignore_pairs"):
                with self.assertRaises(ConfigError, msg=f"{key}={bad!r}"):
                    self.load({key: bad})

    def test_oz025_existing_list_validation_kept(self):
        with self.assertRaises(ConfigError):
            self.load({"extra_ignore": [["a", "b"]]})

    def test_oz025_glob_ignore_pairs_both_directions(self):
        c = cfg(ignore_pairs=[["docs/**", "src/*.py"]], expected_pairs=[["src/a.py", "src/b.py"]])
        self.assertTrue(R.pair_ignored(c, "docs/x/y.md", "src/a.py"))
        self.assertTrue(R.pair_ignored(c, "src/a.py", "docs/x/y.md"))
        self.assertFalse(R.pair_ignored(c, "docs/x.md", "lib/a.py"))
        self.assertFalse(R.pair_ignored(c, "docs/x.md", "src/sub/a.py"))
        self.assertTrue(R.pair_expected(c, "src/b.py", "src/a.py"))
        self.assertFalse(R.pair_expected(c, "src/a.py", "src/c.py"))


class SkipTrailers(unittest.TestCase):
    def test_oz025_parse(self):
        msgs = ["fix\n\nGitseismo-Skip: src/a.py, src/b.py\n",
                "x\ngitseismo-skip:docs\\x.md\nGITSEISMO-SKIP :  a.txt ,, b.txt",
                "no trailer here, Gitseismo-Skip: inline is not a trailer", ""]
        self.assertEqual(R.parse_skip_trailers(msgs),
                         {"src/a.py", "src/b.py", "docs/x.md", "a.txt", "b.txt"})
        self.assertEqual(R.parse_skip_trailers([]), set())


class Misses(unittest.TestCase):
    def test_oz025_suppressed_counted_not_lost(self):
        m = base_model()
        raw = R.A.missing_companions(m, cfg(), ["src/a.py"])
        self.assertEqual({x.target for x in raw}, {"src/b.py", "src/c.py"})
        c = cfg(ignore_pairs=[["src/a.py", "src/b.py"]])
        kept, sup = R.filter_misses(raw, c, set())
        self.assertEqual([x.target for x in kept], ["src/c.py"])
        self.assertEqual([x.target for x in sup], ["src/b.py"])
        kept, sup = R.filter_misses(raw, cfg(), {"src/c.py", "src/b.py"})
        self.assertEqual((len(kept), len(sup)), (0, 2))
        self.assertEqual(len(kept) + len(sup), len(raw))

    def test_oz025_review_reports_suppressed(self):
        m = base_model()
        full = R.review_change(m, cfg(), ["src/a.py"])
        res = R.review_change(m, cfg(), ["src/a.py"], skips={"src/b.py"})
        self.assertEqual(len(full["misses"]), 2)
        self.assertEqual([x["target"] for x in res["suppressed"]], ["src/b.py"])
        self.assertEqual(res["suppressed"][0]["suppressed_by"], "skip-trailer")
        self.assertLess(comp(res, "companions")["score"], comp(full, "companions")["score"])
        res2 = R.review_change(m, cfg(ignore_pairs=[["src/a.py", "src/*.py"]]), ["src/a.py"])
        self.assertEqual(len(res2["suppressed"]), 2)
        self.assertEqual(res2["suppressed"][0]["suppressed_by"], "ignore_pairs")
        self.assertEqual(comp(res2, "companions")["score"], 0.0)


class Review(unittest.TestCase):
    def test_oz020_empty_change(self):
        res = R.review_change(base_model(), cfg(), [])
        self.assertEqual((res["score"], res["level"]), (0, "low"))
        self.assertEqual(res["changed"], [])
        json.dumps(res)

    def test_oz020_components_and_weights(self):
        res = R.review_change(base_model(), cfg(), ["src/hot.py"])
        self.assertEqual([c["name"] for c in res["components"]],
                         ["hotspot", "knowledge", "truck_factor", "companions", "breadth", "new_files"])
        self.assertAlmostEqual(sum(c["weight"] for c in res["components"]), 1.0)
        for c in res["components"]:
            self.assertTrue(0 <= c["score"] <= 1 and c["reason"])
        self.assertIn(res["level"], ("low", "medium", "high"))

    def test_oz020_hotspot_monotonic(self):
        m = base_model()
        hot = R.review_change(m, cfg(), ["src/hot.py"])
        cold = R.review_change(m, cfg(), ["src/cold.py"])
        self.assertGreater(comp(hot, "hotspot")["score"], comp(cold, "hotspot")["score"])
        self.assertGreater(hot["score"], cold["score"])
        self.assertEqual([h["path"] for h in hot["touched_hotspots"]], ["src/hot.py"])

    def test_oz020_knowledge_risk_monotonic(self):
        m = base_model()
        lost = R.review_change(m, cfg(), ["lib/x.py"])
        live = R.review_change(m, cfg(), ["src/a.py"], skips={"src/b.py", "src/c.py"})
        self.assertGreater(comp(lost, "knowledge")["score"], comp(live, "knowledge")["score"])
        self.assertEqual(comp(lost, "knowledge")["score"], 1.0)
        self.assertEqual([o["path"] for o in lost["orphaned"]], ["lib/x.py"])

    def test_oz020_truck_factor_monotonic(self):
        m = base_model()
        tf1 = R.review_change(m, cfg(), ["lib/x.py"])  # only "Gone" knows lib/
        tf2 = R.review_change(m, cfg(), ["src/cold.py"])  # Alice and Bob share src/
        self.assertEqual(comp(tf1, "truck_factor")["score"], 1.0)
        self.assertLess(comp(tf2, "truck_factor")["score"], 1.0)

    def test_oz020_companions_monotonic(self):
        m = base_model()
        both = R.review_change(m, cfg(), ["src/a.py", "src/b.py", "src/c.py"])
        one_missing = R.review_change(m, cfg(), ["src/a.py", "src/b.py"])
        two_missing = R.review_change(m, cfg(), ["src/a.py"])
        s = [comp(r, "companions")["score"] for r in (both, one_missing, two_missing)]
        self.assertEqual(s[0], 0.0)
        self.assertLess(s[0], s[1])
        self.assertLess(s[1], s[2])

    def test_oz020_breadth_monotonic(self):
        m = base_model()
        one = R.review_change(m, cfg(), ["src/a.py"])
        many = R.review_change(m, cfg(), ["src/a.py", "lib/x.py", "docs/a.md", "src/b.py"])
        self.assertGreater(comp(many, "breadth")["score"], comp(one, "breadth")["score"])

    def test_oz020_new_files_monotonic(self):
        m = base_model()
        old = R.review_change(m, cfg(), ["src/a.py", "src/b.py"])
        half = R.review_change(m, cfg(), ["src/a.py", "src/new1.py"])
        allnew = R.review_change(m, cfg(), ["src/new1.py", "src/new2.py"])
        s = [comp(r, "new_files")["score"] for r in (old, half, allnew)]
        self.assertEqual(s, [0.0, 0.5, 1.0])

    def test_oz020_ignored_paths_dropped(self):
        res = R.review_change(base_model(), cfg(), ["package-lock.json", "node_modules/x/y.js"])
        self.assertEqual((res["score"], res["changed"]), (0, []))

    def test_oz020_json_serializable(self):
        m = base_model()
        res = R.review_change(m, cfg(ignore_pairs=[["src/a.py", "src/b.py"]]),
                              ["src/a.py", "lib/x.py", "new.py"], author="Alice")
        back = json.loads(json.dumps(res))
        self.assertEqual(back["score"], res["score"])
        self.assertEqual(set(back), {"score", "level", "components", "misses", "suppressed",
                                     "reviewers", "touched_hotspots", "orphaned", "changed"})
        self.assertEqual(R.review_change(m, cfg(), ["src/a.py"]),
                         R.review_change(m, cfg(), ["src/a.py"]))


class WhoKnows(unittest.TestCase):
    def test_oz021_file_and_dir_ranking(self):
        m = base_model()
        rows = R.who_knows(m, cfg(), "docs/a.md")
        self.assertEqual([r["name"] for r in rows], ["Carol", "Alice", "Bob"])
        self.assertAlmostEqual(sum(r["share"] for r in rows), 1.0, places=3)
        d = R.who_knows(m, cfg(), "docs/")
        d2 = R.who_knows(m, cfg(), "docs")
        self.assertEqual(d, d2)
        self.assertEqual(d[0]["name"], "Carol")
        self.assertEqual(d[0]["files"], 3)
        self.assertTrue(all(r["active"] for r in d))

    def test_oz021_inactive_last_and_flagged(self):
        m = base_model()
        m.files["lib/x.py"].authors = {"Gone": 900, "Bob": 100}
        rows = R.who_knows(m, cfg(), "lib/x.py")
        self.assertEqual([r["name"] for r in rows], ["Bob", "Gone"])
        self.assertEqual([r["active"] for r in rows], [True, False])

    def test_oz021_exclude_top_unknown(self):
        m = base_model()
        rows = R.who_knows(m, cfg(), "docs/", top=1, exclude=["carol"])
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0]["name"], "Carol")
        self.assertEqual(R.who_knows(m, cfg(), "nope/"), [])
        self.assertEqual(R.who_knows(m, cfg(), "nope.py"), [])

    def test_oz021_reviewers_exclude_author_and_inactive(self):
        m = base_model()
        m.files["src/a.py"].authors = {"Alice": 60, "Gone": 400, "Bob": 40}
        revs = R.suggest_reviewers(m, cfg(), ["src/a.py"], author="alice")
        names = [r["name"] for r in revs]
        self.assertEqual(names, ["Bob"])
        self.assertNotIn("Gone", names)
        self.assertIn("src/a.py", revs[0]["files"])
        self.assertTrue(revs[0]["reason"])
        allr = R.suggest_reviewers(m, cfg(), ["src/a.py"], top=5)
        self.assertEqual([r["name"] for r in allr], ["Alice", "Bob"])
        self.assertEqual(R.suggest_reviewers(m, cfg(), ["brand/new.py"]), [])

    def test_oz021_review_reviewers_not_author(self):
        res = R.review_change(base_model(), cfg(), ["docs/a.md", "docs/b.md"], author="Carol")
        self.assertTrue(res["reviewers"])
        self.assertNotIn("Carol", [r["name"] for r in res["reviewers"]])


if __name__ == "__main__":
    unittest.main()
