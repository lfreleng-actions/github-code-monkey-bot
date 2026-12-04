# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Pure proposal rules: paths, modes, messages, trailers and PR text."""

from __future__ import annotations

import json
import sys
import unittest
from importlib import import_module
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
policy = import_module("proposal_policy")
model = import_module("proposal_model")

IDENTITY = policy.Identity(
    coauthor="Claude <noreply@anthropic.com>",
    bot_login="code-monkey[bot]",
    bot_email="1+code-monkey[bot]@users.noreply.github.com",
)
SIGN_OFF = (
    "Signed-off-by: code-monkey[bot] <1+code-monkey[bot]@users.noreply.github.com>"
)
COAUTHOR = "Co-authored-by: Claude <noreply@anthropic.com>"


class ParseTitleLimitTest(unittest.TestCase):
    """``parse_title_limit`` reads the gitlint section or falls back."""

    def test_default_without_file(self) -> None:
        """No .gitlint means the organisation default."""
        self.assertEqual(policy.parse_title_limit(None), policy.DEFAULT_TITLE_LIMIT)
        self.assertEqual(policy.parse_title_limit(""), 50)

    def test_reads_section(self) -> None:
        """The value under ``[title-max-length]`` wins, whitespace tolerated."""
        text = "[general]\nverbosity=3\n\n[title-max-length]\n  line-length = 72 \n"
        self.assertEqual(policy.parse_title_limit(text), 72)

    def test_unrelated_section_ignored(self) -> None:
        """A ``line-length`` under another section does not count."""
        text = "[body-max-line-length]\nline-length=100\n"
        self.assertEqual(policy.parse_title_limit(text), 50)

    def test_non_numeric_ignored(self) -> None:
        """A non-integer value falls back to the default."""
        text = "[title-max-length]\nline-length=lots\n"
        self.assertEqual(policy.parse_title_limit(text), 50)


class SafePathTest(unittest.TestCase):
    """``safe_path`` keeps changes inside the tree and out of .git."""

    def test_rejects(self) -> None:
        """Escapes, absolute paths, git metadata and odd separators fail."""
        for bad in (
            "",
            "/abs",
            "a/../b",
            "../x",
            ".git/config",
            "a/.git/hooks",
            "a//b",
            "a\\b",
            "./x",
            "a/",
            "a\0b",
        ):
            with self.subTest(bad=bad):
                self.assertFalse(policy.safe_path(bad))

    def test_accepts(self) -> None:
        """Ordinary nested paths, including dot-directories, pass."""
        for good in ("src/x.py", ".github/workflows/ci.yaml", "a.b", ".gitignore"):
            with self.subTest(good=good):
                self.assertTrue(policy.safe_path(good))


PROTECTED_NAMES = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "copilot-instructions.md",
    "SKILL.md",
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
    "CODEOWNERS",
    "REUSE.toml",
    ".gitlint",
)
PROTECTED_ROOT_FILES = (
    "SECURITY.md",
    ".pre-commit-config.yaml",
    ".zizmor.yml",
    ".zizmor.yaml",
    ".enable-sudo-and-containers",
)
ZIZMOR_CONFIG_NAMES = ("zizmor.yml", "zizmor.yaml")
PROTECTED_DIRS = (
    ".copilot",
    ".claude",
    ".cursor",
    ".agents",
    ".windsurf",
    ".clinerules",
    ".gemini",
    ".codex",
    ".aislop",
)
PROTECTED_GITHUB_DIRS = ("instructions", "prompts", "agents", "skills", "copilot")


def cased(path: str) -> tuple[str, str]:
    """The path in upper and in lower case."""
    return path.upper(), path.lower()


