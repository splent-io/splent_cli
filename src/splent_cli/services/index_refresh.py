"""Ask the marketplace index to rebuild itself.

The published index is what the marketplace serves, and it is built by a
CI workflow that runs on a push to its own repository, on a schedule, or
on demand. A feature release or an SPL publication happens in a different
repository, so neither of them used to reach it: the index caught up on
the next cron run, hours later, and the only way to see a release in
production sooner was to press the button by hand.

Releasing now asks for the rebuild as its last step. It is deliberately
best effort: the release itself is already done and irreversible by then,
so a token without workflow scope, or a network that is down, is reported
and never turns a finished release into a failure.

Asking on demand is one request to the index repository's host, through
:meth:`remote.Repository.run_workflow`, so the host and its token are those
of that repository. A host that does not implement it refuses, which is
handled the same way as any other refusal.
"""

import os

import click

from splent_cli.services import remote

INDEX_REPO = os.getenv("SPLENT_INDEX_REPO", "splent-io/splent_index")
INDEX_WORKFLOW = os.getenv("SPLENT_INDEX_WORKFLOW", "build-index.yml")
INDEX_REF = os.getenv("SPLENT_INDEX_REF", "main")
TIMEOUT_SECONDS = 15


def _repository() -> remote.Repository:
    return remote.lookup(INDEX_REPO)


def request_rebuild(*, quiet: bool = False) -> bool:
    """Trigger the index build workflow. True when the host accepted it.

    Never raises: the caller has already published something.
    """
    try:
        repository = _repository()
        acct = repository.account
    except Exception:
        return False
    if not repository.credential:
        if not quiet:
            click.secho(
                f"  index    no {acct.token_var}, so the marketplace "
                "index was not asked to rebuild. It will catch up on its own "
                "schedule.",
                fg="yellow",
            )
        return False

    try:
        status = repository.run_workflow(
            INDEX_WORKFLOW, ref=INDEX_REF, timeout=TIMEOUT_SECONDS
        )
        accepted = status in (200, 201, 204)
    except remote.RemoteError as error:
        if not quiet:
            if error.status is None:
                click.secho(
                    f"  index    could not reach {acct.host} to rebuild the "
                    "marketplace index. It will catch up on its own schedule.",
                    fg="yellow",
                )
            else:
                hint = ""
                if error.status in (403, 404):
                    hint = (
                        " The token needs permission to run workflows on "
                        f"{repository.path}."
                    )
                click.secho(
                    "  index    the marketplace index refused the rebuild "
                    f"({error.status}).{hint} It will catch up on its own schedule.",
                    fg="yellow",
                )
        return False
    except Exception:
        if not quiet:
            click.secho(
                f"  index    could not reach {acct.host} to rebuild the "
                "marketplace index. It will catch up on its own schedule.",
                fg="yellow",
            )
        return False

    if accepted and not quiet:
        click.secho(
            "  index    marketplace index rebuild requested, so this version "
            "appears there within a couple of minutes.",
            fg="bright_black",
        )
    return accepted
