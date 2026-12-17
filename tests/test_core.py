import json
import os
import unittest

from gitseismo import analysis as A
from gitseismo.config import Config, ConfigError, PathFilter, BotFilter, DEFAULT_BOTS, DEFAULT_IGNORE, load_config
from gitseismo.gitlog import FileChange, Commit, canonicalize_renames, parse_log, read_commits, changed_files
from gitseismo.model import Model, build_model, load_model, cache_path, resolve_identities, count_lines

from helpers import RepoTestCase, BASE_TS


def cfg(**kw):
    c = Config()
    c.min_revisions = kw.pop("min_revisions", 3)
    c.min_shared = kw.pop("min_shared", 2)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class ParseTests(RepoTestCase):
    """OZ-001: git log -z parsing, renames, empty repositories."""
    def test_paths_with_spaces_unicode_and_renames(self):
        """OZ-001: paths with spaces unicode and renames."""
        r = self.repo
        r.commit(["dir one/a b.txt", "ünïcødé.py"])
        r.git("mv", "dir one/a b.txt", "dir one/renamed é.txt")
        r.commit(["ünïcødé.py"])
        commits = read_commits(r.path)
        self.assertEqual(len(commits), 2)
        newest = commits[0]
        paths = {f.path for f in newest.files}
        self.assertIn("dir one/renamed é.txt", paths)
        self.assertIn("ünïcødé.py", paths)
        ren = [f for f in newest.files if f.path == "dir one/renamed é.txt"][0]
        self.assertEqual(ren.old_path, "dir one/a b.txt")

    def test_binary_files_are_marked(self):
        """OZ-001: binary files are marked."""
        r = self.repo
        with open(os.path.join(r.path, "img.bin"), "wb") as fh:
            fh.write(b"\x00\x01\x02")
        r.commit(["x.txt"])
        f = {fc.path: fc for fc in read_commits(r.path)[0].files}
        self.assertTrue(f["img.bin"].binary)
        self.assertFalse(f["x.txt"].binary)

    def test_rename_chain_maps_to_newest_name(self):
        """OZ-001: rename chain maps to newest name."""
        commits = [
            Commit("3", "a", "a@x", 3, 0, "", [FileChange("c.py", 1, 0, old_path="b.py")]),
            Commit("2", "a", "a@x", 2, 0, "", [FileChange("b.py", 1, 0, old_path="a.py")]),
            Commit("1", "a", "a@x", 1, 0, "", [FileChange("a.py", 1, 0)]),
        ]
        canonicalize_renames(commits)
        self.assertEqual([c.files[0].path for c in commits], ["c.py", "c.py", "c.py"])

    def test_parse_ignores_garbage(self):
        """OZ-001: parse ignores garbage."""
        self.assertEqual(parse_log(""), [])
        self.assertEqual(parse_log("\x1enot a header\0"), [])

    def test_empty_repository(self):
        """OZ-001: empty repository."""
        self.assertEqual(read_commits(self.repo.path), [])
        m = build_model(self.repo.path, cfg())
        self.assertEqual(m.commits_analyzed, 0)
        self.assertEqual(A.hotspots(m, cfg()), [])
        self.assertEqual(A.truck_factor(m), (0, []))