class ProtectedTest(unittest.TestCase):
    """``protected`` names the files the agent must not touch."""

    def assert_protected(self, paths: list[str]) -> None:
        """Every path is protected."""
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(policy.protected(path))

    def test_root_paths(self) -> None:
        """The original root names and licence paths stay protected."""
        self.assert_protected(
            [
                "AGENTS.md",
                "REUSE.toml",
                ".gitlint",
                "LICENSE",
                "LICENSE.txt",
                "LICENSES/Apache-2.0.txt",
            ]
        )

    def test_names_at_any_depth(self) -> None:
        """Instruction and gate file names, root or nested, either case."""
        paths: list[str] = []
        for name in PROTECTED_NAMES:
            for path in (name, f"docs/{name}", f"a/b/{name}"):
                paths += [path, *cased(path)]
        self.assert_protected(paths)

    def test_root_files(self) -> None:
        """Security policy and hook configuration at the root, either case."""
        paths: list[str] = []
        for name in PROTECTED_ROOT_FILES:
            paths += [name, *cased(name)]
        self.assert_protected(paths)

    def test_sudo_marker_is_a_protected_root_file(self) -> None:
        """The sudo and container switch is protected at the root alone (#189)."""
        name = ".enable-sudo-and-containers"
        self.assert_protected([name, *cased(name)])
        for path in (f"docs/{name}", f"a/b/{name}"):
            with self.subTest(path=path):
                self.assertFalse(policy.protected(path))

    def test_zizmor_configuration(self) -> None:
        """The names zizmor reads, at the root or under .github/ (#207)."""
        paths: list[str] = []
        for name in ZIZMOR_CONFIG_NAMES:
            for path in (name, f".github/{name}"):
                paths += [path, *cased(path)]
        self.assert_protected(paths)

    def test_zizmor_names_elsewhere(self) -> None:
        """A zizmor name outside the discovery paths stays editable (#207)."""
        for path in (
            "docs/zizmor.yml",
            "a/.github/zizmor.yml",
            ".github/workflows/zizmor.yaml",
        ):
            with self.subTest(path=path):
                self.assertFalse(policy.protected(path))

    def test_licences_at_any_depth(self) -> None:
        """Licence files and the LICENSES directory, root or nested."""
        self.assert_protected(
            [
                "LICENCE",
                "LICENSE-MIT",
                "docs/LICENSE",
                "vendor/lib/LICENCE.md",
                "docs/LICENSE-notes.md",
                "vendor/LICENSES/MIT.txt",
            ]
        )

    def test_directories_at_any_depth(self) -> None:
        """Agent configuration directories, root or nested, either case."""
        paths: list[str] = []
        for directory in PROTECTED_DIRS:
            for path in (f"{directory}/settings.json", f"pkg/{directory}/x/y.md"):
                paths += [path, *cased(path)]
        self.assert_protected(paths)

    def test_github_agent_directories(self) -> None:
        """Instruction, prompt, agent and skill trees under .github/."""
        paths: list[str] = []
        for directory in PROTECTED_GITHUB_DIRS:
            for path in (
                f".github/{directory}/x.md",
                f".github/{directory}/nested/y.md",
            ):
                paths += [path, *cased(path)]
        self.assert_protected(paths)

    def test_unprotected_paths(self) -> None:
        """Ordinary files, workflows and look-alike names stay editable."""
        for path in (
            "README.md",
            "docs/guide.md",
            "action.yaml",
            ".github/workflows/ci.yaml",
            ".github/dependabot.yml",
            "src/licenses.py",
            "tests/test_agents.py",
            "docs/SECURITY.md",
            "tests/.pre-commit-config.yaml",
            ".github/prompts",
            "src/.claude",
        ):
            with self.subTest(path=path):
                self.assertFalse(policy.protected(path))


class CheckChangeModeTest(unittest.TestCase):
    """``check_change_mode`` refuses anything the API cannot replay."""

    def test_rejections_name_the_path(self) -> None:
        """Each unreplayable change raises a Rejection mentioning the path."""
        cases = (
            ("T", "100644", "120000", "type change"),
            ("A", "000000", "120000", "symlink"),
            ("A", "000000", "160000", "submodule"),
            ("A", "000000", "100755", "executable"),
            ("M", "100755", "100755", "executable"),
            ("M", "100755", "100644", "mode change"),
            ("A", "000000", "040000", "unsupported mode"),
        )
        for status, old, new, fragment in cases:
            with (
                self.subTest(status=status, new=new),
                self.assertRaises(policy.Rejection) as caught,
            ):
                policy.check_change_mode("bin/tool", status, old, new)
            self.assertIn("bin/tool", str(caught.exception))
            self.assertIn(fragment, str(caught.exception))

    def test_regular_changes_pass(self) -> None:
        """Additions and modifications of regular files are fine."""
        policy.check_change_mode("a.py", "A", "000000", "100644")
        policy.check_change_mode("a.py", "M", "100644", "100644")


