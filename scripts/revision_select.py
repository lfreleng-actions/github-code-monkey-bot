# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Revision candidates: the bot's open pull requests with work outstanding.

A revision entry sends a session back to a pull request the bot
opened, to answer its review and push the same branch forward. It
carries what the issue entry carries, plus the pull request, its
unresolved threads, Copilot's verdict on the head, an antagonistic
review that handed the head back, the head's failing checks, the
rounds so far and the maintainers' comments on the pull request, all
as data.
Both bases are recorded: the chain's own, and the default branch's
head, for a rebase (DESIGN.md section 20).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import antagonistic_grant as grants
import bot_github as github
import check_reads
import inherited_checks
import issue_authors as authors
import issue_reads as reads
import review_attempts
import revision_outstanding
import revision_pull
import revision_reads as revisions
import revision_review_only
import round_reads as rounds_of
import thread_reads
import unreviewed_heads
from revision_outstanding import Findings
from selection_skip import Skip
from stale_statuses import OFF
from stale_statuses import Rule as StaleRule

TASK = "revise"
# The skip for a head whose only failures need a re-run, not a round.
INFRASTRUCTURE_ONLY = "infrastructure-only check failures; needs a re-run"


@dataclass(frozen=True)
class Inputs:
    """What every build shares: the owner, the bot, the forks and the reviewers.

    ``stale`` is the run's rule for pending statuses left too long.
    """

    org: str
    bot: dict[str, Any]
    fork_orgs: dict[str, Any]
    # The antagonistic review Apps whose threads and hand-backs count
    # (empty: none), and the rounds a pull request may receive.
    reviewers: frozenset[str] = frozenset()
    max_rounds: int = revisions.MAX_ROUNDS
    stale: StaleRule = OFF
    # The listed issue authors; empty lists no one, so every round skips.
    listed: frozenset[str] | None = frozenset()
    request_review: bool = True


@dataclass(frozen=True)
class Prefetch:
    """Reads a scan made to rank a candidate, handed on so the build repeats none."""

    pull: dict[str, Any]
    details: dict[str, Any]


@dataclass(frozen=True)
class RoundChoice:
    """The evidence and task selected for a pull-request head."""

    findings: Findings
    rebase_sha: str
    review_entry: dict[str, Any] | None
    segment_round: int
    reasons: list[str]
    task: str


def read_findings(
    repository: str,
    pull: dict[str, Any],
    history: rounds_of.RoundHistory,
    inputs: Inputs,
    default_sha: str | None = None,
) -> Findings:
    """The unresolved threads, the head's reviews and its failing checks.

    The run's stale rule sets the stale statuses apart from the checks,
    the App's login tells the thread reads its own replies, the last
    round's ``pending`` the resolved threads it owes, and ``default_sha``,
    the default branch head, the check read the inherited failures.

    The hand-back is read before the threads and again after every
    other read. GitHub posts a review together with its inline
    comments, so the threads read in between hold every finding the
    first read's hand-back placed on the diff. A hand-back posted
    between the reads would put its threads in the packet without its
    body, and a round they start moves the head past the review, so
    its body findings would never reach a round. The two reads must
    name the same review, or none; otherwise the read fails, as every
    revision read does, and the next run reads both together.
    """
    number, head = int(pull["number"]), str(pull["head_sha"])
    reviewers, bot = inputs.reviewers, str(inputs.bot["login"])
    handback = revisions.handback_review(repository, number, head, reviewers)
    findings = Findings(
        thread_reads.unresolved_threads(
            repository, number, history.since, reviewers, bot, history.pending
        ),
        revisions.latest_review(repository, number, head),
        inherited_checks.failing_checks(
            repository, head, inputs.stale, default_sha=default_sha
        ),
        handback,
    )
    recheck = revisions.handback_review(repository, number, head, reviewers)
    if review_id_of(recheck) != review_id_of(handback):
        raise github.GitHubError(
            f"antagonistic hand-back on {repository}#{number} changed during the"
            " read; retry so its threads and body are read together"
        )
    return findings


def review_id_of(handback: dict[str, Any] | None) -> int | None:
    """The hand-back's review id, or None when there is none."""
    return None if handback is None else int(handback["review_id"])


