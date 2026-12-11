# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Bounded review-attempt markers are read only from bot comments."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import UTC
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
attempts = import_module("review_attempts")

REPO = "org/repo"
HEAD = "a" * 40
BOT = "code-monkey[bot]"


def comment(
    comment_id: int,
    *,
    login: str = BOT,
    head: str = HEAD,
    source: str = "publish",
    status: str = "pending",
    created: str = "2026-12-11T12:00:00Z",
) -> dict[str, object]:
    """A pull request comment containing one marker."""
    return {
        "id": comment_id,
        "user": {"login": login},
        "created_at": created,
        "body": (
            f"<!-- code-monkey review-requested head={head} attempt=1 "
            f"source={source} status={status} -->"
        ),
    }


class HistoryTest(unittest.TestCase):
    """Only whole, bot-authored markers for the selected head count."""

    def test_history_ignores_other_authors_and_heads(self) -> None:
        """Public comment text cannot forge a request marker."""
        with patch.object(
            attempts.reads,
            "api_page",
            return_value=[
                comment(1),
                comment(2, login="alice"),
                comment(3, head="b" * 40),
                {**comment(4), "body": "quoted <!-- code-monkey review-requested -->"},
            ],
        ):
            result = attempts.history(REPO, 41, BOT, HEAD)
        self.assertEqual(len(result.attempts), 1)
        self.assertEqual(result.latest.status, "pending")

    def test_pending_marker_expires_after_the_review_wait(self) -> None:
        """Only a recent accepted request suppresses another attempt."""
        from datetime import datetime

        marker = attempts.History(
            (
                attempts.Attempt(
                    1,
                    HEAD,
                    1,
                    "publish",
                    "pending",
                    "2026-12-11T12:00:00+00:00",
                ),
            )
        )
        self.assertTrue(
            attempts.pending_young(
                marker, datetime(2026, 12, 11, 12, 29, tzinfo=UTC), 30
            )
        )
        self.assertFalse(
            attempts.pending_young(
                marker, datetime(2026, 12, 11, 12, 31, tzinfo=UTC), 30
            )
        )

    def test_only_a_review_after_the_marker_answers_the_request(self) -> None:
        """A stale same-head review cannot clear a recent pending marker."""
        self.assertFalse(
            attempts.answered_after("2026-12-11T12:00:00Z", "2026-12-11T11:59:59Z")
        )
        self.assertTrue(
            attempts.answered_after("2026-12-11T12:00:00Z", "2026-12-11T12:00:01Z")
        )
        self.assertFalse(attempts.answered_after("not-a-date", "not-a-date"))

    def test_begin_records_before_request_and_enforces_both_bounds(self) -> None:
        """The per-head and review-only caps stop before a write."""
        with (
            patch.object(attempts, "history", return_value=attempts.History(())),
            patch.object(attempts.github, "api_write", return_value={"id": 9}) as write,
            patch.dict(os.environ, {"GH_TOKEN": "review-token"}),
        ):
            created = attempts.begin(
                REPO, 41, BOT, HEAD, "review", token="marker-token"
            )
            self.assertEqual(created.number, 1)
            self.assertIn(
                "attempt=1 source=review status=pending",
                write.call_args.args[2]["body"],
            )
            self.assertEqual(os.environ["GH_TOKEN"], "review-token")

        too_many = attempts.History(
            (
                attempts.Attempt(1, HEAD, 1, "review", "pending", ""),
                attempts.Attempt(2, HEAD, 2, "review", "pending", ""),
            )
        )
        with (
            patch.object(attempts, "history", return_value=too_many),
            patch.object(attempts.github, "api_write") as write,
            self.assertRaises(attempts.AttemptLimit),
        ):
            attempts.begin(REPO, 41, BOT, HEAD, "review", token="marker-token")
        write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