class SplitMessageTest(unittest.TestCase):
    """``split_message`` separates headline, body and trailer block."""

    def test_full_split(self) -> None:
        """Headline, body and trailers come apart; trailing blanks vanish."""
        message = (
            "Fix(x): Do a thing\n\nFirst paragraph.\n\nSecond one.\n\n"
            "Co-authored-by: A <a@x>\nSigned-off-by: B <b@x>\n\n\n"
        )
        headline, body, trailers = policy.split_message(message)
        self.assertEqual(headline, "Fix(x): Do a thing")
        self.assertEqual(body, ["First paragraph.", "", "Second one."])
        self.assertEqual(
            trailers, ["Co-authored-by: A <a@x>", "Signed-off-by: B <b@x>"]
        )

    def test_headline_only(self) -> None:
        """A bare subject has no body and no trailers."""
        self.assertEqual(policy.split_message("Fix: X\n"), ("Fix: X", [], []))

    def test_trailers_only(self) -> None:
        """A subject followed directly by trailers has an empty body."""
        headline, body, trailers = policy.split_message(
            "Fix: X\n\nSigned-off-by: B <b@x>"
        )
        self.assertEqual((headline, body), ("Fix: X", []))
        self.assertEqual(trailers, ["Signed-off-by: B <b@x>"])

    def test_missing_blank_line_rejected(self) -> None:
        """Body text directly under the subject is a rejection."""
        with self.assertRaises(policy.Rejection):
            policy.split_message("Fix: X\nbody right away\n")

    def test_trailer_glued_to_subject_rejected(self) -> None:
        """A trailer directly under the subject is not a trailer; it is a rejection."""
        with self.assertRaisesRegex(policy.Rejection, "blank line"):
            policy.split_message(f"Fix: X\n{SIGN_OFF}\n")

    def test_body_line_looking_like_trailer_inside_body(self) -> None:
        """Only the final block counts as trailers; a colon line mid-body stays."""
        headline, body, trailers = policy.split_message(
            "Fix: X\n\nNote: this stays\n\nMore text.\n"
        )
        self.assertEqual(headline, "Fix: X")
        self.assertEqual(body, ["Note: this stays", "", "More text."])
        self.assertEqual(trailers, [])


class CheckHeadlineTest(unittest.TestCase):
    """``check_headline`` applies the subject rules."""

    def test_every_type_passes(self) -> None:
        """Each allowed type passes bare, with scope, and with a bang."""
        for kind in policy.COMMIT_TYPES:
            for headline in (
                f"{kind}: Do something",
                f"{kind}(scope): Do something",
                f"{kind}(scope)!: Do something",
                f"{kind}!: Do something",
            ):
                with self.subTest(headline=headline):
                    policy.check_headline(headline, 50)

    def test_lowercase_type_fails(self) -> None:
        """A lowercase type lacks the required capitalisation."""
        with self.assertRaisesRegex(policy.Rejection, "capitalised"):
            policy.check_headline("fix: lower", 50)

    def test_unknown_type_fails(self) -> None:
        """A type outside the list is rejected."""
        with self.assertRaises(policy.Rejection):
            policy.check_headline("Bugfix: nope", 50)

    def test_missing_space_fails(self) -> None:
        """The colon must be followed by a space and text."""
        with self.assertRaises(policy.Rejection):
            policy.check_headline("Fix:nope", 50)
        with self.assertRaises(policy.Rejection):
            policy.check_headline("Fix: ", 50)

    def test_over_limit_fails(self) -> None:
        """A subject over the limit is rejected; at the limit passes."""
        exact = "Fix: X" + "x" * 44
        self.assertEqual(len(exact), 50)
        policy.check_headline(exact, 50)
        with self.assertRaisesRegex(policy.Rejection, "exceeds 50"):
            policy.check_headline(exact + "y", 50)

    def test_description_must_be_capitalised(self) -> None:
        """The org gitlint rule wants a capital after the colon, too."""
        with self.assertRaisesRegex(policy.Rejection, "capitalised"):
            policy.check_headline("Fix: lower case description", 50)
        with self.assertRaisesRegex(policy.Rejection, "capitalised"):
            policy.check_headline("Fix(scope): lower", 50)
        policy.check_headline("Fix(scope): Upper", 50)

    def test_trailing_punctuation_fails(self) -> None:
        """A subject ending in punctuation is rejected."""
        for mark in ".;:!?,":
            with self.subTest(mark=mark), self.assertRaises(policy.Rejection):
                policy.check_headline(f"Fix: Thing{mark}", 50)


