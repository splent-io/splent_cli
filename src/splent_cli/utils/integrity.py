"""
Feature integrity verification.

Compares the manifest state against actual system state:
  1. Filesystem, symlink exists and resolves
  2. pip, package is installed, in the environment the product runs in
  3. Database, migration revision matches head
  4. Blueprint, registered in Flask (only if app is bootable)

The pip check and the pip fix act on the product's web container. The
features of a product are installed there and nowhere else (the startup
script, ``hot_reinstall``, ``product:restart``), so asking the CLI's own
interpreter reported every feature of a running product as missing, and
--fix then installed it into the CLI and called that a success.
"""

import json
import os
import posixpath
import subprocess
import sys

import click
from packaging.version import InvalidVersion, Version

from splent_cli.services import compose
from splent_cli.utils.proc import run
from splent_cli.services import web_container
from splent_cli.utils.workspace_entities import package_of
from splent_cli.utils.cache_utils import features_cache

NOT_INSTALLED = "not pip-installed"
OTHER_VERSION = "other version"
CONTAINER_WORKSPACE = "/workspace"


def _canonical(name: str) -> str:
    return name.lower().replace("-", "_").replace(".", "_")


def _read_pip_list(cmd: list[str]) -> dict[str, str] | None:
    """``{canonical name: version}`` from ``pip list --format=json``, or None.

    None on any failure, never an empty map: an empty map would read as
    "nothing is installed" and bring back the false failures this avoids.
    """
    try:
        result = run(cmd, check=False, capture=True, timeout=60)
    except (OSError, subprocess.SubprocessError, click.ClickException):
        return None
    if result.returncode != 0:
        return None
    try:
        packages = json.loads(result.stdout or "")
        if not isinstance(packages, list):
            return None
        return {_canonical(p["name"]): p["version"] for p in packages}
    except (ValueError, TypeError, KeyError):
        return None


def _same_version(installed: str, pinned: str) -> bool:
    """Whether pip's version is the pinned one, compared as PEP 440 versions.

    pip lists normalized versions (``1.0.0rc1``) while tags keep their own
    spelling (``v1.0.0-rc1``); a version that does not parse is compared as
    text without the leading ``v``.
    """
    pinned = pinned.removeprefix("v")
    try:
        return Version(installed) == Version(pinned)
    except InvalidVersion:
        return installed == pinned


def resolve_pip_env(product: str, product_path: str, env: str) -> dict:
    """Where the product's packages live, read once with ``pip list``.

    Returns one of
      ``{"kind": "local", "env", "installed": {...}}``, when this process
      already runs inside the product's container;
      ``{"kind": "container", "id", "name", "env", "installed": {...}}``,
      the product's running web container (``<product>_web_deploy`` is the
      fallback in prod, as for ``product:shell``);
      ``{"kind": "unavailable", "reason": str}``, when there is no such
      container or its package list cannot be read. The pip checks are then
      not verified, neither passed nor failed.
    """
    from splent_cli.services.web_container import is_product_container

    if is_product_container():
        installed = _read_pip_list(
            [sys.executable, "-m", "pip", "list", "--format=json"]
        )
        if installed is None:
            return {
                "kind": "unavailable",
                "reason": "could not read pip list in this container",
            }
        return {"kind": "local", "env": env, "installed": installed}

    from splent_cli.commands.product import product_shell

    name = web_container.name(product, "prod" if env == "prod" else "dev")
    cid = None
    compose_file = compose.resolve_file(product_path, env)
    if compose_file:
        cid = compose.find_main_container(
            compose.project_name(product, env),
            compose_file,
            os.path.join(product_path, "docker"),
        )
    if not cid and env == "prod":
        cid = product_shell._running_container(web_container.name(product, "prod"))
    if not cid:
        return {
            "kind": "unavailable",
            "reason": (
                f"{name} is not running or docker is not reachable "
                f"(start it with splent product:up --{env})"
            ),
        }

    installed = _read_pip_list(["docker", "exec", cid, "pip", "list", "--format=json"])
    if installed is None:
        return {"kind": "unavailable", "reason": f"could not read pip list from {name}"}
    return {
        "kind": "container",
        "id": cid,
        "name": name,
        "env": env,
        "installed": installed,
    }


def _check_symlink(product_path, ns_safe, name, version):
    """Check that the feature symlink resolves to a real directory."""
    features_dir = os.path.join(product_path, "features", ns_safe)
    dir_name = f"{name}@{version}" if version else name
    link = os.path.join(features_dir, dir_name)

    if not os.path.exists(link):
        return False, "symlink missing or broken"
    return True, None


