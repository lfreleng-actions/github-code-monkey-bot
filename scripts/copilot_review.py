# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Request a Copilot review of a bot pull request, then wait for its verdict.

GitHub starts no review by itself for a pull request a GitHub App
opens (DESIGN.md section 8), so the trusted publish job asks for one
with the pull request token, best effort, confirms from the request's
own reply that GitHub added the reviewer, then polls with the job's
own token for a review by Copilot whose ``commit_id`` is the head it
published, reads the unresolved review threads, and classifies the
pair (``review_verdict``). A review that never arrives within the
wait is pending, never clean; after a refused request the wait is a
short grace for a maintainer's own request, not the full wait. The
rest of the same wait reads the head's checks (``head_checks``).

Every wait is bounded before it starts: the shared ``gh`` wrapper
retries a read three times with a timeout each, so a poll begun too
close to the deadline could run past the job's own limit; polling
stops while enough budget remains for the two reads a hit needs.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import bot_github as github
import head_checks
import issue_recheck as recheck
import proposal_model as model
import review_request
import review_verdict as verdicts
import stale_statuses as stale
import transient_reads as transient
from review_request import REVIEWER_LOGIN as REVIEWER_LOGIN
from review_request import head_review
from review_verdict import Verdict

DEFAULT_WAIT_MINUTES = 30
# The names the request step logs for the token it holds, never the
# token: a Copilot user's PAT when the caller passes one, else the
# App's pull request token (DESIGN.md section 10.4).
CREDENTIALS = ("review token", "App token")
POLL_SECONDS = 30
# The worst one read can cost through bot_github.run_gh: every attempt
# timing out, plus the backoff between attempts.
READ_BUDGET_SECONDS = github.READ_ATTEMPTS * github.TIMEOUT_SECONDS + sum(
    github.RETRY_DELAY_SECONDS * attempt for attempt in range(1, github.READ_ATTEMPTS)
)
# A hit costs the review listing, the thread count and the head check.
RESERVE_SECONDS = 3 * READ_BUDGET_SECONDS
# A refused request leaves nothing to wait for but a maintainer's own
# request, so the wait polls this long for one, on top of the reserve,
# instead of the full wait.
UNREQUESTED_POLL_MINUTES = 5
UNREQUESTED_WAIT_MINUTES = UNREQUESTED_POLL_MINUTES + math.ceil(RESERVE_SECONDS / 60)
PULL_URL = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)/?$")
THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { isResolved }
      }
    }
  }
}
"""


def pull_reference(url: str) -> tuple[str, int]:
    """The ``owner/repo`` and number a pull request URL names."""
    found = PULL_URL.fullmatch(url.strip())
    if found is None:
        raise github.GitHubError(f"not a pull request URL: {url!r}")
    return found.group(1), int(found.group(2))


def pull_head(repository: str, number: int) -> str:
    """The pull request's current head commit."""
    data = github.api_object(f"repos/{repository}/pulls/{number}")
    head = data.get("head")
    if not isinstance(head, dict):
        raise github.GitHubError("pull request reply carried no head")
    return github.require_sha(cast("dict[str, Any]", head), "sha", "pull request head")


class WaitExpired(Exception):
    """The next read would not fit the wait; the review stays pending."""


