# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Normalize the selected, head-bound Copilot review for publication."""

from __future__ import annotations

from typing import Any, cast

import review_outcome as outcome


def selected_review(entry: dict[str, Any], head: str) -> dict[str, Any]:
    """Normalize the trusted selection review into the result record shape."""
    selected = entry.get("review")
    data = cast("dict[str, Any]", selected) if isinstance(selected, dict) else {}
    bound = data.get("commit_id") == head
    verdict = data.get("verdict") if bound else "pending"
    if verdict not in outcome.REVIEW_VERDICTS:
        verdict = "pending"
    assessment = (
        data.get("assessment") if isinstance(data.get("assessment"), str) else None
    )
    reasons = data.get("reasons")
    review_id = data.get("review_id")
    return {
        "verdict": verdict,
        "assessment": assessment,
        "unresolved_threads": nonnegative_int(data.get("unresolved_threads")),
        "suppressed": nonnegative_int(data.get("suppressed")),
        "previously_missed": nonnegative_int(data.get("previously_missed")),
        "reasons": (
            [reason for reason in cast("list[Any]", reasons) if isinstance(reason, str)]
            if isinstance(reasons, list)
            else []
        ),
        "review_id": review_id if type(review_id) is int else None,
        "commit_id": head,
        "requested": entry.get("review_request_refused") is not True,
    }


def nonnegative_int(value: Any) -> int:
    """An exact nonnegative count from a review record, or zero."""
    return value if type(value) is int and value >= 0 else 0
