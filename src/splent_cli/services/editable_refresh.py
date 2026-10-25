"""After a release of the framework or the CLI, the running containers that
install the workspace's checkout record its new version.

Every container of a workspace (the CLI's, each product's web container)
installs splent_framework and splent_cli editable, from /workspace. The
code they run moves with the checkout, and pip's record of it does not: it
keeps the version of the day of the install, until the container's start
script installs it again. The CLI reads the checkout's version wherever it
asks (:func:`splent_cli.utils.running_version.installed_version`), but pip
itself does not. ``pip install -e`` of a feature that declares
``splent_framework>=1.26`` against a record of 1.18 fetches the framework
from PyPI and puts it in place of the checkout, so the release refreshes
the record in each running container that has the checkout installed.

The install runs as root, as the image's site-packages are root's, with
``--no-deps`` and without build isolation, so it neither changes another
package nor needs the network. What pip writes into the checkout (its
egg-info) is handed back to the workspace's owner afterwards. Nothing here
ever fails the release, which is done by then.
"""

from __future__ import annotations

import os
import posixpath
import socket

import click

from splent_cli.utils.proc import run

#: Where every container of the workspace mounts it.
CONTAINER_WORKSPACE = "/workspace"


def _running_containers() -> list[tuple[str, str]]:
    """``(container, how it is named)`` for each of the workspace's
    containers that may install the checkout: the development web container
    of each product (``<product>_web``) and, when this runs in it, the CLI's
    own, which its hostname (its id) reaches."""
    result = run(
        ["docker", "ps", "--format", "{{.Names}}"],
        check=False,
        capture=True,
        timeout=30,
    )
    if result.returncode != 0:
        return []
    found = [
        (name.strip(), name.strip())
        for name in (result.stdout or "").splitlines()
        if name.strip().endswith("_web")
    ]
    if os.getenv("SPLENT_CONTAINER") == "cli":
        found.insert(0, (socket.gethostname(), "the CLI's container"))
    return found


def _installs_checkout(container: str, package: str, location: str) -> bool:
    """Whether CONTAINER has PACKAGE installed editable from LOCATION."""
    result = run(
        ["docker", "exec", container, "pip", "show", package],
        check=False,
        capture=True,
        timeout=60,
    )
    if result.returncode != 0:
        return False
    for line in (result.stdout or "").splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "Editable project location":
            return posixpath.normpath(value.strip()) == location
    return False


def refresh_editable_installs(package: str, version: str) -> list[str]:
    """Install PACKAGE's checkout again where a running container runs it.

    Returns the containers refreshed. One line says what was done, and one
    per container that could not be refreshed says how to do it by hand.
    """
    from splent_cli.utils.feature_utils import _give_back_to_workspace_owner

    location = posixpath.join(CONTAINER_WORKSPACE, package)
    try:
        containers = _running_containers()
    except click.ClickException:
        return []
    refreshed: list[str] = []
    for container, label in containers:
        try:
            if not _installs_checkout(container, package, location):
                continue
            result = run(
                [
                    "docker",
                    "exec",
                    "-u",
                    "root",
                    container,
                    "pip",
                    "install",
                    "-q",
                    "--no-cache-dir",
                    "--root-user-action=ignore",
                    "--no-deps",
                    "--no-build-isolation",
                    "-e",
                    location,
                ],
                check=False,
                capture=True,
                timeout=300,
            )
        except click.ClickException:
            continue
        if result.returncode != 0:
            click.secho(
                f"  warning: {label} still records an older {package}. "
                f"Refresh it with: docker exec -u root {container} pip install "
                f"-q --no-deps --no-build-isolation -e {location}",
                fg="yellow",
            )
            continue
        _give_back_to_workspace_owner(container, location)
        refreshed.append(label)
    if refreshed:
        click.echo(f"  refresh  {package} {version} recorded in {', '.join(refreshed)}")
    return refreshed