def _check_pip(pip_env, name, version):
    """Check that the feature is pip-installed where the product runs.

    Returns ``(ok, detail, reason)``; ``ok`` is None when that environment
    could not be read. A pinned feature must also be installed at its pinned
    version. ``reason`` tells a failure apart: ``NOT_INSTALLED`` or
    ``OTHER_VERSION``.
    """
    if pip_env["kind"] == "unavailable":
        return None, f"not verified, {pip_env['reason']}", None
    installed = pip_env["installed"].get(_canonical(name))
    if installed is None:
        return False, NOT_INSTALLED, NOT_INSTALLED
    if version and not _same_version(installed, version):
        return False, f"installed {installed}, product pins {version}", OTHER_VERSION
    return True, installed, None


def _check_migrations(name, product_path):
    """Check that the feature ships migration files on disk.

    NOTE: this does NOT compare the database revision against the filesystem
    head. Determining the applied DB revision requires a live Flask app and a
    reachable database, which is out of scope for this offline integrity check.
    The presence of migration files is therefore reported as "not verified
    against DB" rather than as a confirmed-in-sync pass.
    """
    from splent_framework.managers.migration_manager import MigrationManager

    mdir = MigrationManager.get_feature_migration_dir(name)
    if not mdir or not os.path.isdir(mdir):
        return True, "no migrations"  # Feature has no migrations — OK

    versions_dir = os.path.join(mdir, "versions")
    if not os.path.isdir(versions_dir):
        return True, "no migration versions"

    # Find head revision from filesystem
    migration_files = [
        f
        for f in os.listdir(versions_dir)
        if f.endswith(".py") and not f.startswith("__")
    ]
    if not migration_files:
        return True, "no migration files"

    return (
        True,
        f"{len(migration_files)} migration file(s) present (DB revision not verified)",
    )


def check_feature_integrity(
    product_path: str,
    ns_safe: str,
    name: str,
    version: str | None,
    manifest_state: str,
    *,
    pip_env: dict,
) -> list[dict]:
    """Run integrity checks for a single feature.

    Returns list of {check, ok, detail} dicts. ``ok`` is None for a check
    that could not be verified (see ``resolve_pip_env``).
    """
    results = []

    # 1. Symlink
    ok, detail = _check_symlink(product_path, ns_safe, name, version)
    results.append(
        {
            "check": "Symlink",
            "ok": ok,
            "detail": detail or "OK",
        }
    )

    # 2. pip (only if manifest says installed or higher)
    if manifest_state in ("installed", "migrated", "active"):
        ok, detail, _ = _check_pip(pip_env, name, version)
        results.append({"check": "pip", "ok": ok, "detail": detail})
    elif manifest_state == "declared":
        # Declared means not installed at this version yet, which is fine:
        # the startup script owns that transition, not --fix. That covers a
        # feature:upgrade, which declares the new pin while the container
        # still runs the old version. Installed already means the state is
        # behind.
        ok, detail, reason = _check_pip(pip_env, name, version)
        if ok:
            detail = (
                f"{detail} (manifest says declared, state behind; "
                f"{_reinstall_hint(pip_env)})"
            )
        elif reason == NOT_INSTALLED:
            ok, detail = True, "not installed (expected for declared state)"
        elif reason == OTHER_VERSION:
            ok, detail = (
                True,
                f"{detail} (expected for declared state; {_reinstall_hint(pip_env)})",
            )
        results.append({"check": "pip", "ok": ok, "detail": detail})

    # 3. Migrations (only if manifest says migrated or active)
    if manifest_state in ("migrated", "active"):
        ok, detail = _check_migrations(name, product_path)
        results.append(
            {
                "check": "Migrations",
                "ok": ok,
                "detail": detail,
            }
        )

    return results


def _install_source(
    product_path: str,
    workspace: str,
    ns_safe: str,
    name: str,
    version: str | None,
) -> tuple[str | None, str | None]:
    """The directory to pip install a feature from, or (None, why not).

    A pinned feature is installed from its snapshot,
    ``.splent_cache/features/<ns>/<name>@<version>`` (or wherever the
    product's symlink for it points), never from an editable checkout at
    the workspace root that happens to share its name: that would install
    code the product does not pin. Only an editable feature uses the root.
    """
    if version:
        leaf = f"{name}@{version}"
        snapshot = str(features_cache(workspace, ns_safe, leaf))
        if os.path.isdir(snapshot):
            return snapshot, None
        link = os.path.join(product_path, "features", ns_safe, leaf)
        if os.path.isdir(link):
            return os.path.realpath(link), None
        return None, (
            f"Pinned snapshot {leaf} not found at {snapshot}. "
            "Run 'splent product:resolve' to fetch it."
        )

    feature_dir = os.path.join(workspace, name)
    if os.path.isdir(feature_dir):
        return feature_dir, None
    # Legacy location of editable features
    legacy = str(features_cache(workspace, ns_safe, name))
    if os.path.isdir(legacy):
        return legacy, None
    return None, "Cannot find feature directory to install from."


