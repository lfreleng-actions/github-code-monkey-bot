# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Render the per-result rows in the proposal report."""

from __future__ import annotations

from typing import Any, cast

import antagonistic_grant as grants
import hook_runs
import proposal_model as model
import proposal_policy as policy
import review_outcome
import session_usage as usage

HOOK_NOTE = 150


def cell(value: Any, limit: int = 300) -> str:
    """Flatten and bound one untrusted table cell."""
    return policy.log_safe(str(value))[:limit].replace("|", "\\|")


def notes_of(value: Any) -> list[str]:
    """A result's reasons or warnings as text, whatever shape they arrived in."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in cast("list[Any]", value)]
    return [str(value)]


def report_row(item: dict[str, Any]) -> str:
    """One table row for a result."""
    verdict = str(item.get("verdict"))
    requests = model.usage_number(item.get("premium_requests"))
    output = item.get("pull_request_url") or item.get("branch_url") or "—"
    if item.get("dry_run") and verdict == "proposed":
        output = "dry run"
    warnings = notes_of(item.get("warnings"))
    hook = next((w for w in warnings if w.startswith(hook_runs.WARNING)), None)
    notes = notes_of(item.get("reasons")) + [w for w in warnings if w is not hook]
    text = "; ".join(notes) or ("" if hook else str(item.get("pr_title") or ""))
    if hook is None:
        text = cell(text)
    else:
        room = 298 - len(policy.log_safe(hook)[:HOOK_NOTE])
        mark = cell(hook, HOOK_NOTE)
        text = f"{cell(text, room)}; {mark}" if text else mark
    label = f"{item.get('repository')}#{item.get('issue')}"
    round_number = item.get("round")
    if type(round_number) is int and round_number > 0:
        label += f" (round {round_number})"
    if item.get("task") == "review":
        label += " (review-only)"
    allowed = grants.allowed_text(item)
    issue = cell(f"{label}; {allowed}" if allowed else label)
    copilot = review_cell(item)
    models = ", ".join(usage.shown_models(item.get("models_used"))) or "—"
    return (
        f"| {issue} | {cell(verdict)} | {cell(output)} | {copilot} "
        f"| {'—' if requests is None else f'{requests:g}'} "
        f"| {cell(models)} | {text} |"
    )


def review_only_lines(results: list[dict[str, Any]]) -> list[str]:
    """List review tasks with the outcome that followed each request."""
    entries = [item for item in results if item.get("task") == "review"]
    if not entries:
        return []
    lines = [
        "",
        f"### Review-only requests: {len(entries)}",
        "",
        "| Pull request | Outcome |",
        "| --- | --- |",
    ]
    for item in entries:
        url = item.get("pull_request_url")
        link = cell(url) if isinstance(url, str) else "—"
        outcome = review_outcome.review_verdict(item) or "not requested"
        lines.append(f"| {link} | {cell(outcome)} |")
    return lines


def review_cell(item: dict[str, Any]) -> str:
    """The review verdict, with finding counts when available."""
    verdict = review_outcome.review_verdict(item)
    if verdict is None:
        return "—"
    if verdict == "pending" and review_outcome.review_unrequested(item):
        return "pending (not requested)"
    if verdict == "failed":
        return "failed; a new one will be requested"
    if verdict != "findings":
        return verdict
    record = cast("dict[str, Any]", item["review"])
    parts: list[str] = []
    threads = record.get("unresolved_threads")
    if type(threads) is int and threads > 0:
        parts.append(f"{threads} thread{'s' if threads != 1 else ''}")
    suppressed = record.get("suppressed")
    if type(suppressed) is int and suppressed > 0:
        parts.append(f"{suppressed} suppressed")
    missed = record.get("previously_missed")
    if type(missed) is int and missed > 0:
        parts.append(f"{missed} previously missed")
    return f"findings ({', '.join(parts)})" if parts else "findings"
