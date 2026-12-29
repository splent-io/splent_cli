from splent_cli.services import context, compose
import click
import os
import tomllib
from pathlib import Path

from splent_cli.utils.cache_utils import (
    cache_entries,
    cache_entry_key,
    product_ref_keys,
    rmtree_force,
)
from splent_cli.utils.feature_utils import (
    load_product_pyproject,
    read_all_feature_entries,
)
from splent_cli.utils.cache_utils import features_cache


def _get_cache_entries(cache_root: Path) -> list:
    return cache_entries(cache_root)


def _scan_product_entries(workspace: Path) -> tuple[dict, list]:
    """Strict variant of ``workspace_feature_entries`` for a destructive command.

    Returns ``({product: entries}, [(directory, error), ...])``. A non-hidden
    directory holding a pyproject.toml that cannot be read or parsed is a
    failure, not a product to skip: it may pin entries that would otherwise
    look orphaned. Directories without a pyproject.toml are ignored.
    """
    products: dict[str, list[str]] = {}
    failures: list[tuple[str, str]] = []
    try:
        children = sorted(os.scandir(workspace), key=lambda e: e.name)
    except OSError as e:
        return products, [(str(workspace), str(e))]
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            data = load_product_pyproject(child.path)
        except FileNotFoundError:
            continue
        except (OSError, tomllib.TOMLDecodeError) as e:
            failures.append((child.name, str(e)))
            continue
        entries = read_all_feature_entries(data)
        if entries:
            products[child.name] = entries
    return products, failures


def _get_all_product_refs(workspace: Path) -> set:
    """Every ``(namespace, name, version)`` any product declares.

    Raises ``SystemExit(1)`` when a product's pyproject.toml cannot be read.
    """
    products, failures = _scan_product_entries(workspace)
    if failures:
        click.secho(
            "cache:prune stopped because these pyproject.toml files could not be read.",
            fg="red",
            err=True,
        )
        for directory, error in failures:
            click.secho(f"  - {directory}/pyproject.toml ({error})", fg="red", err=True)
        click.secho(
            "   Every entry they pin would look orphaned. Fix them and run"
            " cache:prune again. Nothing was deleted.",
            fg="red",
            err=True,
        )
        raise SystemExit(1)
    return product_ref_keys(products)


@click.command(
    "cache:prune", short_help="Remove orphaned cache entries not used by any product."
)
@click.option("--dry-run", is_flag=True, help="List them and delete nothing.")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def cache_prune(dry_run, yes):
    """
    Removes cache entries that no product references in its pyproject.toml,
    then cleans up broken symlinks in products.

    Stops without deleting anything when a product's pyproject.toml cannot
    be parsed.
    """
    workspace = context.workspace()
    cache_root = features_cache(workspace)

    entries = _get_cache_entries(cache_root)
    if not entries:
        click.secho("ℹ️  Feature cache is empty.", fg="yellow")
        return

    refs = _get_all_product_refs(workspace)

    orphans = [e for e in entries if cache_entry_key(e) not in refs]

    if not orphans:
        click.secho("✅ Nothing to prune, no orphaned entries.", fg="green")
        return

    click.secho(f"Orphaned entries to remove ({len(orphans)}):", fg="yellow")
    for e in orphans:
        click.echo(f"  - {_label(e)}")

    click.echo()
    if dry_run:
        click.echo("Nothing deleted. Run cache:prune without --dry-run to remove them.")
        return
    if not yes and not click.confirm("Remove all of the above?"):
        click.echo("❎ Cancelled.")
        raise SystemExit(0)

    failures = []
    for e in orphans:
        try:
            rmtree_force(e["path"])
        except OSError as exc:
            failures.append((e, exc))
            click.secho(f"  Could not delete {_label(e)}: {exc}", fg="red", err=True)

    pruned = len(orphans) - len(failures)
    if pruned:
        click.secho(f"🧹 Pruned {pruned} orphaned cache entry/entries.", fg="green")

    removed = compose.remove_broken_symlinks(workspace)
    if removed:
        click.secho(f"🔗 Removed {removed} broken feature symlink(s).", fg="yellow")
    else:
        click.secho("✅ No broken symlinks found.", fg="green")

    if failures:
        click.secho(
            f"{len(failures)} cache entry/entries could not be deleted. Check the"
            " filesystem permissions (files written by a container may belong"
            " to root) and remove them by hand.",
            fg="red",
            err=True,
        )
        raise SystemExit(1)


def _label(e: dict) -> str:
    version = f"@{e['version']}" if e["is_versioned"] else "  (editable)"
    return f"{e['namespace']}/{e['name']}{version}"


cli_command = cache_prune
