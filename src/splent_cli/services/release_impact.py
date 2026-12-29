"""What a version of a feature does to the products that use it.

Each product is put together in the test lab as it is released, with only
that feature moved to the version, and goes through what its own CI runs:
its pins resolved, its model and contracts checked, its features installed,
its migrations and its tests. A product that fails is run once more as it
is, because a product that already fails is not broken by the version.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from splent_cli.services.test_lab import Lab, Result, Trial
from splent_cli.utils import core_moves
from splent_cli.utils.feature_utils import normalize_namespace, parse_feature_entry
from splent_cli.utils import project_toml

SAFE = "safe"
BROKEN = "broken"
ALREADY = "already failing"
UNKNOWN = "not tested"

#: The columns of the report and the steps each one stands for.
CHECKS = {
    "UVL and contracts": ("validate",),
    "Install": ("derive", "resolve", "install"),
    "Migrations": ("database", "migrate"),
}


@dataclass(frozen=True)
class Target:
    """One product that uses the feature."""

    name: str
    #: The version it pins now, None for a working copy.
    pinned: str | None
    #: Where it is cloned from, None for a product of the workspace.
    clone: dict | None = None
    #: Its folder in the workspace, and the working copies it declares.
    copies: dict[str, Path] = field(default_factory=dict)


def _named(failing: list[dict]) -> str:
    first = failing[0]
    more = f" and {len(failing) - 1} more" if len(failing) > 1 else ""
    return f"{first['feature'] or 'its own tests'} {first['test']}{more}"


@dataclass
class Impact:
    target: Target
    result: Result
    before: Result | None = None
    second: Result | None = None

    @staticmethod
    def _names(result: Result | None) -> set[tuple]:
        failures = result.failures if result else []
        return {(t["feature"], t["level"], t["test"]) for t in failures}

    def _failures_not_in(self, known: set[tuple]) -> list[dict]:
        return [
            t
            for t in self.result.failures
            if (t["feature"], t["level"], t["test"]) not in known
        ]

    @property
    def at_random(self) -> list[dict]:
        """The tests that failed once and passed once with the same code."""
        if self.second is None or self.second.error or not self.second.tested:
            return []
        return self._failures_not_in(
            self._names(self.before) | self._names(self.second)
        )

    @property
    def new_failures(self) -> list[dict]:
        """The tests the version makes fail."""
        random = {(t["feature"], t["level"], t["test"]) for t in self.at_random}
        return self._failures_not_in(self._names(self.before) | random)

    @property
    def verdict(self) -> str:
        if self.result.ok:
            return SAFE
        if self.result.error or self.result.missing:
            return UNKNOWN
        before = self.before
        if before is None:
            return BROKEN
        if before.error:
            return UNKNOWN
        stopped, was = self.result.failed_step, before.failed_step
        if was is not None:
            # As released it does not get further either, so nothing here
            # says what the version does to it.
            return ALREADY
        if stopped is not None or self.new_failures:
            return BROKEN
        if self._names(self.result) & self._names(before):
            return ALREADY
        return SAFE

    @property
    def why(self) -> str:
        result = self.result
        if result.error or result.missing:
            return result.error or "; ".join(result.missing)
        if self.before is not None and self.before.error:
            return self.before.error
        if result.failed_step:
            return f"{result.failed_step['name']}: {result.failed_step['why']}"
        failing = self.new_failures or result.failures
        if not failing:
            return ""
        if self.verdict == SAFE:
            return f"at random, fails and passes: {_named(failing)}"
        return _named(failing)

    @property
    def moved(self) -> list[str]:
        """The framework or the CLI the version changes under the product. What
        the product already does on its own is not the version's doing."""
        was = self.before.moved if self.before else []
        return [core_moves.sentence(m) for m in self.result.moved if m not in was]

    def check(self, name: str) -> str:
        """``pass``, ``FAIL`` or ``-`` for a column of the report."""
        stopped = self.result.failed_step
        if name == "Tests":
            if not self.result.tested:
                return "-"
            return "FAIL" if stopped or self.result.failures else "pass"
        names = CHECKS[name]
        if stopped and stopped["name"] in names:
            return "FAIL"
        ran = {s["name"] for s in self.result.steps if s["ok"]}
        return "pass" if names[-1] in ran else "-"


