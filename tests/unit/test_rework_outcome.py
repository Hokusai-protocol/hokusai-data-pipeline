"""The ``cr-0.2.0`` port against the cases in hokusai-sdk's ``corrective.test.ts``."""

import pytest

from src.arbiter.rework_outcome import (
    IssueText,
    MergedPr,
    RevertCommit,
    corrected_prs,
    issues_to_read,
)

REPO = "o/r"
DAY = 86_400


def pr(number, day, title="Change", body="", **extra):
    return MergedPr(
        number,
        day * DAY,
        f"{number:07x}" + "a" * 33,
        f"{number:07x}" + "b" * 33,
        title,
        body,
        **extra,
    )


def corrected(*prs, commits=(), issues=None):
    return corrected_prs(REPO, prs, commits, issues or {})


ORIGINAL = pr(1, 1, "Add a")


@pytest.mark.parametrize(
    "later",
    [
        pr(2, 3, "fix: crash", "Regression from #1."),
        pr(2, 3, "Tidy", "A crash introduced by https://github.com/o/r/pull/1"),
        pr(2, 3, "Tidy", f"broken since {ORIGINAL.merge_sha[:10]}"),
        pr(2, 3, 'Revert "Add a (#1)"'),
        pr(2, 3, "Undo", "Reverts o/r#1"),
        pr(2, 3, "Undo", f"This reverts commit {ORIGINAL.merge_sha}."),
        pr(2, 31, "fix: x", "Regression from #1", labels=("backport:prev",)),
    ],
)
def test_a_revert_or_a_stated_repair_counts(later):
    assert corrected(ORIGINAL, later) == {1}


@pytest.mark.parametrize(
    "later",
    [
        pr(2, 3, "fix: crash", "Builds on #1."),  # a fix title alone is not a repair of #1
        pr(2, 3, "Docs", "See #1 and other/repo#1"),
        pr(2, 3, "fix: x", "Regression from other/repo#1"),
        pr(2, 32, "fix: late", "Regression from #1"),  # after 30 days
        pr(2, 1, "fix: same second", "Regression from #1"),
        pr(2, 3, "fix: bump", "a regression from #1", author_login="dependabot[bot]"),
        pr(2, 3, "Backport: x", "Regression from #1"),
        pr(2, 3, 'Revert "Add a (#1)"', "due to merge conflict with #9"),
        pr(2, 3, 'Revert "Revert "Add a (#1)""'),
    ],
)
def test_everything_else_does_not(later):
    assert corrected(ORIGINAL, later) == set()


def test_a_revert_pushed_without_a_pr_counts():
    commit = RevertCommit(
        "f" * 40, 3 * DAY, 'Revert "Add a (#1)"', f"This reverts commit {ORIGINAL.merge_sha}."
    )
    assert corrected(ORIGINAL, commits=[commit]) == {1}


def test_a_closed_issue_counts_only_for_a_fix_and_a_report_made_after_the_merge():
    fix = pr(2, 5, "Fix edge case", closing_issues=(50,))
    after = {50: IssueText(((2 * DAY, "Broken by #1"),))}
    before = {50: IssueText(((DAY - 9, "Plan: #1"), (2 * DAY, "#1 merged")))}
    assert corrected(ORIGINAL, fix, issues=after) == {1}
    assert corrected(ORIGINAL, fix, issues=before) == set()
    assert corrected(ORIGINAL, pr(2, 5, "Bump pin", closing_issues=(50,)), issues=after) == set()
    assert issues_to_read([ORIGINAL, fix, pr(3, 6, "Bump pin", closing_issues=(51,))]) == {50}


def test_an_issue_that_names_many_prs_is_a_tracker():
    prs = [pr(n, 1) for n in (1, 3, 4, 5)]
    fix = pr(9, 5, "Fix it", closing_issues=(50,))
    tracker = {50: IssueText(((2 * DAY, "#1 #3 #4 #5"),))}
    assert corrected(*prs, fix, issues=tracker) == set()
    assert corrected(*prs[:3], fix, issues=tracker) == {1, 3, 4}
