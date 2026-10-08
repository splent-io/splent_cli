from splent_cli.services import context
import click
from pathlib import Path

from splent_cli.utils.cache_utils import (
    cache_entries,
    cache_entry_key,
    product_ref_keys,
)
from splent_cli.utils.feature_utils import workspace_feature_entries


def _get_cache_entries(cache_root: Path) -> list:
    """Returns list of {namespace, name, version, is_versioned, path} dicts."""
    return cache_entries(cache_root)


def _get_all_product_refs(workspace: Path) -> set:
    """Every ``(namespace, name, version)`` any product declares, in any
    environment list.

    The namespace is normalised and a bare entry belongs to the default
    namespace, so the keys compare directly with :func:`cache_entry_key`.
    """
    return product_ref_keys(workspace_feature_entries(workspace))


@click.command(
    "cache:orphans", short_help="Show cached features not referenced by any product."
)
def cache_orphans():
    """Lists features in the cache that no product references in its pyproject.toml."""
    workspace = context.workspace()
    cache_root = workspace / ".splent_cache" / "features"

    entries = _get_cache_entries(cache_root)
    if not entries:
        click.secho("ℹ️  Feature cache is empty.", fg="yellow")
        return

    refs = _get_all_product_refs(workspace)

    orphans = []
    for e in entries:
        if cache_entry_key(e) not in refs:
            ref_key = f"{e['name']}@{e['version']}" if e["is_versioned"] else e["name"]
            orphans.append(f"{e['namespace']}/{ref_key}")

    if not orphans:
        click.secho("✅ No orphaned features in cache.", fg="green")
        return

    click.secho(f"🗑  Orphaned cache entries ({len(orphans)}):", fg="yellow")
    for o in orphans:
        click.echo(f"  - {o}")


cli_command = cache_orphans
