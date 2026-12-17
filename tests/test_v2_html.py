"""OZ-026: report v2 (trend, function detail, people, review, CSV, security)."""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

from gitseismo import html as H
from gitseismo.config import Config
from gitseismo.model import load_model

from helpers import Repo

CHROME = "/usr/bin/google-chrome"
try:
    from playwright.sync_api import sync_playwright
    HAVE_PW = os.path.exists(CHROME)
except Exception:  # noqa: BLE001
    HAVE_PW = False

HOSTILE_DIR = "</script><img src=x onerror=alert(1)>"
HOSTILE_FILE = HOSTILE_DIR + "/a.py"
CMD_AUTHOR = "=cmd|' /C calc'!A0"


def build_repo():
    r = Repo()
    for i in range(40):
        author = CMD_AUTHOR if i % 4 == 0 else ("Bob" if i % 2 else "Alice")
        r.commit(["src/core.py", "src/util.py"], author=author, days=i * 20)
        if i % 3 == 0:
            r.commit([HOSTILE_FILE], author='x" onerror="alert(2)', days=i * 20 + 1)
    r.write("src/core.py", "def late():\n    return 1\n")  # uncommitted change
    return r


def embedded_json(text):
    m = re.search(r'<script id="gitseismo-data" type="application/json">(.*?)</script>', text, re.S)
    return m.group(1)


class ReportDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = build_repo()
        cls.cfg = Config()
        cls.model = load_model(cls.repo.path, cls.cfg, use_cache=False)
        cls.data = H.report_data(cls.model, cls.cfg)
        cls.html = H.render_html(cls.model, cls.cfg)

    @classmethod
    def tearDownClass(cls):
        cls.repo.cleanup()

    def test_trend(self):
        t = self.data["trend"]
        self.assertTrue(t["available"])
        self.assertGreaterEqual(len(t["snapshots"]), 2)
        self.assertIn("truck_factor", t["snapshots"][0])
        self.assertIn("hotspot_top", t["snapshots"][-1])
        self.assertIn(t["summary"]["truck_factor"]["trend"], ("improving", "worsening", "stable"))

    def test_trend_unavailable_without_git(self):
        import copy
        m = copy.copy(self.model)
        m.root = "/nonexistent-gitseismo-dir"
        t = H.report_data(m, self.cfg)["trend"]
        self.assertFalse(t["available"])
        self.assertTrue(t["reason"])

    def test_functions(self):
        fn = self.data["functions"]["src/core.py"]
        self.assertEqual(fn["lang"], "python")
        self.assertTrue(fn["cx"]["lines"] > 0)
        self.assertLessEqual(len(self.data["functions"]), H.FUNC_FILES)
        self.assertEqual(self.data["fn_meta"]["skipped"], 0)

    def test_function_budget_skips(self):
        old = H.FUNC_BUDGET
        H.FUNC_BUDGET = 0.0
        try:
            d = H.report_data(self.model, self.cfg)
        finally:
            H.FUNC_BUDGET = old
        self.assertEqual(d["functions"], {})
        self.assertGreater(d["fn_meta"]["skipped"], 0)

    def test_people(self):
        p = {x["name"]: x for x in self.data["people"]}
        self.assertIn("Alice", p)
        for k in ("act", "kf", "kl", "kt", "ka", "first", "last"):
            self.assertIn(k, p["Alice"])
        self.assertGreater(p["Alice"]["kf"], 0)

    def test_review_present_then_hidden(self):
        r = self.data["review"]
        self.assertIsNotNone(r)
        self.assertIn("src/core.py", r["changed"])
        self.assertEqual(len(r["comps"]), 6)
        self.assertTrue(0 <= r["score"] <= 100)
        self.repo.git("add", "-A")
        self.repo.git("commit", "-q", "-m", "done")
        self.assertIsNone(H.report_data(self.model, self.cfg)["review"])

    def test_hostile_names_cannot_break_out(self):
        blob = embedded_json(self.html)
        self.assertNotIn("</", blob)
        self.assertNotIn("<img", blob)
        self.assertEqual(self.html.lower().count("</script>"), 2)  # data + app script only
        data = json.loads(blob)  # decodes back to the exact hostile strings
        self.assertIn(HOSTILE_FILE, [f["p"] for f in data["files"]])
        self.assertIn(CMD_AUTHOR, [p["name"] for p in data["people"]])
        self.assertIn('x" onerror="alert(2)', [p["name"] for p in data["people"]])

    def test_new_text_is_escaped_in_template(self):
        # every dynamic value in the new UI goes through esc()/who(); no raw innerHTML of data fields
        for needle in ("esc(fd.lang)", "esc(f[0])", "esc(v.reason)", "esc(c[3])", "esc(p)"):
            self.assertIn(needle, H.TEMPLATE)
        self.assertNotIn("http://", H.TEMPLATE.replace("http://www.w3.org", ""))
        self.assertNotRegex(H.TEMPLATE, r"fetch\(|XMLHttpRequest|src=\"http")

    def test_expected_flag_optional(self):
        self.assertTrue(all("ex" not in p for p in self.data["pairs"]))


