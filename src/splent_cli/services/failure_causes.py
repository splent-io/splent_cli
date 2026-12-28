"""Which feature a failure depends on, from the configurations it shows in.

A test that fails in some configurations and passes in others fails because
of something those configurations share. This finds it by comparing them: a
choice (a feature being there, or not) that every failing configuration has
and no passing one does. When a pair of choices is what they share, the
pair is reported.

It is a correlation until the caller tries it: :func:`candidates` gives the
choices, and changing just one of them in a failing configuration and seeing
the test pass is what confirms the cause.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from splent_cli.services.line_sampling import Configuration

Literal = tuple[str, bool]


@dataclass
class Failure:
    """What failed together: the same tests, in the same configurations."""

    #: The feature whose tests fail, "" for a step of the whole product.
    feature: str
    #: ``unit``, ``integration``, ``functional`` or the step's name.
    where: str
    #: The tests, each with the line that says why.
    tests: dict[str, str]
    failing: list[int]
    passing: list[int]
    #: Choices, or pairs of them, only the failing configurations have.
    causes: list[tuple[Literal, ...]] = field(default_factory=list)
    #: Without causes, pairs of features either of which is enough.
    either: list[tuple[str, str]] = field(default_factory=list)
    #: The one a run without it proved.
    confirmed: tuple[Literal, ...] | None = None

    @property
    def everywhere(self) -> bool:
        """It fails wherever it runs, so the configuration is not why."""
        return not self.passing


def candidates(
    failing: Sequence[Configuration],
    passing: Sequence[Configuration],
    choices: Iterable[str],
) -> list[tuple[Literal, ...]]:
    """The choices every failing configuration has and no passing one does,
    or else the pairs of choices. [] without a passing configuration, which
    leaves nothing to compare with."""
    if not failing or not passing:
        return []
    shared = [
        literal
        for name in sorted(choices)
        for literal in ((name, False), (name, True))
        if all(c.has(literal) for c in failing)
    ]
    single = [(x,) for x in shared if not any(c.has(x) for c in passing)]
    if single:
        return single
    return [
        (x, y)
        for x, y in itertools.combinations(shared, 2)
        if not any(c.has(x) and c.has(y) for c in passing)
    ]


def alternatives(
    failing: Sequence[Configuration],
    passing: Sequence[Configuration],
    choices: Iterable[str],
) -> list[tuple[str, str]]:
    """The pairs of features either of which is enough to fail: every failing
    configuration has one of the two and no passing one has any. Two features
    that lack the same thing look like this."""
    if not failing or not passing:
        return []
    never_passes = [
        name for name in sorted(choices) if not any(name in c.features for c in passing)
    ]
    return [
        (x, y)
        for x, y in itertools.combinations(never_passes, 2)
        if all(x in c.features or y in c.features for c in failing)
        # Each has to explain something the other does not.
        and any(x not in c.features for c in failing)
        and any(y not in c.features for c in failing)
    ]


def group(
    results: Mapping[int, Mapping[tuple[str, str, str], tuple[bool, str]]],
    configurations: Mapping[int, Configuration],
    choices: Iterable[str],
) -> list[Failure]:
    """The failures of a run, each with what it seems to depend on.

    *results* holds, by configuration, whether each (feature, where, test)
    passed and the line it failed with. A test counts only in the
    configurations it ran in.
    """
    ran: dict[tuple[str, str, str], dict[int, tuple[bool, str]]] = {}
    for number, tests in results.items():
        for key, outcome in tests.items():
            ran.setdefault(key, {})[number] = outcome
    grouped: dict[tuple, Failure] = {}
    for (feature, where, test), outcomes in sorted(ran.items()):
        failing = sorted(n for n, (ok, _) in outcomes.items() if not ok)
        if not failing:
            continue
        passing = sorted(n for n, (ok, _) in outcomes.items() if ok)
        key = (feature, where, tuple(failing), tuple(passing))
        if key not in grouped:
            compared = (
                [configurations[n] for n in failing],
                [configurations[n] for n in passing],
                # A feature's own presence says nothing of its tests.
                [c for c in choices if c != feature],
            )
            causes = candidates(*compared)
            grouped[key] = Failure(
                feature,
                where,
                {},
                failing,
                passing,
                causes,
                [] if causes else alternatives(*compared),
            )
        grouped[key].tests[test] = outcomes[failing[0]][1]
    return sorted(grouped.values(), key=lambda f: (-len(f.failing), f.feature, f.where))


def describe(cause: Sequence[Literal]) -> str:
    """``without redis``, ``with mail and without redis``."""
    return " and ".join(
        f"{'with' if present else 'without'} {name}" for name, present in cause
    )


def constraint(feature: str, cause: Sequence[Literal]) -> str:
    """The constraint that would leave the failing configurations out of the
    line, as UVL writes it: ``digest => redis``."""
    left = [feature] if feature else []
    left += [name for name, present in cause if present]
    absent = [name for name, present in cause if not present]
    if absent:
        condition = " & ".join(left)
        wanted = " | ".join(absent)
        if len(absent) > 1:
            wanted = f"({wanted})"
        if len(left) > 1:
            condition = f"({condition})"
        return f"{condition} => {wanted}" if left else wanted
    if len(left) == 1:
        return f"!{left[0]}"
    condition = " & ".join(left[:-1])
    if len(left) > 2:
        condition = f"({condition})"
    return f"{condition} => !{left[-1]}"
