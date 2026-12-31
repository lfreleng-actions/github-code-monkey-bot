# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Revision reads type and bound what GitHub says about a bot pull request."""

from __future__ import annotations

import sys
import unittest
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
github = import_module("bot_github")
reads = import_module("issue_reads")
revisions = import_module("revision_reads")
round_reads = import_module("round_reads")
review = import_module("copilot_review")
BODIES = import_module("review_fixtures").BODIES

HEAD = "a" * 40
BASE = "b" * 40
BOT = "lf-code-monkey[bot]"
FORK = "lfreleng-bot-forks/repo"
REPO = "org/repo"


def pull(**overrides: Any) -> dict[str, Any]:
    """A REST pull request the bot opened from the fork."""
    data: dict[str, Any] = {
        "number": 41,
        "html_url": f"https://github.com/{REPO}/pull/41",
        "title": "Fix: Thing",
        "state": "open",
        "user": {"login": BOT},
        "head": {
            "sha": HEAD,
            "ref": "code-monkey/issue-7",
            "repo": {"full_name": FORK},
        },
        "base": {"ref": "main", "sha": BASE},
        "mergeable": True,
        "created_at": "2026-10-01T00:00:00Z",
    }
    data.update(overrides)
    return data


class BotPullRequestTest(unittest.TestCase):
    """Only the bot's open pull request from the designated fork is a target."""

    def test_target_shape(self) -> None:
        """The fields the selection and the publisher need, typed."""
        with patch.object(github, "api_object", return_value=pull()):
            found = revisions.bot_pull_request(REPO, 41, BOT, FORK)
        self.assertEqual(
            found,
            {
                "number": 41,
                "url": f"https://github.com/{REPO}/pull/41",
                "title": "Fix: Thing",
                "issue": 7,
                "branch": "code-monkey/issue-7",
                "head_sha": HEAD,
                "base_ref": "main",
                "mergeable": True,
                "created_at": "2026-10-01T00:00:00Z",
            },
        )

    def test_absent_pull_request_is_none(self) -> None:
        """A mistyped number is a named skip for the caller, not an aborted run."""
        absent = github.GitHubError("gh: Not Found (HTTP 404)")
        with patch.object(github, "api_object", side_effect=absent):
            self.assertIsNone(revisions.bot_pull_request(REPO, 999, BOT, FORK))
        failure = github.GitHubError("gh: Server Error (HTTP 502)")
        with (
            patch.object(github, "api_object", side_effect=failure),
            self.assertRaises(github.GitHubError),
        ):
            revisions.bot_pull_request(REPO, 41, BOT, FORK)

    def test_anything_else_is_not_ours(self) -> None:
        """Closed, another author, another fork or another branch name: None."""
        cases = (
            pull(state="closed"),
            pull(user={"login": "mallory"}),
            pull(
                head={
                    "sha": HEAD,
                    "ref": "code-monkey/issue-7",
                    "repo": {"full_name": "x/repo"},
                }
            ),
            pull(head={"sha": HEAD, "ref": "feature/x", "repo": {"full_name": FORK}}),
        )
        for data in cases:
            with (
                self.subTest(data=data),
                patch.object(github, "api_object", return_value=data),
            ):
                self.assertIsNone(revisions.bot_pull_request(REPO, 41, BOT, FORK))

    def test_unknown_mergeability_is_none(self) -> None:
        """GitHub answers null while it computes; the selection reads None."""
        with patch.object(github, "api_object", return_value=pull(mergeable=None)):
            found = revisions.bot_pull_request(REPO, 41, BOT, FORK)
        assert found is not None
        self.assertIsNone(found["mergeable"])


class SearchTest(unittest.TestCase):
    """The owner-wide search for the App's open pull requests."""

    def test_search_arguments_and_shape(self) -> None:
        """Searches by App author, open, and types each hit."""
        payload = '[{"number": 3, "repository": {"nameWithOwner": "org/a"}, "createdAt": "t"}]'
        with patch.object(github, "run_gh", return_value=payload) as gh:
            found = revisions.search_bot_pull_requests("org", "lf-code-monkey")
        args = gh.call_args.args[0]
        self.assertEqual(args[:2], ["search", "prs"])
        self.assertEqual(args[args.index("--app") + 1], "lf-code-monkey")
        self.assertEqual(args[args.index("--state") + 1], "open")
        self.assertIs(gh.call_args.kwargs.get("read"), True)
        self.assertEqual(
            found, [{"repository": "org/a", "number": 3, "created_at": "t"}]
        )


