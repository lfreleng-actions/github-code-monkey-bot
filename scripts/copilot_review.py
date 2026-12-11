# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Request and await a Copilot review for a bot pull request.

The trusted publish job requests a review, confirms the request, then
polls for a review of the published head. The same bounded wait reads
unresolved threads and the head's checks; a missing review stays
pending, never clean.
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import time
from collections.abc import Callable
from typing import Any, cast

import bot_github as github
import copilot_review_helpers as helpers
import copilot_review_requests as requests
import copilot_review_wait as review_wait
import head_checks
import issue_recheck as recheck
import proposal_model as model
import review_attempts
import review_request
import review_verdict as verdicts
import stale_statuses as stale
import transient_reads as transient
from copilot_review_helpers import (
    annotation,
    published,
    published_head,
    request_and_await_review,
    review_only_preflight,
    reviewer_text,
    write_result,
)
from copilot_review_helpers import (
    pull_reference as pull_reference,
)
from copilot_review_requests import retry_review_request
from review_request import REVIEWER_LOGIN as REVIEWER_LOGIN
from review_request import head_review
from review_verdict import Verdict

DEFAULT_WAIT_MINUTES = 30
# The names the request step logs for the token it holds, never the
# token: a Copilot user's PAT when the caller passes one, else the
# App's pull request token (DESIGN.md section 10.4).
CREDENTIALS = ("review token", "App token")
POLL_SECONDS = review_wait.POLL_SECONDS
READ_BUDGET_SECONDS = review_wait.READ_BUDGET_SECONDS
RESERVE_SECONDS = review_wait.RESERVE_SECONDS
# A refused request leaves nothing to wait for but a maintainer's own
# request, so the wait polls this long for one, on top of the reserve,
# instead of the full wait.
UNREQUESTED_POLL_MINUTES = review_wait.UNREQUESTED_POLL_MINUTES
UNREQUESTED_WAIT_MINUTES = review_wait.UNREQUESTED_WAIT_MINUTES
WaitExpired = review_wait.WaitExpired
THREADS_QUERY = review_wait.THREADS_QUERY


def pull_head(repository: str, number: int) -> str:
    """The pull request's current head commit."""
    data = github.api_object(f"repos/{repository}/pulls/{number}")
    head = data.get("head")
    if not isinstance(head, dict):
        raise github.GitHubError("pull request reply carried no head")
    return github.require_sha(cast("dict[str, Any]", head), "sha", "pull request head")


unresolved_threads = review_wait.unresolved_threads


def wait_reads() -> review_wait.WaitReads:
    """Bind the wait to this module's replaceable reads."""

    def await_from_config(
        repository: str,
        number: int,
        head_sha: str,
        config: review_wait.WaitConfig,
    ) -> tuple[Verdict, int | None]:
        return await_review(
            repository,
            number,
            head_sha,
            wait_minutes=config.wait_minutes,
            clock=config.clock,
            sleep=config.sleep,
            started=config.started,
            retries=config.retries,
            warnings=config.warnings,
            retry_request=config.retry_request,
            retry_on_error=config.retry_on_error,
            initial_review_id=config.initial_review_id,
            initial_review_known=config.initial_review_known,
            deadline_updated=config.deadline_updated,
        )

    return review_wait.WaitReads(
        head_review, unresolved_threads, pull_head, await_from_config
    )


def await_review(
    repository: str,
    number: int,
    head_sha: str,
    *,
    wait_minutes: int = DEFAULT_WAIT_MINUTES,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    started: float | None = None,
    retries: transient.Retries | None = None,
    warnings: list[str] | None = None,
    retry_request: Callable[[], review_request.RequestOutcome] | None = None,
    retry_on_error: bool = True,
    initial_review_id: int | None = None,
    initial_review_known: bool = True,
    deadline_updated: Callable[[float], None] | None = None,
) -> tuple[Verdict, int | None]:
    """Poll for Copilot's review of the head within the bounded wait."""
    return review_wait.await_review(
        repository,
        number,
        head_sha,
        wait_reads(),
        config=review_wait.WaitConfig(
            wait_minutes,
            clock,
            sleep,
            started,
            retries,
            warnings,
            retry_request,
            retry_on_error,
            initial_review_id,
            deadline_updated,
            initial_review_known,
        ),
    )


def await_head(
    repository: str,
    number: int,
    head_sha: str,
    *,
    wait_minutes: int = DEFAULT_WAIT_MINUTES,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    rule: stale.Rule = stale.OFF,
    warnings: list[str] | None = None,
    retry_request: Callable[[], review_request.RequestOutcome] | None = None,
    retry_on_error: bool = True,
    initial_review_id: int | None = None,
    initial_review_known: bool = True,
) -> tuple[Verdict, int | None, head_checks.HeadChecks | None]:
    """Confirm the head, await its review and then the head's checks."""
    return review_wait.await_head(
        repository,
        number,
        head_sha,
        wait_reads(),
        config=review_wait.WaitConfig(
            wait_minutes,
            clock,
            sleep,
            warnings=warnings,
            retry_request=retry_request,
            retry_on_error=retry_on_error,
            initial_review_id=initial_review_id,
            initial_review_known=initial_review_known,
        ),
        rule=rule,
    )


