"""Tally: the outcome lines of the check commands, and their counts."""

import click
import pytest
from click.testing import CliRunner

from splent_cli.utils.check_tally import Tally


def _output(fn) -> tuple[str, int]:
    @click.command()
    def cmd():
        fn()

    result = CliRunner().invoke(cmd)
    return result.output, result.exit_code


def test_lines_are_marked_indented_and_counted():
    tally = Tally()

    def run():
        tally.ok("docker found")
        tally.warn("compose v1")
        tally.fail("daemon down")
        tally.fail("socket closed")

    out, _ = _output(run)

    assert out.splitlines() == [
        "  [✔] docker found",
        "  [⚠] compose v1",
        "  [✖] daemon down",
        "  [✖] socket closed",
    ]
    assert (tally.passed, tally.warned, tally.failed) == (1, 1, 2)


def test_labels_and_indent_are_the_callers():
    tally = Tally(labels=("OK", "WARN", "FAIL"), indent="")

    out, _ = _output(lambda: (tally.ok("a"), tally.warn("b"), tally.fail("c")))

    assert out.splitlines() == ["[OK] a", "[WARN] b", "[FAIL] c"]


def test_a_hint_goes_on_the_line_below():
    tally = Tally(indent="")

    out, _ = _output(lambda: tally.fail("token not set", "   Run tokens:setup."))

    assert out.splitlines() == ["[✖] token not set", "   Run tokens:setup."]


def test_exit_if_failed_says_how_many_and_exits_1():
    tally = Tally()

    def run():
        tally.ok("fine")
        tally.fail("broken")
        tally.fail("broken too")
        tally.exit_if_failed()
        click.echo("not reached")

    out, code = _output(run)

    assert code == 1
    assert "2 check(s) failed." in out
    assert "not reached" not in out


@pytest.mark.parametrize("warnings", [0, 1])
def test_exit_if_failed_lets_passes_and_warnings_through(warnings):
    tally = Tally()

    def run():
        tally.ok("fine")
        for _ in range(warnings):
            tally.warn("odd")
        tally.exit_if_failed()
        click.echo("reached")

    out, code = _output(run)

    assert code == 0
    assert "reached" in out