def choose_round(
    inputs: Inputs,
    target: revision_pull.OpenPull,
    history: rounds_of.RoundHistory,
    granted: dict[str, Any],
    explicit: bool,
    require_outstanding: bool,
) -> RoundChoice:
    """Read the head and choose its author round or independent review task."""
    repository, pull = target.repository, target.pull
    cap_skip: Skip | None = None
    try:
        next_segment_round(repository, pull, history, inputs, None, granted)
    except Skip as exc:
        cap_skip = exc
    if cap_skip is not None:
        verdict = revisions.latest_review(
            repository, int(pull["number"]), str(pull["head_sha"])
        )
        if verdict is not None and verdict.get("verdict") not in ("pending", "failed"):
            raise cap_skip
    branch = str(target.meta["default_branch"])
    rebase_sha = reads.branch_head(repository, branch)
    findings = read_findings(repository, pull, history, inputs, rebase_sha)
    review_entry = revision_review_only.review_only_entry(
        repository,
        pull,
        findings,
        history,
        revision_review_only.RequestOptions(
            str(inputs.bot["login"]), inputs.request_review, inputs.listed
        ),
    )
    if review_entry is not None:
        return RoundChoice(
            findings,
            rebase_sha,
            review_entry,
            history.segment + 1,
            ["Copilot review missing or failed"],
            "review",
        )
    if cap_skip is not None:
        raise cap_skip
    segment = next_segment_round(repository, pull, history, inputs, findings, granted)
    reasons = (
        ["named by the operator"]
        if explicit and not require_outstanding
        else scan_reasons(
            pull,
            findings,
            history,
            branch,
            repository=repository,
            listed=inputs.listed,
        )
    )
    return RoundChoice(findings, rebase_sha, None, segment, reasons, TASK)


def build_entry(
    inputs: Inputs,
    repo_name: str,
    pull_number: int,
    *,
    explicit: bool,
    require_outstanding: bool = False,
    continues: str = "",
    prefetched: Prefetch | None = None,
    grant: str = "",
) -> dict[str, Any]:
    """The selection entry for one bot pull request, or raise ``Skip``.

    ``explicit`` means an operator named it: the work-outstanding
    test and the author rule do not apply, since the operator decided,
    but the other safety tests and the round cap do.
    ``require_outstanding`` puts a named pull request through the
    scan's work-outstanding test, the handoff pause included, and its
    author rule all the same, as a continuation asks: its target comes
    from an unauthenticated result, not an operator (DESIGN.md section
    20.6).
    ``continues``, the URL of the run that dispatched a continuation,
    must have published a counted round on this pull request: a
    forged result whose round posted no outcome would otherwise start
    rounds that advance no cap.
    ``prefetched`` carries the pull request and issue a scan read to
    rank it. ``grant`` is a named pull request's ``antagonistic_rounds``.
    """
    target = revision_pull.open_pull(inputs, repo_name, pull_number, prefetched)
    meta, repository, pull = target.meta, target.repository, target.pull
    issue, login = int(pull["issue"]), str(inputs.bot["login"])
    history = rounds_of.round_history(
        repository, issue, login, str(pull["created_at"]), pull_number
    )
    highest, rounds, since = history.highest, history.summaries, history.since
    if continues and continues not in history.published:
        raise Skip("the run that dispatched this continuation published no round here")
    granted = target.grant_fields(grant, history.last_params, inputs.reviewers)
    try:
        choice = choose_round(
            inputs, target, history, granted, explicit, require_outstanding
        )
    except check_reads.TooManyChecks as exc:
        raise Skip(f"checks unreadable: {exc}", "checks_unreadable") from exc
    attempts = review_attempts.history(
        repository, pull_number, login, str(pull["head_sha"])
    )
    refused = attempts.latest is not None and attempts.latest.status == "refused"
    details = packet_of(
        read_issue(repository, issue) if prefetched is None else prefetched.details,
        issue,
        explicit=explicit and not require_outstanding,
        listed=inputs.listed,
    )
    return {
        "key": f"{meta['name']}-{issue}",
        "task": choice.task,
        "repository": repository,
        "repo_name": meta["name"],
        "number": issue,
        "default_branch": meta["default_branch"],
        **details,
        **target.entry_fields(choice.rebase_sha),
        "round": highest + 1,
        "segment_round": choice.segment_round,
        "stale_rounds": history.stale,
        "max_rounds": inputs.max_rounds,
        "bot_login": login,
        **(choice.review_entry or {}),
        **granted,
        "round_reasons": choice.reasons,
        "rounds": rounds,
        "threads": choice.findings.threads.threads,
        "threads_dropped": choice.findings.threads.dropped,
        "review": choice.findings.verdict,
        "review_request_refused": refused,
        "antagonistic_review": choice.findings.handback,
        "selected_checks_token": revision_review_only.current_check_token(
            str(pull["head_sha"]), choice.findings.checks
        ),
        **choice.findings.checks.entry_fields(),
        **rounds_of.conversation(repository, issue, pull_number, since, inputs.listed),
    }


def next_segment_round(
    repository: str,
    pull: dict[str, Any],
    history: rounds_of.RoundHistory,
    inputs: Inputs,
    findings: Findings | None,
    granted: dict[str, Any] | None = None,
) -> int:
    """``segment_round_or_skip``, saying when a skip leaves an old grant.

    A dispatch removing or replacing a grant that the segment cap or
    the stale guard skips writes no footer, so the old grant stays
    recorded; the reason says so, and how to stop the pull request.
    """
    try:
        return segment_round_or_skip(
            repository, pull, history, inputs, findings, granted
        )
    except Skip as exc:
        if grants.revoked_of(granted or {}) is None:
            raise
        raise Skip(f"{exc}; {grants.UNRECORDED}", exc.counter) from exc


