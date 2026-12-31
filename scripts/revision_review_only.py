# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Select a bounded Copilot review request without starting an author round."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import copilot_review
import review_attempts
import review_outcome
import review_request_evidence
import revision_outstanding
import round_reads
import unreviewed_heads
from check_reads import CheckPacket
from selection_skip import Skip


@dataclass(frozen=True)
class RequestOptions:
    """The bot identity and policy for independent review requests."""

    bot_login: str
    enabled: bool
    listed: frozenset[str] | None


def review_only_entry(
    repository: str,
    pull: dict[str, Any],
    findings: revision_outstanding.Findings,
    history: round_reads.RoundHistory,
    options: RequestOptions,
) -> dict[str, Any] | None:
    """Return bounded request ordinals when no author round can proceed."""
    if not options.enabled:
        return None
    verdict, checks = findings.verdict, findings.checks
    if verdict is not None and verdict.get("verdict") not in ("pending", "failed"):
        return None
    if checks.unsettled or checks.inherited or checks.infrastructure:
        return None
    outstanding = revision_outstanding.outstanding(
        pull,
        findings,
        repository=repository,
        since=history.since,
        listed=options.listed,
    )
    abstained_for_review = (
        history.last_attempt_verdict == "abstain"
        and history.last_attempt_review in ("pending", "failed")
        and history.last_attempt_review_abstention
        and history.last_attempt_review_head == pull.get("head_sha")
    )
    if outstanding and (
        not abstained_for_review
        or work_arrived_since_attempt(
            repository, pull, findings, history, options.listed
        )
    ):
        return None
    attempts = review_attempts.history(
        repository, int(pull["number"]), options.bot_login, str(pull["head_sha"])
    )
    latest = attempts.latest
    if latest is not None and latest.status == "refused":
        raise Skip(unreviewed_heads.REFUSED)
    if latest is not None and latest.status == "pending":
        if review_attempts.pending_young(
            attempts, datetime.now(UTC), copilot_review.DEFAULT_WAIT_MINUTES
        ) and not review_after_attempt(verdict, latest.created_at):
            raise Skip(unreviewed_heads.NO_REVIEW)
    if review_request_evidence.recently_pending(
        repository,
        int(pull["number"]),
        str(pull["head_sha"]),
        copilot_review.DEFAULT_WAIT_MINUTES,
    ):
        raise Skip(unreviewed_heads.NO_REVIEW)
    if (
        len(attempts.attempts) >= review_attempts.MAX_ATTEMPTS
        or attempts.review_only >= review_attempts.MAX_REVIEW_ONLY_ATTEMPTS
    ):
        raise Skip(unreviewed_heads.NO_REVIEW)
    return {
        "review_attempt": len(attempts.attempts) + 1,
        "review_only_attempt": attempts.review_only + 1,
    }


def review_after_attempt(
    verdict: dict[str, Any] | None, attempt_created_at: str
) -> bool:
    """Whether the current review answers the newest pending request."""
    submitted = verdict.get("submitted_at") if verdict is not None else None
    return review_attempts.answered_after(attempt_created_at, submitted)


def work_arrived_since_attempt(
    repository: str,
    pull: dict[str, Any],
    findings: revision_outstanding.Findings,
    history: round_reads.RoundHistory,
    listed: frozenset[str] | None,
) -> bool:
    """Whether instructions or a new check failure arrived after abstention."""
    if findings.checks.outstanding:
        token = current_check_token(str(pull["head_sha"]), findings.checks)
        if history.last_attempt_checks is None or token != history.last_attempt_checks:
            return True
    since = history.last_attempt_since or history.last_attempt_created_at
    if not isinstance(since, str):
        return True
    handback = findings.handback
    submitted = handback.get("submitted_at") if handback is not None else None
    if isinstance(submitted, str):
        try:
            handback_at = datetime.fromisoformat(submitted.replace("Z", "+00:00"))
            attempt_at = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            return True
        if handback_at.tzinfo is None or attempt_at.tzinfo is None:
            return True
        if handback_at > attempt_at:
            return True
    if round_reads.newer_member_comment(repository, int(pull["issue"]), since, listed):
        return True
    if round_reads.newer_member_comment(repository, int(pull["number"]), since):
        return True
    if findings.threads.maintainer_undated:
        return True
    latest_thread_word = findings.threads.maintainer_latest
    if isinstance(latest_thread_word, str):
        try:
            latest_at = datetime.fromisoformat(
                latest_thread_word.replace("Z", "+00:00")
            )
            attempt_at = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            return True
        if latest_at.tzinfo is None or attempt_at.tzinfo is None:
            return True
        if latest_at > attempt_at:
            return True
    for thread in findings.threads.threads:
        latest = thread.get("maintainer_latest")
        if thread.get("maintainer_undated") is True:
            return True
        if isinstance(latest, str):
            try:
                latest_at = datetime.fromisoformat(latest.replace("Z", "+00:00"))
                attempt_at = datetime.fromisoformat(since.replace("Z", "+00:00"))
            except ValueError:
                return True
            if latest_at.tzinfo is None or attempt_at.tzinfo is None:
                return True
            if latest_at > attempt_at:
                return True
    return False


def current_check_token(head: str, checks: CheckPacket) -> str | None:
    """The check token selection would write for a packet with defect failures."""
    if not checks.outstanding:
        return None
    state = "running" if checks.unsettled else "failing"
    return review_outcome.checks_token(
        {
            "commits": [head],
            "checks": {
                "state": state,
                "commit_id": head,
                "failing": checks.checks,
                "dropped": checks.dropped,
                "unsettled": checks.unsettled,
                "infrastructure": checks.infrastructure,
                "defects": checks.outstanding,
                "read_at": "",
                "reason": None,
                "stale": checks.stale,
            },
        }
    )
