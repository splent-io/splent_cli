"""Testing a sample of a line's configurations, and what their failures share.

The parts live elsewhere: line_sampling picks the configurations, test_lab
derives and tests each, failure_causes compares the ones that fail with the
ones that pass. Here they are put together, for spl:test.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import click

from splent_cli.services import (
    failure_causes,
    line_model,
    line_sampling,
    marketplace,
    spl_store,
)
from splent_cli.services.failure_causes import Failure
from splent_cli.services.line_sampling import Configuration
from splent_cli.services.test_lab import Lab, Result, Trial
from splent_cli.utils.refs import bare_name, short_name

#: The product every configuration is derived as.
PRODUCT = "matrix_app"
#: Runs that try to confirm a cause: per failure, and in all.
TRIES_PER_FAILURE = 3
TRIES = 8


@dataclass
class Line:
    """A product line, ready to derive from."""

    pin: spl_store.SplPin
    uvl: str
    tree: object
    model: line_sampling.LineModel
    index: dict
    #: Working copies tested instead of releases, by package.
    copies: dict[str, Path] = field(default_factory=dict)
    #: The version of each package to test, instead of its newest release.
    versions: dict[str, str] = field(default_factory=dict)

    def entries(self, configuration: Configuration) -> dict[str, list[str]]:
        """The feature lists of the product, in the order of the model."""
        lists: dict[str, list[str]] = {
            "features": [],
            "features_dev": [],
            "features_prod": [],
        }
        for name in sorted(configuration.features):
            attributes = self.tree.attributes[name]
            org, package = attributes.get("org") or "splent-io", attributes["package"]
            released = marketplace.find_feature(self.index, f"{org}/{package}") or {}
            env = released.get("env")
            key = f"features_{env}" if env in ("dev", "prod") else "features"
            if package in self.copies:
                lists[key].append(f"{org}/{package}")
                continue
            version = self.versions.get(package) or released.get("version")
            if not version:
                raise click.ClickException(
                    f"{org}/{package} has no release in the marketplace index. "
                    f"Publish it, or test your working copy with --with "
                    f"{short_name(package)}."
                )
            lists[key].append(f"{org}/{package}@{version}")
        return lists


def _declared(package: str, root: Path) -> dict:
    """The parameters the feature at ROOT declares, by key."""
    from splent_framework.params.schema import read_pyproject

    from splent_cli.utils.io_utils import load_toml

    return read_pyproject(package, load_toml(str(root / "pyproject.toml"))).params


def load(
    workspace: Path,
    name: str,
    index: dict,
    copies: dict[str, Path] | None = None,
    sources: line_model.Sources | None = None,
) -> Line:
    """The line NAME: its model in the workspace, else its published one.

    SOURCES is a model to read instead of either. A working copy in COPIES
    that publishes a model of its own is tested with that one."""
    from splent_cli.commands.uvl.uvl_utils import read_model_tree
    from splent_cli.utils.uvl_params import defaults

    pin = spl_store.read_pin(str(workspace), name)
    published = next((s for s in index.get("spls", []) if s["name"] == name), None)
    if published and not pin.doi and not spl_store.find_uvl(str(workspace), name):
        pin = marketplace.published_pin(published) or pin
    copies = dict(copies or {})
    params = marketplace.index_params(index.get("features", []))
    own = {}
    for package, root in copies.items():
        params.update(_declared(package, root))
        if text := line_model.published_by(root):
            own[short_name(package)] = text
    if sources is None:
        path = spl_store.resolve_uvl(str(workspace), name, pin=pin)
        if own:
            path = spl_store.source_uvl(workspace, name) or path
            sources = line_model.Sources.read(path)
    if sources is not None:
        path = (sources.taking(own, params) if own else sources).whole()
    tree = read_model_tree(path)
    nodes = defaults(tree, params)
    packages = {tree.package(n) for n in tree.attributes}
    for package in copies:
        if package not in packages:
            raise click.ClickException(f"{package} is not a feature of {name}.")
    return Line(
        pin=pin,
        uvl=Path(path).read_text(encoding="utf-8"),
        tree=tree,
        model=line_sampling.load(path, nodes),
        index=index,
        copies=copies,
    )


def trial(
    line: Line,
    configuration: Configuration,
    levels: Sequence[str],
    jobs: int,
    *,
    only: Sequence[str] = (),
) -> Trial:
    entries = line.entries(configuration)
    declared = {bare_name(e) for es in entries.values() for e in es}
    pin = line.pin
    return Trial(
        label=", ".join(sorted(configuration.features)),
        spec={
            "product": PRODUCT,
            "line": {
                "uvl": line.uvl,
                "pin": {
                    "name": pin.name,
                    "doi": pin.doi,
                    "concept_doi": pin.concept_doi,
                    "version": pin.version,
                    "mirror": pin.mirror,
                    "file": pin.file,
                    "description": pin.description,
                },
            },
            "features": entries,
            "levels": list(levels),
            "only": list(only),
            "jobs": jobs,
        },
        copies={p: root for p, root in line.copies.items() if p in declared},
    )


def outcomes(result: Result) -> dict[tuple[str, str, str], tuple[bool, str]]:
    """What a run says: how each test ended, and each step up to the one that
    stopped it. Nothing when the lab could not finish it."""
    if result.error or result.missing:
        return {}
    stopped = result.failed_step
    found = {
        ("", s["name"], s["name"]): (s is not stopped, s["why"]) for s in result.steps
    }
    for test in result.tests:
        if test["outcome"] != "skipped":
            key = (test["feature"], test["level"], test["test"])
            found[key] = (test["outcome"] == "passed", test["why"])
    return found


def failures(
    results: Sequence[Result],
    configurations: Sequence[Configuration],
    choices: Iterable[str],
) -> list[Failure]:
    return failure_causes.group(
        {n: outcomes(r) for n, r in enumerate(results)},
        dict(enumerate(configurations)),
        choices,
    )


def confirm(
    line: Line,
    found: Sequence[Failure],
    configurations: Sequence[Configuration],
    levels: Sequence[str],
    jobs: int,
    lab: Lab,
    say: Callable[[str], None],
) -> int:
    """Try each cause: the failing configuration again with that one choice
    changed. The failure's tests passing there confirm it. Returns how many
    runs it took."""
    plans: list[tuple[Failure, tuple, Trial]] = []
    for failure in found:
        origin = min(
            (configurations[n] for n in failure.failing),
            key=lambda c: (len(c.features), sorted(c.features)),
        )
        for cause in failure.causes[:TRIES_PER_FAILURE]:
            name, present = cause[0]
            keep = [(failure.feature, True)] if failure.feature else []
            keep += [x for other in failure.causes for x in other if x[0] != name]
            changed = line.model.nearest(origin, (name, not present), keep)
            if changed is None or (
                failure.feature and failure.feature not in changed.features
            ):
                continue
            plans.append(
                (
                    failure,
                    cause,
                    trial(
                        line,
                        changed,
                        [failure.where] if failure.feature else levels,
                        jobs,
                        only=[failure.feature] if failure.feature else (),
                    ),
                )
            )
    plans = plans[:TRIES]
    if not plans:
        return 0
    say(f"Changing one choice at a time to confirm the cause, {len(plans)} run(s)")
    for (failure, cause, _), result in zip(plans, lab.run_all([p[2] for p in plans])):
        said = outcomes(result)
        keys = [(failure.feature, failure.where, t) for t in failure.tests]
        if failure.confirmed is None and all(said.get(k, (False,))[0] for k in keys):
            failure.confirmed = cause
    return len(plans)


def index_for(workspace: Path) -> dict:
    from splent_cli.services import workspace_sync

    index, _ = workspace_sync.load_index(workspace)
    if index is None:
        raise click.ClickException(
            "The marketplace index could not be read, so the releases to test "
            f"are not known ({workspace_sync.index_url()})."
        )
    return index


def working_copies(workspace: Path, refs: Iterable[str]) -> dict[str, Path]:
    """The working copies --with names, by package."""
    from splent_cli.utils.feature_utils import (
        editable_feature_dir,
        get_normalize_feature_name_in_splent_format,
        parse_feature_entry,
    )

    found = {}
    for ref in refs:
        package = get_normalize_feature_name_in_splent_format(
            parse_feature_entry(ref)[1]
        )
        path = editable_feature_dir(str(workspace), package)
        if path is None:
            raise click.ClickException(
                f"There is no working copy of {package} in {os.fspath(workspace)}."
            )
        found[package] = Path(path)
    return found
