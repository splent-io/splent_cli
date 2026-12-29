"""The history of a product line, read the way git reads a repository.

A release of a line is a tag, and splent.line.toml at it, so its history is
already there. spl:log, spl:diff, spl:blame and the marketplace index are
views of it.
"""

import tomllib
from collections.abc import Sequence

import click
from splent_framework.utils.product_line import LINE_FILE

from splent_cli.services import line_release, registry, remote, spl_store


def repository(name: str) -> remote.Repository:
    return remote.lookup(f"splent-io/{spl_store.working_copy_dirname(name)}")


def read(name: str) -> list[dict]:
    """The releases of the line, the newest first."""
    repo = repository(name)
    found = []
    for tag in registry.semver_sorted(repo.tags()):
        text = repo.read_file(LINE_FILE, tag)
        # A line has tags of its model too, from before it had releases.
        if text is not None:
            found.append(tomllib.loads(text))
    return found


def releases(name: str) -> list[dict]:
    """:func:`read` for a command, which cannot go on without them."""
    try:
        found = read(name)
    except remote.RemoteError as e:
        if e.status != 404:
            raise click.ClickException(str(e)) from e
        found = []
    except tomllib.TOMLDecodeError as e:
        raise click.ClickException(f"A release of {name} does not read: {e}") from e
    if not found:
        raise click.ClickException(
            f"{name} has no release in {repository(name).path}. Put one together "
            f"with splent spl:release {name}, commit it and tag it."
        )
    return found


def number(release: dict) -> str:
    return release["line"]["version"]


def find(history: Sequence[dict], version: str) -> dict:
    wanted = version.removeprefix("v")
    for release in history:
        if number(release) == wanted:
            return release
    raise click.ClickException(
        f"There is no release {wanted}. There are {', '.join(map(number, history))}."
    )


def blame(history: Sequence[dict]) -> dict[str, dict]:
    """The release that brought each feature of the newest of *history* to the
    version it has there."""
    found = {}
    for name, feature in history[0]["features"].items():
        found[name] = history[0]
        for release in history[1:]:
            had = release["features"].get(name)
            if not had or had["version"] != feature["version"]:
                break
            found[name] = release
    return found


def lines(changed: line_release.Changes) -> list[tuple[str, str]]:
    """What changed as ``(text, colour)``, marked the way git marks it."""
    return [
        *((f"+ {n}", "green") for n in sorted(changed.added)),
        *((f"- {n}", "red") for n in sorted(changed.removed)),
        *(
            (f"~ {u.name} {u.old} -> {u.new}", "yellow")
            for u in sorted(changed.upgrades, key=lambda u: u.name)
        ),
    ]
