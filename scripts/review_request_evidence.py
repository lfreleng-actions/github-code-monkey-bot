# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Read evidence that a Copilot review request is pending or fulfilled."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple, cast

import bot_github as github

REVIEWER_NAME = "copilot-pull-request-reviewer"
REVIEWER_LOGIN = f"{REVIEWER_NAME}[bot]"
REST_REVIEWER_LOGIN = "copilot"
REQUEST_EVENTS = frozenset({"review_requested", "review_request_removed"})
UNREADABLE_REVIEW = "a Copilot review carried no readable submission time"

Reviewer = tuple[str, str | None]


class RequestEvent(NamedTuple):
    """A Copilot ``review_requested`` or ``review_request_removed`` event."""

    event_id: int
    kind: str
    created_at: str


def is_copilot(reviewer: Reviewer) -> bool:
    """Whether a requested reviewer is the Copilot reviewer bot.

    REST events name it the Bot ``Copilot``; the reviewer's own login,
    with or without the ``[bot]`` suffix, counts too.
    """
    typename, login = reviewer
    if not isinstance(login, str):
        return False
    name = login.lower().removesuffix("[bot]")
    return name == REVIEWER_NAME or (typename == "Bot" and name == REST_REVIEWER_LOGIN)


def read_events(repository: str, number: int) -> tuple[int, list[RequestEvent]]:
    """The newest event id on the issue, and its Copilot review request events.

    Every page of ``issues/{number}/events`` is read. The newest id of
    any event bounds what a later read may count as this request's
    own: event ids increase, so the comparison needs no clock.
    """
    newest = 0
    found: list[RequestEvent] = []
    for event in github.api_list(f"repos/{repository}/issues/{number}/events"):
        event_id = event.get("id")
        if not isinstance(event_id, int) or isinstance(event_id, bool):
            continue
        newest = max(newest, event_id)
        kind = event.get("event")
        reviewer = event.get("requested_reviewer")
        if kind not in REQUEST_EVENTS or not isinstance(reviewer, dict):
            continue
        fields = cast("dict[str, Any]", reviewer)
        typename = fields.get("type")
        login = fields.get("login")
        if not is_copilot(
            (
                typename if isinstance(typename, str) else "?",
                login if isinstance(login, str) else None,
            )
        ):
            continue
        created = event.get("created_at")
        found.append(
            RequestEvent(
                event_id, str(kind), created if isinstance(created, str) else ""
            )
        )
    return newest, found


def timestamp(value: Any) -> datetime | None:
    """A GitHub ISO 8601 timestamp, or None when it is not one."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def newest_review_time(
    repository: str, number: int, *, head_sha: str | None = None
) -> datetime | None:
    """When Copilot last submitted a review matching the optional head SHA.

    A Copilot review whose time cannot be read raises, so it never
    reads as "no review yet".
    """
    newest: datetime | None = None
    for review in github.api_list(f"repos/{repository}/pulls/{number}/reviews"):
        user = review.get("user")
        login = (
            cast("dict[str, Any]", user).get("login")
            if isinstance(user, dict)
            else None
        )
        if login != REVIEWER_LOGIN or review.get("state") == "PENDING":
            continue
        if head_sha is not None and review.get("commit_id") != head_sha:
            continue
        submitted = timestamp(review.get("submitted_at"))
        if submitted is None:
            raise github.GitHubError(UNREADABLE_REVIEW)
        if newest is None or submitted > newest:
            newest = submitted
    return newest


def already_pending(repository: str, number: int, events: list[RequestEvent]) -> bool:
    """Whether a Copilot request was pending before this step asked again.

    It is when the newest Copilot request event is a request, not a
    removal, and is newer than Copilot's newest review: no review has
    answered it yet.
    """
    if not events:
        return False
    newest = max(events, key=lambda event: event.event_id)
    requested = timestamp(newest.created_at)
    if newest.kind != "review_requested" or requested is None:
        return False
    reviewed = newest_review_time(repository, number)
    return reviewed is None or requested > reviewed


def recently_pending(
    repository: str,
    number: int,
    head_sha: str,
    minutes: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Whether a recent request has not been answered for the selected head."""
    _, events = read_events(repository, number)
    if not events:
        return False
    newest = max(events, key=lambda event: event.event_id)
    if newest.kind != "review_requested":
        return False
    requested = timestamp(newest.created_at)
    current = now or datetime.now(UTC)
    if (
        requested is None
        or current.tzinfo is None
        or current - requested >= timedelta(minutes=minutes)
    ):
        return False
    reviewed = newest_review_time(repository, number, head_sha=head_sha)
    return reviewed is None or requested > reviewed