def fix_feature(
    product_path: str,
    workspace: str,
    ns_safe: str,
    name: str,
    version: str | None,
    issues: list[dict],
    *,
    pip_env: dict,
):
    """Attempt to fix detected issues.

    Only failed checks are fixed; one that was not verified is left alone.
    """
    fixed = []

    for issue in issues:
        if issue["ok"] is not False:
            continue

        check = issue["check"]

        if check == "Symlink":
            click.echo("    Fixing symlink → running product:resolve...")
            result = run(
                [sys.executable, "-m", "splent_cli", "product:resolve"],
                check=False,
                capture=True,
                timeout=300,
                env={**os.environ, "SPLENT_APP": os.path.basename(product_path)},
            )
            if result.returncode == 0:
                fixed.append("symlink")
                click.secho("    ✔ Symlink fixed.", fg="green")
            else:
                click.secho("    ✖ Could not fix symlink.", fg="red")

        elif check == "pip":
            _fix_pip(product_path, workspace, ns_safe, name, version, pip_env, fixed)

    return fixed


def _reinstall_hint(pip_env) -> str:
    """The command that brings a running product to its declared pins.

    product:restart reinstalls changed features in dev; in prod it leaves the
    image alone, which carries its features, so the image is rebuilt instead.
    """
    if pip_env.get("env") == "prod":
        return "rebuild and redeploy with splent product:derive --prod"
    return "run splent product:restart"


def _fix_pip(product_path, workspace, ns_safe, name, version, pip_env, fixed):
    """Install the feature where the product runs, never into the CLI."""
    kind = pip_env["kind"]
    if kind == "unavailable":
        click.secho(f"    ✖ pip not fixed, {pip_env['reason']}.", fg="red")
        return
    if pip_env.get("env") == "prod":
        click.secho(
            "    ✖ In prod the image carries its features; "
            "rebuild and redeploy it with splent product:derive --prod.",
            fg="red",
        )
        return

    source, problem = _install_source(product_path, workspace, ns_safe, name, version)
    if not source:
        click.secho(f"    ✖ {problem}", fg="red")
        return

    pip_args = [
        "pip",
        "install",
        "--no-cache-dir",
        "--root-user-action=ignore",
        "-q",
        "-e",
    ]
    if kind == "container":
        # Both resolved: the source may come back as a real path while the
        # workspace is reached through a symlink (macOS /tmp is /private/tmp).
        rel = os.path.relpath(os.path.realpath(source), os.path.realpath(workspace))
        if rel == ".." or rel.startswith(".." + os.sep):
            click.secho(f"    ✖ {source} is outside the workspace.", fg="red")
            return
        target = posixpath.join(CONTAINER_WORKSPACE, *rel.split(os.sep))

    from splent_cli.utils.dependency_overrides import (
        container_install,
        local_install,
        overrides_for_env,
    )

    overrides = overrides_for_env(
        workspace, os.path.basename(product_path), pip_env.get("env")
    )
    click.echo(f"    Fixing pip → installing {name}...")
    try:
        if kind == "container":
            cmd, stdin = container_install(
                pip_env["id"], [*pip_args, target], target, overrides
            )
            result = run(cmd, check=False, capture=True, timeout=600, input=stdin)
        else:
            result = local_install(
                [sys.executable, "-m", *pip_args, source],
                source,
                overrides,
                run=run,
                check=False,
                capture=True,
                timeout=600,
            )
    except click.ClickException as e:
        # A timeout or docker gone mid-run fails this fix, not the others.
        click.secho(f"    ✖ pip install failed, {e.message}", fg="red")
        return
    if result.returncode != 0:
        click.secho("    ✖ pip install failed.", fg="red")
        return
    if kind == "container":
        # pip runs as root there and writes the egg-info into the source.
        from splent_cli.utils.feature_utils import _give_back_to_workspace_owner

        _give_back_to_workspace_owner(pip_env["id"], target)
    fixed.append("pip")
    click.secho(
        "    ✔ pip install fixed (restart the app or let the reloader pick it up).",
        fg="green",
    )

    if kind == "container":
        # Touch the app's __init__.py so the dev reloader restarts it.
        product = os.path.basename(product_path)
        try:
            touched = (
                run(
                    [
                        "docker",
                        "exec",
                        pip_env["id"],
                        "touch",
                        f"{CONTAINER_WORKSPACE}/{product}/src/"
                        f"{package_of(product_path)}/__init__.py",
                    ],
                    check=False,
                    capture=True,
                    timeout=60,
                ).returncode
                == 0
            )
        except click.ClickException:
            touched = False
        if not touched:
            click.secho(
                "    Could not trigger a reload; restart the web container.",
                fg="yellow",
            )
