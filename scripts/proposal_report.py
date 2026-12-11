# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Merge every per-issue ``result.json`` into the run's report."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import antagonistic_request as antagonistic
import continuation
import inherited_checks
import named_holds
import proposal_model as model
import proposal_policy as policy
import report_outputs as outputs
import review_outcome
import revision_reads as revisions
import round_caps as caps
import session_usage as usage
import stale_statuses as stale
import unreviewed_heads
import workflow_grant
from proposal_policy import PublishError
from proposal_report_rows import cell, report_row, review_only_lines
from proposal_report_rows import review_cell as review_cell

SCHEMA = 1
REVIEW_COLUMNS = (*review_outcome.REVIEW_VERDICTS, "none")


MERGE_COLUMNS = ("true", "false", "unknown", "none")
MERGE_NAMES = {
    "true": "mergeable",
    "false": "conflicting",
    "unknown": "unconfirmed",
    "none": "not probed",
}


def cap_detail(item: dict[str, Any]) -> str:
    """The report's word for a capped round, as the issue comment's notice has it."""
    if not caps.capped(item):
        return ""
    if caps.spent_of(item) >= caps.ceiling_of(item):
        return (
            f"; round cap of {caps.ceiling_of(item)} reached in all,"
            " a human must take over"
        )
    if caps.guard_reached(item):
        return (
            f"; {revisions.MAX_STALE_ROUNDS} superseded rounds reached,"
            " a human must look"
        )
    return (
        "; round cap reached for this antagonistic review round, a human must take over"
    )


def conflict_lines(results: list[dict[str, Any]]) -> list[str]:
    """The pull requests whose head conflicts, listed apart from the ready ones."""
    conflicting = [item for item in results if item.get("mergeable") is False]
    if not conflicting:
        return []
    lines = [
        "Pull requests that conflict with their default branch: GitHub ran no "
        "CI on them, so they are not ready whatever their review says. Each "
        "needs a rebase: a later round makes it, or a human at the round cap.",
        "",
    ]
    for item in conflicting:
        label = cell(f"{item.get('repository')}#{item.get('issue')}")
        url = cell(item.get("pull_request_url") or "—")
        behind = item.get("base_behind_by")
        detail = (
            f", {behind} commit{'s' if behind != 1 else ''} behind"
            if type(behind) is int
            else ""
        )
        detail += cap_detail(item)
        lines.append(f"- {label}: {url}{detail}")
    return [*lines, ""]


CHECK_COLUMNS = (*review_outcome.CHECK_STATES, "not read")


@dataclass
class ReportTotals:
    """Counts accumulated for the run report."""

    verdicts: dict[str, int]
    reviews: dict[str, int]
    merges: dict[str, int]
    checks: dict[str, int]
    infrastructure_failures: int = 0
    stale_heads: int = 0


def report_table(
    results: list[dict[str, Any]], unreadable: list[str]
) -> tuple[list[str], ReportTotals]:
    """Build the result table and its outcome counts."""
    lines = [
        "## Code monkey results",
        "",
        "| Issue | Verdict | Output | Copilot review | Premium requests "
        "| Models | Detail |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    totals = ReportTotals(
        dict.fromkeys(policy.VERDICTS, 0),
        dict.fromkeys(REVIEW_COLUMNS, 0),
        dict.fromkeys(MERGE_COLUMNS, 0),
        dict.fromkeys(CHECK_COLUMNS, 0),
    )
    for item in results:
        verdict = str(item.get("verdict"))
        totals.verdicts[verdict] = totals.verdicts.get(verdict, 0) + 1
        totals.reviews[review_outcome.review_verdict(item) or "none"] += 1
        totals.merges[review_outcome.merge_token(item) or "none"] += 1
        state = review_outcome.checks_state(item)
        totals.checks[state or "not read"] += 1
        totals.infrastructure_failures += review_outcome.infrastructure_count(item)
        totals.stale_heads += bool(stale.contexts(item, state))
        lines.append(report_row(item))
    for problem in unreadable:
        lines.append(f"| — | unreadable | — | — | — | — | {cell(problem)} |")
    if not results and not unreadable:
        lines.append("| — | — | — | — | — | — | no proposals |")
    return lines, totals


# Failing check names a report line lists; the record keeps the rest.
MAX_LISTED_CHECKS = 10


