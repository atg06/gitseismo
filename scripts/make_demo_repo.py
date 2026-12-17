"""Create a realistic demo repository with invented people and history.

    python scripts/make_demo_repo.py /tmp/acme-shop
    gitseismo -C /tmp/acme-shop report --open

Everything is fictional and deterministic (fixed random seed), so the demo
looks the same on every machine. Used for the README screenshots and docs.
"""

import os
import random
import subprocess
import sys

START = 1_703_030_400  # 2023-12-20, so the history ends in late 2026
DAY = 86400

PEOPLE = {
    # name: (email, first_day, last_day, areas they work on)
    "Mira Kaya": ("mira@acme.test", 0, 1080, ["api", "models", "migrations", "tests"]),
    "Jonas Weber": ("jonas@acme.test", 0, 520, ["billing", "models", "tests"]),  # left after ~1.5 years
    "Lena Ortiz": ("lena@acme.test", 60, 1080, ["web", "i18n", "tests"]),
    "Arjun Rao": ("arjun@acme.test", 200, 1080, ["api", "web", "docs"]),
    "Sofia Rossi": ("sofia@acme.test", 0, 300, ["search", "docs"]),  # left early
    "Kenji Sato": ("kenji@acme.test", 400, 1080, ["billing", "tests"]),
    "Emre Demir": ("emre@acme.test", 700, 1080, ["api", "i18n", "ops"]),
    "Nora Lind": ("nora@acme.test", 30, 1080, ["ops", "docs"]),
}

# Change "recipes": each is a set of files that tend to change together.
RECIPES = {
    "api": [["src/api/orders.py", "src/models/order.py", "tests/api/test_orders.py"],
            ["src/api/users.py", "tests/api/test_users.py"],
            ["src/api/orders.py", "docs/api.md"],
            ["src/api/router.py", "src/api/orders.py", "src/api/users.py"]],
    "models": [["src/models/order.py", "migrations/versions.sql", "src/api/orders.py"],
               ["src/models/user.py", "migrations/versions.sql"],
               ["src/models/order.py", "tests/models/test_order.py"]],
    "migrations": [["migrations/versions.sql", "src/models/order.py"]],
    "billing": [["src/billing/invoice.py", "src/billing/tax.py", "tests/billing/test_invoice.py"],
                ["src/billing/tax.py", "src/billing/rates.json"],
                ["src/billing/invoice.py", "templates/invoice.html"]],
    "web": [["web/src/checkout.tsx", "web/src/api-client.ts"],
            ["web/src/api-client.ts", "src/api/orders.py"],
            ["web/src/cart.tsx", "web/src/checkout.tsx", "web/src/styles.css"]],
    "i18n": [["web/locales/en.json", "web/locales/tr.json", "web/locales/de.json"],
             ["web/src/checkout.tsx", "web/locales/en.json", "web/locales/tr.json", "web/locales/de.json"]],
    "search": [["src/search/index.py", "src/search/query.py"],
               ["src/search/index.py", "config/search.yaml"]],
    "docs": [["docs/api.md"], ["README.md"], ["docs/setup.md", "config/settings.yaml"]],
    "tests": [["tests/conftest.py"], ["tests/api/test_orders.py"]],
    "ops": [["deploy/Dockerfile", ".github/workflows/ci.yml"], ["config/settings.yaml", "deploy/Dockerfile"]],
}


def git(repo, *args, env=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    subprocess.run(["git", *args], cwd=repo, env=e, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def touch(repo, rel, rnd, lines):
    path = os.path.join(repo, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existing = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            existing = fh.read().splitlines()
    # replace a few lines, append some: realistic churn that also grows files
    for _ in range(min(len(existing), rnd.randint(0, lines))):
        existing[rnd.randrange(len(existing))] = f"# edit {rnd.random():.6f}"
    existing += [f"line {len(existing) + i} {rnd.random():.6f}" for i in range(rnd.randint(1, lines))]
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(existing) + "\n")


def main(repo):
    rnd = random.Random(7)
    if os.path.exists(os.path.join(repo, ".git")):
        sys.exit(f"{repo} already contains a git repository")
    os.makedirs(repo, exist_ok=True)
    git(repo, "init", "-q")
    git(repo, "config", "commit.gpgsign", "false")
    size = {"src/api/orders.py": 40, "src/models/order.py": 30, "src/billing/invoice.py": 35,
            "web/src/checkout.tsx": 30, "src/search/index.py": 25}
    commits = 0
    for day in range(0, 1081):
        ts_base = START + day * DAY
        weekday = (day + 2) % 7  # 2023-12-20 was a Wednesday
        for name, (email, first, last, areas) in PEOPLE.items():
            if not first <= day <= last:
                continue
            chance = 0.22 if weekday < 5 else 0.03
            if rnd.random() > chance:
                continue
            area = rnd.choice(areas)
            files = list(rnd.choice(RECIPES[area]))
            if rnd.random() < 0.15:  # sometimes people forget a companion
                files = files[:-1] or files
            if rnd.random() < 0.1:
                files.append(rnd.choice(["README.md", "docs/setup.md", "tests/conftest.py"]))
            for f in dict.fromkeys(files):
                touch(repo, f, rnd, size.get(f, 12))
            hour = rnd.choice([9, 10, 11, 13, 14, 15, 16, 17, 21, 22])
            ts = ts_base + hour * 3600 + rnd.randint(0, 3599)
            env = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                   "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email,
                   "GIT_AUTHOR_DATE": f"@{ts} +0300", "GIT_COMMITTER_DATE": f"@{ts} +0300"}
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "--allow-empty", "-m", f"{area}: change {commits}", env=env)
            commits += 1
        if day % 90 == 89:  # quarterly release chore by a bot
            touch(repo, "CHANGELOG.md", rnd, 6)
            env = {"GIT_AUTHOR_NAME": "release-bot[bot]", "GIT_AUTHOR_EMAIL": "bot@acme.test",
                   "GIT_COMMITTER_NAME": "release-bot[bot]", "GIT_COMMITTER_EMAIL": "bot@acme.test",
                   "GIT_AUTHOR_DATE": f"@{ts_base + 3600 * 18} +0000",
                   "GIT_COMMITTER_DATE": f"@{ts_base + 3600 * 18} +0000"}
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", f"release: v1.{day // 90}.0", env=env)
            commits += 1
    print(f"created {repo} with {commits} commits")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "acme-shop")
