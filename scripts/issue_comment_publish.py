# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Publish the issue outcome comment and record its URL."""

from __future__ import annotations

import argparse
import json
from typing import Any, cast

import antagonistic_grant as grants
import bot_github as github
import issue_comment as comments
import late_notice
import proposal_model as model
import round_recount
import write_recovery as recovery
from review_outcome import checks_token, merge_token, review_token, review_verdict


def run_comment(args: argparse.Namespace) -> None:
    """Post the outcome comment and record its URL in result.json."""
    result = model.load_json(args.result, "result")
    if result.get("dry_run"):
        print("dry run: no comment")
        return
    round_recount.recount(result, args.run_url)
    body = comments.comment_body(
        result, args.run_url, continuing=late_notice.continues(args)
    )
    if body is None:
        print("nothing to comment")
        args.result.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return
    if comments.unlisted_issue(args, result):
        print("issue author or editor not listed: no comment")
        args.result.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return
    repository = github.require_str(result, "repository", "result")
    issue = github.require_int(result, "issue", "result")
    verdict = review_verdict(result)
    suffix = f" review={review_token(result)}" if verdict else ""
    checked = checks_token(result)
    review = result.get("review")
    review_head = (
        cast("dict[str, Any]", review).get("commit_id")
        if isinstance(review, dict)
        else None
    )
    if (
        result.get("verdict") == "abstain"
        and verdict in ("pending", "failed")
        and isinstance(review_head, str)
        and github.SHA_RE.fullmatch(review_head)
    ):
        suffix += f" review-head={review_head}"
        checked = checked or result.get("selected_checks_token")
    merge = merge_token(result)
    if merge is not None:
        suffix += f" mergeable={merge}"
    if isinstance(checked, str):
        suffix += f" checks={checked}"
    suffix += late_notice.marker_field(result)
    if comments.round_of(result):
        suffix += f" round={comments.round_of(result)}"
    pull_number = result.get("pull_number")
    if type(pull_number) is int and pull_number > 0:
        suffix += f" pr={pull_number}"
    collected = result.get("collected_at")
    if isinstance(collected, str) and collected:
        suffix += f" since={collected}"
    pending = result.get("pending")
    if isinstance(pending, str) and pending and " " not in pending:
        suffix += f" pending={pending}"
    carried = comments.carried_id(result)
    if carried is not None:
        suffix += f" handback={carried}"
    handback = comments.handback_id(result)
    if handback is not None:
        suffix += f" antagonistic={handback}"
    if comments.superseded(result):
        suffix += " stale=1"
    suffix += grants.footer_field(getattr(args, "run_parameters", ""), result)
    marker = f"<!-- code-monkey {args.run_url} {result.get('verdict')}{suffix} -->"
    bot_login = str(result.get("bot_login") or "")

    def landed() -> dict[str, Any] | None:
        since = args.since if bot_login else ""
        url = comments.posted(
            repository, issue, marker, since, bot_login, run_url=args.run_url
        )
        return None if url is None else {"html_url": url}

    def write() -> dict[str, Any]:
        endpoint = f"repos/{repository}/issues/{issue}/comments"
        return github.api_write("POST", endpoint, {"body": f"{body}\n\n{marker}"})

    earlier = landed()
    if earlier is not None:
        print("outcome already commented")
        result["comment_url"] = earlier["html_url"]
    else:
        with recovery.recording(cast("list[str]", result.setdefault("warnings", []))):
            data = recovery.recover(
                write, landed, repeat_safe=False, label="issue comment"
            )
        result["comment_url"] = data.get("html_url")
    args.result.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
