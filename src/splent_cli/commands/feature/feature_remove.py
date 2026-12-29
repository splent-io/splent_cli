import os
import click
from splent_cli.utils.feature_package import package_dir
from splent_cli.services import context
from splent_cli.utils.feature_utils import (
    drop_feature_entries,
    FEATURE_LIST_KEYS,
    find_feature_entries,
    hot_uninstall,
    local_ref,
    normalize_namespace,
    parse_feature_entry,
    remove_feature_link,
    require_valid_feature_ref,
    set_feature_distribution,
)
from splent_cli.utils.archetype import has_migrations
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


def _keeps_tables(product_path: str, ns: str, name: str, version: str | None) -> bool:
    """Whether the feature leaves tables behind: its migrations were applied
    and never rolled back. Read before its link goes, which is where its
    migrations are looked up. When they cannot be read the answer is yes, so
    the reader hears of tables that may be there."""
    state = get_feature_state(product_path, feature_key(ns, name, version))
    if state not in ("migrated", "active"):
        return False
    leaf = f"{name}@{version}" if version else name
    package = str(
        package_dir(os.path.join(product_path, "features", ns, leaf), name, ns)
    )
    return not os.path.isdir(package) or has_migrations(package)


def _say_tables_stay(org: str, name: str, version: str | None) -> None:
    add = (
        f"splent feature:attach {org}/{name} {version}"
        if version
        else f"splent feature:add {org}/{name}"
    )
    click.secho(
        "  ⚠ Any tables it created stay in the database, with their data.\n"
        "    To drop them, add it back, roll it back and remove it again:\n"
        f"      {add}\n"
        f"      splent db:rollback {name} --to-base\n"
        f"      splent feature:remove {org}/{name}",
        fg="yellow",
    )


