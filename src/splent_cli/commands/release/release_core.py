"""
release:cli / release:framework, Release core SPLENT packages.

Thin wrappers around the shared release pipeline in services/release.py.
"""

import os
import click
from splent_cli.services import context, editable_refresh, release

#: What the old spelling of --no-forge prints when used.
NO_FORGE_RENAMED = "note: --no-github is now --no-forge. The old name still works."
_RENAMED_USED = "splent.no_forge_old_spelling"


def no_forge_option(help_text: str):
    """``--no-forge``, plus its old spelling as a hidden alias.

    The alias sets ``no_forge`` and prints :data:`NO_FORGE_RENAMED`, so the
    command receives one parameter whichever spelling was typed.
    """

    def _old_spelling(ctx, param, value):
        if value:
            click.secho(f"  {NO_FORGE_RENAMED}", fg="yellow", err=True)
            ctx.meta[_RENAMED_USED] = True
            if "no_forge" in ctx.params:
                ctx.params["no_forge"] = True
        return value

    def _no_forge(ctx, param, value):
        return bool(value or ctx.meta.get(_RENAMED_USED))

    def decorator(fn):
        fn = click.option(
            "--no-github",
            "old_no_forge",
            is_flag=True,
            hidden=True,
            expose_value=False,
            callback=_old_spelling,
            help="Old name of --no-forge.",
        )(fn)
        return click.option(
            "--no-forge", "no_forge", is_flag=True, callback=_no_forge, help=help_text
        )(fn)

    return decorator


def _wizard_from_remote(package_path: str, channels, resume_target: str) -> str:
    """Run the semver wizard using the org/repo from git remote."""
    repo = release.get_repo_from_path(package_path)
    org, repo_name = repo.split("/")
    package = (
        release.read_project_name(os.path.join(package_path, "pyproject.toml"))
        or repo_name
    )
    return release.semver_wizard(
        org,
        repo_name,
        package=package,
        channels=channels,
        resume_target=resume_target,
        path=package_path,
    )


def _channel_options(fn):
    """The escape-hatch flags, shared by both core release commands."""
    fn = click.option(
        "--no-pypi",
        is_flag=True,
        help="Publish to the git forge only. The package will NOT exist on PyPI for this version.",
    )(fn)
    fn = no_forge_option(
        "Publish to PyPI only. Nothing at all is pushed to the git forge for this version."
    )(fn)
    fn = click.option(
        "--allow-unfinished",
        is_flag=True,
        help="Release even though the previous version never finished publishing.",
    )(fn)
    fn = click.option(
        "--wait",
        is_flag=True,
        help="If PyPI's new-project limit is spent, wait for it however long it takes.",
    )(fn)
    return fn


@click.command(
    "release:cli",
    short_help="Release splent_cli: bump version, tag, publish to the forge/PyPI.",
)
@click.argument("version", required=False, default=None)
@click.option(
    "--skip-checks",
    is_flag=True,
    help="Skip the pre-release lint + tests gate (emergencies only).",
)
@_channel_options
def release_cli(
    version: str | None,
    skip_checks: bool,
    no_pypi: bool,
    no_forge: bool,
    allow_unfinished: bool,
    wait: bool,
):
    if version is not None:
        release.require_release_version(version)
    workspace = str(context.workspace())
    package_path = os.path.join(workspace, "splent_cli")

    channels = release.resolve_channels(
        package_path, no_forge=no_forge, no_pypi=no_pypi
    )
    release.confirm_single_channel(channels, no_forge=no_forge, no_pypi=no_pypi)

    if not version:
        version = _wizard_from_remote(package_path, channels, "cli")

    release.run_release_pipeline(
        "splent_cli",
        package_path,
        version,
        kind="cli",
        skip_checks=skip_checks,
        channels=channels,
        resume_target="cli",
        allow_unfinished=allow_unfinished,
        wait=wait,
    )
    # The running containers that install this checkout record the new
    # version, so pip does not replace it with a release from PyPI.
    editable_refresh.refresh_editable_installs("splent_cli", version.lstrip("v"))


@click.command(
    "release:framework",
    short_help="Release splent_framework: bump version, tag, publish to the forge/PyPI.",
)
@click.argument("version", required=False, default=None)
@click.option(
    "--skip-checks",
    is_flag=True,
    help="Skip the pre-release lint + tests gate (emergencies only).",
)
@_channel_options
def release_framework(
    version: str | None,
    skip_checks: bool,
    no_pypi: bool,
    no_forge: bool,
    allow_unfinished: bool,
    wait: bool,
):
    if version is not None:
        release.require_release_version(version)
    workspace = str(context.workspace())
    package_path = os.path.join(workspace, "splent_framework")

    channels = release.resolve_channels(
        package_path, no_forge=no_forge, no_pypi=no_pypi
    )
    release.confirm_single_channel(channels, no_forge=no_forge, no_pypi=no_pypi)

    if not version:
        version = _wizard_from_remote(package_path, channels, "framework")

    release.run_release_pipeline(
        "splent_framework",
        package_path,
        version,
        kind="framework",
        skip_checks=skip_checks,
        channels=channels,
        resume_target="framework",
        allow_unfinished=allow_unfinished,
        wait=wait,
    )
    # The running containers that install this checkout record the new
    # version, so pip does not replace it with a release from PyPI.
    editable_refresh.refresh_editable_installs("splent_framework", version.lstrip("v"))
