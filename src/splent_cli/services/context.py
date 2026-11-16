import functools
import os
from pathlib import Path

import click
from dotenv import dotenv_values


def workspace_in_reach() -> Path | None:
    """The SPLENT workspace root (WORKING_DIR env var), or None when it does
    not exist, without a word: for code that does less without a workspace
    instead of failing, such as the contract scan."""
    path = Path(os.getenv("WORKING_DIR", "/workspace"))
    return path if path.exists() else None


def workspace() -> Path:
    """Return the SPLENT workspace root (WORKING_DIR env var)."""
    path = workspace_in_reach()
    if path is None:
        path = Path(os.getenv("WORKING_DIR", "/workspace"))
        click.secho(
            f"❌ Workspace not found: {path}\n"
            f"   Set WORKING_DIR to the correct path"
            f" or run: source .env",
            fg="red",
        )
        raise SystemExit(1)
    return path


def require_app() -> str:
    """Return SPLENT_APP or exit with an error message.

    SPLENT_APP names a folder of the workspace. A path ('..', 'a/b', an
    absolute one) is refused, because every command, the destructive ones
    included, joins it to the workspace. Only paths are refused, not every
    name product:create would reject, so a product with an older name still
    works.
    """
    product = active_app()
    if not product:
        click.secho("❌ SPLENT_APP not set.", fg="red")
        raise SystemExit(1)
    if (
        "/" in product
        or "\\" in product
        or product in (".", "..")
        or os.path.isabs(product)
    ):
        click.secho(
            f"  SPLENT_APP is a path, not a product name: {product!r}.\n"
            "  Run: splent product:select <name>",
            fg="red",
        )
        raise SystemExit(1)
    return product


def active_app(workspace_path: str | os.PathLike | None = None) -> str | None:
    """The active product, or None in detached mode (no error).

    One rule decides it, for every command:

    1. The command's own option, where it has one (product:test --product,
       product:release --product), which the command puts in the
       environment for what it runs (:func:`use_app`).
    2. SPLENT_APP in the process environment, an override for one command
       that leaves the workspace's selection alone::

           SPLENT_APP=other_product splent product:validate

       Set but empty, it means no product, for that command alone.
    3. The workspace-wide selection, SPLENT_APP in the workspace .env
       (:func:`selected_app`), which product:select writes and every other
       command, agent and release gate reads.

    The environment carries the first two because the framework and every
    subprocess read the product there too. cli.py loads the workspace .env
    into it before any command runs, never over a variable the process
    already has, so the third is usually there as well; it is read from the
    file here for code the CLI's entry point has not loaded it for.
    ``workspace_path`` is the workspace whose .env that is, WORKING_DIR's by
    default.

    Read the product here, never with os.getenv("SPLENT_APP"), so the rule
    stays in one place.
    """
    if "SPLENT_APP" in os.environ:
        app = os.environ["SPLENT_APP"].strip() or None
        folder = os.environ.get("SPLENT_APP_DIR", "").strip() or None
        if app is None:
            return None
        return _folder_of(app, folder, workspace_path)
    return selected_app(workspace_path)


def _folder_of(
    app: str | None, folder: str | None, workspace_path: str | os.PathLike | None
) -> str | None:
    """The workspace folder of the product SPLENT_APP and SPLENT_APP_DIR name.

    SPLENT_APP is the product's name, SPLENT_APP_DIR the folder it is checked
    out in. The folder counts only when it holds that product, so an
    override of SPLENT_APP for one command is never sent to the folder the
    workspace selected for another product. A SPLENT_APP that is itself a
    folder is one, as every product created before SPLENT_APP_DIR existed.
    """
    from splent_cli.utils.workspace_entities import find_product, product_at

    root = Path(workspace_path) if workspace_path else workspace_in_reach()
    if root is None:
        return folder or app
    if folder and not _is_path(folder):
        held = product_at(root / folder)
        if held is not None and (app is None or app in (held.name, folder)):
            return folder
    if app is None:
        return folder
    if _is_path(app) or (root / app).is_dir():
        return app
    found = find_product(root, app)
    return found.folder if found else app


def _is_path(value: str) -> bool:
    return "/" in value or "\\" in value or value in (".", "..") or os.path.isabs(value)


def product_name(folder: str | None = None) -> str | None:
    """The name of the product checked out in *folder*: its [project].name.

    The active product's when *folder* is None. Falls back to the folder for
    a folder that holds no product, so callers can report it as missing.
    """
    from splent_cli.utils.workspace_entities import product_at

    folder = folder or active_app()
    if not folder:
        return None
    root = workspace_in_reach()
    product = product_at(root / folder) if root else None
    return product.name if product else folder


def docker_name(folder: str | None = None) -> str | None:
    """The active product's name as Docker takes it (lower case, no spaces)."""
    from splent_cli.utils.workspace_entities import docker_name as _docker

    name = product_name(folder)
    return _docker(name) if name else None


def export_app(folder: str | None) -> None:
    """Put the product in this process's environment the way everyone reads it.

    SPLENT_APP gets the name (the framework imports it, containers are named
    after it), SPLENT_APP_DIR the folder (every path is built from it).
    """
    if not folder:
        return
    os.environ["SPLENT_APP_DIR"] = folder
    os.environ["SPLENT_APP"] = product_name(folder) or folder