class FilterTests(unittest.TestCase):
    """OZ-002/OZ-003: ignore patterns and bot filters."""
    def test_default_ignores(self):
        """OZ-002: default build folders are ignored only at the root."""
        f = PathFilter(DEFAULT_IGNORE)
        for p in ["package-lock.json", "web/yarn.lock", "node_modules/a/b.js", "dist/app.js",
                  "a.min.js", "logo.png", "Cargo.lock"]:
            self.assertTrue(f.ignored(p), p)
        # build folders are ignored only at the repository root
        for p in ["x/dist/app.js", "scripts/build/run.py", "src/main.py", "distro/x.py", "lib/lock.py",
                  "pages/[id].tsx"]:
            self.assertFalse(f.ignored(p), p)

    def test_brackets_are_literal(self):
        """OZ-002: brackets are literal."""
        f = PathFilter(["pages/[id].tsx", "/top.txt", "docs/**/gen/*.md"])
        self.assertTrue(f.ignored("pages/[id].tsx"))
        self.assertFalse(f.ignored("pages/i.tsx"))
        self.assertTrue(f.ignored("top.txt"))
        self.assertFalse(f.ignored("sub/top.txt"))
        self.assertTrue(f.ignored("docs/gen/a.md"))
        self.assertTrue(f.ignored("docs/x/y/gen/a.md"))
        self.assertFalse(f.ignored("docs/gen/sub/a.md"))

    def test_bots(self):
        """OZ-003: bots."""
        b = BotFilter(DEFAULT_BOTS)
        self.assertTrue(b.is_bot("dependabot[bot]", "x@y"))
        self.assertTrue(b.is_bot("someapp[bot]", "x@y"))
        self.assertTrue(b.is_bot("Renovate Bot", "x@y"))
        # names ending in b/o/t must not be treated as "[bot]" character classes
        self.assertFalse(b.is_bot("Colin Watson", "c@x"))
        self.assertFalse(b.is_bot("Bob", "bob@x"))
        self.assertFalse(b.is_bot("Robot Wars", "r@x"))


class ConfigTests(RepoTestCase):
    """OZ-002: .gitseismo.json validation."""
    def write_cfg(self, data):
        with open(os.path.join(self.repo.path, ".gitseismo.json"), "w", encoding="utf-8") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))

    def test_valid_config(self):
        """OZ-002: valid config."""
        self.write_cfg({"$schema": "x", "min_revisions": 7, "min_confidence": 1, "extra_ignore": ["gen/**"]})
        c = load_config(self.repo.path)
        self.assertEqual(c.min_revisions, 7)
        self.assertEqual(c.min_confidence, 1.0)
        self.assertIn("gen/**", c.all_ignores)

    def test_invalid_config(self):
        """OZ-002: invalid config."""
        for bad in ['{"release_patterns": ["("]}', '{"nope": 1}', '{"min_revisions": "5"}', '{"min_revisions": true}',
                    '{"extra_ignore": [1]}', "[1,2]", "{broken"]:
            self.write_cfg(bad)
            with self.assertRaises(ConfigError, msg=bad):
                load_config(self.repo.path)


