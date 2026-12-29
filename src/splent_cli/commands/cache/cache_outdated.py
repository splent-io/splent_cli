from splent_cli.services import context
import click
from pathlib import Path
from collections import defaultdict
from packaging.version import Version

from splent_cli.commands.cache.cache_versions import parse_version, sort_versions
from splent_cli.utils.feature_utils import (
    normalize_namespace,
    parse_feature_entry,
    workspace_feature_entries,
)
from splent_cli.utils.cache_utils import features_cache


def _get_cache_versions(cache_root: Path) -> dict:
    """Returns {(namespace, name): [version, ...]} with all versioned snapshots in cache."""
    versions = defaultdict(list)
    if not cache_root.exists():
        return versions
    for ns_dir in cache_root.iterdir():
        if not ns_dir.is_dir():
            continue
        for feat_dir in ns_dir.iterdir():
            if not feat_dir.is_dir() or "@" not in feat_dir.name:
                continue
            name, version = feat_dir.name.split("@", 1)
            versions[(normalize_namespace(ns_dir.name), name)].append(version)
    return versions


def _latest(versions: list) -> str:
    """Returns the latest version string, using semver if possible.

    Valid versions beat unparseable ones; ties are broken by the raw string,
    so the result never depends on the order of ``versions``.
    """

    def sort_key(v):
        parsed = parse_version(v)
        return (parsed is not None, parsed or Version("0"), v)

    return max(versions, key=sort_key)


def _get_product_features(workspace: Path) -> dict:
    """Returns {product_name: {(namespace, feature_name): version_or_None}}.

    Every environment list counts (features, features_dev, features_prod).
    """
    products = {}
    for product, entries in workspace_feature_entries(workspace).items():
        features = {}
        for entry in entries:
            ns, name, version = parse_feature_entry(entry)
            features[(ns, name)] = version
        products[product] = features
    return products


@click.command(
    "cache:outdated",
    short_help="Show products using older feature versions than what is in cache.",
)
def cache_outdated():
    """
    Compares the version each product uses against all versions available in cache.
    Reports features where a newer version exists locally.
    """
    workspace = context.workspace()
    cache_root = features_cache(workspace)

    cache_versions = _get_cache_versions(cache_root)
    if not cache_versions:
        click.secho("ℹ️  No versioned snapshots in cache.", fg="yellow")
        return

    products = _get_product_features(workspace)
    if not products:
        click.secho("ℹ️  No products with declared features found.", fg="yellow")
        return

    outdated = []
    for product, features in sorted(products.items()):
        for (ns, feat), current_ver in features.items():
            name = f"{ns}/{feat}"
            available = cache_versions.get((ns, feat))
            if not available:
                continue
            if current_ver is None:
                # Editable — show available versions as informational
                outdated.append(
                    (product, name, "(editable)", _latest(available), available)
                )
                continue
            latest = _latest(available)
            latest_parsed = parse_version(latest)
            current_parsed = parse_version(current_ver)
            if latest_parsed is not None and current_parsed is not None:
                is_old = latest_parsed > current_parsed
            else:
                is_old = latest != current_ver
            if is_old:
                outdated.append((product, name, current_ver, latest, available))

    if not outdated:
        click.secho("✅ All products are on the latest cached version.", fg="green")
        return

    click.secho(f"Outdated features ({len(outdated)}):\n", fg="yellow")
    for product, name, current, latest, available in outdated:
        click.echo(
            f"  {click.style(product, bold=True)}  {name}  "
            f"{click.style(current, fg='red')} → {click.style(latest, fg='green')}"
        )
        others = sort_versions(set(available) - {latest})
        if others:
            click.echo(f"    also cached: {', '.join(others)}")
    click.echo()


cli_command = cache_outdated
