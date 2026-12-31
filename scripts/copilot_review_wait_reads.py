# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Bounded reads shared by the Copilot review wait."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

import bot_github as github

READ_BUDGET_SECONDS = github.READ_ATTEMPTS * github.TIMEOUT_SECONDS + sum(
    github.RETRY_DELAY_SECONDS * attempt for attempt in range(1, github.READ_ATTEMPTS)
)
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


class WaitExpired(Exception):
    """The next read would not fit the wait; the review stays pending."""


def unresolved_threads(
    repository: str,
    number: int,
    *,
    budget: Callable[[], float] | None = None,
) -> int:
    """Count unresolved review threads, every page."""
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
