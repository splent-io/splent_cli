"""A release of a product line: its features, at versions tested together.

What a product needs from the model is worked out here, once, with the solver:
the features no product can be without and the ones each feature brings. The
result is ``splent.line.toml``, which products carry and the framework reads
without a solver (``splent_framework.utils.product_line``).
"""

import graphlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace

import tomli_w

from splent_cli.services.line_sampling import LineModel


class LineReleaseError(Exception):
    """The release cannot be put together."""


def always_and_needs(model: LineModel) -> tuple[set[str], dict[str, list[str]]]:
    """The features every product has, and what each of the others brings.

    A brings B when no product has A without B, so a chain of constraints, a
    group and a parent all count, however the model writes them.
    """
    from pysat.solvers import Solver

    var = model.variables
    with Solver(name="g4", bootstrap_with=model.clauses) as solver:
        if not solver.solve():
            raise LineReleaseError("The model allows no product.")
        for name in model.features:
            if not solver.solve(assumptions=[var[name]]):
                raise LineReleaseError(f"No product of the model can have {name}.")
        always = {n for n in model.features if not solver.solve([-var[n]])}
        needs = {
            name: [
                other
                for other in model.features
                if other != name
                and other not in always
                and not solver.solve([var[name], -var[other]])
            ]
            for name in model.features
            if name not in always
        }
    return always, needs


def problems(model: LineModel, chosen: set[str]) -> str | None:
    """Why the model does not allow a product with exactly *chosen*, if so."""
    from pysat.solvers import Solver

    literals = [
        model.variables[n] if n in chosen else -model.variables[n]
        for n in model.features
    ]
    with Solver(name="g4", bootstrap_with=model.clauses) as solver:
        if solver.solve(literals):
            return None
        names = {v: n for n, v in model.variables.items()}
        clash = sorted(solver.get_core() or [], key=abs)
    return ", ".join(
        f"{'with' if literal > 0 else 'without'} {names[abs(literal)]}"
        for literal in clash
    )


def common_order(features: Iterable[str], lists: Sequence[Sequence[str]]) -> list[str]:
    """*features* in an order that keeps the one of each of *lists*, the
    order in which the products of the line load theirs today."""
    names = sorted(features)
    after: dict[str, set[str]] = {name: set() for name in names}
    for listed in lists:
        known = [name for name in listed if name in after]
        for before, name in zip(known, known[1:]):
            after[name].add(before)
    try:
        return list(graphlib.TopologicalSorter(after).static_order())
    except graphlib.CycleError as e:
        raise LineReleaseError(
            f"The products load these in opposite orders: {', '.join(e.args[1])}."
        ) from None


def build(
    name: str,
    version: str,
    model: LineModel,
    packages: Mapping[str, str],
    versions: Mapping[str, str],
    pin: Mapping[str, str],
    runtime: Mapping[str, str],
    orders: Sequence[Sequence[str]] = (),
    envs: Mapping[str, str] | None = None,
) -> dict:
    """The release, as ``splent.line.toml`` holds it.

    *packages* and *versions* go by the feature's name in the model. *orders*
    are the lists of the products there already are (:func:`common_order`).
    *envs* says which features are only for ``dev`` or ``prod``.
    """
    missing = sorted(set(model.features) - set(versions))
    if missing:
        raise LineReleaseError(f"No version for {', '.join(missing)}.")
    always, needs = always_and_needs(model)
    features = {}
    for feature in common_order(model.features, orders):
        entry = {"package": packages[feature], "version": versions[feature]}
        if (envs or {}).get(feature) in ("dev", "prod"):
            entry["env"] = envs[feature]
        if feature in always:
            entry["always"] = True
        elif needs[feature]:
            entry["needs"] = needs[feature]
        features[feature] = entry
    return {
        "line": {"name": name, "version": version, "date": date.today().isoformat()},
        "model": dict(pin),
        "runtime": dict(runtime),
        "features": features,
    }


def render(release: Mapping) -> str:
    return (
        "# Written by splent spl:release. The same in every product of the line.\n\n"
        + tomli_w.dumps(release)
    )


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in version.lstrip("v").split(".")[:3])


def reached(version: str, other: str) -> bool:
    """Whether *version* is *other* or a later one."""
    return _numbers(version) >= _numbers(other)


@dataclass(frozen=True)
class Upgrade:
    """A feature that moves from one release of the line to the next."""

    name: str
    old: str
    new: str
    requires: tuple[str, ...] = ()

    @property
    def feature(self):
        """What :mod:`upgrade_trial` asks of an upgrade."""
        return SimpleNamespace(name=self.name, short=self.name)


@dataclass(frozen=True)
class Changes:
    """What a release has that the one before it did not."""

    added: list[str]
    removed: list[str]
    upgrades: list[Upgrade]
    #: Whether something else moved: the model, the framework, what a feature
    #: brings.
    rest: bool

    def __bool__(self) -> bool:
        return bool(self.added or self.removed or self.upgrades or self.rest)

    @property
    def bump(self) -> str:
        """``major`` when a product may have to do something by hand, ``minor``
        when it gets something new, ``patch`` for fixes."""
        moves = [(_numbers(u.old), _numbers(u.new)) for u in self.upgrades]
        if self.removed or any(old[0] != new[0] for old, new in moves):
            return "major"
        if self.added or any(old[1] != new[1] for old, new in moves):
            return "minor"
        return "patch"


def changes(before: Mapping, after: Mapping) -> Changes:
    old, new = before["features"], after["features"]

    def rest(release):
        return (
            release.get("model"),
            release.get("runtime"),
            {
                n: {k: v for k, v in f.items() if k != "version"}
                for n, f in release["features"].items()
            },
        )

    return Changes(
        added=[n for n in new if n not in old],
        removed=[n for n in old if n not in new],
        upgrades=[
            Upgrade(n, old[n]["version"], f["version"], tuple(f.get("needs", ())))
            for n, f in new.items()
            if n in old and old[n]["version"] != f["version"]
        ],
        rest=rest(before) != rest(after),
    )


def next_version(before: str, bump: str) -> str:
    major, minor, patch = _numbers(before)
    return {
        "major": f"{major + 1}.0.0",
        "minor": f"{major}.{minor + 1}.0",
        "patch": f"{major}.{minor}.{patch + 1}",
    }[bump]


def shared_by(products: Mapping[str, Sequence[tuple[str, str]]]) -> dict[str, str]:
    """The version of each feature the products have, ``(name, version)``
    each. Two products with different ones cannot start a line together."""
    found: dict[str, tuple[str, str]] = {}
    for product, features in products.items():
        for name, version in features:
            other, have = found.setdefault(name, (product, version))
            if have != version:
                raise LineReleaseError(
                    f"{other} has {name} {have} and {product} has {version}. Bring "
                    "them to the same version, or start from one of the two."
                )
    return {name: version for name, (_, version) in found.items()}
