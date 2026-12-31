# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The issue's comment history as a revision round reads it (DESIGN.md section 20).

The bot's footers on the issue count the rounds and set the
watermark a maintainer's comment must follow to be new; the
maintainers' comments since that watermark are the round's new
instructions. Every read spans the whole history or fails closed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, cast

import issue_authors as authors
import issue_reads as reads
from revision_reads import MAX_ROUNDS
from thread_reads import MAX_THREAD_BODY

# The publisher's footer: the last line of its comment, nothing after
# it. A marker in the agent's summary text sits mid-body and is text.
FOOTER = re.compile(
    r"(?:^|\n)<!-- code-monkey (?P<run>\S+) (?P<verdict>\S+)"
    r"(?: review=(?P<review>\S+))?"
    r"(?: review-head=(?P<review_head>[0-9a-f]{40}))?"
    r"(?: mergeable=(?:true|false|unknown))?"
    r"(?: checks=(?P<checks>(?:passing|infrastructure|failing|running|none|unknown)"
    r"(?:/[0-9a-f]{12})?))?"
    r"(?: late=[a-z,-]+)?"
    r"(?: round=(?P<round>\d+))?(?: pr=(?P<pr>\d+))?(?: since=(?P<since>\S+))?"
    r"(?: pending=(?P<pending>\S+))?"
    r"(?: handback=(?P<handback>\d+))?(?: antagonistic=(?P<antagonistic>\d+))?"
    r"(?: stale=(?P<stale>1))?"
    # The run's parameters (run_parameters.py); taken loosely here, so
    # a malformed token costs the round nothing else, and checked when
    # a hand-back inherits it.
    r"(?: params=(?P<params>[^\n]*?))? -->\s*\Z"
)
ABSTAIN_PREFIX = "🐒 An AI agent looked at this issue and did not attempt it: "
REVIEW_ABSTENTION = re.compile(
    r"\b(?:Copilot(?:'s)? review|review)\s+"
    r"(?:(?:is|was)\s+)?(?:missing|pending|failed|an error|errored)\b"
    r"|\b(?:no|missing)\s+(?:Copilot\s+)?review\b",
    re.IGNORECASE,
)
# Pages of issue comments the round history may span before the
# read fails closed rather than trust a partial count.
MAX_HISTORY_PAGES = 30
# Footers whose round handled the maintainers' requests up to its
# read time: a published proposal, or a handoff that answered them.
HANDLED_VERDICTS = frozenset({"proposed", "handoff"})


@dataclass(frozen=True)
class RoundHistory:
    """What the bot's footers on the issue say about the rounds so far."""

    highest: int
    summaries: list[dict[str, Any]]
    # The watermark a maintainer's comment must follow to be new: the
    # time the latest round read its packet, or failing that the
    # footer's own time.
    since: str | None
    # The verdict of the latest footer; ``handoff`` pauses the scan.
    last_verdict: str | None
    # Rounds in the current antagonistic segment: since the round that
    # first carried the latest hand-back (``handback=`` or
    # ``antagonistic=``), that round counted as the first, or every
    # round when none did.
    # The cap reads this; ``highest`` stays the global round number.
    segment: int
    # Every antagonistic review a round was sent for or answered: one
    # of these opens no new segment, however its time reads against
    # the watermark.
    anchored: frozenset[int] = frozenset()
    # Rounds that lost a race with another run's push (``stale=1``):
    # they count toward no segment's cap, only the sixty-round
    # ceiling, so a guard bounds them on their own.
    stale: int = 0
    # The run URLs whose footer records a published, counted round: a
    # continuation runs only when the run that dispatched it is here.
    published: frozenset[str] = frozenset()
    # The review token of the footer ``last_verdict`` comes from, or
    # None: ``pending/not-requested`` says GitHub refused the request.
    last_review: str | None = None
    # The ``params=`` token of the latest footer not stale, and that
    # footer's run URL: what a hand-back round inherits, or None when
    # that footer carries none.
    last_params: str | None = None
    last_run: str | None = None
    # The ``pending=`` token of the footer ``last_verdict`` comes from:
    # the oldest maintainer word on a resolved thread that round
    # carried and did not answer, heard again whatever ``since`` says.
    pending: str | None = None
    # The latest footer, including an abstention that did not handle a
    # round; its review token can hand an unreviewed head to selection.
    last_attempt_verdict: str | None = None
    last_attempt_review: str | None = None
    last_attempt_created_at: str | None = None
    last_attempt_review_abstention: bool = False
    last_attempt_since: str | None = None
    last_attempt_review_head: str | None = None
    last_attempt_checks: str | None = None