class CheckBodyTest(unittest.TestCase):
    """``check_body`` wraps at 72 unless a URL is present."""

    def test_long_line_fails(self) -> None:
        """A 73-character line without a URL is rejected."""
        with self.assertRaises(policy.Rejection):
            policy.check_body(["", "x" * 73])

    def test_limit_passes(self) -> None:
        """Exactly 72 characters is fine."""
        policy.check_body(["", "x" * 72])

    def test_url_line_exempt(self) -> None:
        """A long line carrying a URL passes."""
        policy.check_body(["See https://example.com/" + "a" * 80])
        policy.check_body(["See http://example.com/" + "a" * 80])


class LogSafeTest(unittest.TestCase):
    """``log_safe`` neutralises workflow-command markers and line breaks."""

    def test_markers_and_newlines(self) -> None:
        """A spoofed annotation flattens to harmless text."""
        hostile = "fine\n::error::spoofed\r\n##[group]x\n::stop-commands::t"
        safe = policy.log_safe(hostile)
        self.assertNotIn("\n", safe)
        self.assertNotIn("::", safe)
        self.assertNotIn("##[", safe)
        self.assertIn("spoofed", safe)

    def test_lone_surrogate_encodes(self) -> None:
        """A lone surrogate from JSON leaves text a UTF-8 file can hold."""
        safe = policy.log_safe(json.loads('"a\\ud800b"'))
        self.assertEqual(safe.encode("utf-8"), "a\ufffdb".encode())


class CommentSafeTest(unittest.TestCase):
    """``comment_safe`` keeps an outcome comment to one quiet line."""

    def test_flattens_and_defuses_mentions(self) -> None:
        """Newlines collapse and an @-mention no longer pings."""
        safe = policy.comment_safe("first\n\n## heading\n@alice please")
        self.assertNotIn("\n", safe)
        self.assertNotIn("@alice", safe)
        self.assertIn("alice", safe)


class CoauthorForTest(unittest.TestCase):
    """``coauthor_for`` maps a model prefix to its trailer identity."""

    MAPPING: dict[str, object] = {
        "claude-": "Claude <noreply@anthropic.com>",
        "gpt-": "ChatGPT <chatgpt@openai.com>",
        "broken-": 42,
    }

    def test_prefix_mapping(self) -> None:
        """The first matching prefix wins."""
        self.assertEqual(
            policy.coauthor_for("claude-opus-5.5", self.MAPPING),
            "Claude <noreply@anthropic.com>",
        )
        self.assertEqual(
            policy.coauthor_for("gpt-5", self.MAPPING), "ChatGPT <chatgpt@openai.com>"
        )

    def test_unknown_model_raises(self) -> None:
        """No mapping is an operational failure, not a rejection."""
        with self.assertRaises(policy.PublishError):
            policy.coauthor_for("gemini-3", self.MAPPING)

    def test_non_string_trailer_ignored(self) -> None:
        """A malformed mapping value is skipped rather than returned."""
        with self.assertRaises(policy.PublishError):
            policy.coauthor_for("broken-1", self.MAPPING)


class ShippedCoauthorsTest(unittest.TestCase):
    """``config/coauthors.json`` credits the assistant, not its model."""

    COPILOT = "Copilot <223556219+Copilot@users.noreply.github.com>"

    def test_every_model_is_credited_to_copilot(self) -> None:
        """Organisation guidance: Copilot served by Claude is Copilot."""
        path = Path(__file__).resolve().parents[1] / "config" / "coauthors.json"
        mapping = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(mapping)
        self.assertEqual(set(mapping.values()), {self.COPILOT})
        for model in ("claude-opus-5.5", "claude-fable-5.2", "gpt-6-astra"):
            self.assertEqual(policy.coauthor_for(model, mapping), self.COPILOT)


