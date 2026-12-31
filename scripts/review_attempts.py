# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Bounded Copilot review-request markers on a bot pull request."""

from __future__ import annotations

import os
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

import bot_github as github
import issue_reads as reads

MAX_ATTEMPTS = 3
MAX_REVIEW_ONLY_ATTEMPTS = 2
MAX_COMMENT_PAGES = 30
MARKER = re.compile(
    r"<!-- code-monkey review-requested head=([0-9a-f]{40}) "
    r"attempt=([1-3]) source=(publish|retry|review|review-retry) "
    r"status=(pending|refused) -->"
)


@dataclass(frozen=True)
class Attempt:
    """One review request attempt, as the bot recorded it."""

    comment_id: int
    head: str
    number: int
    source: str
    status: str
    created_at: str


@dataclass(frozen=True)
class History:
    """The attempts for one head, with the newest attempt last."""

    attempts: tuple[Attempt, ...]

    @property
    def review_only(self) -> int:
        """Review-only requests recorded for this head."""
        return sum(
            attempt.source in ("review", "review-retry") for attempt in self.attempts
        )

    @property
    def latest(self) -> Attempt | None:
        """The newest attempt by creation time."""
        return max(
            self.attempts,
            key=lambda attempt: (attempt.created_at, attempt.comment_id),
            default=None,
        )


class AttemptLimit(github.GitHubError):
    """The head has reached its bounded review-request limit."""


def history(repository: str, number: int, bot_login: str, head: str) -> History:
    """Read the bot's own request markers for this head, or fail closed."""
    found: list[Attempt] = []
    for page in range(1, MAX_COMMENT_PAGES + 1):
        entries = reads.api_page(
            f"repos/{repository}/issues/{number}/comments"
            f"?per_page={reads.COMMENTS_PER_PAGE}&page={page}"
        )
        for entry in entries:
            user = entry.get("user")
            login: object = (
                cast(dict[str, Any], user).get("login")
                if isinstance(user, dict)
                else None
            )
            body = entry.get("body")
            created = entry.get("created_at")
            comment_id = entry.get("id")
            marker = MARKER.fullmatch(body) if isinstance(body, str) else None
            if (
                login != bot_login
                or marker is None
                or marker.group(1) != head
                or type(comment_id) is not int
                or not isinstance(created, str)
            ):
                continue
            found.append(
                Attempt(
                    comment_id,
                    head,
                    int(marker.group(2)),
                    marker.group(3),
                    marker.group(4),
                    created,
                )
            )
        if len(entries) < reads.COMMENTS_PER_PAGE:
            return History(tuple(found))
    raise reads.SelectionError(
        f"{repository}#{number} holds more comments than review attempts read"
    )


@contextmanager
def marker_token(token: str | None) -> Generator[None, None, None]:
    """Use the pull-request token for bot-authored markers, not the review token."""
    if not token:
        raise github.GitHubError("no pull request token for the review marker")
    previous = os.environ.get("GH_TOKEN")
    os.environ["GH_TOKEN"] = token
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("GH_TOKEN", None)
        else:
            os.environ["GH_TOKEN"] = previous


def begin(
    repository: str,
    number: int,
    bot_login: str,
    head: str,
    source: str,
    *,
    token: str | None,
) -> Attempt:
    """Record an attempt before the request, refusing to exceed either bound."""
    if source not in ("publish", "retry", "review", "review-retry"):
        raise ValueError(f"unknown review request source: {source}")
    prior = history(repository, number, bot_login, head)
    if len(prior.attempts) >= MAX_ATTEMPTS or (
        source in ("review", "review-retry")
        and prior.review_only >= MAX_REVIEW_ONLY_ATTEMPTS
    ):
        raise AttemptLimit("Copilot review request limit reached for this head")
    attempt = len(prior.attempts) + 1
    body = (
        f"<!-- code-monkey review-requested head={head} attempt={attempt} "
        f"source={source} status=pending -->"
    )
    with marker_token(token):
        reply = github.api_write(
            "POST",
            f"repos/{repository}/issues/{number}/comments",
            {"body": body},
        )
    comment_id = github.require_int(reply, "id", "review attempt comment")
    return Attempt(comment_id, head, attempt, source, "pending", "")


def finish(
    repository: str,
    attempt: Attempt,
    status: str,
    *,
    token: str | None,
) -> None:
    """Record a refused request; accepted requests stay pending until reviewed."""
    if status not in ("pending", "refused"):
        raise ValueError(f"unknown review request status: {status}")
    body = (
        f"<!-- code-monkey review-requested head={attempt.head} "
        f"attempt={attempt.number} source={attempt.source} status={status} -->"
    )
    with marker_token(token):
        github.api_write(
            "PATCH",
            f"repos/{repository}/issues/comments/{attempt.comment_id}",
            {"body": body},
        )


def pending_young(history_: History, now: datetime, minutes: int) -> bool:
    """Whether an unanswered request is younger than the wait budget."""
    latest = history_.latest
    if latest is None or latest.status != "pending":
        return False
    try:
        created = datetime.fromisoformat(latest.created_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if created.tzinfo is None or now.tzinfo is None:
        return False
    return (now - created).total_seconds() < minutes * 60


def answered_after(attempt_created_at: str, submitted_at: object) -> bool:
    """Whether a readable review was submitted after this request marker."""
    if not isinstance(submitted_at, str):
        return False
    try:
        submitted = datetime.fromisoformat(submitted_at.replace("Z", "+00:00"))
        created = datetime.fromisoformat(attempt_created_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if submitted.tzinfo is None or created.tzinfo is None:
        return False
    return submitted > created