class ModelTests(RepoTestCase):
    """OZ-003..OZ-006: model, hotspots, coupling, ownership."""
    def build(self, **kw):
        return build_model(self.repo.path, cfg(**kw))

    def test_coupling_counts_and_big_commits_excluded(self):
        """OZ-005: coupling counts and big commits excluded."""
        r = self.repo
        for _ in range(4):
            r.commit(["api.py", "client.ts"])
        r.commit(["api.py"])
        # a 40-file sweep must not count for coupling
        r.commit(["api.py", "client.ts"] + [f"f{i}.txt" for i in range(40)])
        m = self.build()
        self.assertEqual(m.pairs[("api.py", "client.ts")], 4)
        self.assertEqual(m.files["api.py"].revisions, 6)
        self.assertEqual(m.files["api.py"].coupling_revisions, 5)
        comps = A.companions_of(m, cfg(min_confidence=0.0), "api.py")
        self.assertEqual(comps[0].target, "client.ts")
        self.assertAlmostEqual(comps[0].confidence, 4 / 5)

    def test_bots_lockfiles_and_deleted_files_are_ignored(self):
        """OZ-003: bots lockfiles and deleted files are ignored."""
        r = self.repo
        r.commit(["a.py", "package-lock.json"])
        r.commit(["a.py", "gone.py"])
        r.commit(["a.py"], author="dependabot[bot]")
        r.git("rm", "-q", "gone.py")
        r.commit([])
        m = self.build()
        self.assertNotIn("package-lock.json", m.files)
        self.assertNotIn("gone.py", m.files)
        self.assertEqual(m.files["a.py"].revisions, 2)
        self.assertEqual(m.commits_skipped_bots, 1)
        self.assertNotIn("dependabot[bot]", m.authors)

    def test_renamed_file_keeps_history(self):
        """OZ-001: renamed file keeps history."""
        r = self.repo
        for _ in range(3):
            r.commit(["old.py", "partner.py"])
        r.git("mv", "old.py", "new.py")
        r.commit(["new.py", "partner.py"])
        m = self.build()
        self.assertNotIn("old.py", m.files)
        self.assertEqual(m.files["new.py"].revisions, 4)
        self.assertEqual(m.pairs[("new.py", "partner.py")], 4)

    def test_hotspots_prefer_big_and_busy(self):
        """OZ-004: hotspots prefer big and busy."""
        r = self.repo
        r.commit(["big.py"], lines=300)
        for _ in range(10):
            r.commit(["big.py", "small.py"])
        r.commit(["quiet.py"], lines=300)
        hs = A.hotspots(self.build(), cfg())
        self.assertEqual(hs[0].path, "big.py")
        self.assertAlmostEqual(hs[0].score, 1.0)
        self.assertTrue(all(0 <= h.score <= 1 for h in hs))

    def test_truck_factor_and_knowledge_risk(self):
        """OZ-006: truck factor and knowledge risk."""
        r = self.repo
        # Alice wrote everything long ago and left; Bob is active on one file
        for i in range(4):
            r.commit([f"core/m{i}.py"], author="Alice", days=0 + i, lines=50)
        r.commit(["core/m0.py"], author="Bob", days=400, lines=2)
        r.commit(["other.py"], author="Bob", days=401)
        m = self.build()
        tf, people = A.truck_factor(m)
        self.assertEqual(tf, 1)
        self.assertEqual(people, ["Alice"])
        orphans = {o.path for o in A.knowledge_risk(m, cfg())}
        # Bob's 2 lines in m0.py are under the 20% "knows it" bar, so m0.py is orphaned too
        self.assertEqual(orphans, {"core/m0.py", "core/m1.py", "core/m2.py", "core/m3.py"})

    def test_truck_factor_two_people(self):
        """OZ-006: truck factor two people."""
        r = self.repo
        for i in range(4):
            r.commit([f"a{i}.py"], author="Alice")
            r.commit([f"a{i}.py"], author="Bob")
        tf, _ = A.truck_factor(self.build())
        self.assertEqual(tf, 2)

    def test_identity_merging(self):
        """OZ-003: identity merging."""
        r = self.repo
        r.commit(["a.py"], author="TJ Smith", email="tj@corp.io")
        r.commit(["a.py"], author="Tj Smith", email="other@corp.io")
        r.commit(["a.py"], author="tjs", email="tj@corp.io")
        r.commit(["a.py"], author="Someone", email="noreply@github.com")
        r.commit(["a.py"], author="Another", email="noreply@github.com")
        m = self.build()
        self.assertEqual(set(m.authors), {"TJ Smith", "Someone", "Another"})
        self.assertEqual(m.authors["TJ Smith"].commits, 3)

    def test_missing_companions(self):
        """OZ-005: missing companions."""
        r = self.repo
        for _ in range(12):
            r.commit(["schema.sql", "models.py"])
        for _ in range(3):
            r.commit(["readme.md", "models.py"])
        m = self.build()
        c = cfg()
        misses = A.missing_companions(m, c, ["schema.sql"])
        self.assertEqual([x.target for x in misses], ["models.py"])
        self.assertGreaterEqual(misses[0].lower, c.fail_confidence)
        self.assertEqual(A.missing_companions(m, c, ["schema.sql", "models.py"]), [])
        # models.py -> schema.sql is 12/15: reported but below the 0.7 fail bar
        m2 = A.missing_companions(m, c, ["models.py"])
        self.assertEqual(m2[0].target, "schema.sql")
        self.assertLess(m2[0].lower, c.fail_confidence)

    def test_release_commits_do_not_count_as_coupling(self):
        """OZ-005: release commits do not count as coupling."""
        r = self.repo
        for i in range(6):
            r.commit(["pkg-a/package.json", "pkg-b/package.json"], msg=f"release: v1.0.{i}")
        r.commit(["pkg-a/package.json", "pkg-b/package.json"], msg="feat: share config")
        m = self.build()
        self.assertEqual(m.pairs[("pkg-a/package.json", "pkg-b/package.json")], 1)
        self.assertEqual(m.files["pkg-a/package.json"].revisions, 7)

    def test_wilson(self):
        """OZ-005: wilson."""
        self.assertAlmostEqual(A.wilson_lower(0, 0), 0.0)
        self.assertLess(A.wilson_lower(3, 3), A.wilson_lower(40, 44))
        self.assertLess(A.wilson_lower(40, 44), 40 / 44)

    def test_count_lines(self):
        """OZ-003: count lines."""
        p = os.path.join(self.repo.path, "x.txt")
        for data, n in [(b"", 0), (b"a", 1), (b"a\n", 1), (b"a\nb", 2), (b"\0bin\n", 0)]:
            with open(p, "wb") as fh:
                fh.write(data)
            self.assertEqual(count_lines(p), n, data)


