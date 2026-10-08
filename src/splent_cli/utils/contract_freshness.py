"""
Contract freshness detection.

Compares the mtime of a feature's pyproject.toml against its source files.
If any .py or .html file is newer than the pyproject, the contract may be stale.

Tests and migrations are not part of the contract, so they are left out:
``db:migrate`` writes a migration file after ``feature:contract --write``, and
counting it made every freshly written contract look stale.
"""

import os
import sys

import click


# Directories whose files never change the contract.
_NOT_CONTRACT_DIRS = frozenset({"tests", "migrations", "__pycache__", "node_modules"})


def mark_contract_fresh(feature_dir: str) -> None:
    """Record that the contract was just checked against the source.

    An up to date contract is not rewritten, so pyproject.toml keeps its old
    mtime and the source still looks newer. Touching it stops feature:xray
    from offering to refresh a contract that was just confirmed current.
    """
    path = os.path.join(feature_dir, "pyproject.toml")
    try:
        os.utime(path, None)
    except OSError:
        # Read-only snapshot (a pinned feature) or removed: nothing to record.
        pass


def _pyproject_mtime(feature_dir: str) -> float | None:
    """Return mtime of pyproject.toml, or None if missing."""
    path = os.path.join(feature_dir, "pyproject.toml")
    if os.path.isfile(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            # Removed between the isfile check and getmtime, or unreadable.
            return None
    return None


def _newest_source_mtime(feature_dir: str) -> float:
    """Return the mtime of the most recently modified source file."""
    newest = 0.0
    src_dir = os.path.join(feature_dir, "src")
    if not os.path.isdir(src_dir):
        return newest
    for root, dirs, files in os.walk(src_dir):
        # Pruned by name, not by a substring of the path: a workspace that
        # happens to live under a directory called tests is still scanned.
        dirs[:] = [d for d in dirs if d not in _NOT_CONTRACT_DIRS]
        for f in files:
            if f.endswith((".py", ".html")):
                try:
                    mtime = os.path.getmtime(os.path.join(root, f))
                except OSError:
                    # File removed mid-walk or broken symlink — skip it.
                    continue
                if mtime > newest:
                    newest = mtime
    return newest


def is_contract_stale(feature_dir: str) -> bool:
    """Return True if source files are newer than pyproject.toml."""
    pyproject_mt = _pyproject_mtime(feature_dir)
    if pyproject_mt is None:
        return False
    source_mt = _newest_source_mtime(feature_dir)
    return source_mt > pyproject_mt


def _stdin_is_tty() -> bool:
    """True when someone can answer a prompt."""
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        # Replaced or closed stdin: nobody is there to answer.
        return False


def check_and_refresh_contracts(
    workspace: str,
    features: list[str],
    *,
    interactive: bool | None = None,
) -> list[str]:
    """Check all features for stale contracts. Offer to refresh interactively.

    Args:
        workspace: workspace root path
        features: list of feature entries from pyproject.toml
        interactive: if True, prompt user to update stale contracts. If None
            (the default), prompt only when stdin is a terminal, so a script
            or CI run gets the hint instead of an aborted prompt.

    Returns:
        List of feature names that were updated.
    """
    from splent_cli.utils.feature_utils import parse_feature_entry

    if interactive is None:
        interactive = _stdin_is_tty()

    stale = []
    for entry in features:
        ns_safe, name, version = parse_feature_entry(entry)

        # Only editable features have their source at the workspace root. A
        # pinned entry is served from its snapshot, and the checkout at the
        # root (if any) is a different version that is not ours to rewrite.
        if version:
            continue
        feature_dir = os.path.join(workspace, name)
        if not os.path.isdir(feature_dir):
            continue

        if is_contract_stale(feature_dir):
            stale.append((name, ns_safe, feature_dir))

    if not stale:
        return []

    click.echo()
    click.secho(
        f"  ⚠ {len(stale)} feature(s) with potentially stale contracts:",
        fg="yellow",
        bold=True,
    )
    for name, _, _ in stale:
        click.echo(f"    - {name}")

    if not interactive:
        click.echo("    Run: splent feature:contract <feature> --write")
        click.echo()
        return []

    update = click.confirm("\n  Update stale contracts now?", default=True)

    if not update:
        click.echo()
        return []

    updated = []
    for name, ns_safe, feature_dir in stale:
        try:
            from splent_cli.commands.feature.feature_contract import update_contract

            update_contract(feature_dir, ns_safe, name)
            click.secho(f"    ✔ {name} contract updated.", fg="green")
            updated.append(name)
        except Exception as e:
            click.secho(f"    ✖ {name}: {e}", fg="red")

    click.echo()
    return updated
