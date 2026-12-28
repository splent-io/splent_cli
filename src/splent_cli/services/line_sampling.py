"""Which configurations of a product line are worth testing.

A line has too many configurations to test them all: a model of 39 features
has ten million. Most failures that depend on the configuration come from
one feature being there or not, or from two together, so a sample in which
every possible pair of choices appears at least once finds them with a few
dozen configurations (pairwise, or 2-wise, testing).

Everything here is read from the model with the SAT solver flamapy already
builds, and the same model always gives the same
sample, so a run can be repeated and compared.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

import click

STRATEGIES = ("pairwise", "all", "random")

#: Configurations ``--strategy all`` takes without a --max.
ALL_LIMIT = 200
#: Configurations compared for each one the pairwise sample takes.
CANDIDATES = 40


@dataclass(frozen=True)
class Configuration:
    """One valid selection: the features with a package it has."""

    features: frozenset[str]

    def has(self, literal: tuple[str, bool]) -> bool:
        name, present = literal
        return (name in self.features) is present


@dataclass
class Sample:
    configurations: list[Configuration]
    total: int | None  # valid configurations of the line, parameters aside
    pairs: int  # pairs of choices some configuration has
    covered: int  # the ones this sample has

    @property
    def coverage(self) -> float:
        return self.covered / self.pairs if self.pairs else 1.0


@dataclass
class LineModel:
    """A feature model as clauses, reduced to the features one can test.

    ``features`` are the nodes with a package. ``fixed`` ties the parameter
    nodes to what the features' defaults select, as (parameter node, feature
    or "") pairs: the node follows the feature when the default selects it,
    and is never selected otherwise. A product may set other values, which
    are not sampled.
    """

    clauses: list[list[int]]
    variables: dict[str, int]
    features: list[str]
    fixed: list[tuple[str, str]] = field(default_factory=list)

    def __post_init__(self):
        from pysat.solvers import Solver

        clauses = [list(c) for c in self.clauses]
        for node, feature in self.fixed:
            var = self.variables.get(node)
            if var is None:
                continue
            owner = self.variables.get(feature) if feature else None
            if owner is None:
                clauses.append([-var])
            else:
                clauses += [[-var, owner], [var, -owner]]
        self._solver = Solver(bootstrap_with=clauses)
        if not self._solver.solve():
            raise click.ClickException(
                "The model has no valid configuration"
                + (" with the default values of its parameters." if self.fixed else ".")
            )

    def _lit(self, literal: tuple[str, bool]) -> int:
        name, present = literal
        return self.variables[name] if present else -self.variables[name]

    def allows(self, literals: Iterable[tuple[str, bool]]) -> bool:
        return self._solver.solve(assumptions=[self._lit(x) for x in literals])

    def complete(self, literals: Sequence[tuple[str, bool]]) -> Configuration | None:
        """A configuration with *literals*, or None when no valid one has them.
        What they leave open is decided feature by feature, out when it can."""
        if not self.allows(literals):
            return None
        chosen = list(literals)
        decided = {name for name, _ in chosen}
        for name in self.features:
            if name in decided:
                continue
            out = (name, False)
            chosen.append(out if self.allows([*chosen, out]) else (name, True))
        return Configuration(frozenset(n for n, present in chosen if present))

    def optional(self) -> list[str]:
        """The features some configurations have and others do not."""
        return [
            f
            for f in self.features
            if self.allows([(f, True)]) and self.allows([(f, False)])
        ]

    def nearest(
        self,
        origin: Configuration,
        change: tuple[str, bool],
        keep: Iterable[tuple[str, bool]] = (),
    ) -> Configuration | None:
        """The configuration with *change* that stays closest to *origin*.
        The choices in *keep* are held before any other."""
        if not self.allows([change]):
            return None
        chosen = [change]
        rest = [(f, f in origin.features) for f in self.features if f != change[0]]
        for literal in [*keep, *rest]:
            if literal[0] in {name for name, _ in chosen}:
                continue
            if self.allows([*chosen, literal]):
                chosen.append(literal)
        return self.complete(chosen)


def load(uvl_path: str, defaults: Sequence[dict] = ()) -> LineModel:
    """The model at *uvl_path*. *defaults* is what each parameter node is
    when nothing is configured (uvl_params.defaults)."""
    from splent_cli.commands.uvl.uvl_utils import flama_model, read_model_tree
    from splent_cli.utils.uvl_params import parameter_nodes

    analysis = flama_model(uvl_path)
    sat = analysis._backend("pysat")
    tree = read_model_tree(uvl_path)
    nodes = {n.name for n in parameter_nodes(tree) if not n.package}
    known = {d["node"]: d for d in defaults}
    # A node that holds the choices follows its children, so only the ones
    # a value selects are fixed.
    holders = {tree.parents.get(n) for n in nodes} & nodes
    fixed = []
    for node in sorted(nodes - holders):
        default = known.get(node, {})
        fixed.append(
            (node, default.get("feature", "") if default.get("default") else "")
        )
    return LineModel(
        clauses=[list(c) for c in sat.get_all_clauses()],
        variables=dict(sat.variables),
        features=sorted(n for n in tree.attributes if tree.package(n)),
        fixed=fixed,
    )


def _pairs(model: LineModel, optional: Sequence[str]) -> set:
    """Every pair of choices a valid configuration has."""
    found = set()
    for a, b in itertools.combinations(optional, 2):
        for x, y in itertools.product((True, False), repeat=2):
            pair = ((a, x), (b, y))
            if model.allows(pair):
                found.add(pair)
    return found


def _covered(pairs: set, configuration: Configuration) -> set:
    return {p for p in pairs if configuration.has(p[0]) and configuration.has(p[1])}


def _candidate(
    model: LineModel, missing: Sequence, coin: random.Random
) -> Configuration:
    """A configuration built around the missing pairs, taken in an order of
    chance: each one that fits with those before it is in."""
    chosen: dict[str, bool] = {}
    for pair in coin.sample(missing, len(missing)):
        if any(chosen.get(name, there) is not there for name, there in pair):
            continue
        wider = {**chosen, **dict(pair)}
        if len(wider) > len(chosen) and model.allows(wider.items()):
            chosen = wider
    return model.complete(list(chosen.items()))


def _pairwise(model: LineModel, pairs: set):
    """Configurations that together have every pair, the ones that add most
    first: of CANDIDATES built for the pairs still missing, the one with
    more of them. Chance has a fixed seed, so a model has one sample."""
    coin = random.Random(0)
    missing = set(pairs)
    while missing:
        left = sorted(missing)
        best = max(
            (_candidate(model, left, coin) for _ in range(CANDIDATES)),
            key=lambda c: len(_covered(missing, c)),
        )
        missing -= _covered(missing, best)
        yield best


def _every(model: LineModel, optional: Sequence[str]):
    """Every configuration, by deciding one feature after another."""

    def walk(chosen: list, left: Sequence[str]):
        if not left:
            yield model.complete(chosen)
            return
        for present in (False, True):
            literal = (left[0], present)
            if model.allows([*chosen, literal]):
                yield from walk([*chosen, literal], left[1:])

    yield from walk([], optional)


def _random(model: LineModel, optional: Sequence[str], seed: int):
    """Different configurations, each feature decided by a coin in an order
    of its own. Ends when a long run of tries gives nothing new."""
    coin = random.Random(seed)
    seen: set[Configuration] = set()
    stale = 0
    while stale < 200:
        order = list(optional)
        coin.shuffle(order)
        chosen: list = []
        for name in order:
            literal = (name, coin.random() < 0.5)
            if not model.allows([*chosen, literal]):
                literal = (name, not literal[1])
            chosen.append(literal)
        configuration = model.complete(chosen)
        if configuration in seen:
            stale += 1
            continue
        stale = 0
        seen.add(configuration)
        yield configuration


def sample(
    model: LineModel,
    strategy: str = "pairwise",
    limit: int | None = None,
    *,
    seed: int = 0,
    including: str | None = None,
    total: int | None = None,
) -> Sample:
    """The configurations to test. *including* keeps those with a feature."""
    if including:
        if including not in model.features:
            raise click.ClickException(f"The line has no feature {including}.")
        if not model.allows([(including, True)]):
            raise click.ClickException(
                f"No valid configuration of the line has {including}."
            )
        model = LineModel(
            clauses=[*model.clauses, [model.variables[including]]],
            variables=model.variables,
            features=model.features,
            fixed=model.fixed,
        )
    optional = model.optional()
    pairs = _pairs(model, optional)
    if strategy == "all":
        found = _every(model, optional)
        limit = limit or ALL_LIMIT
    elif strategy == "random":
        found = _random(model, optional, seed)
        limit = limit or 10
    else:
        found = _pairwise(model, pairs) if pairs else _every(model, optional)
    chosen = list(itertools.islice(found, limit))
    covered = set()
    for configuration in chosen:
        covered |= _covered(pairs, configuration)
    return Sample(chosen, total, len(pairs), len(covered))
