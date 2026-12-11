# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Render a task's issue number and check an author manifest's identity.

Both operations read local files only. The check is advice to the author;
the publisher independently validates the proposal against its selection.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, cast

MARKER = '"__CODE_MONKEY_ISSUE_NUMBER__"'
SHA = re.compile(r"[0-9a-f]{40}")


def read_object(path: Path) -> dict[str, Any]:
    """Read a JSON object without printing its content on failure."""
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("input must be a JSON object")
    return cast("dict[str, Any]", value)


def expected_identity(
    packet: dict[str, Any],
) -> tuple[dict[str, object], tuple[str, ...]]:
    """Validate the packet identity and return its permitted manifest values."""
    number = packet.get("number")
    if type(number) is not int or number <= 0:
        raise ValueError("packet number must be a positive integer")
    expected: dict[str, object] = {"issue": number}
    for field in ("repository", "branch"):
        value = packet.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"packet {field} must be a non-empty string")
        expected[field] = value
    task = packet.get("task", "issue")
    if task not in ("issue", "revise"):
        raise ValueError("packet task must be issue or revise")
    fields = ("base_sha", "rebase_sha") if task == "revise" else ("base_sha",)
    bases: list[str] = []
    for field in fields:
        value = packet.get(field)
        if not isinstance(value, str) or not SHA.fullmatch(value):
            raise ValueError(f"packet {field} must be a commit SHA")
        bases.append(value)
    return expected, tuple(bases)


def render(packet: dict[str, Any], template: str) -> str:
    """Replace the one identity marker with the packet's integer issue number."""
    expected, _ = expected_identity(packet)
    if template.count(MARKER) != 1:
        raise ValueError("prompt must contain exactly one issue-number marker")
    return template.replace(MARKER, str(expected["issue"]))


def mismatches(packet: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    """Return identity fields that disagree, rejecting numeric coercion."""
    expected, bases = expected_identity(packet)
    wrong = [
        field
        for field, value in expected.items()
        if type(manifest.get(field)) is not type(value) or manifest.get(field) != value
    ]
    if manifest.get("base_sha") not in bases:
        wrong.append("base_sha")
    return wrong


def main(argv: list[str] | None = None) -> int:
    """Render/check local inputs; return 0, mismatch 1, or input error 2."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("render", "check"))
    parser.add_argument("packet", type=Path)
    parser.add_argument("document", type=Path)
    args = parser.parse_args(argv)
    try:
        packet = read_object(args.packet)
        if args.mode == "render":
            template = args.document.read_bytes().decode("utf-8")
            result = render(packet, template)
        else:
            wrong = mismatches(packet, read_object(args.document))
            if wrong:
                print("manifest identity mismatch: " + ", ".join(wrong))
                return 1
            result = "Manifest identity matches the issue packet.\n"
    except (OSError, ValueError) as exc:
        print(f"manifest_identity: cannot run: {exc}", file=sys.stderr)
        return 2
    print(result, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
