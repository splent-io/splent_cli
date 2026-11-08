"""Keep a product's deploy artifacts in step with the releases it pins.

product:build writes what a host and the production image read from the
pinned releases: ``deploy/``, ``splent.contracts.json``, ``docker/spl/``
and ``docker/frontend.lock.json`` (see write_deploy_artifacts). They are versioned with the product, and its
CI regenerates them and fails when the committed ones differ. A release
pinned with --attach, feature:upgrade or a pin edited by hand left them
describing the releases before, until somebody ran product:build again.

The commands that change the selection or the pins (the ones wrapped in
:func:`splent_cli.utils.ci_workflow.keeps_ci_workflows`) call
:func:`keep_in_step` once they succeed. It compares the releases
``splent.contracts.json`` was written from with the ones the pyproject pins
for production, and when they differ writes the artifacts again, as
``product:build --no-image`` does, with one line saying so. product:resolve
is one of those commands, so after a pin edited by hand the command that
fetches it writes them too.

Only a product that already keeps a bundle (``deploy/docker-compose.yml``)
is touched, and the refresh leaves pyproject.toml alone: the framework and
CLI versions in ``[tool.splent.runtime]`` are product:build's to move. A pin
that is not resolved yet, or a production feature without a version, means
the artifacts cannot be written from releases; one line says what to run
instead. Nothing here ever fails the command it follows.
"""

from __future__ import annotations

import contextlib
import io
import json
import os

import click

#: What the refresh writes and the product's CI compares, relative to the
#: product, for the line that says what changed.
CHECKED_PATHS = (
    "deploy",
    "splent.contracts.json",
    "docker/spl",
    "docker/frontend.lock.json",
    "docker/requirements.overrides",
)


def _declared(workspace: str, product: str) -> list[str] | None:
    """The production entries of the product's pyproject, as the build
    normalizes them, or None when it cannot be read."""
    from splent_cli.services import compose
    from splent_cli.utils.feature_utils import read_features_from_data
    from splent_cli.utils.io_utils import load_toml

    pyproject = os.path.join(workspace, product, "pyproject.toml")
    try:
        data = load_toml(pyproject, what="pyproject.toml")
    except (click.ClickException, OSError, SystemExit):
        return None
    return [
        compose.normalize_feature_ref(entry)
        for entry in read_features_from_data(data, "prod")
    ]


def _recorded(product_path: str) -> set[str] | None:
    """The entries splent.contracts.json was written from, or None."""
    from splent_cli.commands.product.product_build import CONTRACTS_SNAPSHOT

    try:
        with open(os.path.join(product_path, CONTRACTS_SNAPSHOT)) as handle:
            snapshot = json.load(handle)
    except (OSError, ValueError):
        return None
    features = snapshot.get("features") if isinstance(snapshot, dict) else None
    if not isinstance(features, dict):
        return None
    return {
        str(item.get("entry"))
        for item in features.values()
        if isinstance(item, dict) and item.get("entry")
    }


def keeps_a_bundle(product_path: str) -> bool:
    """Whether the product versions a deploy bundle product:build wrote."""
    from splent_cli.services import deploy_bundle

    return os.path.isfile(deploy_bundle.compose_file(product_path))


def stale(workspace: str, product: str) -> bool:
    """Whether the artifacts describe other releases than the pins."""
    product_path = os.path.join(workspace, product)
    if not keeps_a_bundle(product_path):
        return False
    declared = _declared(workspace, product)
    if declared is None:
        return False
    return _recorded(product_path) != set(declared)


def _texts(product_path: str) -> dict[str, bytes]:
    """The content of every file under CHECKED_PATHS, by path."""
    found: dict[str, bytes] = {}
    for rel in CHECKED_PATHS:
        root = os.path.join(product_path, rel)
        if os.path.isfile(root):
            paths = [root]
        else:
            paths = [
                os.path.join(directory, name)
                for directory, _, names in os.walk(root)
                for name in names
            ]
        for path in paths:
            try:
                with open(path, "rb") as handle:
                    found[os.path.relpath(path, product_path)] = handle.read()
            except OSError:
                continue
    return found


def _changed(before: dict[str, bytes], after: dict[str, bytes]) -> list[str]:
    """Which of CHECKED_PATHS hold a file that changed, appeared or went."""
    moved = {
        path for path in set(before) | set(after) if before.get(path) != after.get(path)
    }
    return [
        rel
        for rel in CHECKED_PATHS
        if any(path == rel or path.startswith(rel + os.sep) for path in moved)
    ]


def keep_in_step(workspace: str, product: str, *, report: bool = True) -> None:
    """Write the deploy artifacts again when the pins moved since they were.

    ``report`` False writes them without a word, for a command another one
    runs in its own process.
    """
    if not stale(workspace, product):
        return
    from splent_cli.commands.product.product_build import (
        unresolved_pins,
        write_deploy_artifacts,
    )

    declared = _declared(workspace, product) or []
    say = click.secho if report else (lambda *a, **k: None)
    command = f"SPLENT_APP={product} splent product:build --no-image"
    if any("@" not in entry.split("/")[-1] for entry in declared):
        say(
            "  deploy/ and splent.contracts.json describe other releases than "
            f"the pins, and a production feature has no version. Run {command} "
            "once it has one.",
            fg="yellow",
        )
        return
    if unresolved_pins(workspace, product, declared):
        say(
            "  deploy/ and splent.contracts.json describe other releases than "
            "the pins. splent product:resolve fetches them and writes these "
            "again.",
            fg="yellow",
        )
        return

    product_path = os.path.join(workspace, product)
    before = _texts(product_path)
    try:
        # What product:build says about each file is its own business; the
        # one line below says what the refresh changed.
        with contextlib.redirect_stdout(io.StringIO()):
            write_deploy_artifacts(workspace, product, declared, runtime_pins=False)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - never fails the command
        say(
            f"  deploy/ could not be written again for the new pins ({exc}). "
            f"Run {command}.",
            fg="yellow",
        )
        return
    changed = _changed(before, _texts(product_path))
    if changed:
        say(
            f"  Updated {', '.join(changed)} for the pins, as product:build "
            "--no-image writes them. Commit them with the pins.",
            fg="cyan",
        )