class _HistoryBuilder:
    """Accumulate and summarize one pull request's bot-authored footers."""

    def __init__(
        self,
        bot_login: str,
        opened_at: str | None,
        pull_number: int | None,
        exclude: tuple[str, str | None] | None,
    ) -> None:
        self.bot_login = bot_login
        self.opened_at = opened_at
        self.pull_number = pull_number
        self.exclude = exclude
        self.highest = 0
        self.answered: dict[int, int] = {}
        self.summaries: list[dict[str, Any]] = []
        self.stale = 0
        self.published: set[str] = set()
        self.latest: tuple[str, str, re.Match[str]] | None = None
        self.latest_attempt: tuple[str, str, re.Match[str]] | None = None
        self.latest_attempt_review_abstention = False
        self.carried: tuple[str, str, str | None, str] | None = None

    def add(self, entries: list[dict[str, Any]]) -> None:
        """Accumulate the useful footers from one comment page."""
        for entry in entries:
            user = entry.get("user")
            login = (
                cast("dict[str, Any]", user).get("login")
                if isinstance(user, dict)
                else None
            )
            body = entry.get("body")
            if login != self.bot_login or not isinstance(body, str):
                continue
            found = FOOTER.search(body)
            if found is None:
                continue
            created = entry.get("created_at")
            if not in_scope(found, created, self.opened_at, self.pull_number):
                continue
            if self.exclude == (found.group("run"), found.group("since")):
                continue
            self._track_attempt(found, created, body)
            self._track_round(found, created, body)

    def _track_attempt(self, found: re.Match[str], created: Any, body: str) -> None:
        if found.group("stale") is None and isinstance(created, str):
            key = (found.group("since") or created, created)
            if self.carried is None or key > (self.carried[0], self.carried[1]):
                self.carried = (*key, found.group("params"), found.group("run"))
            if self.latest_attempt is None or key > (
                self.latest_attempt[0],
                self.latest_attempt[1],
            ):
                self.latest_attempt = (key[0], created, found)
                reason = body[len(ABSTAIN_PREFIX) :]
                reason = reason.partition(" A maintainer commented on the ")[0]
                self.latest_attempt_review_abstention = (
                    found.group("verdict") == "abstain"
                    and body.startswith(ABSTAIN_PREFIX)
                    and REVIEW_ABSTENTION.search(reason) is not None
                )
        verdict = found.group("verdict")
        if verdict in HANDLED_VERDICTS and isinstance(created, str):
            key = (found.group("since") or created, created)
            if self.latest is None or key > (self.latest[0], self.latest[1]):
                self.latest = (key[0], created, found)

    def _track_round(self, found: re.Match[str], created: Any, body: str) -> None:
        verdict = found.group("verdict")
        if found.group("stale") is not None:
            self.stale += 1
            return
        if verdict == "proposed":
            self.published.add(found.group("run"))
        if found.group("round") is None:
            return
        number = int(found.group("round"))
        self.highest = max(self.highest, number)
        for field in ("handback", "antagonistic"):
            review = found.group(field)
            if review is not None:
                first = self.answered.get(int(review), number)
                self.answered[int(review)] = min(first, number)
        self.summaries.append(
            {
                "round": number,
                "created_at": created if isinstance(created, str) else None,
                "body": reads.truncate_utf8(body, MAX_THREAD_BODY),
            }
        )

    def result(self) -> RoundHistory:
        """Return the accumulated footer state."""
        segment_start = max(self.answered.values(), default=0)
        params = self.carried[2] if self.carried else None
        last = self.latest[2] if self.latest else None
        attempt = self.latest_attempt[2] if self.latest_attempt else None
        return RoundHistory(
            self.highest,
            self.summaries[-MAX_ROUNDS:],
            self.latest[0] if self.latest else None,
            group_of(last, "verdict"),
            self.highest - segment_start + 1 if segment_start else self.highest,
            frozenset(self.answered),
            self.stale,
            frozenset(self.published),
            group_of(last, "review"),
            params,
            self.carried[3] if params is not None and self.carried else None,
            group_of(last, "pending"),
            group_of(attempt, "verdict"),
            group_of(attempt, "review"),
            self.latest_attempt[1] if self.latest_attempt else None,
            self.latest_attempt_review_abstention,
            self.latest_attempt[0] if self.latest_attempt else None,
            group_of(attempt, "review_head"),
            group_of(attempt, "checks"),
        )