class ReviewAndRoundsTest(unittest.TestCase):
    """The head's review verdict and the rounds recorded on the issue."""

    def test_latest_review_classifies_the_head(self) -> None:
        """The newest Copilot review of the head, with its verdict."""
        listing = [
            {
                "id": 5,
                "user": {"login": review.REVIEWER_LOGIN},
                "commit_id": HEAD,
                "body": BODIES["v2-yellow-open-findings"],
            }
        ]
        with (
            patch.object(github, "api_list", return_value=listing),
            patch.object(review, "unresolved_threads", return_value=1),
        ):
            found = revisions.latest_review(REPO, 41, HEAD)
        assert found is not None
        self.assertEqual(found["verdict"], "findings")
        self.assertEqual(found["review_id"], 5)
        self.assertEqual(found["unresolved_threads"], 1)
        with patch.object(github, "api_list", return_value=[]):
            self.assertIsNone(revisions.latest_review(REPO, 41, HEAD))

    def test_rounds_from_the_bots_markers_alone(self) -> None:
        """The highest round, its summaries and the latest time; others' markers ignored."""
        entries = [
            {
                "user": {"login": BOT},
                "body": "r1\n\n<!-- code-monkey https://r/1 proposed review=findings round=1 -->",
                "created_at": "2026-10-02T00:00:00Z",
            },
            {
                "user": {"login": "mallory"},
                "body": "<!-- code-monkey https://r/9 proposed round=9 -->",
                "created_at": "2026-10-03T00:00:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "first\n\n<!-- code-monkey https://r/0 proposed review=findings -->",
                "created_at": "2026-10-01T00:00:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "r2\n\n<!-- code-monkey https://r/2 proposed review=pending round=2 -->",
                "created_at": "2026-10-04T00:00:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            highest, summaries, latest = round_reads.rounds_so_far(REPO, 7, BOT)
        self.assertEqual(highest, 2)
        self.assertEqual([s["round"] for s in summaries], [1, 2])
        self.assertEqual(latest, "2026-10-04T00:00:00Z")

    def test_only_the_final_footer_counts(self) -> None:
        """A marker inside the agent's summary text is text; the footer decides."""
        entries = [
            {
                "user": {"login": BOT},
                "body": "summary saying <!-- code-monkey https://r/x proposed round=10 -->"
                " and more\n\n<!-- code-monkey https://r/1 proposed review=findings round=1 -->",
                "created_at": "2026-10-02T00:00:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "text\n\n<!-- code-monkey https://r/1 proposed round=7 -->\ntrailing",
                "created_at": "2026-10-03T00:00:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            highest, _, _ = round_reads.rounds_so_far(REPO, 7, BOT)
        self.assertEqual(highest, 1)

    def test_publication_footer_is_round_zero(self) -> None:
        """The first proposal's comment sets the time without counting as a round."""
        entries = [
            {
                "user": {"login": BOT},
                "body": "first\n\n<!-- code-monkey https://r/0 proposed review=findings -->",
                "created_at": "2026-10-01T00:00:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            highest, summaries, latest = round_reads.rounds_so_far(REPO, 7, BOT)
        self.assertEqual(highest, 0)
        self.assertEqual(summaries, [])
        self.assertEqual(latest, "2026-10-01T00:00:00Z")

    def test_round_history_reads_every_page_or_fails_closed(self) -> None:
        """A full page means more; the read goes on, and a history past the bound fails."""
        noise = {"user": {"login": "x"}, "body": "noise", "created_at": "t"}
        page = [noise] * reads.COMMENTS_PER_PAGE
        last = [
            {
                "user": {"login": BOT},
                "body": "r\n\n<!-- code-monkey https://r/3 proposed round=3 -->",
                "created_at": "2026-10-09T00:00:00Z",
            }
        ]
        with patch.object(
            reads, "api_page", side_effect=[page, page, page, page, last]
        ):
            highest, _, _ = round_reads.rounds_so_far(REPO, 7, BOT)
        self.assertEqual(highest, 3)
        with (
            patch.object(reads, "api_page", return_value=page),
            self.assertRaises(reads.SelectionError),
        ):
            round_reads.rounds_so_far(REPO, 7, BOT)

    def test_newer_member_comment_reads_past_a_full_page(self) -> None:
        """A maintainer's instruction on page two still counts."""
        noise = {
            "user": {"login": "b"},
            "author_association": "NONE",
            "body": "n",
            "created_at": "2026-10-05T00:00:00Z",
        }
        hit = {
            "user": {"login": "m"},
            "author_association": "MEMBER",
            "body": "x",
            "created_at": "2026-10-06T00:00:00Z",
        }
        pages = [[noise] * reads.COMMENTS_PER_PAGE, [hit]]
        with patch.object(reads, "api_page", side_effect=pages) as page:
            self.assertTrue(
                round_reads.newer_member_comment(REPO, 7, "2026-10-04T00:00:00Z")
            )
        self.assertEqual(len(page.call_args_list), 2)

    def test_comments_since_the_last_round(self) -> None:
        """The maintainers' comments after a time, bounded as the packet is."""
        entries = [
            {
                "user": {"login": "m"},
                "author_association": "MEMBER",
                "body": "old",
                "created_at": "2026-10-01T00:00:00Z",
            },
            {
                "user": {"login": "m"},
                "author_association": "OWNER",
                "body": "new",
                "created_at": "2026-10-05T00:00:00Z",
            },
            {
                "user": {"login": "p"},
                "author_association": "NONE",
                "body": "no",
                "created_at": "2026-10-06T00:00:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            kept, dropped = round_reads.comments_since(REPO, 7, "2026-10-04T00:00:00Z")
        self.assertEqual([c["body"] for c in kept], ["new"])
        self.assertEqual(dropped, 0)

    def test_newer_member_comment(self) -> None:
        """A maintainer's comment after the last round is new instruction."""
        entries = [
            {
                "user": {"login": "m"},
                "author_association": "MEMBER",
                "body": "x",
                "created_at": "2026-10-05T00:00:00Z",
            },
            {
                "user": {"login": "p"},
                "author_association": "NONE",
                "body": "y",
                "created_at": "2026-10-06T00:00:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries) as page:
            self.assertTrue(
                round_reads.newer_member_comment(REPO, 7, "2026-10-04T00:00:00Z")
            )
            self.assertIn("since=2026-10-04T00:00:00Z", page.call_args.args[0])
            self.assertFalse(
                round_reads.newer_member_comment(REPO, 7, "2026-10-05T00:00:00Z")
            )
            self.assertTrue(round_reads.newer_member_comment(REPO, 7, None))

    def test_merge_base(self) -> None:
        """The compare endpoint names the chain's base; refs travel encoded."""
        reply = {"merge_base_commit": {"sha": BASE}}
        with patch.object(github, "api_object", return_value=reply) as read:
            self.assertEqual(
                revisions.merge_base(
                    REPO, "release#1", "lfreleng-bot-forks", "code-monkey/issue-7"
                ),
                BASE,
            )
        self.assertEqual(
            read.call_args.args[0],
            f"repos/{REPO}/compare/release%231...lfreleng-bot-forks%3Acode-monkey%2Fissue-7",
        )

    def test_footer_since_is_the_watermark(self) -> None:
        """A footer naming when its packet was read sets the time; creation is the fallback."""
        entries = [
            {
                "user": {"login": BOT},
                "body": "r\n\n<!-- code-monkey https://r/1 proposed review=clean round=1 since=2026-10-02T12:00:00Z -->",
                "created_at": "2026-10-02T12:30:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertEqual(history.since, "2026-10-02T12:00:00Z")

    def test_the_handled_footer_carries_the_pending_word(self) -> None:
        """``pending`` comes from the round the watermark does; a failed one moves neither."""
        entries = [
            {
                "user": {"login": BOT},
                "body": "a\n\n<!-- code-monkey https://r/1 proposed round=1 since=2026-10-02T00:00:00Z pending=2026-10-01T09:00:00Z -->",
                "created_at": "2026-10-02T00:10:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "b\n\n<!-- code-monkey https://r/2 rejected round=2 since=2026-10-05T00:00:00Z -->",
                "created_at": "2026-10-05T00:10:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertEqual(
            (history.since, history.pending),
            ("2026-10-02T00:00:00Z", "2026-10-01T09:00:00Z"),
        )
        with patch.object(reads, "api_page", return_value=entries[1:]):
            self.assertIsNone(round_reads.round_history(REPO, 7, BOT).pending)

    def test_latest_attempt_carries_its_check_snapshot(self) -> None:
        """The selection can distinguish checks newly failing after abstention."""
        entries = [
            {
                "user": {"login": BOT},
                "body": (
                    "🐒 An AI agent looked at this issue and did not attempt it: "
                    "Copilot's review is pending.\n\n"
                    "<!-- code-monkey https://r/1 abstain review=pending "
                    "checks=failing/0123456789ab round=1 "
                    "since=2026-10-02T00:00:00Z -->"
                ),
                "created_at": "2026-10-02T00:10:00Z",
            }
        ]
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertEqual(history.last_attempt_checks, "failing/0123456789ab")

    def test_failed_rounds_count_but_move_no_watermark(self) -> None:
        """An attempt that published nothing counts toward the cap; the request stays new."""
        entries = [
            {
                "user": {"login": BOT},
                "body": "a\n\n<!-- code-monkey https://r/1 proposed round=1 since=2026-10-02T00:00:00Z -->",
                "created_at": "2026-10-02T00:10:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "b\n\n<!-- code-monkey https://r/2 abstain round=2 since=2026-10-05T00:00:00Z -->",
                "created_at": "2026-10-05T00:10:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "c\n\n<!-- code-monkey https://r/3 publish-failed round=3 since=2026-10-06T00:00:00Z -->",
                "created_at": "2026-10-06T00:10:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertEqual(history.highest, 3)
        self.assertEqual(history.since, "2026-10-02T00:00:00Z")
        self.assertEqual(history.last_verdict, "proposed")

    def test_only_a_review_abstention_hands_off_outstanding_work(self) -> None:
        """The review-only exception requires the abstention reason itself."""
        footer = (
            "\n\n<!-- code-monkey https://r/1 abstain review=failed "
            f"review-head={'a' * 40} "
            "round=1 since=2026-10-02T00:00:00Z -->"
        )
        entries = [
            {
                "user": {"login": BOT},
                "body": (
                    "🐒 An AI agent looked at this issue and did not attempt it: "
                    "Copilot's review failed." + footer
                ),
                "created_at": "2026-10-02T00:10:00Z",
            }
        ]
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertTrue(history.last_attempt_review_abstention)
        self.assertEqual(history.last_attempt_review_head, "a" * 40)
        self.assertEqual(history.last_attempt_since, "2026-10-02T00:00:00Z")

        entries[0]["body"] = (
            "🐒 An AI agent looked at this issue and did not attempt it: "
            "The issue needs a maintainer decision." + footer
        )
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertFalse(history.last_attempt_review_abstention)

        entries[0]["body"] = (
            "🐒 An AI agent looked at this issue and did not attempt it: "
            "The issue needs a maintainer decision. A maintainer commented on "
            "the pull request after this round read the pull request; "
            "Copilot's review is pending." + footer
        )
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertFalse(history.last_attempt_review_abstention)

    def test_an_older_retry_does_not_rewind_a_newer_handoff(self) -> None:
        """Handled rounds order by their read time; creation orders retries alone.

        Round 2 hands off; a retry of round 1 then posts again, later
        in time but from an older read. The watermark and the pause
        are round 2's still.
        """
        entries = [
            {
                "user": {"login": BOT},
                "body": "a\n\n<!-- code-monkey https://r/1 proposed review=findings round=1 since=2026-10-02T00:00:00Z -->",
                "created_at": "2026-10-02T00:10:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "b\n\n<!-- code-monkey https://r/2 handoff round=2 since=2026-10-05T00:00:00Z -->",
                "created_at": "2026-10-05T00:10:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "a2\n\n<!-- code-monkey https://r/1 proposed review=clean round=1 since=2026-10-02T00:00:00Z -->",
                "created_at": "2026-10-06T00:10:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertEqual(history.since, "2026-10-05T00:00:00Z")
        self.assertEqual(history.last_verdict, "handoff")
        # Two footers from one read: the later-posted one is the outcome.
        entries = entries[:1] + [
            {
                **entries[2],
                "body": "a2\n\n<!-- code-monkey https://r/1 handoff round=1 since=2026-10-02T00:00:00Z -->",
            }
        ]
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertEqual(history.last_verdict, "handoff")

    def test_oversized_comment_does_not_hide_smaller_ones(self) -> None:
        """A newest comment past the byte budget is skipped; earlier ones still fit."""
        big = {
            "user": {"login": "m"},
            "author_association": "MEMBER",
            "body": "x" * (reads.MAX_COMMENT_BYTES + 10),
            "created_at": "2026-10-06T00:00:00Z",
        }
        small = {
            "user": {"login": "m"},
            "author_association": "MEMBER",
            "body": "rebase please",
            "created_at": "2026-10-05T00:00:00Z",
        }
        with patch.object(reads, "api_page", return_value=[small, big]):
            kept, dropped = round_reads.comments_since(REPO, 7, "2026-10-04T00:00:00Z")
        self.assertEqual([c["body"] for c in kept], ["rebase please"])
        self.assertEqual(dropped, 1)

    def test_last_footer_verdict_is_known(self) -> None:
        """The selection learns whether the bot last handed the pull request back."""
        entries = [
            {
                "user": {"login": BOT},
                "body": "a\n\n<!-- code-monkey https://r/1 proposed round=1 -->",
                "created_at": "2026-10-02T00:00:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "b\n\n<!-- code-monkey https://r/2 handoff round=2 -->",
                "created_at": "2026-10-03T00:00:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            history = round_reads.round_history(REPO, 7, BOT)
        self.assertEqual(history.highest, 2)
        self.assertEqual(history.last_verdict, "handoff")
        self.assertEqual(history.since, "2026-10-03T00:00:00Z")

    def test_history_starts_afresh_with_the_pull_request(self) -> None:
        """A retry after a capped, closed attempt gets its own round budget.

        The closed pull request reached round 10 and handed off; the
        retry's pull request opened later, and only its own footers
        count toward the cap, the watermark and the pause.
        """
        closed = [
            {
                "user": {"login": BOT},
                "body": f"r\n\n<!-- code-monkey https://r/{n} handoff round={n} -->",
                "created_at": f"2026-10-{n + 1:02d}T00:00:00Z",
            }
            for n in range(1, 11)
        ]
        opened = "2026-10-20T00:00:00Z"
        retry = [
            {
                "user": {"login": BOT},
                "body": "first\n\n<!-- code-monkey https://r/20 proposed review=findings -->",
                "created_at": opened,
            },
            {
                "user": {"login": BOT},
                "body": "a\n\n<!-- code-monkey https://r/21 proposed round=1 since=2026-10-21T00:00:00Z -->",
                "created_at": "2026-10-21T00:10:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=closed + retry):
            whole = round_reads.round_history(REPO, 7, BOT)
            scoped = round_reads.round_history(REPO, 7, BOT, opened)
        self.assertEqual(whole.highest, 10)
        self.assertEqual(scoped.highest, 1)
        self.assertLess(scoped.highest, revisions.MAX_ROUNDS)
        self.assertEqual([r["round"] for r in scoped.summaries], [1])
        self.assertEqual(scoped.since, "2026-10-21T00:00:00Z")
        self.assertEqual(scoped.last_verdict, "proposed")
        with patch.object(reads, "api_page", return_value=closed):
            fresh = round_reads.round_history(REPO, 7, BOT, opened)
        self.assertEqual(
            (fresh.highest, fresh.since, fresh.last_verdict), (0, None, None)
        )

    def test_late_footer_of_a_closed_attempt_is_not_counted(self) -> None:
        """A closed pull request's round posting after the retry opened stays out.

        A revision of the closed pull request can finish after the
        retry's pull request opened; its footer names its own pull
        request, so it neither spends the retry's budget nor moves its
        watermark. A footer that names the retry's pull request counts.
        """
        opened = "2026-10-20T00:00:00Z"
        entries = [
            {
                "user": {"login": BOT},
                "body": "first\n\n<!-- code-monkey https://r/20 proposed -->",
                "created_at": opened,
            },
            {
                "user": {"login": BOT},
                "body": "a\n\n<!-- code-monkey https://r/21 proposed round=1 pr=9 "
                "since=2026-10-21T00:00:00Z -->",
                "created_at": "2026-10-21T00:10:00Z",
            },
            {
                "user": {"login": BOT},
                "body": "late\n\n<!-- code-monkey https://r/19 rejected round=10 "
                "pr=8 since=2026-10-22T00:00:00Z -->",
                "created_at": "2026-10-22T00:10:00Z",
            },
        ]
        with patch.object(reads, "api_page", return_value=entries):
            scoped = round_reads.round_history(REPO, 7, BOT, opened, 9)
            closed = round_reads.round_history(REPO, 7, BOT, None, 8)
        self.assertEqual(scoped.highest, 1)
        self.assertEqual([r["round"] for r in scoped.summaries], [1])
        self.assertEqual(scoped.since, "2026-10-21T00:00:00Z")
        self.assertEqual(scoped.last_verdict, "proposed")
        self.assertEqual(closed.highest, 10)


if __name__ == "__main__":
    unittest.main()
