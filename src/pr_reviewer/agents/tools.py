"""Read-only repository tools exposed to agents.

Everything is read from Git objects at the head revision, so agents see exactly
the code under review and can never modify or execute it.
"""

from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

from pr_reviewer.change.git_diff import GitError, run_git
from pr_reviewer.change.lines import split_lines
from pr_reviewer.change.sensitive import is_sensitive_path
from pr_reviewer.models import ReviewContext

MAX_OUTPUT_CHARS = 20_000
MAX_READ_LINES = 400
MAX_LIST_ENTRIES = 300
MAX_SEARCH_LINES = 100


class ToolError(Exception):
    """A tool failure reported back to the agent instead of aborting the run."""


def _cap(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[... output truncated ...]"


def _clean_path(path: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(path, str):
        raise ToolError("path must be a string")
    path = path.strip()
    if not path:
        if allow_empty:
            return ""
        raise ToolError("path is required")
    parts = PurePosixPath(path).parts
    if path.startswith(("/", "-")) or ".." in parts or "\0" in path:
        raise ToolError(f"invalid path: {path!r}")
    return str(PurePosixPath(*parts)) if parts else ""


def _refuse_sensitive(path: str) -> None:
    if is_sensitive_path(path):
        raise ToolError(f"access denied: {path} may contain secrets")


def _optional_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ToolError(f"{name} must be a positive integer")
    return value


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


_PATH = {"type": "string", "description": "Repository-relative path."}

DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "read_file",
        "description": (
            "Read a file at the head revision with line numbers. "
            f"Returns at most {MAX_READ_LINES} lines per call."
        ),
        "input_schema": _schema(
            {
                "path": _PATH,
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            ["path"],
        ),
    },
    {
        "name": "search_code",
        "description": (
            "Search tracked files at the head revision with an extended regular "
            "expression. Returns path:line:text matches."
        ),
        "input_schema": _schema(
            {
                "pattern": {"type": "string"},
                "path": {**_PATH, "description": "Optional directory or file."},
            },
            ["pattern"],
        ),
    },
    {
        "name": "list_files",
        "description": "List tracked files at the head revision under a directory.",
        "input_schema": _schema(
            {"path": {**_PATH, "description": "Optional directory."}}, []
        ),
    },
    {
        "name": "get_diff",
        "description": "Show the full diff of one changed file.",
        "input_schema": _schema({"path": _PATH}, ["path"]),
    },
]

_SCHEMAS = {d["name"]: d["input_schema"] for d in DEFINITIONS}


class RepoTools:
    def __init__(self, repo: Path | str, context: ReviewContext) -> None:
        self.repo = Path(repo)
        self.context = context
        self._handlers: dict[str, Callable[..., str]] = {
            "read_file": self.read_file,
            "search_code": self.search_code,
            "list_files": self.list_files,
            "get_diff": self.get_diff,
        }

    @property
    def definitions(self) -> list[dict[str, Any]]:
        return DEFINITIONS

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        handler = self._handlers.get(name)
        if handler is None:
            raise ToolError(f"unknown tool: {name}")
        schema = _SCHEMAS[name]
        unexpected = set(arguments) - set(schema["properties"])
        if unexpected:
            raise ToolError(f"unexpected arguments: {', '.join(sorted(unexpected))}")
        missing = set(schema["required"]) - set(arguments)
        if missing:
            raise ToolError(f"missing arguments: {', '.join(sorted(missing))}")
        return _cap(handler(**arguments))

    def _read_source(self, path: str) -> str:
        _refuse_sensitive(path)
        changed = self.context.file(path)
        if changed is not None:
            return changed.source
        try:
            data = run_git(self.repo, "cat-file", "blob", f"{self.context.head}:{path}")
        except GitError:
            raise ToolError(f"file not found at {self.context.head}: {path}") from None
        if b"\0" in data[:8192]:
            raise ToolError(f"binary file: {path}")
        return data.decode("utf-8", "replace")

    def try_read_source(self, path: str) -> str | None:
        """Head-revision text of ``path``, or None if it is missing or off limits."""
        try:
            return self._read_source(_clean_path(path))
        except ToolError:
            return None

    def read_file(
        self, path: str, start_line: int | None = None, end_line: int | None = None
    ) -> str:
        path = _clean_path(path)
        start = _optional_int(start_line, "start_line") or 1
        end = _optional_int(end_line, "end_line")
        lines = split_lines(self._read_source(path))
        if not lines:
            return f"{path} is empty."
        if start > len(lines):
            raise ToolError(f"{path} has only {len(lines)} lines")
        last = min(end or len(lines), len(lines), start + MAX_READ_LINES - 1)
        if last < start:
            raise ToolError("end_line is before start_line")
        body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, last + 1))
        return f"{path} lines {start}-{last} of {len(lines)}\n{body}"

    def search_code(self, pattern: str, path: str | None = None) -> str:
        if not isinstance(pattern, str) or not pattern:
            raise ToolError("pattern is required")
        scope = _clean_path(path or "", allow_empty=True)
        if scope:
            _refuse_sensitive(scope)
        args = ["grep", "-n", "-I", "-z", "-E", "-e", pattern, self.context.head, "--"]
        if scope:
            args.append(scope)
        try:
            raw = run_git(self.repo, *args, ok_codes=(0, 1))
        except GitError as exc:
            raise ToolError(str(exc)) from None
        prefix = f"{self.context.head}:"
        matches = []
        for record in raw.decode("utf-8", "replace").split("\n"):
            # With -z a match is "<rev>:<path>\0<line>\0<text>".
            file_part, sep, rest = record.partition("\0")
            file_path = file_part.removeprefix(prefix)
            if not sep or is_sensitive_path(file_path):
                continue
            line_no, _, text = rest.partition("\0")
            matches.append(f"{file_path}:{line_no}:{text}")
        if not matches:
            return "No matches."
        shown = matches[:MAX_SEARCH_LINES]
        if len(matches) > len(shown):
            shown.append(f"[... {len(matches) - len(shown)} more matches ...]")
        return "\n".join(shown)

    def list_files(self, path: str | None = None) -> str:
        scope = _clean_path(path or "", allow_empty=True)
        args = ["ls-tree", "-r", "--name-only", self.context.head, "--"]
        if scope:
            args.append(scope)
        try:
            raw = run_git(self.repo, *args)
        except GitError as exc:
            raise ToolError(str(exc)) from None
        entries = [
            entry
            for entry in split_lines(raw.decode("utf-8", "replace"))
            if not is_sensitive_path(entry)
        ]
        if not entries:
            return "No files."
        shown = entries[:MAX_LIST_ENTRIES]
        if len(entries) > len(shown):
            shown.append(f"[... {len(entries) - len(shown)} more files ...]")
        return "\n".join(shown)

    def get_diff(self, path: str) -> str:
        path = _clean_path(path)
        _refuse_sensitive(path)
        changed = self.context.file(path)
        if changed is None:
            raise ToolError(f"{path} is not changed in this review")
        return changed.diff_text
