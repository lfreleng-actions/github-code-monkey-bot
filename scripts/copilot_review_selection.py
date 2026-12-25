# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Typed selection data for a review-only request."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import bot_github as github


@dataclass(frozen=True)
class ReviewOnlyRequest:
    """Selection details and authorization for one review-only request."""

    args: Any
    repository: str
    number: int
    bot_login: str
    head: str
    authorize: Callable[[], bool]
    warnings: list[str]


def selected_review_entry(selection: dict[str, Any], key: str) -> dict[str, Any]:
    """Find a review task in the trusted selection."""
    issues = selection.get("issues")
    if not isinstance(issues, list):
        raise github.GitHubError("selection carries no issue entries")
    for item in cast("list[Any]", issues):
        if not isinstance(item, dict):
            continue
        entry = cast("dict[str, Any]", item)
        if entry.get("key") == key and entry.get("task") == "review":
            return entry
    raise github.GitHubError("selection does not carry this review-only entry")
