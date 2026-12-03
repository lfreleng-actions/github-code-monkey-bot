# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The offline checks a revision round adds to a proposal (DESIGN.md section 20).

A revision's manifest may sit on either recorded base, names a reply
per review thread, and carries a round summary for the issue. Every
field is agent output: typed, bounded against the trusted selection,
and defused before a human reads it.
"""

from __future__ import annotations

import re
from typing import Any, cast

import antagonistic_grant as grants
import inherited_checks
import proposal_policy as policy
import review_outcome as outcome
import revision_reads as revisions
from proposal_model import Check
from proposal_policy import PublishError, Rejection

MAX_REPLY = 4_000
MAX_RESPONSES = 100
REPLY_PREFIX = "🐒 Reply from the AI agent that authored this pull request: "
# The review URL the selection builds for a hand-back: the only form
# the description and the issue comment will print.
HANDBACK_URL = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*"
    r"#pullrequestreview-[1-9][0-9]*"
)
# What the round summary names when it answers a hand-back.
HANDBACK_SECTION = "antagonistic review"


def reply_marker(round_number: int, session: str, seen: str = "") -> str:
    """The last line of a session's replies: what a rerun looks for before posting.

    The round alone would not do: a session whose issue comment never
    went up leaves no footer, so the next session takes the same round
    number and must not mistake the earlier replies for its own. The
    session is the run id with the select job's attempt: new on a full
    rerun, which authors anew, and kept across a publish-only retry.
    ``seen`` is when the selection read the thread, its ``collected_at``:
    the reply answers a maintainer's word up to then and none after,
    which the agent never read.
    """
    stamp = f" seen={seen}" if seen and not any(c.isspace() for c in seen) else ""
    return f"<!-- code-monkey reply round={round_number} session={session}{stamp} -->"


def check_entry(data: dict[str, Any]) -> None:
    """The revision fields of a trusted selection entry must have their shapes."""
    if data.get("task") != "revise":
        return
    rebase = data.get("rebase_sha")
    if not isinstance(rebase, str) or not policy.SHA_RE.fullmatch(rebase):
        raise PublishError("selection rebase_sha is not a commit SHA")
    pull = data.get("pull_request")
    if not isinstance(pull, dict):
        raise PublishError("selection revision entry carries no pull request")
    pull_data = cast("dict[str, Any]", pull)
    head = pull_data.get("head_sha")
    if not isinstance(head, str) or not policy.SHA_RE.fullmatch(head):
        raise PublishError("selection pull request head_sha is not a commit SHA")
    if type(pull_data.get("number")) is not int or not isinstance(
        pull_data.get("url"), str
    ):
        raise PublishError("selection pull request lacks number or url")
    if type(data.get("round")) is not int or int(data["round"]) < 1:
        raise PublishError("selection revision round is not a positive integer")
    segment = data.get("segment_round", data["round"])
    if type(segment) is not int or not 1 <= segment <= int(data["round"]):
        raise PublishError("selection segment round is not within the round")
    grant = data.get(grants.CAP_FIELD)
    if grant is not None and grants.grant_of(data) is None:
        raise PublishError("selection antagonistic review grant is out of range")
    removed = data.get(grants.REVOKED_FIELD)
    if removed is not None and (grants.revoked_of(data) is None or removed == grant):
        raise PublishError("selection removed antagonistic review grant is invalid")
    posted = data.get(grants.POSTED_FIELD)
    if posted is not None and grants.posted_of(data) is None:
        raise PublishError("selection antagonistic review count is not a count")
    stale = data.get("stale_rounds", 0)
    if (
        type(stale) is not int
        or not 0 <= stale < revisions.MAX_STALE_ROUNDS
        or int(data["round"]) + stale > grants.selection_ceiling(data)
    ):
        raise PublishError("selection superseded rounds are not below their limits")
    threads = data.get("threads")
    if not isinstance(threads, list):
        raise PublishError("selection revision entry carries no thread list")
    for thread in cast("list[Any]", threads):
        if (
            not isinstance(thread, dict)
            or not isinstance(cast("dict[str, Any]", thread).get("thread_id"), str)
            or type(cast("dict[str, Any]", thread).get("comment_id")) is not int
        ):
            raise PublishError("selection thread lacks thread_id or comment_id")
    check_handback(
        data.get("antagonistic_review"),
        data.get("repository"),
        pull_data["number"],
    )


def check_handback(handback: Any, repository: Any, number: int) -> None:
    """A selection's hand-back is None or names this pull request's review."""
    if handback is None:
        return
    data = cast("dict[str, Any]", handback) if isinstance(handback, dict) else {}
    review_id, round_number, url = (
        data.get("review_id"),
        data.get("round"),
        data.get("url"),
    )
    if (
        type(review_id) is not int
        or review_id < 1
        or type(round_number) is not int
        or round_number < 1
        or not isinstance(url, str)
        or not HANDBACK_URL.fullmatch(url)
        or not isinstance(repository, str)
        or url
        != f"https://github.com/{repository}/pull/{number}"
        f"#pullrequestreview-{review_id}"
    ):
        raise PublishError(
            "selection antagonistic_review lacks id, round or its own url"
        )


def accepted_bases(check: Check) -> tuple[str, ...]:
    """The commits a chain may descend from: the base, and for a round the rebase."""
    if check.task == "revise":
        return (check.base_sha, check.rebase_sha)
    return (check.base_sha,)


def choose_base(manifest: dict[str, Any], check: Check) -> None:
    """Record which recorded base the agent built on; any other is a rejection."""
    stated = manifest.get("base_sha")
    if check.task != "revise" or stated == check.base_sha:
        return
    if stated == check.rebase_sha:
        check.base_sha = check.rebase_sha
        check.rebased = True
        return
    raise Rejection(
        "manifest base_sha is neither the pull request's base nor the recorded "
        "default branch head"
    )


def read_responses(manifest: dict[str, Any], check: Check) -> None:
    """Type the replies and bind each to a thread the selection carried."""
    raw = manifest.get("responses")
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise Rejection("manifest responses is not a list")
    entries = cast("list[Any]", raw)
    if len(entries) > MAX_RESPONSES:
        raise Rejection(f"manifest carries over {MAX_RESPONSES} responses")
    known = {(str(t["thread_id"]), int(t["comment_id"])): True for t in check.threads}
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            raise Rejection("manifest response is not an object")
        data = cast("dict[str, Any]", item)
        thread_id = data.get("thread_id")
        comment_id = data.get("comment_id")
        reply = data.get("reply")
        resolve = data.get("resolve")
        if not isinstance(thread_id, str) or type(comment_id) is not int:
            raise Rejection("manifest response lacks thread_id or comment_id")
        if (thread_id, comment_id) not in known:
            raise Rejection(f"manifest response names unknown thread {thread_id}")
        if thread_id in seen:
            raise Rejection(f"manifest answers thread {thread_id} twice")
        if not isinstance(reply, str) or not reply.strip():
            raise Rejection(f"manifest response for {thread_id} has no reply")
        if type(resolve) is not bool:
            raise Rejection(f"manifest response for {thread_id} has no boolean resolve")
        seen.add(thread_id)
        text = policy.defuse_mentions(reply.strip())[:MAX_REPLY]
        check.responses.append(
            {
                "thread_id": thread_id,
                "comment_id": comment_id,
                "reply": f"{REPLY_PREFIX}{text}\n\n"
                f"{reply_marker(check.round, check.session, check.collected_at)}",
                "resolve": resolve,
            }
        )
    unanswered = len(check.threads) - len(seen)
    if unanswered:
        plural = "s" if unanswered != 1 else ""
        check.warnings.append(
            f"{unanswered} thread{plural} left unanswered; they stay open for a human"
        )


def read_summary(manifest: dict[str, Any], check: Check) -> None:
    """The round summary is the issue comment; required and bounded.

    A round answering a hand-back refuses a summary over the bound
    rather than cut it: on a handoff it is the only answer to the
    review's body findings, and the footer records the review as
    answered.
    """
    summary = manifest.get("round_summary")
    if not isinstance(summary, str) or not summary.strip():
        raise Rejection("manifest carries no round_summary")
    text = policy.defuse_mentions(summary.strip())
    if check.antagonistic_review is not None and len(text) > policy.MAX_REASON:
        raise Rejection(
            f"round_summary answering an antagonistic review exceeds "
            f"{policy.MAX_REASON} characters"
        )
    check.round_summary = text[: policy.MAX_REASON]
    if (
        check.antagonistic_review is not None
        and HANDBACK_SECTION not in check.round_summary.lower()
    ):
        check.warnings.append(
            "the round summary does not answer the antagonistic review that "
            "handed this pull request back"
        )


def read_revision(manifest: dict[str, Any], check: Check) -> None:
    """Everything a proposed revision adds to the manifest."""
    if check.task != "revise":
        return
    read_responses(manifest, check)
    read_summary(manifest, check)


def read_handoff(manifest: dict[str, Any], check: Check) -> None:
    """A handoff: the agent disputes every finding and leaves the code alone.

    Only a revision may hand off, since there is a pull request to
    hand back. Its replies are read as for a proposal, and none may
    resolve a thread: a disputed finding stays open for a human.
    """
    if check.verdict != "handoff":
        return
    if check.task != "revise":
        raise Rejection("an issue session cannot hand off; it abstains")
    read_responses(manifest, check)
    read_summary(manifest, check)
    if any(response["resolve"] for response in check.responses):
        raise Rejection("a handoff resolves no thread")


def round_note(check: Check) -> str:
    """The line the publisher adds to the description for a round."""
    if check.task != "revise":
        return ""
    base = "rebased onto the default branch" if check.rebased else "on its base"
    failing = policy.failing_checks_text(list(check.failing_checks))
    checks = f" It set out to fix the failing checks: {failing}." if failing else ""
    inherited = inherited_checks.sentence(
        check.inherited_checks, check.default_branch, check.inherited_sha
    )
    if inherited:
        checks += f" {inherited}."
    running = outcome.unsettled_at_selection(check.checks_unsettled)
    if running:
        checks += f" {running}."
    conflict = (
        " It set out to resolve a conflict with the default branch."
        if check.conflicted
        else ""
    )
    return (
        f"Round {check.round} of revision, {base}.{conflict}{checks}"
        f"{handback_note(check)}\n\n"
    )


def handback_note(check: Check) -> str:
    """The sentence naming the antagonistic review a round answers, or nothing."""
    handback = check.antagonistic_review
    if handback is None:
        return ""
    return (
        f" It answers antagonistic review round {handback['round']}: {handback['url']}."
    )
