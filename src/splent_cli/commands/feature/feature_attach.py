import os
import click
from splent_cli.services import compose, context, remote, whereabouts
from splent_cli.utils.feature_utils import (
    drop_feature_entries,
    entry_host,
    entry_matches_feature,
    find_feature_entries,
    hot_reinstall,
    parse_feature_entry,
    product_namespace_spelling,
    prune_feature_links,
    read_feature_list,
    read_project_name,
    remove_feature_link,
    set_feature_distribution,
    with_host,
    write_features_to_data,
)
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.toml_edit import write_toml
from splent_cli.utils.manifest import feature_key, remove_feature, set_feature_state
from splent_cli.utils.ci_workflow import keeps_ci_workflows
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import short_name


def _target_lists(env_scope, declared):
    """The lists the feature is declared in once attached.

    --dev, --prod or the contract's env decide when given. Otherwise the
    feature keeps the list(s) it is already declared in, so a new version of
    a dev-only feature stays dev-only; a feature not declared yet goes to
    ``features``.
    """
    if env_scope:
        return [f"features_{env_scope}"]
    return list(dict.fromkeys(key for key, _ in declared)) or ["features"]


@click.command(
    "feature:attach",
    short_help="Register a cached versioned feature in the active product.",
)
@click.argument("feature_identifier", required=True)
@click.argument("version", required=True)
@click.option(
    "--dev",
    "env_scope",
    flag_value="dev",
    help="Add to features_dev (development only).",
)
@click.option(
    "--prod",
    "env_scope",
    flag_value="prod",
    help="Add to features_prod (production only).",
)
@keeps_ci_workflows
def feature_attach(feature_identifier, version, env_scope):
    """
    Attach a cached feature version to the current product.

    - Fetches that version into the local cache if it is not there yet.
    - Updates pyproject.toml referencing feature@version. Without --dev or
      --prod (or a contract env), a feature already declared keeps its list.
    - Creates/updates the versioned symlink in features/<namespace>/.
    - Reinstalls the feature in the web container for hot reload.
    """
    product = context.require_app()
    ws = context.workspace()

    # --- Parse feature identifier -------------------------------------------
    try:
        feature_identifier = whereabouts.full_ref(feature_identifier)
    except remote.BadReference as exc:
        raise click.ClickException(str(exc)) from exc
    namespace, namespace_remote, namespace_fs, feature_name = (
        compose.parse_feature_identifier(feature_identifier)
    )
    # A host in front (github.com/acme/...) says which forge the feature
    # comes from; the cache and the links stay keyed by namespace/repo.
    host = entry_host(feature_identifier)

    cache_base = str(features_cache(ws, namespace_fs))
    product_path = str(ws / product)
    pyproject_path = os.path.join(product_path, "pyproject.toml")

    if not os.path.exists(pyproject_path):
        click.secho("  pyproject.toml not found.", fg="red")
        raise SystemExit(1)

    # ── Verify feature exists in cache ────────────────────────────────
    versioned_dir = os.path.join(cache_base, f"{feature_name}@{version}")

    if not os.path.exists(versioned_dir):
        # Asking to attach a version means wanting it, so fetch it rather
        # than printing the command that fetches it. Attaching after a
        # release, on a machine that has never seen that version, is the
        # normal case and not an error.
        from splent_cli.commands.feature.feature_clone import feature_clone
        from splent_cli.services.remote import CLONE_REF_NOT_FOUND

        click.secho(
            f"  {feature_name}@{version} is not in the cache yet, fetching it.",
            fg="bright_black",
        )
        # The callback, not the command: this is not a click context and
        # feature_attach is itself invoked from the release pipeline.
        #
        # Attaching pins the version, so it has to be that version. On its
        # own, feature:clone falls back to the default branch when a tag does
        # not exist, and that checkout would be pinned under the tag's name.
        outcome = feature_clone.callback(
            full_name=with_host(host, f"{namespace}/{feature_name}@{version}"),
            allow_default_branch=False,
        )
        if outcome == CLONE_REF_NOT_FOUND:
            click.secho(
                f"  {feature_name} has no version {version} on the forge, "
                "so there is nothing to attach.",
                fg="red",
            )
            click.echo(
                f"  Run 'splent feature:versions {feature_name}' to see the "
                "versions that exist."
            )
            raise SystemExit(1)
        if not os.path.exists(versioned_dir):
            click.secho(
                f"  {feature_name}@{version} could not be fetched, so there is "
                "nothing to attach.",
                fg="red",
            )
            raise SystemExit(1)

    short = short_name(feature_name)

    # ── Auto-detect env scope from feature contract ───────────────────
    if not env_scope:
        feat_pyproject = os.path.join(versioned_dir, "pyproject.toml")
        if os.path.isfile(feat_pyproject):
            feat_data = load_toml(feat_pyproject, what="pyproject.toml")
            contract_env = (
                feat_data.get("tool", {})
                .get("splent", {})
                .get("contract", {})
                .get("env")
            )
            if contract_env:
                env_scope = contract_env
                click.echo(
                    click.style("  scope    ", dim=True)
                    + f"contract declares env={contract_env} → features_{contract_env}"
                )

    # ── Update pyproject.toml ─────────────────────────────────────────
    data = load_toml(pyproject_path, what="pyproject.toml")

    # Keep one spelling of the namespace per product, whichever it already
    # uses, instead of whichever this invocation happened to be typed with.
    spelling = product_namespace_spelling(data, namespace_fs, namespace)

    # Every previous declaration of this feature, wherever it lives and however
    # its namespace is spelled (splent-io and splent_io are the same namespace).
    declared = find_feature_entries(data, feature_name, namespace=namespace_fs)
    # The host named now, else the one the product already declares.
    if host is None:
        host = next((entry_host(e) for _, e in declared if entry_host(e)), None)
    full_name = with_host(host, f"{spelling}/{feature_name}@{version}")
    target_keys = _target_lists(env_scope, declared)
    wanted = [(key, full_name) for key in target_keys]
    stale = [pair for pair in declared if pair not in wanted]
    where = ", ".join(target_keys)

    attaching = sorted(declared) != sorted(wanted)
    if attaching:
        # A list that declares the feature keeps it where it is, so a new pin
        # does not move the entry away from its neighbours and its comment
        # to the end of the list (a product's, after each release --attach).
        # Only a list it is new to gets it at the end, and the lists it
        # leaves lose it.
        keep_in_place: dict[str, int] = {}
        for key, entry in declared:
            if key in target_keys:
                at = read_feature_list(data, key).index(entry)
                keep_in_place[key] = min(at, keep_in_place.get(key, at))
        drop_feature_entries(
            data,
            feature_name,
            namespace=namespace_fs,
            keys=tuple(key for key, _ in declared if key not in keep_in_place),
        )
        for key in target_keys:
            features = read_feature_list(data, key)
            if key in keep_in_place:
                features = [
                    entry
                    for entry in features
                    if not entry_matches_feature(
                        entry, feature_name, namespace=namespace_fs
                    )
                ]
                features.insert(keep_in_place[key], full_name)
            else:
                features.append(full_name)
            write_features_to_data(data, features, key=key)

    # ── PyPI name, when it is not the feature's own ──────────────────
    # The production image installs pinned features from PyPI, so it has to
    # know the name this version was published under. A release under a name
    # of one's own (splent-feature-notes-alice) keeps the import package, and
    # this pin, as splent_feature_notes.
    distribution = read_project_name(versioned_dir)
    renamed = set_feature_distribution(data, feature_name, distribution)

    # One write, before anything else changes. When the edit cannot be made
    # exactly it is refused with nothing written, and the old links and
    # manifest entries are still there.
    if attaching or renamed:
        write_toml(pyproject_path, data)

    if not attaching:
        click.echo(f"  {short}@{version} already in {where}.")
    else:
        # Drop the stale declarations (other list, other version, other spelling
        # of the namespace) together with what each one created, so the feature
        # ends up declared once per list and with a single symlink.
        for stale_key, stale_entry in stale:
            _, stale_name, stale_version = parse_feature_entry(stale_entry)
            remove_feature_link(product_path, namespace_fs, stale_name, stale_version)
            remove_feature(
                product_path,
                product,
                feature_key(namespace_fs, stale_name, stale_version),
            )
            click.echo(
                click.style(f"  replacing {stale_entry} in {stale_key}", dim=True)
            )
        if env_scope:
            scope_label = f" ({env_scope} only)"
        elif target_keys != ["features"]:
            scope_label = f" (kept in {where})"
        else:
            scope_label = ""
        click.echo(f"  {short}@{version} attached{scope_label}")

    if renamed and distribution and distribution != feature_name:
        click.echo(f"  pypi     {short} is published on PyPI as {distribution}")

    # ── Create/update symlink ─────────────────────────────────────────
    product_features_dir = os.path.join(product_path, "features", namespace_fs)
    os.makedirs(product_features_dir, exist_ok=True)

    leaf = f"{feature_name}@{version}"
    new_link = os.path.join(product_features_dir, leaf)
    if os.path.islink(new_link):
        os.unlink(new_link)
    rel_target = os.path.relpath(versioned_dir, product_features_dir)
    os.symlink(rel_target, new_link)

    for gone in prune_feature_links(
        product_path, namespace_fs, feature_name, keep=leaf
    ):
        click.echo(click.style(f"  removing leftover link {gone}", dim=True))

    # ── Update manifest ───────────────────────────────────────────────
    key = feature_key(namespace_fs, feature_name, version)
    set_feature_state(
        product_path,
        product,
        key,
        "declared",
        namespace=namespace_fs,
        name=feature_name,
        version=version,
        mode="pinned",
    )

    # ── Hot reinstall in web container ────────────────────────────────
    # Symlink resolves to cache path — install from there
    install_path = (
        f"/workspace/{product}/features/{namespace_fs}/{feature_name}@{version}"
    )
    hot_reinstall(product_path, install_path, feature_name)

    click.secho("  done.", fg="green")
