# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Bounded retry handling for a Copilot review request."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import bot_github as github
import review_attempts
import review_request


@dataclass(frozen=True)
class RetryRequest:
    """The review request details and warnings shared with one retry."""

    repository: str
    number: int
    bot_login: str
    head: str
    token: str | None
    warnings: list[str]
    source: str = "retry"


def retry_review_request(
    request: RetryRequest,
    *,
    authorize: Callable[[], bool],
) -> review_request.RequestOutcome:
    """Retry a review request once, recording the attempt and any refusal."""
    if not authorize():
        return review_request.RequestOutcome(
            "review retry withheld by live issue authorization"
        )
    try:
        attempt = review_attempts.begin(
            request.repository,
            request.number,
            request.bot_login,
            request.head,
            request.source,
            token=request.token,
        )
    except review_attempts.AttemptLimit as exc:
        return review_request.RequestOutcome(str(exc))
    except github.GitHubError as exc:
        return review_request.RequestOutcome(
            f"could not record the review retry: {github.safe_message(exc)}"
        )
    if not authorize():
        return review_request.RequestOutcome(
            "review retry withheld by live issue authorization"
        )
    outcome = review_request.request_review(
        request.repository, request.number, request.head
    )
    if outcome.warning is not None:
        if authorize():
            try:
                review_attempts.finish(
                    request.repository, attempt, "refused", token=request.token
                )
            except github.GitHubError as exc:
                request.warnings.append(
                    "could not mark the review retry refused: "
                    f"{github.safe_message(exc)}"
                )
        notice = (
            review_request.add_refusal_notice(
                request.repository,
                request.number,
                outcome.warning,
                token=request.token,
            )
            if authorize()
            else None
        )
    else:
        notice = (
            review_request.remove_refusal_notice(
                request.repository, request.number, token=request.token
            )
            if authorize()
            else None
        )
    if notice is not None:
        request.warnings.append(notice)
    return outcome