def selected_app(workspace_path: str | os.PathLike | None = None) -> str | None:
    """The product the workspace .env selects, or None.

    The selection product:select writes and product:deselect removes,
    parsed like every other .env reader (quotes, ``export`` and inline
    comments). Not the active product, which an override can change for one
    command (:func:`active_app`).
    """
    root = Path(workspace_path) if workspace_path else workspace_in_reach()
    env_file = root / ".env" if root else None
    if env_file is None or not env_file.is_file():
        return None
    values = dotenv_values(env_file)
    app = (values.get("SPLENT_APP") or "").strip() or None
    folder = (values.get("SPLENT_APP_DIR") or "").strip() or None
    if app is None and folder is None:
        return None
    return _folder_of(app, folder, root)


def is_override() -> bool:
    """Whether this command works on another product than the workspace's
    selection: an override, or a command's own option (:func:`active_app`).

    False in a detached workspace, where there is no selection to keep.
    """
    selected = selected_app()
    return selected is not None and active_app() != selected


def use_app(product: str) -> None:
    """Make PRODUCT the active product of this run: a command's own option.

    Only this process's environment changes, which is where the framework
    and every subprocess read the product. The workspace .env, the selection
    every other command sees, is left as it is.
    """
    os.environ.pop("SPLENT_APP_DIR", None)
    os.environ["SPLENT_APP"] = product
    export_app(active_app())


def is_detached() -> bool:
    """True when no product is selected (detached mode)."""
    return active_app() is None


# Long spellings of SPLENT_ENV the framework accepts, and the short form it
# loads features_<env> with. Kept in step with
# splent_framework.utils.pyproject_reader.normalize_splent_env, which is used
# instead whenever the installed framework provides it.
_ENV_ALIASES = {"development": "dev", "production": "prod", "testing": "test"}


def _normalize_env_fallback(value: str | None) -> str | None:
    if value is None:
        return None
    env = value.strip().lower()
    if not env:
        return None
    return _ENV_ALIASES.get(env, env)


def normalize_env(value: str | None) -> str | None:
    """Canonical SPLENT_ENV (``dev``, ``prod``, ``test``), as the framework reads it.

    Stripped and lowercased, with ``development``, ``production`` and
    ``testing`` mapped to the short form; an empty value is None. The CLI has
    to read the same ``features_<env>`` list the framework loads.
    """
    # Imported here, not at module level: importing the framework package
    # loads its app factory, which this module is too basic to pay for.
    try:
        from splent_framework.utils.pyproject_reader import normalize_splent_env
    except ImportError:  # an older framework without it
        return _normalize_env_fallback(value)
    return normalize_splent_env(value)


def resolve_env(env_dev: bool = False, env_prod: bool = False) -> str:
    """Resolve the target environment from CLI flags or SPLENT_ENV, defaulting to 'dev'.

    SPLENT_ENV is normalised like the framework does (see ``normalize_env``),
    so ``production`` is ``prod`` here too.
    """
    if env_prod:
        return "prod"
    if env_dev:
        return "dev"
    return normalize_env(os.getenv("SPLENT_ENV")) or "dev"


# ---------------------------------------------------------------------------
# Decorators for Click commands
# ---------------------------------------------------------------------------


def requires_product(fn):
    """Decorator: abort if no product is selected (SPLENT_APP not set).

    Use on commands that operate on the active product (derive, up, run, …).
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if is_detached():
            click.secho(
                "  No product selected. Run: splent product:select <name>",
                fg="red",
            )
            raise SystemExit(1)
        return fn(*args, **kwargs)

    return wrapper


def refuses_production(fn):
    """Decorator: refuse to run against the production deployment.

    For commands that rewrite or invent data (db:reset, db:seed,
    db:rollback). While production is deployed the CLI builds the
    production app and reaches the production database, which is right for
    feature commands such as ``splent feature:auth create-user`` and wrong
    for these.

    The production container refuses them too. A ``docker exec`` into it
    has its SPLENT_CONTAINER=product, which used to let every one of them
    through, db:reset included. Its start does not seed either: the seeders
    write demo data, which a production database never gets, and
    04_handle_migrations ignores RUN_DB_SEED=true there.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if normalize_env(os.getenv("SPLENT_ENV")) == "prod":
            name = click.get_current_context().info_name
            app = active_app() or "the product"
            click.secho(
                f"  {name} refuses to run against production: {app} is "
                "deployed, and this would change its database.",
                fg="red",
            )
            if os.getenv("SPLENT_CONTAINER") == "product":
                click.secho(
                    "  This is the production container, whose database is "
                    "never seeded or reset. A\n"
                    "  scripts/04_handle_migrations.sh from an older CLI seeds "
                    "on its start when\n"
                    "  RUN_DB_SEED=true: set it to false in deploy/.env, or run "
                    "splent product:sync-template\n"
                    "  and rebuild the image.",
                    fg="red",
                )
            else:
                click.secho(
                    "  Go back to development first: splent product:down "
                    "--prod, then splent product:up --dev.",
                    fg="red",
                )
            raise SystemExit(1)
        return fn(*args, **kwargs)

    return wrapper


def requires_detached(fn):
    """Decorator: abort if a product IS selected.

    Use on commands that must run in detached mode (create, list, select, …).
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        refuse_active_app()
        return fn(*args, **kwargs)

    return wrapper


def refuse_active_app(alternative: str | None = None) -> None:
    """Exit when a product is active: the check of :func:`requires_detached`,
    for a command with a flag that skips it (product:create --no-select).

    ``alternative`` is one more line on what to do instead of deselecting.
    """
    app = active_app()
    if app:
        click.secho(
            f"  A product is currently selected: {app}\n  Run: splent product:deselect",
            fg="red",
        )
        if alternative:
            click.secho(f"  {alternative}", fg="red")
        raise SystemExit(1)
