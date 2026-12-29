from splent_cli.services import context
from splent_cli.utils.feature_utils import local_ref, normalize_namespace
from packaging.version import Version, InvalidVersion
import click
from splent_cli.utils.cache_utils import features_cache


def parse_version(value: str) -> Version | None:
    """The semver form of a cached version label ('v' prefix stripped), or None."""
    try:
        return Version(value.lstrip("v"))
    except InvalidVersion:
        return None


def sort_versions(values) -> list:
    """Sort cache entry labels for display.

    Versions follow semver order, with labels that do not parse after them
    (alphabetically). Two sentinels used by cache:status keep their place:
    ``None`` (legacy editable copy in the cache) comes first and
    ``"workspace"`` (editable copy at the workspace root) comes last.
    """

    def key(value):
        if value is None:
            return (0, Version("0"), "")
        if value == "workspace":
            return (3, Version("0"), value)
        parsed = parse_version(value)
        if parsed is None:
            return (2, Version("0"), value)
        return (1, parsed, value)

    return sorted(values, key=key)


def _is_safe_segment(segment: str) -> bool:
    """A namespace or feature name that maps to exactly one cache directory."""
    return (
        bool(segment)
        and segment != "."
        and "/" not in segment
        and "\\" not in segment
        and ".." not in segment
    )


@click.command("cache:versions", short_help="List all cached versions of a feature.")
@click.argument("feature_ref")
def cache_versions(feature_ref: str):
    """
    Show all versions of FEATURE_REF available in the local cache.

    \b
    FEATURE_REF format: namespace/feature_name
    Example:            splent_io/splent_feature_auth
    """
    feature_ref = local_ref(feature_ref, note=True)
    if "/" not in feature_ref:
        click.secho("❌ Use format: namespace/feature_name", fg="red")
        raise SystemExit(1)

    ns, rest = feature_ref.split("/", 1)
    name, at, version = rest.partition("@")
    if not (_is_safe_segment(ns) and _is_safe_segment(name)):
        click.secho("❌ Use format: namespace/feature_name", fg="red")
        raise SystemExit(1)
    if at and version:
        click.secho(
            f"ℹ️  Ignoring '@{version}', cache:versions lists every cached version.",
            fg="yellow",
        )

    ns_fs = normalize_namespace(ns)

    workspace = context.workspace()
    ns_dir = features_cache(workspace, ns_fs)

    if not ns_dir.exists():
        click.secho(f"⚠️  Namespace '{ns_fs}' not found in cache.", fg="yellow")
        return

    editable = ns_dir / name
    versioned = {
        d.name.split("@", 1)[1]: d
        for d in ns_dir.iterdir()
        if d.is_dir() and d.name.startswith(f"{name}@")
    }

    if not editable.exists() and not versioned:
        click.secho(f"⚠️  No cache entries found for {ns_fs}/{name}.", fg="yellow")
        return

    click.secho(f"Cache entries for {ns_fs}/{name}:", fg="cyan")
    if editable.exists() and editable.is_dir():
        click.echo("  " + click.style("editable", fg="blue") + "  (no version)")
    for version in sort_versions(versioned):
        click.echo("  " + click.style(f"@{version}", fg="green"))


cli_command = cache_versions
