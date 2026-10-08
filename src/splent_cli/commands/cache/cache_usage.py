from splent_cli.services import context
import click
from pathlib import Path
from collections import defaultdict

from splent_cli.utils.feature_utils import (
    parse_feature_entry,
    workspace_feature_entries,
)


def _get_feature_usage(workspace: Path) -> dict:
    """Returns {feature_ref: [product_name, ...]} from all products' pyproject.toml.

    Every environment list counts (features, features_dev, features_prod);
    the ref is ``name[@version]`` without the namespace, like the cache.
    """
    usage = defaultdict(list)
    for product, entries in workspace_feature_entries(workspace).items():
        for entry in entries:
            _, name, version = parse_feature_entry(entry)
            usage[f"{name}@{version}" if version else name].append(product)
    return usage


@click.command("cache:usage", short_help="Show which products use each feature.")
@click.option("--feature", default=None, help="Filter by feature name (partial match).")
def cache_usage(feature):
    """Shows each feature and which product(s) declare it in their pyproject.toml."""
    workspace = context.workspace()

    usage = _get_feature_usage(workspace)
    if not usage:
        click.secho("ℹ️  No features declared in any product.", fg="yellow")
        return

    if feature:
        usage = {k: v for k, v in usage.items() if feature.lower() in k.lower()}
        if not usage:
            click.secho(f"⚠️  No features matching '{feature}'.", fg="yellow")
            return

    click.secho(f"Feature usage across {len(usage)} feature(s):\n", fg="cyan")
    for ref, products in sorted(usage.items()):
        click.secho(f"  {ref}", bold=True)
        for i, p in enumerate(products):
            connector = "└──" if i == len(products) - 1 else "├──"
            click.echo(f"    {connector} {p}")
        click.echo()


cli_command = cache_usage
