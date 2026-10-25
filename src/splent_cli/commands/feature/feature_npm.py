"""
splent feature:npm

Run npm in a feature's frontend/, inside the SPLENT toolchain image, so the
lock is written by the toolchain's npm and nothing of the host's leaks in.
"""

from pathlib import Path

import click

from splent_cli.services import context, frontend
from splent_cli.commands.feature.feature_release import parse_feature_ref
from splent_cli.utils.feature_utils import get_normalize_feature_name_in_splent_format

# The npm commands that add or change a dependency, which are saved at the
# exact version they installed.
_SAVING = ("install", "i", "add", "update", "up", "upgrade")


def editable_frontend_root(feature_ref: str) -> tuple[Path, str]:
    """The working copy at the workspace root of FEATURE_REF, and its name,
    or exit. A pinned snapshot is never changed."""
    try:
        _, name, version = parse_feature_ref(feature_ref)
    except ValueError:
        raise click.UsageError(f"'{feature_ref}' is not a valid feature reference.")
    if version:
        raise click.UsageError(
            f"{feature_ref} names a pinned version, which never changes. Name the "
            "feature without it, for its working copy at the workspace root."
        )
    name = get_normalize_feature_name_in_splent_format(name)
    root = Path(context.workspace()) / name
    if not root.is_dir():
        raise click.ClickException(
            f"{name} has no working copy at the workspace root ({root})."
        )
    return root, name


@click.command(
    "feature:npm",
    short_help="Run npm in a feature's frontend/, in the SPLENT toolchain.",
    context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
@click.argument("feature_ref")
@click.argument("npm_args", nargs=-1, type=click.UNPROCESSED, required=True)
def feature_npm(feature_ref, npm_args):
    """
    Run NPM_ARGS with npm in the frontend/ of FEATURE_REF's working copy,
    inside the SPLENT toolchain image, with the network.

    \b
    Install scripts never run (--ignore-scripts), and install, add and
    update save the exact version they installed (--save-exact), so
    frontend/package.json and frontend/package-lock.json say the same.
    Only frontend/ is mounted.

    \b
    Examples:
      splent feature:npm charts install chart.js@4.5.1
      splent feature:npm charts uninstall chart.js
      splent feature:npm charts outdated
      splent feature:npm charts ls --all
    """
    root, name = editable_frontend_root(feature_ref)
    if not frontend.declares(root):
        raise click.ClickException(
            f"{name} has no frontend/package.json. Create it with "
            f"splent feature:frontend:init {name}."
        )
    args = [*npm_args, "--ignore-scripts"]
    if npm_args[0] in _SAVING:
        args.append("--save-exact")
    result = frontend.npm(root, args, timeout=None)
    raise SystemExit(result.returncode)


cli_command = feature_npm
