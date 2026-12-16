"""The Python port of the SDK's merge-time features (HOK-3643).

These pin the behaviours most likely to drift from the TypeScript original.
``scripts/arbiter/rework_live_parity.py`` checks whole corpora row by row.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.arbiter.rework_live import features as rf
from src.arbiter.rework_live.jsre import js_length, to_fixed
from src.arbiter.rework_live.markers import MarkerCommit, detect_agent_markers


def markers(**overrides):
    base = {
        "author_login": "someone",
        "author_type": "User",
        "head_ref": "feature/x",
        "commits": [],
        "body": "",
    }
    return detect_agent_markers(**{**base, **overrides})


class TestJavaScriptSemantics:
    def test_to_fixed_rounds_exact_ties_up_like_javascript(self):
        assert to_fixed(0.125, 2) == 0.13  # Python's round() would give 0.12
        assert to_fixed(2.5e-5, 4) == 0.0  # 2.5e-5 is just below the tie in binary
        assert to_fixed(1 / 3, 4) == 0.3333

    def test_lengths_count_utf16_code_units(self):
        assert js_length("abc") == 3
        assert js_length("fix 🐛") == 6


class TestAgentMarkers:
    def test_no_marker_with_known_commits_is_false(self):
        found = markers(commits=[MarkerCommit("Add a thing")])
        assert (found.present, found.family, found.marked_commit_share) == (False, "none", 0.0)

    def test_claude_co_author_trailer_marks_the_commit(self):
        found = markers(
            commits=[
                MarkerCommit("Fix it\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"),
                MarkerCommit("Tidy"),
            ]
        )
        assert (found.present, found.family, found.marked_commit_share) == (True, "claude", 0.5)

    def test_a_person_named_claude_is_not_an_agent(self):
        found = markers(commits=[MarkerCommit("x", author_name="Claude Martin")])
        assert found.present is False

    def test_body_footer_names_the_tool(self):
        found = markers(
            body="Summary\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"
        )
        assert (found.present, found.family) == (True, "claude")

    def test_quoted_or_negated_mentions_do_not_count(self):
        body = (
            "> Generated with Claude Code\n\nThis was not written by Claude.\n"
            "```\nmade with Copilot\n```"
        )
        assert markers(body=body).present is False

    def test_branch_prefix_and_several_tools_make_multiple(self):
        found = markers(
            head_ref="copilot/fix-1", commits=[MarkerCommit("x", author_name="Cursor Agent")]
        )
        assert found.family == "multiple"

    def test_model_tag_before_crlf_matches_as_in_javascript(self):
        found = markers(commits=[MarkerCommit("Change\r\nmodel: gpt-5.5\r\n")])
        assert (found.present, found.family) == (True, "other")

    def test_unknown_commits_and_body_leave_presence_unknown(self):
        found = markers(commits=None, body=None, body_unavailable=True)
        assert (found.present, found.family, found.marked_commit_share) == (None, None, None)

    def test_bot_account_family_from_login(self):
        found = markers(author_login="copilot-swe-agent[bot]", author_type="Bot")
        assert found.family == "copilot"


class TestSmallRules:
    @pytest.mark.parametrize(
        "path,expected",
        [
            ("src/__tests__/a.ts", True),
            ("pkg/foo_test.go", True),
            ("web/button.spec.tsx", True),
            ("tests/x.py", True),
            ("src/testing.py", False),
            ("src/contest.ts", False),
        ],
    )
    def test_is_test_file(self, path, expected):
        assert rf.is_test_file(path) is expected

    @pytest.mark.parametrize(
        "subject,expected",
        [
            ("fix: null check", True),
            ("[core] Fixes crash", True),
            ("feat(api)!: hotfix rollout", True),
            ("Bugfix for parser", True),
            ("Prefix the names", False),
            ("Add fixture", False),
        ],
    )
    def test_is_fix_subject(self, subject, expected):
        assert rf.is_fix_subject(subject) is expected

    def test_complexity_ignores_comments_and_strings(self):
        source = 'if (a && b) { x = c ? 1 : 2 } // if while\n/* for */ s = "if || for"'
        assert rf.file_complexity(source, ".ts") == 1 + 1 + 1 + 1  # if, &&, ?
        assert rf.file_complexity("# if\nif a:\n    pass", ".py") == 2
        assert rf.file_complexity("anything", ".md") is None

    def test_parse_raw_numstat(self):
        old, new = "a" * 40, "b" * 40
        raw = (
            f":100644 100644 {old} {new} M\0src/a.py\0"
            f":000000 100644 {'0' * 40} {new} A\0img.png\0"
            "3\t1\tsrc/a.py\0-\t-\timg.png\0"
        )
        files = rf.parse_raw_numstat(raw)
        assert [(f.path, f.status, f.added, f.deleted) for f in files] == [
            ("src/a.py", "M", 3, 1),
            ("img.png", "A", 0, 0),
        ]


def _evidence(**overrides) -> rf.PrEvidence:
    base = {
        "pr_number": 7,
        "created_at": "2026-01-01T00:00:00Z",
        "merged_at": None,
        "title": "Current title",
        "body": "current body",
        "head_ref": "feature/x",
    }
    return rf.PrEvidence(**{**base, **overrides})


class TestProcessColumns:
    def test_events_after_as_of_are_ignored(self):
        evidence = _evidence(
            renames=[
                {"at": "2026-01-01T01:00:00Z", "from": "First", "to": "Second title"},
                {"at": "2026-01-03T00:00:00Z", "from": "Second title", "to": "Current title"},
            ],
            body_edits=[
                {"at": "2026-01-01T00:00:00Z", "body": "orig"},
                {"at": "2026-01-03T00:00:00Z", "body": "current body"},
            ],
            label_events=[
                {"at": "2026-01-01T02:00:00Z", "action": "added", "label": "bug"},
                {"at": "2026-01-03T00:00:00Z", "action": "added", "label": "late"},
            ],
            reviews=[
                {
                    "id": "r1",
                    "state": "COMMENTED",
                    "submitted_at": "2026-01-01T06:00:00Z",
                    "author": "a",
                },
                {
                    "id": "r2",
                    "state": "APPROVED",
                    "submitted_at": "2026-01-01T07:30:00Z",
                    "author": "b",
                },
                {
                    "id": "r3",
                    "state": "APPROVED",
                    "submitted_at": "2026-01-04T00:00:00Z",
                    "author": "c",
                },
            ],
            dismissals=[
                {"at": "2026-01-05T00:00:00Z", "previous_state": "APPROVED", "review_id": "r2"}
            ],
        )
        columns = rf.process_columns(evidence, "2026-01-02T00:00:00Z")
        assert columns == {
            "feature.process.review_count": 2,
            "feature.process.approvals": 1,
            "feature.process.changes_requested": 0,
            "feature.process.distinct_reviewers": 2,
            "feature.process.hours_open": 24.0,
            "feature.process.hours_to_first_review": 6.0,
            "feature.process.github_label_count": 1,
            "feature.process.title_chars": len("Second title"),
            "feature.process.body_chars": len("orig"),
        }

    def test_body_with_no_surviving_version_is_unknown(self):
        evidence = _evidence(body_edits=[{"at": "2026-01-05T00:00:00Z", "body": "later"}])
        assert (
            rf.process_columns(evidence, "2026-01-02T00:00:00Z")["feature.process.body_chars"]
            is None
        )


def _git(cwd: Path, *args: str, when: str | None = None, email: str = "dev@example.com") -> str:
    env = {
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": email,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    }
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when
    done = subprocess.run(  # noqa: S603 - git with fixed arguments
        ["git", *args],  # noqa: S607
        cwd=cwd,
        env=env,
        capture_output=True,
        check=True,
    )
    return done.stdout.decode().strip()


def _commit(
    repo: Path, path: str, text: str, message: str, when: str, email: str = "dev@example.com"
) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", message, when=when, email=email)
    return _git(repo, "rev-parse", "HEAD")


class TestGitColumns:
    def test_history_and_shape_for_an_open_pr(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _commit(repo, "src/a.py", "x = 1\n", "init", "2025-01-01T00:00:00Z")
        _commit(
            repo, "src/a.py", "x = 2\n", "fix: a", "2025-12-20T00:00:00Z", email="o@example.com"
        )
        base = _commit(
            repo, "src/b.py", "y = 1\n", "add b", "2025-12-25T00:00:00Z", email="pr@example.com"
        )
        _git(repo, "checkout", "-q", "-b", "pr")
        head = _commit(
            repo,
            "src/a.py",
            "if x:\n    x = 3\n",
            "change a",
            "2026-01-01T00:00:00Z",
            email="pr@example.com",
        )
        _commit(
            repo,
            "tests/test_a.py",
            "assert 1\n",
            "test",
            "2026-01-01T01:00:00Z",
            email="pr@example.com",
        )
        head = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-q", "main")
        tip = _commit(
            repo, "src/c.py", "z = 1\n", "add c", "2026-01-01T02:00:00Z", email="o@example.com"
        )

        git_dir = repo / ".git"
        index = rf.build_history_index(git_dir, "refs/heads/main")
        columns = rf.git_columns(
            index=index,
            git_dir=git_dir,
            base_sha=base,
            head_sha=head,
            as_of="2026-01-02T00:00:00Z",
            emails=["PR@example.com"],
            history_base_sha=tip,
        )
        assert columns == {
            "feature.shape.files_touched": 2,
            "feature.shape.lines_added": 3,
            "feature.shape.lines_deleted": 1,
            "feature.shape.loc_touched": 4,
            "feature.shape.tests_changed": True,
            # a.py gains an `if` (+1); the new test file counts its base complexity (+1).
            "feature.shape.complexity_delta": 2,
            "feature.history.new_files": 1,
            # src/a.py: the fix landed within 90 days; "init" did not.
            "feature.history.file_commits_90d": 1,
            "feature.history.file_authors_90d": 1,
            "feature.history.file_fix_commits_90d": 1,
            "feature.history.newest_file_age_days": 366.0,
            # The PR author landed "add b" before as_of, and never touched src/a.py.
            "feature.author.repo_commits_prior": 1,
            "feature.author.touched_file_commits_prior": 0,
        }

    def test_extract_features_fills_every_model_column(self):
        evidence = _evidence()
        row = rf.extract_features(
            identity=rf.PrIdentity(7, "someone", "User", 1, False),
            evidence=evidence,
            as_of="2026-01-02T00:00:00Z",
            git={},
        )
        assert set(row) == set(rf.MODEL_COLUMNS)
        assert row["feature.author.is_bot"] is False
        assert row["feature.shape.member_commits"] == 1
        assert row["feature.history.file_commits_90d"] is None