def round_history(
    repository: str,
    issue: int,
    bot_login: str,
    opened_at: str | None = None,
    pull_number: int | None = None,
    exclude: tuple[str, str | None] | None = None,
) -> RoundHistory:
    """Read the full scoped footer history, failing closed on overflow.

    Counts, watermarks and hand-back segments come from bot-authored
    footers. Stale attempts do not count as rounds; an abstention can
    update the latest attempt without handling a round.
    """
    history = _HistoryBuilder(bot_login, opened_at, pull_number, exclude)
    for page in range(1, MAX_HISTORY_PAGES + 1):
        entries = reads.api_page(
            f"repos/{repository}/issues/{issue}/comments"
            f"?per_page={reads.COMMENTS_PER_PAGE}&page={page}"
        )
        history.add(entries)
        if len(entries) < reads.COMMENTS_PER_PAGE:
            return history.result()
    raise reads.SelectionError(
        f"{repository}#{issue} holds more comments than the round history reads"
    )


def group_of(found: re.Match[str] | None, name: str) -> str | None:
    """One named group of a footer match, or None when there is no footer."""
    return found.group(name) if found is not None else None


def in_scope(
    found: re.Match[str], created: Any, opened_at: str | None, pull_number: int | None
) -> bool:
    """Whether a footer belongs to the pull request ``round_history`` reads."""
    named = found.group("pr")
    if named is not None and pull_number is not None:
        return int(named) == pull_number
    return not opened_at or (isinstance(created, str) and created >= opened_at)


def rounds_so_far(
    repository: str, issue: int, bot_login: str
) -> tuple[int, list[dict[str, Any]], str | None]:
    """The round history as a tuple, for callers that need the three values."""
    history = round_history(repository, issue, bot_login)
    return history.highest, history.summaries, history.since


def member_comments_since(
    repository: str,
    number: int,
    since: str | None,
    listed: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Every maintainer comment after ``since``, across every page.

    ``listed``, when given, keeps only the listed authors' comments.
    """
    found: list[dict[str, Any]] = []
    for page in range(1, MAX_HISTORY_PAGES + 1):
        query = f"?per_page={reads.COMMENTS_PER_PAGE}&page={page}"
        if since:
            query += f"&since={since}"
        entries = reads.api_page(f"repos/{repository}/issues/{number}/comments{query}")
        for entry in entries:
            comment = authors.member_comment(entry, listed)
            if comment is None:
                continue
            created = comment.get("created_at")
            if since is None or (isinstance(created, str) and created > since):
                found.append(comment)
        if len(entries) < reads.COMMENTS_PER_PAGE:
            return found
    raise reads.SelectionError(
        f"{repository}#{number} holds more comments than the round history reads"
    )


def newer_member_comment(
    repository: str,
    number: int,
    since: str | None,
    listed: frozenset[str] | None = None,
) -> bool:
    """Whether a maintainer commented on the issue or pull request after ``since``.

    ``since`` is the bot's latest footer, round zero included; None
    means any maintainer comment counts. ``listed``, when given, counts
    only the listed authors' comments, as the packet keeps them.
    """
    return bool(member_comments_since(repository, number, since, listed))


def comments_since(
    repository: str,
    number: int,
    since: str | None,
    listed: frozenset[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """The maintainers' comments since the last round, for the packet, bounded.

    The comment that caused the round must reach the agent whatever
    the issue's older comments number; the newest are kept.
    """
    found = member_comments_since(repository, number, since, listed)
    kept: list[dict[str, Any]] = []
    total = 0
    for comment in reversed(found):
        if len(kept) >= reads.MAX_COMMENTS:
            break
        size = len(str(comment["body"]).encode("utf-8"))
        if total + size > reads.MAX_COMMENT_BYTES:
            # One oversized comment hides nothing smaller behind it.
            continue
        total += size
        kept.append(comment)
    kept.reverse()
    return kept, len(found) - len(kept)


def conversation(
    repository: str,
    issue: int,
    pull_number: int,
    since: str | None,
    listed: frozenset[str] | None = None,
) -> dict[str, Any]:
    """The maintainers' comments, on the issue and the pull request, old and new.

    ``listed`` narrows the issue's comments to the listed authors; the
    pull request's comments keep the association rule alone.
    """
    comments, dropped, truncated = reads.filtered_comments(repository, issue, listed)
    pr_comments, pr_dropped, _ = reads.filtered_comments(repository, pull_number)
    new_comments, new_dropped = comments_since(repository, issue, since, listed)
    new_pr_comments, new_pr_dropped = comments_since(repository, pull_number, since)
    return {
        "comments": comments,
        "comments_dropped": dropped,
        "comments_truncated": truncated,
        "pr_comments": pr_comments,
        "pr_comments_dropped": pr_dropped,
        "new_comments": new_comments,
        "new_comments_dropped": new_dropped,
        "new_pr_comments": new_pr_comments,
        "new_pr_comments_dropped": new_pr_dropped,
    }