def unresolved_threads(
    repository: str,
    number: int,
    *,
    budget: Callable[[], float] | None = None,
) -> int:
    """Count the pull request's unresolved review threads, every page.

    Each page is a read with the shared wrapper's own retries, so with
    a ``budget`` (seconds left in the wait) a page that may not fit
    stops the count with ``WaitExpired`` rather than overrun it.
    """
    owner, _, name = repository.partition("/")
    after: str | None = None
    count = 0
    while True:
        if budget is not None and budget() < READ_BUDGET_SECONDS:
            raise WaitExpired("could not read every review thread within the wait")
        data = github.graphql(
            THREADS_QUERY,
            {"owner": owner, "name": name, "number": number, "after": after},
            read=True,
        )
        reply = data.get("repository")
        pull = (
            cast("dict[str, Any]", reply).get("pullRequest")
            if isinstance(reply, dict)
            else None
        )
        threads = (
            cast("dict[str, Any]", pull).get("reviewThreads")
            if isinstance(pull, dict)
            else None
        )
        if not isinstance(threads, dict):
            raise github.GitHubError("review thread query returned no data")
        nodes = cast("dict[str, Any]", threads).get("nodes")
        if not isinstance(nodes, list):
            raise github.GitHubError("review thread query returned no nodes")
        count += sum(
            1
            for node in cast("list[Any]", nodes)
            if isinstance(node, dict)
            and cast("dict[str, Any]", node).get("isResolved") is False
        )
        page = cast("dict[str, Any]", threads).get("pageInfo")
        if not isinstance(page, dict) or not cast("dict[str, Any]", page).get(
            "hasNextPage"
        ):
            return count
        after = str(cast("dict[str, Any]", page).get("endCursor"))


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
) -> tuple[Verdict, int | None]:
    """Poll for Copilot's review of the head, bounded; classify it when it lands.

    The deadline, ``wait_minutes`` from ``started`` (default now), is
    checked before every read, with a reserve for the reads a hit
    needs, so the wait can never overrun the budget by a read's worst
    case. A transient read failure (``retries``) costs one poll; any
    other read failure, or a wait that ends on one, is pending with
    the reason, never clean.
    """
    retries = retries or transient.Retries("the review wait")
    start = clock() if started is None else started
    deadline = start + wait_minutes * 60
    failure: str | None = None
    retry_used = False
    retried_review_id: int | None = None
    retry_verdict: Verdict | None = None
    while True:
        remaining = deadline - clock()
        if remaining <= RESERVE_SECONDS:
            if retry_verdict is not None:
                return retry_verdict, retried_review_id
            # The reserve cuts polling short of the nominal wait; the
            # reason reports the time actually spent.
            polled = (clock() - start) / 60
            if failure is not None:
                return verdicts.pending(failure), None
            return (
                verdicts.pending(
                    f"no Copilot review of {head_sha[:7]} after polling for "
                    f"{polled:.1f} minutes of a {wait_minutes}-minute wait"
                ),
                None,
            )
        step = "read the review"
        try:
            threads = 0
            review = head_review(repository, number, head_sha)
            review_id = (
                review.get("id")
                if review is not None and type(review.get("id")) is int
                else None
            )
            if review_id is not None and review_id == retried_review_id:
                review = None
            if review is not None:
                threads = unresolved_threads(
                    repository, number, budget=lambda: deadline - clock()
                )
                # A push during the wait makes this a review of the old
                # head; confirm the head still stands before the verdict.
                if deadline - clock() < READ_BUDGET_SECONDS:
                    raise WaitExpired("could not confirm the head within the wait")
                step = "confirm the head"
                current = pull_head(repository, number)
                if current != head_sha:
                    return (
                        verdicts.pending(
                            f"head moved from {head_sha[:7]} to {current[:7]} "
                            "during the wait"
                        ),
                        None,
                    )
        except WaitExpired as exc:
            if retry_verdict is not None:
                return retry_verdict, retried_review_id
            return verdicts.pending(failure or str(exc)), None
        except github.GitHubError as exc:
            failure = f"could not {step}: {transient.error_text(exc)}"
            if retries.again(exc, deadline - clock() - RESERVE_SECONDS, sleep):
                continue
            if retry_verdict is not None:
                return retry_verdict, retried_review_id
            return verdicts.pending(failure), None
        failure = None
        if review is not None:
            found = verdicts.classify(review.get("body"), threads)
            if found.verdict == "failed":
                if retry_used or deadline - clock() <= RESERVE_SECONDS:
                    return found, review_id
                retry_used = True
                retry_verdict = found
                retried_review_id = review_id
                outcome = review_request.request_review(repository, number, head_sha)
                if outcome.warning is not None and warnings is not None:
                    warnings.append(outcome.warning)
                remaining = deadline - clock()
                if remaining <= RESERVE_SECONDS:
                    return found, review_id
                sleep(min(POLL_SECONDS, remaining - RESERVE_SECONDS))
                continue
            return found, review_id
        # Past this point remaining > RESERVE_SECONDS, so the sleep is
        # positive and the loop always advances.
        sleep(min(POLL_SECONDS, remaining - RESERVE_SECONDS))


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
) -> tuple[Verdict, int | None, head_checks.HeadChecks | None]:
    """Confirm the head, await the review, then the head's checks, in one window.

    The window is set first and bounds all three. ``rule`` names the
    pending statuses the checks wait stops waiting for. Each wait that
    rode out transient read failures adds one line to ``warnings``.
    The checks are None when the wait never started.
    """
    window = head_checks.Window.of(wait_minutes, READ_BUDGET_SECONDS, clock, sleep)
    started = window.deadline - wait_minutes * 60
    retries = transient.Retries("the review wait")
    checked = transient.Retries("the checks wait")
    found: head_checks.HeadChecks | None = None
    review_id: int | None = None
    moved = transient.head_before_wait(
        lambda: pull_head(repository, number),
        head_sha,
        retries,
        spare=lambda: window.deadline - clock() - RESERVE_SECONDS,
        sleep=sleep,
    )
    if moved is not None:
        verdict = verdicts.pending(moved)
    else:
        verdict, review_id = await_review(
            repository,
            number,
            head_sha,
            wait_minutes=wait_minutes,
            clock=clock,
            sleep=sleep,
            started=started,
            retries=retries,
            warnings=warnings,
        )
        found = head_checks.await_checks(
            repository,
            head_sha,
            lambda: pull_head(repository, number),
            window,
            rule,
            checked,
        )
    if warnings is not None:
        warnings.extend(w for w in (retries.warning(), checked.warning()) if w)
    return verdict, review_id, found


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
    """A ``::warning`` workflow command for a refused review request.

    ``text`` is the publisher's own sentence with any GitHub text
    already through ``safe_message``; the data escapes GitHub's
    workflow command syntax defines keep it on one line.
    """
    data = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::warning title=Copilot review request::{data}"


