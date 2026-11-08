"""List a released feature in the marketplace, so the index reads it.

The index reads the official organisation on its own. Any other feature
used to need a pull request to the index repository before anyone could
find it. Now a release does it: when the developer is logged in to the
marketplace (``splent login``), the release sends the repository's
reference with the same token ``spl:publish`` uses, and the next index
build reads the feature's contract from its forge.

Best effort, like the index rebuild that follows it. The release is done
and pushed by then, so no answer here turns it into a failure. A
developer who is not logged in gets one line saying how to list it.
"""

from __future__ import annotations

import subprocess

import click

from splent_cli.services import credentials, marketplace_api, remote
from splent_cli.services.marketplace_url import InvalidRegistryURL, resolve_registry

#: Organisations the index reads in full on the default forge. Listing one
#: of their repositories would only add a row the index already covers.
OFFICIAL_NAMESPACES = frozenset({"splent-io"})


def repository_of(path: str) -> remote.Repository | None:
    """The repository the checkout at *path* pushes to, or None."""
    try:
        r = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            cwd=path,
        )
    except OSError:
        return None
    url = r.stdout.strip()
    if r.returncode != 0 or not url:
        return None
    return remote.from_url(url)


def is_official(repository: remote.Repository) -> bool:
    return repository.namespace in OFFICIAL_NAMESPACES and repository.account.is_default


def list_released_feature(path: str) -> bool:
    """List the feature at *path* in the marketplace. True when it is listed.

    Never raises: the caller has already published the release.
    """
    try:
        repository = repository_of(path)
        if repository is None or is_official(repository):
            return False
        reference = repository.source
        target = resolve_registry(None)
        cred = credentials.resolve(target.url)
    except (InvalidRegistryURL, credentials.CredentialsError):
        return False
    except Exception:  # noqa: BLE001 - never fail a finished release
        return False

    if cred is None:
        click.secho(
            f"  listing  not logged in to {target.url}, so {reference} was not "
            "listed in the marketplace. Run splent login and release again, "
            "or list it from the marketplace's publish page.",
            fg="bright_black",
        )
        return False

    client = marketplace_api.MarketplaceClient(target.url, token=cred.token)
    try:
        client.list_feature(reference)
    except marketplace_api.MarketplaceError as e:
        if e.code == marketplace_api.CODE_NOT_FOUND:
            # A marketplace that predates listings. Nothing to say.
            return False
        reason = e.server_message or e.message
        click.secho(
            f"  listing  {reference} was not listed in the marketplace ({reason}).",
            fg="yellow",
        )
        return False

    click.echo(f"  listing  {reference} listed in {target.url}")
    return True
