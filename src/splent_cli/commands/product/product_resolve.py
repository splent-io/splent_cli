import os
import shutil
from concurrent.futures import ThreadPoolExecutor

import click
import tomllib

from splent_cli.commands.feature.feature_clone import feature_clone
from splent_cli.services import context
from splent_cli.utils import project_toml
from splent_cli.utils.cache_utils import (
    cache_dir,
    features_cache,
    make_feature_writable,
    restore_snapshot,
)
from splent_cli.utils.ci_workflow import keeps_ci_workflows
from splent_cli.utils.feature_utils import (
    entry_host,
    local_ref,
    normalize_namespace,
    parse_feature_entry,
    read_features_from_data,
    with_host,
)
from splent_cli.utils.refs import short_name


def _splent_list(data: dict, key: str) -> list[str]:
    """Read [tool.splent.<key>] as a list of strings."""
    raw = data.get("tool", {}).get("splent", {}).get(key)
    if not isinstance(raw, list):
        return []
    return [x.strip() for x in raw if isinstance(x, str) and x.strip()]


# Clones run at once, no more: each is an SSH session against the forge,
# which turns away a burst of them.
MAX_PARALLEL_CLONES = 4


def _clone_missing(ctx, missing: list[tuple[str, str]]) -> dict[str, int]:
    """Clone each ``(cache_dir, full_name)`` and return the exit code per cache
    directory. A clone is mostly waiting on the network, so they overlap."""

    def clone(full_name: str) -> int:
        try:
            ctx.invoke(feature_clone, full_name=full_name)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 1
        return 0

    workers = min(MAX_PARALLEL_CLONES, len(missing)) or 1
    with ThreadPoolExecutor(max_workers=workers) as pool:
        codes = pool.map(clone, [full_name for _, full_name in missing])
        return {cache_dir: code for (cache_dir, _), code in zip(missing, codes)}


def _feature_env_tag(entry: str, dev_set: set[str], prod_set: set[str]) -> str:
    """Return a coloured tag string if the feature is env-specific."""
    if entry in dev_set:
        return click.style("  dev", fg="yellow")
    if entry in prod_set:
        return click.style("  prod", fg="magenta")
    return ""


