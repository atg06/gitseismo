import io
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

BASE_TS = 1_700_000_000  # 2023-11-14


def rmtree_force(path):
    def onerror(func, p, _exc):  # git objects are read-only on Windows
        try:
            os.chmod(p, 0o700)
            func(p)
        except OSError:
            pass
    shutil.rmtree(path, onerror=onerror)


def run_cli(*argv, stdin=None):
    """Run ``gitseismo.cli.main`` in-process; returns (exit code, stdout, stderr)."""
    from gitseismo.cli import main
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        if stdin is not None:
            with mock.patch("sys.stdin", io.StringIO(stdin)):
                code = main(list(argv))
        else:
            code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


def run_cli_bytes(*argv, stdin_bytes=b""):
    """Like run_cli, but stdin is a real byte stream (``sys.stdin.buffer``), as Claude Code sends it."""
    from gitseismo.cli import main
    out, err = io.StringIO(), io.StringIO()
    fake = io.TextIOWrapper(io.BytesIO(stdin_bytes), encoding="latin-1")  # a "wrong" text codec on purpose
    with redirect_stdout(out), redirect_stderr(err):
        with mock.patch("sys.stdin", fake):
            code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


def coupled_repo(repo, n=12):
    for _ in range(n):
        repo.commit(["src/schema.sql", "src/models.py"])
    for _ in range(3):
        repo.commit(["README.md"], author="Bob")


class Repo:
    """A throwaway git repository with fully controlled authors and dates."""

    def __init__(self, prefix="gitseismo-test-"):
        self.path = tempfile.mkdtemp(prefix=prefix)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@test.dev")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.autocrlf", "false")
        self.n = 0

    def git(self, *args, env=None, check=True):
        e = dict(os.environ)
        e.pop("GIT_DIR", None)
        e.pop("GIT_WORK_TREE", None)
        if env:
            e.update(env)
        return subprocess.run(["git", *args], cwd=self.path, env=e, check=check,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def write(self, rel, text):
        full = os.path.join(self.path, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(text)

    def commit(self, files, author="Alice", email=None, days=None, msg=None, lines=1):
        """Append ``lines`` lines to each file and commit."""
        self.n += 1
        for f in files:
            self.write(f, "".join(f"line {self.n}-{i}\n" for i in range(lines)))
        self.git("add", "-A")
        ts = BASE_TS + (self.n if days is None else int(days * 86400))
        email = email or f"{author.lower().replace(' ', '.')}@example.org"
        env = {
            "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": author, "GIT_COMMITTER_EMAIL": email,
            "GIT_AUTHOR_DATE": f"@{ts} +0000", "GIT_COMMITTER_DATE": f"@{ts} +0000",
        }
        self.git("commit", "-q", "--allow-empty", "-m", msg or f"c{self.n}", env=env)

    def cleanup(self):
        rmtree_force(self.path)


class RepoTestCase(unittest.TestCase):
    def setUp(self):
        self.repo = Repo()
        self.addCleanup(self.repo.cleanup)
