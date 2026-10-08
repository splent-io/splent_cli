import click
import shutil
import os

from splent_cli.utils.path_utils import PathUtils
from splent_cli.services import context


class UploadsDirError(Exception):
    """The uploads directory of the active product cannot be resolved safely."""


def resolve_uploads_dir() -> str:
    """Return the uploads directory the features of the active product use.

    Features store public uploads under the app's static folder
    (``current_app.static_folder/uploads``), which for a product is
    ``<WORKING_DIR>/<product>/src/<product>/static/uploads``. The path is built
    from the product directory on disk, so the product does not need to be
    importable.

    Raises UploadsDirError when no product is selected, the product directory
    does not exist, or the resolved path is not strictly inside the product
    directory (for example a symlinked ``uploads`` pointing elsewhere).
    """
    product = os.getenv("SPLENT_APP", "")
    if not product or product in (".", "..") or os.sep in product or "/" in product:
        raise UploadsDirError(f"'{product}' is not a valid product name.")

    product_dir = os.path.realpath(PathUtils.get_app_base_dir())
    if not os.path.isdir(product_dir):
        raise UploadsDirError(f"Product directory not found: {product_dir}")

    uploads_dir = os.path.join(product_dir, "src", product, "static", "uploads")
    real_uploads = os.path.realpath(uploads_dir)
    package_dir = os.path.join(product_dir, "src", product)
    forbidden = {product_dir, os.path.join(product_dir, "src"), package_dir}
    if not real_uploads.startswith(product_dir + os.sep) or real_uploads in forbidden:
        raise UploadsDirError(
            f"{uploads_dir} resolves to {real_uploads}, which is not inside "
            f"the product directory {product_dir}. Nothing was deleted."
        )
    return real_uploads


def clear_product_uploads() -> list[str]:
    """Delete the contents of the active product's uploads directory.

    Prints the outcome and returns the errors (empty when everything was
    cleared or there was nothing to clear). It never raises SystemExit, so
    db:reset can call it after dropping the schema and still re-apply the
    migrations.
    """
    try:
        uploads_dir = resolve_uploads_dir()
    except UploadsDirError as e:
        click.echo(click.style(f"Cannot clear the 'uploads' directory. {e}", fg="red"))
        return [str(e)]

    if not os.path.isdir(uploads_dir):
        click.echo(click.style("The 'uploads' directory does not exist.", fg="yellow"))
        return []

    errors = []
    try:
        entries = sorted(os.listdir(uploads_dir))
    except OSError as e:
        entries = []
        errors.append(f"{uploads_dir}: {e}")

    for filename in entries:
        file_path = os.path.join(uploads_dir, filename)
        try:
            # A symlink is removed itself, never the directory it points to
            if os.path.islink(file_path) or not os.path.isdir(file_path):
                os.remove(file_path)
            else:
                shutil.rmtree(file_path)
        except OSError as e:
            errors.append(f"{filename}: {e}")

    if errors:
        click.echo(
            click.style(
                f"Error clearing the 'uploads' directory {uploads_dir}. "
                f"Could not delete {len(errors)} "
                f"{'entry' if len(errors) == 1 else 'entries'}.",
                fg="red",
            )
        )
        for err in errors:
            click.echo(click.style(f"  {err}", fg="red"))
    else:
        click.echo(
            click.style(
                "The contents of the 'uploads' directory have been successfully cleared.",
                fg="green",
            )
        )
    return errors


@click.command(
    "clear:uploads",
    short_help="Clear the contents of the uploads directory.",
)
@context.requires_product
def clear_uploads():
    if clear_product_uploads():
        raise SystemExit(1)