@unittest.skipUnless(HAVE_PW, "playwright/chrome not available")
class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = build_repo()
        cfg = Config()
        model = load_model(cls.repo.path, cfg, use_cache=False)
        # A unique file inside the repo's own temp dir's sibling-free space: a fixed name in the shared
        # temp folder let parallel runs delete each other's report (flaky "file not found" in goto).
        fd, cls.path = tempfile.mkstemp(prefix="gitseismo-v2-test-report-", suffix=".html")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(H.render_html(model, cfg))
        cls.path = os.path.realpath(cls.path)

    @classmethod
    def tearDownClass(cls):
        cls.repo.cleanup()
        try:
            os.unlink(cls.path)
        except OSError:
            pass

    def test_all_tabs_no_errors_and_csv(self):
        with sync_playwright() as p:
            b = p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
            ctx = b.new_context(accept_downloads=True, viewport={"width": 1300, "height": 900})
            pg = ctx.new_page()
            errs, ext = [], []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
            pg.on("request", lambda r: ext.append(r.url) if not r.url.startswith(("file:", "data:", "blob:")) else None)
            pg.goto(pathlib.Path(self.path).as_uri())
            pg.wait_for_selector("#s-overview.on")
            for tab in ("overview", "hotspots", "coupling", "knowledge", "people", "trend", "activity", "method"):
                pg.click(f'nav button[data-id="{tab}"]')
                self.assertTrue(pg.is_visible(f"#s-{tab}"), tab)
            pg.click('nav button[data-id="trend"]')
            pg.click(".chart .pt >> nth=1")
            self.assertTrue(pg.is_visible("#tr-hot table"))
            pg.click('nav button[data-id="overview"]')
            self.assertTrue(pg.is_visible("#review"))
            pg.click('nav button[data-id="people"]')
            pg.click("#people-table .who >> nth=0")
            self.assertTrue(pg.is_visible("#drawer.on"))
            pg.keyboard.press("Escape")
            for tab, sel in (("hotspots", "#hot-table"), ("coupling", "#pair-table"),
                             ("knowledge", "#area-table"), ("knowledge", "#orph-table")):
                pg.click(f'nav button[data-id="{tab}"]')
                with pg.expect_download() as dl:
                    pg.click(f"{sel} button.csv")
                self.assertTrue(dl.value.suggested_filename.endswith(".csv"))
            # escaping rules of the CSV writer
            out = pg.evaluate("""() => [csvCell('a,b'), csvCell('say "hi"'), csvCell('x\\ny'), csvCell("=cmd|x"),
                csvCell("+1"), csvCell("-1+1"), csvCell("@sum"), csvCell(-5), csvCell("plain")]""")
            self.assertEqual(out, ['"a,b"', '"say ""hi"""', '"x\ny"', "'=cmd|x", "'+1", "'-1+1", "'@sum", "-5", "plain"])
            b.close()
        self.assertEqual(errs, [])
        self.assertEqual(ext, [])


if __name__ == "__main__":
    unittest.main()
