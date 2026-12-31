# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Publication: push, open, comment text, commit replay, report and the CLI."""

from __future__ import annotations

import argparse
import base64
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
github = import_module("bot_github")
reads = import_module("issue_reads")
checks = import_module("proposal_check")
bounded = import_module("git_bounded")
policy = import_module("proposal_policy")
publish = import_module("publish")
refs = import_module("branch_refs")
stale = import_module("stale_branch")
review = import_module("copilot_review")
comments = import_module("issue_comment")
review_outcome = import_module("review_outcome")
reporting = import_module("proposal_report")
round_reads = import_module("round_reads")
outputs = import_module("report_outputs")

BASE = "a" * 40
BLOB_ONE = "1" * 40
BLOB_TWO = "2" * 40
REPOSITORY = "owner/repo"
FORK_ORG = "lfreleng-bot-forks"
FORK = f"{FORK_ORG}/repo"
BRANCH = "code-monkey/issue-7"
FORK_BRANCH_URL = f"https://github.com/{FORK}/tree/{BRANCH}"

# The reason the author job's fetch step gives when a revision's
# branch moved after selection (DESIGN.md section 20.2).
MOVED_REASON = (
    f"{BRANCH} in {FORK} moved from 0266eb8 to d41c6d6 after this run "
    "selected it. Another run has revised this pull request since (a named "
    "dispatch or the schedule); its work stands, and this round made no "
    "change. The next scan picks the pull request up at its new head."
)


BOT = "code-monkey[bot]"


def check_json(**overrides: Any) -> dict[str, Any]:
    """A check.json document with a proposed verdict and two commits."""
    data: dict[str, Any] = {
        "schema": 1,
        "key": "repo-7",
        "repository": REPOSITORY,
        "fork_org": FORK_ORG,
        "fork_repository": FORK,
        "issue": 7,
        "branch": BRANCH,
        "base_sha": BASE,
        "default_branch": "main",
        "verdict": "proposed",
        "reasons": [],
        "needs_workflows": False,
        "commits": [
            {
                "sha": "c" * 40,
                "tree": "7" * 40,
                "headline": "Fix: One",
                "body": "Body one\n\nSigned-off-by: b <b@x>",
                "additions": [{"path": "a.txt", "blob": BLOB_ONE, "size": 3}],
                "deletions": ["gone.txt"],
            },
            {
                "sha": "d" * 40,
                "tree": "8" * 40,
                "headline": "Fix: Two",
                "body": "Signed-off-by: b <b@x>",
                "additions": [{"path": "dir/b.txt", "blob": BLOB_TWO, "size": 3}],
                "deletions": [],
            },
        ],
        "pr_title": "Fix: Both",
        "pr_body": "Closes #7\n",
        "stats": {"files_changed": 3, "added_bytes": 6},
        "commands": [],
        "premium_requests": 4,
        "agent_seconds": 90,
        "bot_login": BOT,
    }
    data.update(overrides)
    return data


HEAD = "e" * 40
NEW_HEAD = "d" * 40


def revision_check(**overrides: Any) -> dict[str, Any]:
    """A check.json for a revision round, proposed."""
    data = check_json(
        task="revise",
        rebase_sha="b" * 40,
        rebased=False,
        head_sha=HEAD,
        pull_number=41,
        pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
        round=2,
        round_summary="Fixed both findings.",
        collected_at="2026-10-03T00:00:00Z",
        session="39115306869",
        responses=[
            {
                "thread_id": "PRRT_1",
                "comment_id": 100,
                "reply": "Fixed.",
                "resolve": True,
            },
            {
                "thread_id": "PRRT_2",
                "comment_id": 101,
                "reply": "Disputed.",
                "resolve": False,
            },
        ],
    )
    data.update(overrides)
    return data


def result_json(**overrides: Any) -> dict[str, Any]:
    """A result.json document."""
    data: dict[str, Any] = {
        "schema": 1,
        "key": "repo-7",
        "repository": REPOSITORY,
        "fork_repository": FORK,
        "issue": 7,
        "verdict": "proposed",
        "reasons": [],
        "warnings": [],
        "dry_run": False,
        "mode": "pull-requests",
        "branch_url": FORK_BRANCH_URL,
        "commits": ["e" * 40],
        "pull_request_url": f"https://github.com/{REPOSITORY}/pull/8",
        "comment_url": None,
        "pr_title": "Fix: Both",
        "premium_requests": 4,
        "agent_seconds": 90,
    }
    data.update(overrides)
    return data


class NoNetworkCase(unittest.TestCase):
    """Base class failing any test that reaches a real subprocess."""

    def setUp(self) -> None:
        """Forbid ``gh`` and ``git`` subprocesses alike."""
        for target, name in ((github.subprocess, "run"), (bounded.subprocess, "Popen")):
            guard = patch.object(
                target, name, side_effect=AssertionError("unexpected subprocess")
            )
            guard.start()
            self.addCleanup(guard.stop)
        # A revision's push re-reads the issue's author; it holds here
        # unless a test says otherwise.
        listed = patch.object(publish.recheck, "listed_refusal", return_value=None)
        self.listed_refusal = listed.start()
        self.addCleanup(listed.stop)
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)

    def target_at_selection(self) -> None:
        """A revision's pull request reads as open and its branch at the selected head.

        The push reads both before it writes; a test that stubs the
        move itself still passes those reads.
        """
        guard = patch.object(github, "api_object", side_effect=target_reads())
        guard.start()
        self.addCleanup(guard.stop)

    def write_check(self, data: dict[str, Any]) -> Path:
        """Write a check.json and return its path."""
        path = self.root / "check.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def push_args(
        self,
        check: Path,
        *,
        mode: str = "pull-requests",
        dry_run: bool = False,
        fork_missing: bool = False,
    ) -> argparse.Namespace:
        """The namespace ``run_push`` receives."""
        return argparse.Namespace(
            check=check,
            workdir=self.root / "work",
            mode=mode,
            dry_run=dry_run,
            fork_missing=fork_missing,
            run_attempt=1,
            author_session="",
            output=self.root / "result.json",
        )

    def open_args(self, result: dict[str, Any], check: Path) -> argparse.Namespace:
        """The namespace ``run_open`` receives, with ``result`` written out."""
        path = self.root / "pushed.json"
        path.write_text(json.dumps(result), encoding="utf-8")
        return argparse.Namespace(
            result=path, check=check, output=self.root / "result.json"
        )

    def written_result(self) -> dict[str, Any]:
        """The result.json a failing command left behind."""
        return json.loads((self.root / "result.json").read_text(encoding="utf-8"))


class CommentBodyTest(unittest.TestCase):
    """``comment_body`` renders one line per verdict."""

    def test_proposed_pull_request(self) -> None:
        """A pull request URL names the pull request."""
        body = comments.comment_body(result_json(), "https://run")
        self.assertEqual(
            body,
            "🐒 An AI agent has proposed a change for this issue: pull request "
            f"https://github.com/{REPOSITORY}/pull/8 (head {'e' * 12})",
        )

    def test_proposed_names_the_label_that_granted_workflow_edits(self) -> None:
        """A label that let the change touch workflows is named; junk is not."""
        body = comments.comment_body(
            result_json(workflow_edits_label="workflow-edits-ok"), ""
        )
        self.assertIn(
            "The `workflow-edits-ok` label on this issue granted its workflow edits",
            body or "",
        )
        junk = comments.comment_body(result_json(workflow_edits_label="a`b"), "")
        self.assertNotIn("granted", junk or "")

    def test_proposed_names_the_label_that_granted_precommit_edits(self) -> None:
        """The pre-commit label is named when it granted the change (#231)."""
        body = comments.comment_body(
            result_json(precommit_edits_label="precommit-edits-ok"), ""
        )
        self.assertIn(
            "The `precommit-edits-ok` label on this issue granted its "
            "pre-commit config edits",
            body or "",
        )
        self.assertNotIn("workflow edits", body or "")
        plain = comments.comment_body(result_json(), "")
        self.assertNotIn("granted", plain or "")

    def test_proposed_branch_only(self) -> None:
        """Without a pull request the branch URL is named."""
        body = comments.comment_body(result_json(pull_request_url=None), "")
        self.assertIsNotNone(body)
        self.assertIn(f"branch {FORK_BRANCH_URL}", body or "")

    def test_proposed_without_url(self) -> None:
        """A proposed result with no URL (dry run) says nothing."""
        result = result_json(pull_request_url=None, branch_url=None)
        self.assertIsNone(comments.comment_body(result, ""))

    def test_abstain(self) -> None:
        """Abstain quotes the joined reasons."""
        result = result_json(verdict="abstain", reasons=["too big", "unclear"])
        self.assertEqual(
            comments.comment_body(result, ""),
            "🐒 An AI agent looked at this issue and did not attempt it: too big; unclear",
        )

    def test_abstain_when_the_branch_moved(self) -> None:
        """A round that stood down says what happened, in one sentence run."""
        result = result_json(
            verdict="abstain",
            reasons=[MOVED_REASON],
            round=2,
            pull_request_url=None,
            branch_url=None,
        )
        self.assertEqual(
            comments.comment_body(result, "https://run"),
            "🐒 An AI agent looked at this issue and did not attempt it: "
            + MOVED_REASON,
        )

    def test_rejected(self) -> None:
        """Rejected names the check and the run."""
        result = result_json(verdict="rejected", reasons=["symlink"])
        self.assertEqual(
            comments.comment_body(result, "https://run"),
            "🐒 An AI agent attempted this issue but its proposal failed a policy "
            "check (symlink). Run: https://run",
        )

    def test_author_failed(self) -> None:
        """author-failed says it did not finish; missing run URL is n/a."""
        result = result_json(verdict="author-failed", reasons=["timeout"])
        self.assertEqual(
            comments.comment_body(result, ""),
            "🐒 An AI agent attempted this issue but did not finish (timeout). Run: n/a",
        )

    def test_unknown_verdict(self) -> None:
        """An unknown verdict yields no comment."""
        self.assertIsNone(comments.comment_body(result_json(verdict="weird"), ""))

    def test_long_reasons_are_bounded_and_keep_the_run_url(self) -> None:
        """An oversized manifest reason cannot push the comment past GitHub's limit."""
        text = comments.comment_body(
            {"verdict": "abstain", "reasons": ["x" * 70_000]}, "https://run"
        )
        self.assertIsNotNone(text)
        self.assertLess(len(text or ""), policy.MAX_PR_BODY)
        self.assertTrue((text or "").endswith("…"))
        rejected = comments.comment_body(
            {"verdict": "rejected", "reasons": ["y" * 70_000]}, "https://run"
        )
        self.assertIn("https://run", rejected or "")

    def test_reasons_render_on_one_line(self) -> None:
        """A multiline reason cannot add blocks or mentions to the comment."""
        text = comments.comment_body(
            {"verdict": "abstain", "reasons": ["no\n\n# Owned\n@alice"]},
            "https://run",
        )
        self.assertNotIn("\n", text or "")
        self.assertNotIn("@alice", text or "")

    def test_publish_failed_states_the_reason_not_a_promise(self) -> None:
        """The reason says whether the branch came off; no eligibility promise."""
        for reason in ("boom; branch removed", "boom; branch b could not be removed"):
            with self.subTest(reason=reason):
                text = comments.comment_body(
                    {"verdict": "publish-failed", "reasons": [reason]}, "https://run"
                )
                self.assertIn(reason, text or "")
                self.assertIn("https://run", text or "")
                self.assertNotIn("eligible", text or "")

    def test_review_verdict_is_stated(self) -> None:
        """The comment says what Copilot's review of the head concluded."""
        clean = comments.comment_body(
            result_json(review=review_record("clean", assessment="approval")), ""
        )
        self.assertIn("pull request", clean or "")
        self.assertIn("Copilot review of it is clean", clean or "")
        findings = comments.comment_body(
            result_json(
                review=review_record(
                    "findings", assessment="changes", unresolved_threads=2, suppressed=1
                )
            ),
            "",
        )
        self.assertIn("2 unresolved review threads", findings or "")
        self.assertIn("1 suppressed finding", findings or "")
        missed = comments.comment_body(
            result_json(
                review=review_record(
                    "findings", assessment="closer-look", previously_missed=3
                )
            ),
            "",
        )
        self.assertIn("3 previously missed findings", missed or "")
        self.assertIn("needs a closer look", missed or "")
        self.assertIn("changes recommended", findings or "")
        self.assertIn("a maintainer, or the next antagonistic review", findings or "")
        self.assertNotIn("ready", (findings or "").lower())
        pending = comments.comment_body(
            result_json(review=review_record("pending")), ""
        )
        self.assertIn("no Copilot review", pending or "")
        self.assertNotIn("clean", pending or "")
        failed = comments.comment_body(result_json(review=review_record("failed")), "")
        self.assertIn("Copilot's review failed", failed or "")
        self.assertNotIn("a new one will be requested", failed or "")

    def test_unrequested_review_is_not_reported_as_late(self) -> None:
        """A refused request is told apart from a review that never came."""
        sentence = review_outcome.review_sentence(
            result_json(review=review_record("pending", requested=False))
        )
        self.assertIn("could not request a Copilot review", sentence)
        self.assertIn("a maintainer should request one", sentence)
        self.assertNotIn("within the wait", sentence)
        # A request that landed and drew no review keeps the old sentence.
        late = review_outcome.review_sentence(
            result_json(review=review_record("pending"))
        )
        self.assertIn("within the wait", late)

    def test_revision_round_comment_names_the_published_head(self) -> None:
        """Each round's comment records the head after the push (issue #19)."""
        result = result_json(
            round=2,
            round_summary="Fixed both findings.",
            commits=["c" * 40, NEW_HEAD],
            review=review_record("clean", assessment="approval"),
        )
        text = comments.comment_body(result, "") or ""
        self.assertIn(f"head {NEW_HEAD[:12]}", text)
        self.assertIn(f"https://github.com/{REPOSITORY}/pull/8", text)
        # A first proposal names its head too.
        text = comments.comment_body(result_json(commits=[NEW_HEAD]), "") or ""
        self.assertIn(f"head {NEW_HEAD[:12]}", text)

    def test_revision_round_comment(self) -> None:
        """A round names itself, the pull request and the summary, then the verdict."""
        result = result_json(
            round=2,
            round_summary="Fixed both findings.",
            review=review_record("clean", assessment="approval"),
        )
        text = comments.comment_body(result, "") or ""
        self.assertTrue(
            text.startswith("\U0001f412 Round 2: an AI agent revised pull request")
        )
        self.assertIn(f"https://github.com/{REPOSITORY}/pull/8", text)
        self.assertIn("Fixed both findings.", text)
        self.assertIn("Copilot review of it is clean", text)
        # At the cap with findings, a human takes over.
        capped = result_json(
            round=10,
            round_summary="s",
            review=review_record("findings", assessment="changes"),
        )
        text = comments.comment_body(capped, "") or ""
        self.assertIn("round cap of 10", text)
        self.assertIn("a human must take over", text)
        # A selection run with a higher cap moves the notice with it.
        raised = result_json(
            round=10,
            max_rounds=12,
            round_summary="s",
            review=review_record("findings", assessment="changes"),
        )
        self.assertNotIn("round cap", comments.comment_body(raised, "") or "")
        last = result_json(
            round=12,
            max_rounds=12,
            round_summary="s",
            review=review_record("findings", assessment="changes"),
        )
        self.assertIn("round cap of 12", comments.comment_body(last, "") or "")

    def test_revision_round_comment_names_the_failing_checks(self) -> None:
        """A round lists the failing checks it set out to fix, made safe."""
        result = result_json(
            round=2,
            round_summary="Fixed the build.",
            failing_checks=["Lint", "<i>@team</i>"],
            review=review_record("clean", assessment="approval"),
        )
        text = comments.comment_body(result, "") or ""
        self.assertIn(
            "Fixed the build. It set out to fix the failing checks: Lint, "
            "&lt;i&gt;@\u200bteam&lt;/i&gt;. The Copilot review of it is clean.",
            text,
        )
        quiet = comments.comment_body(result_json(round=2, round_summary="s"), "")
        self.assertNotIn("failing checks", quiet or "")

    def test_revision_round_comment_lists_inherited_failures_apart(self) -> None:
        """Failures main fails too are named apart, with main's head (#258)."""
        result = result_json(
            round=2,
            round_summary="Fixed the build.",
            failing_checks=["Test"],
            inherited_checks=["Lint"],
            inherited_sha="d" * 40,
            default_branch="main",
            review=review_record("clean", assessment="approval"),
        )
        text = comments.comment_body(result, "") or ""
        self.assertIn(
            "It set out to fix the failing checks: Test. Failing checks inherited "
            "from `main` at dddddddddddd, not this pull request's: Lint. The "
            "Copilot review",
            text,
        )
        lines = reporting.inherited_checks.report_lines([result], reporting.cell)
        listed = [line for line in lines if line.startswith("- ")]
        self.assertEqual(len(listed), 1)
        self.assertIn("`main` at dddddddddddd", listed[0])
        self.assertIn("Lint", listed[0])
        self.assertNotIn("Test", listed[0])
        self.assertEqual(
            reporting.inherited_checks.report_lines([result_json()], reporting.cell), []
        )

    def test_revision_round_comment_names_checks_still_running(self) -> None:
        """A round says how many checks had not finished when it was selected."""
        result = result_json(
            round=2,
            round_summary="Fixed the thread.",
            failing_checks=["Lint"],
            checks_unsettled=3,
            review=review_record("clean", assessment="approval"),
        )
        text = comments.comment_body(result, "") or ""
        self.assertIn(
            "It set out to fix the failing checks: Lint. "
            "3 check(s) still running at selection. The Copilot review",
            text,
        )
        for value in (0, -1, True, "3", 10**9, None):
            quiet = comments.comment_body(
                result_json(round=2, round_summary="s", checks_unsettled=value), ""
            )
            self.assertNotIn("still running", quiet or "")
        args = argparse.Namespace(dry_run=False, mode="select")
        for carried, expected in (({"checks_unsettled": 3}, 3), ({}, 0)):
            pushed = publish.revision_publish.run_push(
                args,
                {"verdict": "proposed", "task": "revise", **carried},
                {"verdict": "proposed", "warnings": []},
                fail=publish.fail,
            )
            self.assertEqual(pushed["checks_unsettled"], expected)
        for carried, expected in (({"segment_round": 1}, 1), ({}, 0)):
            pushed = publish.revision_publish.run_push(
                args,
                {"verdict": "proposed", "task": "revise", **carried},
                {"verdict": "proposed", "warnings": []},
                fail=publish.fail,
            )
            self.assertEqual(pushed["segment_round"], expected)

    def test_round_cap_notice_on_every_unfinished_outcome(self) -> None:
        """Whatever ends the tenth round short of clean says a human takes over."""
        unfinished = (
            result_json(round=10, round_summary="s", review=review_record("pending")),
            result_json(
                verdict="handoff", round=10, round_summary="s", reasons=["Wrong."]
            ),
            result_json(verdict="rejected", round=10, reasons=["head moved"]),
            result_json(verdict="author-failed", round=10, reasons=["timed out"]),
            result_json(verdict="publish-failed", round=10, reasons=["refused"]),
        )
        for result in unfinished:
            with self.subTest(verdict=result["verdict"]):
                text = comments.comment_body(result, "https://x/run") or ""
                self.assertIn("round cap of 10", text)
                self.assertIn("a human must take over", text)
                self.assertNotIn("once a maintainer comments", text)
        # A clean tenth round is finished; before the cap, nothing is said.
        for result in (
            result_json(
                round=10,
                round_summary="s",
                review=review_record("clean", assessment="approval"),
            ),
            result_json(verdict="handoff", round=9, round_summary="s", reasons=["W."]),
        ):
            with self.subTest(verdict=result["verdict"], round=result["round"]):
                text = comments.comment_body(result, "https://x/run") or ""
                self.assertNotIn("round cap", text)

    def test_agent_text_holds_no_html(self) -> None:
        """Raw HTML in a summary or reason is text; it wraps no notice after it."""
        summary = "<details><summary>Details</summary>Fixed <b>one</b>."
        for result in (
            result_json(
                round=10,
                round_summary=summary,
                review=review_record("findings", assessment="changes"),
            ),
            result_json(verdict="handoff", round=10, round_summary=summary),
            result_json(verdict="abstain", reasons=["<!-- hidden"]),
            result_json(verdict="author-failed", reasons=[summary]),
        ):
            with self.subTest(verdict=result["verdict"]):
                text = comments.comment_body(result, "https://x/run") or ""
                self.assertNotIn("<", text)
                self.assertIn("&lt;", text)
        text = (
            comments.comment_body(
                result_json(
                    round=10,
                    round_summary=summary,
                    review=review_record("findings", assessment="changes"),
                ),
                "",
            )
            or ""
        )
        self.assertIn("round cap of 10", text)
        self.assertIn("Fixed &lt;b&gt;one&lt;/b&gt;.", text)

    def test_unrecognised_review_record_reads_as_pending(self) -> None:
        """A record the publisher does not know is never read as clean."""
        for record in (
            {"verdict": "approved"},
            {"verdict": "clean", "extra": 1},
            {"verdict": "clean"},
            "clean",
        ):
            with self.subTest(record=record):
                text = comments.comment_body(result_json(review=record), "") or ""
                self.assertNotIn("is clean", text)
                self.assertIn("no Copilot review", text)


def review_record(verdict: str, **overrides: Any) -> dict[str, Any]:
    """The ``review`` record result.json carries (DESIGN.md 18.4)."""
    record: dict[str, Any] = {
        "verdict": verdict,
        "assessment": None,
        "unresolved_threads": 0,
        "suppressed": 0,
        "previously_missed": 0,
        "reasons": [],
        "review_id": 5 if verdict != "pending" else None,
        "commit_id": "e" * 40,
        "requested": True,
    }
    record.update(overrides)
    return record


