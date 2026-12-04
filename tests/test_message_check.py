# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The session's commit message check, run against real repositories.

Each test builds a repository with a base commit and a chain on top,
then runs ``scripts/message_check.py`` from inside it as a session
would, and reads its exit status and output.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from importlib import import_module
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
clean_git_env = import_module("git_env").clean_git_env
policy = import_module("proposal_policy")

CHECK = SCRIPTS / "message_check.py"
PUBLISHED_SIGN_OFF = (
    "Signed-off-by: lf-releng-code-monkey-bot[bot] "
    "<123456789+lf-releng-code-monkey-bot[bot]@users.noreply.github.com>"
)
SIGN_OFF = "Signed-off-by: Code Monkey <code-monkey@example.invalid>"
IDENTITY = policy.Identity(
    coauthor="Copilot <223556219+Copilot@users.noreply.github.com>",
    bot_login="code-monkey[bot]",
    bot_email="1+code-monkey[bot]@users.noreply.github.com",
)


def environment() -> dict[str, str]:
    """git with no user configuration and a fixed identity."""
    return {
        **clean_git_env(),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Code Monkey",
        "GIT_AUTHOR_EMAIL": "code-monkey@example.invalid",
        "GIT_COMMITTER_NAME": "Code Monkey",
        "GIT_COMMITTER_EMAIL": "code-monkey@example.invalid",
    }


