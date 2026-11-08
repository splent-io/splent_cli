"""
check:features, Validate feature cache, symlinks, pip install, and git state.
"""

import os
import subprocess
import importlib.metadata

import click
import tomllib

from splent_cli.services import context, remote
from splent_cli.utils.feature_utils import (
    entry_host,
    parse_feature_entry,
    read_features_from_data,
)
from splent_cli.utils.lifecycle import state_rank
from splent_cli.utils.manifest import feature_key, get_feature_state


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

    if not os.path.exists(pyproject_path):
        _fail("pyproject.toml not found")
        raise SystemExit(1)

    try:
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        _fail(f"pyproject.toml is not valid TOML: {e}")
        raise SystemExit(1)
    except OSError as e:
        _fail(f"Could not read pyproject.toml: {e}")
        raise SystemExit(1)

    # An unset SPLENT_ENV means dev, as in check:env and check:infra.
    features = read_features_from_data(data, context.resolve_env())

    if not features:
        _warn("No features declared")
        click.echo()
        return

    sources = remote.check_sources(data)
    if sources:
        click.echo(click.style("  Sources", bold=True))
        for problem in sources:
            _fail(problem)

    cache_root = os.path.join(workspace, ".splent_cache", "features")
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
            src_dir = os.path.join(feature_dir, "src", org_safe, name)
            if os.path.isdir(src_dir):
                _ok(f"Found in {location}")
            else:
                _fail(f"Found in {location} but missing src/ structure")
        else:
            _fail(f"Not found ({location}): {feature_dir}")

        # 2. Symlink
        link_path = os.path.join(features_dir, org_safe, dir_name)
        if os.path.islink(link_path):
            if os.path.exists(link_path):
                target = os.readlink(link_path)
                if os.path.isabs(target):
                    _warn("Symlink uses absolute path (should be relative)")
                else:
                    _ok("Symlink OK (relative)")
            else:
                _fail("Broken symlink")
        elif os.path.exists(link_path):
            _warn("Expected symlink but found directory/file")
        else:
            _fail("No symlink in product/features/")

        # 3. Pip install. Features are installed in the product's web
        # container, not in the CLI's, so the manifest the install script
        # updates is what says so. Checking this interpreter alone flagged
        # every feature of a running product as not installed.
        state = get_feature_state(product_path, feature_key(org_safe, name, version))
        if state_rank(state) >= state_rank("installed"):
            _ok(f"Installed in the product container ({state})")
        elif _pkg_installed(name):
            _ok("pip installed")
        else:
            _warn("Not installed yet (product:derive installs it)")

        # 4. Git state (editable only)
        if not version:
            try:
                r = subprocess.run(
                    ["git", "-C", feature_dir, "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if r.returncode != 0:
                    _warn("Not a git repo")
                elif r.stdout.strip():
                    _warn("Uncommitted changes")
                else:
                    _ok("Git clean")
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                _warn("Could not check git status")

        click.echo()

    if fail:
        click.secho(f"  {fail} check(s) failed.", fg="red")
        raise SystemExit(1)
    else:
        click.secho(f"  All features OK ({ok} checks passed).", fg="green")
    click.echo()


cli_command = check_features
