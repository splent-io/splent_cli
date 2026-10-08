from splent_cli.services import context
import click
from pathlib import Path

from splent_cli.utils.feature_utils import (
    parse_feature_entry,
    workspace_feature_entries,
)


def _get_cache_entries(cache_root: Path) -> list:
    """Returns list of {namespace, name, version, is_versioned} dicts."""
    entries = []
    if not cache_root.exists():
        return entries
    for ns_dir in sorted(cache_root.iterdir()):
        if not ns_dir.is_dir():
            continue
        for feat_dir in sorted(ns_dir.iterdir()):
            if not feat_dir.is_dir():
                continue
            feat = feat_dir.name
            if "@" in feat:
                name, version = feat.split("@", 1)
                entries.append(
                    {
                        "namespace": ns_dir.name,
                        "name": name,
                        "version": version,
                        "is_versioned": True,
                    }
                )
            else:
                entries.append(
                    {
                        "namespace": ns_dir.name,
                        "name": feat,
                        "version": None,
                        "is_versioned": False,
                    }
                )
    return entries


def _get_all_product_refs(workspace: Path) -> set:
    """Every ``name[@version]`` any product declares, in any environment list.

    Cache directories carry no namespace, so the comparison key drops it.
    """
    refs = set()
    for entries in workspace_feature_entries(workspace).values():
        for entry in entries:
            _, name, version = parse_feature_entry(entry)
            refs.add(f"{name}@{version}" if version else name)
    return refs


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
        # Match against just name[@version] — pyproject doesn't include namespace
        ref_key = f"{e['name']}@{e['version']}" if e["is_versioned"] else e["name"]
        if ref_key not in refs:
            display_key = f"{e['namespace']}/{ref_key}"
            orphans.append(display_key)

    if not orphans:
        click.secho("✅ No orphaned features in cache.", fg="green")
        return

    click.secho(f"🗑  Orphaned cache entries ({len(orphans)}):", fg="yellow")
    for o in orphans:
        click.echo(f"  - {o}")


cli_command = cache_orphans
