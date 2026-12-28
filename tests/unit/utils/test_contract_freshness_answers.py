"""When feature:xray and product:diagram may ask about stale contracts.

They ask when an answer can be read without blocking: a terminal, or input
that a script already piped in (the docs e2e runner answers this way). They
print the hint instead on /dev/null, a closed stdin or an empty pipe, which is
what CI provides. Asking only on a terminal broke the piped answers the
tutorials rely on; asking always aborted or hung in CI.
"""

import os
import sys

import click
import pytest

from splent_cli.utils import contract_freshness as cf


@pytest.fixture
def stdin_from(monkeypatch):
    opened = []

    def _set(fobj):
        opened.append(fobj)
        monkeypatch.setattr(sys, "stdin", fobj)
        monkeypatch.setattr(cf, "_stdin_is_tty", lambda: False)

    yield _set
    for f in opened:
        try:
            f.close()
        except OSError:
            pass


class TestCanAnswer:
    def test_dev_null_cannot_answer(self, stdin_from):
        stdin_from(open(os.devnull))
        assert cf._can_answer() is False

    def test_a_pipe_holding_an_answer_can(self, stdin_from):
        r, w = os.pipe()
        os.write(w, b"y\n")
        os.close(w)
        stdin_from(os.fdopen(r))
        assert cf._can_answer() is True

    def test_an_empty_open_pipe_cannot_and_does_not_block(self, stdin_from):
        r, w = os.pipe()
        stdin_from(os.fdopen(r))
        try:
            assert cf._can_answer() is False
        finally:
            os.close(w)

    def test_a_stdin_without_a_file_descriptor_cannot(self, stdin_from):
        import io

        stdin_from(io.StringIO("y\n"))
        assert cf._can_answer() is False

    def test_a_terminal_can(self, monkeypatch):
        monkeypatch.setattr(cf, "_stdin_is_tty", lambda: True)
        assert cf._can_answer() is True


def _stale_feature(workspace):
    feature = workspace / "splent_feature_demo"
    pkg = feature / "src" / "splent_io" / "splent_feature_demo"
    pkg.mkdir(parents=True)
    (feature / "pyproject.toml").write_text('[project]\nname = "splent_feature_demo"\n')
    old = 1_000_000
    os.utime(feature / "pyproject.toml", (old, old))
    (pkg / "routes.py").write_text("x = 1\n")
    return feature


def test_end_of_input_counts_as_no(tmp_path, monkeypatch, capsys):
    _stale_feature(tmp_path)
    monkeypatch.setattr(cf, "_can_answer", lambda: True)

    def _abort(*a, **k):
        raise click.Abort()

    monkeypatch.setattr(click, "confirm", _abort)
    updated = cf.check_and_refresh_contracts(
        str(tmp_path), ["splent_io/splent_feature_demo"]
    )
    assert updated == []
    assert "Run: splent feature:contract <feature> --write" in capsys.readouterr().out


def test_dev_null_gets_the_hint_without_a_prompt(
    tmp_path, monkeypatch, capsys, stdin_from
):
    _stale_feature(tmp_path)
    stdin_from(open(os.devnull))
    called = []
    monkeypatch.setattr(click, "confirm", lambda *a, **k: called.append(1) or True)
    updated = cf.check_and_refresh_contracts(
        str(tmp_path), ["splent_io/splent_feature_demo"]
    )
    assert updated == [] and called == []
    assert "Run: splent feature:contract" in capsys.readouterr().out
