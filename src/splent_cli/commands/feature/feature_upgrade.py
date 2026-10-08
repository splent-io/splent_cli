import os
import tomllib
from pathlib import Path

import click
import tomli_w
from packaging.version import Version, InvalidVersion

from splent_cli.services import context, registry
from splent_cli.utils import forge
from splent_cli.utils.feature_utils import (
    find_feature_entries,
    normalize_namespace,
    prune_feature_links,
    read_all_feature_entries,
    read_feature_list,
    read_project_name,
    set_feature_distribution,
    write_features_to_data,
)
from splent_cli.utils.io_utils import atomic_write, load_toml


# ── GitHub helpers ────────────────────────────────────────────────────────────


def _latest_remote_version(org: str, repo: str, token: str | None) -> str | None:
    """Return the latest tag from GitHub, or None if the repo has no tags."""
    try:
        tags = registry.list_tags(org, repo, token, max_pages=1)
    except registry.RegistryError as e:
        if e.status == 403 or e.rate_limited:
            # Most commonly GitHub rate-limiting an unauthenticated request.
            click.secho(
                f"  ⚠  Forge rate limit hit for {repo} (HTTP {e.status or 403}); skipping. "
                f"Set {forge.token_env_name()} to raise the limit.",
                fg="yellow",
            )
            return None
        click.secho(f"  ⚠  {e} fetching {repo}; skipping.", fg="yellow")
        return None
    if not tags:
        return None
    ordered = registry.semver_sorted(tags)
    return ordered[0] if ordered else tags[0]


# ── Pyproject helpers ─────────────────────────────────────────────────────────


def _read_features(pyproject_path: Path) -> list[dict]:
    """Return list of {name, version, ns_github, ns_fs} from the product's pyproject.

    Every list counts (features, features_dev, features_prod): a pin used only
    in one environment is still a pin to keep current. A feature declared in
    more than one list is listed once; _update_pyproject moves all of them.
    """
    if not pyproject_path.exists():
        return []
    with open(pyproject_path, "rb") as f:
        data = tomllib.load(f)
    refs = read_all_feature_entries(data)
    result = []
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        if "/" in ref:
            ns_part, rest = ref.split("/", 1)
            ns_fs = normalize_namespace(ns_part)
            # A pyproject writes the namespace the way a Python package
            # needs it, splent_io, and GitHub serves it as splent-io. Taking
            # it verbatim asked the API about an organisation that does not
            # exist, and every feature was then reported as already up to
            # date.
            ns_github = ns_fs.replace("_", "-")
        else:
            ns_github = "splent-io"
            ns_fs = "splent_io"
            rest = ref
        if "@" in rest:
            name, version = rest.split("@", 1)
        else:
            name, version = rest, None
        if (ns_fs, name) in seen:
            continue
        seen.add((ns_fs, name))
        result.append(
            {
                "name": name,
                "version": version,
                "ns_github": ns_github,
                "ns_fs": ns_fs,
            }
        )
    return result


def _update_pyproject(
    pyproject_path: Path, ns_fs: str, name: str, new_ver: str, cache_root: Path
):
    """Move every declaration of the feature to *new_ver*, in place.

    The PyPI name the new version is published under is recorded in the same
    write, as feature:attach does, so the production image installs the
    right distribution and no stale name is left behind.

    The entry is rewritten where it is declared, with the namespace spelled
    the way it already is. This used to be a text replace that spelled the
    namespace as the forge does (splent-io), while products spell it as the
    package does (splent_io), so an editable entry never matched: the
    symlink moved to the new version and the declaration stayed editable.
    """
    data = load_toml(pyproject_path, what="pyproject.toml")
    for key, entry in find_feature_entries(data, name, namespace=ns_fs):
        base = entry.partition("@")[0]
        entries = read_feature_list(data, key)
        entries[entries.index(entry)] = f"{base}@{new_ver}"
        write_features_to_data(data, entries, key=key)
    distribution = read_project_name(str(cache_root / ns_fs / f"{name}@{new_ver}"))
    set_feature_distribution(data, name, distribution)
    atomic_write(pyproject_path, tomli_w.dumps(data))


# ── Cache / clone helpers ─────────────────────────────────────────────────────


def _clone_if_missing(ns_fs: str, name: str, version: str, cache_root: Path):
    target = cache_root / ns_fs / f"{name}@{version}"
    if target.exists():
        return
    ns_github = ns_fs.replace("_", "-")
    from splent_cli.utils.git_url import clone as git_clone, CLONE_SUCCESS

    click.echo(f"  ⬇️  Cloning {ns_fs}/{name}@{version}...")
    # SSH first, then HTTPS. A pinned version that doesn't exist stays an error
    # here — upgrade must not silently fall back to a different ref.
    outcome, _used, err = git_clone(ns_github, name, str(target), ref=version)
    if outcome != CLONE_SUCCESS:
        raise click.ClickException(
            f"Could not clone {ns_fs}/{name}@{version} (tried SSH and HTTPS). {err}".strip()
        )
    from splent_cli.utils.cache_utils import make_feature_readonly

    make_feature_readonly(str(target))


def _update_symlink(
    product_path: Path, ns_fs: str, name: str, new_ver: str, cache_root: Path
):
    features_dir = product_path / "features" / ns_fs
    features_dir.mkdir(parents=True, exist_ok=True)
    new_link = features_dir / f"{name}@{new_ver}"
    target = cache_root / ns_fs / f"{name}@{new_ver}"
    if new_link.is_symlink():
        new_link.unlink()
    rel_target = os.path.relpath(str(target), str(features_dir))
    new_link.symlink_to(rel_target)
    # The link the previous declaration created, name@old for a pinned
    # feature or plain name for an editable one, and any other leftover.
    prune_feature_links(str(product_path), ns_fs, name, keep=new_link.name)


