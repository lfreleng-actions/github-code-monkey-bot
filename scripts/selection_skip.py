# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The exception a revision read raises when a pull request cannot be revised.

A leaf module, so the reads behind a revision entry can raise it
without importing the selector; ``revision_select`` re-exports it.
"""

from __future__ import annotations


class Skip(Exception):
    """The pull request cannot be revised; the message says why.

    ``counter`` is the skip counter the recording site increments.
    """

    def __init__(self, reason: str, counter: str = "revision") -> None:
        """Carry the reason as the message, and the counter beside it."""
        super().__init__(reason)
        self.counter = counter
