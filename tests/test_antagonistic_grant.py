# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Granting a pull request more antagonistic reviews (issue #271)."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
grants = import_module("antagonistic_grant")
antagonistic = import_module("antagonistic_request")
comments = import_module("issue_comment")
github = import_module("bot_github")
grant_reads = import_module("grant_reads")
reading = import_module("issue_reads")
parameters = import_module("run_parameters")
reporting = import_module("proposal_report")
round_caps = import_module("round_caps")
round_reads = import_module("round_reads")
revision_check = import_module("revision_check")
revision_reads = import_module("revision_reads")
revision_select = import_module("revision_select")
select = import_module("select_issues")

ORG = "lfreleng-actions"
HEAD = "a" * 40
URL = f"https://github.com/{ORG}/sbom-action/pull/41"
REVIEWERS = frozenset({"lf-releng-antagonistic-review-bot"})
TOKEN = (
    "v1:model:claude-opus-5.5,runtime:180,rounds:10,stale:8,subagents:1,"
    "skills:0,dotgithub:0,review:1,antagonistic:1"
)
BOT = "lf-code-monkey[bot]"


def review(login: str, state: str = "COMMENTED", kind: str = "Bot") -> dict[str, Any]:
    """A REST review by ``login``."""
    return {"user": {"login": login, "type": kind}, "state": state}


APP = "lf-releng-antagonistic-review-bot[bot]"


class InputTest(unittest.TestCase):
    """The ``antagonistic_rounds`` input: its values and where it may go."""

    def test_values(self) -> None:
        """Empty, 0, default and 1-99 pass; anything else is refused."""
        for value in ("", "0", "default", "1", "99"):
            with self.subTest(value=value):
                self.assertEqual(grants.check_input(value), value)
        for value in ("00", "01", "100", "-1", "abc", "1 ", "Default"):
            with (
                self.subTest(value=value),
                self.assertRaises(grants.GrantError),
            ):
                grants.check_input(value)

    def args(self, *extra: str) -> argparse.Namespace:
        """The selector's arguments with ``extra``."""
        return select.build_parser().parse_args(
            [
                "--org",
                "org",
                "--output-dir",
                "out",
                "--model",
                "m",
                "--mode",
                "pull-requests",
                "--guidance-repository",
                "org/.github",
                "--fork-orgs",
                "f.json",
                *extra,
            ]
        )

    def test_selector_needs_named_pull_requests(self) -> None:
        """A grant names pull requests; an issue or a scan never grants."""
        named = self.args("--pull-requests", "org/a#1", "--antagonistic-rounds", "2")
        self.assertEqual(select.parse_targets(named)[2], [("a", 1)])
        for extra in (
            ("--issues", "org/a#3", "--antagonistic-rounds", "2"),
            ("--revise-only", "--antagonistic-rounds", "0"),
            ("--pull-requests", "org/a#1", "--antagonistic-rounds", "100"),
        ):
            with (
                self.subTest(extra=extra),
                self.assertRaises(reading.SelectionError),
            ):
                select.parse_targets(self.args(*extra))

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_workflow_input_check(self) -> None:
        """The select job refuses a bad value, or one without pull requests."""
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/code-monkey.yaml").read_text(encoding="utf-8")
        )
        step = next(
            s for s in workflow["jobs"]["select"]["steps"] if s.get("id") == "budget"
        )
        base = {
            "MODE": "pull-requests",
            "MAX_PRS": "10",
            "MAX_RUNTIME": "60",
            "MAX_ROUNDS": "10",
            "STALE_MINUTES": "8",
            "MAX_AGENTS": "1",
            "MODEL": "auto",
            "ISSUE_REPOSITORIES": "",
            "ISSUES_RAW": "",
            "ISSUE_COUNT": "0",
            "PULL_REQUESTS_RAW": "o/a#2",
            "PULL_COUNT": "1",
            "REVISE": "true",
            "REVISE_ONLY": "false",
            "OUTSTANDING_ONLY": "false",
            "ORG": "o",
            "GUIDANCE_REPOSITORY": "o/.github",
        }
        cases: tuple[tuple[dict[str, str], str | None], ...] = (
            ({"ANTAGONISTIC_ROUNDS": ""}, None),
            ({"ANTAGONISTIC_ROUNDS": "0"}, None),
            ({"ANTAGONISTIC_ROUNDS": "default"}, None),
            ({"ANTAGONISTIC_ROUNDS": "99"}, None),
            ({"ANTAGONISTIC_ROUNDS": "00"}, "must be empty, 0, default"),
            ({"ANTAGONISTIC_ROUNDS": "100"}, "must be empty, 0, default"),
            ({"ANTAGONISTIC_ROUNDS": "-1"}, "must be empty, 0, default"),
            ({"ANTAGONISTIC_ROUNDS": "abc"}, "must be empty, 0, default"),
            (
                {
                    "ANTAGONISTIC_ROUNDS": "2",
                    "PULL_REQUESTS_RAW": "",
                    "PULL_COUNT": "0",
                    "REVISE_ONLY": "true",
                },
                "antagonistic_rounds needs pull_requests",
            ),
        )
        for overrides, error in cases:
            with self.subTest(**overrides), tempfile.TemporaryDirectory() as holder:
                proc = subprocess.run(
                    ["bash", "-e", "-c", str(step["run"])],
                    env={
                        "PATH": os.environ["PATH"],
                        **base,
                        **overrides,
                        "GITHUB_OUTPUT": str(Path(holder) / "output"),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if error is None:
                    self.assertEqual(proc.returncode, 0, proc.stdout)
                else:
                    self.assertEqual(proc.returncode, 1, proc.stdout)
                    self.assertIn(error, proc.stdout)

    def test_continuation_forwards_nothing(self) -> None:
        """The continue job passes empty, which keeps the pull request's grant."""
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/code-monkey-cron.yaml").read_text(
                encoding="utf-8"
            )
        )
        steps = workflow["jobs"]["continue"]["steps"]
        self.assertNotIn("antagonistic_rounds", json.dumps(steps))
        self.assertIn("antagonistic_rounds", workflow["jobs"]["code-monkey"]["with"])