def _pin_in(entries: Sequence[str], package: str) -> tuple[bool, str | None]:
    for entry in entries:
        _, name, version = parse_feature_entry(entry)
        if name == package:
            return True, version
    return False, None


def published_targets(index: dict, namespace: str, package: str) -> list[Target]:
    """The products of the marketplace that use the feature."""
    found = []
    for product in index.get("products", []):
        for feature in product.get("features", []):
            if feature.get("package") == package and normalize_namespace(
                feature.get("org") or ""
            ) == normalize_namespace(namespace):
                path = "/".join(product["ref"].split("/")[-2:])
                found.append(
                    Target(
                        product["name"],
                        feature.get("version"),
                        {
                            "url": f"https://{product['host']}/{path}.git",
                            "ref": product.get("version"),
                        },
                    )
                )
                break
    return found


def workspace_targets(workspace: Path, package: str) -> list[Target]:
    """The products at the workspace root that use the feature, as they are
    on disk, with the working copies they declare."""
    from splent_cli.utils.feature_utils import editable_feature_dir
    from splent_cli.utils.workspace_entities import scan

    found = []
    for product in scan(workspace).products:
        path = Path(workspace) / product.folder
        with open(path / "pyproject.toml", "rb") as f:
            splent = project_toml.load(f).get("tool", {}).get("splent", {})
        entries = [
            e
            for key in ("features", "features_dev", "features_prod")
            for e in splent.get(key, []) or []
        ]
        declared, version = _pin_in(entries, package)
        if not declared:
            continue
        copies = {}
        for entry in entries:
            _, name, pinned = parse_feature_entry(entry)
            if pinned is None and name != package:
                editable = editable_feature_dir(str(workspace), name)
                if editable:
                    copies[name] = Path(editable)
        found.append(Target(product.folder, version, None, {"": path, **copies}))
    return found


def _trial(
    target: Target,
    package: str,
    entry: str | None,
    copy: Path | None,
    levels: Sequence[str],
    jobs: int,
) -> Trial:
    copies = {k: v for k, v in target.copies.items() if k}
    if copy is not None and entry is not None:
        copies[package] = copy
    return Trial(
        label=target.name,
        spec={
            "product": target.name,
            "clone": target.clone,
            "replace": {package: entry} if entry else {},
            "levels": list(levels),
            "jobs": jobs,
        },
        copies=copies,
        product=target.copies.get(""),
    )


def assess(
    lab: Lab,
    targets: Sequence[Target],
    package: str,
    entry: str,
    copy: Path | None,
    current: Callable[[Target], Path | None],
    levels: Sequence[str],
    jobs: int,
    on_done: Callable[[Impact], None] | None = None,
    say: Callable[[str], None] | None = None,
) -> list[Impact]:
    """What moving PACKAGE to ENTRY does to each of TARGETS. COPY is the
    working copy ENTRY stands for, None for a release. CURRENT gives the
    working copy a product uses today, for the run of the product as it is."""
    results = lab.run_all(
        [_trial(t, package, entry, copy, levels, jobs) for t in targets]
    )
    found = [Impact(t, r) for t, r in zip(targets, results)]
    failing = [
        i for i in found if not (i.result.ok or i.result.error or i.result.missing)
    ]
    if failing and say:
        say(
            f"{len(failing)} product(s) failed. Running them as they are, to know "
            "whether they failed already"
        )
    again = []
    for impact in failing:
        trial = _trial(impact.target, package, None, None, levels, jobs)
        editable = current(impact.target)
        if editable is not None:
            trial.copies[package] = editable
        again.append(trial)
    for impact, before in zip(failing, lab.run_all(again)):
        impact.before = before
    # A test that fails now and passed before may fail at random. Only one that
    # fails twice is the version's doing.
    doubtful = [
        i for i in failing if i.verdict == BROKEN and i.result.failed_step is None
    ]
    if doubtful and say:
        say(f"Running {len(doubtful)} of them again with the version, to be sure")
    repeated = lab.run_all(
        [_trial(i.target, package, entry, copy, levels, jobs) for i in doubtful]
    )
    for impact, second in zip(doubtful, repeated):
        impact.second = second
    for impact in found:
        if on_done:
            on_done(impact)
    return found
