# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Work that calls for a revision round."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import revision_reads as revisions
import round_reads as rounds_of
from check_reads import CheckPacket
from thread_reads import ThreadPacket


@dataclass(frozen=True)
class Findings:
    """What reviewers said about one pull-request head."""

    threads: ThreadPacket
    verdict: dict[str, Any] | None
    checks: CheckPacket
    handback: dict[str, Any] | None = None


def outstanding(
    pull: dict[str, Any],
    findings: Findings,
    *,
    repository: str,
    since: str | None,
    listed: frozenset[str] | None = frozenset(),
) -> list[str]:
    """Why the pull request needs a round, by the organisation definition.

    A round answers unresolved threads, review findings, hand-backs,
    failing checks, conflicts and new maintainer comments. Stale or
    inherited checks and an unsettled mergeability value do not count.
    """
    threads, verdict = findings.threads, findings.verdict
    issue = int(pull["issue"])
    reasons: list[str] = []
    total = len(threads.threads) + threads.dropped - threads.resolved
    if total:
        reasons.append(f"{total} unresolved review thread(s)")
    if verdict is not None and verdict.get("verdict") == "findings":
        reasons.append("Copilot's review of the head has findings")
    pending_handback = revisions.unanswered(findings.handback, since)
    if pending_handback is not None:
        reasons.append(
            f"antagonistic review round {pending_handback['round']} handed back"
        )
    if findings.checks.outstanding:
        reasons.append("failing checks")
    if pull.get("mergeable") is False:
        reasons.append("conflicts with the default branch")
    for number, what, only in (
        (issue, "issue", listed),
        (int(pull["number"]), "pull request", None),
    ):
        if rounds_of.newer_member_comment(repository, number, since, only):
            reasons.append(f"a maintainer commented on the {what} since the last round")
    if threads.maintainer_since:
        reasons.append("a maintainer commented on a review thread since the last round")
    if threads.unanswered:
        reasons.append(
            f"a maintainer commented on {threads.unanswered} resolved review"
            " thread(s) the bot has not answered"
        )
    return reasons
