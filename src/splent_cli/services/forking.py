"""Fork a repository into the account of the token, and wait until it is there."""

from __future__ import annotations

import os
import time

import click

from splent_cli.services import remote


def _debug(error: Exception) -> None:
    if os.getenv("SPLENT_DEBUG"):
        click.secho(f"   {error!r}"[:300], fg="bright_black")


def fork(upstream: remote.Repository, org: str | None = None) -> remote.Repository:
    """The fork of UPSTREAM, in the token's account or in ORG. Exits with a
    message when it cannot be made."""
    account = upstream.account
    if not account.token or not account.user:
        click.secho(
            f"✖ Error: {account.token_var} and {account.user_var} must be set",
            fg="red",
        )
        raise SystemExit(1)

    click.secho(
        f"🔁 Forking {upstream.path} into {org or account.user} on {account.name}...",
        fg="cyan",
    )
    try:
        made = upstream.fork(org)
    except remote.RemoteError as e:
        made = remote.at(account.host, org or account.user, upstream.name)
        if e.status == 409 and _is_there(made):
            click.secho(f"🌐 You have it already: {made.web_url}", fg="green")
            _wait(made)
            return remote.from_url(made.https_url) or made
        if e.status is None and not e.rate_limited:
            click.secho(f"❌ Could not reach {account.name}: {e}", fg="red")
        elif e.rate_limited or e.status in (403, 429):
            click.secho(
                f"⚠ {account.name} API rate limit or access denied. "
                f"{account.scope_hint()}",
                fg="yellow",
            )
        else:
            click.secho(f"❌ Fork failed (HTTP {e.status}).", fg="red")
        _debug(e)
        raise SystemExit(2)

    click.secho(f"🌐 Fork created: {made.web_url}", fg="green")
    _wait(made)
    return made


def _is_there(made: remote.Repository) -> bool:
    try:
        return made.exists()
    except remote.RemoteError:
        return False


def _wait(made: remote.Repository) -> None:
    """The host may take a moment to fill the new repository."""
    account = made.account
    tries = 5
    said = False
    for _ in range(40):
        try:
            ready = made.has_code()
        except remote.RemoteError as e:
            click.secho(
                f"⌛ Waiting for {account.name} to process fork... ({e.message})",
                fg="yellow",
            )
            tries -= 1
            if not tries:
                break
            time.sleep(3)
            continue
        if ready:
            click.secho("✅ Fork is ready.", fg="green")
            return
        if not said:
            click.secho(
                f"⌛ Waiting for {account.name} to process fork...", fg="yellow"
            )
            said = True
        time.sleep(3)
    click.secho("⚠ Fork may still be processing.", fg="yellow")
