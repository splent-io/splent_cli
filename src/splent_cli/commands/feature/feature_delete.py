import os
import shutil
import click
from splent_cli.services import context, compose
from splent_cli.utils.feature_utils import require_valid_feature_ref


@click.command(
    "feature:delete",
    short_help="Delete a versioned feature from the local cache (.splent_cache).",
)
@click.argument("feature_identifier", required=True)
@click.argument("version", required=True)
@click.option("--force", is_flag=True, help="Delete without asking.")
def feature_delete(feature_identifier, version, force):
    """
    Delete a versioned feature from SPLENT's cache.

    - Scans ALL products under /workspace
    - Detects which products use this feature@version
    - Warns clearly if the deletion will break products
    - Asks for confirmation unless --force is provided
    """
    workspace = str(context.workspace())

    # --- Parse namespace + feature -----------------------------------------
    namespace, namespace_remote, namespace_fs, feature_name = (
        compose.parse_feature_identifier(feature_identifier)
    )

    # Each part becomes one path component of the folder rmtree removes:
    # '..' or '/' in any of them would point it somewhere else.
    require_valid_feature_ref(namespace, feature_name, version)

    # Path to cached version
    ns_cache = os.path.join(workspace, ".splent_cache", "features", namespace_fs)
    leaf = f"{feature_name}@{version}"
    cache_dir = os.path.join(ns_cache, leaf)

    if not os.path.exists(cache_dir):
        click.echo(f"❌ Feature version not found in cache: {cache_dir}")
        raise SystemExit(1)

    # The folder itself, not a symlink to somewhere else, and directly inside
    # .splent_cache/features/<namespace>.
    real_dir = os.path.realpath(cache_dir)
    if (
        os.path.islink(cache_dir)
        or not os.path.isdir(real_dir)
        or os.path.dirname(real_dir) != os.path.realpath(ns_cache)
        or os.path.basename(real_dir) != leaf
    ):
        click.secho(
            f"  Refusing to delete {cache_dir}: it is not a cached feature folder "
            f"inside {ns_cache}.",
            fg="red",
        )
        raise SystemExit(1)

    click.echo(f"🗂️  Cache directory: {cache_dir}")

    # --- Scan all products --------------------------------------------------
    used_by = []

    for item in os.listdir(workspace):
        product_path = os.path.join(workspace, item)
        pyproject_path = os.path.join(product_path, "pyproject.toml")

        if os.path.isfile(pyproject_path):
            try:
                with open(pyproject_path, "r", encoding="utf-8") as f:
                    content = f.read()
            except OSError:
                continue

            if f"{feature_name}@{version}" in content:
                used_by.append(item)

    # --- Show which products use this feature ------------------------------
    if used_by:
        click.echo("\n🚨  The feature you are trying to delete is IN USE.\n")
        click.echo(f"Feature: {namespace_fs}/{feature_name}@{version}")
        click.echo("Used by the following products:\n")

        for p in used_by:
            click.echo(f"   • {p}")

        click.echo(
            "\n⚠️  Deleting this version will break these products until they:\n"
            "   - detach this version, or\n"
            "   - upgrade to another version.\n"
        )

        if not force:
            confirm = click.confirm(
                "Do you really want to delete it anyway?", default=False
            )
            if not confirm:
                click.echo("❌ Aborted.")
                raise SystemExit(1)
        else:
            click.echo("⚠️  --force supplied. Proceeding anyway.\n")

    else:
        click.echo("✅ No products depend on this version. Safe to delete.\n")

    # --- Delete -------------------------------------------------------------
    try:
        shutil.rmtree(cache_dir)
        click.echo(f"🧹 Deleted: {cache_dir}")
    except OSError as e:
        click.echo(f"❌ Failed to delete: {e}")
        raise SystemExit(1)

    click.echo("🎯 Feature version removed from cache.")