def segment_round_or_skip(
    repository: str,
    pull: dict[str, Any],
    history: rounds_of.RoundHistory,
    inputs: Inputs,
    findings: Findings | None,
    granted: dict[str, Any] | None = None,
) -> int:
    """The coming round's place in its antagonistic segment, or ``Skip`` at the cap.

    The cap is the run's ``max_rounds`` per segment. An unanswered
    hand-back of the head that no round has carried yet starts a new
    segment whatever the last one counted; only the ``granted`` ceiling
    (sixty by default, or the one a grant removed or replaced allowed),
    superseded rounds included, and their guard of ten stop it,
    and there nothing is read. Without ``findings`` the hand-back is
    read only at the cap, so a capped pull request costs that read alone.
    """
    highest, segment, cap = history.highest, history.segment, inputs.max_rounds
    limit = grants.selection_ceiling(granted or {})
    if (spent := highest + history.stale) >= limit:
        raise Skip(str(revisions.cap_reason(spent, segment, cap, limit)))
    if history.stale >= revisions.MAX_STALE_ROUNDS:
        raise Skip("too many superseded rounds; a human must look")
    reached = revisions.round_cap_reached(highest, segment, cap, limit)
    if findings is None and not reached:
        return segment + 1
    handback = (
        findings.handback
        if findings is not None
        else revisions.handback_review(
            repository, int(pull["number"]), str(pull["head_sha"]), inputs.reviewers
        )
    )
    fresh = (
        revisions.unanswered(handback, history.since) is not None
        and review_id_of(handback) not in history.anchored
    )
    reason = revisions.cap_reason(highest, 0 if fresh else segment, cap, limit)
    if reason is not None:
        raise Skip(reason)
    return 1 if fresh else segment + 1


def scan_reasons(
    pull: dict[str, Any],
    findings: Findings,
    history: rounds_of.RoundHistory,
    default_branch: str = "the default branch",
    *,
    repository: str,
    listed: frozenset[str] | None = frozenset(),
) -> list[str]:
    """Why a scan gives the pull request a round, or ``Skip`` when it does not.

    A head whose only failures ``default_branch`` fails too skips as
    inherited. A head with nothing outstanding and no Copilot review
    skips by its own reason, naming a refused request when the latest
    footer records one, so the scan records it rather than reading it
    as done: no round can request a review (DESIGN.md section 20.1).
    """
    reasons = revision_outstanding.outstanding(
        pull,
        findings,
        repository=repository,
        since=history.since,
        listed=listed,
    )
    if not reasons:
        if findings.checks.unsettled:
            raise Skip("checks still running")
        if findings.checks.inherited:
            raise Skip(inherited_checks.skip_reason(default_branch))
        if findings.checks.infrastructure:
            raise Skip(INFRASTRUCTURE_ONLY)
        if findings.verdict is None or findings.verdict.get("verdict") in (
            "pending",
            "failed",
        ):
            raise Skip(unreviewed_heads.reason(history.last_review))
        raise Skip("nothing outstanding")
    # After a handoff the threads the agent disputed stay open on
    # purpose; a maintainer's word, not the threads or the checks,
    # resumes rounds.
    if history.last_verdict == "handoff" and not any(
        "maintainer commented" in reason for reason in reasons
    ):
        raise Skip("handed back to a maintainer; awaiting their comment")
    return reasons


def read_issue(repository: str, issue: int) -> dict[str, Any]:
    """The issue's details, or ``Skip`` when the issue is gone."""
    try:
        return reads.issue_details(repository, issue)
    except github.GitHubError as exc:
        if not github.is_absent(exc):
            raise
        raise Skip(f"issue #{issue} is gone") from exc


def packet_of(
    details: dict[str, Any],
    issue: int,
    *,
    explicit: bool,
    listed: frozenset[str] | None = frozenset(),
) -> dict[str, Any]:
    """The entry's view of the issue, after its safety tests.

    The listed-author rule binds a named round too: naming waives the
    association rule, never the list.
    """
    if details["state"] != "open":
        raise Skip(f"issue #{issue} is closed")
    if "no-agent" in details["labels"]:
        raise Skip(f"issue #{issue} carries the no-agent label")
    if not explicit and not authors.admits(details):
        raise Skip(f"issue #{issue}'s author needs the {authors.APPROVAL_LABEL} label")
    refused = authors.unlisted(details, listed)
    if refused is not None:
        raise Skip(f"issue #{issue}: {refused.reason}", refused.counter)
    return {k: v for k, v in details.items() if k not in ("state", "assignees")}
