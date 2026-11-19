"""Read a local Git diff and the head-revision source of changed files.

Only Git plumbing is invoked; reviewed code is never imported or executed.
"""

import ast
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pr_reviewer.change.lines import split_lines
from pr_reviewer.change.sensitive import is_sensitive_path
from pr_reviewer.models import FileDiff, Hunk, ReviewContext, SkippedFile

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class GitError(RuntimeError):
    pass


def run_git(
    repo: Path,
    *args: str,
    ok_codes: tuple[int, ...] = (0,),
    timeout: float = 60,
    env: dict[str, str] | None = None,
) -> bytes:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            check=False,
            timeout=timeout,
            env={**os.environ, **env} if env else None,
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {args[0]} timed out") from exc
    if completed.returncode not in ok_codes:
        message = completed.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"git {args[0]} failed: {message}")
    return completed.stdout


def _verify_commit(repo: Path, ref: str) -> None:
    if not ref or ref.startswith("-"):
        raise GitError(f"invalid revision: {ref!r}")
    run_git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def _unquote_path(raw: str) -> str:
    # Git C-quotes unusual paths and escapes non-ASCII bytes as octal.
    if raw.startswith('"') and raw.endswith('"'):
        return ast.literal_eval("b" + raw).decode("utf-8", "replace")
    return raw


def _strip_prefix(path: str) -> str | None:
    if path == "/dev/null":
        return None
    return path[2:] if path[:2] in ("a/", "b/") else path


@dataclass
class _PendingFile:
    path: str | None = None
    binary: bool = False
    hunks: list[Hunk] = field(default_factory=list)


def parse_diff(diff_text: str) -> list[tuple[str, list[Hunk]]]:
    """Parse unified diff text into ``(path, hunks)`` for files that still exist.

    Deleted and binary files are skipped.
    """
    files: list[_PendingFile] = []
    current: _PendingFile | None = None
    lines = split_lines(diff_text)
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("diff --git "):
            current = _PendingFile()
            files.append(current)
        elif current is None:
            pass
        elif line.startswith("Binary files ") or line == "GIT binary patch":
            current.binary = True
        elif line.startswith("+++ "):
            current.path = _strip_prefix(_unquote_path(line[4:].rstrip("\t")))
        elif match := _HUNK_HEADER.match(line):
            old_left = int(match.group(2) or "1")
            new_start = int(match.group(3))
            new_left = int(match.group(4) or "1")
            new_count = new_left
            body = [line]
            added: list[int] = []
            new_line = new_start
            # Consume by line counts so content such as "+++" is never
            # mistaken for a header.
            while (old_left > 0 or new_left > 0) and i + 1 < len(lines):
                i += 1
                content = lines[i]
                body.append(content)
                marker = content[:1]
                if marker == "+":
                    added.append(new_line)
                    new_line += 1
                    new_left -= 1
                elif marker == "-":
                    old_left -= 1
                elif marker == "\\":
                    continue
                else:
                    new_line += 1
                    new_left -= 1
                    old_left -= 1
            while i + 1 < len(lines) and lines[i + 1].startswith("\\"):
                i += 1
                body.append(lines[i])
            current.hunks.append(
                Hunk(
                    new_start=new_start,
                    new_count=new_count,
                    added_lines=added,
                    text="\n".join(body),
                )
            )
        i += 1

    return [
        (f.path, f.hunks)
        for f in files
        if f.path is not None and not f.binary and f.hunks
    ]


def _changed_paths(repo: Path, diff_range: list[str]) -> list[tuple[str, str]]:
    """``(status, path)`` for every changed file, including renames."""
    raw = run_git(
        repo,
        "diff",
        "--name-status",
        "-z",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        *diff_range,
        "--",
    )
    tokens = raw.decode("utf-8", "replace").split("\0")
    changed: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens) and tokens[i]:
        status = tokens[i]
        if status[0] in "RC":
            changed.append((status[0], tokens[i + 2]))
            i += 3
        else:
            changed.append((status[0], tokens[i + 1]))
            i += 2
    return changed


