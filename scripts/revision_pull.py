# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The pull request a revision entry is built for, read and checked.

``revision_select.build_entry`` starts here: the repository, the
fork the bot works from and the open pull request the bot opened
from it, or ``Skip`` (DESIGN.md section 20).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import explicit_issues
import fork_orgs as forks
import grant_reads
import merge_state
import repository_reads as repositories
import revision_reads as revisions
from fork_orgs import ForkOrgError
from issue_reads import SelectionError
from selection_skip import Skip

if TYPE_CHECKING:
    from revision_select import Inputs, Prefetch


@dataclass(frozen=True)
class OpenPull:
    """A revision candidate's repository, fork and pull request."""

    meta: dict[str, Any]
    repository: str
    fork_org: str
    fork_repository: str
    pull: dict[str, Any]

    def entry_fields(self, rebase_sha: str) -> dict[str, Any]:
        """The entry's bases, branch, fork and pull request fields."""
        pull = self.pull
        return {
            "base_sha": revisions.merge_base(
                self.repository,
                str(pull["base_ref"]),
                self.fork_org,
                str(pull["branch"]),
            ),
            "rebase_sha": rebase_sha,
            "checkout_sha": rebase_sha,
            "branch": pull["branch"],
            "fork_org": self.fork_org,
            "fork_repository": self.fork_repository,
            "resume": False,
            "pull_request": {
                key: pull[key]
                for key in (
                    "number",
                    "url",
                    "title",
                    "head_sha",
                    "mergeable",
                    "created_at",
                )
            },
        }

    def grant_fields(
        self, grant: str, last_params: str | None, reviewers: frozenset[str]
    ) -> dict[str, Any]:
        """The entry's antagonistic review grant fields (``grant_reads``)."""
        number = int(self.pull["number"])
        return grant_reads.entry_fields(
            self.repository, number, grant, last_params, reviewers
        )


def open_pull(
    inputs: Inputs, repo_name: str, pull_number: int, prefetched: Prefetch | None
) -> OpenPull:
    """The open pull request the bot opened from its fork, or raise ``Skip``.

    ``prefetched`` carries the pull request a scan read to rank it.
    """
    org, bot, fork_orgs = inputs.org, inputs.bot, inputs.fork_orgs
    meta = repositories.repository_meta(org, repo_name)
    obstacle = explicit_issues.repository_obstacle(meta)
    if obstacle is not None or meta is None:
        raise Skip(f"repository is {obstacle}")
    repository = f"{org}/{meta['name']}"
    try:
        fork_org = forks.resolve(fork_orgs, org)
    except ForkOrgError as exc:
        raise SelectionError(str(exc)) from exc
    fork_repository = f"{fork_org}/{meta['name']}"
    pull = (
        prefetched.pull
        if prefetched is not None
        else revisions.bot_pull_request(
            repository, pull_number, str(bot["login"]), fork_repository
        )
    )
    if pull is None:
        raise Skip("not an open pull request the bot opened from its fork")
    if pull.get("mergeable") is None:
        # GitHub computes it lazily; read again so a conflict counts.
        settled = merge_state.settle(repository, pull_number, str(pull["head_sha"]))
        pull = {**pull}
        pull["mergeable"] = settled.mergeable
    return OpenPull(meta, repository, fork_org, fork_repository, pull)
