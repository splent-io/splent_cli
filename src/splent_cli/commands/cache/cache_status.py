from splent_cli.services import context
from splent_cli.commands.cache.cache_versions import sort_versions
from splent_cli.utils.feature_utils import editable_feature_dirs
import click
from pathlib import Path
from collections import defaultdict
from splent_cli.utils.cache_utils import features_cache


def _get_cache_grouped(cache_root: Path) -> dict:
    """Returns {namespace/name: [version_or_None, ...]} from cache."""
    grouped = defaultdict(list)
    if not cache_root.exists():
        return grouped
    for ns_dir in sorted(cache_root.iterdir()):
        if not ns_dir.is_dir():
            continue
        for feat_dir in sorted(ns_dir.iterdir()):
            if not feat_dir.is_dir():
                continue
            feat = feat_dir.name
            if "@" in feat:
                name, version = feat.split("@", 1)
                grouped[f"{ns_dir.name}/{name}"].append(version)
            else:
                grouped[f"{ns_dir.name}/{feat}"].append(None)
    return grouped


def _get_workspace_root_features(workspace: Path) -> dict:
    """Returns {namespace/name: ['workspace']} for editable features at workspace root."""
    grouped = defaultdict(list)
    for ns, name, _path in editable_feature_dirs(workspace):
        grouped[f"{ns}/{name}"].append("workspace")
    return grouped


@click.command(
    "cache:status", short_help="Show all cached features (versioned vs editable)."
)
def cache_status():
    """Lists all features in cache and workspace root, showing which are editable and which are versioned snapshots."""
    workspace = context.workspace()
    cache_root = features_cache(workspace)

    grouped = _get_cache_grouped(cache_root)
    # Merge editable features from workspace root
    for key, vals in _get_workspace_root_features(workspace).items():
        grouped[key].extend(vals)

    if not grouped:
        click.secho("ℹ️  Feature cache is empty.", fg="yellow")
        return

    total = sum(len(v) for v in grouped.values())
    click.secho(
        f"Feature cache · {len(grouped)} feature(s), {total} total entries:\n",
        fg="cyan",
    )

    for feature, versions in sorted(grouped.items()):
        click.secho(f"  {feature}", bold=True)
        sorted_versions = sort_versions(versions)
        for i, v in enumerate(sorted_versions):
            connector = "└──" if i == len(sorted_versions) - 1 else "├──"
            if v == "workspace":
                click.echo(
                    f"    {connector} "
                    + click.style("editable (workspace root)", fg="magenta")
                )
            elif v is None:
                click.echo(
                    f"    {connector} " + click.style("editable (cache)", fg="blue")
                )
            else:
                click.echo(
                    f"    {connector} "
                    + click.style(f"@{v}", fg="green")
                    + click.style(" (pinned)", fg="bright_black")
                )
        click.echo()


cli_command = cache_status
