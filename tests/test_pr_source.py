import pytest
from conftest import git

from pr_reviewer.change.git_diff import GitError, load_review_context
from pr_reviewer.change.pr_source import (
    PullRequestRef,
    fetch_pull_request,
    parse_pr_ref,
)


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


def test_fetched_clone_disables_the_commit_graph(git_repo, tmp_path):
    from pr_reviewer.change.git_diff import run_git

    git(git_repo, "update-ref", "refs/pull/5/head", "feature")
    dest = tmp_path / "clone"
    dest.mkdir()
    fetch_pull_request(
        PullRequestRef("o", "r", 5), dest, clone_url=str(git_repo), base_branch="main"
    )
    assert run_git(dest, "config", "core.commitGraph").strip() == b"false"
    assert run_git(dest, "config", "fetch.writeCommitGraph").strip() == b"false"


def test_search_code_works_in_a_fetched_clone(git_repo, tmp_path):
    from pr_reviewer.agents.tools import RepoTools

    git(git_repo, "update-ref", "refs/pull/5/head", "feature")
    dest = tmp_path / "clone"
    dest.mkdir()
    base, head = fetch_pull_request(
        PullRequestRef("o", "r", 5), dest, clone_url=str(git_repo), base_branch="main"
    )
    tools = RepoTools(dest, load_review_context(dest, base, head))
    assert "VALUE" in tools.call("search_code", {"pattern": "VALUE"})
    assert tools.call("search_code", {"pattern": "zzz_absent"}) == "No matches."


def test_prefetch_failure_does_not_break_the_fetch(git_repo, tmp_path, monkeypatch):
    import pr_reviewer.change.pr_source as source

    def boom(*args, **kwargs):
        raise GitError("nope")

    git(git_repo, "update-ref", "refs/pull/5/head", "feature")
    dest = tmp_path / "clone"
    dest.mkdir()
    real = source.run_git

    def flaky(repo, *args, **kwargs):
        if args[:2] == ("diff", "--numstat"):
            boom()
        return real(repo, *args, **kwargs)

    monkeypatch.setattr(source, "run_git", flaky)
    base, head = fetch_pull_request(
        PullRequestRef("o", "r", 5), dest, clone_url=str(git_repo), base_branch="main"
    )
    assert (base, head) == ("origin/main", "pr-5")