class ResolveTest(unittest.TestCase):
    """The input and the latest footer resolve to a total, or none."""

    def test_more_counts_from_the_reviews_posted(self) -> None:
        """Three posted and 2 gives five in all."""
        self.assertEqual(grants.resolve("2", None, lambda: 3), (5, 3))

    def test_zero_is_no_cap_and_default_is_none(self) -> None:
        """0 gives no cap; default drops the footer's grant unread."""
        self.assertEqual(grants.resolve("0", None, lambda: 7), (0, 7))
        self.assertEqual(
            grants.resolve("default", f"{TOKEN},acap:5", self.fail), (None, None)
        )

    def test_empty_keeps_the_footers_grant(self) -> None:
        """Empty takes acap; a token without one, or none, grants nothing."""
        self.assertEqual(grants.resolve("", f"{TOKEN},acap:5", lambda: 4), (5, 4))
        self.assertEqual(grants.resolve("", f"{TOKEN},acap:0", lambda: 4), (0, 4))
        self.assertEqual(grants.resolve("", TOKEN, self.fail), (None, None))
        self.assertEqual(grants.resolve("", None, self.fail), (None, None))

    def test_a_bad_footer_grants_nothing(self) -> None:
        """A malformed acap warns and falls back to the default."""
        printed = io.StringIO()
        with redirect_stdout(printed):
            kept = grants.resolve("", f"{TOKEN},acap:x", self.fail)
        self.assertEqual(kept, (None, None))
        self.assertIn("::warning::", printed.getvalue())

    def test_a_total_past_the_bound_is_refused(self) -> None:
        """Nothing records more than 999."""
        with self.assertRaises(grants.GrantError):
            grants.resolve("99", None, lambda: 901)

    def test_count_reads_listed_apps_only(self) -> None:
        """Other Apps, users, pending and dismissed reviews do not count."""
        listing = [
            review(APP),
            review(APP, "CHANGES_REQUESTED"),
            review(APP, "PENDING"),
            review(APP, "DISMISSED"),
            review("copilot-pull-request-reviewer[bot]"),
            review(APP, kind="User"),
            review(APP, "APPROVED"),
        ]
        with patch.object(github, "api_list", return_value=listing) as api:
            count = grant_reads.antagonistic_count("o/r", 41, REVIEWERS)
        self.assertEqual(count, 3)
        api.assert_called_once_with("repos/o/r/pulls/41/reviews")

    def test_count_fails_closed(self) -> None:
        """An unreadable page raises; no grant rests on a partial count."""
        with (
            patch.object(github, "api_list", side_effect=github.GitHubError("no")),
            self.assertRaises(github.GitHubError),
        ):
            grant_reads.antagonistic_count("o/r", 41, REVIEWERS)


