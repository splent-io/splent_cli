"""
check:env — Validate workspace environment variables and tool versions.
"""

import os
import sys

import click

from splent_cli.services import context
from splent_cli.services.release_gate import pypi_credentials
from splent_cli.utils import forge
from splent_cli.utils.running_version import installed_version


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
    ok = fail = warn = 0

    def _ok(msg):
        nonlocal ok
        ok += 1
        click.echo(click.style("  [✔] ", fg="green") + msg)

    def _fail(msg):
        nonlocal fail
        fail += 1
        click.echo(click.style("  [✖] ", fg="red") + msg)

    def _warn(msg):
        nonlocal warn
        warn += 1
        click.echo(click.style("  [⚠] ", fg="yellow") + msg)

    click.echo()

    # Python
    _ok(f"Python {sys.version.split()[0]}")

    # WORKING_DIR
    wd = os.getenv("WORKING_DIR")
    if wd:
        _ok(f"WORKING_DIR = {wd}")
    else:
        _warn("WORKING_DIR not set (defaulting to cwd)")

    # .env file
    workspace = wd or os.getcwd()
    if os.path.exists(os.path.join(workspace, ".env")):
        _ok(".env file found")
    else:
        _warn(".env file not found in workspace")

    # SPLENT_APP
    app = context.active_app(workspace)
    if app:
        app_path = os.path.join(workspace, app)
        if os.path.isdir(app_path):
            _ok(f"SPLENT_APP = {app}")
        else:
            _fail(f"SPLENT_APP = {app} (directory not found)")
    else:
        _fail("SPLENT_APP not set")

    # SPLENT_ENV
    env = os.getenv("SPLENT_ENV")
    if env:
        _ok(f"SPLENT_ENV = {env}")
    else:
        _warn("SPLENT_ENV not set (defaults to dev)")

    # CLI / Framework versions
    cli_v = _pkg_version("splent_cli")
    fw_v = _pkg_version("splent_framework")
    if cli_v and fw_v:
        if cli_v.split(".")[0] == fw_v.split(".")[0]:
            _ok(f"CLI {cli_v} / Framework {fw_v} — compatible")
        else:
            _fail(f"CLI {cli_v} / Framework {fw_v} — major version mismatch")
    else:
        _fail(
            f"CLI={'?' if not cli_v else cli_v} / Framework={'?' if not fw_v else fw_v}"
        )

    # Credentials. The forge token is named after the forge in use: asking for
    # GITHUB_TOKEN on a git.splent.io workspace sent people to the wrong place.
    if forge.token():
        _ok(f"{forge.token_env_name()} set ({forge.host()})")
    else:
        _warn(f"{forge.token_env_name()} not set ({forge.host()})")

    # Same resolution as check:pypi and the release pipeline, so the two
    # commands never disagree about whether a token is configured.
    _, pypi_password = pypi_credentials()
    if pypi_password:
        _ok("PyPI token set (TWINE_PASSWORD)")
    else:
        _warn("PyPI token not set (set it with splent env:set pypi)")

    click.echo()
    if fail:
        click.secho(f"  {fail} check(s) failed.", fg="red")
        raise SystemExit(1)


cli_command = check_env