class Repository:
    """A repository with one base commit, optionally carrying a .gitlint."""

    def __init__(self, root: Path, gitlint: str | None = None) -> None:
        """Create the base commit; the chain starts from it."""
        self.root = root
        self.git("init", "-q", "-b", "main")
        (root / "README.md").write_text("# Repo\n", encoding="utf-8")
        if gitlint is not None:
            (root / ".gitlint").write_text(gitlint, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Chore: Initial commit")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str, message: str | None = None) -> str:
        """Run git in the repository, failing loudly."""
        proc = subprocess.run(
            ["git", "-C", str(self.root), *args],
            input=message,
            env=environment(),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
        return proc.stdout

    def commit(self, message: str) -> str:
        """Commit ``message`` verbatim; return the short SHA."""
        self.git(
            "commit",
            "-q",
            "--allow-empty",
            "--cleanup=verbatim",
            "-F",
            "-",
            message=message,
        )
        return self.git("rev-parse", "--short=7", "HEAD").strip()


def run_check(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the check as a session would: from inside the checkout."""
    return subprocess.run(
        [sys.executable, str(CHECK), *args],
        cwd=cwd,
        env=environment(),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


class MessageCheckTest(unittest.TestCase):
    """``message_check.py <base>`` reports what the publisher would reject."""

    def setUp(self) -> None:
        """A scratch directory per test."""
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)

    def repository(self, gitlint: str | None = None, name: str = "repo") -> Repository:
        """A fresh repository under the scratch directory."""
        path = self.root / name
        path.mkdir()
        return Repository(path, gitlint)

    @unittest.expectedFailure  # message check: next commit.
    def test_clean_chain(self) -> None:
        """Three good commits: exit 0 and nothing printed."""
        repo = self.repository()
        for n in range(3):
            repo.commit(f"Fix: Change {n}\n\nWhy it matters.\n\n{SIGN_OFF}\n")
        proc = run_check(repo.root, repo.base)
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))

    @unittest.expectedFailure  # message check: next commit.
    def test_long_body_line_names_its_commit(self) -> None:
        """A 73-character line in the second commit names that commit alone."""
        repo = self.repository()
        first = repo.commit(f"Fix: First\n\nShort.\n\n{SIGN_OFF}\n")
        second = repo.commit(f"Fix: Second\n\n{'y' * 73}\n\n{SIGN_OFF}\n")
        third = repo.commit(f"Fix: Third\n\nShort.\n\n{SIGN_OFF}\n")
        proc = run_check(repo.root, repo.base)
        self.assertEqual(proc.returncode, 1)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(second, lines[0])
        self.assertIn("Fix: Second", lines[0])
        self.assertIn("exceeds 72", lines[0])
        self.assertNotIn(first, proc.stdout)
        self.assertNotIn(third, proc.stdout)

    @unittest.expectedFailure  # message check: next commit.
    def test_url_line_passes(self) -> None:
        """A long line that holds a URL is exempt."""
        repo = self.repository()
        url = "See https://example.org/" + "a" * 80
        repo.commit(f"Fix: Link\n\n{url}\n\n{SIGN_OFF}\n")
        self.assertEqual(run_check(repo.root, repo.base).returncode, 0)

    @unittest.expectedFailure  # message check: next commit.
    def test_subject_limit_follows_the_base(self) -> None:
        """The limit is the base's .gitlint, or 50 where there is none."""
        for gitlint, limit in (
            ("[title-max-length]\nline-length=60\n", 60),
            (None, 50),
        ):
            with self.subTest(limit=limit):
                repo = self.repository(gitlint, name=f"limit-{limit}")
                subject = "Fix: " + "X" * (limit - 5)
                repo.commit(f"{subject}\n\n{SIGN_OFF}\n")
                self.assertEqual(run_check(repo.root, repo.base).returncode, 0)
                short = repo.commit(f"{subject}Y\n\n{SIGN_OFF}\n")
                proc = run_check(repo.root, repo.base)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(short, proc.stdout)
                self.assertIn(f"exceeds {limit}", proc.stdout)

    @unittest.expectedFailure  # message check: next commit.
    def test_lower_case_type(self) -> None:
        """A subject rule, not the wrap rule alone: the check is the publisher's."""
        repo = self.repository()
        short = repo.commit(f"fix: lower case type\n\n{SIGN_OFF}\n")
        proc = run_check(repo.root, repo.base)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(short, proc.stdout)
        self.assertIn("capitalised", proc.stdout)

    @unittest.expectedFailure  # message check: next commit.
    def test_long_line_beside_a_long_sign_off(self) -> None:
        """The case gitlint misses: its trailer exemption waives the whole body."""
        repo = self.repository()
        short = repo.commit(
            f"Fix: Amended\n\n{'y' * 92}\n\n{SIGN_OFF}\n{PUBLISHED_SIGN_OFF}\n"
        )
        proc = run_check(repo.root, repo.base)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(short, proc.stdout)

    @unittest.expectedFailure  # message check: next commit.
    def test_cannot_run(self) -> None:
        """An unknown base, or no repository at all: exit 2."""
        repo = self.repository()
        outside = self.root / "outside"
        outside.mkdir()
        for cwd, base in (
            (repo.root, "0" * 40),
            (repo.root, "nope"),
            (outside, "HEAD"),
        ):
            with self.subTest(cwd=cwd.name, base=base):
                proc = run_check(cwd, base)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("message_check: cannot run", proc.stderr)

    @unittest.expectedFailure  # message check: next commit.
    def test_verdicts_match_the_publisher(self) -> None:
        """Over a table of messages, a finding is exactly a publisher rejection."""
        messages = [
            "Fix: Plain\n",
            f"Fix: With body\n\nWhy.\n\n{SIGN_OFF}\n",
            "Fix: Glued\nbody right away\n",
            "Fix: Ends with a stop.\n",
            "Bugfix: Unknown type\n",
            f"Fix: Wrapped\n\n{'y' * 72}\n",
            f"Fix: Over\n\n{'y' * 73}\n",
            f"Fix: Stranded\n\n{PUBLISHED_SIGN_OFF}\n\nMore text.\n",
            f"Fix: Conflict\n\nWhy.\n\n{PUBLISHED_SIGN_OFF}\n# Conflicts:\n#\ta/b.py\n",
            "Feat(x)!: Breaking change\n\nNote: kept\n",
        ]
        repo = self.repository()
        expected: set[str] = set()
        for message in messages:
            short = repo.commit(message)
            try:
                policy.compose_message(message, IDENTITY, policy.DEFAULT_TITLE_LIMIT)
            except policy.Rejection:
                expected.add(short)
        self.assertTrue(expected)
        self.assertLess(len(expected), len(messages))
        proc = run_check(repo.root, repo.base)
        reported = {line.split()[0] for line in proc.stdout.splitlines()}
        self.assertEqual(reported, expected)
        self.assertEqual(proc.returncode, 1)


if __name__ == "__main__":
    unittest.main()
