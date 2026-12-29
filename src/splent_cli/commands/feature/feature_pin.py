"""
splent feature:pin

Pin all editable features to their latest cached version.

After running ``feature:release`` for editable features, this command updates
the product's pyproject.toml to reference the latest version found in
``.splent_cache/``, turning editable entries into pinned ones.
"""

import os
import re

import click
from packaging.version import InvalidVersion, Version

from splent_cli.services import context
from splent_cli.utils.feature_utils import (
    local_ref,
    parse_feature_entry,
    read_project_name,
    set_feature_distribution,
    with_version,
    write_features_to_data,
)
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.toml_edit import write_toml
from splent_cli.utils.ci_workflow import keeps_ci_workflows
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import FEATURE_LIST_KEYS, short_name


def _latest_cached_version(cache_base: str, feature_name: str) -> str | None:
    """Find the highest semver tag for *feature_name* in the cache directory.

    Ordered as versions, so v1.10.0 beats v1.9.0 and a final release beats
    its own pre-release (v1.2.3 over v1.2.3-rc1). Folders whose suffix is not
    a version (a branch checkout, say) are ignored.
    """
    if not os.path.isdir(cache_base):
        return None

    versions = []
    prefix = f"{feature_name}@"
    for entry in os.listdir(cache_base):
        if entry.startswith(prefix):
            tag = entry[len(prefix) :]
            if not re.match(r"v?\d+\.\d+\.\d+", tag):
                continue
            try:
                versions.append((Version(tag.removeprefix("v")), tag))
            except InvalidVersion:
                continue

    if not versions:
        return None

    versions.sort(reverse=True)
    return versions[0][1]  # tag string of highest version


@click.command(
    "feature:pin",
    short_help="Pin editable features to their latest cached version.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would change without modifying pyproject.toml.",
)
@context.requires_product
@keeps_ci_workflows
def feature_pin(dry_run):
    """Pin all editable features to their latest released version in cache.

    \b
    For each editable feature (no @version) declared in pyproject.toml,
    looks up the highest version in .splent_cache/ and updates the entry.

    \b
    Examples:
      splent feature:pin             # pin all editables
      splent feature:pin --dry-run   # preview without changes
    """
    workspace = str(context.workspace())
    product = context.require_app()
    pyproject_path = os.path.join(workspace, product, "pyproject.toml")

    data = load_toml(pyproject_path, what="pyproject.toml")

    click.echo()
    click.secho("  feature:pin", fg="cyan", bold=True)
    click.echo()

    pinned_count = 0

    for features_key in FEATURE_LIST_KEYS:
        features = data.get("tool", {}).get("splent", {}).get(features_key, [])
        if not features:
            continue

        updated = []
        for entry in features:
            ns_safe, name, version = parse_feature_entry(entry)

            if version:
                # Already pinned — keep as-is
                updated.append(entry)
                continue

            # Editable — look for latest in cache
            cache_base = str(features_cache(workspace, ns_safe))
            latest = _latest_cached_version(cache_base, name)

            if not latest:
                short = short_name(name)
                click.secho(
                    f"  ⚠  {short:<20} no cached version found, skipping", fg="yellow"
                )
                updated.append(entry)
                continue

            # Re-pin keeping the original namespace spelling and host
            if "/" in local_ref(entry):
                new_entry = with_version(entry, latest)
            else:
                new_entry = f"splent-io/{name}@{latest}"
            updated.append(new_entry)

            # The PyPI name this version was published under, recorded in the
            # same write as the pin, as feature:attach does.
            set_feature_distribution(
                data,
                name,
                read_project_name(os.path.join(cache_base, f"{name}@{latest}")),
            )

            short = short_name(name)
            click.secho(f"  ✓  {short:<20} → {latest}", fg="green")
            pinned_count += 1

        if updated != features:
            write_features_to_data(data, updated, key=features_key)

    if pinned_count == 0:
        click.secho("  No editable features to pin.", dim=True)
        click.echo()
        return

    if dry_run:
        click.echo()
        click.secho(
            f"  Dry run, {pinned_count} feature(s) would be pinned.", fg="yellow"
        )
        click.echo()
        return

    write_toml(pyproject_path, data)

    click.echo()
    click.secho(f"  ✅ Pinned {pinned_count} feature(s) in pyproject.toml.", fg="green")
    click.secho("  Run 'splent product:resolve' to update symlinks.", dim=True)
    click.echo()


cli_command = feature_pin