class ComposeTrailersTest(unittest.TestCase):
    """``compose_trailers`` closes the block with co-author and sign-off."""

    def test_appends_both_when_absent(self) -> None:
        """An empty block gains both trailers in order."""
        self.assertEqual(policy.compose_trailers([], IDENTITY), [COAUTHOR, SIGN_OFF])

    def test_same_address_trailer_is_replaced(self) -> None:
        """An agent trailer at the canonical address cannot rename it."""
        for spoof in (
            "Co-authored-by: Not Claude <noreply@anthropic.com>",
            "co-authored-by: Not Claude <noreply@anthropic.com>",
        ):
            self.assertEqual(
                policy.compose_trailers([spoof], IDENTITY), [COAUTHOR, SIGN_OFF]
            )

    def test_canonical_trailer_not_doubled(self) -> None:
        """The canonical trailer already present appears once."""
        self.assertEqual(
            policy.compose_trailers([COAUTHOR], IDENTITY), [COAUTHOR, SIGN_OFF]
        )

    def test_any_agent_identity_trailer_is_dropped(self) -> None:
        """No agent-written *-by trailer survives; only the canonical pair."""
        for claim in (
            "Co-authored-by: Someone <xnoreply@anthropic.com>",
            "Co-authored-by: Human <human@example.com>",
            "Signed-off-by: Human <human@example.com>",
            "signed-off-by: Human <human@example.com>",
            "Reviewed-by: Human <human@example.com>",
            "Acked-by: Human <human@example.com>",
        ):
            self.assertEqual(
                policy.compose_trailers([claim], IDENTITY),
                [COAUTHOR, SIGN_OFF],
                claim,
            )

    def test_address_match_is_case_insensitive(self) -> None:
        """Mail addresses compare case-insensitively."""
        existing = "Co-authored-by: Claude <NoReply@Anthropic.com>"
        self.assertEqual(
            policy.compose_trailers([existing], IDENTITY), [COAUTHOR, SIGN_OFF]
        )

    def test_bot_sign_off_moved_to_end(self) -> None:
        """A sign-off the agent already added moves after the co-author."""
        self.assertEqual(
            policy.compose_trailers([SIGN_OFF, "Issue-ID: X-1"], IDENTITY),
            ["Issue-ID: X-1", COAUTHOR, SIGN_OFF],
        )

    def test_other_trailers_preserved(self) -> None:
        """Trailers that name no one survive in order; claims about people go."""
        other = "Signed-off-by: Human <human@example.com>"
        self.assertEqual(
            policy.compose_trailers(
                ["Issue-ID: X-1", other, "Change-Id: I1"], IDENTITY
            ),
            ["Issue-ID: X-1", "Change-Id: I1", COAUTHOR, SIGN_OFF],
        )


class ComposeMessageTest(unittest.TestCase):
    """``compose_message`` returns the headline and the composed body."""

    def test_with_body(self) -> None:
        """Body text, a blank line, then the trailer block.

        The separator line under the subject must not leak into the body:
        createCommitOnBranch adds its own blank line between headline and
        body, so a leading newline would produce two.
        """
        message = "Fix(readme): Correct typo\n\nExplain why.\nSecond line.\n"
        headline, body = policy.compose_message(message, IDENTITY, 50)
        self.assertEqual(headline, "Fix(readme): Correct typo")
        self.assertEqual(body, f"Explain why.\nSecond line.\n\n{COAUTHOR}\n{SIGN_OFF}")

    def test_without_body(self) -> None:
        """No body means the trailer block alone."""
        headline, body = policy.compose_message("Docs: Note\n", IDENTITY, 50)
        self.assertEqual(headline, "Docs: Note")
        self.assertEqual(body, f"{COAUTHOR}\n{SIGN_OFF}")

    def test_existing_trailers_folded(self) -> None:
        """An agent-added sign-off is repositioned after the co-author."""
        message = f"Fix: X\n\nWhy.\n\n{SIGN_OFF}\n"
        _, body = policy.compose_message(message, IDENTITY, 50)
        self.assertEqual(body, f"Why.\n\n{COAUTHOR}\n{SIGN_OFF}")

    def test_rejections_propagate(self) -> None:
        """Headline and body rules apply through compose_message."""
        with self.assertRaises(policy.Rejection):
            policy.compose_message("fix: lower\n", IDENTITY, 50)
        with self.assertRaises(policy.Rejection):
            policy.compose_message("Fix: X\n\n" + "y" * 80 + "\n", IDENTITY, 50)


# The sign-off a published commit carries: 113 characters, as the App's is.
PUBLISHED_SIGN_OFF = (
    "Signed-off-by: lf-releng-code-monkey-bot[bot] "
    "<123456789+lf-releng-code-monkey-bot[bot]@users.noreply.github.com>"
)
COPILOT = "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>"
PLACEHOLDER = "Signed-off-by: Code Monkey <code-monkey@example.invalid>"
# The tail git leaves when a stopped rebase or cherry-pick is concluded
# without an editor (docker-build-matrix-action#59, round 8).
CONFLICT_TAIL = (
    f"{COPILOT}\n{PUBLISHED_SIGN_OFF}\n{PLACEHOLDER}\n"
    "# Conflicts:\n#\ttests/test_buildinputs.py\n"
)