class RunPushTest(NoNetworkCase):
    """``run_push`` gates fork writes on verdict, dry-run and mode."""

    def setUp(self) -> None:
        """Make the fork ready without a network; tests override to fail it."""
        super().setUp()
        self.require_fork = patch.object(
            publish, "require_fork", return_value=None
        ).start()
        self.sync_fork = patch.object(publish, "sync_fork", return_value=None).start()
        # The issue still stands; RecheckPushTest covers the re-read itself.
        self.recheck = patch.object(
            publish.recheck, "stale_selection", return_value=None
        ).start()
        self.addCleanup(patch.stopall)

    def test_rejected_verdict_touches_nothing(self) -> None:
        """A rejected check returns a result without any GitHub call."""
        path = self.write_check(check_json(verdict="rejected", reasons=["nope"]))
        with (
            patch.object(publish, "create_branch") as branch,
            patch.object(publish, "replay_commits") as replay,
        ):
            result = publish.run_push(self.push_args(path))
        self.require_fork.assert_not_called()
        branch.assert_not_called()
        replay.assert_not_called()
        self.assertEqual(result["verdict"], "rejected")
        self.assertEqual(result["reasons"], ["nope"])
        self.assertEqual(result["fork_repository"], FORK)
        self.assertIsNone(result["branch_url"])
        self.assertIsNone(result["pull_request_url"])
        self.assertEqual(result["commits"], [])
        self.assertEqual(result["premium_requests"], 4)
        self.assertEqual(result["agent_seconds"], 90)
        self.assertEqual(result["pr_title"], "Fix: Both")

    def test_result_carries_the_models_used(self) -> None:
        """The check's models reach the result the report reads (#240)."""
        path = self.write_check(
            check_json(
                verdict="rejected",
                reasons=["nope"],
                models_used=["claude-opus-5.5", "gpt-6-luna"],
                models_dropped=2,
            )
        )
        result = publish.run_push(self.push_args(path))
        self.assertEqual(result["models_used"], ["claude-opus-5.5", "gpt-6-luna"])
        self.assertEqual(result["models_dropped"], 2)
        older = self.write_check(check_json(verdict="rejected", reasons=["nope"]))
        result = publish.run_push(self.push_args(older))
        self.assertEqual(result["models_used"], [])
        self.assertEqual(result["models_dropped"], 0)

    def test_rejection_reasons_are_bounded(self) -> None:
        """Each reason is cut, and their count capped, before the result records them."""
        many = ["x" * (policy.MAX_REASON + 50)] + [
            f"r{i}" for i in range(policy.MAX_RESULT_REASONS + 5)
        ]
        path = self.write_check(check_json(verdict="rejected", reasons=many))
        result = publish.run_push(self.push_args(path))
        self.assertEqual(len(result["reasons"]), policy.MAX_RESULT_REASONS)
        self.assertEqual(result["reasons"][0], "x" * policy.MAX_REASON)
        self.assertEqual(result["reasons"][1], "r0")

    def test_author_session_is_recorded(self) -> None:
        """The trusted proposal artifact ID travels into the result."""
        path = self.write_check(check_json(verdict="abstain"))
        args = self.push_args(path)
        self.assertIsNone(publish.run_push(args)["author_session"])
        args.author_session = "101"
        self.assertEqual(publish.run_push(args)["author_session"], "101")

    def test_dry_run_and_select_mode_never_write(self) -> None:
        """Dry run records the flag and stops; select mode never writes."""
        path = self.write_check(check_json())
        with patch.object(publish, "create_branch") as branch:
            dry = publish.run_push(self.push_args(path, dry_run=True))
            select = publish.run_push(self.push_args(path, mode="select"))
        branch.assert_not_called()
        self.require_fork.assert_not_called()
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["verdict"], "proposed")
        self.assertIsNone(dry["branch_url"])
        self.assertFalse(select["dry_run"])
        self.assertIsNone(select["branch_url"])

    def test_branches_mode(self) -> None:
        """Branches mode readies the fork, creates the branch there and replays."""
        path = self.write_check(check_json())
        with (
            patch.object(publish, "create_branch") as branch,
            patch.object(publish, "replay_commits", return_value=["f" * 40]) as replay,
        ):
            result = publish.run_push(self.push_args(path, mode="branches"))
        self.require_fork.assert_called_once_with(FORK, REPOSITORY)
        self.sync_fork.assert_called_once_with(FORK, "main", BASE)
        branch.assert_called_once_with(FORK, BRANCH, BASE)
        replay.assert_called_once()
        self.assertEqual(replay.call_args.args[0], self.root / "work" / "clone")
        self.assertEqual(replay.call_args.args[1]["key"], "repo-7")
        self.assertEqual(result["commits"], ["f" * 40])
        self.assertEqual(result["branch_url"], FORK_BRANCH_URL)
        self.assertIsNone(result["pull_request_url"])
        self.assertEqual(result["warnings"], [])
        self.assertFalse(publish.needs_pull_request(result))
        self.recheck.assert_called_once()

    def test_pull_requests_mode_leaves_the_pr_to_open(self) -> None:
        """Push never opens the pull request: that needs the target token."""
        path = self.write_check(check_json())
        with (
            patch.object(publish, "create_branch"),
            patch.object(publish, "replay_commits", return_value=["f" * 40]),
            patch.object(publish, "open_pull_request") as pull,
        ):
            result = publish.run_push(self.push_args(path))
        pull.assert_not_called()
        self.assertEqual(result["branch_url"], FORK_BRANCH_URL)
        self.assertIsNone(result["pull_request_url"])
        self.assertTrue(publish.needs_pull_request(result))

    def test_check_warnings_reach_the_result_once(self) -> None:
        """A first attempt's check warning reaches its result, and the report row."""
        warning = "last hook run did not exit 0 (exit 1): `prek run`"
        path = self.write_check(check_json(warnings=[warning]))
        with (
            patch.object(publish, "create_branch"),
            patch.object(publish, "replay_commits", return_value=["f" * 40]),
        ):
            result = publish.run_push(self.push_args(path))
        self.assertEqual(result["warnings"], [warning])
        self.assertIn("last hook run did not exit 0", reporting.report_row(result))

    def test_fork_not_ready_fails_without_rollback(self) -> None:
        """A fork that cannot be made or synced fails before any branch exists."""
        path = self.write_check(check_json())
        self.require_fork.side_effect = policy.PublishError(
            "x exists but is not a fork"
        )
        with (
            patch.object(publish, "create_branch") as branch,
            patch.object(publish, "delete_branch") as delete,
            self.assertRaisesRegex(policy.PublishError, "not a fork"),
        ):
            publish.run_push(self.push_args(path))
        branch.assert_not_called()
        delete.assert_not_called()
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn("not a fork", written["reasons"][0])

    def test_missing_fork_fails_before_any_read_or_write(self) -> None:
        """No fork token exists for a missing fork, so push touches nothing.

        The forks job creates forks; the publisher reports the gap and
        names that job, before the issue re-read that needs a token.
        """
        path = self.write_check(check_json())
        with (
            patch.object(publish, "create_branch") as branch,
            self.assertRaisesRegex(policy.PublishError, "does not exist"),
        ):
            publish.run_push(self.push_args(path, fork_missing=True))
        self.recheck.assert_not_called()
        self.sync_fork.assert_not_called()
        branch.assert_not_called()
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn("Prepare forks", written["reasons"][0])

    def test_a_missing_fork_is_not_reported_without_a_write(self) -> None:
        """Dry runs, select mode and other verdicts need no fork at all."""
        path = self.write_check(check_json())
        abstain = self.write_check(check_json(verdict="abstain"))
        for args in (
            self.push_args(path, dry_run=True, fork_missing=True),
            self.push_args(path, mode="select", fork_missing=True),
            self.push_args(abstain, fork_missing=True),
        ):
            with self.subTest(mode=args.mode, dry_run=args.dry_run):
                result = publish.run_push(args)
                self.assertNotEqual(result["verdict"], "publish-failed")

    def test_replay_failure_rolls_back_the_branch(self) -> None:
        """A failure after branch creation deletes the fork branch and fails.

        Without the rollback the half-built branch would count as a prior
        attempt and keep the issue out of every later run.
        """
        path = self.write_check(check_json())
        with (
            patch.object(publish, "create_branch", return_value=True),
            patch.object(
                publish,
                "replay_commits",
                side_effect=policy.PublishError("createCommitOnBranch failed"),
            ),
            patch.object(publish, "delete_branch", return_value=None) as delete,
            self.assertRaisesRegex(policy.PublishError, "branch removed"),
        ):
            publish.run_push(self.push_args(path))
        delete.assert_called_once_with(FORK, BRANCH)
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn("createCommitOnBranch failed", written["reasons"][0])
        self.assertIsNone(written["pull_request_url"])
        self.assertIsNone(written["branch_url"])

    def test_rollback_failure_reports_leftover_branch(self) -> None:
        """When rollback itself fails, the leftover is named in the reason."""
        path = self.write_check(check_json())
        with (
            patch.object(publish, "create_branch", return_value=True),
            patch.object(
                publish,
                "replay_commits",
                side_effect=github.GitHubError("boom (HTTP 502)"),
            ),
            patch.object(publish, "delete_branch", return_value="branch x stays"),
            self.assertRaisesRegex(policy.PublishError, "branch x stays"),
        ):
            publish.run_push(self.push_args(path))

    def reconcile_existing(
        self, mode: str, *, same_tree: bool, pr: str | None = None
    ) -> dict[str, Any]:
        """Run push against an existing fork branch and return the result."""
        path = self.write_check(check_json())
        with (
            patch.object(
                publish, "create_branch", side_effect=policy.Rejection("branch exists")
            ),
            patch.object(publish, "existing_pull_request", return_value=pr) as lookup,
            patch.object(stale, "closed_attempt", return_value=None) as closed,
            patch.object(
                publish,
                "branch_matches",
                return_value=["c" * 40] if same_tree else None,
            ) as match,
            patch.object(publish, "replay_commits") as replay,
            patch.object(publish, "delete_branch") as delete,
        ):
            result = publish.run_push(self.push_args(path, mode=mode))
        replay.assert_not_called()
        delete.assert_not_called()
        self.assertEqual(match.call_args.args[:2], (FORK, BRANCH))
        # A scan's check carries no retry_of, so no closed attempt is
        # even looked for: only a named retry may reset a branch.
        closed.assert_not_called()
        if same_tree:
            lookup.assert_called_once_with(REPOSITORY, BRANCH, BOT, FORK)
        return result

    def test_adopted_branch_records_its_chain(self) -> None:
        """The verified chain's commits are the published head the review binds to."""
        result = self.reconcile_existing("pull-requests", same_tree=True)
        self.assertEqual(result["commits"], ["c" * 40])

    def test_rerun_after_success_reports_the_existing_pull_request(self) -> None:
        """A retry meeting its own open PR is published, not rejected, and silent."""
        result = self.reconcile_existing(
            "pull-requests", same_tree=True, pr="https://x/pull/5"
        )
        self.assertEqual(result["verdict"], "proposed")
        self.assertEqual(result["pull_request_url"], "https://x/pull/5")
        self.assertIn(
            "an earlier attempt already published this work", result["warnings"]
        )
        self.assertFalse(publish.needs_pull_request(result))

    def test_branches_mode_retry_is_not_a_rejection(self) -> None:
        """A branch carrying the proposal's chain is the earlier attempt's work."""
        result = self.reconcile_existing("branches", same_tree=True)
        self.assertEqual(result["verdict"], "proposed")
        self.assertEqual(result["branch_url"], FORK_BRANCH_URL)
        # The comment step still runs; its marker makes the retry safe.
        self.assertIsNotNone(comments.comment_body(result, "https://run"))

    def test_pushed_branch_without_pr_is_resumed(self) -> None:
        """Pull-requests mode adopts the branch and leaves the PR to ``open``."""
        result = self.reconcile_existing("pull-requests", same_tree=True)
        self.assertEqual(result["verdict"], "proposed")
        self.assertEqual(result["branch_url"], FORK_BRANCH_URL)
        self.assertIsNone(result["pull_request_url"])
        self.assertIn("resumed an earlier attempt's branch", result["warnings"])
        self.assertTrue(publish.needs_pull_request(result))

    def test_foreign_branch_stays_a_rejection(self) -> None:
        """A branch with other content is a conflict and is left alone."""
        result = self.reconcile_existing("pull-requests", same_tree=False)
        self.assertEqual(result["verdict"], "rejected")
        self.assertEqual(result["reasons"], ["branch exists"])
        self.assertIsNone(result["branch_url"])

    def test_reconciliation_failure_records_a_result(self) -> None:
        """An error while reconciling still writes result.json and keeps the branch."""
        path = self.write_check(check_json())
        with (
            patch.object(
                publish, "create_branch", side_effect=policy.Rejection("branch exists")
            ),
            patch.object(stale, "closed_attempt", return_value=None),
            patch.object(publish, "branch_matches", return_value=["c" * 40]),
            patch.object(
                publish,
                "existing_pull_request",
                side_effect=github.GitHubError("gh: Server Error (HTTP 502)"),
            ),
            patch.object(publish, "delete_branch") as delete,
            self.assertRaisesRegex(policy.PublishError, "existing branch kept"),
        ):
            publish.run_push(self.push_args(path))
        delete.assert_not_called()
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn("existing branch kept", written["reasons"][-1])

    def named_retry(
        self,
        closed: Any,
        *,
        reset: Any = None,
        matches: list[str] | None = None,
        retry_of: int | None = 161,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Push a check meeting an existing branch; return the result and mocks."""
        path = self.write_check(check_json(retry_of=retry_of))
        with (
            patch.object(
                publish, "create_branch", side_effect=policy.Rejection("branch exists")
            ) as branch,
            patch.object(stale, "closed_attempt", return_value=closed) as lookup,
            patch.object(stale, "reset_branch", side_effect=reset) as moved,
            patch.object(publish, "delete_branch") as delete,
            patch.object(publish, "existing_pull_request", return_value=None),
            patch.object(publish, "replay_commits", return_value=["f" * 40]) as replay,
            patch.object(publish, "branch_matches", return_value=matches) as match,
        ):
            result = publish.run_push(self.push_args(path))
        branch.assert_called_once_with(FORK, BRANCH, BASE)
        delete.assert_not_called()
        mocks = {"lookup": lookup, "reset": moved, "replay": replay, "match": match}
        return result, mocks

    def test_named_retry_resets_its_closed_attempt_branch(self) -> None:
        """The authorised closed attempt's branch moves to the base, then replays."""
        closed = stale.ClosedAttempt(161, "e" * 40)
        result, mocks = self.named_retry(closed)
        mocks["lookup"].assert_called_once_with(REPOSITORY, BRANCH, BOT, FORK)
        mocks["reset"].assert_called_once_with(FORK, BRANCH, "e" * 40, BASE, result)
        mocks["match"].assert_not_called()
        self.assertEqual(result["verdict"], "proposed")
        self.assertEqual(result["commits"], ["f" * 40])
        self.assertEqual(result["branch_url"], FORK_BRANCH_URL)
        self.assertIn(
            "reset the branch of closed pull request #161 from eeeeeee to the "
            "base to retry",
            result["warnings"],
        )
        self.assertTrue(publish.needs_pull_request(result))

    def test_scan_never_resets_a_closed_attempt_branch(self) -> None:
        """Without the selection's retry_of the branch goes to reconcile as before."""
        result, mocks = self.named_retry(
            stale.ClosedAttempt(161, "e" * 40), retry_of=None
        )
        mocks["lookup"].assert_not_called()
        mocks["reset"].assert_not_called()
        mocks["replay"].assert_not_called()
        self.assertEqual(result["verdict"], "rejected")
        self.assertEqual(result["reasons"], ["branch exists"])

    def test_other_closed_attempt_is_not_reset(self) -> None:
        """A branch left by a pull request the selection did not name stays."""
        for closed in (None, stale.ClosedAttempt(170, "e" * 40)):
            with self.subTest(closed=closed):
                result, mocks = self.named_retry(closed)
                mocks["reset"].assert_not_called()
                mocks["replay"].assert_not_called()
                self.assertEqual(result["verdict"], "rejected")

    def test_moved_branch_is_a_conflict(self) -> None:
        """A head that moved after the check is refused and reconciled, not forced."""
        result, mocks = self.named_retry(
            stale.ClosedAttempt(161, "e" * 40),
            reset=policy.Rejection("head moved from eeeeeee since selection"),
        )
        mocks["replay"].assert_not_called()
        mocks["match"].assert_called_once()
        self.assertEqual(result["verdict"], "rejected")
        self.assertEqual(result["reasons"], ["head moved from eeeeeee since selection"])

    def test_failed_reset_keeps_the_branch(self) -> None:
        """A move that did not apply fails the publication and deletes nothing."""
        with self.assertRaisesRegex(policy.PublishError, "branch there is kept"):
            self.named_retry(
                stale.ClosedAttempt(161, "e" * 40),
                reset=policy.PublishError("updateRefs failed: boom"),
            )
        self.assertEqual(self.written_result()["verdict"], "publish-failed")

    def test_failed_replay_after_reset_restores_not_deletes(self) -> None:
        """A replay failing after a reset puts the closed head back, never deletes.

        The move back names the head this run left as beforeOid, so a
        maintainer's push after the reset is never overwritten either.
        """
        closed = stale.ClosedAttempt(161, "e" * 40)
        path = self.write_check(check_json(retry_of=161))

        def replay(_clone: Path, _check: Any, progress: list[str]) -> list[str]:
            progress.append("f" * 40)
            raise policy.PublishError("createCommitOnBranch failed: boom")

        cases: list[tuple[str, object, str | None, str]] = [
            ("restored", {}, None, "branch restored to closed pull request #161"),
            (
                "refused",
                github.GitHubError("Expected branch to point to ffff"),
                "9" * 40,
                f"branch {BRANCH} kept: restoring closed pull request #161",
            ),
        ]
        for outcome, reply, head, note in cases:
            with (
                self.subTest(outcome),
                patch.object(
                    publish,
                    "create_branch",
                    side_effect=policy.Rejection("branch exists"),
                ),
                patch.object(stale, "closed_attempt", return_value=closed),
                patch.object(stale.swap, "repository_id", return_value="R_1"),
                patch.object(github, "graphql", side_effect=[{}, reply]) as call,
                patch.object(reads, "branch_head", return_value=head),
                patch.object(stale.chains, "landed_chain", return_value=["f" * 40]),
                patch.object(publish, "replay_commits", side_effect=replay),
                patch.object(publish, "delete_branch") as delete,
                self.assertRaisesRegex(policy.PublishError, note),
            ):
                publish.run_push(self.push_args(path))
            delete.assert_not_called()
            back = call.call_args_list[1].args[1]["input"]["refUpdates"][0]
            self.assertEqual(
                (back["beforeOid"], back["afterOid"]), ("f" * 40, "e" * 40)
            )
            self.assertEqual(self.written_result()["verdict"], "publish-failed")

    def test_lost_replay_reply_is_read_back_before_restoring(self) -> None:
        """A commit that landed but lost its reply is the head the restore moves from.

        The first commit's reply arrived; the second landed, then the
        transport failed. The branch, read back, holds both of the
        proposal's commits, so the move back names the second as
        beforeOid and applies. A branch holding anything else keeps
        the recorded head, and the compare-and-swap refuses.
        """
        closed = stale.ClosedAttempt(161, "e" * 40)
        path = self.write_check(check_json(retry_of=161))
        landed = compare_reply()
        foreign = json.loads(json.dumps(landed))
        foreign["commits"][1]["author"]["login"] = "mallory"

        def replay(_clone: Path, _check: Any, progress: list[str]) -> list[str]:
            progress.append("1" * 40)
            raise policy.PublishError("createCommitOnBranch failed: unexpected EOF")

        cases: list[tuple[str, dict[str, Any], str]] = [
            ("landed", {"return_value": landed}, "2" * 40),
            ("foreign", {"return_value": foreign}, "1" * 40),
            ("unreadable", {"side_effect": github.GitHubError("gh: 502")}, "1" * 40),
        ]
        for name, read, before in cases:
            with (
                self.subTest(name),
                patch.object(
                    publish,
                    "create_branch",
                    side_effect=policy.Rejection("branch exists"),
                ),
                patch.object(stale, "closed_attempt", return_value=closed),
                patch.object(stale.swap, "repository_id", return_value="R_1"),
                patch.object(github, "graphql", side_effect=[{}, {}]) as call,
                patch.object(github, "api_object", **read),
                patch.object(publish, "replay_commits", side_effect=replay),
                patch.object(publish, "delete_branch") as delete,
                self.assertRaisesRegex(policy.PublishError, "unexpected EOF"),
            ):
                publish.run_push(self.push_args(path))
            delete.assert_not_called()
            back = call.call_args_list[1].args[1]["input"]["refUpdates"][0]
            self.assertEqual((back["beforeOid"], back["afterOid"]), (before, "e" * 40))

    def test_ambiguous_create_keeps_the_branch(self) -> None:
        """A create that failed unclearly never leads to a delete."""
        path = self.write_check(check_json())
        with (
            patch.object(
                publish,
                "create_branch",
                side_effect=policy.PublishError("gh: Bad Gateway (HTTP 502)"),
            ),
            patch.object(publish, "replay_commits") as replay,
            patch.object(publish, "delete_branch") as delete,
            self.assertRaisesRegex(policy.PublishError, "did not confirm"),
        ):
            publish.run_push(self.push_args(path))
        replay.assert_not_called()
        delete.assert_not_called()
        self.assertEqual(self.written_result()["verdict"], "publish-failed")

    def test_unknown_verdict_is_error(self) -> None:
        """A check.json with an unknown verdict is an operational failure."""
        path = self.write_check(check_json(verdict="maybe"))
        with self.assertRaises(policy.PublishError):
            publish.run_push(self.push_args(path))


def target_reads(pull: dict[str, Any] | None = None, head: Any = HEAD) -> Any:
    """A fake ``api_object`` for a revision push: the pull request, branch and fork.

    ``head`` is the bot branch's head, or the error its read raises.
    """

    def read(endpoint: str) -> dict[str, Any]:
        if endpoint.startswith(f"repos/{FORK}/git/ref/heads/"):
            if isinstance(head, Exception):
                raise head
            return {"object": {"type": "commit", "sha": head}}
        if endpoint == f"repos/{FORK}":
            return {"node_id": "R_1"}
        if endpoint == f"repos/{REPOSITORY}/pulls/41":
            return dict(pull or {"state": "open"})
        raise AssertionError(f"unexpected read {endpoint}")

    return read


MERGED_PULL = {"state": "closed", "merged_at": "2026-11-05T02:20:00Z"}
CLOSED_PULL = {"state": "closed", "merged_at": None}
GONE = github.GitHubError("gh: Not Found (HTTP 404)", status=404)


class RecheckPushTest(NoNetworkCase):
    """``run_push`` re-reads the issue before it writes anything."""

    def setUp(self) -> None:
        """Watch the fork writes; each test sets the re-read's answer."""
        super().setUp()
        self.require_fork = patch.object(publish, "require_fork").start()
        self.sync_fork = patch.object(publish, "sync_fork").start()
        self.create = patch.object(publish, "create_branch").start()
        self.addCleanup(patch.stopall)

    def assert_no_write(self) -> None:
        """Neither the fork nor the branch was touched."""
        self.require_fork.assert_not_called()
        self.sync_fork.assert_not_called()
        self.create.assert_not_called()

    def test_closed_issue_refuses_before_any_write(self) -> None:
        """A closed issue is a rejection with no write and no comment."""
        refusal = publish.recheck.Refusal(
            "issue #7 was closed by pull request #304 (u) after this run "
            "selected it; nothing published",
            issue_closed=True,
        )
        path = self.write_check(check_json())
        for mode in ("pull-requests", "branches"):
            with (
                self.subTest(mode=mode),
                patch.object(
                    publish.recheck, "stale_selection", return_value=refusal
                ) as reread,
            ):
                result = publish.run_push(self.push_args(path, mode=mode))
                reread.assert_called_once()
                self.assert_no_write()
                self.assertEqual(result["verdict"], "rejected")
                self.assertEqual(result["reasons"], [refusal.reason])
                self.assertTrue(result["issue_closed"])
                self.assertIsNone(result["branch_url"])
                self.assertFalse(publish.needs_pull_request(result))
                self.assertIsNone(comments.comment_body(result, "https://run"))

    def test_open_issue_refusal_comments_as_a_rejection(self) -> None:
        """A refusal on an open issue keeps the usual rejection comment."""
        refusal = publish.recheck.Refusal(
            "pull request #304 (u) from code-monkey/issue-7 is open; nothing published"
        )
        path = self.write_check(check_json())
        with patch.object(publish.recheck, "stale_selection", return_value=refusal):
            result = publish.run_push(self.push_args(path))
        self.assert_no_write()
        self.assertEqual(result["verdict"], "rejected")
        self.assertNotIn("issue_closed", result)
        self.assertIs(result["author_unlisted"], False)
        body = comments.comment_body(result, "https://run")
        assert body is not None
        self.assertIn("failed a policy check", body)
        self.assertIn("#304", body)

    def test_unlisted_author_refusal_marks_the_result(self) -> None:
        """A listed-author refusal carries the flag that forbids the comment."""
        refusal = publish.recheck.Refusal(
            "issue #7: author_not_listed: issue author mallory is not in "
            "CODE_MONKEY_ISSUE_AUTHORS; nothing published",
            unlisted=True,
        )
        path = self.write_check(check_json())
        with patch.object(publish.recheck, "stale_selection", return_value=refusal):
            result = publish.run_push(self.push_args(path))
        self.assert_no_write()
        self.assertEqual(result["verdict"], "rejected")
        self.assertIs(result["author_unlisted"], True)

    def test_result_carries_the_selections_mode(self) -> None:
        """The comment step re-checks under the selection's mode, never another."""
        refusal = publish.recheck.Refusal("issue #7 was closed; nothing published")
        for recorded, carried in ((False, False), (True, True), ("false", True)):
            path = self.write_check(check_json(only_known_authors=recorded))
            with (
                self.subTest(recorded=recorded),
                patch.object(publish.recheck, "stale_selection", return_value=refusal),
            ):
                result = publish.run_push(self.push_args(path))
                self.assertIs(result["only_known_authors"], carried)
        # A check from before the flag keeps the rule on.
        path = self.write_check(check_json())
        with patch.object(publish.recheck, "stale_selection", return_value=refusal):
            self.assertIs(
                publish.run_push(self.push_args(path))["only_known_authors"], True
            )

    def test_failed_reread_fails_the_step(self) -> None:
        """A re-read that fails is a failed step, never a publish on trust."""
        path = self.write_check(check_json())
        with (
            patch.object(
                publish.recheck,
                "stale_selection",
                side_effect=github.GitHubError("boom (HTTP 502)"),
            ),
            self.assertRaisesRegex(policy.PublishError, "could not re-read issue #7"),
        ):
            publish.run_push(self.push_args(path, mode="branches"))
        self.assert_no_write()
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn("nothing written", written["reasons"][-1])

    def test_no_reread_without_a_write(self) -> None:
        """Dry runs, select mode and other verdicts read nothing."""
        path = self.write_check(check_json())
        rejected = self.write_check(check_json(verdict="abstain"))
        with patch.object(publish.recheck, "stale_selection") as reread:
            publish.run_push(self.push_args(path, dry_run=True))
            publish.run_push(self.push_args(path, mode="select"))
            publish.run_push(self.push_args(rejected))
        reread.assert_not_called()


class RunPushRevisionTest(NoNetworkCase):
    """A revision replays onto a temporary branch, then moves the bot branch."""

    def setUp(self) -> None:
        """The pull request reads as open and the branch at the selected head."""
        super().setUp()
        self.target_at_selection()

    def push_untouched(
        self, pull: dict[str, Any], head: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Push with the pull request reading as ``pull`` and the branch as ``head``.

        Returns the result and the write mocks, none of which may run.
        """
        path = self.write_check(revision_check())
        with (
            patch.object(github, "api_object", side_effect=target_reads(pull, head)),
            patch.object(refs, "require_fork") as fork,
            patch.object(refs, "sync_fork") as sync,
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(refs, "create_branch") as create,
            patch.object(refs, "replay_commits") as replay,
            patch.object(github, "graphql") as gql,
            patch.object(refs, "delete_branch", return_value=None) as delete,
        ):
            result = publish.run_push(self.push_args(path))
        return result, {
            "fork": fork,
            "sync": sync,
            "create": create,
            "replay": replay,
            "graphql": gql,
            "delete": delete,
        }

    def test_a_branch_moved_since_selection_is_refused_before_any_write(self) -> None:
        """Another round moved the branch: rejected, no replay, scratch or swap."""
        result, writes = self.push_untouched({"state": "open"}, "b" * 40)
        self.assertEqual(result["verdict"], "rejected")
        self.assertIn(
            "head moved from eeeeeee to bbbbbbb since selection; nothing forced",
            result["reasons"],
        )
        self.assertIsNone(result["pull_request_url"])
        for name in ("create", "replay", "graphql", "delete"):
            writes[name].assert_not_called()

    def test_a_deleted_branch_is_refused_before_any_write(self) -> None:
        """A 404 on the branch is the branch gone, a rejection, not a failure."""
        result, writes = self.push_untouched({"state": "open"}, GONE)
        self.assertEqual(result["verdict"], "rejected")
        self.assertTrue(
            any(r.startswith("head moved from eeeeeee") for r in result["reasons"])
        )
        for name in ("create", "replay", "graphql"):
            writes[name].assert_not_called()

    def test_a_branch_moved_since_selection_is_superseded(self) -> None:
        """The round lost a race: its result says so, for the footer's token.

        A pull request closed since selection is a rejection the round
        did not lose to another run's push, and is not marked.
        """
        result, _ = self.push_untouched({"state": "open"}, "b" * 40)
        self.assertIs(result["superseded"], True)
        result, _ = self.push_untouched(CLOSED_PULL, HEAD)
        self.assertIs(result["superseded"], False)

    def test_a_swap_refused_for_a_moved_head_is_superseded(self) -> None:
        """The compare-and-swap's own refusal marks the round, as the pre-read does."""
        path = self.write_check(revision_check())
        with (
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(
                publish.revision_publish,
                "move_branch",
                side_effect=policy.Superseded("head moved from e since selection"),
            ),
        ):
            result = publish.run_push(self.push_args(path))
        self.assertEqual(result["verdict"], "rejected")
        self.assertIs(result["superseded"], True)

    def test_a_merged_pull_request_is_a_rejection(self) -> None:
        """Merged, its branch deleted: rejected, nothing written, nothing raised."""
        result, writes = self.push_untouched(MERGED_PULL, GONE)
        self.assertEqual(result["verdict"], "rejected")
        self.assertIn(
            "pull request #41 is merged; nothing to publish", result["reasons"]
        )
        self.assertIsNone(result["pull_request_url"])
        for mock in writes.values():
            mock.assert_not_called()

    def test_published_revision_does_not_carry_the_old_head_review(self) -> None:
        """A newly published head cannot inherit the selected head's verdict."""
        check = revision_check()
        result: dict[str, Any] = {
            "verdict": "proposed",
            "warnings": [],
            "reasons": [],
            "commits": [],
            "review": review_record("clean", commit_id=HEAD),
        }
        args = argparse.Namespace(
            fork_missing=False,
            dry_run=False,
            mode="pull-requests",
            workdir=self.root,
        )

        def unexpected(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("unexpected publish failure")

        with (
            patch.object(
                publish.revision_publish, "closed_pull_request", return_value=None
            ),
            patch.object(publish.recheck, "listed_refusal", return_value=None),
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(
                publish.revision_publish, "already_moved", return_value=[NEW_HEAD]
            ),
        ):
            published = publish.revision_publish.run_push(
                args, check, result, fail=unexpected
            )
        self.assertEqual(published["commits"], [NEW_HEAD])
        self.assertIsNone(published["review"])

    def test_handoff_keeps_the_selected_head_review(self) -> None:
        """A handoff that publishes no head preserves its review context."""
        selected = review_record("failed", commit_id=HEAD)
        result: dict[str, Any] = {
            "verdict": "handoff",
            "warnings": [],
            "reasons": [],
            "commits": [],
            "review": selected,
        }
        args = argparse.Namespace(
            fork_missing=False,
            dry_run=False,
            mode="pull-requests",
            workdir=self.root,
        )

        def unexpected(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("unexpected publish failure")

        published = publish.revision_publish.run_push(
            args, revision_check(), result, fail=unexpected
        )
        self.assertIs(published["review"], selected)

    def test_an_unlisted_issue_author_is_a_rejection(self) -> None:
        """The live re-read refuses before any write when the list no longer admits."""
        self.listed_refusal.return_value = publish.recheck.Refusal(
            "issue #7: author_not_listed: issue author mallory is not in "
            "CODE_MONKEY_ISSUE_AUTHORS; nothing published",
            unlisted=True,
        )
        result, writes = self.push_untouched({"state": "open"}, HEAD)
        self.assertEqual(result["verdict"], "rejected")
        self.assertIn("author_not_listed", result["reasons"][0])
        self.assertIs(result["author_unlisted"], True)
        self.assertIs(result["superseded"], False)
        for mock in writes.values():
            mock.assert_not_called()

    def test_a_closed_pull_request_is_a_rejection(self) -> None:
        """Closed unmerged, its branch still there: rejected, nothing written."""
        result, writes = self.push_untouched(CLOSED_PULL, HEAD)
        self.assertEqual(result["verdict"], "rejected")
        self.assertIn(
            "pull request #41 is closed; nothing to publish", result["reasons"]
        )
        for mock in writes.values():
            mock.assert_not_called()

    def test_the_branch_at_the_selected_head_is_swapped(self) -> None:
        """The pre-read matches: replay, swap from the recorded head, cleanup."""
        path = self.write_check(revision_check())

        with (
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(refs, "create_branch") as create,
            patch.object(refs, "replay_commits", return_value=[NEW_HEAD]),
            patch.object(github, "graphql", return_value={}) as gql,
            patch.object(refs, "delete_branch", return_value=None),
        ):
            result = publish.run_push(self.push_args(path))
        self.assertEqual(result["verdict"], "proposed")
        self.assertEqual(result["commits"], [NEW_HEAD])
        create.assert_called_once()
        update = gql.call_args.args[1]["input"]["refUpdates"][0]
        self.assertEqual(update["beforeOid"], HEAD)
        self.assertEqual(update["afterOid"], NEW_HEAD)

    def test_a_failed_head_read_still_fails_the_job(self) -> None:
        """A 502 on the pre-read is not absence: the job fails, nothing moves."""
        path = self.write_check(revision_check())
        bad = github.GitHubError("Bad Gateway (HTTP 502)", status=502)
        with (
            patch.object(github, "api_object", side_effect=target_reads(head=bad)),
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(publish.revision_publish, "move_branch") as move,
            self.assertRaises(policy.PublishError),
        ):
            publish.run_push(self.push_args(path))
        move.assert_not_called()
        self.assertEqual(self.written_result()["verdict"], "publish-failed")

    def test_a_move_after_the_pre_read_stays_unknown(self) -> None:
        """A generic swap error with the branch at neither head is for a human."""
        path = self.write_check(revision_check())

        generic = github.GitHubError("gh: Something went wrong while executing")
        with (
            patch.object(reads, "branch_head", return_value="b" * 40),
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(refs, "create_branch"),
            patch.object(refs, "replay_commits", return_value=[NEW_HEAD]),
            patch.object(github, "graphql", side_effect=generic),
            patch.object(refs, "delete_branch", return_value=None),
            self.assertRaises(policy.PublishError) as raised,
        ):
            publish.run_push(self.push_args(path))
        self.assertIsInstance(
            raised.exception.__cause__, publish.revision_publish.SwapUnknown
        )
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertTrue(any("unknown" in r for r in written["reasons"]))
        self.assertFalse(any("unchanged" in r for r in written["reasons"]))

    def test_missing_fork_fails_the_revision_before_any_read(self) -> None:
        """Without a fork there is no fork token, so the push reads nothing."""
        path = self.write_check(revision_check())
        with (
            patch.object(github, "api_object") as read,
            patch.object(refs, "sync_fork") as sync,
            patch.object(publish.revision_publish, "move_branch") as move,
            self.assertRaisesRegex(policy.PublishError, "does not exist"),
        ):
            publish.run_push(self.push_args(path, fork_missing=True))
        read.assert_not_called()
        sync.assert_not_called()
        move.assert_not_called()
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn("Prepare forks", written["reasons"][-1])
        self.assertIn("branch is unchanged", written["reasons"][-1])

    def test_revision_moves_the_branch_and_records_the_pull_request(self) -> None:
        """Sync, temporary branch, replay, compare-and-swap, cleanup; the PR is known."""
        path = self.write_check(revision_check())
        with (
            patch.object(refs, "require_fork") as fork,
            patch.object(refs, "sync_fork") as sync,
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(
                publish.revision_publish, "move_branch", return_value=[NEW_HEAD]
            ) as move,
        ):
            result = publish.run_push(self.push_args(path))
        fork.assert_called_once()
        sync.assert_called_once()
        move.assert_called_once()
        self.assertEqual(result["verdict"], "proposed")
        self.assertEqual(result["commits"], [NEW_HEAD])
        self.assertEqual(
            result["pull_request_url"], f"https://github.com/{REPOSITORY}/pull/41"
        )
        self.assertEqual(result["branch_url"], FORK_BRANCH_URL)
        self.assertEqual(result["round"], 2)
        self.assertFalse(publish.needs_pull_request(result))

    def test_retry_adopts_the_round_already_on_the_branch(self) -> None:
        """A rerun after the swap succeeded finds its own chain and moves nothing.

        The swap's beforeOid names the pre-round head, so replaying
        again would refuse the bot's own earlier publication; the
        branch that already holds the verified chain is adopted, as
        the new-issue path adopts its branch, and the round goes on
        to its replies and the review gate.
        """
        path = self.write_check(revision_check())
        chain = ["c" * 40, NEW_HEAD]
        with (
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=chain) as matches,
            patch.object(publish.revision_publish, "move_branch") as move,
        ):
            result = publish.run_push(self.push_args(path))
        move.assert_not_called()
        self.assertEqual(
            matches.call_args.args,
            (FORK, "code-monkey/issue-7", BASE, revision_check()["commits"], BOT),
        )
        self.assertEqual(result["verdict"], "proposed")
        self.assertEqual(result["commits"], chain)
        self.assertEqual(
            result["pull_request_url"], f"https://github.com/{REPOSITORY}/pull/41"
        )
        self.assertTrue(any("earlier attempt" in w for w in result["warnings"]))
        # A branch holding anything else goes to the swap, which decides.
        with (
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(
                publish.revision_publish, "move_branch", return_value=[NEW_HEAD]
            ) as move,
        ):
            result = publish.run_push(self.push_args(path))
        move.assert_called_once()
        self.assertEqual(result["commits"], [NEW_HEAD])

    def test_moved_head_is_a_rejection_not_a_failure(self) -> None:
        """A head that changed since selection is refused, nothing forced."""
        path = self.write_check(revision_check())
        with (
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(
                publish.revision_publish,
                "move_branch",
                side_effect=policy.Rejection("head moved from e to f"),
            ),
        ):
            result = publish.run_push(self.push_args(path))
        self.assertEqual(result["verdict"], "rejected")
        self.assertIn("head moved from e to f", result["reasons"])
        self.assertIsNone(result["pull_request_url"])


class SupersededResultTest(NoNetworkCase):
    """The check's superseded stand-down reaches the result (issue #154)."""

    def test_a_stood_down_abstention_is_superseded(self) -> None:
        """The push reads nothing for an abstention and carries the flag on."""
        stood_down = revision_check(
            verdict="abstain", reasons=[MOVED_REASON], commits=[], superseded=True
        )
        result = publish.run_push(self.push_args(self.write_check(stood_down)))
        self.assertEqual(result["verdict"], "abstain")
        self.assertIs(result["superseded"], True)
        plain = revision_check(verdict="abstain", reasons=["no"], commits=[])
        result = publish.run_push(self.push_args(self.write_check(plain)))
        self.assertIs(result["superseded"], False)

    def test_the_superseded_rounds_before_reach_the_result(self) -> None:
        """The ceiling's readers find the stale count beside the round."""
        stood_down = revision_check(
            verdict="abstain", reasons=["no"], commits=[], stale_rounds=5
        )
        result = publish.run_push(self.push_args(self.write_check(stood_down)))
        self.assertEqual((result["round"], result["stale_rounds"]), (2, 5))
        plain = revision_check(verdict="abstain", reasons=["no"], commits=[])
        result = publish.run_push(self.push_args(self.write_check(plain)))
        self.assertEqual(result["stale_rounds"], 0)

    def test_the_pull_request_opening_reaches_the_result(self) -> None:
        """The comment step recounts the history from where the selector did."""
        opened = "2026-11-01T00:00:00Z"
        stood_down = revision_check(
            verdict="abstain", reasons=["no"], commits=[], pull_opened_at=opened
        )
        result = publish.run_push(self.push_args(self.write_check(stood_down)))
        self.assertEqual(result["pull_opened_at"], opened)
        plain = revision_check(verdict="abstain", reasons=["no"], commits=[])
        result = publish.run_push(self.push_args(self.write_check(plain)))
        self.assertIsNone(result["pull_opened_at"])


class HandoffTest(NoNetworkCase):
    """A handoff writes replies and nothing else; the gate and the move are skipped."""

    def test_push_does_nothing_and_names_the_pull_request(self) -> None:
        """No sync, no move: the branch is untouched; respond gets the pull request."""
        path = self.write_check(revision_check(verdict="handoff", commits=[]))
        with (
            patch.object(refs, "require_fork") as fork,
            patch.object(publish.revision_publish, "move_branch") as move,
            patch.object(review, "pull_head") as head,
        ):
            result = publish.run_push(self.push_args(path))
        fork.assert_not_called()
        move.assert_not_called()
        # No token in the push step for a handoff: no read either.
        head.assert_not_called()
        self.assertEqual(result["verdict"], "handoff")
        self.assertEqual(
            result["pull_request_url"], f"https://github.com/{REPOSITORY}/pull/41"
        )
        self.assertEqual(result["commits"], [])
        self.assertFalse(publish.needs_pull_request(result))

    def respond_handoff(
        self, head: Any, pull: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run ``respond`` on a handoff; the pull request reads as ``pull`` at ``head``.

        ``pull`` is the pull request's state, open when not given.
        """
        check = self.write_check(
            revision_check(
                verdict="handoff",
                commits=[],
                responses=[
                    {
                        "thread_id": "PRRT_1",
                        "comment_id": 100,
                        "reply": "Disputed.",
                        "resolve": False,
                    }
                ],
            )
        )
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    verdict="handoff",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[],
                    round=2,
                )
            ),
            encoding="utf-8",
        )
        lookup = (
            patch.object(review, "pull_head", side_effect=head)
            if isinstance(head, Exception)
            else patch.object(review, "pull_head", return_value=head)
        )
        with (
            patch.object(
                publish.revision_publish.threads_of, "read_thread", return_value=[]
            ),
            patch.object(publish.revision_publish, "reply", return_value=None) as reply,
            patch.object(publish.revision_publish, "resolve"),
            lookup as read,
            patch.object(
                github, "api_object", return_value=dict(pull or {"state": "open"})
            ),
            redirect_stdout(io.StringIO()),
        ):
            try:
                publish.main(
                    [
                        "respond",
                        "--result",
                        str(result),
                        "--check",
                        str(check),
                        "--output",
                        str(result),
                    ]
                )
            except SystemExit as exc:
                # main() turns a PublishError into the step's failure.
                error: BaseException | None = exc
            else:
                error = None
        # A pull request no longer open stands the round down before
        # its head is read.
        if (pull or {}).get("state", "open") == "open":
            read.assert_called_once_with(REPOSITORY, 41)
        stored = json.loads(result.read_text(encoding="utf-8"))
        stored["_replied"] = reply.call_count
        stored["_error"] = error
        return stored

    def test_a_handoff_for_a_moved_head_is_refused(self) -> None:
        """A push during the session makes the handoff stale: rejected, not posted.

        The push step holds no token for a handoff (no fork mint), so
        the guard runs in ``respond``, with the pull request token,
        before any reply goes up.
        """
        stored = self.respond_handoff("f" * 40)
        self.assertEqual(stored["verdict"], "rejected")
        self.assertTrue(any("head moved" in r for r in stored["reasons"]))
        self.assertEqual(stored["_replied"], 0)
        self.assertIsNone(stored["_error"])
        # The head still the recorded one: the handoff stands and answers.
        stored = self.respond_handoff(HEAD)
        self.assertEqual(stored["verdict"], "handoff")
        self.assertEqual(stored["_replied"], 1)
        # The head unreadable: a failure, never a handoff on trust.
        stored = self.respond_handoff(github.GitHubError("unreachable"))
        self.assertEqual(stored["verdict"], "publish-failed")
        self.assertEqual(stored["_replied"], 0)
        self.assertIsInstance(stored["_error"], SystemExit)

    def test_a_handoff_for_a_moved_head_is_superseded(self) -> None:
        """A handoff refused for a moved head lost a race; a closed one did not."""
        self.assertIs(self.respond_handoff("f" * 40)["superseded"], True)
        self.assertIs(self.respond_handoff(HEAD, CLOSED_PULL).get("superseded"), None)
        self.assertIs(self.respond_handoff(HEAD).get("superseded"), None)

    def test_a_handoff_on_a_merged_pull_request_is_refused(self) -> None:
        """Merged at the selected head: rejected, no reply, nothing raised."""
        stored = self.respond_handoff(HEAD, MERGED_PULL)
        self.assertEqual(stored["verdict"], "rejected")
        self.assertIn(
            "pull request #41 is merged; nothing to publish", stored["reasons"]
        )
        self.assertIsNone(stored["pull_request_url"])
        self.assertEqual(stored["_replied"], 0)
        self.assertIsNone(stored["_error"])

    def test_a_handoff_for_an_unlisted_issue_author_is_refused(self) -> None:
        """The live list check guards the replies; an unreadable issue fails."""
        self.listed_refusal.return_value = publish.recheck.Refusal(
            "issue #7: editor_not_listed: issue body last edited by mallory, "
            "who is not in CODE_MONKEY_ISSUE_AUTHORS; nothing published"
        )
        stored = self.respond_handoff(HEAD)
        self.assertEqual(stored["verdict"], "rejected")
        self.assertTrue(any("editor_not_listed" in r for r in stored["reasons"]))
        self.assertIs(stored["author_unlisted"], True)
        self.assertIsNone(stored["pull_request_url"])
        self.assertEqual(stored["_replied"], 0)
        self.assertIsNone(stored["_error"])
        self.listed_refusal.return_value = None
        self.listed_refusal.side_effect = github.GitHubError("unreachable")
        stored = self.respond_handoff(HEAD)
        self.assertEqual(stored["verdict"], "publish-failed")
        self.assertEqual(stored["_replied"], 0)
        self.assertIsInstance(stored["_error"], SystemExit)

    def test_a_handoff_on_a_closed_pull_request_is_refused(self) -> None:
        """Closed unmerged at the selected head: rejected, no reply."""
        stored = self.respond_handoff(HEAD, CLOSED_PULL)
        self.assertEqual(stored["verdict"], "rejected")
        self.assertIn(
            "pull request #41 is closed; nothing to publish", stored["reasons"]
        )
        self.assertIsNone(stored["pull_request_url"])
        self.assertEqual(stored["_replied"], 0)
        self.assertIsNone(stored["_error"])

    def test_respond_posts_replies_for_a_handoff(self) -> None:
        """Replies reach the threads, nothing is resolved, the body is left alone."""
        check = self.write_check(
            revision_check(
                verdict="handoff",
                commits=[],
                responses=[
                    {
                        "thread_id": "PRRT_1",
                        "comment_id": 100,
                        "reply": "Disputed.",
                        "resolve": False,
                    }
                ],
            )
        )
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    verdict="handoff",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[],
                    round=2,
                )
            ),
            encoding="utf-8",
        )
        with (
            patch.object(
                publish.revision_publish.threads_of, "read_thread", return_value=[]
            ),
            patch.object(publish.revision_publish, "reply", return_value=None) as reply,
            patch.object(publish.revision_publish, "resolve") as resolve,
            patch.object(publish.revision_publish, "update_pull_request") as update,
            patch.object(review, "pull_head", return_value=HEAD),
            patch.object(github, "api_object", return_value={"state": "open"}),
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                [
                    "respond",
                    "--result",
                    str(result),
                    "--check",
                    str(check),
                    "--output",
                    str(result),
                ]
            )
        reply.assert_called_once()
        resolve.assert_not_called()
        update.assert_not_called()

    def test_handoff_comment(self) -> None:
        """The issue hears that the agent handed the pull request back."""
        text = (
            comments.comment_body(
                result_json(
                    verdict="handoff", round=2, reasons=["Both findings are wrong."]
                ),
                "",
            )
            or ""
        )
        self.assertIn("Round 2", text)
        self.assertIn("handed", text)
        self.assertIn("Both findings are wrong.", text)
        self.assertIn("a maintainer", text)
        self.assertIn(f"https://github.com/{REPOSITORY}/pull/8", text)

    def test_handoff_comment_discloses_failed_replies(self) -> None:
        """A reply that did not post is said so, not claimed to be on its thread."""
        result = result_json(
            verdict="handoff",
            round=2,
            reasons=["Wrong."],
            responded={"replied": 1, "already": 0, "resolved": 0, "failed": 2},
        )
        text = comments.comment_body(result, "https://x/run") or ""
        self.assertIn("2 of its replies did not post", text)
        self.assertIn("https://x/run", text)
        self.assertNotIn("Its replies are on the threads", text)
        # All posted: the plain sentence.
        result["responded"] = {"replied": 3, "already": 0, "resolved": 0, "failed": 0}
        text = comments.comment_body(result, "https://x/run") or ""
        self.assertIn("Its replies are on the threads", text)

    def test_handoff_comment_carries_the_round_summary(self) -> None:
        """The agent's summary of what it disputed reaches the issue, defused."""
        text = (
            comments.comment_body(
                result_json(
                    verdict="handoff",
                    round=2,
                    reasons=["Both findings are wrong."],
                    round_summary="Thread one misreads the lock; @ops decides.",
                ),
                "",
            )
            or ""
        )
        self.assertIn("Thread one misreads the lock", text)
        self.assertNotIn("@ops", text)

    def test_check_warnings_survive_every_early_return(self) -> None:
        """An unanswered-thread warning reaches the result when nothing is pushed."""
        warning = "1 thread left unanswered; they stay open for a human"
        cases: tuple[tuple[dict[str, Any], str, bool], ...] = (
            (
                revision_check(verdict="handoff", commits=[], warnings=[warning]),
                "pull-requests",
                False,
            ),
            (revision_check(warnings=[warning]), "pull-requests", True),
            (revision_check(warnings=[warning]), "branches", False),
        )
        for check, mode, dry_run in cases:
            with (
                self.subTest(verdict=check["verdict"], mode=mode, dry_run=dry_run),
                patch.object(refs, "require_fork"),
                patch.object(publish.revision_publish, "move_branch"),
            ):
                path = self.write_check(check)
                result = publish.run_push(
                    self.push_args(path, mode=mode, dry_run=dry_run)
                )
            self.assertIn(warning, result["warnings"])

    def test_check_warnings_reach_a_moved_round_once(self) -> None:
        """A revision's check warning appears once beside the move's own."""
        self.target_at_selection()
        warning = "last hook run did not exit 0 (exit 1): `prek run`"
        path = self.write_check(revision_check(warnings=[warning]))

        def move(_clone: Path, check: dict[str, Any]) -> list[str]:
            check["warnings"].append("branch x stays")
            return ["f" * 40]

        with (
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(publish.revision_publish, "move_branch", side_effect=move),
        ):
            result = publish.run_push(self.push_args(path))
        self.assertEqual(result["verdict"], "proposed")
        self.assertEqual(result["warnings"], [warning, "branch x stays"])
        self.assertIn("last hook run did not exit 0", reporting.report_row(result))

    def test_branches_mode_publishes_no_revision(self) -> None:
        """A branch-only run never moves a live pull request's head."""
        path = self.write_check(revision_check())
        with (
            patch.object(refs, "require_fork") as fork,
            patch.object(publish.revision_publish, "move_branch") as move,
        ):
            result = publish.run_push(self.push_args(path, mode="branches"))
        fork.assert_not_called()
        move.assert_not_called()
        self.assertEqual(result["verdict"], "proposed")
        self.assertTrue(any("pull-requests mode" in w for w in result["warnings"]))

    def test_cleanup_warning_survives_an_operational_failure(self) -> None:
        """A scratch branch left after a failed replay reaches the written result."""
        self.target_at_selection()
        path = self.write_check(revision_check())

        def move(_clone: Path, check: dict[str, Any]) -> list[str]:
            check.setdefault("warnings", []).append("branch x stays")
            raise policy.PublishError("replay broke")

        with (
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(publish.revision_publish, "move_branch", side_effect=move),
            self.assertRaises(policy.PublishError),
        ):
            publish.run_push(self.push_args(path))
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn("branch x stays", written["warnings"])
        self.assertTrue(any("unchanged" in r for r in written["reasons"]))

    def test_an_unknown_swap_outcome_is_not_called_unchanged(self) -> None:
        """When the branch may have moved, the failure says so rather than deny it."""
        self.target_at_selection()
        path = self.write_check(revision_check())
        with (
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(
                publish.revision_publish,
                "move_branch",
                side_effect=publish.revision_publish.SwapUnknown(
                    "updateRefs outcome unknown: the branch reads as b"
                ),
            ),
            self.assertRaises(policy.PublishError),
        ):
            publish.run_push(self.push_args(path))
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertTrue(any("unknown" in r for r in written["reasons"]))
        self.assertFalse(any("unchanged" in r for r in written["reasons"]))

    def test_cleanup_warning_survives_a_failed_swap(self) -> None:
        """A scratch branch left after a failed move is reported, not lost."""
        self.target_at_selection()
        path = self.write_check(revision_check())

        def move(_clone: Path, check: dict[str, Any]) -> list[str]:
            check.setdefault("warnings", []).append("branch x stays")
            raise policy.Rejection("head moved")

        with (
            patch.object(refs, "require_fork"),
            patch.object(refs, "sync_fork"),
            patch.object(refs, "branch_matches", return_value=None),
            patch.object(publish.revision_publish, "move_branch", side_effect=move),
        ):
            result = publish.run_push(self.push_args(path))
        self.assertEqual(result["verdict"], "rejected")
        self.assertIn("branch x stays", result["warnings"])


class RunRespondTest(NoNetworkCase):
    """``publish.py respond`` answers the threads and updates the description."""

    def test_replies_resolves_and_updates(self) -> None:
        """Each response posts and resolves as marked; the body and title follow."""
        check = self.write_check(revision_check())
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[NEW_HEAD],
                    round=2,
                )
            ),
            encoding="utf-8",
        )
        with (
            patch.object(review, "pull_head", return_value=NEW_HEAD),
            patch.object(
                publish.revision_publish.threads_of, "read_thread", return_value=[]
            ),
            patch.object(publish.revision_publish, "reply", return_value=None) as reply,
            patch.object(
                publish.revision_publish, "resolve", return_value=None
            ) as resolve,
            patch.object(
                publish.revision_publish, "update_pull_request", return_value=None
            ) as update,
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                [
                    "respond",
                    "--result",
                    str(result),
                    "--check",
                    str(check),
                    "--output",
                    str(result),
                ]
            )
        self.assertEqual(reply.call_count, 2)
        self.assertEqual(
            [c.args[1:3] for c in reply.call_args_list], [(41, 100), (41, 101)]
        )
        resolve.assert_called_once_with(REPOSITORY, "PRRT_1")
        update.assert_called_once()
        stored = json.loads(result.read_text(encoding="utf-8"))
        self.assertEqual(
            stored["responded"],
            {"replied": 2, "already": 0, "resolved": 1, "failed": 0},
        )

    def test_check_json_carries_the_held_words(self) -> None:
        """The held words cross check.json, so the push records them pending."""
        model = import_module("proposal_model")
        entry = {
            "repository": REPOSITORY,
            "number": 7,
            "branch": BRANCH,
            "base_sha": BASE,
            "default_branch": "main",
            "fork_org": FORK_ORG,
            "fork_repository": FORK,
            "task": "revise",
            "rebase_sha": BASE,
            "pull_request": {"number": 41, "url": "u", "head_sha": HEAD},
            "round": 2,
            "threads": [
                {
                    "thread_id": "PRRT_h",
                    "comment_id": 100,
                    "resolved": True,
                    "maintainer_latest": "2026-10-02T00:00:00Z",
                },
                {"thread_id": "PRRT_1", "comment_id": 101, "resolved": False},
            ],
        }
        data = json.loads(json.dumps(model.Check.from_entry("repo-7", entry).to_json()))
        args = argparse.Namespace(
            run_attempt=1, author_session="", dry_run=False, mode="pull-requests"
        )
        self.assertEqual(
            publish.base_result(args, data)["pending"], "2026-10-02T00:00:00Z"
        )

    def test_abstention_result_keeps_head_bound_review_state(self) -> None:
        """A missing or failed selected review reaches the outcome footer."""
        model = import_module("proposal_model")
        entry = {
            "repository": REPOSITORY,
            "number": 7,
            "branch": BRANCH,
            "base_sha": BASE,
            "default_branch": "main",
            "fork_org": FORK_ORG,
            "fork_repository": FORK,
            "task": "revise",
            "rebase_sha": BASE,
            "round": 2,
            "pull_request": {"number": 41, "url": "u", "head_sha": HEAD},
        }
        args = argparse.Namespace(
            run_attempt=1, author_session="", dry_run=False, mode="pull-requests"
        )
        for selected, refused, token in (
            (None, False, "pending"),
            (None, True, "pending/not-requested"),
            (review_record("failed", commit_id=HEAD), False, "failed"),
        ):
            with self.subTest(token=token):
                check = model.Check.from_entry(
                    "repo-7",
                    {
                        **entry,
                        "review": selected,
                        "review_request_refused": refused,
                    },
                ).to_json()
                result = publish.base_result(args, {**check, "verdict": "abstain"})
                self.assertEqual(result["review"]["commit_id"], HEAD)
                self.assertEqual(review_outcome.review_token(result), token)

    def test_an_unanswered_resolved_thread_stays_pending(self) -> None:
        """A word whose reply was left out or refused is the footer's ``pending``.

        The push records every carried word as pending; the respond
        step clears each word whose reply is on its thread.
        """
        threads = [
            {"thread_id": "PRRT_1", "comment_id": 100, "held": "2026-10-02T00:00:00Z"},
            {"thread_id": "PRRT_2", "comment_id": 101, "held": "2026-10-04T00:00:00Z"},
            # The agent wrote no response for this one.
            {"thread_id": "PRRT_3", "comment_id": 102, "held": "2026-10-03T00:00:00Z"},
        ]
        data = revision_check(threads=threads)
        args = argparse.Namespace(
            run_attempt=1, author_session="", dry_run=False, mode="pull-requests"
        )
        pushed = publish.base_result(args, data)
        self.assertEqual(pushed["pending"], "2026-10-02T00:00:00Z")
        check = self.write_check(data)
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[NEW_HEAD],
                    round=2,
                    pending=pushed["pending"],
                )
            ),
            encoding="utf-8",
        )

        def reply(_repo: str, _number: int, comment_id: int, _body: str) -> None:
            if comment_id == 101:
                raise github.GitHubError("refused")

        with (
            patch.object(review, "pull_head", return_value=NEW_HEAD),
            patch.object(
                publish.revision_publish.threads_of, "read_thread", return_value=[]
            ),
            patch.object(publish.revision_publish, "reply", reply),
            patch.object(publish.revision_publish, "resolve", return_value=None),
            patch.object(
                publish.revision_publish, "update_pull_request", return_value=None
            ),
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                [
                    "respond",
                    "--result",
                    str(result),
                    "--check",
                    str(check),
                    "--output",
                    str(result),
                ]
            )
        stored = json.loads(result.read_text(encoding="utf-8"))
        self.assertEqual(stored["responded"]["failed"], 1)
        self.assertEqual(stored["pending"], "2026-10-03T00:00:00Z")

    def test_a_user_copying_the_marker_clears_no_pending_word(self) -> None:
        """A user with the App's login and this round's marker is not its reply.

        The publisher posts the real reply; when GitHub refuses it, the
        word stays pending, so the next selection hears the thread.
        """
        marker = (
            "<!-- code-monkey reply round=2 session=39115306869"
            " seen=2026-10-03T00:00:00Z -->"
        )
        held = "2026-10-02T00:00:00Z"
        threads = [{"thread_id": "PRRT_1", "comment_id": 100, "held": held}]
        data = revision_check(
            threads=threads, responses=revision_check()["responses"][:1]
        )
        check = self.write_check(data)
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[NEW_HEAD],
                    round=2,
                    pending=held,
                )
            ),
            encoding="utf-8",
        )
        impostor = [
            {
                "author": {"login": "code-monkey", "__typename": "User"},
                "body": f"Fixed.\n\n{marker}",
            }
        ]
        with (
            patch.object(review, "pull_head", return_value=NEW_HEAD),
            patch.object(
                publish.revision_publish.threads_of,
                "read_thread",
                return_value=impostor,
            ),
            patch.object(
                publish.revision_publish,
                "reply",
                side_effect=github.GitHubError("refused"),
            ) as reply,
            patch.object(publish.revision_publish, "resolve", return_value=None),
            patch.object(
                publish.revision_publish, "update_pull_request", return_value=None
            ),
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                [
                    "respond",
                    "--result",
                    str(result),
                    "--check",
                    str(check),
                    "--output",
                    str(result),
                ]
            )
        reply.assert_called()
        stored = json.loads(result.read_text(encoding="utf-8"))
        self.assertEqual(
            (stored["responded"]["already"], stored["responded"]["failed"]), (0, 1)
        )
        self.assertEqual(stored["pending"], held)

    def test_an_unlisted_issue_gets_no_proposal_answers(self) -> None:
        """The live list check guards a proposal's replies and description.

        A refusal records ``author_unlisted``; a failed read a warning.
        Neither writes, and the published verdict and commits stand.
        """
        refusal = publish.recheck.Refusal(
            "issue #7: author_not_listed: issue opened by mallory, who is not "
            "in CODE_MONKEY_ISSUE_AUTHORS; nothing published",
            unlisted=True,
        )
        check = self.write_check(revision_check())
        for listed, unlisted, warning in (
            ({"return_value": refusal}, True, "author_not_listed"),
            (
                {"side_effect": github.GitHubError("unreachable")},
                False,
                "could not re-read the issue's author",
            ),
        ):
            result = self.root / "result.json"
            result.write_text(
                json.dumps(
                    result_json(
                        key="repo-7",
                        pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                        commits=[NEW_HEAD],
                        round=2,
                    )
                ),
                encoding="utf-8",
            )
            with (
                patch.object(publish.recheck, "listed_refusal", **listed),
                patch.object(review, "pull_head", return_value=NEW_HEAD),
                patch.object(publish.revision_publish, "reply") as reply,
                patch.object(publish.revision_publish, "resolve") as resolve,
                patch.object(publish.revision_publish, "update_pull_request") as update,
                redirect_stdout(io.StringIO()),
            ):
                publish.main(
                    [
                        "respond",
                        "--result",
                        str(result),
                        "--check",
                        str(check),
                        "--output",
                        str(result),
                    ]
                )
            reply.assert_not_called()
            resolve.assert_not_called()
            update.assert_not_called()
            stored = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(stored["verdict"], "proposed")
            self.assertEqual(stored["commits"], [NEW_HEAD])
            self.assertIs(stored.get("author_unlisted", False), unlisted)
            self.assertTrue(any(warning in w for w in stored["warnings"]))
            self.assertEqual(stored["responded"]["replied"], 0)

    def test_rerun_posts_no_reply_twice(self) -> None:
        """A retry finds the round's reply already on a thread and posts it no more.

        The reply's last line is a round marker; a bot-authored comment
        ending with it means the earlier attempt posted. The resolve
        still runs, since a resolve lost after the reply is its own
        retry, and resolving a resolved thread changes nothing.
        """
        check = self.write_check(revision_check())
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[NEW_HEAD],
                    round=2,
                )
            ),
            encoding="utf-8",
        )
        marker = (
            "<!-- code-monkey reply round=2 session=39115306869"
            " seen=2026-10-03T00:00:00Z -->"
        )
        threads = {
            "PRRT_1": [
                {"author": {"login": "copilot-pull-request-reviewer"}, "body": "Fix."},
                {
                    "author": {"login": "code-monkey", "__typename": "Bot"},
                    "body": f"Fixed.\n\n{marker}",
                },
            ],
            # An older round's reply, another session's at the same
            # round, and a human quoting the marker mid-body, are not
            # this session's reply.
            "PRRT_2": [
                {"author": {"login": "copilot-pull-request-reviewer"}, "body": "Fix."},
                {
                    "author": {"login": "code-monkey", "__typename": "Bot"},
                    "body": "Earlier.\n\n<!-- code-monkey reply round=1 session=1 -->",
                },
                {
                    "author": {"login": "code-monkey", "__typename": "Bot"},
                    "body": "Disputed.\n\n<!-- code-monkey reply round=2 "
                    "session=39115306868 seen=2026-10-03T00:00:00Z -->",
                },
                {"author": {"login": "maintainer"}, "body": f"{marker} is the marker"},
            ],
        }

        def read(thread_id: str) -> list[dict[str, Any]]:
            return threads[thread_id]

        with (
            patch.object(review, "pull_head", return_value=NEW_HEAD),
            patch.object(publish.revision_publish.threads_of, "read_thread", read),
            patch.object(publish.revision_publish, "reply", return_value=None) as reply,
            patch.object(
                publish.revision_publish, "resolve", return_value=None
            ) as resolve,
            patch.object(
                publish.revision_publish, "update_pull_request", return_value=None
            ),
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                [
                    "respond",
                    "--result",
                    str(result),
                    "--check",
                    str(check),
                    "--output",
                    str(result),
                ]
            )
        self.assertEqual([c.args[2] for c in reply.call_args_list], [101])
        resolve.assert_called_once_with(REPOSITORY, "PRRT_1")
        stored = json.loads(result.read_text(encoding="utf-8"))
        self.assertEqual(
            stored["responded"],
            {"replied": 1, "already": 1, "resolved": 1, "failed": 0},
        )

    def test_a_thread_too_long_to_read_is_a_warning(self) -> None:
        """A bounded read that fails leaves its thread alone; the rest go on."""
        check = self.write_check(revision_check())
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[NEW_HEAD],
                    round=2,
                )
            ),
            encoding="utf-8",
        )
        selection_error = publish.revision_publish.threads_of.reads.SelectionError

        def read(thread_id: str) -> list[dict[str, Any]]:
            if thread_id == "PRRT_1":
                raise selection_error("thread PRRT_1 holds more comments than read")
            return []

        with (
            patch.object(review, "pull_head", return_value=NEW_HEAD),
            patch.object(publish.revision_publish.threads_of, "read_thread", read),
            patch.object(publish.revision_publish, "reply", return_value=None) as reply,
            patch.object(publish.revision_publish, "resolve") as resolve,
            patch.object(
                publish.revision_publish, "update_pull_request", return_value=None
            ) as update,
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                [
                    "respond",
                    "--result",
                    str(result),
                    "--check",
                    str(check),
                    "--output",
                    str(result),
                ]
            )
        self.assertEqual([c.args[2] for c in reply.call_args_list], [101])
        resolve.assert_not_called()
        update.assert_called_once()
        stored = json.loads(result.read_text(encoding="utf-8"))
        self.assertEqual(stored["responded"]["failed"], 1)
        self.assertEqual(stored["responded"]["replied"], 1)
        self.assertTrue(any("PRRT_1" in w for w in stored["warnings"]))

    def test_a_moved_head_stops_the_responses(self) -> None:
        """Another run moved the head after this swap: no reply, no description edit.

        The compare-and-swap guards the branch move alone; the writes
        after it would resolve threads and replace a newer description
        with this round's. The result keeps its publication.
        """
        check = self.write_check(revision_check())
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[NEW_HEAD],
                    round=2,
                )
            ),
            encoding="utf-8",
        )
        for head in ("f" * 40, github.GitHubError("unreachable")):
            lookup = (
                patch.object(review, "pull_head", side_effect=head)
                if isinstance(head, Exception)
                else patch.object(review, "pull_head", return_value=head)
            )
            with (
                self.subTest(head=str(head)[:7]),
                patch.object(
                    publish.revision_publish.threads_of, "read_thread", return_value=[]
                ),
                lookup,
                patch.object(publish.revision_publish, "reply") as reply,
                patch.object(publish.revision_publish, "resolve") as resolve,
                patch.object(publish.revision_publish, "update_pull_request") as update,
                redirect_stdout(io.StringIO()),
            ):
                publish.main(
                    [
                        "respond",
                        "--result",
                        str(result),
                        "--check",
                        str(check),
                        "--output",
                        str(result),
                    ]
                )
            reply.assert_not_called()
            resolve.assert_not_called()
            update.assert_not_called()
            stored = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(stored["verdict"], "proposed")
            self.assertEqual(stored["commits"], [NEW_HEAD])
            self.assertTrue(
                any(
                    "head" in w and "moved" in w or "could not read" in w
                    for w in stored["warnings"]
                )
            )

    def respond_with_heads(self, heads: list[str]) -> tuple[Any, Any, Any, Any]:
        """Run respond while successive head reads return ``heads``.

        Returns the reply, update, sleep and head mocks, the stored
        result being left in ``self.root / "result.json"``.
        """
        check = self.write_check(revision_check())
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[NEW_HEAD],
                    round=2,
                )
            ),
            encoding="utf-8",
        )
        with (
            patch.object(review, "pull_head", side_effect=heads) as head,
            patch.object(
                publish.revision_publish.threads_of, "read_thread", return_value=[]
            ),
            patch.object(publish.revision_publish.time, "sleep") as sleep,
            patch.object(publish.revision_publish, "reply", return_value=None) as reply,
            patch.object(publish.revision_publish, "resolve", return_value=None),
            patch.object(
                publish.revision_publish, "update_pull_request", return_value=None
            ) as update,
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                [
                    "respond",
                    "--result",
                    str(result),
                    "--check",
                    str(check),
                    "--output",
                    str(result),
                ]
            )
        return reply, update, sleep, head

    def test_a_lagging_head_read_is_retried(self) -> None:
        """The pull request still names the pre-round head: read again, then answer.

        GitHub's pull request object lags the ref update, so a read
        straight after the swap can return the head the round began
        from. That is not another run's move.
        """
        reply, update, sleep, head = self.respond_with_heads([HEAD, NEW_HEAD])
        self.assertEqual(head.call_count, 2)
        sleep.assert_called_once_with(publish.revision_publish.LAG_BACKOFF_SECONDS[0])
        self.assertEqual(reply.call_count, 2)
        update.assert_called_once()
        stored = json.loads((self.root / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["responded"]["replied"], 2)
        self.assertFalse(any("moved" in w for w in stored["warnings"]))

    def test_a_head_that_never_catches_up_is_skipped(self) -> None:
        """Every retry still reads the pre-round head: warn, naming both, and skip."""
        backoff = publish.revision_publish.LAG_BACKOFF_SECONDS
        reply, update, sleep, head = self.respond_with_heads(
            [HEAD] * (len(backoff) + 1)
        )
        self.assertEqual(head.call_count, len(backoff) + 1)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], list(backoff))
        reply.assert_not_called()
        update.assert_not_called()
        stored = json.loads((self.root / "result.json").read_text(encoding="utf-8"))
        warning = next(w for w in stored["warnings"] if "no reply posted" in w)
        self.assertIn(f"round's tip {NEW_HEAD[:7]}", warning)
        self.assertIn(f"previous head {HEAD[:7]}", warning)

    def test_an_unrelated_head_is_skipped_without_retry(self) -> None:
        """A head that is neither the tip nor the pre-round head is a genuine move."""
        other = "f" * 40
        reply, update, sleep, head = self.respond_with_heads([other])
        self.assertEqual(head.call_count, 1)
        sleep.assert_not_called()
        reply.assert_not_called()
        update.assert_not_called()
        stored = json.loads((self.root / "result.json").read_text(encoding="utf-8"))
        warning = next(w for w in stored["warnings"] if "no reply posted" in w)
        self.assertIn(f"round's tip {NEW_HEAD[:7]}", warning)
        self.assertIn(f"to {other[:7]}", warning)

    def test_a_failed_reply_is_a_warning_and_the_rest_proceed(self) -> None:
        """One refused write does not stop the others or fail the step."""
        check = self.write_check(revision_check())
        result = self.root / "result.json"
        result.write_text(
            json.dumps(
                result_json(
                    key="repo-7",
                    pull_request_url=f"https://github.com/{REPOSITORY}/pull/41",
                    commits=[NEW_HEAD],
                    round=2,
                )
            ),
            encoding="utf-8",
        )
        with (
            patch.object(review, "pull_head", return_value=NEW_HEAD),
            patch.object(
                publish.revision_publish.threads_of, "read_thread", return_value=[]
            ),
            patch.object(
                publish.revision_publish,
                "reply",
                side_effect=[github.GitHubError("boom (HTTP 500)"), None],
            ),
            patch.object(publish.revision_publish, "resolve", return_value=None),
            patch.object(
                publish.revision_publish, "update_pull_request", return_value=None
            ),
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                [
                    "respond",
                    "--result",
                    str(result),
                    "--check",
                    str(check),
                    "--output",
                    str(result),
                ]
            )
        stored = json.loads(result.read_text(encoding="utf-8"))
        self.assertEqual(stored["responded"]["failed"], 1)
        self.assertTrue(any("PRRT_1" in w for w in stored["warnings"]))