@click.command(
    "product:resolve",
    short_help="Sync all versioned features from the forge into the local cache.",
)
@click.pass_context
@click.option(
    "--force",
    is_flag=True,
    help="Force reclone each feature (delete its cache folder first).",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip confirmation prompts (e.g. when deleting cache folders with --force).",
)
@click.option(
    "--dev",
    "mode",
    flag_value="dev",
    help="Resolve the base list plus features_dev.",
)
@click.option(
    "--prod",
    "mode",
    flag_value="prod",
    help="Resolve the base list plus features_prod.",
)
@click.option(
    "--strict",
    is_flag=True,
    help="Exit with code 1 when any feature could not be synced.",
)
@keeps_ci_workflows
def product_sync(ctx, force, yes, mode=None, strict=False):
    workspace = str(context.workspace())
    product = context.require_app()

    pyproject_path = os.path.join(workspace, product, "pyproject.toml")
    if not os.path.exists(pyproject_path):
        click.secho(f"pyproject.toml not found in product '{product}'", fg="red")
        raise SystemExit(1)

    try:
        with open(pyproject_path, "rb") as f:
            data = project_toml.load(f)
    except tomllib.TOMLDecodeError as e:
        click.secho(f"❌ Invalid pyproject.toml: {e}", fg="red")
        click.secho(f"   File: {pyproject_path}", fg="red", dim=True)
        raise SystemExit(1)

    # The list of the mode being resolved. Without a flag, SPLENT_ENV, and dev
    # when that is unset: on a first derive there is no docker/.env yet, and
    # reading "no environment" as "base list only" deleted the features_dev
    # links as stale.
    env = mode or context.resolve_env()
    features = read_features_from_data(data, env)

    if not features:
        click.secho("No features declared.", fg="yellow")
        return

    # Build env-specific sets for tagging
    dev_set = set(_splent_list(data, "features_dev"))
    prod_set = set(_splent_list(data, "features_prod"))

    # Clean stale symlinks
    features_dir = os.path.join(workspace, product, "features")
    _clean_stale_symlinks(features_dir, features)

    # Separate local (editable) from remote (pinned)
    remote_features = [f for f in features if "@" in f]
    local_features = [f for f in features if "@" not in f]

    # ── Header ──────────────────────────────────────────────
    click.echo()
    click.secho("  product:resolve", fg="cyan", bold=True, nl=False)
    click.echo(f"  {product}")
    click.echo()

    # Every feature that could not be linked. The loop goes on so the rest
    # are linked and every failure is listed, and the count decides the exit.
    failed = 0

    # ── Editable features ──────────────────────────────────
    click.secho(f"  Editable features ({len(local_features)})", bold=True)
    if not local_features:
        click.secho("    (none)", dim=True)
    else:
        # Compute column width for alignment
        names = []
        for entry in local_features:
            _, name, _ = parse_feature_entry(entry)
            names.append((short_name(name), entry, name))
        max_w = max(len(n[0]) for n in names)

        for short, entry, name in names:
            ns_safe, _, _ = parse_feature_entry(entry)
            feature_root = os.path.join(workspace, name)
            product_features_dir = os.path.join(workspace, product, "features", ns_safe)
            link_path = os.path.join(product_features_dir, name)

            if not os.path.exists(feature_root):
                marker = click.style("  ✗", fg="red")
                label = click.style(f"  {short:<{max_w}}", fg="red")
                tag = click.style("  not found", fg="red", dim=True)
                click.echo(f"  {marker}{label}{tag}")
                failed += 1
                continue

            _create_symlink(feature_root, product_features_dir, link_path)
            marker = click.style("  ✓", fg="green")
            label = f"  {short:<{max_w}}"
            loc = click.style("  workspace root", dim=True)
            tag = _feature_env_tag(entry, dev_set, prod_set)
            click.echo(f"  {marker}{label}{loc}{tag}")

    click.echo()

    # ── Pinned features ────────────────────────────────────
    click.secho(f"  Pinned features ({len(remote_features)})", bold=True)
    if not remote_features:
        click.secho("    (none)", dim=True)
    else:
        names_r = []
        for entry in remote_features:
            ns_safe, repo, version = parse_feature_entry(entry)
            # Extract raw namespace (e.g. "splent-io") for Git URLs;
            # ns_safe ("splent_io") is only for filesystem paths.
            local = local_ref(entry)
            ns_raw = local.split("/", 1)[0] if "/" in local else "splent-io"
            names_r.append((short_name(repo), entry, ns_safe, ns_raw, repo, version))
        max_w_r = max(len(n[0]) for n in names_r)

        def cache_dir_of(ns_safe, repo, version):
            return str(features_cache(workspace, ns_safe, f"{repo}@{version}"))

        # Force reclone
        if force:
            for _, _, ns_safe, _, repo, version in names_r:
                cache_dir = cache_dir_of(ns_safe, repo, version)
                if os.path.exists(cache_dir):
                    _force_remove_cache_dir(workspace, cache_dir, yes)

        # Clone what is missing, several at once, each from the host its
        # entry names
        missing = [
            (
                cache_dir_of(ns_safe, repo, version),
                with_host(entry_host(entry), f"{ns_raw}/{repo}@{version}"),
            )
            for _, entry, ns_safe, ns_raw, repo, version in names_r
            if not os.path.exists(cache_dir_of(ns_safe, repo, version))
        ]
        clone_codes = _clone_missing(ctx, missing) if missing else {}

        for short, entry, ns_safe, ns_raw, repo, version in names_r:
            cache_dir = cache_dir_of(ns_safe, repo, version)
            product_features_dir = os.path.join(workspace, product, "features", ns_safe)
            link_path = os.path.join(product_features_dir, f"{repo}@{version}")

            cloned = cache_dir in clone_codes
            if clone_codes.get(cache_dir, 0) != 0:
                marker = click.style("  ✗", fg="red")
                label = click.style(f"  {short:<{max_w_r}}", fg="red")
                ver = click.style(f"  {version}", fg="red", dim=True)
                click.echo(f"  {marker}{label}{ver}  clone failed")
                failed += 1
                continue

            restored = [] if cloned else restore_snapshot(cache_dir)
            _create_symlink(cache_dir, product_features_dir, link_path)
            marker = click.style("  ✓", fg="green")
            label = f"  {short:<{max_w_r}}"
            ver = click.style(f"  {version}", dim=True)
            src = click.style("  cached" if not cloned else "  cloned", dim=True)
            if restored:
                src += click.style(
                    f"  restored {len(restored)} file(s) to the release: "
                    + ", ".join(restored),
                    fg="yellow",
                )
            tag = _feature_env_tag(entry, dev_set, prod_set)
            click.echo(f"  {marker}{label}{ver}{src}{tag}")

    click.echo()

    # ── Manifest cleanup ───────────────────────────────────
    from splent_cli.utils.lifecycle import advance_state, resolve_feature_key_from_entry
    from splent_cli.utils.manifest import cleanup_stale_entries, get_feature_state

    active_keys = set()
    all_entries = remote_features + local_features
    for entry in all_entries:
        key, _, _, _ = resolve_feature_key_from_entry(entry)
        active_keys.add(key)

    product_path = os.path.join(workspace, product)
    removed = cleanup_stale_entries(product_path, product, active_keys)
    if removed:
        click.secho(f"  Cleaned {removed} stale manifest entries.", fg="yellow")

    for entry in all_entries:
        key, ns, name, version = resolve_feature_key_from_entry(entry)
        if get_feature_state(product_path, key) is None:
            advance_state(
                product_path,
                product,
                key,
                to="declared",
                namespace=ns,
                name=name,
                version=version,
            )

    from splent_cli.commands.product.product_create import leave_shell_to_features

    gone = leave_shell_to_features(product_path)
    if gone:
        click.secho(
            "  A feature brings the shell of the pages, so the one of the "
            f"template goes: {', '.join(gone)}",
            fg="yellow",
        )

    total = len(local_features) + len(remote_features)
    if not failed:
        click.secho(f"  Synced {total} features.", fg="green", bold=True)
        click.echo()
        return

    click.secho(
        f"  {total - failed} of {total} features synced, {failed} failed.",
        fg="red",
        bold=True,
    )
    click.echo()
    if strict:
        raise SystemExit(1)