def _skip_reason(status: str) -> str:
    if status == "D":
        return "deleted"
    return "binary file or no line changes"


_FALLBACK_BASES = ("main", "master", "develop", "trunk")


def _resolves(repo: Path, ref: str) -> bool:
    try:
        _verify_commit(repo, ref)
    except GitError:
        return False
    return True


def detect_base_branch(repo: Path | str) -> str:
    """Guess the branch a change should be compared with.

    Prefers a remote's default branch (``origin/HEAD``), then a local ``main``,
    ``master``, ``develop`` or ``trunk``. Raises ``GitError`` if none exists.
    """
    repo = Path(repo)
    listing = run_git(
        repo, "for-each-ref", "--format=%(refname)", "refs/remotes/*/HEAD"
    ).decode()
    # Try origin first; other remotes are usually forks or mirrors.
    for ref in sorted(listing.split(), key=lambda r: (r != "refs/remotes/origin/HEAD", r)):
        try:
            target = run_git(repo, "symbolic-ref", "--short", ref).decode().strip()
        except GitError:
            continue
        if _resolves(repo, target):
            return target
    for name in _FALLBACK_BASES:
        if _resolves(repo, name):
            return name
    raise GitError("could not detect the base branch; pass --base")


def snapshot_tree(repo: Path, *, include_unstaged: bool) -> str:
    """Write the staged index, or the whole working tree, as a Git tree object.

    The working-tree variant builds a throwaway index, so the real index and
    working files are untouched. It includes new files that are not ignored.
    The only side effect is unreachable objects in the object database.
    """
    if not include_unstaged:
        return run_git(repo, "write-tree").decode().strip()
    with tempfile.TemporaryDirectory() as scratch:
        env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        run_git(repo, "read-tree", "HEAD", env=env)
        run_git(repo, "add", "-A", env=env, timeout=300)
        return run_git(repo, "write-tree", env=env).decode().strip()


def load_review_context(
    repo: Path | str,
    base: str = "main",
    head: str = "HEAD",
    *,
    snapshot: Literal["staged", "worktree"] | None = None,
) -> ReviewContext:
    """Build the reviewer context for ``base...head`` in a local repository.

    With ``snapshot`` the head side is the staged index or the working tree
    instead of a commit, compared with the merge base of ``base`` and HEAD.
    """
    repo = Path(repo)
    _verify_commit(repo, base)
    label = None
    if snapshot is None:
        _verify_commit(repo, head)
        diff_range = [f"{base}...{head}"]
    else:
        _verify_commit(repo, "HEAD")
        merge_base = run_git(repo, "merge-base", base, "HEAD").decode().strip()
        head = snapshot_tree(repo, include_unstaged=snapshot == "worktree")
        diff_range = [merge_base, head]
        label = "working tree" if snapshot == "worktree" else "staged changes"
    raw = run_git(
        repo,
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--unified=3",
        *diff_range,
        "--",
    )
    files = []
    withheld = []
    unreadable: set[str] = set()
    for path, hunks in parse_diff(raw.decode("utf-8", "replace")):
        if is_sensitive_path(path):
            withheld.append(path)
            continue
        try:
            source = run_git(repo, "cat-file", "blob", f"{head}:{path}")
        except GitError:
            # A submodule bump shows up as a text hunk but is not a blob.
            unreadable.add(path)
            continue
        files.append(
            FileDiff(path=path, hunks=hunks, source=source.decode("utf-8", "replace"))
        )
    seen = {f.path for f in files} | set(withheld)
    skipped = [
        SkippedFile(
            path=path,
            reason=(
                "submodule or unreadable file"
                if path in unreadable
                else _skip_reason(status)
            ),
        )
        for status, path in _changed_paths(repo, diff_range)
        if path not in seen
    ]
    return ReviewContext(
        base=base,
        head=head,
        files=files,
        withheld=withheld,
        skipped=skipped,
        label=label,
    )
