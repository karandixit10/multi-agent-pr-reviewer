import pytest
from conftest import git

from pr_reviewer.git_diff import GitError, load_review_context, parse_diff

SAMPLE_DIFF = """\
diff --git a/src/calc.py b/src/calc.py
index 1111111..2222222 100644
--- a/src/calc.py
+++ b/src/calc.py
@@ -1,4 +1,5 @@
 def add(a, b):
-    return a - b
+    return a + b
+
 
 def sub(a, b):
@@ -10,2 +11,3 @@ def mul(a, b):
     return a * b
+++ this added line starts with two plus signs
 # end
diff --git a/gone.py b/gone.py
deleted file mode 100644
index 3333333..0000000
--- a/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-print("gone")
diff --git a/image.png b/image.png
index 4444444..5555555 100644
Binary files a/image.png and b/image.png differ
diff --git "a/dir/caf\\303\\251.py" "b/dir/caf\\303\\251.py"
new file mode 100644
index 0000000..6666666
--- /dev/null
+++ "b/dir/caf\\303\\251.py"
@@ -0,0 +1,2 @@
+x = 1
+y = 2
\\ No newline at end of file
"""


def test_parse_diff_keeps_only_existing_text_files():
    parsed = dict(parse_diff(SAMPLE_DIFF))
    assert list(parsed) == ["src/calc.py", "dir/café.py"]


def test_parse_diff_tracks_new_file_line_numbers():
    hunks = dict(parse_diff(SAMPLE_DIFF))["src/calc.py"]
    assert [(h.new_start, h.new_count) for h in hunks] == [(1, 5), (11, 3)]
    assert hunks[0].added_lines == [2, 3]
    assert hunks[1].added_lines == [12]
    assert "++ this added line" in hunks[1].text


def test_parse_diff_handles_new_file_and_no_newline_marker():
    hunks = dict(parse_diff(SAMPLE_DIFF))["dir/café.py"]
    assert hunks[0].added_lines == [1, 2]
    assert hunks[0].text.endswith("\\ No newline at end of file")


def test_load_review_context_from_repo(git_repo):
    context = load_review_context(git_repo, "main", "feature")
    assert [f.path for f in context.files] == ["app.py", "new.py"]
    app = context.file("app.py")
    assert app.changed_lines == {5}
    assert app.source.splitlines()[4].strip().startswith('query = f"SELECT')
    assert context.file("new.py").source == "VALUE = 1\n"


def test_load_review_context_with_no_changes(git_repo):
    assert load_review_context(git_repo, "feature", "feature").files == []


@pytest.mark.parametrize("ref", ["does-not-exist", "--output=/tmp/x", ""])
def test_load_review_context_rejects_bad_refs(git_repo, ref):
    with pytest.raises(GitError):
        load_review_context(git_repo, ref, "feature")


def test_sensitive_files_are_withheld_from_the_context(git_repo):
    (git_repo / ".env").write_text("API_KEY=sk-secret-value\n")
    (git_repo / "server.pem").write_text("secretkey\n")
    (git_repo / ".env.example").write_text("API_KEY=changeme\n")
    git(git_repo, "add", "-f", ".")
    git(git_repo, "commit", "-q", "-m", "secrets")

    context = load_review_context(git_repo, "main", "feature")
    assert sorted(context.withheld) == [".env", "server.pem"]
    assert [f.path for f in context.files] == [".env.example", "app.py", "new.py"]
    assert "sk-secret-value" not in context.model_dump_json()


def test_skipped_files_are_recorded_with_reasons(git_repo):
    context = load_review_context(git_repo, "main", "feature")
    skipped = {s.path: s.reason for s in context.skipped}
    assert skipped == {
        "old.py": "deleted",
        "logo.bin": "binary file or no line changes",
    }


def test_pure_rename_is_reported_as_skipped(git_repo):
    git(git_repo, "mv", "tests/test_app.py", "tests/test_renamed.py")
    git(git_repo, "commit", "-q", "-m", "rename")
    context = load_review_context(git_repo, "main", "feature")
    skipped = {s.path for s in context.skipped}
    assert "tests/test_renamed.py" in skipped
    assert "tests/test_app.py" not in skipped
    assert "tests/test_renamed.py" not in {f.path for f in context.files}


def test_submodule_change_is_skipped_instead_of_aborting_the_review(git_repo):
    commit = git(git_repo, "rev-parse", "HEAD").strip()
    git(git_repo, "update-index", "--add", "--cacheinfo", f"160000,{commit},vendor/lib")
    git(git_repo, "commit", "-q", "-m", "add submodule")

    context = load_review_context(git_repo, "main", "feature")

    assert [f.path for f in context.files] == ["app.py", "new.py"]
    skipped = {s.path: s.reason for s in context.skipped}
    assert skipped["vendor/lib"] == "submodule or unreadable file"


def test_line_numbers_survive_form_feeds_and_unicode_separators(git_repo):
    base = "".join(f"row {i}\x0cx y\n" for i in range(1, 31))
    (git_repo / "legacy.txt").write_text(base, encoding="utf-8")
    git(git_repo, "add", "legacy.txt")
    git(git_repo, "commit", "-q", "-m", "legacy")
    before = git(git_repo, "rev-parse", "HEAD").strip()
    changed = base.replace("row 28\x0c", "row 28 CHANGED\x0c")
    (git_repo / "legacy.txt").write_text(changed, encoding="utf-8")
    git(git_repo, "commit", "-q", "-am", "change line 28")

    context = load_review_context(git_repo, before, "feature")
    legacy = context.file("legacy.txt")

    assert legacy.changed_lines == {28}
    assert (legacy.hunks[0].new_start, legacy.hunks[0].new_count) == (25, 6)
    assert legacy.hunks[0].text.endswith("row 30\x0cx y")
