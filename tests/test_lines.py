import pytest

from pr_reviewer.change.lines import split_lines


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", []),
        ("\n", [""]),
        ("a\nb\n", ["a", "b"]),
        ("a\nb", ["a", "b"]),
        ("a\n\nb\n", ["a", "", "b"]),
        ("a\r\nb\r\n", ["a", "b"]),
        ("a\x0cb\nc\n", ["a\x0cb", "c"]),
        ("a\x0bb\x1cc\x1dd\x1ee\x85f g h\n", ["a\x0bb\x1cc\x1dd\x1ee\x85f g h"]),
        ("lone\rcr\n", ["lone\rcr"]),
    ],
)
def test_split_lines_matches_git_numbering(text, expected):
    assert split_lines(text) == expected