def failing_check_lines(results: list[dict[str, Any]]) -> list[str]:
    """The pull requests published with failing checks, each with the names.

    A head whose wait ended with some checks still running counts when
    it already had failures, as the comment and the round cap treat it.
    Check names come from the code under review: each is bounded and
    escaped as the comment's are, then the line is one cell's worth of
    text, as every result field is.
    """
    failing = [item for item in results if review_outcome.checks_failed(item)]
    if not failing:
        return []
    lines = [
        "Pull requests published with failing checks on their head: the "
        "publish job reports CI and does not gate on it, so a revision "
        "round or a human must fix them.",
        "",
    ]
    for item in failing:
        label = cell(f"{item.get('repository')}#{item.get('issue')}")
        url = cell(item.get("pull_request_url") or "—")
        names = review_outcome.failing_check_names(item)
        shown = names[:MAX_LISTED_CHECKS]
        listed = policy.failing_checks_text(list(shown))
        more = review_outcome.defect_count(item) - len(shown)
        if more > 0:
            listed += f" and {more} more" if listed else f"{more} not named"
        detail = f": {cell(listed)}" if listed else ""
        detail += cap_detail(item)
        lines.append(f"- {label}: {url}{detail}")
    return [*lines, ""]


def infrastructure_check_lines(results: list[dict[str, Any]]) -> list[str]:
    """The pull requests whose checks failed at the egress agent, with the names.

    Those runs failed before the job ran its own steps, so they need a
    re-run, not a fix; a head that also failed a defect is listed here
    and among the failing checks. Names are bounded and escaped as
    ``failing_check_lines`` bounds and escapes them.
    """
    listed = [item for item in results if review_outcome.infrastructure_count(item)]
    if not listed:
        return []
    lines = [
        "Pull requests with checks that failed at the egress agent and need a "
        "re-run: infrastructure, not a defect of the change, so they spend no "
        "revision round.",
        "",
    ]
    for item in listed:
        label = cell(f"{item.get('repository')}#{item.get('issue')}")
        url = cell(item.get("pull_request_url") or "—")
        names = review_outcome.infrastructure_check_names(item)
        shown = names[:MAX_LISTED_CHECKS]
        text = policy.failing_checks_text(list(shown))
        more = review_outcome.infrastructure_count(item) - len(shown)
        if more > 0:
            text += f" and {more} more" if text else f"{more} not named"
        detail = f": {cell(text)}" if text else ""
        lines.append(f"- {label}: {url}{detail}")
    return [*lines, ""]


def attempt_of(item: dict[str, Any]) -> int:
    """The run attempt a result came from; results without one count as 0."""
    value = item.get("run_attempt")
    return value if type(value) is int else 0


