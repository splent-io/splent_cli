import os
import click
import tomllib
from splent_cli.services import context
from splent_cli.utils.cache_utils import rmtree_force
from splent_cli.utils.feature_utils import (
    editable_feature_dir,
    find_feature_entries,
    get_normalize_feature_name_in_splent_format,
    normalize_namespace,
    parse_feature_entry,
)
from splent_cli.utils import project_toml


DEFAULT_NAMESPACE = os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io")


def _products_declaring_editable(workspace, feature_name, ns_safe) -> list[str]:
    """The products in the workspace that declare the feature without a version.

    Those are the ones running the editable copy, and the ones that break when
    it goes. The match ignores how the namespace is spelled.
    """
    used_in = []
    for item in sorted(os.listdir(workspace)):
        pyproject_path = os.path.join(workspace, item, "pyproject.toml")
        if not os.path.isfile(pyproject_path):
            continue
        try:
            with open(pyproject_path, "rb") as f:
                data = project_toml.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        for _, entry in find_feature_entries(data, feature_name, namespace=ns_safe):
            if parse_feature_entry(entry)[2] is None:
                used_in.append(item)
                break
    return used_in


@click.command(
    "feature:discard",
    short_help="Delete the editable copy of a feature from the workspace root (snapshots kept).",
)
@click.argument("feature_name", required=True)
@click.option("--namespace", default=DEFAULT_NAMESPACE, help="Feature namespace.")
@context.requires_product
def feature_discard(feature_name, namespace):
    """
    Delete the editable copy of a feature, the checkout at the workspace root:

      - Warns when a product in the workspace declares it without a version.
      - Removes ONLY that checkout, never the versioned snapshots in the cache.
    """

    workspace = str(context.workspace())
    ns_safe = normalize_namespace(namespace)
    feature_name = get_normalize_feature_name_in_splent_format(feature_name)

    # Editable copies live at the workspace root, next to splent_cli and
    # splent_framework. This used to look under .splent_cache/features/, where
    # they were kept before, and so never found one.
    editable_path = editable_feature_dir(workspace, feature_name, ns_safe)

    # 1) Check if editable exists
    if editable_path is None:
        click.echo(
            f"ℹ️ No editable copy of {feature_name} at the workspace root. "
            "Nothing to discard."
        )
        return

    click.echo(f"🧩 Editable feature detected at:\n   {editable_path}")

    # 2) Detect products using this editable feature
    used_in = _products_declaring_editable(workspace, feature_name, ns_safe)

    if used_in:
        click.echo("⚠️ This editable feature is currently being used in:")
        for product in used_in:
            click.echo(f"   - {product}")

        if not click.confirm(
            "Do you want to continue and break these products?", default=False
        ):
            click.echo("🚫 Aborted. Nothing removed.")
            raise SystemExit(1)

    # 3) Delete the checkout. A copy that came out of the cache through
    # feature:unlock may still carry read-only files, so a plain rmtree would
    # raise PermissionError and leave a partial delete.
    click.echo("🗑️ Removing editable feature folder...")
    try:
        rmtree_force(editable_path)
    except OSError as e:
        raise click.ClickException(
            f"Failed to remove editable feature at {editable_path}: {e}\n"
            "Check filesystem permissions and that no process is using the folder."
        )

    click.echo("✅ Editable feature removed.")
    click.echo("🎯 All versioned snapshots preserved.")


cli_command = feature_discard
