"""Fetch a GitHub pull request into a throwaway local clone.

Nothing from the pull request is checked out or executed: the clone has no
working tree, and the review reads Git objects only.
"""

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from pr_reviewer.change.git_diff import GitError, run_git

_URL = re.compile(
    r"^https://github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/pull/(?P<number>\d+)"
    r"(?:[/?#].*)?$"
)
_SHORT = re.compile(r"^(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)#(?P<number>\d+)$")


# Above this many files the prefetch could download a very large repository, so
# agents fall back to path-scoped searches instead.
MAX_PREFETCH_FILES = 3000


@dataclass(frozen=True)
class PullRequestRef:
    owner: str
    repo: str
    number: int

    @property
    def clone_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}.git"

    def __str__(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"


def parse_pr_ref(text: str) -> PullRequestRef | None:
    """Parse a GitHub PR URL or ``owner/repo#123``; ``None`` if it is neither."""
    text = text.strip()
    match = _URL.match(text) or _SHORT.match(text)
    if match is None:
        return None
    return PullRequestRef(
        match["owner"], match["repo"].removesuffix(".git"), int(match["number"])
    )


def pr_base_branch(ref: PullRequestRef) -> str | None:
    """Ask the GitHub API which branch the PR targets; ``None`` if unavailable."""
    request = urllib.request.Request(
        f"https://api.github.com/repos/{ref.owner}/{ref.repo}/pulls/{ref.number}",
        headers={"Accept": "application/vnd.github+json"},
    )
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.load(response)
        name = data["base"]["ref"]
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        return None
    return name if isinstance(name, str) and name else None


def fetch_pull_request(
    ref: PullRequestRef,
    dest: Path,
    *,
    clone_url: str | None = None,
    base_branch: str | None = None,
) -> tuple[str, str]:
    """Fetch the PR head and its base branch into ``dest``.

    Returns ``(base, head)`` revision names usable with ``load_review_context``.
    The clone is blobless, so file contents are downloaded only when read.
    """
    url = clone_url or ref.clone_url
    base_branch = base_branch or pr_base_branch(ref)
    run_git(dest, "init", "-q")
    # A blobless fetch can leave a commit-graph naming a commit this clone does
    # not have, which makes ``git grep`` fail with "repo corruption". Nothing
    # here needs the graph, so never write or read one.
    run_git(dest, "config", "core.commitGraph", "false")
    run_git(dest, "config", "fetch.writeCommitGraph", "false")
    run_git(dest, "remote", "add", "origin", url)
    if base_branch is None:
        out = run_git(dest, "ls-remote", "--symref", "origin", "HEAD", timeout=120)
        match = re.match(rb"ref: refs/heads/(\S+)\tHEAD", out)
        if match is None:
            raise GitError(f"could not find the default branch of {ref.owner}/{ref.repo}")
        base_branch = match.group(1).decode()
    head = f"pr-{ref.number}"
    try:
        run_git(
            dest,
            "fetch",
            "-q",
            "--filter=blob:none",
            "origin",
            f"+refs/heads/{base_branch}:refs/remotes/origin/{base_branch}",
            f"+refs/pull/{ref.number}/head:refs/heads/{head}",
            timeout=600,
        )
    except GitError as exc:
        raise GitError(
            f"could not fetch {ref} (is it a public repository and an existing PR?): {exc}"
        ) from exc
    _prefetch_head_files(dest, head)
    return f"origin/{base_branch}", head


def _prefetch_head_files(dest: Path, head: str) -> None:
    """Download every file at ``head`` in one batch so ``git grep`` works.

    In a blobless clone ``git grep`` fetches missing files one request at a
    time, which takes minutes. Diffing against the empty tree makes git fetch
    them together. Best effort: on failure searches just stay slow or scoped.
    """
    try:
        listing = run_git(dest, "ls-tree", "-r", "--name-only", head)
        if listing.count(b"\n") > MAX_PREFETCH_FILES:
            return
        empty = run_git(dest, "hash-object", "-t", "tree", "/dev/null").decode().strip()
        run_git(dest, "diff", "--numstat", "--no-renames", empty, head, timeout=300)
    except GitError:
        return
