# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Bounded review polling and head confirmation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol

import bot_github as github
import head_checks
import review_request
import review_verdict as verdicts
import stale_statuses as stale
import transient_reads as transient
from copilot_review_wait_reads import (
    READ_BUDGET_SECONDS,
    WaitExpired,
)
from copilot_review_wait_reads import THREADS_QUERY as THREADS_QUERY
from copilot_review_wait_reads import unresolved_threads as unresolved_threads
from review_verdict import Verdict

POLL_SECONDS = 30
RESERVE_SECONDS = 3 * READ_BUDGET_SECONDS
UNREQUESTED_POLL_MINUTES = 5
UNREQUESTED_WAIT_MINUTES = UNREQUESTED_POLL_MINUTES + (RESERVE_SECONDS + 59) // 60


class AwaitReview(Protocol):
    def __call__(
        self,
        repository: str,
        number: int,
        head_sha: str,
        config: WaitConfig,
    ) -> tuple[Verdict, int | None]: ...


class HeadReview(Protocol):
    def __call__(
        self, repository: str, number: int, head_sha: str
    ) -> dict[str, Any] | None: ...


class ThreadRead(Protocol):
    def __call__(
        self,
        repository: str,
        number: int,
        *,
        budget: Callable[[], float] | None = None,
    ) -> int: ...


class PullHead(Protocol):
    def __call__(self, repository: str, number: int) -> str: ...


@dataclass(frozen=True)
class WaitReads:
    """GitHub reads used by the bounded wait."""

    head_review: HeadReview
    unresolved_threads: ThreadRead
    pull_head: PullHead
    await_review: AwaitReview


@dataclass(frozen=True)
class WaitConfig:
    """Timing and retry policy shared by the review and check waits."""

    wait_minutes: int
    clock: Callable[[], float]
    sleep: Callable[[float], None]
    started: float | None = None
    retries: transient.Retries | None = None
    warnings: list[str] | None = None
    retry_request: Callable[[], review_request.RequestOutcome] | None = None
    retry_on_error: bool = True
    initial_review_id: int | None = None
    deadline_updated: Callable[[float], None] | None = None
    initial_review_known: bool = True


@dataclass
class ReviewPoll:
    """The head and reads bound to one review wait."""

    repository: str
    number: int
    head_sha: str
    deadline: float
    reads: WaitReads
    config: WaitConfig
    retried_review_id: int | None
    step: str = "read the review"


@dataclass
class RetryState:
    """Whether this wait has spent its single failed-review retry."""

    used: bool = False
    review_id: int | None = None
    verdict: Verdict | None = None


@dataclass(frozen=True)
class Candidate:
    """A review read plus the findings needed to classify it."""

    review: dict[str, Any] | None
    review_id: int | None
    threads: int
    moved: str | None = None


@dataclass(frozen=True)
class CandidateResult:
    """The result of considering one poll candidate."""

    verdict: Verdict | None
    review_id: int | None
    deadline: float
    initial_review_id: int | None
    initial_review_known: bool
    slept: bool = False


def read_candidate(poll: ReviewPoll) -> Candidate:
    """Read a head review, its threads and the current head."""
    review = poll.reads.head_review(poll.repository, poll.number, poll.head_sha)
    review_id = (
        review.get("id")
        if review is not None and type(review.get("id")) is int
        else None
    )
    if review is None:
        return Candidate(None, review_id, 0)

    def remaining() -> float:
        return poll.deadline - poll.config.clock()

    threads = poll.reads.unresolved_threads(
        poll.repository, poll.number, budget=remaining
    )
    if remaining() < READ_BUDGET_SECONDS:
        raise WaitExpired("could not confirm the head within the wait")
    poll.step = "confirm the head"
    current = poll.reads.pull_head(poll.repository, poll.number)
    if current != poll.head_sha:
        return Candidate(
            None,
            None,
            0,
            f"head moved from {poll.head_sha[:7]} to {current[:7]} during the wait",
        )
    return Candidate(review, review_id, threads)


def process_candidate(
    candidate: Candidate,
    poll: ReviewPoll,
    state: RetryState,
    remaining: float,
    initial_review_id: int | None,
    initial_review_known: bool,
) -> CandidateResult:
    """Classify a successful poll and coordinate an eligible retry."""
    config = poll.config
    if candidate.moved is not None:
        return CandidateResult(
            verdicts.pending(candidate.moved),
            None,
            poll.deadline,
            initial_review_id,
            initial_review_known,
        )
    if not initial_review_known:
        initial_review_id = candidate.review_id
        initial_review_known = True
    review = candidate.review
    if (
        review is not None
        and candidate.review_id is not None
        and candidate.review_id == poll.retried_review_id
    ):
        review = None
    if review is None:
        return CandidateResult(
            None, None, poll.deadline, initial_review_id, initial_review_known
        )

    found = verdicts.classify(review.get("body"), candidate.threads)
    if found.verdict != "failed":
        return CandidateResult(
            found,
            candidate.review_id,
            poll.deadline,
            initial_review_id,
            initial_review_known,
        )
    if (
        config.retry_on_error
        and candidate.review_id is not None
        and candidate.review_id == initial_review_id
    ):
        state.verdict = found
        state.review_id = candidate.review_id
        return CandidateResult(
            None, None, poll.deadline, initial_review_id, initial_review_known
        )
    retry_poll = ReviewPoll(
        poll.repository,
        poll.number,
        poll.head_sha,
        poll.deadline,
        poll.reads,
        config,
        state.review_id,
    )
    final = retry_failed_review(retry_poll, state, found, candidate.review_id)
    if config.deadline_updated is not None:
        config.deadline_updated(retry_poll.deadline)
    if not final:
        return CandidateResult(
            None,
            None,
            retry_poll.deadline,
            initial_review_id,
            initial_review_known,
            True,
        )
    return CandidateResult(
        found,
        candidate.review_id,
        retry_poll.deadline,
        initial_review_id,
        initial_review_known,
    )


