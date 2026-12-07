# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""The proposal profile over the shared bounded artifact fetch.

The download and extraction mechanics are covered by
``test_artifact_fetch``; these tests pin the proposal's cap table and
the command-line contract the publish job relies on.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

fetcher = import_module("proposal_fetch")
artifacts = import_module("artifact_fetch")
github = import_module("bot_github")

MANIFEST = b'{"schema": 1, "outcome": "abstain", "reason": "no"}\n'
ARGS = [
    "--repository", "o/r", "--run-id", "1", "--name", "p", "--key", "k",
    "--namespace", "n", "--output", "x",
]  # fmt: skip
UUID = "0123456789abcdef0123456789abcdef"
KEY = "org-alpha-3"
NAMESPACE = f"100-1-{UUID}"
NAME = f"monkey-proposal-{NAMESPACE}-{KEY}"
AUTHOR = f"Author ({KEY}, {NAMESPACE})"


def make_zip(entries: dict[str, bytes], path: Path) -> Path:
    """Write a deflated zip of the given entries."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, content in entries.items():
            bundle.writestr(name, content)
    return path


class ProfileTest(unittest.TestCase):
    """``PROPOSAL_FILES`` names what the publisher takes from a proposal."""

    def setUp(self) -> None:
        """A scratch directory for archives and output."""
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.output = self.root / "accepted"

    def test_cap_table(self) -> None:
        """The manifest is required; the bundle and usage are optional."""
        self.assertEqual(
            fetcher.PROPOSAL_FILES,
            (
                ("manifest.json", 1024 * 1024, True),
                ("changes.bundle", 32 * 1024 * 1024, False),
                ("usage.json", 1024 * 1024, False),
            ),
        )

    def test_permitted_files_only(self) -> None:
        """Other entries are ignored and never written."""
        archive = make_zip(
            {"manifest.json": MANIFEST, "usage.json": b"{}", "evil.py": b"x"},
            self.root / "a.zip",
        )
        copied = artifacts.extract(archive, self.output, fetcher.PROPOSAL_FILES)
        self.assertEqual(copied, ["manifest.json", "usage.json"])
        self.assertEqual((self.output / "manifest.json").read_bytes(), MANIFEST)
        self.assertFalse((self.output / "evil.py").exists())

    def test_manifest_required(self) -> None:
        """A proposal without a manifest is refused."""
        archive = make_zip({"usage.json": b"{}"}, self.root / "a.zip")
        with self.assertRaisesRegex(fetcher.Refused, "lacks manifest.json"):
            artifacts.extract(archive, self.output, fetcher.PROPOSAL_FILES)

    def test_oversized_manifest_refused(self) -> None:
        """A manifest past its cap is refused."""
        big = b"0" * (fetcher.MAX_MANIFEST_BYTES + 1)
        archive = make_zip({"manifest.json": big}, self.root / "a.zip")
        with self.assertRaisesRegex(fetcher.Refused, "exceeds its cap"):
            artifacts.extract(archive, self.output, fetcher.PROPOSAL_FILES)


def zipped(entries: dict[str, bytes]) -> bytes:
    """The zip upload-artifact would have stored."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, content in entries.items():
            bundle.writestr(name, content)
    return buffer.getvalue()


def vouch_note(message: str) -> dict[str, Any]:
    """A proposal vouch notice as the author job's check run carries it."""
    return {
        "title": "monkey-proposal-vouch",
        "annotation_level": "notice",
        "message": message,
    }


