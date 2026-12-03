# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""A pull request's antagonistic review grant (DESIGN.md section 20.1).

The review bot allows a pull request three antagonistic reviews by
default. An operator's ``antagonistic_rounds`` dispatch input grants a
named pull request more: ``N`` more than it has had, ``0`` for no cap,
``default`` to remove a grant, or empty to keep the one its latest
round footer records. The selection resolves the input to a total, so
"two more" does not grow on every later round; the footer's
``params=`` token records it as ``acap``, every later round reads it
back, and each review request passes it to the review bot as
``max_rounds`` (DESIGN.md section 20.5).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

import run_parameters

# The ceiling over every segment, whatever a run's cap, for a pull
# request without a grant: the first publication's ten and ten for each
# of the review bot's five antagonistic rounds. Footer history that
# goes wrong still ends the loop here. Read it through ``ceiling``.
MAX_TOTAL_ROUNDS = 60
# Rounds the ceiling allows per antagonistic review a grant allows:
# the default rounds per segment.
ROUNDS_PER_REVIEW = 10
# The largest antagonistic review total a grant records.
MAX_GRANT = 999
# The dispatch input: empty, ``0``, ``default`` or 1-99, no leading zero.
INPUT = re.compile(r"(?:0|default|[1-9][0-9]?)?")
DEFAULT = "default"
# The fields a selection entry, a check and a result carry: the total
# the review bot may post (``0``: no cap; None: no grant) and the
# antagonistic reviews the pull request had when the round was selected.
CAP_FIELD = "antagonistic_cap"
POSTED_FIELD = "antagonistic_posted"
# The footer's grant a dispatch removes or replaces: the selector and
# the publisher's checks hold that round to the ceiling it allowed, so
# the round runs and its footer records the change.
REVOKED_FIELD = "antagonistic_revoked"
# A change the segment cap or the stale guard skips, in its reason.
UNRECORDED = (
    "the antagonistic review grant it removes or replaces stays recorded"
    " until a round runs here; the no-agent label on the issue stops the"
    " pull request"
)


class GrantError(ValueError):
    """The input or the grant it resolves to is out of range."""


def check_input(value: str) -> str:
    """The ``antagonistic_rounds`` input, or raise ``GrantError``."""
    if not INPUT.fullmatch(value):
        raise GrantError(
            f"antagonistic_rounds must be empty, 0, default or 1-99, got {ascii(value)}"
        )
    return value


def footer_grant(token: str | None) -> int | None:
    """The grant the latest footer's token records, or None.

    A token that fails its check grants nothing, with a warning: the
    pull request falls back to the review bot's default.
    """
    if not token:
        return None
    try:
        return run_parameters.grant_of(token)
    except run_parameters.ParameterError as exc:
        print(f"::warning::antagonistic review grant not read: {exc}")
        return None


def resolve(
    value: str, token: str | None, count: Callable[[], int]
) -> tuple[int | None, int | None]:
    """The grant and the reviews posted so far, from the input and the footer.

    ``value`` is the checked input, ``token`` the latest footer's
    ``params=`` token and ``count`` the read of the antagonistic
    reviews the pull request has had, called only when there is a
    grant. ``N`` grants that count plus ``N`` in all; ``0`` no cap;
    ``default`` none; empty the footer's. A total past
    ``MAX_GRANT`` raises ``GrantError``.
    """
    if value == DEFAULT:
        return None, None
    if not value:
        kept = footer_grant(token)
        return (None, None) if kept is None else (kept, count())
    posted = count()
    grant = 0 if value == "0" else posted + int(value)
    if grant > MAX_GRANT:
        raise GrantError(f"antagonistic review grant of {grant} is above {MAX_GRANT}")
    return grant, posted


def revoked(value: str, token: str | None, grant: int | None) -> int | None:
    """The footer's grant a non-empty input removes or replaces, or None.

    ``grant`` is the one the input resolves to. Only a footer records
    the change, so the round that writes it must not be skipped by a
    lower ceiling the change brings (``default``, or a smaller total);
    otherwise a later round with empty input would read the old grant
    back. An input that keeps the footer's grant replaces nothing.
    """
    if not value:
        return None
    kept = footer_grant(token)
    return None if kept == grant else kept


def grant_of(record: Mapping[str, Any], field: str = CAP_FIELD) -> int | None:
    """The grant a selection entry, check or result records, or None.

    Anything but an integer from 0 to ``MAX_GRANT`` is no grant.
    """
    value = record.get(field)
    if type(value) is int and 0 <= value <= MAX_GRANT:
        return value
    return None


def revoked_of(record: Mapping[str, Any]) -> int | None:
    """The grant a selection entry removes or replaces (``revoked``), or None."""
    return grant_of(record, REVOKED_FIELD)


def footer_field(token: str, record: Mapping[str, Any]) -> str:
    """The outcome footer's ``params=`` field, carrying the record's grant."""
    return run_parameters.footer_field(token, grant_of(record))


def posted_of(record: Mapping[str, Any]) -> int | None:
    """The antagonistic reviews posted that a record counts, or None."""
    value = record.get(POSTED_FIELD)
    return value if type(value) is int and value >= 0 else None


def ceiling(grant: int | None = None, posted: int | None = None) -> int:
    """The rounds a pull request may have in all, whatever its segments.

    ``grant`` is the antagonistic reviews the pull request may have in
    all (``0``: no cap; None: no grant) and ``posted`` those it has had.
    Without a grant the ceiling is sixty. A total ``T`` allows a segment
    per review and the first publication's; no cap allows one more
    segment than the reviews posted so far, so each review the review
    bot posts opens room for the next, and footer history that goes
    wrong is still bounded by reviews that exist (DESIGN.md 20.1).
    Every reader of the ceiling asks here.
    """
    if type(grant) is not int or not 0 <= grant <= MAX_GRANT:
        return MAX_TOTAL_ROUNDS
    if grant == 0:
        seen = posted if type(posted) is int and posted > 0 else 0
        return max(MAX_TOTAL_ROUNDS, ROUNDS_PER_REVIEW * (seen + 2))
    return max(MAX_TOTAL_ROUNDS, ROUNDS_PER_REVIEW * (grant + 1))


def ceiling_of(record: Mapping[str, Any]) -> int:
    """The rounds in all a record's pull request may have (``ceiling``)."""
    return ceiling(grant_of(record), posted_of(record))


def selection_ceiling(record: Mapping[str, Any]) -> int:
    """The ceiling a selection entry's round runs under.

    ``ceiling_of``, or the one the grant it removes or replaces allowed
    when that is higher: the round that records the change runs where
    the old grant let it. Its result carries the new grant alone, so
    every later round has the new ceiling and nothing reads the old
    grant back.
    """
    removed = revoked_of(record)
    kept = ceiling_of(record)
    return kept if removed is None else max(kept, ceiling(removed, posted_of(record)))


def allowed_text(record: Mapping[str, Any]) -> str:
    """The grant in words, or nothing when the record has none.

    ``Antagonistic reviews allowed: 5 in all (3 so far)`` or
    ``Antagonistic reviews allowed: no cap``.
    """
    grant = grant_of(record)
    if grant is None:
        return ""
    if grant == 0:
        return "Antagonistic reviews allowed: no cap"
    posted = posted_of(record)
    so_far = f" ({posted} so far)" if posted is not None else ""
    return f"Antagonistic reviews allowed: {grant} in all{so_far}"