class CacheTests(RepoTestCase):
    """OZ-003: model cache."""
    def test_cache_roundtrip_and_invalidation(self):
        """OZ-003: cache roundtrip and invalidation."""
        r = self.repo
        for _ in range(3):
            r.commit(["a.py", "b.py"])
        c = cfg()
        m1 = load_model(r.path, c)
        path = cache_path(r.path, c)
        self.assertTrue(os.path.isfile(path))
        m2 = load_model(r.path, c)
        self.assertEqual(m1.to_json(), m2.to_json())
        r.commit(["a.py"])
        self.assertNotEqual(cache_path(r.path, c), path)
        m3 = load_model(r.path, c)
        self.assertEqual(m3.files["a.py"].revisions, 4)

    def test_corrupt_cache_is_rebuilt(self):
        """OZ-003: corrupt cache is rebuilt."""
        r = self.repo
        r.commit(["a.py"])
        c = cfg()
        path = cache_path(r.path, c)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write("{not json")
        self.assertEqual(load_model(r.path, c).files["a.py"].revisions, 1)

    def test_json_roundtrip(self):
        """OZ-003: json roundtrip."""
        r = self.repo
        for _ in range(3):
            r.commit(["a.py", "b é.py"], author="Ünal")
        m = build_model(r.path, cfg())
        again = Model.from_json(json.loads(json.dumps(m.to_json())))
        self.assertEqual(again.to_json(), m.to_json())


class ChangedFilesTests(RepoTestCase):
    """OZ-001: changed_files modes."""
    def test_changed_files_modes(self):
        """OZ-001: changed files modes."""
        r = self.repo
        r.commit(["a.py", "b.py"])
        r.git("branch", "base")
        r.commit(["c.py"])
        r.write("a.py", "x\n")
        r.write("new.py", "x\n")
        r.write("staged.py", "x\n")
        r.git("add", "staged.py")
        self.assertEqual(sorted(changed_files(r.path)), ["a.py", "new.py", "staged.py"])
        self.assertEqual(changed_files(r.path, staged=True), ["staged.py"])
        self.assertEqual(sorted(changed_files(r.path, base="base")),
                         ["a.py", "c.py", "new.py", "staged.py"])


class IdentityUnitTests(unittest.TestCase):
    """OZ-003: identity merging."""
    def test_generic_emails_do_not_merge(self):
        """OZ-003: generic emails do not merge."""
        cs = [Commit("1", "A", "you@example.com", 1, 0, ""), Commit("2", "B", "you@example.com", 2, 0, "")]
        m = resolve_identities(cs)
        self.assertEqual(m, {"A": "A", "B": "B"})


if __name__ == "__main__":
    unittest.main()
