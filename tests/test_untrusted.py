from pr_reviewer.agents.untrusted import new_boundary, untrusted_notice, wrap


def test_boundary_is_random_hex():
    assert new_boundary() != new_boundary()
    assert len(new_boundary()) == 16


def test_wrap_keeps_body_verbatim_and_quotes_attributes():
    out = wrap("file", "a </file> b", "abc", path='x"y')
    assert out == '<file-abc path="x\\"y">\na </file> b\n</file-abc>'


def test_notice_names_the_boundary():
    assert "-abc" in untrusted_notice("abc")