def load_results(
    root: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Every result under ``root``, the latest per key, and the unreadable ones."""
    unreadable: list[str] = []
    every: list[dict[str, Any]] = []
    latest: dict[str, dict[str, Any]] = {}
    unkeyed: list[dict[str, Any]] = []
    for path in sorted(root.rglob("result.json")):
        try:
            item = model.load_json(path, str(path))
        except PublishError as exc:
            unreadable.append(str(exc))
            continue
        every.append(item)
        key = item.get("key")
        if not isinstance(key, str):
            unkeyed.append(item)
        elif attempt_of(item) >= attempt_of(latest.get(key, {})):
            # A retried publish entry uploads a result per attempt; the
            # latest one describes the issue, so count it once.
            latest[key] = item
    return every, [latest[key] for key in sorted(latest)] + unkeyed, unreadable


def write_outputs(
    args: argparse.Namespace, results: list[dict[str, Any]], lines: list[str]
) -> dict[str, Any]:
    """The pull request links as outputs, when an org is named (DESIGN.md 18.6).

    Returns the fields ``report.json`` gains and adds any warning to
    ``lines``.
    """
    org: str | None = getattr(args, "org", None)
    if org is None:
        return {}
    pulls, excluded = outputs.pull_request_urls(results, org)
    unmergeable = outputs.unmergeable_urls(results, org)
    failing = outputs.failing_check_urls(results, org)
    heads = antagonistic.nominations(results, pulls)
    nominated = list(heads)
    continuing = continuation.continuing(results, pulls)
    extra: dict[str, Any] = {
        "pull_requests": pulls,
        "unmergeable_pull_requests": unmergeable,
        "failing_check_pull_requests": failing,
        "antagonistic_pull_requests": nominated,
        "antagonistic_heads": heads,
        "continue_pull_requests": continuing,
        "excluded_pull_request_urls": excluded,
    }
    if nominated:
        lines += [
            "Pull requests nominated for an antagonistic review, which the "
            "request job asks the review bot for when the switch is on: "
            + ", ".join(cell(pull) for pull in nominated)
            + ".",
            "",
        ]
    if continuing:
        lines += [
            "Pull requests whose round left work outstanding, which the "
            "caller may continue with their next round: "
            + ", ".join(cell(pull) for pull in continuing)
            + ".",
            "",
        ]
    if excluded:
        # The refused values descend from agent output; only the
        # count is printed.
        lines += [
            f"The run's outputs left {excluded} pull request link"
            f"{'s' if excluded != 1 else ''} out: not a pull request "
            "in this organisation.",
            "",
        ]
        print(
            f"::warning::{excluded} pull request link(s) failed validation "
            "and were left out of the run's outputs"
        )
    github_output: Path | None = getattr(args, "github_output", None)
    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as handle:
            handle.write(outputs.output_lines(pulls))
            handle.write(outputs.unmergeable_lines(unmergeable))
            handle.write(outputs.failing_check_lines(failing))
            handle.write(antagonistic.output_lines(heads))
            handle.write(continuation.output_lines(continuing))
    return extra


def run_report(args: argparse.Namespace) -> None:
    """Merge every result.json into one table."""
    every, results, unreadable = load_results(args.results)
    lines, totals = report_table(results, unreadable)
    spend = usage.total_spend(every, results)
    # The select job's file, which the report step verified and passes on.
    unreviewed, invalid = unreviewed_heads.accepted(
        unreviewed_heads.read(getattr(args, "unreviewed_heads", None)),
        getattr(args, "org", None),
    )
    lines += [
        "",
        f"Proposed {totals.verdicts['proposed']}, "
        f"abstained {totals.verdicts['abstain']}, "
        f"handed off {totals.verdicts.get('handoff', 0)}, "
        f"rejected {totals.verdicts['rejected']}, "
        f"failed {totals.verdicts['author-failed']}, "
        f"publish failures {totals.verdicts.get('publish-failed', 0)}; "
        f"premium requests {spend:g}.",
        "",
        "Copilot reviews: "
        + ", ".join(f"{name} {totals.reviews[name]}" for name in REVIEW_COLUMNS)
        + ".",
        "",
        "Pull request heads: "
        + ", ".join(
            f"{MERGE_NAMES[name]} {totals.merges[name]}" for name in MERGE_COLUMNS
        )
        + ".",
        "",
        "Head checks: "
        + ", ".join(f"{name} {totals.checks[name]}" for name in CHECK_COLUMNS)
        + f"; with a stale status {totals.stale_heads}.",
        "",
        *conflict_lines(results),
        *workflow_grant.all_report_lines(results, cell),
        *failing_check_lines(results),
        *infrastructure_check_lines(results),
        *inherited_checks.report_lines(results, cell),
        *unreviewed_heads.report_lines(unreviewed, invalid),
        *review_only_lines(results),
        policy.REVISION_DISCLOSURE,
        "",
    ]
    extra = write_outputs(args, results, lines)
    args.output_md.parent.mkdir(parents=True, exist_ok=True)
    args.output_md.write_text("\n".join(lines), encoding="utf-8")
    args.output_json.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "totals": totals.verdicts,
                "review_totals": totals.reviews,
                "merge_totals": totals.merges,
                "check_totals": totals.checks,
                "infrastructure_check_failures": totals.infrastructure_failures,
                "stale_status_heads": totals.stale_heads,
                "premium_requests": spend,
                "unreadable": unreadable,
                "unreviewed_heads": unreviewed_heads.entries(unreviewed),
                "named_not_worked": named_holds.entries(unreviewed),
                "review_only_entries": [
                    {
                        "repository": item.get("repository"),
                        "issue": item.get("issue"),
                        "pull_request_url": item.get("pull_request_url"),
                        "outcome": (
                            review_outcome.review_verdict(item) or "not requested"
                        ),
                    }
                    for item in results
                    if item.get("task") == "review"
                ],
                "results": results,
                **extra,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