class RunRetitleTest(NoNetworkCase):
    """``publish.py retitle`` sets a revision's title before the branch moves."""

    def retitle(
        self,
        check_data: dict[str, Any],
        current: str,
        head: str = HEAD,
        chain: list[str] | None = None,
    ) -> Any:
        """Run retitle against a pull request titled ``current`` at ``head``.

        The fork branch reads at ``head`` too.
        """
        check = self.write_check(check_data)
        self.record = self.root / "retitle.json"
        pull = {"state": "open", "title": current}
        with (
            patch.object(github, "api_object", side_effect=target_reads(pull, head)),
            patch.object(review, "pull_head", return_value=head),
            patch.object(refs, "branch_matches", return_value=chain),
            patch.object(github, "api_write", return_value={}) as write,
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                ["retitle", "--check", str(check), "--record", str(self.record)]
            )
        return write

    def restore(self, result: dict[str, Any] | None, head: str, current: str) -> Any:
        """Run restore-title after a push whose result is ``result``; return the PATCH mock."""
        path = self.root / "result.json"
        if result is not None:
            path.write_text(json.dumps(result), encoding="utf-8")
        with (
            patch.object(github, "api_object", return_value={"title": current}),
            patch.object(review, "pull_head", return_value=head),
            patch.object(github, "api_write", return_value={}) as write,
            redirect_stdout(io.StringIO()),
        ):
            publish.main(
                [
                    "restore-title",
                    "--record",
                    str(self.record),
                    "--result",
                    str(path),
                ]
            )
        return write

    def test_a_failed_push_restores_the_title(self) -> None:
        """A retitle the push did not earn is taken back, when the head is still ours."""
        self.retitle(revision_check(pr_title="Fix: New subject"), "Fix: Old")
        self.assertTrue(self.record.is_file())
        # The push failed with the branch unchanged: restore.
        write = self.restore(
            result_json(
                verdict="publish-failed",
                reasons=["x; the pull request branch is unchanged"],
            ),
            HEAD,
            "Fix: New subject",
        )
        write.assert_called_once_with(
            "PATCH", f"repos/{REPOSITORY}/pulls/41", {"title": "Fix: Old"}
        )
        # No result at all: the push never ran to a result; restore too.
        self.retitle(revision_check(pr_title="Fix: New subject"), "Fix: Old")
        (self.root / "result.json").unlink(missing_ok=True)
        write = self.restore(None, HEAD, "Fix: New subject")
        write.assert_called_once()
        # Published, an unknown swap, a moved head or a title someone
        # else set since: nothing is touched.
        for result, head, current in (
            (
                result_json(verdict="proposed", commits=[NEW_HEAD]),
                NEW_HEAD,
                "Fix: New subject",
            ),
            (
                result_json(
                    verdict="publish-failed",
                    reasons=["updateRefs failed: outcome unknown"],
                ),
                HEAD,
                "Fix: New subject",
            ),
            (
                result_json(verdict="rejected", reasons=["head moved"]),
                "f" * 40,
                "Fix: New subject",
            ),
            (result_json(verdict="publish-failed", reasons=["x"]), HEAD, "Fix: Theirs"),
        ):
            with self.subTest(
                verdict=result["verdict"], head=head[:4], current=current
            ):
                self.retitle(revision_check(pr_title="Fix: New subject"), "Fix: Old")
                write = self.restore(result, head, current)
                write.assert_not_called()
        # A retitle that wrote nothing leaves nothing to restore.
        self.retitle(revision_check(pr_title="Fix: Both"), "Fix: Both")
        write = self.restore(result_json(verdict="publish-failed"), HEAD, "Fix: Both")
        write.assert_not_called()

    def test_an_unlisted_issue_author_keeps_the_title(self) -> None:
        """The live list check runs before the title write; a refusal writes nothing."""
        self.listed_refusal.return_value = publish.recheck.Refusal(
            "issue #7: author_not_listed: issue author mallory is not in "
            "CODE_MONKEY_ISSUE_AUTHORS; nothing published"
        )
        write = self.retitle(revision_check(pr_title="Fix: New subject"), "Fix: Old")
        write.assert_not_called()
        self.assertFalse(self.record.is_file())
        self.listed_refusal.return_value = None
        write = self.retitle(revision_check(pr_title="Fix: New subject"), "Fix: Old")
        write.assert_called_once()

    def test_retitle_record_carries_the_mode(self) -> None:
        """The restore re-checks under the mode the round ran with."""
        for recorded in (False, True):
            check = revision_check(
                pr_title="Fix: New subject", only_known_authors=recorded
            )
            with self.subTest(recorded=recorded):
                self.retitle(check, "Fix: Old")
                record = json.loads(self.record.read_text(encoding="utf-8"))
                self.assertIs(record["only_known_authors"], recorded)

    def test_an_unlisted_issue_author_restores_no_title(self) -> None:
        """A list refusal, recorded by the push or read live, keeps the round's title."""
        check = revision_check(pr_title="Fix: New subject", issue_authors=["alice"])
        self.retitle(check, "Fix: Old")
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(record["issue"], check["issue"])
        self.assertEqual(record["issue_authors"], check["issue_authors"])
        refused = result_json(verdict="rejected", reasons=["author_not_listed"])
        refused["author_unlisted"] = True
        self.listed_refusal.reset_mock()
        write = self.restore(refused, HEAD, "Fix: New subject")
        write.assert_not_called()
        self.listed_refusal.assert_not_called()
        # No push result: the restore re-reads the list before writing.
        self.listed_refusal.return_value = publish.recheck.Refusal(
            "issue #7: editor_not_listed: issue body last edited by mallory",
            unlisted=True,
        )
        (self.root / "result.json").unlink(missing_ok=True)
        write = self.restore(None, HEAD, "Fix: New subject")
        write.assert_not_called()
        self.assertEqual(self.listed_refusal.call_args.args[0]["issue"], check["issue"])
        self.listed_refusal.return_value = None
        self.listed_refusal.side_effect = github.GitHubError("unreachable")
        titles = import_module("revision_title")
        with (
            patch.object(titles, "set_title") as set_title,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            self.restore(None, HEAD, "Fix: New subject")
        set_title.assert_not_called()

    def test_a_lost_retitle_reply_is_still_restored(self) -> None:
        """The record is written before the PATCH, so a lost reply loses no rollback.

        GitHub may apply the title and time out on the reply; the step
        then fails and the push never runs. The restore reads the
        record, finds the new title in place over the old head, and
        gives the old one back.
        """
        check = self.write_check(revision_check(pr_title="Fix: New subject"))
        self.record = self.root / "retitle.json"
        pull = {"state": "open", "title": "Fix: Old"}
        with (
            patch.object(github, "api_object", side_effect=target_reads(pull)),
            patch.object(review, "pull_head", return_value=HEAD),
            patch.object(
                github, "api_write", side_effect=github.GitHubError("timed out")
            ) as lost,
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            publish.main(
                ["retitle", "--check", str(check), "--record", str(self.record)]
            )
        # The read-back found the old title: never sent again (issue #100).
        lost.assert_called_once()
        self.assertTrue(self.record.is_file())
        (self.root / "result.json").unlink(missing_ok=True)
        write = self.restore(None, HEAD, "Fix: New subject")
        write.assert_called_once_with(
            "PATCH", f"repos/{REPOSITORY}/pulls/41", {"title": "Fix: Old"}
        )
        # The PATCH never applied: the old title is in place; nothing written.
        write = self.restore(None, HEAD, "Fix: Old")
        write.assert_not_called()

    def test_a_stale_dispatch_retitles_nothing(self) -> None:
        """A head that moved since selection is another session's; the title stays.

        The swap will refuse the stale branch update; the title must
        not be left behind. A retry after this run's own push finds
        the head at its verified chain and may still retitle.
        """
        write = self.retitle(
            revision_check(pr_title="Fix: New subject"), "Fix: Old", head="f" * 40
        )
        write.assert_not_called()
        write = self.retitle(
            revision_check(pr_title="Fix: New subject"),
            "Fix: Old",
            head=NEW_HEAD,
            chain=["c" * 40, NEW_HEAD],
        )
        write.assert_called_once()

    def retitle_gone(
        self, pull: dict[str, Any], head: str, tip: Any = GONE
    ) -> tuple[Any, str]:
        """Retitle with the pull request as ``pull`` at ``head``.

        The fork branch reads as ``tip``: by default deleted, else the
        commit it holds or the error its read raises.
        """
        check = self.write_check(revision_check(pr_title="Fix: New subject"))
        self.record = self.root / "retitle.json"
        out = io.StringIO()
        with (
            patch.object(github, "api_object", side_effect=target_reads(pull, tip)),
            patch.object(review, "pull_head", return_value=head),
            patch.object(refs, "branch_matches", side_effect=GONE),
            patch.object(github, "api_write", return_value={}) as write,
            redirect_stdout(out),
        ):
            publish.main(
                ["retitle", "--check", str(check), "--record", str(self.record)]
            )
        return write, out.getvalue()

    def test_a_merged_pull_request_keeps_its_title(self) -> None:
        """Merged, its branch deleted: the title is left alone and nothing raises."""
        write, out = self.retitle_gone(dict(MERGED_PULL, title="Fix: Old"), "f" * 40)
        write.assert_not_called()
        self.assertIn("retitle: pull request #41 is merged; title left alone", out)
        self.assertFalse(self.record.is_file())

    def test_a_closed_pull_request_keeps_its_title(self) -> None:
        """Closed at the selected head: nothing to retitle for."""
        write, out = self.retitle_gone(dict(CLOSED_PULL, title="Fix: Old"), HEAD)
        write.assert_not_called()
        self.assertIn("retitle: pull request #41 is closed; title left alone", out)

    def test_a_deleted_branch_keeps_the_title(self) -> None:
        """An open pull request whose branch reads 404: left alone, no failure."""
        write, out = self.retitle_gone({"state": "open", "title": "Fix: Old"}, "f" * 40)
        write.assert_not_called()
        self.assertIn("title left alone", out)

    def test_a_deleted_branch_at_the_selected_head_keeps_the_title(self) -> None:
        """The pull request still reports the selected head; its branch reads 404.

        The pull request's head can lag a deleted branch, and the push
        will refuse the round, so the title must not move either.
        """
        write, out = self.retitle_gone({"state": "open", "title": "Fix: Old"}, HEAD)
        write.assert_not_called()
        self.assertIn(
            "retitle: branch code-monkey/issue-7 is gone; title left alone", out
        )
        self.assertFalse(self.record.is_file())

    def test_a_branch_ahead_of_the_pull_request_keeps_the_title(self) -> None:
        """The branch moved while the pull request still reports the selected head."""
        write, out = self.retitle_gone(
            {"state": "open", "title": "Fix: Old"}, HEAD, tip="b" * 40
        )
        write.assert_not_called()
        self.assertIn("retitle: branch moved to bbbbbbb; title left alone", out)

    def test_a_failed_branch_read_fails_the_retitle(self) -> None:
        """A 502 on the branch read is not absence: the step fails, nothing written."""
        with self.assertRaises(SystemExit):
            self.retitle_gone(
                {"state": "open", "title": "Fix: Old"},
                HEAD,
                tip=github.GitHubError("gh: Bad Gateway (HTTP 502)", status=502),
            )
        self.assertFalse(self.record.is_file())

    def test_a_changed_subject_retitles_before_the_push(self) -> None:
        """The Semantic Pull Request check runs on the push; the title must lead it."""
        write = self.retitle(revision_check(pr_title="Fix: New subject"), "Fix: Old")
        write.assert_called_once_with(
            "PATCH", f"repos/{REPOSITORY}/pulls/41", {"title": "Fix: New subject"}
        )
        # Already right: nothing written.
        write = self.retitle(revision_check(pr_title="Fix: Both"), "Fix: Both")
        write.assert_not_called()
        # Not a revision, or not a proposal: nothing to do.
        write = self.retitle(check_json(), "x")
        write.assert_not_called()
        write = self.retitle(revision_check(verdict="handoff", commits=[]), "x")
        write.assert_not_called()


class RunOpenTest(NoNetworkCase):
    """``run_open`` raises the pull request for a branch ``push`` left in the fork."""

    def test_nothing_to_open_is_a_no_op(self) -> None:
        """Dry runs, non-proposed, already-opened and branches-mode results pass."""
        check = self.write_check(check_json())
        for result in (
            result_json(pull_request_url=None, dry_run=True),
            result_json(pull_request_url=None, verdict="rejected"),
            result_json(),
            result_json(pull_request_url=None, mode="branches"),
            result_json(pull_request_url=None, branch_url=None),
        ):
            with patch.object(publish, "open_pull_request") as pull:
                self.assertEqual(
                    publish.run_open(self.open_args(result, check)), result
                )
            pull.assert_not_called()

    def test_mismatched_key_is_error(self) -> None:
        """A result for another proposal is never paired with this check."""
        check = self.write_check(check_json(key="other-1"))
        with self.assertRaisesRegex(policy.PublishError, "different proposals"):
            publish.run_open(self.open_args(result_json(), check))

    def test_opens_and_records_url_and_warning(self) -> None:
        """A successful open records the URL and any labelling warning."""
        check = self.write_check(check_json())
        with patch.object(
            publish,
            "open_pull_request",
            return_value=("https://x/pull/1", "could not label the pull request: x"),
        ) as pull:
            result = publish.run_open(
                self.open_args(result_json(pull_request_url=None), check)
            )
        self.assertEqual(pull.call_args.args[0]["fork_org"], FORK_ORG)
        self.assertEqual(result["pull_request_url"], "https://x/pull/1")
        self.assertEqual(result["warnings"], ["could not label the pull request: x"])
        self.assertEqual(result["branch_url"], FORK_BRANCH_URL)

    def test_lost_reply_is_recovered_by_lookup(self) -> None:
        """A PR POST whose reply is lost is looked up, not failed."""
        check = self.write_check(check_json())
        with (
            patch.object(
                publish,
                "open_pull_request",
                side_effect=github.GitHubError("gh timed out after 60 seconds"),
            ),
            patch.object(
                publish, "existing_pull_request", return_value="https://x/pull/9"
            ) as lookup,
        ):
            result = publish.run_open(
                self.open_args(result_json(pull_request_url=None), check)
            )
        lookup.assert_called_once_with(REPOSITORY, BRANCH, BOT, FORK)
        self.assertEqual(result["verdict"], "proposed")
        self.assertEqual(result["pull_request_url"], "https://x/pull/9")
        self.assertTrue(any("pull request exists" in w for w in result["warnings"]))

    def test_failure_keeps_the_fork_branch(self) -> None:
        """A failed open records publish-failed and leaves the fork branch."""
        check = self.write_check(check_json())
        with (
            patch.object(
                publish,
                "open_pull_request",
                side_effect=github.GitHubError("boom (HTTP 502)"),
            ),
            patch.object(publish, "existing_pull_request", return_value=None),
            patch.object(publish, "delete_branch") as delete,
            self.assertRaisesRegex(policy.PublishError, "fork branch kept"),
        ):
            publish.run_open(self.open_args(result_json(pull_request_url=None), check))
        delete.assert_not_called()
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn("fork branch kept for the next run", written["reasons"][-1])
        self.assertEqual(written["branch_url"], FORK_BRANCH_URL)
        self.assertIsNone(written["pull_request_url"])

    def test_pull_request_already_exists_is_a_rejection(self) -> None:
        """A 422 naming an existing pull request that is not the bot's rejects."""
        check = self.write_check(check_json())
        exists = github.GitHubError(
            "gh: Validation Failed (HTTP 422): PullRequest custom: A pull request "
            "already exists for lfreleng-bot-forks:code-monkey/issue-7.",
            422,
        )
        with (
            patch.object(publish, "open_pull_request", side_effect=exists),
            patch.object(publish, "existing_pull_request", return_value=None),
            patch.object(publish, "delete_branch") as delete,
        ):
            result = publish.run_open(
                self.open_args(result_json(pull_request_url=None), check)
            )
        delete.assert_not_called()
        self.assertEqual(result["verdict"], "rejected")
        self.assertIn("already exists", result["reasons"][-1])
        self.assertIn("fork branch kept", result["reasons"][-1])
        self.assertIsNone(result["pull_request_url"])
        other = github.GitHubError("gh: Validation Failed (HTTP 422): base invalid")
        with (
            patch.object(publish, "open_pull_request", side_effect=other),
            patch.object(publish, "existing_pull_request", return_value=None),
            self.assertRaisesRegex(policy.PublishError, "fork branch kept"),
        ):
            publish.run_open(self.open_args(result_json(pull_request_url=None), check))

    def test_an_unlisted_issue_opens_no_pull_request(self) -> None:
        """The live list check guards the open; an unreadable issue fails it.

        Either way the fork branch stays and nothing is opened.
        """
        check = self.write_check(check_json())
        self.listed_refusal.return_value = publish.recheck.Refusal(
            "issue #7: editor_not_listed: issue body last edited by mallory, "
            "who is not in CODE_MONKEY_ISSUE_AUTHORS; nothing published",
            unlisted=True,
        )
        with (
            patch.object(publish, "open_pull_request") as pull,
            patch.object(publish, "delete_branch") as delete,
        ):
            result = publish.run_open(
                self.open_args(result_json(pull_request_url=None), check)
            )
        pull.assert_not_called()
        delete.assert_not_called()
        self.assertEqual(result["verdict"], "rejected")
        self.assertIs(result["author_unlisted"], True)
        self.assertIn("editor_not_listed", result["reasons"][-1])
        self.assertIn("fork branch kept", result["reasons"][-1])
        self.assertIsNone(result["pull_request_url"])
        self.listed_refusal.return_value = None
        self.listed_refusal.side_effect = github.GitHubError("unreachable")
        with (
            patch.object(publish, "open_pull_request") as pull,
            patch.object(publish, "delete_branch") as delete,
            self.assertRaisesRegex(policy.PublishError, "fork branch kept"),
        ):
            publish.run_open(self.open_args(result_json(pull_request_url=None), check))
        pull.assert_not_called()
        delete.assert_not_called()
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn("could not re-read the issue's author", written["reasons"][-1])

    def test_unknown_pr_state_keeps_the_branch(self) -> None:
        """PR call and lookup both failing: keep the branch, record the failure."""
        check = self.write_check(check_json())
        with (
            patch.object(
                publish,
                "open_pull_request",
                side_effect=github.GitHubError("gh timed out after 60 seconds"),
            ),
            patch.object(
                publish,
                "existing_pull_request",
                side_effect=github.GitHubError("gh: Server Error (HTTP 502)"),
            ),
            self.assertRaisesRegex(policy.PublishError, "fork branch kept"),
        ):
            publish.run_open(self.open_args(result_json(pull_request_url=None), check))
        written = self.written_result()
        self.assertEqual(written["verdict"], "publish-failed")
        self.assertIn(
            "could not tell whether the pull request exists", written["reasons"][-1]
        )


class CreateBranchTest(NoNetworkCase):
    """``create_branch`` distinguishes an existing branch from other failures."""

    def test_success(self) -> None:
        """The ref is created at the base SHA."""
        with patch.object(github, "api_write", return_value={}) as write:
            publish.create_branch(REPOSITORY, BRANCH, BASE)
        write.assert_called_once_with(
            "POST",
            f"repos/{REPOSITORY}/git/refs",
            {"ref": f"refs/heads/{BRANCH}", "sha": BASE},
        )

    def test_already_exists_is_rejection(self) -> None:
        """A 422 naming an existing reference is a Rejection."""
        error = github.GitHubError("gh: Reference already exists (HTTP 422)")
        with (
            patch.object(github, "api_write", side_effect=error),
            self.assertRaisesRegex(policy.Rejection, "already exists"),
        ):
            publish.create_branch(REPOSITORY, BRANCH, BASE)

    def test_other_errors_are_operational(self) -> None:
        """Any other failure, including an unrelated 422, is a PublishError."""
        for message in ("gh: Forbidden (HTTP 403)", "gh: Validation Failed (HTTP 422)"):
            with (
                self.subTest(message=message),
                patch.object(
                    github, "api_write", side_effect=github.GitHubError(message)
                ),
                self.assertRaises(policy.PublishError),
            ):
                publish.create_branch(REPOSITORY, BRANCH, BASE)


class DeleteBranchTest(NoNetworkCase):
    """``delete_branch`` is best effort and reports rather than raises."""

    def test_deletes_via_git_refs(self) -> None:
        """The ref endpoint receives a DELETE for the branch."""
        with patch.object(github, "run_gh", return_value="") as run:
            self.assertIsNone(publish.delete_branch("o/r", "code-monkey/issue-1"))
        self.assertEqual(
            run.call_args.args[0],
            [
                "api",
                "--method",
                "DELETE",
                "repos/o/r/git/refs/heads/code-monkey/issue-1",
            ],
        )

    def test_absent_branch_is_a_clean_rollback(self) -> None:
        """Nothing to delete after an ambiguous create is not a leftover."""
        for message in (
            "gh: Not Found (HTTP 404)",
            "gh: Reference does not exist (HTTP 422)",
        ):
            with (
                self.subTest(message=message),
                patch.object(github, "run_gh", side_effect=github.GitHubError(message)),
            ):
                self.assertIsNone(publish.delete_branch("o/r", "b"))

    def test_failure_becomes_a_note(self) -> None:
        """A failed delete returns text for the result instead of raising."""
        with patch.object(
            github, "run_gh", side_effect=github.GitHubError("nope (HTTP 403)")
        ):
            note = publish.delete_branch("o/r", "b")
        self.assertIsNotNone(note)
        self.assertIn("could not be removed", note or "")


def compare_reply(**overrides: Any) -> dict[str, Any]:
    """A compare API reply matching check_json's two commits."""
    data: dict[str, Any] = {
        "merge_base_commit": {"sha": BASE},
        "behind_by": 0,
        "ahead_by": 2,
        "commits": [
            {
                "sha": f"{i}" * 40,
                "parents": [{"sha": BASE if i == 1 else f"{i - 1}" * 40}],
                "author": {"login": BOT},
                "commit": {
                    "message": f"{c['headline']}\n\n{c['body']}",
                    "verification": {"verified": True},
                    "tree": {"sha": c["tree"]},
                },
            }
            for i, c in enumerate(check_json()["commits"], start=1)
        ],
    }
    data.update(overrides)
    return data


class BranchMatchesTest(NoNetworkCase):
    """``branch_matches`` adopts only the chain the replay would make."""

    def matches(self, reply: dict[str, Any]) -> bool:
        """Run the check against a canned compare reply."""
        with patch.object(github, "api_object", return_value=reply) as read:
            found = publish.branch_matches(
                REPOSITORY, BRANCH, BASE, check_json()["commits"], BOT
            )
        # The branch name carries a slash, which the compare path needs
        # encoded; an unencoded one fails reconciliation on retry.
        self.assertEqual(
            read.call_args.args[0],
            f"repos/{REPOSITORY}/compare/{BASE}...code-monkey%2Fissue-7",
        )
        return found

    def test_exact_chain_matches(self) -> None:
        """Bot-authored, Verified commits with the checked messages match."""
        self.assertTrue(self.matches(compare_reply()))

    def test_any_deviation_is_a_conflict(self) -> None:
        """A foreign author, an unsigned commit, another message or base fails."""
        good = compare_reply()["commits"]

        def edit(index: int, **changes: Any) -> list[dict[str, Any]]:
            commits = json.loads(json.dumps(good))
            for key, value in changes.items():
                if key == "login":
                    commits[index]["author"]["login"] = value
                elif key == "verified":
                    commits[index]["commit"]["verification"]["verified"] = value
                elif key == "tree":
                    commits[index]["commit"]["tree"]["sha"] = value
                elif key == "parents":
                    commits[index]["parents"] = value
                else:
                    commits[index]["commit"]["message"] = value
            return commits

        for label, reply in (
            ("author", compare_reply(commits=edit(0, login="mallory"))),
            ("unsigned", compare_reply(commits=edit(1, verified=False))),
            ("message", compare_reply(commits=edit(0, message="Fix: Other"))),
            ("base", compare_reply(merge_base_commit={"sha": "9" * 40})),
            ("extra commit", compare_reply(ahead_by=3)),
            ("behind", compare_reply(behind_by=1)),
            ("other content", compare_reply(commits=edit(1, tree="9" * 40))),
            ("other parent", compare_reply(commits=edit(1, parents=[{"sha": BASE}]))),
            (
                "merge",
                compare_reply(
                    commits=edit(0, parents=[{"sha": BASE}, {"sha": "5" * 40}])
                ),
            ),
        ):
            with self.subTest(case=label):
                self.assertFalse(self.matches(reply))

    def test_leading_part_lands_but_does_not_match(self) -> None:
        """A replay stopped short is a landed chain, never the whole proposal."""
        commits = check_json()["commits"]
        partial = compare_reply(ahead_by=1, commits=compare_reply()["commits"][:1])
        empty = compare_reply(ahead_by=0, commits=[])
        for reply, chain in ((partial, ["1" * 40]), (empty, [])):
            with (
                self.subTest(chain=chain),
                patch.object(github, "api_object", return_value=reply),
            ):
                landed = stale.chains.landed_chain(
                    REPOSITORY, BRANCH, BASE, commits, BOT
                )
                whole = publish.branch_matches(REPOSITORY, BRANCH, BASE, commits, BOT)
            self.assertEqual(landed, chain)
            self.assertIsNone(whole)
        with patch.object(github, "api_object", return_value=compare_reply()):
            self.assertEqual(
                stale.chains.landed_chain(REPOSITORY, BRANCH, BASE, commits, BOT),
                ["1" * 40, "2" * 40],
            )


class ExistingPullRequestTest(NoNetworkCase):
    """``existing_pull_request`` finds the bot's own open PR from the fork."""

    def pr(self, login: str, head: str) -> dict[str, Any]:
        """A pulls API entry."""
        return {
            "html_url": f"https://x/pull/{login}",
            "user": {"login": login},
            "head": {"repo": {"full_name": head}},
        }

    def test_bot_pr_from_fork_found(self) -> None:
        """Only the bot's PR whose head repository is the fork counts."""
        entries = [
            self.pr("mallory", FORK),
            self.pr(BOT, REPOSITORY),
            self.pr(BOT, "someone-else/repo"),
            self.pr(BOT, FORK.upper()),
        ]
        with patch.object(reads, "api_page", return_value=entries) as read:
            url = publish.existing_pull_request(REPOSITORY, BRANCH, BOT, FORK)
        self.assertEqual(url, f"https://x/pull/{BOT}")
        self.assertIn(f"head={FORK_ORG}:{BRANCH}", read.call_args.args[0])
        self.assertIn("state=open", read.call_args.args[0])

    def test_someone_elses_pr_is_not_ours(self) -> None:
        """A human's PR from the same fork branch is not an earlier attempt."""
        with patch.object(reads, "api_page", return_value=[self.pr("mallory", FORK)]):
            self.assertIsNone(
                publish.existing_pull_request(REPOSITORY, BRANCH, BOT, FORK)
            )


class ClosedAttemptTest(NoNetworkCase):
    """``closed_attempt`` names only the bot's own closed, unchanged attempt."""

    HEAD = "d" * 40

    def pr(
        self,
        number: int,
        *,
        state: str = "closed",
        merged: bool = False,
        login: str = BOT,
        head: str = FORK,
        sha: str = HEAD,
    ) -> dict[str, Any]:
        """A pulls API entry."""
        return {
            "number": number,
            "state": state,
            "merged_at": "2026-11-01T00:00:00Z" if merged else None,
            "user": {"login": login},
            "head": {"sha": sha, "repo": {"full_name": head}},
        }

    def closed(self, entries: list[dict[str, Any]], tip: str = HEAD) -> Any:
        """Run the lookup with the fork branch at ``tip``."""
        with (
            patch.object(github, "api_list", return_value=entries) as page,
            patch.object(reads, "branch_head", return_value=tip) as head,
        ):
            found = stale.closed_attempt(REPOSITORY, BRANCH, BOT, FORK)
        endpoint = page.call_args.args[0]
        self.assertIn("state=all", endpoint)
        self.assertIn("head=lfreleng-bot-forks%3Acode-monkey%2Fissue-7", endpoint)
        if head.called:
            head.assert_called_once_with(FORK, BRANCH)
        return found

    def test_bot_closed_unmerged_and_unchanged(self) -> None:
        """The bot's closed pull request at the branch tip names the leftover."""
        self.assertEqual(
            self.closed([self.pr(161)]), stale.ClosedAttempt(161, self.HEAD)
        )

    def test_other_heads_are_ignored(self) -> None:
        """A pull request from another repository's branch does not count."""
        entries = [self.pr(5, state="open", head=REPOSITORY), self.pr(161)]
        self.assertEqual(self.closed(entries), stale.ClosedAttempt(161, self.HEAD))

    def test_every_page_is_read(self) -> None:
        """An open pull request past a full page of closed ones keeps the branch."""
        recent = [self.pr(n, sha="e" * 40) for n in range(300, 200, -1)]
        older = self.pr(7, state="open")
        with (
            patch.object(
                github, "run_gh", return_value=json.dumps([recent, [older]])
            ) as run,
            patch.object(reads, "branch_head", return_value="e" * 40) as head,
        ):
            self.assertIsNone(stale.closed_attempt(REPOSITORY, BRANCH, BOT, FORK))
        self.assertIn("--paginate", run.call_args.args[0])
        head.assert_not_called()

    def test_shared_head_names_the_newest_pull_request(self) -> None:
        """Two closed pull requests at one head name the newer, as selection does."""
        for entries in (
            [self.pr(170), self.pr(161)],
            [self.pr(161), self.pr(170)],
        ):
            with self.subTest([e["number"] for e in entries]):
                self.assertEqual(
                    self.closed(entries), stale.ClosedAttempt(170, self.HEAD)
                )

    def test_anything_else_is_not_ours_to_remove(self) -> None:
        """Open, merged, foreign, moved or absent: the branch stays."""
        cases = {
            "open": [self.pr(161, state="open")],
            "merged": [self.pr(161, merged=True)],
            "someone else's": [self.pr(161, login="mallory")],
            "open beside closed": [self.pr(160), self.pr(161, state="open")],
            "moved since": [self.pr(161, sha="e" * 40)],
            "no pull request": [],
        }
        for name, entries in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.closed(entries))


class ResetBranchTest(NoNetworkCase):
    """``reset_branch`` moves the branch only from the head it checked."""

    CHECKED = "e" * 40

    def reset(self, **graphql: Any) -> tuple[dict[str, Any], Any]:
        """Run the reset with the given GraphQL behaviour; return result and mock."""
        result: dict[str, Any] = {"warnings": []}
        with (
            patch.object(stale.swap, "repository_id", return_value="R_1"),
            patch.object(github, "graphql", **graphql) as call,
        ):
            stale.reset_branch(FORK, BRANCH, self.CHECKED, BASE, result)
        return result, call

    def test_compare_and_swap_from_the_checked_head(self) -> None:
        """The move names the checked head as beforeOid and the base as afterOid."""
        _, call = self.reset(return_value={})
        update = call.call_args.args[1]["input"]
        self.assertEqual(update["repositoryId"], "R_1")
        self.assertEqual(
            update["refUpdates"],
            [
                {
                    "name": f"refs/heads/{BRANCH}",
                    "afterOid": BASE,
                    "beforeOid": self.CHECKED,
                    "force": True,
                }
            ],
        )

    def test_moved_head_is_refused(self) -> None:
        """A push after the check makes the swap refuse: a rejection, nothing forced."""
        refusal = github.GitHubError("Expected branch to point to eeee")
        with (
            patch.object(reads, "branch_head", return_value="9" * 40),
            self.assertRaisesRegex(policy.Rejection, "head moved"),
        ):
            self.reset(side_effect=refusal)

    def test_lost_reply_after_the_move_stands(self) -> None:
        """A reply lost after the move applied reads back at the base."""
        with patch.object(reads, "branch_head", return_value=BASE):
            result, _ = self.reset(side_effect=github.GitHubError("unexpected EOF"))
        self.assertIn("the move stands", result["warnings"][0])

    def test_unapplied_move_is_a_failure(self) -> None:
        """A branch still at the checked head after an error did not move."""
        with (
            patch.object(reads, "branch_head", return_value=self.CHECKED),
            self.assertRaisesRegex(policy.PublishError, "updateRefs failed"),
        ):
            self.reset(side_effect=github.GitHubError("boom"))


class ReplayCommitsTest(NoNetworkCase):
    """``replay_commits`` chains createCommitOnBranch calls."""

    def fake_git(self, _workdir: Path, *args: str, binary: bool = False) -> bytes | str:
        """Serve blob contents for ``cat-file blob`` and nothing else."""
        self.assertEqual(args[:2], ("cat-file", "blob"))
        self.assertTrue(binary)
        return {BLOB_ONE: b"one", BLOB_TWO: b"two"}[args[2]]

    def test_payload_chaining(self) -> None:
        """Each commit carries the previous oid as expectedHeadOid."""
        oids = ["b" * 40, "e" * 40]
        replies = [
            {"createCommitOnBranch": {"commit": {"oid": oid, "url": "u"}}}
            for oid in oids
        ]
        with (
            patch.object(checks, "git", side_effect=self.fake_git),
            patch.object(github, "graphql", side_effect=replies) as gql,
        ):
            created = publish.replay_commits(self.root / "clone", check_json())
        self.assertEqual(created, oids)
        self.assertEqual(gql.call_count, 2)
        first = gql.call_args_list[0].args[1]["input"]
        second = gql.call_args_list[1].args[1]["input"]
        self.assertEqual(gql.call_args_list[0].args[0], refs.COMMIT_MUTATION)
        self.assertEqual(
            first["branch"],
            {"repositoryNameWithOwner": FORK, "branchName": BRANCH},
        )
        self.assertEqual(first["expectedHeadOid"], BASE)
        self.assertEqual(second["expectedHeadOid"], oids[0])
        self.assertEqual(
            first["message"],
            {"headline": "Fix: One", "body": "Body one\n\nSigned-off-by: b <b@x>"},
        )
        self.assertEqual(
            first["fileChanges"],
            {
                "additions": [
                    {"path": "a.txt", "contents": base64.b64encode(b"one").decode()}
                ],
                "deletions": [{"path": "gone.txt"}],
            },
        )
        self.assertEqual(
            second["fileChanges"],
            {
                "additions": [
                    {"path": "dir/b.txt", "contents": base64.b64encode(b"two").decode()}
                ],
                "deletions": [],
            },
        )

    def test_reply_without_commit_raises(self) -> None:
        """A reply lacking the commit node is an operational failure."""
        with (
            patch.object(checks, "git", side_effect=self.fake_git),
            patch.object(
                github,
                "graphql",
                return_value={"createCommitOnBranch": {"commit": None}},
            ),
            self.assertRaisesRegex(policy.PublishError, "returned no commit"),
        ):
            publish.replay_commits(self.root / "clone", check_json())

    def test_graphql_failure_wrapped(self) -> None:
        """A GitHubError from the mutation becomes a PublishError."""
        with (
            patch.object(checks, "git", side_effect=self.fake_git),
            patch.object(
                github, "graphql", side_effect=github.GitHubError("GraphQL errors: x")
            ),
            self.assertRaisesRegex(policy.PublishError, "createCommitOnBranch failed"),
        ):
            publish.replay_commits(self.root / "clone", check_json())

    def test_malformed_blob_refused(self) -> None:
        """A blob id that is not a SHA never reaches git."""
        check = check_json()
        check["commits"][0]["additions"][0]["blob"] = "--upload-pack=evil"
        with (
            patch.object(checks, "git") as git,
            patch.object(github, "graphql") as gql,
            self.assertRaisesRegex(policy.PublishError, "malformed blob"),
        ):
            publish.replay_commits(self.root / "clone", check)
        git.assert_not_called()
        gql.assert_not_called()


class OpenPullRequestTest(NoNetworkCase):
    """``open_pull_request`` opens, then labels when the label exists."""

    def test_labelled(self) -> None:
        """An existing label is applied and no warning returned."""
        with (
            patch.object(
                github,
                "api_write",
                side_effect=[{"html_url": "https://x/pull/1", "number": 1}, {}],
            ) as write,
            patch.object(github, "api_object", return_value={"name": "code-monkey"}),
        ):
            url, warning = publish.open_pull_request(check_json())
        self.assertEqual((url, warning), ("https://x/pull/1", None))
        opened = write.call_args_list[0].args
        self.assertEqual(opened[1], f"repos/{REPOSITORY}/pulls")
        self.assertEqual(opened[2]["head"], f"{FORK_ORG}:{BRANCH}")
        self.assertEqual(opened[2]["base"], "main")
        self.assertFalse(opened[2]["maintainer_can_modify"])
        self.assertFalse(opened[2]["draft"])
        labelled = write.call_args_list[1].args
        self.assertEqual(labelled[1], f"repos/{REPOSITORY}/issues/1/labels")
        self.assertEqual(labelled[2], {"labels": ["code-monkey"]})

    def test_missing_label_is_silent(self) -> None:
        """A 404 on the label read is not a warning."""
        with (
            patch.object(
                github,
                "api_write",
                return_value={"html_url": "https://x/pull/1", "number": 1},
            ) as write,
            patch.object(
                github, "api_object", side_effect=github.GitHubError("x (HTTP 404)")
            ),
        ):
            url, warning = publish.open_pull_request(check_json())
        self.assertEqual((url, warning), ("https://x/pull/1", None))
        self.assertEqual(write.call_count, 1)

    def test_label_failure_is_warning(self) -> None:
        """Any other labelling failure is returned as a warning with the URL."""
        with (
            patch.object(
                github,
                "api_write",
                return_value={"html_url": "https://x/pull/1", "number": 1},
            ),
            patch.object(
                github, "api_object", side_effect=github.GitHubError("x (HTTP 403)")
            ),
        ):
            url, warning = publish.open_pull_request(check_json())
        self.assertEqual(url, "https://x/pull/1")
        self.assertIn("could not label the pull request", warning or "")


class RunCommentTest(NoNetworkCase):
    """``run_comment`` posts once and records the comment URL."""

    def write_result(self, data: dict[str, Any]) -> Path:
        """Write a result.json and return its path."""
        path = self.root / "result.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_posts_and_records(self) -> None:
        """The comment lands on the issue, marked, and its URL is written back."""
        path = self.write_result(result_json(bot_login=BOT))
        with (
            patch.object(reads, "api_page", return_value=[]) as search,
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/1"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(
                    result=path, run_url="https://run", since="2026-09-30T09:00:00Z"
                )
            )
        self.assertIn("since=2026-09-30T09:00:00Z", search.call_args.args[0])
        self.assertEqual(
            write.call_args.args[1], f"repos/{REPOSITORY}/issues/7/comments"
        )
        body = write.call_args.args[2]["body"]
        self.assertIn("pull request", body)
        self.assertTrue(body.endswith("<!-- code-monkey https://run proposed -->"))
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["comment_url"], "https://x/c/1")
        self.listed_refusal.assert_called_once()

    def test_unlisted_issue_gets_no_comment(self) -> None:
        """A recorded or a live listed-author refusal writes nothing to the issue."""
        refusal = publish.recheck.Refusal(
            "issue #7: editor_not_listed: issue body last edited by mallory, "
            "who is not in CODE_MONKEY_ISSUE_AUTHORS; nothing published",
            unlisted=True,
        )
        for recorded, verdict in ((True, "rejected"), (False, "abstain")):
            path = self.write_result(
                result_json(
                    bot_login=BOT,
                    verdict=verdict,
                    reasons=["r"],
                    author_unlisted=recorded,
                )
            )
            self.listed_refusal.reset_mock()
            self.listed_refusal.return_value = None if recorded else refusal
            with (
                self.subTest(recorded=recorded),
                patch.object(reads, "api_page") as search,
                patch.object(github, "api_write") as write,
                redirect_stdout(io.StringIO()),
            ):
                comments.run_comment(
                    argparse.Namespace(result=path, run_url="https://run", since="t")
                )
                search.assert_not_called()
                write.assert_not_called()
                self.assertEqual(self.listed_refusal.called, not recorded)
                stored = json.loads(path.read_text(encoding="utf-8"))
                self.assertIs(stored["author_unlisted"], True)
                self.assertIsNone(stored["comment_url"])
                if not recorded:
                    self.assertIn("editor_not_listed", stored["warnings"][0])

    def test_unreadable_issue_gets_no_comment(self) -> None:
        """A re-read that fails posts nothing and fails the step."""
        path = self.write_result(result_json(bot_login=BOT, verdict="author-failed"))
        self.listed_refusal.side_effect = github.GitHubError("unreachable")
        with (
            patch.object(github, "api_write") as write,
            redirect_stdout(io.StringIO()),
            self.assertRaises(policy.PublishError),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        write.assert_not_called()
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("could not re-read the issue's author", stored["warnings"][0])

    def test_retry_finds_its_earlier_comment(self) -> None:
        """A marked comment by the bot from this run means no second post."""
        path = self.write_result(result_json(bot_login=BOT))
        earlier = {
            "user": {"login": BOT},
            "body": "text\n\n<!-- code-monkey https://run proposed -->",
            "html_url": "https://x/c/9",
        }
        with (
            patch.object(reads, "api_page", return_value=[earlier]),
            patch.object(github, "api_write") as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        write.assert_not_called()
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["comment_url"], "https://x/c/9")

    def test_copied_marker_from_someone_else_is_ignored(self) -> None:
        """A marker pasted by another account does not suppress the comment."""
        path = self.write_result(result_json(bot_login=BOT))
        spoof = {
            "user": {"login": "mallory"},
            "body": "<!-- code-monkey https://run proposed -->",
            "html_url": "https://x/c/evil",
        }
        with (
            patch.object(reads, "api_page", return_value=[spoof]),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/3"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        write.assert_called_once()
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["comment_url"], "https://x/c/3")

    def test_changed_outcome_posts_again(self) -> None:
        """A different verdict in the same run is a new outcome to report."""
        path = self.write_result(result_json(bot_login=BOT))
        earlier = {
            "user": {"login": BOT},
            "body": "<!-- code-monkey https://run publish-failed -->",
        }
        with (
            patch.object(reads, "api_page", return_value=[earlier]),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/2"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        write.assert_called_once()

    def test_marker_carries_the_round(self) -> None:
        """A revision's marker names its round, so the next selection counts it."""
        path = self.write_result(
            result_json(
                bot_login=BOT, round=3, round_summary="s", review=review_record("clean")
            )
        )
        with (
            patch.object(reads, "api_page", return_value=[]),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/1"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        body = write.call_args.args[2]["body"]
        self.assertTrue(
            body.endswith(
                "<!-- code-monkey https://run proposed review=clean round=3 -->"
            )
        )

    def test_abstention_marker_binds_review_state_to_its_head(self) -> None:
        """A review-related abstention records the head it handed off."""
        path = self.write_result(
            result_json(
                bot_login=BOT,
                verdict="abstain",
                reasons=["Copilot's review failed."],
                round=3,
                pull_number=8,
                review=review_record("failed"),
            )
        )
        with (
            patch.object(reads, "api_page", return_value=[]),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/1"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        body = write.call_args.args[2]["body"]
        self.assertTrue(
            body.endswith(
                "<!-- code-monkey https://run abstain review=failed "
                f"review-head={'e' * 40} round=3 pr=8 -->"
            )
        )

    def test_marker_names_the_revised_pull_request(self) -> None:
        """A revision's marker names its pull request, scoping its round to it."""
        path = self.write_result(
            result_json(
                bot_login=BOT,
                round=3,
                pull_number=8,
                round_summary="s",
                review=review_record("clean"),
            )
        )
        with (
            patch.object(reads, "api_page", return_value=[]),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/1"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        body = write.call_args.args[2]["body"]
        self.assertTrue(
            body.endswith(
                "<!-- code-monkey https://run proposed review=clean round=3 pr=8 -->"
            )
        )
        found = round_reads.FOOTER.search(body)
        assert found is not None
        self.assertEqual((found.group("round"), found.group("pr")), ("3", "8"))

    def test_marker_carries_the_read_time(self) -> None:
        """The footer names when the packet was read, the next round's watermark."""
        path = self.write_result(
            result_json(bot_login=BOT, collected_at="2026-10-01T12:00:00Z")
        )
        with (
            patch.object(reads, "api_page", return_value=[]),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/1"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        body = write.call_args.args[2]["body"]
        self.assertTrue(
            body.endswith(
                "<!-- code-monkey https://run proposed since=2026-10-01T12:00:00Z -->"
            )
        )

    def test_marker_carries_the_pending_word(self) -> None:
        """An unanswered resolved thread's word follows the watermark."""
        path = self.write_result(
            result_json(
                bot_login=BOT,
                collected_at="2026-10-01T12:00:00Z",
                pending="2026-09-30T08:00:00Z",
            )
        )
        with (
            patch.object(reads, "api_page", return_value=[]),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/1"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        body = write.call_args.args[2]["body"]
        found = round_reads.FOOTER.search(body)
        assert found is not None
        self.assertEqual(
            (found.group("since"), found.group("pending")),
            ("2026-10-01T12:00:00Z", "2026-09-30T08:00:00Z"),
        )

    def test_marker_carries_the_review_verdict(self) -> None:
        """A rerun whose review verdict changed is a new outcome, not a repeat."""
        path = self.write_result(
            result_json(bot_login=BOT, review=review_record("findings"))
        )
        earlier = {
            "user": {"login": BOT},
            "body": "<!-- code-monkey https://run proposed review=pending -->",
            "html_url": "https://x/c/1",
        }
        with (
            patch.object(reads, "api_page", return_value=[earlier]),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/2"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        write.assert_called_once()
        body = write.call_args.args[2]["body"]
        self.assertTrue(
            body.endswith(
                "<!-- code-monkey https://run proposed review=findings/0/0/0/None -->"
            ),
            body,
        )

    def test_marker_tells_an_unrequested_pending_review_apart(self) -> None:
        """A retry that changed ``requested`` under a pending verdict posts again."""
        for requested, before, after in (
            (False, "pending", "pending/not-requested"),
            (True, "pending/not-requested", "pending"),
        ):
            path = self.write_result(
                result_json(
                    bot_login=BOT,
                    review=review_record("pending", requested=requested),
                )
            )
            earlier = {
                "id": 1,
                "user": {"login": BOT},
                "body": f"<!-- code-monkey https://run proposed review={before} -->",
                "html_url": "https://x/c/1",
            }
            with (
                self.subTest(requested=requested),
                patch.object(reads, "api_page", return_value=[earlier]),
                patch.object(
                    github, "api_write", return_value={"html_url": "https://x/c/2"}
                ) as write,
                redirect_stdout(io.StringIO()),
            ):
                comments.run_comment(
                    argparse.Namespace(result=path, run_url="https://run", since="t")
                )
                write.assert_called_once()
                body = write.call_args.args[2]["body"]
                self.assertTrue(
                    body.endswith(
                        f"<!-- code-monkey https://run proposed review={after} -->"
                    ),
                    body,
                )

    def test_marker_carries_the_review_counts(self) -> None:
        """Counts that changed under the same verdict are a new outcome to report."""
        path = self.write_result(
            result_json(
                bot_login=BOT,
                review=review_record(
                    "findings", assessment="changes", unresolved_threads=0, suppressed=1
                ),
            )
        )
        earlier = {
            "id": 1,
            "user": {"login": BOT},
            "body": "<!-- code-monkey https://run proposed review=findings/2/1/0/changes -->",
            "html_url": "https://x/c/1",
        }
        with (
            patch.object(reads, "api_page", return_value=[earlier]),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/2"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        write.assert_called_once()
        body = write.call_args.args[2]["body"]
        self.assertTrue(
            body.endswith(
                "<!-- code-monkey https://run proposed review=findings/0/1/0/changes -->"
            ),
            body,
        )
        # The same counts again: nothing posts.
        with (
            patch.object(reads, "api_page", return_value=[{**earlier, "body": body}]),
            patch.object(github, "api_write") as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        write.assert_not_called()

    def test_an_exhausted_comment_search_posts_rather_than_trusts(self) -> None:
        """Past the pages the search reads, an older match proves nothing."""
        path = self.write_result(
            result_json(bot_login=BOT, review=review_record("pending"))
        )
        match = {
            "id": 1,
            "user": {"login": BOT},
            "body": "<!-- code-monkey https://run proposed review=pending -->",
            "html_url": "https://x/c/1",
        }
        filler = [
            {"id": 2 + i, "user": {"login": "x"}, "body": "..."} for i in range(99)
        ]
        full = [match, *filler]
        with (
            patch.object(reads, "api_page", return_value=full) as page,
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/9"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        # Every page the search allows was full, so the latest outcome may
        # sit beyond them: the comment posts.
        self.assertEqual(page.call_count, comments.MAX_COMMENT_PAGES)
        write.assert_called_once()

    def test_only_the_latest_outcome_of_the_run_suppresses_a_repeat(self) -> None:
        """pending, clean, pending: the third posts, since the latest says clean."""
        path = self.write_result(
            result_json(bot_login=BOT, review=review_record("pending"))
        )
        earlier = [
            {
                "id": 1,
                "user": {"login": BOT},
                "body": "a\n\n<!-- code-monkey https://run proposed review=pending -->",
                "html_url": "https://x/c/1",
            },
            {
                "id": 2,
                "user": {"login": BOT},
                "body": "b\n\n<!-- code-monkey https://run proposed review=clean -->",
                "html_url": "https://x/c/2",
            },
        ]
        with (
            patch.object(reads, "api_page", return_value=earlier),
            patch.object(
                github, "api_write", return_value={"html_url": "https://x/c/3"}
            ) as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        write.assert_called_once()
        # And when the latest already says what this result says, nothing posts.
        later = [
            {**earlier[1], "id": 1},
            {**earlier[0], "id": 2, "html_url": "https://x/c/9"},
        ]
        with (
            patch.object(reads, "api_page", return_value=later),
            patch.object(github, "api_write") as write,
            redirect_stdout(io.StringIO()),
        ):
            comments.run_comment(
                argparse.Namespace(result=path, run_url="https://run", since="t")
            )
        write.assert_not_called()
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["comment_url"], "https://x/c/9")

    def test_dry_run_and_silent_verdicts_skip(self) -> None:
        """Dry run and results with nothing to say post nothing."""
        for data in (result_json(dry_run=True), result_json(verdict="weird")):
            path = self.write_result(data)
            with (
                self.subTest(verdict=data["verdict"], dry_run=data["dry_run"]),
                patch.object(github, "api_write") as write,
                redirect_stdout(io.StringIO()),
            ):
                comments.run_comment(
                    argparse.Namespace(result=path, run_url="", since="")
                )
            write.assert_not_called()


class ReportRowTest(unittest.TestCase):
    """``report_row`` renders one escaped table cell whatever the source."""

    def test_title_fallback_is_escaped_and_flattened(self) -> None:
        """A title with a pipe and a newline stays inside its cell."""
        row = reporting.report_row(
            {
                "repository": "o/r",
                "issue": 1,
                "verdict": "proposed",
                "reasons": [],
                "pr_title": "Feat: A | B\n::error::x",
                "pull_request_url": "https://x/pull/1",
            }
        )
        self.assertEqual(row.count("\n"), 0)
        self.assertIn("A \\| B", row)
        self.assertNotIn("::error::", row)
        self.assertEqual(row.count("|") - row.count("\\|"), 8)

    def test_models_cell_shows_only_model_ids(self) -> None:
        """The models column lists well-formed ids from the untrusted result."""
        base = {"repository": "o/r", "issue": 1, "verdict": "proposed"}
        for used, shown in (
            (["fusion-x", "gpt-6-luna"], "| fusion-x, gpt-6-luna |"),
            (["claude-opus-5.5"], "| claude-opus-5.5 |"),
            (["a|b", "x\n## y", 3, "Bad"], "| — |"),
            ([f"m-{n:02d}" for n in range(12)], "| m-00, m-01, "),
            ("gpt-6-luna", "| — |"),
            (None, "| — |"),
        ):
            with self.subTest(used=used):
                row = reporting.report_row({**base, "models_used": used})
                self.assertIn(shown, row)
                self.assertNotIn("m-10", row)
                self.assertEqual(row.count("|") - row.count("\\|"), 8)

    def test_hook_warning_survives_a_long_rejection(self) -> None:
        """A failing hook run stays in the cell behind a reason past its bound."""
        warning = "last hook run did not exit 0 (exit 1): `prek run --files x`"
        row = reporting.report_row(
            {
                "repository": "o/r",
                "issue": 1,
                "verdict": "rejected",
                "reasons": ["online audit: " + "z" * 400],
                "warnings": ["thread unanswered", warning],
            }
        )
        self.assertIn(warning, row)
        self.assertIn("online audit: zzz", row)
        self.assertLessEqual(len(row.rsplit(" | ", 1)[1]), 302)
        self.assertEqual(row.count("|") - row.count("\\|"), 8)


class RunReportTest(NoNetworkCase):
    """``run_report`` merges nested result files into one table."""

    def test_review_only_entries_report_their_outcome(self) -> None:
        """A review-only request appears in Markdown and JSON without a proposal."""
        results = self.root / "results" / "alpha-7"
        results.mkdir(parents=True)
        item = result_json(
            key="alpha-7",
            task="review",
            verdict="review-only",
            repository="org/alpha",
            issue=7,
            pull_request_url="https://github.com/org/alpha/pull/41",
            review=review_record("failed"),
            review_only_outcome="failed",
        )
        (results / "result.json").write_text(json.dumps(item), encoding="utf-8")
        md, out = self.root / "report.md", self.root / "report.json"
        reporting.run_report(
            argparse.Namespace(results=results.parent, output_md=md, output_json=out)
        )
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertIn("### Review-only requests: 1", md.read_text(encoding="utf-8"))
        self.assertEqual(
            report["review_only_entries"],
            [
                {
                    "repository": "org/alpha",
                    "issue": 7,
                    "pull_request_url": "https://github.com/org/alpha/pull/41",
                    "outcome": "failed",
                }
            ],
        )

    def test_states_the_revision_disclosure_once(self) -> None:
        """The summary says, once, how review findings are answered."""
        results = self.root / "results"
        for key in ("a-1", "b-2"):
            directory = results / key
            directory.mkdir(parents=True)
            (directory / "result.json").write_text(
                json.dumps(result_json(key=key)), encoding="utf-8"
            )
        md = self.root / "report.md"
        out = self.root / "report.json"
        reporting.run_report(
            argparse.Namespace(results=results, output_md=md, output_json=out)
        )
        text = md.read_text(encoding="utf-8")
        self.assertEqual(text.count(policy.REVISION_DISCLOSURE), 1)

    def test_fractional_spend_is_kept(self) -> None:
        """Half-requests add up; nothing rounds away."""
        results = self.root / "results"
        for key in ("a-1", "b-2"):
            directory = results / key
            directory.mkdir(parents=True)
            (directory / "result.json").write_text(
                json.dumps(result_json(key=key, premium_requests=0.5)),
                encoding="utf-8",
            )
        md = self.root / "report.md"
        out = self.root / "report.json"
        reporting.run_report(
            argparse.Namespace(results=results, output_md=md, output_json=out)
        )
        self.assertEqual(
            json.loads(out.read_text(encoding="utf-8"))["premium_requests"], 1.0
        )
        text = md.read_text(encoding="utf-8")
        self.assertIn("| 0.5 |", text)
        self.assertIn("premium requests 1.", text)

    def test_retried_entry_counts_once(self) -> None:
        """Two attempts of one issue yield one row: the latest attempt's."""
        results = self.root / "results"
        for attempt, verdict, spend in ((1, "publish-failed", 30), (2, "proposed", 5)):
            directory = results / f"monkey-result-ns-repo-7-{attempt}"
            directory.mkdir(parents=True)
            (directory / "result.json").write_text(
                json.dumps(
                    result_json(
                        run_attempt=attempt, verdict=verdict, premium_requests=spend
                    )
                ),
                encoding="utf-8",
            )
        md = self.root / "report.md"
        out = self.root / "report.json"
        reporting.run_report(
            argparse.Namespace(results=results, output_md=md, output_json=out)
        )
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(len(report["results"]), 1)
        self.assertEqual(report["results"][0]["run_attempt"], 2)
        self.assertEqual(report["totals"]["proposed"], 1)
        self.assertEqual(report["totals"]["publish-failed"], 0)
        self.assertEqual(report["premium_requests"], 5)

    def test_each_author_session_is_paid_for_once(self) -> None:
        """A rerun author session adds its spend; a publish retry does not."""
        results = self.root / "results"
        attempts = (
            (1, "publish-failed", 30, "101"),
            (2, "publish-failed", 5, "102"),
            (3, "proposed", 5, "102"),
        )
        for attempt, verdict, spend, session in attempts:
            directory = results / f"monkey-result-ns-repo-7-{attempt}"
            directory.mkdir(parents=True)
            (directory / "result.json").write_text(
                json.dumps(
                    result_json(
                        run_attempt=attempt,
                        verdict=verdict,
                        premium_requests=spend,
                        author_session=session,
                    )
                ),
                encoding="utf-8",
            )
        out = self.root / "report.json"
        reporting.run_report(
            argparse.Namespace(
                results=results, output_md=self.root / "report.md", output_json=out
            )
        )
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(len(report["results"]), 1)
        self.assertEqual(report["results"][0]["run_attempt"], 3)
        self.assertEqual(report["premium_requests"], 35)

    def test_forged_fields_stay_inside_their_cells(self) -> None:
        """Newlines and pipes in any field cannot add rows or headings."""
        results = self.root / "results" / "forged"
        results.mkdir(parents=True)
        forged = result_json(
            repository="o/r|x\n## Injected heading",
            issue="7\n| fake | row |",
            verdict="proposed\n# Also injected",
            pull_request_url="https://x/pull/1\n\n- list | item",
        )
        (results / "result.json").write_text(json.dumps(forged), encoding="utf-8")
        md = self.root / "report.md"
        reporting.run_report(
            argparse.Namespace(
                results=results.parent,
                output_md=md,
                output_json=self.root / "report.json",
            )
        )
        lines = md.read_text(encoding="utf-8").splitlines()
        rows = [line for line in lines if line.startswith("|")]
        self.assertEqual(len(rows), 3, rows)
        self.assertFalse(
            [line for line in lines if line.startswith(("#", "- "))][1:], lines
        )
        self.assertEqual(rows[2].count(" | "), 6, rows[2])

    def test_malformed_note_fields_do_not_abort_the_report(self) -> None:
        """Non-list reasons or warnings still yield one row per result."""
        results = self.root / "results"
        for name, overrides in (
            ("a", {"reasons": 5, "warnings": ["w"]}),
            ("b", {"key": "repo-8", "issue": 8, "warnings": True}),
        ):
            (results / name).mkdir(parents=True)
            (results / name / "result.json").write_text(
                json.dumps(result_json(**overrides)), encoding="utf-8"
            )
        md = self.root / "report.md"
        reporting.run_report(
            argparse.Namespace(
                results=results, output_md=md, output_json=self.root / "r.json"
            )
        )
        rows = [
            line
            for line in md.read_text(encoding="utf-8").splitlines()
            if line.startswith("| ") and "#" in line
        ]
        self.assertEqual(len(rows), 2, rows)

    def test_report(self) -> None:
        """One row per result, an unreadable row and correct totals."""
        results = self.root / "results"
        first = results / "a" / "deep"
        second = results / "b"
        broken = results / "c"
        for directory in (first, second, broken):
            directory.mkdir(parents=True)
        (first / "result.json").write_text(
            json.dumps(result_json(models_used=["claude-opus-5.5", "gpt-6-luna"])),
            encoding="utf-8",
        )
        (second / "result.json").write_text(
            json.dumps(
                result_json(
                    key="other-2",
                    issue=2,
                    verdict="rejected",
                    reasons=["a | b"],
                    warnings=["w"],
                    pull_request_url=None,
                    branch_url=None,
                    premium_requests=3,
                )
            ),
            encoding="utf-8",
        )
        (broken / "result.json").write_text("{nope", encoding="utf-8")
        (results / "ignored.json").write_text("[]", encoding="utf-8")
        output_md = self.root / "out" / "report.md"
        output_json = self.root / "out" / "report.json"
        reporting.run_report(
            argparse.Namespace(
                results=results, output_md=output_md, output_json=output_json
            )
        )
        markdown = output_md.read_text(encoding="utf-8")
        self.assertIn(
            f"| {REPOSITORY}#7 | proposed | https://github.com/{REPOSITORY}/pull/8 "
            "| — | 4 | claude-opus-5.5, gpt-6-luna | Fix: Both |",
            markdown,
        )
        self.assertIn(
            f"| {REPOSITORY}#2 | rejected | — | — | 3 | — | a \\| b; w |", markdown
        )
        self.assertEqual(markdown.count("| unreadable |"), 1)
        self.assertIn(
            "Proposed 1, abstained 0, handed off 0, rejected 1, failed 0, "
            "publish failures 0; premium requests 7.",
            markdown,
        )
        report = json.loads(output_json.read_text(encoding="utf-8"))
        self.assertEqual(
            report["totals"],
            {
                "proposed": 1,
                "abstain": 0,
                "handoff": 0,
                "rejected": 1,
                "author-failed": 0,
                "publish-failed": 0,
            },
        )
        self.assertEqual(report["premium_requests"], 7)
        self.assertEqual(len(report["unreadable"]), 1)
        self.assertEqual(len(report["results"]), 2)

    def test_a_stood_down_round_counts_as_a_skip(self) -> None:
        """A moved branch's abstention is abstained, never failed or rejected."""
        results = self.root / "results"
        results.mkdir()
        (results / "result.json").write_text(
            json.dumps(
                result_json(
                    verdict="abstain",
                    reasons=[MOVED_REASON],
                    round=2,
                    pull_request_url=None,
                    branch_url=None,
                    premium_requests=0,
                )
            ),
            encoding="utf-8",
        )
        output_md = self.root / "report.md"
        output_json = self.root / "report.json"
        reporting.run_report(
            argparse.Namespace(
                results=results, output_md=output_md, output_json=output_json
            )
        )
        markdown = output_md.read_text(encoding="utf-8")
        self.assertIn(
            f"| {REPOSITORY}#7 (round 2) | abstain | — | — | 0 | — | {MOVED_REASON} |",
            markdown,
        )
        self.assertIn(
            "Proposed 0, abstained 1, handed off 0, rejected 0, failed 0, ",
            markdown,
        )
        totals = json.loads(output_json.read_text(encoding="utf-8"))["totals"]
        self.assertEqual(
            (totals["abstain"], totals["author-failed"], totals["rejected"]), (1, 0, 0)
        )

    def test_empty_report(self) -> None:
        """No results renders the placeholder row."""
        results = self.root / "results"
        results.mkdir()
        output_md = self.root / "report.md"
        output_json = self.root / "report.json"
        reporting.run_report(
            argparse.Namespace(
                results=results, output_md=output_md, output_json=output_json
            )
        )
        self.assertIn("| no proposals |", output_md.read_text(encoding="utf-8"))

    def test_review_column_and_totals(self) -> None:
        """Each row states the Copilot verdict; the summary counts them."""
        results = self.root / "results"
        for key, record in (
            ("a-1", review_record("clean", assessment="approval")),
            ("b-2", review_record("findings", unresolved_threads=1)),
            ("c-3", None),
            ("d-4", review_record("failed")),
        ):
            directory = results / key
            directory.mkdir(parents=True)
            data = result_json(key=key)
            if record is not None:
                data["review"] = record
            (directory / "result.json").write_text(json.dumps(data), encoding="utf-8")
        md = self.root / "report.md"
        out = self.root / "report.json"
        reporting.run_report(
            argparse.Namespace(results=results, output_md=md, output_json=out)
        )
        text = md.read_text(encoding="utf-8")
        self.assertIn("| Copilot review |", text)
        self.assertIn("| clean |", text)
        self.assertIn("| findings (1 thread) |", text)
        self.assertIn(
            "Copilot reviews: clean 1, findings 1, pending 0, failed 1, none 1.",
            text,
        )
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(
            report["review_totals"],
            {"clean": 1, "findings": 1, "pending": 0, "failed": 1, "none": 1},
        )

    def test_review_column_carries_the_counts(self) -> None:
        """A findings review names its thread and suppressed counts (issue #29)."""
        for record, cell in (
            (
                review_record(
                    "findings", assessment="changes", unresolved_threads=2, suppressed=1
                ),
                "findings (2 threads, 1 suppressed)",
            ),
            (review_record("findings", suppressed=3), "findings (3 suppressed)"),
            (
                review_record("findings", previously_missed=2),
                "findings (2 previously missed)",
            ),
            (review_record("findings", assessment="changes"), "findings"),
            (review_record("clean", assessment="approval"), "clean"),
            (review_record("pending"), "pending"),
            (review_record("failed"), "failed"),
            # Counts of the wrong shape stay out of the table.
            (
                review_record("findings", unresolved_threads="2", suppressed=None),
                "findings",
            ),
        ):
            with self.subTest(cell=cell):
                row = reporting.report_row(result_json(review=record))
                self.assertIn(f"| {cell} |", row)

    def test_review_column_names_an_unrequested_review(self) -> None:
        """A pending review that was never requested says so in the table."""
        row = reporting.report_row(
            result_json(review=review_record("pending", requested=False))
        )
        self.assertIn("| pending (not requested) |", row)
        self.assertEqual(
            reporting.review_cell(result_json(review=review_record("pending"))),
            "pending",
        )

    def test_dry_run_row(self) -> None:
        """A dry-run proposed result shows ``dry run`` instead of a URL."""
        row = reporting.report_row(result_json(dry_run=True))
        self.assertIn("| proposed | dry run |", row)


class CliTest(NoNetworkCase):
    """``build_parser`` and ``main`` wire the commands and the error path."""

    def test_check_requires_arguments(self) -> None:
        """``check`` without its required options is a usage error."""
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            publish.main(["check", "--key", "x"])
        self.assertEqual(caught.exception.code, 2)

    def test_no_command_is_usage_error(self) -> None:
        """A missing subcommand is a usage error."""
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            publish.main([])
        self.assertEqual(caught.exception.code, 2)

    def test_publish_error_exits_one(self) -> None:
        """An operational failure exits 1 with the ``publish:`` prefix."""
        path = self.write_check(check_json(verdict="maybe"))
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as caught:
            publish.main(
                [
                    "push",
                    "--check",
                    str(path),
                    "--workdir",
                    str(self.root),
                    "--mode",
                    "branches",
                    "--output",
                    str(self.root / "result.json"),
                ]
            )
        self.assertEqual(caught.exception.code, 1)
        self.assertTrue(stderr.getvalue().startswith("publish: "))
        self.assertIn("unknown verdict", stderr.getvalue())
        self.assertFalse((self.root / "result.json").exists())

    def test_push_and_open_write_results(self) -> None:
        """A dry-run push writes result.json; open passes it through."""
        path = self.write_check(check_json())
        output = self.root / "nested" / "result.json"
        with redirect_stdout(io.StringIO()) as stdout:
            publish.main(
                [
                    "push",
                    "--check",
                    str(path),
                    "--workdir",
                    str(self.root),
                    "--mode",
                    "pull-requests",
                    "--dry-run",
                    "--output",
                    str(output),
                ]
            )
        self.assertEqual(stdout.getvalue(), "push: proposed; branch=None\n")
        result = json.loads(output.read_text(encoding="utf-8"))
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["mode"], "pull-requests")
        self.assertEqual(result["fork_repository"], FORK)
        with redirect_stdout(io.StringIO()) as stdout:
            publish.main(
                [
                    "open",
                    "--result",
                    str(output),
                    "--check",
                    str(path),
                    "--output",
                    str(output),
                ]
            )
        self.assertEqual(stdout.getvalue(), "open: proposed; pr=None\n")

    def test_check_command_writes_outputs(self) -> None:
        """``check`` writes check.json and the summary from ``run_check``."""
        check = checks.Check(
            key="repo-7",
            repository=REPOSITORY,
            issue=7,
            branch=BRANCH,
            base_sha=BASE,
            default_branch="main",
            verdict="abstain",
            reasons=["nothing to do"],
        )
        output = self.root / "check.json"
        summary = self.root / "summary.md"
        with (
            patch.object(checks, "run_check", return_value=check) as run,
            redirect_stdout(io.StringIO()) as stdout,
        ):
            publish.main(
                [
                    "check",
                    "--selection",
                    "s.json",
                    "--key",
                    "repo-7",
                    "--proposal-dir",
                    "p",
                    "--workdir",
                    "w",
                    "--coauthors",
                    "c.json",
                    "--output",
                    str(output),
                    "--summary",
                    str(summary),
                    "--run-url",
                    "https://run",
                ]
            )
        self.assertEqual(run.call_args.kwargs["key"], "repo-7")
        self.assertEqual(run.call_args.kwargs["run_url"], "https://run")
        self.assertEqual(stdout.getvalue(), "verdict: abstain; nothing to do\n")
        self.assertEqual(
            json.loads(output.read_text(encoding="utf-8"))["verdict"], "abstain"
        )
        self.assertIn("`abstain`", summary.read_text(encoding="utf-8"))


def checks_record(state: str, *names: str, **overrides: Any) -> dict[str, Any]:
    """The ``checks`` record result.json carries (DESIGN.md 18.4)."""
    record: dict[str, Any] = {
        "state": state,
        "commit_id": "e" * 40,
        "failing": [
            {
                "name": name,
                "conclusion": "failure",
                "app": "github-actions",
                "details_url": "",
                "title": "",
                "summary": "",
                "annotations": [],
            }
            for name in names
        ],
        "dropped": 0,
        "unsettled": 0,
        "read_at": "2026-11-05T02:23:27Z",
        "reason": None,
    }
    record.update(overrides)
    return record


HOSTILE_CHECK = "Select\n## <!-- x --> @org/team | ::error::"


class HeadChecksTest(unittest.TestCase):
    """The head's checks in the comment, the marker and the report (#110)."""

    def test_state_is_bound_to_the_published_head(self) -> None:
        """Another head's record, a strange shape or none at all read as unknown."""
        clean = review_record("clean", assessment="approval")
        cases: list[tuple[dict[str, Any], str | None]] = [
            (result_json(), None),
            (result_json(review=clean), "unknown"),
            (result_json(review=clean, checks=checks_record("passing")), "passing"),
            (
                result_json(
                    review=clean, checks=checks_record("passing", commit_id="f" * 40)
                ),
                "unknown",
            ),
            (result_json(review=clean, checks=checks_record("green")), "unknown"),
            (
                result_json(review=clean, checks={**checks_record("passing"), "x": 1}),
                "unknown",
            ),
            (result_json(review=clean, checks="failing"), "unknown"),
        ]
        for data, expected in cases:
            with self.subTest(checks=data.get("checks")):
                self.assertEqual(review_outcome.checks_state(data), expected)

    def test_comment_names_the_failing_checks_safely(self) -> None:
        """A hostile check name is flattened, escaped and defused."""
        data = result_json(
            review=review_record("clean", assessment="approval"),
            checks=checks_record("failing", HOSTILE_CHECK, "Test"),
        )
        text = comments.comment_body(data, "") or ""
        self.assertIn("The Copilot review of it is clean.", text)
        self.assertIn(" Checks failed on its head: Select ## &lt;!-- x --&gt;", text)
        self.assertIn(", Test.", text)
        self.assertNotIn("\n", text)
        self.assertNotIn("<!--", text)
        self.assertIn("@\u200borg/team", text)

    def test_comment_bounds_the_names_it_lists(self) -> None:
        """Past the limit, the comment counts the rest."""
        names = [f"job {n}" for n in range(review_outcome.MAX_NAMED_CHECKS + 3)]
        data = result_json(
            review=review_record("clean"), checks=checks_record("failing", *names)
        )
        text = comments.comment_body(data, "") or ""
        self.assertIn("job 9 and 3 more.", text)
        self.assertNotIn("job 10", text)

    def test_comment_is_silent_on_passing_or_unread_checks(self) -> None:
        """CI that passed, never ran or went unread adds no words."""
        for record in (
            checks_record("passing"),
            checks_record("none"),
            checks_record("unknown", reason="x"),
            checks_record("running", unsettled=2),
            None,
        ):
            with self.subTest(record=record):
                data = result_json(review=review_record("clean"))
                if record is not None:
                    data["checks"] = record
                text = comments.comment_body(data, "") or ""
                self.assertNotIn("Checks", text)

    def test_running_checks_name_the_failures_so_far(self) -> None:
        """A wait that ended mid-run still names what had failed."""
        data = result_json(
            review=review_record("clean"),
            checks=checks_record("running", "Lint", unsettled=1),
        )
        text = comments.comment_body(data, "") or ""
        self.assertIn("still running on its head", text)
        self.assertIn("some had failed: Lint.", text)

    def test_marker_records_the_checks_and_the_round_still_parses(self) -> None:
        """The footer gains ``checks=`` only when the record exists."""
        posted: dict[str, Any] = {}
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "result.json"
            data = result_json(
                bot_login=BOT,
                round=3,
                round_summary="s",
                review=review_record("clean"),
                mergeable=True,
                checks=checks_record("failing", "Lint"),
            )
            path.write_text(json.dumps(data), encoding="utf-8")

            def write(_method: str, _path: str, payload: dict[str, Any]) -> Any:
                posted.update(payload)
                return {"html_url": "https://x/c/1"}

            with (
                patch.object(comments.recheck, "listed_refusal", return_value=None),
                patch.object(reads, "api_page", return_value=[]),
                patch.object(github, "api_write", side_effect=write),
                redirect_stdout(io.StringIO()),
            ):
                comments.run_comment(
                    argparse.Namespace(result=path, run_url="https://run", since="t")
                )
        body = str(posted["body"])
        token = review_outcome.checks_token(data)
        assert token is not None
        self.assertRegex(token, r"\Afailing/[0-9a-f]{12}\Z")
        self.assertTrue(
            body.endswith(
                "<!-- code-monkey https://run proposed review=clean mergeable=true "
                f"checks={token} round=3 -->"
            )
        )
        found = round_reads.FOOTER.search(body)
        assert found is not None
        self.assertEqual(found.group("round"), "3")

    def test_marker_word_follows_the_failing_checks(self) -> None:
        """Only a change in the failing set changes the word, not its order."""
        clean = review_record("clean")

        def token(record: dict[str, Any]) -> str | None:
            return review_outcome.checks_token(result_json(review=clean, checks=record))

        self.assertEqual(token(checks_record("passing")), "passing")
        self.assertEqual(token(checks_record("running", unsettled=2)), "running")
        self.assertEqual(token(checks_record("failing")), "failing")
        self.assertEqual(
            token(checks_record("failing", "Lint", "Test")),
            token(checks_record("failing", "Test", "Lint")),
        )
        self.assertNotEqual(
            token(checks_record("running", "Test", unsettled=1)),
            token(checks_record("running", "Test", "Lint", unsettled=1)),
        )
        hostile = token(checks_record("failing", HOSTILE_CHECK))
        assert hostile is not None
        self.assertRegex(hostile, r"\Afailing/[0-9a-f]{12}\Z")

    def test_retry_whose_failures_changed_posts_again(self) -> None:
        """Checks still running, now with one more failure: a new outcome."""
        before = result_json(
            bot_login=BOT,
            review=review_record("clean"),
            checks=checks_record("running", "Test", unsettled=2),
        )
        after = result_json(
            bot_login=BOT,
            review=review_record("clean"),
            checks=checks_record("running", "Test", "Lint", unsettled=1),
        )
        token = review_outcome.checks_token(before)
        earlier = {
            "id": 9,
            "user": {"login": BOT},
            "body": (
                "text\n\n<!-- code-monkey https://run proposed review=clean "
                f"checks={token} -->"
            ),
            "html_url": "https://x/c/9",
        }
        for data, posts in ((before, False), (after, True)):
            with (
                self.subTest(posts=posts),
                tempfile.TemporaryDirectory() as work,
            ):
                path = Path(work) / "result.json"
                path.write_text(json.dumps(data), encoding="utf-8")
                with (
                    patch.object(comments.recheck, "listed_refusal", return_value=None),
                    patch.object(reads, "api_page", return_value=[earlier]),
                    patch.object(
                        github, "api_write", return_value={"html_url": "https://x/c/10"}
                    ) as write,
                    redirect_stdout(io.StringIO()),
                ):
                    comments.run_comment(
                        argparse.Namespace(
                            result=path, run_url="https://run", since="t"
                        )
                    )
                self.assertEqual(write.called, posts)
                if posts:
                    body = str(write.call_args.args[2]["body"])
                    self.assertIn("some had failed: Test, Lint.", body)
                    self.assertNotIn(f"checks={token} ", body)

    def test_footer_reads_markers_with_and_without_the_hash(self) -> None:
        """Markers posted before the hash existed still parse."""
        for word in ("", " checks=failing", " checks=running/0123456789ab"):
            with self.subTest(word=word):
                body = f"x\n<!-- code-monkey https://run proposed{word} round=4 -->"
                found = round_reads.FOOTER.search(body)
                assert found is not None
                self.assertEqual(found.group("round"), "4")

    def test_report_counts_and_lists_failing_checks(self) -> None:
        """Totals for every state; failing pull requests listed, names escaped."""
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            results = root / "results"
            items = {
                "a-1": result_json(
                    key="a-1",
                    review=review_record("clean"),
                    checks=checks_record("failing", HOSTILE_CHECK),
                ),
                "b-2": result_json(
                    key="b-2",
                    review=review_record("clean"),
                    checks=checks_record("passing"),
                ),
                "c-3": result_json(key="c-3", review=review_record("pending")),
                "d-4": result_json(key="d-4", verdict="abstain"),
            }
            for key, data in items.items():
                directory = results / key
                directory.mkdir(parents=True)
                (directory / "result.json").write_text(
                    json.dumps(data), encoding="utf-8"
                )
            md, out = root / "report.md", root / "report.json"
            reporting.run_report(
                argparse.Namespace(results=results, output_md=md, output_json=out)
            )
            text = md.read_text(encoding="utf-8")
            report = json.loads(out.read_text(encoding="utf-8"))
        self.assertIn(
            "Head checks: passing 1, infrastructure 0, failing 1, running 0, "
            "none 0, unknown 1, not read 1; with a stale status 0.",
            text,
        )
        self.assertEqual(report["check_totals"]["unknown"], 1)
        listed = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual(len(listed), 1)
        self.assertIn("owner/repo#7", listed[0])
        self.assertIn(
            "Select ## &lt;!-- x --&gt; @\u200borg/team \\| : :error: :", listed[0]
        )
        self.assertNotIn("<!--", text)
        self.assertNotIn("::", text.split("Head checks:")[1])

    def test_known_failing_checks_at_the_cap_hand_over(self) -> None:
        """A clean, mergeable tenth round with red CI is not finished."""
        clean = review_record("clean", assessment="approval")
        cases: list[tuple[dict[str, Any], bool]] = [
            (checks_record("failing", "Lint"), True),
            (checks_record("failing"), True),
            (checks_record("running", "Lint", unsettled=1), True),
            (checks_record("running", unsettled=1), False),
            (checks_record("passing"), False),
            (checks_record("none"), False),
            (checks_record("unknown", reason="x"), False),
        ]
        for record, expected in cases:
            with self.subTest(record=record):
                data = result_json(
                    round=10,
                    round_summary="s",
                    review=clean,
                    mergeable=True,
                    checks=record,
                )
                self.assertEqual(comments.capped(data), expected)
                text = comments.comment_body(data, "") or ""
                self.assertEqual("a human must take over" in text, expected)
        below = result_json(
            round=9,
            round_summary="s",
            review=clean,
            checks=checks_record("failing", "Lint"),
        )
        self.assertFalse(comments.capped(below))

    def test_report_marks_failing_checks_at_the_cap(self) -> None:
        """The failing-checks list says a human takes over at the cap."""
        data = result_json(
            round=10,
            round_summary="s",
            review=review_record("clean"),
            checks=checks_record("failing", "Lint"),
        )
        lines = reporting.failing_check_lines([data])
        listed = [line for line in lines if line.startswith("- ")]
        self.assertEqual(len(listed), 1)
        self.assertIn(
            "Lint; round cap reached for this antagonistic review round, a human must"
            " take over",
            listed[0],
        )
        below = reporting.failing_check_lines([{**data, "round": 9}])
        self.assertNotIn("round cap", "\n".join(below))

    def test_report_lists_known_failures_among_running_checks(self) -> None:
        """A wait that ended with a failure and an unfinished check lists it."""
        running = result_json(
            round=10,
            round_summary="s",
            review=review_record("clean"),
            mergeable=True,
            checks=checks_record("running", "Lint", unsettled=1),
        )
        listed = [
            line
            for line in reporting.failing_check_lines([running])
            if line.startswith("- ")
        ]
        self.assertEqual(len(listed), 1)
        self.assertIn(
            "Lint; round cap reached for this antagonistic review round, a human must"
            " take over",
            listed[0],
        )
        unsettled = {**running, "checks": checks_record("running", unsettled=1)}
        self.assertEqual(reporting.failing_check_lines([unsettled]), [])

    def test_outputs_name_only_failing_heads(self) -> None:
        """The digest lists heads with known failures, through the org filter."""
        url = f"https://github.com/{REPOSITORY}/pull/8"
        running = f"https://github.com/{REPOSITORY}/pull/9"
        results = [
            result_json(review=review_record("clean"), checks=checks_record("failing")),
            result_json(
                review=review_record("clean"),
                checks=checks_record("running", "x", unsettled=1),
                pull_request_url=running,
            ),
            result_json(
                review=review_record("clean"),
                checks=checks_record("running", unsettled=1),
                pull_request_url=f"https://github.com/{REPOSITORY}/pull/10",
            ),
            result_json(
                review=review_record("clean"),
                checks=checks_record("running", "x", unsettled=1),
                pull_request_url="https://evil.example/pull/2",
            ),
            result_json(
                review=review_record("clean"),
                checks=checks_record("failing"),
                pull_request_url="https://evil.example/pull/1",
            ),
        ]
        self.assertEqual(outputs.failing_check_urls(results, "owner"), [url, running])
        self.assertEqual(
            outputs.failing_check_lines([url]),
            f'failing_check_pull_requests=["{url}"]\n',
        )


def infrastructure_record(
    state: str, agent: list[str], defects: list[str] | None = None, **overrides: Any
) -> dict[str, Any]:
    """A ``checks`` record whose entries the egress agent failed, or not (#165)."""
    record = checks_record(state, *agent, *(defects or []), **overrides)
    for entry in record["failing"]:
        entry["kind"] = "infrastructure" if entry["name"] in agent else "defect"
    return record


class InfrastructureChecksTest(unittest.TestCase):
    """Failures at the egress agent are reported apart from defects (#165)."""

    def test_state_reads_and_is_not_a_failure(self) -> None:
        """``infrastructure`` is a state of its own, and no failing check."""
        data = result_json(
            review=review_record("clean"),
            checks=infrastructure_record("infrastructure", ["Lint"]),
        )
        self.assertEqual(review_outcome.checks_state(data), "infrastructure")
        self.assertFalse(review_outcome.checks_failed(data))
        self.assertEqual(review_outcome.failing_check_names(data), [])
        self.assertEqual(review_outcome.infrastructure_check_names(data), ["Lint"])
        self.assertFalse(comments.capped({**data, "round": 10, "mergeable": True}))

    def test_comment_names_them_apart_and_safely(self) -> None:
        """The sentence counts and names them; hostile names are defused."""
        data = result_json(
            review=review_record("clean"),
            checks=infrastructure_record("infrastructure", [HOSTILE_CHECK, "Lint"]),
        )
        text = comments.comment_body(data, "") or ""
        self.assertIn(
            " 2 check(s) failed at the egress agent and need a re-run: Select ## "
            "&lt;!-- x --&gt;",
            text,
        )
        self.assertNotIn("Checks failed on its head", text)
        self.assertNotIn("\n", text)
        self.assertNotIn("<!--", text)

    def test_mixed_failures_stay_failing_and_name_both(self) -> None:
        """A defect beside an infrastructure failure is still a failing head."""
        data = result_json(
            review=review_record("clean"),
            checks=infrastructure_record("failing", ["Agent"], ["Test"]),
        )
        self.assertTrue(review_outcome.checks_failed(data))
        self.assertEqual(review_outcome.failing_check_names(data), ["Test"])
        text = comments.comment_body(data, "") or ""
        self.assertIn(" Checks failed on its head: Test.", text)
        self.assertIn(
            " 1 check(s) failed at the egress agent and need a re-run: Agent.", text
        )

    def test_marker_word_carries_the_new_state(self) -> None:
        """A rerun that turned a failing head into an infrastructure one posts."""
        clean = review_record("clean")
        agent = review_outcome.checks_token(
            result_json(
                review=clean, checks=infrastructure_record("infrastructure", ["Lint"])
            )
        )
        failing = review_outcome.checks_token(
            result_json(review=clean, checks=checks_record("failing", "Lint"))
        )
        assert agent is not None
        self.assertRegex(agent, r"\Ainfrastructure/[0-9a-f]{12}\Z")
        self.assertNotEqual(agent, failing)
        found = round_reads.FOOTER.search(
            f"x\n<!-- code-monkey https://run proposed checks={agent} round=4 -->"
        )
        assert found is not None
        self.assertEqual(found.group("round"), "4")

    def test_report_counts_them_and_outputs_leave_them_out(self) -> None:
        """Their own total and list; the failing-check output keeps defects."""
        url = f"https://github.com/{REPOSITORY}/pull/8"
        agent_only = result_json(
            key="a-1",
            review=review_record("clean"),
            checks=infrastructure_record("infrastructure", ["Lint", "Build"]),
        )
        mixed = result_json(
            key="b-2",
            review=review_record("clean"),
            checks=infrastructure_record("failing", ["Agent"], ["Test"]),
            pull_request_url=url,
        )
        self.assertEqual(
            outputs.failing_check_urls([agent_only, mixed], "owner"), [url]
        )
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            results = root / "results"
            for data in (agent_only, mixed):
                directory = results / str(data["key"])
                directory.mkdir(parents=True)
                (directory / "result.json").write_text(
                    json.dumps(data), encoding="utf-8"
                )
            md, out = root / "report.md", root / "report.json"
            reporting.run_report(
                argparse.Namespace(results=results, output_md=md, output_json=out)
            )
            text = md.read_text(encoding="utf-8")
            report = json.loads(out.read_text(encoding="utf-8"))
        self.assertIn(
            "Head checks: passing 0, infrastructure 1, failing 1, running 0, "
            "none 0, unknown 0, not read 0; with a stale status 0.",
            text,
        )
        self.assertEqual(report["check_totals"]["infrastructure"], 1)
        self.assertEqual(report["infrastructure_check_failures"], 3)
        self.assertIn("failed at the egress agent and need a re-run", text)
        listed = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertTrue(any("Lint, Build" in line for line in listed))

    def test_whole_count_outlasts_the_names_kept(self) -> None:
        """Runs the packet bound left out count in the comment and the report."""
        data = result_json(
            review=review_record("clean"),
            checks=infrastructure_record("infrastructure", ["Lint"], infrastructure=3),
        )
        self.assertEqual(review_outcome.infrastructure_count(data), 3)
        text = comments.comment_body(data, "") or ""
        self.assertIn(
            " 3 check(s) failed at the egress agent and need a re-run: Lint and 2 "
            "more.",
            text,
        )
        bare = result_json(
            review=review_record("clean"),
            checks=infrastructure_record("infrastructure", [], infrastructure=2),
        )
        self.assertIn(
            " 2 check(s) failed at the egress agent and need a re-run.",
            comments.comment_body(bare, "") or "",
        )
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            results = root / "results"
            for item in (data, {**bare, "key": "b-2"}):
                directory = results / str(item["key"])
                directory.mkdir(parents=True)
                (directory / "result.json").write_text(
                    json.dumps(item), encoding="utf-8"
                )
            md, out = root / "report.md", root / "report.json"
            reporting.run_report(
                argparse.Namespace(results=results, output_md=md, output_json=out)
            )
            text = md.read_text(encoding="utf-8")
            report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["infrastructure_check_failures"], 5)
        listed = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertTrue(any("Lint and 2 more" in line for line in listed))
        self.assertTrue(any(line.endswith(": 2 not named") for line in listed))

    def test_a_bad_count_falls_back_to_the_names(self) -> None:
        """A count that is no whole number reads as the names the record kept."""
        for value in (-1, "3", True, 10_000):
            data = result_json(
                review=review_record("clean"),
                checks=infrastructure_record(
                    "infrastructure", ["Lint"], infrastructure=value
                ),
            )
            self.assertEqual(review_outcome.infrastructure_count(data), 1, value)

    def test_a_record_without_the_count_still_reads(self) -> None:
        """An older record, before the whole count, keeps its state."""
        data = result_json(
            review=review_record("clean"),
            checks=infrastructure_record("infrastructure", ["Lint"]),
        )
        self.assertEqual(review_outcome.checks_state(data), "infrastructure")
        self.assertEqual(review_outcome.infrastructure_count(data), 1)

    def test_a_defect_left_out_still_fails_a_running_head(self) -> None:
        """A whole defect count outlasts names the bounds cut (#174 review)."""
        agent = [f"a{i:02}" for i in range(30)]
        url = f"https://github.com/{REPOSITORY}/pull/8"
        record = infrastructure_record("running", agent, unsettled=1, infrastructure=30)
        record["defects"] = 1
        data = result_json(
            review=review_record("clean"), checks=record, pull_request_url=url
        )
        self.assertEqual(review_outcome.failing_check_names(data), [])
        self.assertEqual(review_outcome.defect_count(data), 1)
        self.assertTrue(review_outcome.checks_failed(data))
        self.assertEqual(outputs.failing_check_urls([data], "owner"), [url])
        self.assertIn(
            " Checks were still running on its head when the wait ended, and 1 "
            "had failed.",
            comments.comment_body(data, "") or "",
        )
        with tempfile.TemporaryDirectory() as work:
            results = Path(work) / "results"
            directory = results / str(data["key"])
            directory.mkdir(parents=True)
            (directory / "result.json").write_text(json.dumps(data), encoding="utf-8")
            md, out = Path(work) / "report.md", Path(work) / "report.json"
            reporting.run_report(
                argparse.Namespace(results=results, output_md=md, output_json=out)
            )
            text = md.read_text(encoding="utf-8")
        self.assertIn(f"{url}: 1 not named", text)

    def test_marker_word_follows_the_whole_counts(self) -> None:
        """A count past the names kept changes the word (#174 review)."""
        clean = review_record("clean")

        def token(record: dict[str, Any]) -> str | None:
            return review_outcome.checks_token(result_json(review=clean, checks=record))

        agent = [f"a{i:02}" for i in range(30)]
        self.assertNotEqual(
            token(infrastructure_record("infrastructure", agent, infrastructure=31)),
            token(infrastructure_record("infrastructure", agent, infrastructure=32)),
        )
        running = infrastructure_record("running", agent, unsettled=1)
        self.assertNotEqual(
            token({**running, "defects": 1}), token({**running, "defects": 2})
        )
        hidden = token(checks_record("running", unsettled=1, defects=1))
        assert hidden is not None
        self.assertRegex(hidden, r"\Arunning/[0-9a-f]{12}\Z")
        self.assertNotEqual(
            hidden, token(checks_record("running", unsettled=1, defects=2))
        )
        self.assertEqual(
            token(checks_record("failing", "Test", defects=1)),
            token(checks_record("failing", "Test")),
        )
        self.assertEqual(
            token(infrastructure_record("infrastructure", ["Lint"], infrastructure=1)),
            token(infrastructure_record("infrastructure", ["Lint"])),
        )

    def test_a_record_without_the_defect_count_reads_its_names(self) -> None:
        """An older running record fails on the defect names it kept alone."""
        agent_only = result_json(
            review=review_record("clean"),
            checks=infrastructure_record("running", ["Lint"], unsettled=1),
        )
        self.assertEqual(review_outcome.checks_state(agent_only), "running")
        self.assertFalse(review_outcome.checks_failed(agent_only))
        mixed = result_json(
            review=review_record("clean"),
            checks=infrastructure_record("running", ["Lint"], ["Test"], unsettled=1),
        )
        self.assertEqual(review_outcome.defect_count(mixed), 1)
        self.assertTrue(review_outcome.checks_failed(mixed))


if __name__ == "__main__":
    unittest.main()