# ── Command ───────────────────────────────────────────────────────────────────


@click.command(
    "feature:upgrade",
    short_help="Upgrade declared features to the latest version on the forge.",
)
@click.argument("feature_ref", required=False)
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def feature_upgrade(feature_ref, yes):
    """
    Upgrade one or all features declared in the active product to the latest
    version available on the forge. Clones the new version if not already cached,
    then updates pyproject.toml and the feature symlink.

    \b
    With no arguments, checks all declared features.
    With <feature_name> (e.g. splent_feature_auth), upgrades only that one.
    """
    token = registry.github_token()
    workspace = context.workspace()
    product = context.require_app()

    product_path = workspace / product
    pyproject_path = product_path / "pyproject.toml"
    cache_root = workspace / ".splent_cache" / "features"

    features = _read_features(pyproject_path)
    if not features:
        click.secho("ℹ️  No features declared in pyproject.toml.", fg="yellow")
        return

    if feature_ref:
        name = feature_ref.split("/", 1)[1] if "/" in feature_ref else feature_ref
        features = [f for f in features if f["name"] == name]
        if not features:
            click.secho(f"  '{name}' is not declared in this product.", fg="red")
            raise SystemExit(1)

    # ── Resolve latest remote version for each feature ────────────────────────
    click.echo()
    click.secho("  Checking latest versions on the forge...", fg="bright_black")

    upgrades = []
    unchecked = []
    for feat in features:
        latest = _latest_remote_version(feat["ns_github"], feat["name"], token)
        if not latest:
            # Not the same as being up to date, and saying so would be a
            # lie about the one thing this command is for.
            unchecked.append(feat["name"])
            continue

        current = feat["version"]
        if current is None:
            # editable → offer to pin to latest
            upgrades.append({**feat, "latest": latest})
            continue

        try:
            is_newer = Version(latest.lstrip("v")) > Version(current.lstrip("v"))
        except InvalidVersion:
            is_newer = latest != current

        if is_newer:
            upgrades.append({**feat, "latest": latest})

    if unchecked:
        click.echo()
        click.secho(
            f"  ⚠  Could not check {len(unchecked)}: {', '.join(unchecked)}",
            fg="yellow",
        )
        click.secho(
            "     Whatever is declared for these was left alone. They may or\n"
            "     may not have a newer version.",
            dim=True,
        )

    if not upgrades:
        click.echo()
        if unchecked and len(unchecked) == len(features):
            click.secho("  Nothing could be checked.", fg="yellow")
        else:
            click.secho(
                "  ✅ Every feature that could be checked is at its latest version.",
                fg="green",
            )
        click.echo()
        return

    click.echo()
    click.secho(f"  Features to upgrade ({len(upgrades)}):\n", fg="cyan")
    for u in upgrades:
        cur_label = click.style(u["version"] or "editable", fg="red")
        new_label = click.style(u["latest"], fg="green")
        click.echo(f"    {u['ns_fs']}/{u['name']}    {cur_label} → {new_label}")

    click.echo()
    if not yes and not click.confirm("  Proceed with upgrade?"):
        click.echo("  ❎ Cancelled.")
        raise SystemExit(0)

    click.echo()
    from splent_cli.utils.lifecycle import require_state
    from splent_cli.utils.manifest import feature_key, remove_feature, set_feature_state

    # Upgrades that did not go through. They make the command exit 1, so
    # scripts and feature:outdated --upgrade do not count them as done.
    failed: list[str] = []
    for u in upgrades:
        # Guard: cannot upgrade a feature with applied migrations
        key = feature_key(u["ns_fs"], u["name"], u["version"])
        try:
            require_state(str(product_path), key, command="feature:upgrade")
        except SystemExit:
            failed.append(u["name"])
            continue

        try:
            _clone_if_missing(u["ns_fs"], u["name"], u["latest"], cache_root)
            _update_pyproject(
                pyproject_path, u["ns_fs"], u["name"], u["latest"], cache_root
            )
            _update_symlink(
                product_path, u["ns_fs"], u["name"], u["latest"], cache_root
            )
            # The manifest is keyed on the version, so the old record goes
            # and the new version starts over as declared and pinned.
            remove_feature(str(product_path), product, key)
            set_feature_state(
                str(product_path),
                product,
                feature_key(u["ns_fs"], u["name"], u["latest"]),
                "declared",
                namespace=u["ns_fs"],
                name=u["name"],
                version=u["latest"],
                mode="pinned",
            )
            click.secho(f"  ✔  {u['ns_fs']}/{u['name']} → {u['latest']}", fg="green")
        except Exception as e:
            click.secho(f"  ✖  {u['ns_fs']}/{u['name']}: {e}", fg="red")
            failed.append(u["name"])

    click.echo()
    if failed:
        click.secho(
            f"  {len(failed)} upgrade(s) did not go through ({', '.join(failed)}).",
            fg="red",
        )
        if len(failed) < len(upgrades):
            click.secho(
                "  Run 'splent product:resolve' to reinstall pip dependencies "
                "for the others.",
                fg="cyan",
            )
    else:
        click.secho(
            "  Done. Run 'splent product:resolve' to reinstall pip dependencies.",
            fg="cyan",
        )
    click.echo()

    if not token:
        click.secho(
            f"  💡 Set {forge.token_env_name()} to avoid rate limits.", fg="yellow"
        )
        click.echo()

    if failed:
        raise SystemExit(1)


cli_command = feature_upgrade
