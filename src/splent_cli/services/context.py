import functools
import os
from pathlib import Path

import click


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
    product = os.getenv("SPLENT_APP")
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


def active_app() -> str | None:
    """Return SPLENT_APP or None if not set (no error)."""
    return os.getenv("SPLENT_APP") or None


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


# What 04_handle_migrations sets on the one db:seed the start of a product
# runs: the database was empty when db:upgrade looked, under its lock, and the
# operator set RUN_DB_SEED=true for the deployment.
SEEDING_FRESH_DB = "SPLENT_SEEDING_FRESH_DB"


def _start_seeding_a_fresh_database(command: str) -> bool:
    """Whether this is the start of the product's image seeding the database
    it has just found empty, the one write production allows."""
    return (
        command == "db:seed"
        and os.getenv("SPLENT_CONTAINER") == "product"
        and os.getenv(SEEDING_FRESH_DB) == "1"
    )


def refuses_production(fn):
    """Decorator: refuse to run against the production deployment.

    For commands that rewrite or invent data (db:reset, db:seed,
    db:rollback). While production is deployed the CLI builds the
    production app and reaches the production database, which is right for
    feature commands such as ``splent feature:auth create-user`` and wrong
    for these.

    The production container refuses them too. A ``docker exec`` into it
    has its SPLENT_CONTAINER=product, which used to let every one of them
    through, db:reset included. Only its start may seed, and only the
    database it has just found empty (SPLENT_SEEDING_FRESH_DB=1, which
    04_handle_migrations sets when RUN_DB_SEED=true).
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        ctx = click.get_current_context()
        in_production = normalize_env(os.getenv("SPLENT_ENV")) == "prod"
        if in_production and not _start_seeding_a_fresh_database(ctx.command.name):
            name = ctx.info_name
            app = os.getenv("SPLENT_APP") or "the product"
            click.secho(
                f"  {name} refuses to run against production: {app} is "
                "deployed, and this would change its database.",
                fg="red",
            )
            if os.getenv("SPLENT_CONTAINER") == "product":
                click.secho(
                    "  This is the production container. Its start seeds a "
                    "database it has just found empty when RUN_DB_SEED=true;\n"
                    "  a scripts/04_handle_migrations.sh from an older CLI does "
                    f"not set {SEEDING_FRESH_DB}=1 for it: run\n"
                    "  splent product:sync-template and rebuild the image.",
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
        app = active_app()
        if app:
            click.secho(
                f"  A product is currently selected: {app}\n"
                f"  Run: splent product:deselect",
                fg="red",
            )
            raise SystemExit(1)
        return fn(*args, **kwargs)

    return wrapper
