# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Message text the publisher's trailer split must not read as body.

``proposal_policy`` calls these before it checks a commit message: a
conflict comment git leaves at the end, and ``*-by`` lines the split
could not reach, are neither body text nor something to publish.
"""

from __future__ import annotations

import re

# A trailer whose key ends in -by (Signed-off-by, Co-authored-by,
# Reviewed-by and the like) makes a claim about a person.
IDENTITY_TRAILER_RE = re.compile(r"^[A-Za-z][A-Za-z-]*-by:", re.I)


def strip_conflict_comment(lines: list[str]) -> list[str]:
    """Drop the ``# Conflicts:`` block git leaves at the end of a message.

    git appends it when a stopped rebase or cherry-pick is concluded
    without an editor. Only a block that ends the message goes; a
    ``#`` line anywhere else is the author's text.
    """
    end = len(lines)
    while end and not lines[end - 1].strip():
        end -= 1
    start = end
    while start > 1 and lines[start - 1].startswith("#\t"):
        start -= 1
    if start == end or start < 2 or lines[start - 1].rstrip() != "# Conflicts:":
        return lines
    kept = lines[: start - 1]
    # Keep the first line even when blank, so the headline check rejects it.
    while len(kept) > 1 and not kept[-1].strip():
        kept.pop()
    return kept


def drop_identity_lines(body: list[str]) -> list[str]:
    """Remove every ``*-by`` line the trailer split left in the body.

    Such a line is a trailer the split could not reach, whatever
    follows it: never body text, so neither the wrap rule nor the
    composed message sees it. A blank run that a removed line sat in
    or beside collapses to one blank, those before it included; any
    other run stays. None is left at either end.
    """
    kept: list[str] = []
    blanks: list[str] = []
    joined = False
    for line in body:
        if IDENTITY_TRAILER_RE.match(line):
            joined = True
        elif not line.strip():
            blanks.append(line)
        else:
            if kept:
                kept.extend(blanks[:1] if joined else blanks)
            kept.append(line)
            blanks = []
            joined = False
    return kept
