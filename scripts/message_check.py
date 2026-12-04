# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Apply the publisher's commit message rules to a session's chain.

Run from inside a checkout, against the base the chain sits on::

    python3 message_check.py <base>

Each commit in ``<base>..HEAD``, oldest first, goes through what the
publisher's offline check applies to a message: UTF-8, then
``compose_message`` with the subject limit the base's ``.gitlint``
sets. The rules are the publisher's own functions, so a rule added
there reaches a session with no edit here. One line per finding;
exit 0 with none, 1 with any, 2 when the check cannot run. It reads
the local repository and nothing else.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import cast

import proposal_policy as policy
from git_bounded import git
from proposal_check import gitlint_text
from proposal_policy import Identity, PublishError, Rejection

# Composition needs an identity; the verdict never depends on it.
IDENTITY = Identity(
    coauthor="Copilot <223556219+Copilot@users.noreply.github.com>",
    bot_login="code-monkey[bot]",
    bot_email="code-monkey[bot]@users.noreply.github.com",
)


def finding(workdir: Path, sha: str, limit: int) -> str | None:
    """The publisher's reason to reject one commit's message, or None."""
    try:
        raw = cast(
            "bytes",
            git(
                workdir,
                "log",
                "-1",
                "--format=%B",
                sha,
                binary=True,
                limit=policy.MAX_MESSAGE_BYTES,
            ),
        )
        try:
            message = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Rejection("commit message is not valid UTF-8") from exc
        policy.compose_message(message, IDENTITY, limit)
    except Rejection as exc:
        subject = str(git(workdir, "log", "-1", "--format=%s", sha)).strip()
        return f"{sha[:7]} {subject}: {exc}"
    return None


def findings(workdir: Path, base: str) -> list[str]:
    """Every finding in ``base..HEAD``; PublishError when the check cannot run."""
    resolved = str(
        git(workdir, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    ).strip()
    limit = policy.parse_title_limit(gitlint_text(workdir, resolved))
    listing = str(git(workdir, "rev-list", "--reverse", f"{resolved}..HEAD"))
    reasons = (finding(workdir, sha, limit) for sha in listing.split())
    return [reason for reason in reasons if reason is not None]


def main(argv: list[str] | None = None) -> int:
    """Print each finding; exit 0, 1, or 2 when the check cannot run."""
    parser = argparse.ArgumentParser(
        description="Apply the publisher's commit message rules to base..HEAD."
    )
    parser.add_argument("base", help="the commit the chain sits on")
    args = parser.parse_args(argv)
    try:
        found = findings(Path.cwd(), args.base)
    except PublishError as exc:
        print(f"message_check: cannot run: {exc}", file=sys.stderr)
        return 2
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