def retry_failed_review(
    poll: ReviewPoll,
    state: RetryState,
    found: Verdict,
    review_id: int | None,
) -> bool:
    """Retry once when time permits; return whether this verdict is final."""
    config = poll.config
    if (
        not config.retry_on_error
        or state.used
        or poll.deadline - config.clock() <= RESERVE_SECONDS + READ_BUDGET_SECONDS
    ):
        return True
    state.used = True
    state.verdict = found
    state.review_id = review_id
    callback = config.retry_request or (
        lambda: review_request.request_review(
            poll.repository, poll.number, poll.head_sha
        )
    )
    outcome = callback()
    if outcome.warning is not None and config.warnings is not None:
        config.warnings.append(outcome.warning)
    if outcome.warning is not None:
        poll.deadline = min(
            poll.deadline,
            config.clock() + UNREQUESTED_WAIT_MINUTES * 60,
        )
    remaining = poll.deadline - config.clock()
    if remaining <= RESERVE_SECONDS:
        return True
    config.sleep(min(POLL_SECONDS, remaining - RESERVE_SECONDS))
    return False


def await_review(
    repository: str,
    number: int,
    head_sha: str,
    reads: WaitReads,
    *,
    config: WaitConfig,
) -> tuple[Verdict, int | None]:
    """Poll for Copilot's review of the head, bounded; classify it when it lands."""
    start = config.clock() if config.started is None else config.started
    deadline = start + config.wait_minutes * 60
    failure: str | None = None
    retries = config.retries or transient.Retries("the review wait")
    state = RetryState()
    initial_review_id = config.initial_review_id
    initial_review_known = config.initial_review_known
    while True:
        remaining = deadline - config.clock()
        if remaining <= RESERVE_SECONDS:
            if state.verdict is not None:
                return state.verdict, state.review_id
            polled = (config.clock() - start) / 60
            if failure is not None:
                return verdicts.pending(failure), None
            return (
                verdicts.pending(
                    f"no Copilot review of {head_sha[:7]} after polling for "
                    f"{polled:.1f} minutes of a {config.wait_minutes}-minute wait"
                ),
                None,
            )
        poll = ReviewPoll(
            repository,
            number,
            head_sha,
            deadline,
            reads,
            config,
            state.review_id,
        )
        try:
            candidate = read_candidate(poll)
        except WaitExpired as exc:
            if state.verdict is not None:
                return state.verdict, state.review_id
            return verdicts.pending(failure or str(exc)), None
        except github.GitHubError as exc:
            failure = f"could not {poll.step}: {transient.error_text(exc)}"
            if retries.again(
                exc, deadline - config.clock() - RESERVE_SECONDS, config.sleep
            ):
                continue
            if state.verdict is not None:
                return state.verdict, state.review_id
            return verdicts.pending(failure), None
        failure = None
        processed = process_candidate(
            candidate,
            poll,
            state,
            remaining,
            initial_review_id,
            initial_review_known,
        )
        initial_review_id = processed.initial_review_id
        initial_review_known = processed.initial_review_known
        deadline = processed.deadline
        if processed.verdict is not None:
            return processed.verdict, processed.review_id
        if processed.slept:
            continue
        config.sleep(min(POLL_SECONDS, remaining - RESERVE_SECONDS))


def await_head(
    repository: str,
    number: int,
    head_sha: str,
    reads: WaitReads,
    *,
    config: WaitConfig,
    rule: stale.Rule,
) -> tuple[Verdict, int | None, head_checks.HeadChecks | None]:
    """Confirm the head, await its review, then wait for its checks."""
    window = head_checks.Window.of(
        config.wait_minutes, READ_BUDGET_SECONDS, config.clock, config.sleep
    )
    started = window.deadline - config.wait_minutes * 60

    def update_deadline(deadline: float) -> None:
        window.deadline = min(window.deadline, deadline)

    config = replace(
        config,
        deadline_updated=update_deadline,
    )
    retries = transient.Retries("the review wait")
    checked = transient.Retries("the checks wait")
    found: head_checks.HeadChecks | None = None
    review_id: int | None = None
    moved = transient.head_before_wait(
        lambda: reads.pull_head(repository, number),
        head_sha,
        retries,
        spare=lambda: window.deadline - config.clock() - RESERVE_SECONDS,
        sleep=config.sleep,
    )
    if moved is not None:
        verdict = verdicts.pending(moved)
    else:
        verdict, review_id = reads.await_review(
            repository,
            number,
            head_sha,
            config=replace(config, started=started, retries=retries),
        )
        found = head_checks.await_checks(
            repository,
            head_sha,
            lambda: reads.pull_head(repository, number),
            window,
            rule,
            checked,
        )
    if config.warnings is not None:
        config.warnings.extend(w for w in (retries.warning(), checked.warning()) if w)
    return verdict, review_id, found
