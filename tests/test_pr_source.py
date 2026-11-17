import pytest
from conftest import git

from pr_reviewer.git_diff import GitError, load_review_context
from pr_reviewer.pr_source import PullRequestRef, fetch_pull_request, parse_pr_ref


@pytest.mark.parametrize(
    "text",
    [
        "https://github.com/o/r/pull/12",
        "https://github.com/o/r/pull/12/files",
        "https://github.com/o/r/pull/12?diff=split",
        "o/r#12",
    ],
)
def test_parse_accepts_urls_and_shorthand(text):
    assert parse_pr_ref(text) == PullRequestRef("o", "r", 12)


@pytest.mark.parametrize(
    "text",
    [
        "http://github.com/o/r/pull/1",
        "https://evil.example/o/r/pull/1",
        "https://github.com/o/r/issues/1",
        "o/r",
        "--upload-pack=x",
        "",
    ],
)
def test_parse_rejects_everything_else(text):
    assert parse_pr_ref(text) is None


def test_fetch_makes_the_pr_reviewable(git_repo, tmp_path):
    git(git_repo, "update-ref", "refs/pull/5/head", "feature")
    dest = tmp_path / "clone"
    dest.mkdir()
    base, head = fetch_pull_request(
        PullRequestRef("o", "r", 5), dest, clone_url=str(git_repo), base_branch="main"
    )
    context = load_review_context(dest, base, head)
    assert {f.path for f in context.files} >= {"app.py", "new.py"}


def test_fetch_reports_a_missing_pr(git_repo, tmp_path):
    dest = tmp_path / "clone"
    dest.mkdir()
    with pytest.raises(GitError, match="could not fetch"):
        fetch_pull_request(
            PullRequestRef("o", "r", 99), dest, clone_url=str(git_repo), base_branch="main"
        )