def _clean_stale_symlinks(features_dir: str, declared: list[str]) -> None:
    """Remove symlinks in features/ that don't match any declared feature.

    This prevents accumulation of old version symlinks (e.g. @v1.2.5, @v1.2.7)
    when the pyproject now declares @v1.2.8.
    """
    if not os.path.isdir(features_dir):
        return

    # Build set of expected symlink names from declared features
    expected: set[str] = set()
    for entry in declared:
        entry = local_ref(entry)
        if "/" in entry:
            ns_raw, rest = entry.split("/", 1)
        else:
            ns_raw, rest = "splent-io", entry
        ns_safe = normalize_namespace(ns_raw)

        name, _, version = rest.partition("@")
        if version:
            expected.add(f"{ns_safe}/{name}@{version}")
        else:
            expected.add(f"{ns_safe}/{name}")

    # Walk features/<org>/ and remove non-matching symlinks
    removed = 0
    for org_dir in os.listdir(features_dir):
        org_path = os.path.join(features_dir, org_dir)
        if not os.path.isdir(org_path):
            continue
        for entry in os.listdir(org_path):
            key = f"{org_dir}/{entry}"
            entry_path = os.path.join(org_path, entry)
            if os.path.islink(entry_path) and key not in expected:
                os.unlink(entry_path)
                removed += 1

    if removed:
        click.secho(f"  Removed {removed} stale symlink(s).", fg="yellow")


def _force_remove_cache_dir(workspace: str, folder: str, yes: bool) -> None:
    """Safely delete a cached feature folder for --force reclone.

    Guards against accidental deletion: the path must resolve to a location
    inside the workspace ``.splent_cache`` directory, the user is asked to
    confirm unless ``--yes`` was passed, and read-only / permission errors
    during removal are reported as actionable messages instead of tracebacks.
    """
    cache_root = os.path.realpath(cache_dir(workspace))
    target = os.path.realpath(folder)

    # Path validation: refuse to rmtree anything outside .splent_cache.
    if target != cache_root and not target.startswith(cache_root + os.sep):
        click.secho(
            f"Refusing to delete '{folder}': not inside {cache_root}",
            fg="red",
        )
        raise SystemExit(1)
    if target == cache_root:
        click.secho(
            f"Refusing to delete the entire cache root: {cache_root}",
            fg="red",
        )
        raise SystemExit(1)

    if not yes:
        if not click.confirm(f"  Delete cached feature folder '{folder}'?"):
            click.secho("  Skipped (not confirmed).", fg="yellow")
            return

    make_feature_writable(folder)
    try:
        shutil.rmtree(folder, onerror=_rmtree_chmod_retry)
    except OSError as e:
        click.secho(f"Failed to delete cache folder '{folder}': {e}", fg="red")
        click.secho(
            "   Check filesystem permissions or remove it manually.",
            fg="red",
            dim=True,
        )
        raise SystemExit(1)


def _rmtree_chmod_retry(func, path, exc_info):
    """onerror handler for shutil.rmtree: chmod the path writable and retry.

    Handles read-only files/dirs that would otherwise raise PermissionError
    and leave the cache folder partially removed.
    """
    import stat

    try:
        os.chmod(path, stat.S_IRWXU)
    except OSError:
        raise
    func(path)


def _create_symlink(cache_dir, product_features_dir, link_path):
    os.makedirs(product_features_dir, exist_ok=True)
    rel_target = os.path.relpath(cache_dir, product_features_dir)
    try:
        os.symlink(rel_target, link_path)
    except FileExistsError:
        os.unlink(link_path)
        os.symlink(rel_target, link_path)
