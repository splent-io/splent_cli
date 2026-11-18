"""
check:env, Validate workspace environment variables and tool versions.
"""

import os
import sys

import click

from splent_cli.services import context, remote
from splent_cli.services.release_gate import pypi_credentials
from splent_cli.utils.running_version import installed_version
from splent_cli.utils.check_tally import Tally


def _pkg_version(name: str) -> str | None:
    # The checkout's version for an editable install, as `splent version`
    # reports it: pip's metadata keeps the version it was installed at.
    try:
        return installed_version(name)
    except Exception:
        return None


@click.command(
    "check:env", short_help="Validate workspace environment and tool versions."
)
def check_env():
    """Check Python version, SPLENT env vars, CLI/framework compatibility."""
    tally = Tally()

    click.echo()

    # Python
    tally.ok(f"Python {sys.version.split()[0]}")

    # WORKING_DIR
    wd = os.getenv("WORKING_DIR")
    if wd:
        tally.ok(f"WORKING_DIR = {wd}")
    else:
        tally.warn("WORKING_DIR not set (defaulting to cwd)")

    # .env file
    workspace = wd or os.getcwd()
    if os.path.exists(os.path.join(workspace, ".env")):
        tally.ok(".env file found")
    else:
        tally.warn(".env file not found in workspace")

    # SPLENT_APP
    app = context.active_app(workspace)
    if app:
        app_path = os.path.join(workspace, app)
        if os.path.isdir(app_path):
            tally.ok(f"SPLENT_APP = {app}")
        else:
            tally.fail(f"SPLENT_APP = {app} (directory not found)")
    else:
        tally.fail("SPLENT_APP not set")

    # SPLENT_ENV
    env = os.getenv("SPLENT_ENV")
    if env:
        tally.ok(f"SPLENT_ENV = {env}")
    else:
        tally.warn("SPLENT_ENV not set (defaults to dev)")

    # CLI / Framework versions
    cli_v = _pkg_version("splent_cli")
    fw_v = _pkg_version("splent_framework")
    if cli_v and fw_v:
        if cli_v.split(".")[0] == fw_v.split(".")[0]:
            tally.ok(f"CLI {cli_v} / Framework {fw_v}, compatible")
        else:
            tally.fail(f"CLI {cli_v} / Framework {fw_v}, major version mismatch")
    else:
        tally.fail(
            f"CLI={'?' if not cli_v else cli_v} / Framework={'?' if not fw_v else fw_v}"
        )

    # Credentials, one token per host the features live on, each named by
    # the variable that host reads.
    for acct in remote.accounts():
        if acct.token:
            tally.ok(f"{acct.token_var} set ({acct.host})")
        else:
            tally.warn(f"{acct.token_var} not set ({acct.host})")

    # Same resolution as check:pypi and the release pipeline, so the two
    # commands never disagree about whether a token is configured.
    _, pypi_password = pypi_credentials()
    if pypi_password:
        tally.ok("PyPI token set (TWINE_PASSWORD)")
    else:
        tally.warn("PyPI token not set (set it with splent env:set pypi)")

    click.echo()
    tally.exit_if_failed()


cli_command = check_env
