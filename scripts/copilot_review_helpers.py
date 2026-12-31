# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Small helpers shared by the Copilot review command handlers."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import bot_github as github
import copilot_review_requests as requests
import copilot_review_selection
import head_checks
import proposal_model as model
import review_attempts
import review_request
import review_request_evidence
import review_verdict as verdicts
from review_verdict import Verdict

PULL_URL = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)/?$")


@dataclass(frozen=True)
class WaitOptions:
    """Wait duration and warnings collected for one review request."""

    minutes: int
    warnings: list[str]


@dataclass(frozen=True)
class RequestServices:
    """Review-wait operations supplied by the command handler."""

    wait_review: Callable[..., tuple[Verdict, int | None]]
    retry_review: Callable[..., review_request.RequestOutcome]
    unrequested_wait_minutes: int
    authorize: Callable[[], bool]


@dataclass(frozen=True)
class PreflightServices:
    """GitHub reads supplied by the command handler."""

    head_review: Callable[[str, int, str], dict[str, Any] | None]
    unresolved_threads: Callable[[str, int], int]
    pull_head: Callable[[str, int], str]
    default_wait_minutes: int


@dataclass(frozen=True)
class ReviewOnlyServices:
    """Operations used by a review-only command handler."""

    pull_head: Callable[[str, int], str]
    head_review: Callable[[str, int, str], dict[str, Any] | None]
    unresolved_threads: Callable[[str, int], int]
    preflight: Callable[
        [str, int, str, str, PreflightServices],
        tuple[Verdict, int | None] | None,
    ]
    request: Callable[
        [str, int, str, str, WaitOptions, RequestServices],
        tuple[Verdict, int | None, bool],
    ]
    await_review: Callable[..., tuple[Verdict, int | None]]
    retry_review: Callable[..., review_request.RequestOutcome]
    listed_issue: Callable[[dict[str, Any], dict[str, Any], str], bool]
    default_wait_minutes: int
    unrequested_wait_minutes: int


def pull_reference(url: str) -> tuple[str, int]:
    """The ``owner/repo`` and number a pull request URL names."""
    found = PULL_URL.fullmatch(url.strip())
    if found is None:
        raise github.GitHubError(f"not a pull request URL: {url!r}")
    return found.group(1), int(found.group(2))


def published(result: dict[str, Any]) -> tuple[str, int] | None:
    """The pull request a result published, or None when there is none to review."""
    url = result.get("pull_request_url")
    if result.get("dry_run") or result.get("verdict") != "proposed":
        return None
    if not isinstance(url, str) or not url:
        return None
    return pull_reference(url)


def published_head(result: dict[str, Any]) -> str | None:
    """The last commit the publisher replayed or adopted, or None."""
    commits = result.get("commits")
    if not isinstance(commits, list) or not commits:
        return None
    last = cast("list[Any]", commits)[-1]
    if not isinstance(last, str) or not github.SHA_RE.fullmatch(last):
        return None
    return last