class TokenTest(unittest.TestCase):
    """The footer's optional ``acap`` field."""

    def test_with_and_without(self) -> None:
        """Both decode to the same set; the grant reads back."""
        self.assertEqual(parameters.decode(f"{TOKEN},acap:5"), parameters.decode(TOKEN))
        self.assertEqual(parameters.grant_of(f"{TOKEN},acap:5"), 5)
        self.assertEqual(parameters.grant_of(f"{TOKEN},acap:0"), 0)
        self.assertIsNone(parameters.grant_of(TOKEN))

    def test_malformed_is_refused(self) -> None:
        """A value of the wrong shape, or a second acap, fails the token."""
        for tail in ("acap:x", "acap:", "acap:05", "acap:1000", "acap:5,acap:5"):
            with (
                self.subTest(tail=tail),
                self.assertRaises(parameters.ParameterError),
            ):
                parameters.decode(f"{TOKEN},{tail}")

    def test_footer_records_a_grant_only(self) -> None:
        """No grant writes the token as before; a grant follows it."""
        self.assertEqual(parameters.footer_field(TOKEN), f" params={TOKEN}")
        self.assertEqual(parameters.footer_field(TOKEN, 5), f" params={TOKEN},acap:5")
        self.assertEqual(parameters.footer_field(TOKEN, 0), f" params={TOKEN},acap:0")
        self.assertNotIn("=", parameters.footer_field(TOKEN, 5).split("params=")[1])


class PersistenceTest(unittest.TestCase):
    """A grant rides the footers from round to round."""

    def last_params(self, *footers: str) -> str | None:
        """The token the round history reads from these footers."""
        entries = [
            {
                "user": {"login": BOT},
                "body": f"r{n}\n\n<!-- code-monkey https://run/{n} proposed"
                f" round={n} pr=41{extra} -->",
                "created_at": f"2026-11-01T{n:02d}:00:00Z",
            }
            for n, extra in enumerate(footers, start=1)
        ]
        with patch.object(reading, "api_page", return_value=entries):
            history = round_reads.round_history("o/r", 7, BOT, None, 41)
        return history.last_params

    def test_an_empty_input_keeps_the_grant(self) -> None:
        """Round two, dispatched with nothing, keeps acap:5 and records it."""
        first = parameters.footer_field(TOKEN, 5)
        token = self.last_params(first)
        cap, posted = grants.resolve("", token, lambda: 4)
        self.assertEqual((cap, posted), (5, 4))
        second = parameters.footer_field(TOKEN, cap)
        self.assertEqual(
            grants.resolve("", self.last_params(first, second), int), (5, 0)
        )

    def test_default_drops_it(self) -> None:
        """The round after a default dispatch records and keeps none."""
        first = parameters.footer_field(TOKEN, 5)
        cap, _ = grants.resolve("default", self.last_params(first), self.fail)
        second = parameters.footer_field(TOKEN, cap)
        self.assertEqual(second, f" params={TOKEN}")
        token = self.last_params(first, second)
        self.assertEqual(grants.resolve("", token, self.fail), (None, None))


class CeilingTest(unittest.TestCase):
    """The rounds in all a grant allows."""

    def test_cases(self) -> None:
        """No grant 60; total 5 60; total 8 90; no cap with 7 posted 90."""
        self.assertEqual(grants.ceiling(), 60)
        self.assertEqual(grants.ceiling(5, 3), 60)
        self.assertEqual(grants.ceiling(8, 3), 90)
        self.assertEqual(grants.ceiling(0, 7), 90)
        self.assertEqual(grants.ceiling(0, None), 60)
        self.assertEqual(grants.ceiling(1000, 3), 60)

    def test_every_reader_asks_the_shared_function(self) -> None:
        """No reader of the ceiling keeps the literal sixty."""
        for name in (
            "revision_select",
            "revision_check",
            "round_caps",
            "proposal_report",
            "late_comments",
        ):
            with self.subTest(module=name):
                text = (ROOT / "scripts" / f"{name}.py").read_text(encoding="utf-8")
                self.assertNotIn("MAX_TOTAL_ROUNDS", text)
                self.assertIsNone(re.search(r"\b60\b", text))

    def test_a_grant_lifts_the_cap(self) -> None:
        """Round 60 caps without a grant and not with total 8; 90 caps both."""
        result = {"verdict": "abstain", "round": 60, "segment_round": 1}
        self.assertTrue(round_caps.at_cap(result))
        self.assertFalse(round_caps.at_cap({**result, "antagonistic_cap": 8}))
        capped = {**result, "round": 90, "antagonistic_cap": 8}
        self.assertTrue(round_caps.at_cap(capped))
        self.assertIn("round cap of 90 over every", round_caps.cap_notice(capped))
        self.assertIn("round cap of 90 reached in all", reporting.cap_detail(capped))