def run_request(args: argparse.Namespace) -> None:
    """Ask for Copilot review and record the request outcome."""
    result = model.load_json(args.result, "result")
    target = published(result)
    if target is None:
        print("no pull request to request a review of")
        return
    withheld = "no review requested and the description left alone"

    def authorize() -> bool:
        return recheck.listed_issue(result, result, withheld)

    if not authorize():
        result["review"] = {**(result.get("review") or {}), "requested": False}
        write_result(args.output, result)
        print(f"review request: withheld; {withheld}")
        return
    head = published_head(result)
    bot_login = getattr(args, "bot_login", "")
    attempt = None
    blocked: str | None = None
    if isinstance(bot_login, str) and bot_login and head is not None:
        try:
            attempt = review_attempts.begin(
                *target,
                bot_login,
                head,
                "publish",
                token=os.environ.get("REVIEW_MARKER_TOKEN"),
            )
        except review_attempts.AttemptLimit as exc:
            blocked = str(exc)
    if not authorize():
        blocked = "review request withheld by live issue authorization"
    outcome = (
        review_request.RequestOutcome(blocked)
        if blocked is not None
        else review_request.request_review(*target, head)
    )
    result["review_request_baseline"] = {
        "review_id": outcome.baseline_review_id,
        "known": outcome.baseline_known,
    }
    if attempt is not None and outcome.warning is not None:
        if authorize():
            review_attempts.finish(
                target[0],
                attempt,
                "refused",
                token=os.environ.get("REVIEW_MARKER_TOKEN"),
            )
    warning = outcome.warning
    record = cast("dict[str, Any]", result.get("review") or {})
    record["requested"] = warning is None
    result["review"] = record
    warnings = cast("list[Any]", result.setdefault("warnings", []))
    added: list[str] = []
    if warning is not None:
        added.append(warning)
        notice = (
            review_request.add_refusal_notice(
                *target, warning, token=os.environ.get("REVIEW_MARKER_TOKEN")
            )
            if authorize()
            else None
        )
    else:
        # A retry that succeeded after a refusal: the notice is stale.
        notice = (
            review_request.remove_refusal_notice(
                *target, token=os.environ.get("REVIEW_MARKER_TOKEN")
            )
            if authorize()
            else None
        )
    if notice is not None:
        added.append(notice)
    warnings.extend(added)
    write_result(args.output, result)
    print(f"review request: {'sent' if warning is None else 'refused'}")
    print(f"credential: {args.credential}")
    if warning is None:
        listed = ", ".join(reviewer_text(r) for r in outcome.reviewers) or "none"
        print(f"requested reviewers: {listed}")
    for line in added:
        print(line)
    if warning is not None:
        print(annotation(warning))


def run_await(args: argparse.Namespace) -> None:
    """Await the head's review and record its outcome."""
    result = model.load_json(args.result, "result")
    target = published(result)
    if target is None:
        print("no pull request to await a review of")
        return
    repository, number = target
    rule = stale.load_rule(
        getattr(args, "stale_statuses", None),
        str(getattr(args, "stale_status_minutes", stale.DEFAULT_MINUTES)),
    )
    record = cast("dict[str, Any]", result.get("review") or {})
    baseline = result.pop("review_request_baseline", {})
    baseline_data: dict[str, Any] = (
        cast("dict[str, Any]", baseline) if isinstance(baseline, dict) else {}
    )
    baseline_review_id = baseline_data.get("review_id")
    if type(baseline_review_id) is not int:
        baseline_review_id = None
    baseline_known = baseline_data.get("known") is not False
    review_id: int | None = None
    wait_minutes = int(args.wait_minutes)
    unrequested = record.get("requested") is False
    warnings = cast("list[str]", result.setdefault("warnings", []))
    if unrequested:
        wait_minutes = min(wait_minutes, UNREQUESTED_WAIT_MINUTES)
    # The review must judge what the publisher pushed: the last commit
    # of the replayed, or adopted, chain. The pull request's current
    # head is read to confirm, never to choose.
    head = published_head(result)
    found: head_checks.HeadChecks | None = None
    if head is None:
        verdict = verdicts.pending("no published head recorded to bind the review to")
    else:

        def retry_request() -> review_request.RequestOutcome:
            return retry_review_request(
                requests.RetryRequest(
                    repository,
                    number,
                    str(getattr(args, "bot_login", "")),
                    head,
                    os.environ.get("REVIEW_MARKER_TOKEN"),
                    warnings,
                ),
                authorize=lambda: recheck.listed_issue(
                    result,
                    result,
                    "no review retry requested and the description left alone",
                ),
            )

        verdict, review_id, found = await_head(
            repository,
            number,
            head,
            wait_minutes=wait_minutes,
            rule=rule,
            warnings=warnings,
            retry_request=retry_request,
            retry_on_error=not unrequested,
            initial_review_id=baseline_review_id,
            initial_review_known=baseline_known,
        )
        if unrequested and found is not None and verdict.verdict == "pending":
            verdict = dataclasses.replace(
                verdict,
                reasons=[
                    *verdict.reasons,
                    f"review not requested, so the wait was cut to "
                    f"{wait_minutes} minutes",
                ],
            )
    record.update(verdict.to_json(review_id=review_id, commit_id=head))
    record.setdefault("requested", False)
    result["review"] = record
    print(f"review: {verdict.verdict}; {'; '.join(verdict.reasons)}")
    result["checks"] = head_checks.record(found, head, verdict.reasons)
    write_result(args.output, result)


def run_review_only(args: argparse.Namespace) -> None:
    """Request and await a review for a selected head without an author session."""
    helpers.run_review_only(
        args,
        helpers.ReviewOnlyServices(
            pull_head,
            head_review,
            unresolved_threads,
            review_only_preflight,
            request_and_await_review,
            await_review,
            retry_review_request,
            recheck.listed_issue,
            DEFAULT_WAIT_MINUTES,
            UNREQUESTED_WAIT_MINUTES,
        ),
    )
