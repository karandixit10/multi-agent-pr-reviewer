import pytest
from conftest import git

from pr_reviewer.agents.tools import (
    MAX_LIST_ENTRIES,
    MAX_OUTPUT_CHARS,
    MAX_SEARCH_LINES,
    RepoTools,
    ToolError,
)
from pr_reviewer.change.git_diff import load_review_context


def test_read_file_numbers_lines_and_respects_range(repo_tools):
    output = repo_tools.call(
        "read_file", {"path": "app.py", "start_line": 4, "end_line": 5}
    )
    assert output.splitlines() == [
        "app.py lines 4-5 of 10",
        "    4  def find_user(conn, name):",
        "    5      query = f\"SELECT * FROM users WHERE name = '{name}'\"",
    ]


def test_read_file_reads_unchanged_files_at_head(repo_tools):
    output = repo_tools.call("read_file", {"path": "./tests/test_app.py"})
    assert "from app import find_user" in output


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"path": "../secret"}, "invalid path"),
        ({"path": "/etc/passwd"}, "invalid path"),
        ({"path": "--help"}, "invalid path"),
        ({"path": "old.py"}, "file not found"),
        ({"path": "logo.bin"}, "binary file"),
        ({"path": "app.py", "start_line": 50}, "only 10 lines"),
        ({"path": "app.py", "start_line": 0}, "positive integer"),
        ({}, "missing arguments: path"),
        ({"path": "app.py", "mode": "w"}, "unexpected arguments: mode"),
    ],
)
def test_read_file_errors(repo_tools, arguments, message):
    with pytest.raises(ToolError, match=message):
        repo_tools.call("read_file", arguments)


def test_search_code(repo_tools):
    output = repo_tools.call("search_code", {"pattern": r"find_user\("})
    assert output.splitlines() == [
        "app.py:4:def find_user(conn, name):",
        "tests/test_app.py:4:def test_find_user(conn):",
        'tests/test_app.py:5:    assert find_user(conn, "alice")',
    ]
    scoped = repo_tools.call("search_code", {"pattern": "find_user", "path": "tests"})
    assert all(line.startswith("tests/") for line in scoped.splitlines())
    assert (
        repo_tools.call("search_code", {"pattern": "no_such_symbol"}) == "No matches."
    )


def test_list_files_and_get_diff(repo_tools):
    assert repo_tools.call("list_files", {}).splitlines() == [
        "app.py",
        "logo.bin",
        "new.py",
        "tests/test_app.py",
    ]
    assert repo_tools.call("list_files", {"path": "tests"}) == "tests/test_app.py"
    assert '+    query = f"SELECT' in repo_tools.call("get_diff", {"path": "app.py"})
    with pytest.raises(ToolError, match="not changed"):
        repo_tools.call("get_diff", {"path": "tests/test_app.py"})


def test_unknown_tool(repo_tools):
    with pytest.raises(ToolError, match="unknown tool"):
        repo_tools.call("write_file", {"path": "app.py"})


SECRET_FILES = {
    ".env": "API_KEY=sk-secret-value\n",
    "config/prod.pem": "-----BEGIN PRIVATE KEY-----\nsecretkey\n",
    "deploy/id_rsa": "secretkey\n",
    ".aws/config": "secretkey\n",
    ".env.example": "API_KEY=changeme\n",
}


@pytest.fixture
def secret_repo_tools(git_repo):
    for name, text in SECRET_FILES.items():
        path = git_repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(git_repo, "add", "-f", ".")
    git(git_repo, "commit", "-q", "-m", "add secrets")
    return RepoTools(git_repo, load_review_context(git_repo, "main", "feature"))


@pytest.mark.parametrize(
    "path", [".env", "config/prod.pem", "deploy/id_rsa", ".aws/config"]
)
def test_secret_files_cannot_be_read(secret_repo_tools, path):
    with pytest.raises(ToolError, match="access denied"):
        secret_repo_tools.call("read_file", {"path": path})
    with pytest.raises(ToolError, match="access denied"):
        secret_repo_tools.call("read_file", {"path": f"./{path}"})


def test_secret_files_are_hidden_from_search_and_listing(secret_repo_tools):
    found = secret_repo_tools.call("search_code", {"pattern": "secret"})
    assert "sk-secret-value" not in found and "secretkey" not in found
    assert found == "No matches."
    with pytest.raises(ToolError, match="access denied"):
        secret_repo_tools.call("search_code", {"pattern": "secret", "path": ".env"})

    listing = secret_repo_tools.call("list_files", {})
    assert ".env" not in listing.splitlines()
    assert "id_rsa" not in listing and "prod.pem" not in listing
    assert ".env.example" in listing.splitlines()


def test_templates_remain_readable(secret_repo_tools):
    assert "changeme" in secret_repo_tools.call("read_file", {"path": ".env.example"})


def test_search_handles_unusual_paths(git_repo):
    (git_repo / "we:ird.txt").write_text("needle here\n")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", "odd")
    tools = RepoTools(git_repo, load_review_context(git_repo, "main", "feature"))
    found = tools.call("search_code", {"pattern": "needle"})
    assert "we:ird.txt:1:needle here" in found


def test_read_file_end_before_start_and_empty_file(git_repo):
    (git_repo / "empty.py").write_text("")
    git(git_repo, "add", "empty.py")
    git(git_repo, "commit", "-q", "-m", "empty")
    tools = RepoTools(git_repo, load_review_context(git_repo, "main", "feature"))

    assert tools.call("read_file", {"path": "empty.py"}) == "empty.py is empty."
    with pytest.raises(ToolError, match="end_line is before start_line"):
        tools.call("read_file", {"path": "app.py", "start_line": 5, "end_line": 2})


@pytest.mark.parametrize("pattern", ["(", "[a"])
def test_invalid_regex_is_a_tool_error_not_a_crash(repo_tools, pattern):
    with pytest.raises(ToolError, match="git grep failed"):
        repo_tools.call("search_code", {"pattern": pattern})


def test_search_and_listing_are_capped_with_a_marker(git_repo):
    (git_repo / "many.txt").write_text("hit\n" * 250)
    for i in range(320):
        (git_repo / f"file{i}.txt").write_text("hit\n")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", "many files")
    tools = RepoTools(git_repo, load_review_context(git_repo, "main", "feature"))

    found = tools.call("search_code", {"pattern": "hit"}).splitlines()
    assert len(found) == MAX_SEARCH_LINES + 1
    assert found[-1] == "[... 470 more matches ...]"

    listed = tools.call("list_files", {}).splitlines()
    assert len(listed) == MAX_LIST_ENTRIES + 1
    assert listed[-1].startswith("[... ") and listed[-1].endswith(" more files ...]")


def test_tool_output_is_truncated_at_the_character_cap(git_repo):
    (git_repo / "wide.txt").write_text(("x" * 200 + "\n") * 300)
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", "wide")
    tools = RepoTools(git_repo, load_review_context(git_repo, "main", "feature"))

    output = tools.call("read_file", {"path": "wide.txt"})
    assert output.endswith("\n[... output truncated ...]")
    assert len(output) <= MAX_OUTPUT_CHARS + len("\n[... output truncated ...]")