@click.command(
    "feature:remove",
    short_help="Remove a feature from the active product, pinned or editable (keeps files).",
)
@click.argument("feature_name", required=True)
@click.option("--namespace", "-n", help="Namespace (defaults to 'splent-io').")
@click.option(
    "--dev",
    "env_scope",
    flag_value="dev",
    help="Only remove from features_dev (development only).",
)
@click.option(
    "--prod",
    "env_scope",
    flag_value="prod",
    help="Only remove from features_prod (production only).",
)
@click.option(
    "--force",
    is_flag=True,
    help="Skip dependency and migration-state checks (use with care).",
)
@keeps_ci_workflows
def feature_remove(feature_name, namespace, env_scope, force):
    """
    Removes a feature from the current SPLENT product, pinned or editable:
    - Removes its entry from the feature lists in pyproject.toml
    - Removes its symlink under /workspace/<product>/features/<namespace>/
    The checkout and the cached release stay on disk, and so do the tables
    of a feature in use. Run splent db:rollback first to drop them.

    \b
    Without flags every list is searched (features, features_dev, features_prod).
    Use --dev or --prod to restrict the removal to one of them.
    """

    product = context.require_app()
    workspace = str(context.workspace())

    # Parse namespace from argument if present (e.g. "splent-io/splent_feature_auth_2fa"),
    # past any host in front (github.com/acme/splent_feature_x)
    feature_name = local_ref(feature_name, note=True)
    if "/" in feature_name and not namespace:
        namespace, feature_name = feature_name.split("/", 1)

    org = namespace or "splent-io"
    # Both end up in paths under features/<ns>/ and in a pip command: refuse
    # anything that is not one plain component before touching a file.
    require_valid_feature_ref(org, feature_name)
    org_safe = normalize_namespace(org)

    product_path = os.path.join(workspace, product)
    short = short_name(feature_name)

    # ── Update pyproject.toml ─────────────────────────────────────────
    pyproject_path = os.path.join(product_path, "pyproject.toml")
    if not os.path.exists(pyproject_path):
        click.secho("  pyproject.toml not found.", fg="red")
        raise SystemExit(1)

    data = load_toml(pyproject_path, what="pyproject.toml")

    # Search the list the flags point at, or all of them when there is no flag,
    # so a feature declared only in features_dev can still be removed.  Matching
    # normalizes the namespace spelling (splent-io == splent_io) and ignores any
    # pinned version, so every spelling of the entry is caught.
    keys = (f"features_{env_scope}",) if env_scope else FEATURE_LIST_KEYS
    declared = find_feature_entries(data, feature_name, namespace=org_safe, keys=keys)

    # Not declared in this namespace at all: nothing to remove, and nothing
    # to uninstall either, since the package may be the one another
    # namespace's declaration still runs.
    if not find_feature_entries(data, feature_name, namespace=org_safe):
        click.secho(f"  {short} not found in pyproject.toml under '{org}'.", fg="red")
        elsewhere = find_feature_entries(data, feature_name, namespace=None)
        if elsewhere:
            entries = sorted({entry for _, entry in elsewhere})
            first = entries[0]
            first_local = local_ref(first)
            other_ns = (
                first_local.split("/", 1)[0] if "/" in first_local else "splent-io"
            )
            click.secho(
                f"  It is declared as {', '.join(entries)}. "
                f"Use --namespace {other_ns}.",
                fg="yellow",
            )
        raise SystemExit(1)

    if not force:
        # Guard: dependency check
        dependents = get_dependents(product_path, feature_name)
        if dependents:
            click.secho(
                f"  Cannot remove '{short}': the following features depend on it:\n"
                + "".join(f"    - {d}\n" for d in dependents)
                + "  Remove those first, or use --force.",
                fg="red",
            )
            raise SystemExit(1)

        # Guard: migration state. The manifest is keyed on the version, so
        # the state is looked up under the key of each declaration about to
        # go, plus the bare key, which is what a pinned feature removed by
        # name alone used to be checked against, and never matched.
        candidates = {feature_key(org_safe, feature_name)}
        for _, entry in declared:
            _, entry_name, entry_version = parse_feature_entry(entry)
            candidates.add(feature_key(org_safe, entry_name, entry_version))
        # "active" is not a blocker: the framework marks every feature active
        # on each start, so it is the normal state of a feature in use.
        for key in sorted(candidates):
            state = get_feature_state(product_path, key)
            if state == "migrated":
                click.secho(
                    f"  {short} has migrations applied (state: {state}).\n"
                    f"  Roll them back first: splent db:rollback {feature_name} --to-base\n"
                    f"  Or use --force.",
                    fg="red",
                )
                raise SystemExit(1)

    removed = drop_feature_entries(data, feature_name, namespace=org_safe, keys=keys)
    # What survives the removal, e.g. a features entry when --dev was used.
    remaining = find_feature_entries(data, feature_name, namespace=org_safe)

    if removed:
        if not remaining:
            set_feature_distribution(data, feature_name, None)
        write_toml(pyproject_path, data)
        for features_key, _ in removed:
            click.echo(f"  {short} removed from {features_key}")
    else:
        # Restricted by --dev/--prod but declared in another list.
        lists = ", ".join(sorted({k for k, _ in remaining}))
        click.secho(
            f"  {short} is not in features_{env_scope}, it is declared in {lists}.",
            fg="yellow",
        )

    # ── Remove symlinks and manifest entries ──────────────────────────
    # One per removed declaration, unless a surviving declaration points at the
    # same symlink (the same entry may be listed in features and features_dev).
    kept = {parse_feature_entry(entry)[1:] for _, entry in remaining}
    tables_stay = None
    for _, entry in removed:
        _, entry_name, entry_version = parse_feature_entry(entry)
        if (entry_name, entry_version) in kept:
            continue
        if _keeps_tables(product_path, org_safe, entry_name, entry_version):
            tables_stay = (entry_name, entry_version)
        remove_feature_link(product_path, org_safe, entry_name, entry_version)
        remove_feature(
            product_path, product, feature_key(org_safe, entry_name, entry_version)
        )

    if remaining:
        click.secho("  done.", fg="green")
        return

    # Nothing left: clean up any leftover editable symlink and manifest entry.
    remove_feature_link(product_path, org_safe, feature_name)
    remove_feature(product_path, product, feature_key(org_safe, feature_name))

    # ── Hot uninstall from web container ──────────────────────────────
    hot_uninstall(product_path, feature_name)

    if tables_stay:
        _say_tables_stay(org, *tables_stay)

    click.secho("  done.", fg="green")
