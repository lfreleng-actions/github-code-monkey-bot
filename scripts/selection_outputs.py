# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Write the files the later jobs consume from a finished selection."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import antagonistic_grant as grants
import named_holds
import unreviewed_heads


def listed_rule(selection: dict[str, Any]) -> str:
    """The summary line for the listed-author rule's mode."""
    if selection.get("only_known_authors") is False:
        return "Listed-author rule: **off** (ONLY_KNOWN_AUTHORS is false)."
    count = len(cast("list[Any]", selection.get("issue_authors") or []))
    return (
        f"Listed-author rule: on, {count} author(s) listed in "
        "CODE_MONKEY_ISSUE_AUTHORS."
    )


def tier_note(selection: dict[str, Any]) -> str:
    """The Copilot Fusion tier beside the model, when the run routes."""
    tier = selection.get("fusion_tier")
    return f" (`{tier}` tier)" if tier else ""


def inheritance_lines(selection: dict[str, Any]) -> list[str]:
    """The summary's account of the run parameters a hand-back inherited."""
    if not selection.get("inherit_run_parameters"):
        return []
    values = cast("dict[str, str]", selection.get("inherited_parameters") or {})
    if not values:
        return ["", f"Run parameters: {selection.get('inheritance_note')}."]
    lines = [
        "",
        f"Run parameters inherited from {selection.get('inherited_from')}:",
        "",
        "| Parameter | Value |",
        "| --- | --- |",
    ]
    # Checked values: identifiers, numbers and true/false only.
    lines += [f"| {name} | `{value}` |" for name, value in values.items()]
    return lines


def summary_markdown(selection: dict[str, Any]) -> str:
    """Render the selection for the step summary."""
    lines = [
        "## Issue selection",
        "",
        f"Mode `{selection['mode']}`, dry run `{selection['dry_run']}`, "
        f"model `{selection['model']}`{tier_note(selection)}, at most "
        f"{selection['max_pull_requests'] or 'unlimited'} pull request(s).",
        f"Categories: {', '.join(selection['categories'])}.",
        listed_rule(selection),
        f"Candidates seen: {selection['candidates_seen']}; "
        f"selected: {len(selection['issues'])}.",
        "",
        "| Skipped because | Count |",
        "| --- | --- |",
    ]
    for reason, count in sorted(cast("dict[str, int]", selection["skipped"]).items()):
        lines.append(f"| {reason} | {count} |")
    lines += inheritance_lines(selection)
    if selection.get("revise_only"):
        lines += [
            "",
            "Revise-only: the bot's open pull requests with work outstanding,"
            " and no new issue.",
        ]
    named = cast("list[str]", selection.get("explicit_issues") or [])
    if named:
        lines += [
            "",
            f"Named issues ({len(named)}), worked in the order given; the"
            " triage filters and the author rule do not apply.",
            "",
            "| Named issue | Author association |",
            "| --- | --- |",
        ]
        # A named issue with an open bot pull request becomes a revise
        # entry, so match on the reference, not the task. GitHub
        # compares repository names without case.
        references = {name.lower() for name in named}
        for issue in cast("list[dict[str, Any]]", selection["issues"]):
            if f"{issue['repository']}#{issue['number']}".lower() not in references:
                continue
            association = issue.get("author_association")
            # GitHub's own enum, never issue text; anything else reads as unknown.
            shown = (
                association
                if isinstance(association, str)
                and re.fullmatch(r"[A-Z_]+", association)
                else "unknown"
            )
            lines.append(f"| {issue['repo_name']}#{issue['number']} | {shown} |")
    waits = cast("list[str]", selection.get("overlap_waits") or [])
    if waits:
        # The overlap check's own text: a run id and a count of seconds.
        lines += ["", *(f"Overlap: {wait}." for wait in waits)]
    skipped_issues = cast("list[dict[str, str]]", selection.get("skipped_issues") or [])
    if skipped_issues:
        lines += ["", "| Skipped issue | Reason |", "| --- | --- |"]
        for entry in skipped_issues:
            # Every field is the selector's own text, not issue content.
            chosen = f": {entry['chosen']}" if entry.get("chosen") else ""
            lines.append(f"| {entry['issue']} | {entry['reason']}{chosen} |")
    lines += named_holds.section(named_holds.entries(skipped_issues))
    lines += unreviewed_heads.section(unreviewed_heads.entries(skipped_issues))
    lines += [
        "",
        "| Issue | Task | Priority | Type | Title |",
        "| --- | --- | --- | --- | --- |",
    ]
    for issue in cast("list[dict[str, Any]]", selection["issues"]):
        # Public input: flatten line breaks before escaping, so a title
        # cannot end the row and inject content into the summary.
        title = " ".join(str(issue["title"]).split()).replace("|", "\\|")
        task = str(issue.get("task", "issue"))
        if task == "revise":
            pull = cast("dict[str, Any]", issue["pull_request"])
            task = f"revise #{pull['number']} (round {issue['round']})"
            allowed = grants.allowed_text(issue)
            if allowed:
                task += f"; {allowed}"
        elif task == "review":
            task = f"review-only (attempt {issue['review_only_attempt']})"
        lines.append(
            f"| [{issue['repo_name']}#{issue['number']}]({issue['url']}) | {task} "
            f"| {issue['priority'] or '—'} | {issue['type']} | {title} |"
        )
    if not selection["issues"]:
        lines.append("| — | — | — | — | nothing to work |")
    return "\n".join(lines) + "\n"


