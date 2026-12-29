"""
check:features, Validate feature cache, symlinks, pip install, and git state.
"""

import os
import subprocess
import importlib.metadata

import click
import tomllib

from splent_cli.utils.feature_package import package_dir
from splent_cli.services import context, remote
from splent_cli.utils.feature_utils import (
    entry_host,
    parse_feature_entry,
    read_features_from_data,
)
from splent_cli.utils.lifecycle import state_rank
from splent_cli.utils.manifest import feature_key, get_feature_state
from splent_cli.utils.git import git
from splent_cli.utils.check_tally import Tally
from splent_cli.utils import project_toml
from splent_cli.utils.cache_utils import features_cache


def _pkg_installed(name: str) -> bool:
    try:
        importlib.metadata.version(name)
        return True
    except Exception:
        return False


@click.command(
    "check:features", short_help="Validate feature cache, symlinks, and install state."
)
def check_features():
    """Check every declared feature: cache entry, symlink, pip install, git state."""
    workspace = str(context.workspace())
    product = context.require_app()
    product_path = os.path.join(workspace, product)
    pyproject_path = os.path.join(product_path, "pyproject.toml")

    tally = Tally()

    click.echo()

    if not os.path.exists(pyproject_path):
        tally.fail("pyproject.toml not found")
        raise SystemExit(1)

    try:
        with open(pyproject_path, "rb") as f:
            data = project_toml.load(f)
    except tomllib.TOMLDecodeError as e:
        tally.fail(f"pyproject.toml is not valid TOML: {e}")
        raise SystemExit(1)
    except OSError as e:
        tally.fail(f"Could not read pyproject.toml: {e}")
        raise SystemExit(1)

    # An unset SPLENT_ENV means dev, as in check:env and check:infra.
    features = read_features_from_data(data, context.resolve_env())

    if not features:
        tally.warn("No features declared")
        click.echo()
        return

    sources = remote.check_sources(data)
    if sources:
        click.echo(click.style("  Sources", bold=True))
        for problem in sources:
            tally.fail(problem)

    cache_root = str(features_cache(workspace))
    features_dir = os.path.join(product_path, "features")

    for entry in features:
        # A host in front says where the code lives; the cache and the
        # symlink are keyed by namespace and repository alone.
        org_safe, name, version = parse_feature_entry(entry)
        host = entry_host(entry)
        label = f"{org_safe}/{name}@{version}" if version else f"{org_safe}/{name}"
        if host:
            label = f"{host}/{label}"
        dir_name = f"{name}@{version}" if version else name

        click.echo(click.style(f"  {label}", bold=True))

        # 1. Cache / workspace root
        if version:
            # Pinned → must be in .splent_cache
            feature_dir = os.path.join(cache_root, org_safe, dir_name)
            location = "cache"
        else:
            # Editable → lives at workspace root
            feature_dir = os.path.join(workspace, name)
            location = "workspace root"

        if os.path.isdir(feature_dir):
            if package_dir(feature_dir, name, org_safe).is_dir():
                tally.ok(f"Found in {location}")
            else:
                tally.fail(f"Found in {location} but missing src/ structure")
        else:
            tally.fail(f"Not found ({location}): {feature_dir}")

        # 2. Symlink
        link_path = os.path.join(features_dir, org_safe, dir_name)
        if os.path.islink(link_path):
            if os.path.exists(link_path):
                target = os.readlink(link_path)
                if os.path.isabs(target):
                    tally.warn("Symlink uses absolute path (should be relative)")
                else:
                    tally.ok("Symlink OK (relative)")
            else:
                tally.fail("Broken symlink")
        elif os.path.exists(link_path):
            tally.warn("Expected symlink but found directory/file")
        else:
            tally.fail("No symlink in product/features/")

        # 3. Pip install. Features are installed in the product's web
        # container, not in the CLI's, so the manifest the install script
        # updates is what says so. Checking this interpreter alone flagged
        # every feature of a running product as not installed.
        state = get_feature_state(product_path, feature_key(org_safe, name, version))
        if state_rank(state) >= state_rank("installed"):
            tally.ok(f"Installed in the product container ({state})")
        elif _pkg_installed(name):
            tally.ok("pip installed")
        else:
            tally.warn("Not installed yet (product:derive installs it)")

        # 4. Git state (editable only)
        if not version:
            try:
                r = git(feature_dir, "status", "--porcelain", timeout=5)
                if r.returncode != 0:
                    tally.warn("Not a git repo")
                elif r.stdout.strip():
                    tally.warn("Uncommitted changes")
                else:
                    tally.ok("Git clean")
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                tally.warn("Could not check git status")

        click.echo()

    tally.exit_if_failed()
    click.secho(f"  All features OK ({tally.passed} checks passed).", fg="green")
    click.echo()


cli_command = check_features
