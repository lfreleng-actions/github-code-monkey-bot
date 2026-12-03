# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""GitHub reads behind a pull request's antagonistic review grant.

The selector resolves the operator's ``antagonistic_rounds`` against
the reviews the pull request has had (``antagonistic_grant.resolve``);
this module reads that count. See DESIGN.md section 20.1.
"""

from __future__ import annotations

from typing import Any

import antagonistic_grant as grants
import bot_github as github
import revision_reads as revisions
from selection_skip import Skip


def antagonistic_count(repository: str, number: int, reviewers: frozenset[str]) -> int:
    """The antagonistic reviews the pull request has had, on any head.

    A review counts when a listed App submitted it and it is neither
    pending nor dismissed. Every page is read; a listing that fails
    raises, as every revision read does, so a grant is never resolved
    on a partial count. An empty list counts none.
    """
    if not reviewers:
        return 0
    found = 0
    for review_data in github.api_list(f"repos/{repository}/pulls/{number}/reviews"):
        if revisions.listed_app(review_data.get("user"), reviewers) is None:
            continue
        if review_data.get("state") in ("PENDING", "DISMISSED"):
            continue
        found += 1
    return found


def entry_fields(
    repository: str,
    number: int,
    grant: str,
    last_params: str | None,
    reviewers: frozenset[str],
) -> dict[str, Any]:
    """The selection entry's grant fields for one pull request.

    ``grant`` is the operator's ``antagonistic_rounds`` for a named
    pull request; empty keeps the grant the latest footer's token,
    ``last_params``, records; ``default`` or another grant removes or
    replaces it and records the grant it changes
    (``antagonistic_grant.revoked``). Raises ``Skip`` when the grant
    cannot be honoured.
    """

    def count() -> int:
        return antagonistic_count(repository, number, reviewers)

    try:
        cap, posted = grants.resolve(grant, last_params, count)
    except grants.GrantError as exc:
        raise Skip(str(exc)) from exc
    fields: dict[str, Any] = {grants.CAP_FIELD: cap, grants.POSTED_FIELD: posted}
    removed = grants.revoked(grant, last_params, cap)
    if removed is not None:
        # A no-cap grant's ceiling reads the reviews posted.
        seen = count() if posted is None else posted
        fields |= {grants.REVOKED_FIELD: removed, grants.POSTED_FIELD: seen}
    return fields