def write_result(path: Path, result: dict[str, Any]) -> None:
    """Write result.json back."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


def annotation(text: str) -> str:
    """A ``::warning`` workflow command for a refused review request."""
    data = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::warning title=Copilot review request::{data}"


def reviewer_text(reviewer: review_request.Reviewer) -> str:
    """One reviewer the pull request lists as requested, for the job log."""
    typename, login = reviewer
    return typename if login is None else f"{typename} {login}"


def record_request_warnings(
    repository: str,
    number: int,
    attempt: review_attempts.Attempt | None,
    warning: str | None,
    marker_token: str | None,
    authorize: Callable[[], bool],
) -> list[str]:
    """Keep request, marker and notice failures in the result."""
    added: list[str] = []
    if warning is not None:
        added.append(warning)
        if attempt is not None and authorize():
            try:
                review_attempts.finish(
                    repository, attempt, "refused", token=marker_token
                )
            except github.GitHubError as exc:
                added.append(
                    "could not mark the review request refused: "
                    f"{github.safe_message(exc)}"
                )
        notice = (
            review_request.add_refusal_notice(
                repository, number, warning, token=marker_token
            )
            if authorize()
            else None
        )
    else:
        notice = (
            review_request.remove_refusal_notice(repository, number, token=marker_token)
            if authorize()
            else None
        )
    if notice is not None:
        added.append(notice)
    return added


def request_and_await_review(
    repository: str,
    number: int,
    bot_login: str,
    head: str,
    wait: WaitOptions,
    services: RequestServices,
) -> tuple[Verdict, int | None, bool]:
    """Record, request and await a review for a stable pull-request head."""
    warnings = wait.warnings
    wait_minutes = wait.minutes
    marker_token = os.environ.get("REVIEW_MARKER_TOKEN")
    if not services.authorize():
        return (
            verdicts.pending("review request withheld by live issue authorization"),
            None,
            False,
        )
    attempt: review_attempts.Attempt | None = None
    blocked: str | None = None
    try:
        attempt = review_attempts.begin(
            repository, number, bot_login, head, "review", token=marker_token
        )
    except review_attempts.AttemptLimit as exc:
        warnings.append(str(exc))
        return verdicts.pending(str(exc)), None, False
    except github.GitHubError as exc:
        blocked = (
            f"could not record the review request attempt: {github.safe_message(exc)}"
        )
        warnings.append(blocked)
        wait_minutes = min(wait_minutes, services.unrequested_wait_minutes)
    if blocked is None and not services.authorize():
        return (
            verdicts.pending("review request withheld by live issue authorization"),
            None,
            False,
        )
    if blocked is not None:
        outcome = review_request.RequestOutcome(blocked)
        requested = False
    else:
        outcome = review_request.request_review(repository, number, head)
        requested = outcome.warning is None
        warnings.extend(
            record_request_warnings(
                repository,
                number,
                attempt,
                outcome.warning,
                marker_token,
                services.authorize,
            )
        )
        if outcome.warning is not None:
            wait_minutes = min(wait_minutes, services.unrequested_wait_minutes)
    verdict, review_id = services.wait_review(
        repository,
        number,
        head,
        wait_minutes=wait_minutes,
        warnings=warnings,
        retry_request=lambda: services.retry_review(
            requests.RetryRequest(
                repository,
                number,
                bot_login,
                head,
                marker_token,
                warnings,
                source="review-retry",
            ),
            authorize=services.authorize,
        ),
        retry_on_error=requested,
        initial_review_id=outcome.baseline_review_id,
        initial_review_known=outcome.baseline_known,
    )
    return verdict, review_id, requested


def review_only_preflight(
    repository: str,
    number: int,
    bot_login: str,
    head: str,
    services: PreflightServices,
) -> tuple[Verdict, int | None] | None:
    """Recheck a selected review request while holding the publisher lock."""
    latest = services.head_review(repository, number, head)
    review_id = (
        latest.get("id")
        if latest is not None and type(latest.get("id")) is int
        else None
    )
    if latest is not None:
        threads = services.unresolved_threads(repository, number)
        current = services.pull_head(repository, number)
        if current != head:
            return (
                verdicts.pending(
                    f"head moved from {head[:7]} to {current[:7]} before the "
                    "review request; no review was requested"
                ),
                None,
            )
        found = verdicts.classify(latest.get("body"), threads)
        if found.verdict not in ("pending", "failed"):
            return found, review_id

    attempts = review_attempts.history(repository, number, bot_login, head)
    latest_attempt = attempts.latest
    if latest_attempt is not None and latest_attempt.status == "refused":
        return verdicts.pending("the prior review request was refused"), None
    if (
        latest_attempt is not None
        and latest_attempt.status == "pending"
        and review_attempts.pending_young(
            attempts, datetime.now(UTC), services.default_wait_minutes
        )
        and not review_attempts.answered_after(
            latest_attempt.created_at,
            latest.get("submitted_at") if latest is not None else None,
        )
    ):
        return verdicts.pending("a recent review request is still pending"), None
    if review_request_evidence.recently_pending(
        repository, number, head, services.default_wait_minutes
    ):
        return verdicts.pending(
            "a recent Copilot review request is still pending"
        ), None
    current = services.pull_head(repository, number)
    if current != head:
        return (
            verdicts.pending(
                f"head moved from {head[:7]} to {current[:7]} before the "
                "review request; no review was requested"
            ),
            None,
        )
    return None


def run_review_only(args: Any, services: ReviewOnlyServices) -> None:
    """Request and await a review for a selected head without an author session."""
    selection = model.load_json(args.selection, "selection")
    entry = copilot_review_selection.selected_review_entry(selection, args.key)
    pull = entry.get("pull_request")
    if not isinstance(pull, dict):
        raise github.GitHubError("review-only entry carries no pull request")
    pull_data = cast("dict[str, Any]", pull)
    repository = github.require_str(entry, "repository", "review-only entry")
    number = github.require_int(pull_data, "number", "review-only pull request")
    head = github.require_sha(pull_data, "head_sha", "review-only pull request")
    url = github.require_str(pull_data, "url", "review-only pull request")
    bot_login = github.require_str(entry, "bot_login", "review-only entry")
    warnings: list[str] = []
    author_policy = {
        "repository": repository,
        "issue": github.require_int(entry, "number", "review-only entry"),
        "only_known_authors": selection.get("only_known_authors"),
        "issue_authors": selection.get("issue_authors"),
    }
    authorization_result: dict[str, Any] = {"warnings": warnings}

    def authorize() -> bool:
        return services.listed_issue(
            author_policy,
            authorization_result,
            "no review requested and the review-only result was left unchanged",
        )

    verdict, review_id, requested = review_only_request(
        copilot_review_selection.ReviewOnlyRequest(
            args, repository, number, bot_login, head, authorize, warnings
        ),
        services,
    )

    record = verdict.to_json(review_id=review_id, commit_id=head)
    record["requested"] = requested
    result = {
        "schema": 1,
        "key": args.key,
        "repository": repository,
        "issue": github.require_int(entry, "number", "review-only entry"),
        "task": "review",
        "verdict": "review-only",
        "dry_run": False,
        "run_attempt": args.run_attempt,
        "review_only_outcome": verdict.verdict,
        "pull_request_url": url,
        "review": record,
        "warnings": warnings,
        "checks": head_checks.record(None, head, verdict.reasons),
    }
    write_result(args.output, result)
    print(f"review-only: {verdict.verdict}; {'; '.join(verdict.reasons)}")
    for warning in warnings:
        print(annotation(warning))


def review_only_request(
    request: copilot_review_selection.ReviewOnlyRequest,
    services: ReviewOnlyServices,
) -> tuple[Verdict, int | None, bool]:
    """Revalidate the selected head and request only after a successful preflight."""
    args = request.args
    repository, number = request.repository, request.number
    bot_login, head = request.bot_login, request.head
    warnings, authorize = request.warnings, request.authorize
    try:
        current = services.pull_head(repository, number)
        if current != head:
            verdict = verdicts.pending(
                f"head moved from {head[:7]} to {current[:7]} after selection; "
                "no review was requested"
            )
            warnings.append(verdict.reasons[0])
            return verdict, None, False
        prior = services.preflight(
            repository,
            number,
            bot_login,
            head,
            PreflightServices(
                services.head_review,
                services.unresolved_threads,
                services.pull_head,
                services.default_wait_minutes,
            ),
        )
    except github.GitHubError as exc:
        warning = (
            "could not validate the review-only request preflight; "
            f"no review was requested: {github.safe_message(exc)}"
        )
        warnings.append(warning)
        verdict, review_id = services.await_review(
            repository,
            number,
            head,
            wait_minutes=min(int(args.wait_minutes), services.unrequested_wait_minutes),
            warnings=warnings,
            retry_on_error=False,
        )
        return verdict, review_id, False
    if prior is not None:
        verdict, review_id = prior
        warnings.append("review-only request skipped: " + "; ".join(verdict.reasons))
        return verdict, review_id, False
    return services.request(
        repository,
        number,
        bot_login,
        head,
        WaitOptions(int(args.wait_minutes), warnings),
        RequestServices(
            services.await_review,
            services.retry_review,
            services.unrequested_wait_minutes,
            authorize,
        ),
    )