class RevocationTest(unittest.TestCase):
    """A dispatch past sixty rounds still records a removed or lower grant."""

    def history(self, highest: int, segment: int = 1) -> Any:
        """A round history at global round ``highest``."""
        return round_reads.RoundHistory(
            highest=highest,
            summaries=[],
            since=None,
            last_verdict=None,
            segment=segment,
        )

    def select_round(
        self, highest: int, granted: dict[str, Any], segment: int = 1
    ) -> int:
        """The selector's segment round for the pull request, or ``Skip``."""
        inputs = revision_select.Inputs(org=ORG, bot={"login": BOT}, fork_orgs={})
        with patch.object(revision_reads, "handback_review", return_value=None):
            return revision_select.next_segment_round(
                "o/r",
                {"number": 41, "head_sha": HEAD},
                self.history(highest, segment),
                inputs,
                None,
                granted,
            )

    def test_entry_records_the_grant_removed(self) -> None:
        """``default`` over a footer's acap:8 records it; over none, nothing."""
        listing = [review(APP)] * 7
        with patch.object(github, "api_list", return_value=listing):
            fields = grant_reads.entry_fields(
                "o/r", 41, "default", f"{TOKEN},acap:8", REVIEWERS
            )
            plain = grant_reads.entry_fields("o/r", 41, "default", TOKEN, REVIEWERS)
        self.assertEqual(
            fields,
            {
                "antagonistic_cap": None,
                "antagonistic_posted": 7,
                "antagonistic_revoked": 8,
            },
        )
        self.assertEqual(plain, {"antagonistic_cap": None, "antagonistic_posted": None})

    def test_entry_records_the_grant_replaced(self) -> None:
        """``1`` over acap:8 with three reviews records 8; the same total, nothing."""
        listing = [review(APP)] * 3
        with patch.object(github, "api_list", return_value=listing) as listed:
            lower = grant_reads.entry_fields(
                "o/r", 41, "1", f"{TOKEN},acap:8", REVIEWERS
            )
        self.assertEqual(listed.call_count, 1)
        self.assertEqual(
            lower,
            {
                "antagonistic_cap": 4,
                "antagonistic_posted": 3,
                "antagonistic_revoked": 8,
            },
        )
        with patch.object(github, "api_list", return_value=listing):
            same = grant_reads.entry_fields(
                "o/r", 41, "5", f"{TOKEN},acap:8", REVIEWERS
            )
            fresh = grant_reads.entry_fields("o/r", 41, "1", TOKEN, REVIEWERS)
        self.assertNotIn("antagonistic_revoked", same)
        self.assertNotIn("antagonistic_revoked", fresh)

    def test_the_lower_grant_round_runs_under_the_old_ceiling(self) -> None:
        """Round 66 runs to record total 4 over 8; its result caps at sixty."""
        lower = {
            "antagonistic_cap": 4,
            "antagonistic_posted": 3,
            "antagonistic_revoked": 8,
        }
        self.assertEqual(grants.selection_ceiling(lower), 90)
        self.assertEqual(self.select_round(65, lower), 2)
        with self.assertRaises(revision_select.Skip):
            self.select_round(65, {**lower, "antagonistic_revoked": None})
        result = {"verdict": "proposed", "round": 66, "segment_round": 2}
        self.assertTrue(round_caps.at_cap({**result, "antagonistic_cap": 4}))

    def test_the_removal_round_runs_under_the_old_ceiling(self) -> None:
        """Round 66 runs to record removing total 8; without it, it skips."""
        removal = {"antagonistic_cap": None, "antagonistic_revoked": 8}
        self.assertEqual(grants.selection_ceiling(removal), 90)
        self.assertEqual(grants.ceiling_of(removal), 60)
        open_ended = {**removal, "antagonistic_revoked": 0, "antagonistic_posted": 7}
        self.assertEqual(grants.selection_ceiling(open_ended), 90)
        self.assertEqual(self.select_round(65, removal), 2)
        with self.assertRaises(revision_select.Skip):
            self.select_round(65, {"antagonistic_cap": None})
        with self.assertRaises(revision_select.Skip):
            self.select_round(90, removal)

    def test_its_result_offers_no_further_round(self) -> None:
        """The round's result carries no grant, so it caps at sixty."""
        result = {"verdict": "proposed", "round": 66, "segment_round": 2}
        self.assertTrue(round_caps.at_cap({**result, "antagonistic_posted": 7}))
        self.assertEqual(antagonistic.unmet(clean(round=66)), round_caps.AT_CAP)

    def test_a_skipped_removal_says_the_grant_stands(self) -> None:
        """At a segment's cap the reason names the grant left recorded."""
        removal = {"antagonistic_cap": None, "antagonistic_revoked": 8}
        with self.assertRaises(revision_select.Skip) as raised:
            self.select_round(20, removal, segment=10)
        self.assertIn(grants.UNRECORDED, str(raised.exception))
        with self.assertRaises(revision_select.Skip) as plain:
            self.select_round(20, {"antagonistic_cap": 8}, segment=10)
        self.assertNotIn(grants.UNRECORDED, str(plain.exception))

    def test_the_publisher_checks_the_removal(self) -> None:
        """Round 66 passes with the removal; a bad removal fails the check."""
        base: dict[str, Any] = {
            "task": "revise",
            "repository": "o/r",
            "rebase_sha": "c" * 40,
            "pull_request": {"number": 41, "url": "u", "head_sha": HEAD},
            "round": 66,
            "threads": [],
        }
        revision_check.check_entry({**base, "antagonistic_revoked": 8})
        revision_check.check_entry(
            {**base, "antagonistic_cap": 4, "antagonistic_revoked": 8}
        )
        for bad in (
            {},
            {"antagonistic_revoked": "8"},
            {"antagonistic_revoked": 1000},
            {"antagonistic_revoked": 8, "antagonistic_cap": 8},
        ):
            with (
                self.subTest(bad=bad),
                self.assertRaises(revision_check.PublishError),
            ):
                revision_check.check_entry({**base, **bad})


