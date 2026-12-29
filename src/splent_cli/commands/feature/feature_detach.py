import os
import click
from splent_cli.services import context, compose
from splent_cli.utils.feature_utils import (
    entry_matches_feature,
    FEATURE_LIST_KEYS,
    find_feature_entries,
    hot_uninstall,
    parse_feature_entry,
    read_feature_list,
    remove_feature_link,
    require_valid_feature_ref,
    set_feature_distribution,
    with_version,
    write_features_to_data,
)
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.toml_edit import write_toml
from splent_cli.utils.manifest import (
    feature_key,
    remove_feature,
    get_dependents,
    get_feature_state,
)
from splent_cli.utils.ci_workflow import keeps_ci_workflows
from splent_cli.utils.refs import short_name


@click.command(
    "feature:detach",
    short_help="Unpin a released version: the entry goes back to editable (cache is kept).",
)
@click.argument("feature_identifier", required=True)
@click.argument("version", required=True)
@click.option(
    "--force",
    is_flag=True,
    help="Skip dependency and migration-state checks (use with care).",
)
@keeps_ci_workflows
def feature_detach(feature_identifier, version, force):
    """
    Unpin a released version, the reverse of feature:attach.

    - Drops @version from the entry in pyproject.toml, which stays as the
      bare, editable namespace/feature (feature:remove takes it out)
    - Removes symlink in features/<namespace>/
    - Leaves .splent_cache intact
    """
    product = context.require_app()
    ws = context.workspace()

    # --- Parse namespace + feature -----------------------------------------
    namespace, namespace_remote, namespace_fs, feature_name = (
        compose.parse_feature_identifier(feature_identifier)
    )
    # Each part becomes a path component of the symlink this removes.
    require_valid_feature_ref(namespace, feature_name, version)

    product_path = str(ws / product)
    pyproject_path = os.path.join(product_path, "pyproject.toml")
    short = short_name(feature_name)

    if not os.path.exists(pyproject_path):
        click.secho("  pyproject.toml not found.", fg="red")
        raise SystemExit(1)

    data = load_toml(pyproject_path, what="pyproject.toml")

    # Only a declared <feature>@<version> is detached. Anything else would
    # remove the link and uninstall the package the product still runs at
    # the version it does declare.
    declared = find_feature_entries(data, feature_name, namespace_fs)
    if not any(parse_feature_entry(e)[2] == version for _, e in declared):
        if declared:
            entries = ", ".join(sorted({e for _, e in declared}))
            click.secho(
                f"  {short}@{version} is not attached to this product. "
                f"Declared: {entries}.",
                fg="red",
            )
        else:
            click.secho(
                f"  {short} is not declared in this product under '{namespace}'.",
                fg="red",
            )
        raise SystemExit(1)

    if not force:
        # Guard: dependency check
        dependents = get_dependents(product_path, feature_name)
        if dependents:
            click.secho(
                f"  Cannot detach '{short}': the following features depend on it:\n"
                + "".join(f"    - {d}\n" for d in dependents)
                + "  Remove those first, or use --force.",
                fg="red",
            )
            raise SystemExit(1)

        # Guard: migration state. "active" is not a blocker, as in
        # feature:remove: the framework marks every feature active on each
        # start, so it is the normal state of a feature in use.
        key = feature_key(namespace_fs, feature_name, version)
        state = get_feature_state(product_path, key)
        if state == "migrated":
            click.secho(
                f"  {short} has migrations applied (state: {state}).\n"
                f"  Roll them back first: splent db:rollback {feature_name} --to-base\n"
                f"  Or use --force.",
                fg="red",
            )
            raise SystemExit(1)

    # ── Remove versioned reference from pyproject ─────────────────────
    changed = False
    for features_key in FEATURE_LIST_KEYS:
        features = read_feature_list(data, features_key)
        if not features:
            continue

        updated = []
        for entry in features:
            entry_version = parse_feature_entry(entry)[2]
            # Namespace spelling is normalized on both sides, so an entry written
            # as splent-io/… is detached by splent_io/… and vice versa.
            if (
                entry_matches_feature(entry, feature_name, namespace_fs)
                and entry_version == version
            ):
                # Drop the @version pin → revert to editable entry, the
                # namespace spelling and any host kept.
                updated.append(with_version(entry, None))
            else:
                updated.append(entry)

        if updated != features:
            write_features_to_data(data, updated, key=features_key)
            changed = True

    if changed:
        # Back to the editable checkout, which is never installed from PyPI.
        set_feature_distribution(data, feature_name, None)
        write_toml(pyproject_path, data)

    click.echo(f"  {short}@{version} removed from pyproject.toml")

    # ── Remove symlink ────────────────────────────────────────────────
    remove_feature_link(product_path, namespace_fs, feature_name, version)

    # ── Update manifest ───────────────────────────────────────────────
    key = feature_key(namespace_fs, feature_name, version)
    remove_feature(str(ws / product), product, key)

    # ── Hot uninstall from web container ──────────────────────────────
    hot_uninstall(product_path, feature_name)

    click.secho("  done.", fg="green")