class Recorded:
    """Recorded API replies for one run: its artifacts, jobs and annotations."""

    def __init__(self) -> None:
        """One proposal, uploaded and vouched for by its own author job."""
        self.zip = zipped({"manifest.json": MANIFEST})
        self.digest = hashlib.sha256(self.zip).hexdigest()
        self.artifacts: list[dict[str, Any]] = [
            {
                "id": 42,
                "name": NAME,
                "expired": False,
                "size_in_bytes": len(self.zip),
                "digest": f"sha256:{self.digest}",
            }
        ]
        self.jobs: list[dict[str, Any]] = []
        self.notes: dict[int, list[dict[str, Any]]] = {}
        self.job(AUTHOR, vouch_note(f"{NAME} 42 sha256:{self.digest}"))

    def job(self, name: str, *notes: dict[str, Any]) -> None:
        """Record a latest-attempt job and the annotations on its check run."""
        job_id = 9000 + len(self.jobs)
        self.jobs.append(
            {
                "id": job_id,
                "name": name,
                "check_run_url": f"https://api.github.com/repos/o/r/check-runs/{job_id}",
            }
        )
        self.notes[job_id] = list(notes)

    def reply(self, args: list[str], **_: Any) -> str:
        """Answer one ``gh api`` read from the recording."""
        endpoint = args[1]
        if endpoint.startswith("repos/o/r/actions/runs/1/artifacts?"):
            return json.dumps([{"artifacts": self.artifacts}])
        if endpoint.startswith("repos/o/r/actions/runs/1/jobs?filter=latest&"):
            return json.dumps([{"jobs": self.jobs}])
        if endpoint.startswith("repos/o/r/check-runs/"):
            job_id = int(endpoint.split("/")[4])
            return json.dumps([self.notes[job_id]])
        raise AssertionError(f"unexpected endpoint {endpoint}")

    def download(self, _repo: str, artifact_id: int, target: Path, _limit: int) -> None:
        """Write the stored zip, as the bounded download would."""
        self.downloaded = artifact_id
        target.write_bytes(self.zip)