class StrandedTrailersTest(unittest.TestCase):
    """Trailers the split leaves in the body never reach the wrap rule (#279)."""

    def compose(self, message: str) -> str:
        """The composed body, after checking the headline is untouched."""
        headline, body = policy.compose_message(message, IDENTITY, 50)
        self.assertEqual(headline, "Fix: X")
        return body

    @unittest.expectedFailure  # stranded trailers: next commit.
    def test_conflict_comment_after_trailers(self) -> None:
        """git's conflict comment ends the message; the trailers still compose."""
        for gap in ("", "\n"):
            with self.subTest(gap=bool(gap)):
                body = self.compose(f"Fix: X\n\nWhy.\n\n{gap}{CONFLICT_TAIL}")
                self.assertEqual(body, f"Why.\n\n{COAUTHOR}\n{SIGN_OFF}")
                self.assertNotIn("#", body)

    @unittest.expectedFailure  # stranded trailers: next commit.
    def test_conflict_comment_after_a_blank_line(self) -> None:
        """The same block set off by a blank line composes the same way."""
        tail = CONFLICT_TAIL.replace("# Conflicts:", "\n# Conflicts:")
        body = self.compose(f"Fix: X\n\nWhy.\n\n{tail}\n")
        self.assertEqual(body, f"Why.\n\n{COAUTHOR}\n{SIGN_OFF}")

    def test_other_hash_lines_stay(self) -> None:
        """Only the conflict block goes; any other # line is the author's."""
        for tail in ("# Conflicts:\n# Not a path line", "#\tpath/without/heading"):
            with self.subTest(tail=tail):
                body = self.compose(f"Fix: X\n\nWhy.\n\n{tail}\n")
                self.assertEqual(body, f"Why.\n\n{tail}\n\n{COAUTHOR}\n{SIGN_OFF}")

    @unittest.expectedFailure  # stranded trailers: next commit.
    def test_published_block_then_new_text(self) -> None:
        """An amended published commit keeps its paragraph, not its trailers."""
        message = (
            f"Fix: X\n\nWhy.\n\n{COPILOT}\n{PUBLISHED_SIGN_OFF}\n\n"
            f"Another paragraph.\n\n{PLACEHOLDER}\n"
        )
        body = self.compose(message)
        self.assertEqual(body, f"Why.\n\nAnother paragraph.\n\n{COAUTHOR}\n{SIGN_OFF}")

    @unittest.expectedFailure  # stranded trailers: next commit.
    def test_long_stranded_sign_off_is_not_wrapped(self) -> None:
        """A long sign-off in the body passes; long prose beside it does not."""
        message = f"Fix: X\n\n{PUBLISHED_SIGN_OFF}\n\nWhy.\n"
        self.assertEqual(self.compose(message), f"Why.\n\n{COAUTHOR}\n{SIGN_OFF}")
        prose = "y" * 73
        with self.assertRaisesRegex(policy.Rejection, "exceeds 72"):
            self.compose(f"Fix: X\n\n{PUBLISHED_SIGN_OFF}\n\n{prose}\n")

    @unittest.expectedFailure  # stranded trailers: next commit.
    def test_stranded_person_is_dropped(self) -> None:
        """A short sign-off naming a person never reaches the composed message."""
        person = "Signed-off-by: A Person <person@example.org>"
        body = self.compose(f"Fix: X\n\nWhy.\n\n{person}\n\nMore.\n")
        self.assertNotIn(person, body)
        self.assertEqual(body, f"Why.\n\nMore.\n\n{COAUTHOR}\n{SIGN_OFF}")

    @unittest.expectedFailure  # stranded trailers: next commit.
    def test_blank_run_joined_by_removal(self) -> None:
        """Blanks either side of a removed line collapse; others stay."""
        cases = (
            ("Why.\n\n\nSigned-off-by: A <a@b.org>\n\nMore.", "Why.\n\nMore."),
            ("Why.\n\nSigned-off-by: A <a@b.org>\n\n\nMore.", "Why.\n\nMore."),
            ("Why.\nSigned-off-by: A <a@b.org>\nMore.", "Why.\nMore."),
            ("Why.\n\n\nMore.\nSigned-off-by: A <a@b.org>", "Why.\n\n\nMore."),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                body = self.compose(f"Fix: X\n\n{text}\n\nNote.\n")
                self.assertEqual(body, f"{expected}\n\nNote.\n\n{COAUTHOR}\n{SIGN_OFF}")

    @unittest.expectedFailure  # stranded trailers: next commit.
    def test_only_stranded_trailers(self) -> None:
        """A body of nothing else composes to the subject and the pair."""
        body = self.compose(f"Fix: X\n\n{COPILOT}\n\n{PLACEHOLDER}\n\n{CONFLICT_TAIL}")
        self.assertEqual(body, f"{COAUTHOR}\n{SIGN_OFF}")


class CheckPullRequestTextTest(unittest.TestCase):
    """``check_pull_request_text`` validates the manifest's title and body."""

    def test_missing_title_or_body(self) -> None:
        """Absent, blank or non-string title or body are rejected."""
        for title, body in (
            (None, "Closes #7"),
            ("  ", "Closes #7"),
            ("T", None),
            ("T", ""),
            (7, "Closes #7"),
            ("T", ["x"]),
        ):
            with (
                self.subTest(title=title, body=body),
                self.assertRaises(policy.Rejection),
            ):
                policy.check_pull_request_text(title, body, single_headline=None)

    def test_single_commit_title_must_match(self) -> None:
        """One commit means the title equals its subject, after stripping."""
        title, body = policy.check_pull_request_text(
            "  Fix: X ",
            "Closes #7\n\n",
            single_headline="Fix: X",
        )
        self.assertEqual((title, body), ("Fix: X", "Closes #7"))
        with self.assertRaisesRegex(policy.Rejection, "must equal the subject"):
            policy.check_pull_request_text(
                "Fix: Y",
                "Closes #7",
                single_headline="Fix: X",
            )

    def test_multi_commit_any_title(self) -> None:
        """Without a single headline the title is free."""
        title, _ = policy.check_pull_request_text(
            "Anything goes",
            "Fixes #7",
            single_headline=None,
        )
        self.assertEqual(title, "Anything goes")

    def test_title_length(self) -> None:
        """A title over 256 characters is rejected."""
        with self.assertRaisesRegex(policy.Rejection, "exceeds 256"):
            policy.check_pull_request_text(
                "x" * 257,
                "Closes #7",
                single_headline=None,
            )
        policy.check_pull_request_text(
            "x" * 256,
            "Closes #7",
            single_headline=None,
        )


class DefuseMentionsTest(unittest.TestCase):
    """``defuse_mentions`` stops pings and leaves addresses and refs alone."""

    def test_mentions_and_non_mentions(self) -> None:
        """Users and teams are defused; emails and action refs are not."""
        zws = "\u200b"
        self.assertEqual(
            policy.defuse_mentions("ping @alice and @org/team"),
            f"ping @{zws}alice and @{zws}org/team",
        )
        for text in ("mail a@b.com", "uses actions/checkout@v4", "@ alone"):
            with self.subTest(text=text):
                self.assertEqual(policy.defuse_mentions(text), text)


class ProvenanceCommandTest(unittest.TestCase):
    """Agent-written command text stays inside its table cell."""

    def test_command_cannot_escape_the_block(self) -> None:
        """Newlines flatten and markup cannot close the details block."""
        block = model.provenance_block(
            model="m",
            run_url="r",
            issue_url="i",
            base_sha="a" * 40,
            commands=[{"command": "ok\n</details>\n| x | y |", "exit_code": 0}],
        )
        rows = [line for line in block.splitlines() if "ok" in line]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("</details>\n", block.split("</summary>")[1].split("The `")[0])
        self.assertEqual(block.count("</details>"), 1)


class PullRequestBodySizeTest(unittest.TestCase):
    """``check_pull_request_body_size`` refuses bodies GitHub would reject."""

    def test_limit(self) -> None:
        """At the limit passes; one over is a rejection."""
        policy.check_pull_request_body_size("x" * policy.MAX_PR_BODY)
        with self.assertRaisesRegex(policy.Rejection, "exceeds"):
            policy.check_pull_request_body_size("x" * (policy.MAX_PR_BODY + 1))


class ProvenanceBlockTest(unittest.TestCase):
    """``provenance_block`` records where the change came from."""

    def test_contents(self) -> None:
        """Issue, model, run, base and the commands table appear."""
        block = model.provenance_block(
            model="claude-opus-5.5",
            run_url="https://example/run/1",
            issue_url="https://github.com/o/r/issues/7",
            base_sha="d" * 40,
            commands=[
                {"command": "uv run pytest | tee `log`", "exit_code": 0},
                {"command": "make", "exit_code": None},
            ],
        )
        self.assertIn("- Issue: https://github.com/o/r/issues/7", block)
        self.assertIn("- Model: `claude-opus-5.5` via GitHub Copilot CLI", block)
        self.assertIn("- Run: https://example/run/1", block)
        self.assertIn(f"- Base: `{'d' * 40}`", block)
        self.assertIn("| Command | Exit |", block)
        self.assertIn("| `uv run pytest \\| tee 'log'` | 0 |", block)
        self.assertIn("| `make` | ? |", block)
        # The footer names the workflow repository by its current name;
        # a stale name here reaches every pull request the bot opens.
        self.assertIn(
            "The `github-code-monkey-bot` workflow opened this pull request.", block
        )
        self.assertTrue(block.startswith("<details>\n"))
        self.assertTrue(block.endswith("</details>\n"))

    def model_line(self, **kwargs: Any) -> str:
        """The block's model line for a run's model, tier and models used."""
        block = model.provenance_block(
            run_url="r", issue_url="u", base_sha="e" * 40, commands=[], **kwargs
        )
        (line,) = [x for x in block.splitlines() if x.startswith("- Model:")]
        return line

    def test_fusion_names_its_tier_and_routed_models(self) -> None:
        """A Fusion run says which tier it ran and, when known, where it went."""
        self.assertEqual(
            self.model_line(model="fusion", fusion_tier="high", models_used=["a", "b"]),
            "- Model: Copilot Fusion (`high` tier), routed to `a`, `b`"
            " via GitHub Copilot CLI",
        )
        self.assertEqual(
            self.model_line(model="fusion", fusion_tier="max"),
            "- Model: Copilot Fusion (`max` tier) via GitHub Copilot CLI",
        )

    def test_fixed_model_names_routing_only_when_it_differs(self) -> None:
        """The requested model alone keeps the line it always had."""
        plain = "- Model: `claude-opus-5.5` via GitHub Copilot CLI"
        for used in ((), ["claude-opus-5.5"]):
            with self.subTest(used=used):
                self.assertEqual(
                    self.model_line(model="claude-opus-5.5", models_used=used), plain
                )
        self.assertEqual(
            self.model_line(
                model="claude-opus-5.5",
                models_used=["claude-haiku-5.5", "claude-opus-5.5"],
            ),
            "- Model: `claude-opus-5.5`, routed to `claude-haiku-5.5`,"
            " `claude-opus-5.5` via GitHub Copilot CLI",
        )

    def test_without_commands_or_run(self) -> None:
        """No commands means no table; an empty run URL renders n/a."""
        block = model.provenance_block(
            model="m", run_url="", issue_url="u", base_sha="e" * 40, commands=[]
        )
        self.assertNotIn("| Command |", block)
        self.assertIn("- Run: n/a", block)

    def test_states_how_findings_are_answered(self) -> None:
        """Every block says how review findings reach a fix and who reads them.

        AGENTS.md §11.6 requires that disclosure in each pull request.
        """
        block = model.provenance_block(
            model="m", run_url="", issue_url="u", base_sha="e" * 40, commands=[]
        )
        self.assertIn("revision round", policy.REVISION_DISCLOSURE)
        self.assertIn("maintainer", policy.REVISION_DISCLOSURE)
        self.assertEqual(block.count(policy.REVISION_DISCLOSURE), 1)
        self.assertLess(
            block.index(policy.REVISION_DISCLOSURE), block.index("</details>")
        )


class ProvenanceLintGateTest(unittest.TestCase):
    """A change to ``.pre-commit-config.yaml`` shows in the provenance block."""

    def test_provenance_names_the_lint_gate(self) -> None:
        """A block for a change to the file says so, even when collapsed."""
        block = model.provenance_block(
            model="m",
            run_url="",
            issue_url="u",
            base_sha="e" * 40,
            commands=[],
            changes_precommit_config=True,
        )
        summary = block.split("</summary>")[0]
        self.assertIn(".pre-commit-config.yaml", summary)
        self.assertIn("lint gate", summary)
        self.assertIn("- Lint gate: this pull request changes", block)
        plain = model.provenance_block(
            model="m", run_url="", issue_url="u", base_sha="e" * 40, commands=[]
        )
        self.assertNotIn(".pre-commit-config.yaml", plain)


class IdentityTest(unittest.TestCase):
    """``Identity`` renders the sign-off trailer."""

    def test_sign_off(self) -> None:
        """The DCO trailer uses the login and email."""
        self.assertEqual(IDENTITY.sign_off, SIGN_OFF)


if __name__ == "__main__":
    unittest.main()