def clean(**changes: Any) -> dict[str, Any]:
    """A live published revision round whose Copilot review of the head is clean."""
    item: dict[str, Any] = {
        "schema": 1,
        "key": "sbom-action-40",
        "repository": f"{ORG}/sbom-action",
        "issue": 40,
        "verdict": "proposed",
        "reasons": [],
        "dry_run": False,
        "mode": "pull-requests",
        "commits": [HEAD],
        "pull_request_url": URL,
        "pull_number": 41,
        "round": 2,
        "segment_round": 1,
        "mergeable": True,
        "review": {
            "requested": True,
            "verdict": "clean",
            "assessment": "approval",
            "unresolved_threads": 0,
            "suppressed": 0,
            "previously_missed": 0,
            "reasons": [],
            "review_id": 1,
            "commit_id": HEAD,
        },
        "checks": {
            "state": "passing",
            "commit_id": HEAD,
            "failing": [],
            "dropped": 0,
            "unsettled": 0,
            "read_at": "2026-11-06T00:00:00Z",
            "reason": None,
        },
    }
    item.update(changes)
    return item


class TextTest(unittest.TestCase):
    """The comment and the report name the grant."""

    def test_comment(self) -> None:
        """A total names the reviews so far; no cap says so; none says nothing."""
        total = comments.comment_body(
            clean(antagonistic_cap=5, antagonistic_posted=3), "https://run"
        )
        self.assertIn("Antagonistic reviews allowed: 5 in all (3 so far).", total)
        open_ended = comments.comment_body(
            clean(antagonistic_cap=0, antagonistic_posted=3), "https://run"
        )
        self.assertIn("Antagonistic reviews allowed: no cap.", open_ended)
        plain = comments.comment_body(clean(), "https://run")
        self.assertNotIn("Antagonistic reviews allowed", plain)

    def test_report(self) -> None:
        """A result's row names its grant beside the issue; no grant, nothing."""
        row = reporting.report_row(clean(antagonistic_cap=5, antagonistic_posted=3))
        self.assertIn(
            "#40 (round 2); Antagonistic reviews allowed: 5 in all (3 so far) |", row
        )
        self.assertNotIn("Antagonistic", reporting.report_row(clean()))


class NominationTest(unittest.TestCase):
    """A grant moves the nomination's ceiling."""

    def test_a_round_at_its_scaled_ceiling_is_not_nominated(self) -> None:
        """Round 60 is at the cap without a grant, and below a total of 8's."""
        self.assertEqual(antagonistic.unmet(clean(round=60)), round_caps.AT_CAP)
        self.assertIsNone(antagonistic.unmet(clean(round=60, antagonistic_cap=8)))


if __name__ == "__main__":
    unittest.main()