class VouchTest(unittest.TestCase):
    """A proposal counts only when its own key's author job vouches for it."""

    def setUp(self) -> None:
        """Recorded replies stand in for gh and the artifact download."""
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.output = Path(holder.name) / "accepted"
        self.api = Recorded()
        patch.object(github, "run_gh", side_effect=self.api.reply).start()
        patch.object(artifacts, "download", side_effect=self.api.download).start()
        self.addCleanup(patch.stopall)

    def fetch(self) -> tuple[int, list[str]]:
        """Fetch this key's proposal from the recorded run."""
        return fetcher.fetch("o/r", "1", NAME, KEY, NAMESPACE, self.output)

    def refused(self, reason: str) -> None:
        """Assert the fetch is refused, naming ``reason``, and extracts nothing."""
        with self.assertRaisesRegex(fetcher.Refused, reason):
            self.fetch()
        self.assertFalse(self.output.exists())

    def test_accepted_when_the_keys_own_job_vouches(self) -> None:
        """The key's author job vouches for the one listed artifact."""
        self.assertEqual(self.fetch(), (42, ["manifest.json"]))
        self.assertEqual((self.output / "manifest.json").read_bytes(), MANIFEST)

    def test_caller_prefixed_job_name_is_accepted(self) -> None:
        """A caller's job prefixes the reusable workflow's job names."""
        self.api.jobs[0]["name"] = f"Code Monkey / {AUTHOR}"
        self.assertEqual(self.fetch(), (42, ["manifest.json"]))

    def test_vouch_from_another_call_of_the_workflow_is_refused(self) -> None:
        """Another call's author job with the same key cannot vouch here.

        Keys omit the owner, so two calls of the workflow in one run can
        share one; the namespace in the job's name tells them apart.
        """
        other = "100-1-" + "f" * 32
        self.api.jobs[0]["name"] = f"Leg B / Author ({KEY}, {other})"
        self.refused(f"no author job for {KEY} in {NAMESPACE}")
        self.api.job(f"Leg B / Author ({KEY})")
        self.refused(f"no author job for {KEY} in {NAMESPACE}")
        self.api.job(f"Leg A / {AUTHOR}")
        self.refused("vouch for .* 0 times rather than once")

    def test_vouch_on_another_keys_job_is_refused(self) -> None:
        """Another entry's author job cannot vouch for this key's proposal."""
        self.api.jobs[0]["name"] = f"Author (org-beta-4, {NAMESPACE})"
        self.api.job(f"Not {AUTHOR}")
        self.refused("no author job for org-alpha-3")
        self.api.job(AUTHOR)
        self.refused("vouch for .* 0 times rather than once")

    def test_no_vouch_is_refused(self) -> None:
        """An author job that printed no vouch vouches for nothing."""
        self.api.notes[self.api.jobs[0]["id"]] = []
        self.refused("0 times rather than once")

    def test_two_vouches_are_refused(self) -> None:
        """Two vouches for the name, even on the key's own job, are refused."""
        notes = self.api.notes[self.api.jobs[0]["id"]]
        notes.append(dict(notes[0]))
        self.refused("2 times rather than once")

    def test_malformed_vouch_is_refused(self) -> None:
        """A vouch notice that does not parse is a refusal."""
        notes = self.api.notes[self.api.jobs[0]["id"]]
        notes.append(vouch_note(f"{NAME} 42"))
        self.refused("malformed notice")

    def test_listed_id_must_match_the_vouch(self) -> None:
        """A look-alike under the name, with another id, is refused."""
        self.api.artifacts[0]["id"] = 43
        self.refused("artifact 43 is not the vouched artifact 42")

    def test_listed_digest_must_match_the_vouch(self) -> None:
        """The listing's digest must equal the vouched one."""
        self.api.artifacts[0]["digest"] = "sha256:" + "0" * 64
        self.refused("lists another digest")

    def test_downloaded_bytes_must_match_the_vouch(self) -> None:
        """Bytes that differ from the vouched digest are never extracted."""
        self.api.zip = zipped({"manifest.json": b"{}"})
        self.refused("does not match its vouch")

    def test_no_artifact_is_missing(self) -> None:
        """No artifact of the name exits 3, whatever is vouched."""
        self.api.artifacts = []
        with self.assertRaisesRegex(fetcher.Missing, "no artifact named"):
            self.fetch()
        with (
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            fetcher.main(
                ["--repository", "o/r", "--run-id", "1", "--name", NAME]
                + ["--key", KEY, "--namespace", NAMESPACE]
                + ["--output", str(self.output)]
            )
        self.assertEqual(raised.exception.code, fetcher.NOT_FOUND)


class MainTest(unittest.TestCase):
    """Exit codes tell the workflow what happened."""

    def run_main(self, error: Exception) -> int:
        """Run main with fetch raising ``error``; return the exit code."""
        with (
            patch.object(fetcher, "fetch", side_effect=error),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            fetcher.main(ARGS)
        return int(raised.exception.code or 0)

    def test_exit_codes(self) -> None:
        """Missing is 3, refused is 4, an operational fault is 1."""
        self.assertEqual(self.run_main(fetcher.Missing("gone")), 3)
        self.assertEqual(self.run_main(fetcher.Refused("big")), 4)
        self.assertEqual(self.run_main(github.GitHubError("boom")), 1)
        self.assertEqual(self.run_main(subprocess.TimeoutExpired("gh", 1)), 1)

    def test_exceptions_are_the_shared_ones(self) -> None:
        """What the shared fetch raises is what the wrapper catches."""
        self.assertIs(fetcher.Missing, artifacts.Missing)
        self.assertIs(fetcher.Refused, artifacts.Refused)

    def test_success_writes_the_artifact_id_as_a_step_output(self) -> None:
        """Stdout carries only the step output; the file list goes to stderr."""
        out = io.StringIO()
        with (
            patch.object(fetcher, "fetch", return_value=(5, ["manifest.json"])),
            redirect_stdout(out),
            redirect_stderr(io.StringIO()),
        ):
            fetcher.main(ARGS)
        self.assertEqual(out.getvalue(), "artifact_id=5\n")


if __name__ == "__main__":
    unittest.main()