def write_outputs(directory: Path, selection: dict[str, Any], guidance: bytes) -> None:
    """Write every file the later jobs consume."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "selection.json").write_text(
        json.dumps(selection, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    include = [
        {
            "key": issue["key"],
            "repository": issue["repository"],
            "repo_name": issue["repo_name"],
            "number": issue["number"],
            "base_sha": issue["base_sha"],
            "branch": issue["branch"],
            "fork_org": issue["fork_org"],
            "fork_repository": issue["fork_repository"],
            "task": issue.get("task", "issue"),
            "checkout_sha": issue.get("checkout_sha", issue["base_sha"]),
            "rebase_sha": issue.get("rebase_sha", ""),
            "head_sha": cast("dict[str, Any]", issue.get("pull_request") or {}).get(
                "head_sha", ""
            ),
            "pull_number": cast("dict[str, Any]", issue.get("pull_request") or {}).get(
                "number", 0
            ),
            "bot_login": issue.get("bot_login", ""),
            "review_attempt": issue.get("review_attempt", 0),
            "review_only_attempt": issue.get("review_only_attempt", 0),
            # Only a JSON true opts in; an entry without the field
            # runs with sudo and containers disabled.
            "sudo_and_containers": issue.get("sudo_and_containers") is True,
            # Likewise only a JSON true lets the session change
            # workflow files; the publisher's check decides again.
            "allow_workflow_edits": issue.get("allow_workflow_edits") is True,
            "allow_precommit_config_edits": (
                issue.get("allow_precommit_config_edits") is True
            ),
            # The request job reads a nominee's grant here, never from
            # a result the author job could forge (DESIGN.md 20.5).
            grants.CAP_FIELD: grants.grant_of(issue),
        }
        for issue in cast("list[dict[str, Any]]", selection["issues"])
    ]
    (directory / "matrix.json").write_text(
        json.dumps({"include": include}) + "\n", encoding="utf-8"
    )
    (directory / "agents.md").write_bytes(guidance)
    (directory / "excluded-repos.txt").write_text(
        "".join(f"{name}\n" for name in cast("list[str]", selection["exclusions"])),
        encoding="utf-8",
    )
    skipped_issues = cast("list[dict[str, str]]", selection.get("skipped_issues") or [])
    (directory / "unreviewed-heads.json").write_text(
        json.dumps(unreviewed_heads.handed(skipped_issues)) + "\n", encoding="utf-8"
    )
    (directory / "selection-summary.md").write_text(
        summary_markdown(selection), encoding="utf-8"
    )
