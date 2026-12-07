# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fetch the proposal its own author job vouched for, bounded as it expands.

A proposal's name, producer run and upload digest prove the run, never
the job: every author job holds the run's Actions runtime token and
can upload an artifact of any name. So a proposal counts only when
the latest-attempt author job of its own matrix key, in its own call
of the workflow, vouches for it: that job's check run, whose annotations only its own workflow
commands write since no job holds ``checks: write``, carries exactly
one ``monkey-proposal-vouch`` notice naming the artifact, its id and
its digest. The run's one live artifact of that name must carry that
id and digest, and the downloaded zip must hash to it before anything
is extracted.

The bounded mechanics live in the shared ``artifact_fetch``: refuse a
zip that exceeds the sum of the permitted file caps, stream it to
disk under that limit, and extract the permitted files alone, each
read with a hard stop. This module holds the proposal's cap table,
``PROPOSAL_FILES``: the three files the publisher takes from an
author session and the cap on each.

Exit status: 0 accepted, with ``artifact_id=<id>`` on stdout; 3 no
such artifact; 4 artifact refused, naming the check that failed.
Anything else is an operational failure.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import artifact_fetch
import bot_github as github
import overlap_evidence as evidence
from artifact_fetch import NOT_FOUND, REFUSED, Missing, Refused

__all__ = ["NOT_FOUND", "PROPOSAL_FILES", "REFUSED", "Missing", "Refused", "main"]

MAX_MANIFEST_BYTES = 1024 * 1024
MAX_BUNDLE_BYTES = 32 * 1024 * 1024
MAX_USAGE_BYTES = 1024 * 1024

# (name, byte cap, required)
PROPOSAL_FILES: artifact_fetch.Profile = (
    ("manifest.json", MAX_MANIFEST_BYTES, True),
    ("changes.bundle", MAX_BUNDLE_BYTES, False),
    ("usage.json", MAX_USAGE_BYTES, False),
)

# The notice the author job prints once it has uploaded its proposal.
VOUCH_TITLE = "monkey-proposal-vouch"
VOUCH_RE = re.compile(
    r"(monkey-proposal-[0-9]+-[0-9]+-[0-9a-f]{32}-[A-Za-z0-9_.-]+)"
    r" ([0-9]+) sha256:([0-9a-f]{64})"
)
CHUNK = 1024 * 1024


def is_author_job(job: dict[str, Any], key: str, namespace: str) -> bool:
    """Whether the job is this key's author job in this call of the workflow.

    Keys omit the owner, so two calls in one run can share a key; the
    select job's namespace, in the job's name, tells them apart. A
    caller prefixes the name with its own job's.
    """
    name = job.get("name")
    author = f"Author ({key}, {namespace})"
    return isinstance(name, str) and (name == author or name.endswith(f" / {author}"))


def listed(repository: str, run_id: str, name: str) -> dict[str, Any]:
    """The run's one live artifact of this name, from every listing page."""
    entries = evidence.pages_of(
        f"repos/{repository}/actions/runs/{run_id}/artifacts"
        f"?name={quote(name, safe='')}&per_page=100",
        "artifacts",
    )
    live = [
        cast("dict[str, Any]", entry)
        for entry in entries
        if isinstance(entry, dict)
        and cast("dict[str, Any]", entry).get("name") == name
        and not cast("dict[str, Any]", entry).get("expired")
    ]
    if not live:
        raise Missing(f"no artifact named {name}")
    if len(live) > 1:
        raise Refused(f"{len(live)} artifacts named {name}")
    return live[0]


def vouch(
    repository: str, run_id: str, name: str, key: str, namespace: str
) -> tuple[int, str]:
    """The artifact id and digest this key's author job vouched for under ``name``.

    Only the run's latest-attempt jobs named for this key and namespace
    count, whatever any other job's annotations claim. A malformed
    vouch, or anything but exactly one vouch naming ``name``, is a
    refusal.
    """
    jobs = evidence.pages_of(
        f"repos/{repository}/actions/runs/{run_id}/jobs?filter=latest&per_page=100",
        "jobs",
    )
    authors = [
        cast("dict[str, Any]", job)
        for job in jobs
        if isinstance(job, dict)
        and is_author_job(cast("dict[str, Any]", job), key, namespace)
    ]
    if not authors:
        raise Refused(
            f"vouch: the run's latest attempt has no author job for {key}"
            f" in {namespace}"
        )
    claims: list[re.Match[str]] = []
    for job in authors:
        for note in evidence.annotations_of(repository, job, role="author job"):
            if (
                note.get("title") != VOUCH_TITLE
                or note.get("annotation_level") != "notice"
            ):
                continue
            match = VOUCH_RE.fullmatch(str(note.get("message", "")))
            if match is None:
                raise Refused(
                    f"vouch: author job {job.get('id')} vouches in a malformed notice"
                )
            if match.group(1) == name:
                claims.append(match)
    if len(claims) != 1:
        raise Refused(
            f"vouch: the author jobs for {key} vouch for {name}"
            f" {len(claims)} times rather than once"
        )
    return int(claims[0].group(2)), claims[0].group(3)


def sha256_of(path: Path) -> str:
    """The hex SHA-256 of a file, read in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(
    repository: str, run_id: str, name: str, key: str, namespace: str, output: Path
) -> tuple[int, list[str]]:
    """Find, vouch for, bound, download, verify and extract one proposal.

    Returns the artifact ID, which names the author session that
    produced it, and the files extracted.
    """
    entry = listed(repository, run_id, name)
    artifact_id = github.require_int(entry, "id", "artifact")
    vouched_id, digest = vouch(repository, run_id, name, key, namespace)
    if artifact_id != vouched_id:
        raise Refused(
            f"id: artifact {artifact_id} is not the vouched artifact {vouched_id}"
        )
    if entry.get("digest") != f"sha256:{digest}":
        raise Refused(f"digest: artifact {artifact_id} lists another digest")
    limit = artifact_fetch.zip_limit(PROPOSAL_FILES)
    size = artifact_fetch.artifact_size(entry)
    if size > limit:
        raise Refused(f"artifact zip is {size} bytes, over {limit}")
    with tempfile.TemporaryDirectory() as holder:
        archive = Path(holder) / "proposal.zip"
        artifact_fetch.download(repository, artifact_id, archive, limit)
        if sha256_of(archive) != digest:
            raise Refused(f"digest: artifact {artifact_id} does not match its vouch")
        return artifact_id, artifact_fetch.extract(archive, output, PROPOSAL_FILES)


def main(argv: list[str] | None = None) -> None:
    """Fetch the proposal; the exit status says what happened."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        artifact_id, copied = fetch(
            args.repository,
            args.run_id,
            args.name,
            args.key,
            args.namespace,
            args.output,
        )
    except Missing as exc:
        print(f"proposal: {exc}", file=sys.stderr)
        raise SystemExit(NOT_FOUND) from exc
    except Refused as exc:
        print(f"proposal refused: {exc}", file=sys.stderr)
        raise SystemExit(REFUSED) from exc
    except (OSError, subprocess.SubprocessError, github.GitHubError) as exc:
        parser.exit(1, f"proposal fetch: {github.safe_message(exc)}\n")
    print(f"accepted: {', '.join(copied)}", file=sys.stderr)
    # Stdout is the step's output file: each upload gets a new ID, so
    # the report can tell a rerun author session from a publish retry.
    print(f"artifact_id={artifact_id}")


if __name__ == "__main__":
    main()
