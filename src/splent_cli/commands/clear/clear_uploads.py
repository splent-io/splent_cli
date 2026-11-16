import importlib.util
import os
import shutil

import click

from splent_cli.utils.path_utils import PathUtils
from splent_cli.services import context
from splent_cli.utils.workspace_entities import package_of


class UploadsDirError(Exception):
    """The uploads directory of the active product cannot be resolved safely."""


# Top-level directories of a system or a container. No product keeps its
# uploads in one of them, and emptying one would take the machine with it.
_SYSTEM_DIRS = {
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/home",
    "/lib",
    "/lib64",
    "/opt",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/srv",
    "/sys",
    "/tmp",
    "/usr",
    "/var",
    # macOS: its own top level, and /private, where /etc, /tmp and /var lead.
    "/Applications",
    "/Library",
    "/System",
    "/Users",
    "/Volumes",
    "/private",
}

# What a directory of code has at its top and a directory of uploads never
# has. A PROTECTED_UPLOADS_DIR pointing at a checkout is refused on sight.
_CODE_MARKERS = ("pyproject.toml", "setup.py", ".git", "__init__.py")


def _instance_path(product: str, product_dir: str) -> str:
    """Flask's instance folder for the product's app.

    A product running from its source tree, as in development, gets
    ``<product>/src/instance``. One installed outside it, as the production
    image installs it, gets the folder Flask picks for an installed package.
    """
    try:
        spec = importlib.util.find_spec(product)
    except (ImportError, ValueError):
        spec = None
    # A namespace match (the product directory itself on sys.path) has no
    # origin and says nothing about where the app runs from.
    origin = os.path.realpath(spec.origin) if spec and spec.origin else ""
    if origin and not origin.startswith(product_dir + os.sep):
        try:
            from flask.sansio.scaffold import find_package
        except ImportError:
            find_package = None
        if find_package is not None:
            prefix, package_path = find_package(product)
            if prefix is not None:
                return os.path.join(prefix, "var", f"{product}-instance")
            return os.path.join(package_path, "instance")
    return os.path.join(product_dir, "src", "instance")


def _configured_dir(app) -> str:
    """PROTECTED_UPLOADS_DIR as the app reads it: its config, then the
    environment. Every command starts with the product's env files loaded
    (utils/dynamic_imports), so the environment here is the app's."""
    if app is not None:
        configured = app.config.get("PROTECTED_UPLOADS_DIR")
        if configured:
            return str(configured)
    return os.getenv("PROTECTED_UPLOADS_DIR", "").strip()


def _system_dirs() -> set:
    """The system directories, and where each leads: on macOS /etc is a link
    to /private/etc, which the realpath of a configured /etc gives."""
    return _SYSTEM_DIRS | {os.path.realpath(path) for path in _SYSTEM_DIRS}


def _refuse(path: str, real: str, why: str):
    shown = path if path == real else f"{path} (resolves to {real})"
    raise UploadsDirError(f"{shown} {why}. Nothing was deleted.")


def resolve_uploads_dir(app=None) -> str:
    """Return the directory where the product's app keeps protected uploads.

    That is where the files of the hub live (hubfile and dataset write under
    it, media keeps its restricted files there): PROTECTED_UPLOADS_DIR, which
    the production compose mounts as a named volume, or, when it is empty,
    ``<instance_path>/protected_uploads``, the framework's fallback
    (splent_framework.utils.path_utils.protected_uploads_dir). With ``app``
    the path comes from the app itself; without it, from the environment and
    the product on disk, so the product does not need to be importable.

    Raises UploadsDirError when no product is selected, the product directory
    does not exist, or the path is one no uploads directory can be: relative,
    the root, a system directory, the home directory, the workspace, the
    product or its package, anything holding one of them, or a directory with
    code at its top.
    """
    product = context.active_app() or ""
    if not product or product in (".", "..") or os.sep in product or "/" in product:
        raise UploadsDirError(f"'{product}' is not a valid product name.")

    product_dir = os.path.realpath(PathUtils.get_app_base_dir())
    if not os.path.isdir(product_dir):
        raise UploadsDirError(f"Product directory not found: {product_dir}")
    # What Python imports and Flask names the app after, not the folder.
    product = package_of(product_dir)

    configured = _configured_dir(app)
    if configured:
        uploads_dir = configured
    elif app is not None:
        uploads_dir = os.path.join(app.instance_path, "protected_uploads")
    else:
        uploads_dir = os.path.join(
            _instance_path(product, product_dir), "protected_uploads"
        )

    if not os.path.isabs(uploads_dir):
        raise UploadsDirError(
            f"PROTECTED_UPLOADS_DIR={uploads_dir} is not an absolute path, so it "
            "depends on where the app was started. Nothing was deleted."
        )

    real = os.path.realpath(uploads_dir)
    if real == os.sep or real in _system_dirs():
        _refuse(uploads_dir, real, "is a system directory")
    if real == os.path.realpath(os.path.expanduser("~")):
        _refuse(uploads_dir, real, "is the home directory")

    package_dir = os.path.join(product_dir, "src", product)
    guarded = [product_dir, package_dir]
    workspace = PathUtils.get_working_dir()
    if workspace:
        guarded.append(os.path.realpath(workspace))
    for kept in guarded:
        if real == kept or kept.startswith(real + os.sep):
            _refuse(uploads_dir, real, f"holds {kept}")
    if real.startswith(package_dir + os.sep):
        _refuse(uploads_dir, real, f"is inside the product's package {package_dir}")
    for marker in _CODE_MARKERS:
        if os.path.lexists(os.path.join(real, marker)):
            _refuse(uploads_dir, real, f"has a {marker}, so it holds code, not uploads")
    return real


