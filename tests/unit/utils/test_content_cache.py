"""What a pure function of a file's bytes gave, kept between runs."""

import pytest

from splent_cli.utils import content_cache


@pytest.fixture
def code(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    source = tmp_path / "scanner.py"
    source.write_text("VERSION = 1\n")
    return source


def _count(calls, value):
    def compute():
        calls.append(value)
        return value

    return compute


def test_the_same_bytes_are_computed_once_across_runs(code):
    calls = []
    with content_cache.keeping("scan", str(code)):
        assert content_cache.remembered("scan", b"a", _count(calls, [1])) == [1]
    with content_cache.keeping("scan", str(code)):
        assert content_cache.remembered("scan", b"a", _count(calls, [2])) == [1]
        assert content_cache.remembered("scan", b"b", _count(calls, [3])) == [3]

    assert calls == [[1], [3]]


def test_other_code_starts_afresh_and_drops_the_old(code, tmp_path):
    calls = []
    with content_cache.keeping("scan", str(code)):
        content_cache.remembered("scan", b"a", _count(calls, 1))
    code.write_text("VERSION = 2\n")
    with content_cache.keeping("scan", str(code)):
        content_cache.remembered("scan", b"a", _count(calls, 2))

    assert calls == [1, 2]
    assert len(list((tmp_path / "cache" / "splent" / "content").iterdir())) == 1


def test_outside_a_block_it_just_computes(code):
    calls = []
    content_cache.remembered("scan", b"a", _count(calls, 1))
    content_cache.remembered("scan", b"a", _count(calls, 1))

    assert calls == [1, 1]


def test_a_block_inside_another_is_part_of_it(code):
    calls = []
    with content_cache.keeping("scan", str(code)):
        with content_cache.keeping("scan", str(code)):
            content_cache.remembered("scan", b"a", _count(calls, 1))
        content_cache.remembered("scan", b"a", _count(calls, 1))

    assert calls == [1]


def test_a_damaged_file_is_computed_again(code, tmp_path):
    with content_cache.keeping("scan", str(code)):
        content_cache.remembered("scan", b"a", lambda: 1)
    for kept in (tmp_path / "cache" / "splent" / "content").iterdir():
        kept.write_text("{not json")
    calls = []
    with content_cache.keeping("scan", str(code)):
        assert content_cache.remembered("scan", b"a", _count(calls, 1)) == 1

    assert calls == [1]


def test_past_the_most_only_what_this_run_used_stays(code, monkeypatch):
    monkeypatch.setattr(content_cache, "MOST", 2)
    with content_cache.keeping("scan", str(code)):
        for data in (b"a", b"b"):
            content_cache.remembered("scan", data, lambda: 0)
    with content_cache.keeping("scan", str(code)):
        content_cache.remembered("scan", b"c", lambda: 0)
    calls = []
    with content_cache.keeping("scan", str(code)):
        content_cache.remembered("scan", b"c", _count(calls, "c"))
        content_cache.remembered("scan", b"a", _count(calls, "a"))

    assert calls == ["a"]
