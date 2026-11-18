"""The ``[✔]``/``[⚠]``/``[✖]`` lines of the check commands, counted.

Six check commands printed them through helpers of their own, written four
ways: counted or not, indented or not, with a hint below or without.
"""

from __future__ import annotations

import click


class Tally:
    """Print the outcome of each check and count them.

    *labels* mark a pass, a warning and a failure; *indent* goes before every
    line; a hint goes dimmed on the line below its warning or failure.
    """

    def __init__(self, labels: tuple[str, str, str] = ("✔", "⚠", "✖"), indent="  "):
        self.labels = labels
        self.indent = indent
        self.passed = self.warned = self.failed = 0

    def _line(self, label: str, colour: str, text: str, hint: str) -> None:
        click.echo(click.style(f"{self.indent}[{label}] ", fg=colour) + text)
        if hint:
            click.secho(hint, fg="bright_black")

    def ok(self, text: str) -> None:
        self.passed += 1
        self._line(self.labels[0], "green", text, "")

    def warn(self, text: str, hint: str = "") -> None:
        self.warned += 1
        self._line(self.labels[1], "yellow", text, hint)

    def fail(self, text: str, hint: str = "") -> None:
        self.failed += 1
        self._line(self.labels[2], "red", text, hint)

    def exit_if_failed(self) -> None:
        """Say how many checks failed and exit with 1, when any did."""
        if self.failed:
            click.secho(f"  {self.failed} check(s) failed.", fg="red")
            raise SystemExit(1)