def clear_product_uploads(app=None) -> list[str]:
    """Delete the contents of the active product's protected uploads.

    Prints the outcome and returns the errors (empty when everything was
    cleared or there was nothing to clear). It never raises SystemExit, so
    db:reset can call it after dropping the schema and still re-apply the
    migrations. It does not ask: its callers do.
    """
    try:
        uploads_dir = resolve_uploads_dir(app)
    except UploadsDirError as e:
        click.echo(click.style(f"Cannot clear the uploads directory. {e}", fg="red"))
        return [str(e)]

    if not os.path.isdir(uploads_dir):
        click.echo(
            click.style(
                f"The uploads directory {uploads_dir} does not exist.", fg="yellow"
            )
        )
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
                f"Error clearing the uploads directory {uploads_dir}. "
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
                f"The contents of the uploads directory {uploads_dir} have been "
                "successfully cleared.",
                fg="green",
            )
        )
    return errors


def _run_where_the_uploads_are(product: str, env: str, yes: bool) -> None:
    """Run this command in the product's web container when it is up there.

    PROTECTED_UPLOADS_DIR is a path inside that container, and in production
    a named volume only that container mounts: emptying the same path from
    the CLI container would empty a directory the app never reads, and say
    it worked. That container is ``<product>_web`` in development and
    ``<product>_web_deploy`` in production; only the first was looked for,
    so a production deployment was never reached.

    Returns when this already is that container, or when it is down in
    development, where the CLI container sees the same files. In production
    with it down, nothing here is the app's: it says so and exits.
    """
    from splent_cli.services import web_container

    if web_container.is_product_container():
        return
    container = web_container.name(product, env)
    if web_container.running(container):
        # No --prod: the container runs as what it is, and the CLI of an
        # older image would not know the flag.
        argv = ["clear:uploads", *(["--yes"] if yes else [])]
        raise SystemExit(web_container.delegate(product, argv, container=container))

    if env == "prod":
        # product:clean --prod gets here after 'down -v', which deleted the
        # volume with everything in it.
        click.echo(
            click.style(
                f"{container} is not running, and its uploads are in a volume "
                "only it mounts. Nothing was deleted from here.",
                fg="yellow",
            )
        )
        raise SystemExit(0)
    deployed = web_container.name(product, "prod")
    if web_container.running(deployed):
        click.echo(
            click.style(
                f"These are the development uploads. {deployed} is running: "
                "'splent clear:uploads --prod' empties its own.",
                fg="yellow",
            )
        )


@click.command(
    "clear:uploads",
    short_help="Empty the product's protected uploads (PROTECTED_UPLOADS_DIR).",
)
@click.option("--dev", "env_dev", is_flag=True, help="Use development environment.")
@click.option("--prod", "env_prod", is_flag=True, help="Use production environment.")
@click.option("-y", "--yes", is_flag=True, help="Confirm without prompting.")
@context.requires_product
def clear_uploads(env_dev, env_prod, yes):
    """
    Delete every file in the directory where the product's app keeps the
    uploads it serves behind an access check: PROTECTED_UPLOADS_DIR, or the
    app's instance/protected_uploads when it is empty. The directory itself
    stays. Public files under static/ are not touched.

    When the product's web container is up, the command runs there, where
    the directory is mounted: <product>_web in development, and
    <product>_web_deploy with --prod or SPLENT_ENV=prod. In production
    nothing is deleted while that container is down, since its uploads are
    a volume only it mounts.
    """
    if env_dev and env_prod:
        click.echo(click.style("Cannot specify both --dev and --prod.", fg="red"))
        raise SystemExit(1)
    env = context.resolve_env(env_dev, env_prod)
    _run_where_the_uploads_are(context.active_app() or "", env, yes)

    try:
        uploads_dir = resolve_uploads_dir()
    except UploadsDirError as e:
        click.echo(click.style(f"Cannot clear the uploads directory. {e}", fg="red"))
        raise SystemExit(1)

    if not yes:
        click.confirm(
            f"Delete every file in {uploads_dir}? What the features stored "
            "there, and the app serves from it, cannot be recovered.",
            abort=True,
        )

    if clear_product_uploads():
        raise SystemExit(1)
