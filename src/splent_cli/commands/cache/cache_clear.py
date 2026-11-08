from splent_cli.services import context, compose
import re
import click
from pathlib import Path

from splent_cli.utils.cache_utils import rmtree_force
from splent_cli.utils.feature_utils import (
    local_ref,
    normalize_namespace,
    parse_feature_entry,
)

# A namespace, feature name or version is a single path component: it can
# never be empty, a path, "." or "..", so a scope always stays inside
# .splent_cache/features.
_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*$")


def _plain(value: str, pattern=_NAME_RE) -> bool:
    return bool(pattern.match(value)) and ".." not in value


def _validate_namespace(ctx, param, value):
    if value is None:
        return None
    if not _plain(value):
        raise click.BadParameter(
            "must be a namespace name such as splent_io or splent-io,"
            " not empty and not a path."
        )
    return normalize_namespace(value)


def _validate_feature(ctx, param, value):
    if value is None:
        return None
    value = local_ref(value, note=True)
    base, at, version = value.partition("@")
    explicit_ns, slash, name = base.rpartition("/")
    if (
        not _plain(name)
        or (slash and not _plain(explicit_ns))
        or (at and not _plain(version, _VERSION_RE))
    ):
        raise click.BadParameter(
            "must be a feature name such as splent_feature_notes, optionally"
            " with a namespace and a version (splent-io/splent_feature_notes@v1.2.0)."
        )
    ns, name, version = parse_feature_entry(value)
    return {
        "raw": value,
        "namespace": ns if slash else None,
        "name": name,
        "version": version,
    }


def _matches(entry_name: str, name: str, version: str | None) -> bool:
    if version:
        return entry_name == f"{name}@{version}"
    return entry_name.split("@", 1)[0] == name


def _delete(target: Path, cache_root: Path) -> None:
    """Delete one cache entry or namespace, refusing anything that is not a
    real directory directly under ``cache_root`` or one of its namespaces.

    Raises ``OSError`` when the target is refused or cannot be removed.
    """
    root = cache_root.resolve()
    parent = target.parent.resolve()
    if (
        target.is_symlink()
        or not target.is_dir()
        or target.resolve().parent != parent
        or (parent != root and parent.parent != root)
    ):
        raise OSError(
            f"refusing to delete {target}, it is not a directory inside {cache_root}"
        )
    rmtree_force(target)


@click.command(
    "cache:clear",
    short_help="Clear the feature version cache (.splent_cache), totally or partially.",
)
@click.option(
    "--namespace",
    default=None,
    callback=_validate_namespace,
    help="Clear only a specific namespace (e.g. splent_io or splent-io).",
)
@click.option(
    "--feature",
    default=None,
    callback=_validate_feature,
    help=(
        "Clear the entries of one feature, given as a bare name (all versions,"
        " editable included), name@version or namespace/name[@version]."
    ),
)
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def cache_clear(namespace, feature, yes):
    """
    Deletes entries from the feature cache and removes broken symlinks in products.

    \b
    Scope (most to least specific):
      --feature splent_feature_auth          → every entry of that feature
      --feature splent_feature_auth@v1.2.0   → only that version
      --feature splent-io/splent_feature_auth → that feature in one namespace
      --namespace splent_io                  → the entire namespace folder
      (no options)                           → the entire feature cache
    """
    if feature is not None and feature["namespace"] is not None:
        if namespace is not None and namespace != feature["namespace"]:
            raise click.BadParameter(
                f"names namespace '{feature['namespace']}' but --namespace"
                f" is '{namespace}'.",
                param_hint="'--feature'",
            )
        namespace = feature["namespace"]

    workspace = context.workspace()
    cache_root = workspace / ".splent_cache" / "features"

    if not cache_root.is_dir():
        click.secho("⚠️  No .splent_cache/features directory found.", fg="yellow")
        raise SystemExit(0)

    # Resolve targets
    if feature is not None:
        targets = []
        if namespace is not None:
            search_in = [cache_root / namespace]
        else:
            search_in = sorted(cache_root.iterdir())
        for ns_dir in search_in:
            if ns_dir.is_symlink() or not ns_dir.is_dir():
                continue
            for feat_dir in sorted(ns_dir.iterdir()):
                if feat_dir.is_dir() and _matches(
                    feat_dir.name, feature["name"], feature["version"]
                ):
                    targets.append(feat_dir)
        if not targets:
            label = f"'{feature['raw']}'" + (
                f" in namespace '{namespace}'" if namespace is not None else ""
            )
            click.secho(f"⚠️  No cache entries found for {label}.", fg="yellow")
            raise SystemExit(0)
        description = f"{len(targets)} entry/entries for feature '{feature['raw']}'"
    elif namespace is not None:
        targets = [cache_root / namespace]
        if not targets[0].is_dir():
            click.secho(f"⚠️  Namespace '{namespace}' not found in cache.", fg="yellow")
            raise SystemExit(0)
        description = f"namespace '{namespace}'"
    else:
        targets = sorted(cache_root.iterdir())
        description = "entire feature cache"

    if not yes and not click.confirm(
        f"⚠️  This will permanently delete the {description}. Continue?"
    ):
        click.echo("❎ Cancelled.")
        raise SystemExit(0)

    # Delete, one entry at a time so a failure never stops the cleanup.
    failures = []
    for t in targets:
        try:
            if (
                feature is None
                and namespace is None
                and (t.is_symlink() or not t.is_dir())
            ):
                # Stray file or link directly in features/: unlink, never follow.
                t.unlink()
            else:
                _delete(t, cache_root)
        except OSError as exc:
            failures.append(t)
            click.secho(
                f"  Could not delete {t.relative_to(cache_root)}: {exc}",
                fg="red",
                err=True,
            )
    cache_root.mkdir(parents=True, exist_ok=True)
    if not failures:
        click.secho(f"🧹 Cleared: {description}.", fg="green")

    # Clean broken symlinks
    removed = compose.remove_broken_symlinks(workspace)
    if removed:
        click.secho(f"🔗 Removed {removed} broken feature symlink(s).", fg="yellow")
    else:
        click.secho("✅ No broken symlinks found.", fg="green")

    if failures:
        click.secho(
            f"{len(failures)} cache entry/entries could not be deleted. Check the"
            " filesystem permissions (files written by a container may belong"
            " to root) and remove them by hand.",
            fg="red",
            err=True,
        )
        raise SystemExit(1)


cli_command = cache_clear