def reviewer_text(reviewer: review_request.Reviewer) -> str:
    """One reviewer the pull request lists as requested, for the job log."""
    typename, login = reviewer
    return typename if login is None else f"{typename} {login}"


def run_request(args: argparse.Namespace) -> None:
    """``publish.py review-request``: ask for the review, record the answer.

    The job log carries the outcome, the name of the credential that
    asked and, on a refusal, each warning and one ``::warning``
    annotation, so the run shows what the ``result.json`` record
    holds and a lapsed review token shows as a refusal under its name.
    An issue the listed issue authors refuse gets no request or notice.
    """
    result = model.load_json(args.result, "result")
    target = published(result)
    if target is None:
        print("no pull request to request a review of")
        return
    withheld = "no review requested and the description left alone"
    if not recheck.listed_issue(result, result, withheld):
        result["review"] = {**(result.get("review") or {}), "requested": False}
        write_result(args.output, result)
        print(f"review request: withheld; {withheld}")
        return
    outcome = review_request.request_review(*target, published_head(result))
    warning = outcome.warning
    record = cast("dict[str, Any]", result.get("review") or {})
    record["requested"] = warning is None
    result["review"] = record
    warnings = cast("list[Any]", result.setdefault("warnings", []))
    added: list[str] = []
    if warning is not None:
        added.append(warning)
        notice = review_request.add_refusal_notice(*target, warning)
    else:
        # A retry that succeeded after a refusal: the notice is stale.
        notice = review_request.remove_refusal_notice(*target)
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
    """``publish.py review-await``: wait for the head's review and record it.

    When ``review-request`` recorded a refusal, the wait is cut to
    ``UNREQUESTED_WAIT_MINUTES``: long enough for a maintainer's own
    request to bring a review, not the full wait for one nobody asked
    for. A request that landed, or none recorded, keeps the full wait.
    ``--stale-statuses`` and ``--stale-status-minutes`` give the stale
    rule; without the file no status is ever stale.
    """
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
    review_id: int | None = None
    wait_minutes = int(args.wait_minutes)
    unrequested = record.get("requested") is False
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
        verdict, review_id, found = await_head(
            repository,
            number,
            head,
            wait_minutes=wait_minutes,
            rule=rule,
            warnings=cast("list[str]", result.setdefault("warnings", [])),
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
