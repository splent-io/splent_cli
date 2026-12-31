import glob
import importlib
import os

import click
from flask import current_app
from flask_migrate import upgrade as alembic_upgrade
from sqlalchemy import text, MetaData

from splent_cli.utils.feature_package import import_namespace
from splent_cli.utils.decorators import requires_db
from splent_cli.utils.instances import is_front
from splent_cli.services import context
from splent_cli.utils.lifecycle import advance_state, resolve_feature_key_from_entry
from splent_framework.db import db
from splent_framework.managers.feature_loader import FeatureError
from splent_framework.managers.migration_manager import (
    MigrationManager,
    SPLENT_MIGRATIONS_TABLE,
    alembic_version_table,
    ensure_tracking_table,
)
from splent_framework.utils.feature_utils import get_features_from_pyproject
from splent_framework.utils.path_utils import PathUtils
from splent_cli.commands.clear.clear_uploads import clear_product_uploads
from splent_cli.commands.database.db_upgrade import _collect_alembic_errors
from splent_cli.utils import project_toml


# =====================================================================
# Helpers for the per-feature reset
# =====================================================================
def _normalize(feature_name: str, declared) -> str | None:
    """Return the declared package name FEATURE_NAME refers to, or None.

    Accepts the short name ('notes'), the package name
    ('splent_feature_notes'), and the pyproject forms with an org and a
    version ('splent-io/splent_feature_notes@v1.2.0'). Only an exact match
    against a declared feature counts, so 'edition' never stands for
    'splent_feature_editions'.
    """
    _, _, name, _ = resolve_feature_key_from_entry(feature_name)
    for candidate in (name, f"splent_feature_{name}"):
        if candidate in declared:
            return candidate
    return None


def _tables_owned_by(import_name: str) -> list[str]:
    """Tables whose model classes live in the given feature's package.

    *import_name* is the package path, e.g. 'splent_io.splent_feature_notes'.
    A class counts only when its module is that package or one of its
    submodules, never a sibling package that merely shares the prefix
    (splent_feature_edition vs splent_feature_editions).
    """
    try:
        importlib.import_module(f"{import_name}.models")
    except Exception:
        pass
    tables = []
    for mapper in db.Model.registry.mappers:
        cls = mapper.class_
        mod = getattr(cls, "__module__", "") or ""
        if mod == import_name or mod.startswith(import_name + "."):
            tables.append(cls.__table__.name)
    return sorted(set(tables))


def _refiners_of(feature_full: str, product_path: str) -> list[str]:
    """Installed features whose [tool.splent.refinement].refines == feature."""
    refiners = []
    pattern = os.path.join(product_path, "features", "*", "*", "pyproject.toml")
    for pp in glob.glob(pattern):
        try:
            with open(pp, "rb") as f:
                data = project_toml.load(f)
        except Exception:
            continue
        ref = data.get("tool", {}).get("splent", {}).get("refinement", {})
        if ref.get("refines") == feature_full:
            name = data.get("project", {}).get("name", "")
            if name:
                refiners.append(name)
    return refiners


def _all_refiners_of(feature_full: str, product_path: str, declared) -> list[str]:
    """Declared features that refine *feature_full*, directly or through
    another refiner, in discovery order."""
    found: list[str] = []
    pending = [feature_full]
    while pending:
        base = pending.pop(0)
        for ref in _refiners_of(base, product_path):
            if ref in declared and ref != feature_full and ref not in found:
                found.append(ref)
                pending.append(ref)
    return found


def _read_features(product_path: str) -> tuple[dict, dict]:
    """Return (entry_lookup, migration_dirs) for the active product.

    Both come from the product pyproject. A malformed one (invalid TOML, a
    feature list that is not a list, one package declared twice) stops the
    command with one line naming the file, before anything is dropped.
    """
    try:
        lookup = _entry_lookup()
        dirs = MigrationManager.get_all_feature_migration_dirs()
    except (FeatureError, RuntimeError, ValueError) as e:
        pyproject = os.path.join(product_path, "pyproject.toml")
        raise click.ClickException(f"Cannot read the features of {pyproject}: {e}")
    return lookup, dirs


def _reapply(
    app, feats: list[str], dirs: dict, entry_lookup: dict, product_path, product_name
) -> list[str]:
    """Upgrade each feature in *feats* to head; return the ones that failed.

    A failing feature is reported and the rest still run. flask_migrate turns
    alembic's CommandError into sys.exit(1), so SystemExit is caught too.
    """
    failed: list[str] = []
    for feat in feats:
        mdir = dirs.get(feat)
        if not mdir:
            continue
        try:
            with _collect_alembic_errors() as logged:
                try:
                    alembic_upgrade(directory=mdir)
                except SystemExit:
                    detail = "; ".join(logged) or "alembic upgrade failed"
                    click.echo(click.style(f"  ❌ {feat}: {detail}", fg="red"))
                    failed.append(feat)
                    continue
            revision = MigrationManager.get_current_feature_revision(feat, db.engine)
            MigrationManager.update_feature_status(app, feat, revision)
            click.echo(click.style(f"  ✅ {feat} → {revision or 'head'}", fg="green"))
            info = entry_lookup.get(feat)
            if info:
                key, ns, name, version = info
                advance_state(
                    product_path,
                    product_name,
                    key,
                    to="migrated",
                    namespace=ns,
                    name=name,
                    version=version,
                )
        except ImportError as e:
            if "models" in str(e):
                continue
            click.echo(click.style(f"  ❌ {feat}: {e}", fg="red"))
            failed.append(feat)
        except Exception as e:
            click.echo(click.style(f"  ❌ {feat}: {e}", fg="red"))
            failed.append(feat)
    return failed


def _fail_if_reapply_failed(failed: list[str]) -> None:
    if failed:
        raise click.ClickException(
            f"Migration re-apply failed for: {', '.join(failed)}"
        )


def _entry_lookup() -> dict:
    lookup = {}
    for entry in get_features_from_pyproject() or []:
        key, ns, name, version = resolve_feature_key_from_entry(entry)
        lookup[name] = (key, ns, name, version)
    return lookup


# =====================================================================
# Command
# =====================================================================
@requires_db
@click.command(
    "db:reset",
    short_help="Drop all tables (or just one feature's) and re-apply migrations.",
)
@click.argument("feature_name", required=False)
@click.option("-y", "--yes", is_flag=True, help="Confirm without prompting.")
@context.requires_product
@context.refuses_production
def db_reset(feature_name, yes):
    """Reset the database.

    With no argument: drops ALL tables and re-applies every feature migration.

    With FEATURE_NAME (e.g. ``db:reset projects``): drops only the tables that
    feature and the features refining it own, clears their migration tracking,
    and re-applies their migrations. Every other feature's data is left
    untouched. Useful after changing a model or a refinement.
    """
    app = current_app
    if is_front(app):
        # Its database has the list of the instances, and nothing else.
        raise click.ClickException(
            "This product has instances. Say which one with SPLENT_INSTANCE."
        )
    product_path = PathUtils.get_app_base_dir()
    product_name = context.active_app() or ""

    if feature_name:
        _reset_one_feature(app, feature_name, yes, product_path, product_name)
        return

    _reset_everything(app, yes, product_path, product_name)


def _reset_one_feature(app, feature_name, yes, product_path, product_name):
    lookup, dirs = _read_features(product_path)
    feature_full = _normalize(feature_name, lookup)
    if feature_full is None:
        declared = ", ".join(sorted(lookup)) or "none"
        raise click.ClickException(
            f"'{feature_name}' is not a feature of {product_name or 'the product'}. "
            f"Declared features: {declared}"
        )

    def _import_name(name):
        _, ns, _, version = lookup[name]
        return f"{import_namespace(product_path, ns, name, version)}.{name}"

    refiners = _all_refiners_of(feature_full, product_path, lookup)
    # Re-apply in the product's migration order (refiners after their base).
    order = list(dirs)
    refiners.sort(key=lambda r: order.index(r) if r in order else len(order))
    feats = [feature_full] + refiners

    tables = _tables_owned_by(_import_name(feature_full))
    # A refiner is replayed from its first migration, so the tables it creates
    # must go too, or its first create_table fails on the existing table.
    all_tables = list(tables)
    for ref in refiners:
        for t in _tables_owned_by(_import_name(ref)):
            if t not in all_tables:
                all_tables.append(t)

    if not tables:
        click.secho(
            f"⚠️  '{feature_full}' owns no tables (nothing to drop). "
            f"If it is a refinement, reset the base feature instead.",
            fg="yellow",
        )
        return

    click.echo()
    click.secho(f"Reset feature: {feature_full}", fg="cyan", bold=True)
    click.echo(f"  tables to drop : {', '.join(all_tables)}")
    if refiners:
        click.echo(f"  also re-applies: {', '.join(refiners)} (refiners)")
    if not yes and not click.confirm(
        "⚠️  This drops those tables and re-applies their migrations. Continue?",
        abort=True,
    ):
        return

    dropped: list[str] = []
    try:
        # Drop the feature's tables and its refiners'
        with db.engine.begin() as conn:
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
            for t in all_tables:
                conn.execute(text(f"DROP TABLE IF EXISTS `{t}`"))
                dropped.append(t)
                click.echo(click.style(f"   Dropped {t}", fg="bright_black"))
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))

        # Clear migration tracking for the feature and its refiners: both the
        # central splent_migrations row AND each feature's alembic version
        # table, so their migrations are re-applied from scratch onto the
        # fresh tables.
        with db.engine.begin() as conn:
            ensure_tracking_table(conn)
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
            for feat in feats:
                conn.execute(
                    text(f"DELETE FROM `{SPLENT_MIGRATIONS_TABLE}` WHERE feature = :f"),
                    {"f": feat},
                )
                conn.execute(
                    text(f"DROP TABLE IF EXISTS `{alembic_version_table(feat)}`")
                )
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
    except Exception as e:
        click.echo(click.style(f"❌ Error resetting '{feature_full}': {e}", fg="red"))
        click.echo(
            click.style(
                "⚠️  The database may now be in a PARTIAL state. "
                f"Dropped so far: {', '.join(dropped) or 'none'}. "
                "The migration tracking of "
                f"{', '.join(feats)} may still say they are applied.\n"
                f"   Re-run splent db:reset {feature_full} once the database is "
                "reachable (drops use DROP TABLE IF EXISTS, so it is safe to repeat).",
                fg="red",
            )
        )
        raise SystemExit(1)

    click.secho("⬆️  Re-applying migrations...", fg="cyan")
    _fail_if_reapply_failed(
        _reapply(app, feats, dirs, lookup, product_path, product_name)
    )
    click.secho(f"\n🎉 Feature '{feature_full}' reset complete.", fg="green")


def _reset_everything(app, yes, product_path, product_name):
    if not yes and not click.confirm(
        "⚠️  WARNING: This will DROP all tables and empty the protected uploads. Are you sure?",
        abort=True,
    ):
        return

    lookup, dirs = _read_features(product_path)

    click.echo(click.style("🗑️  Dropping all tables...", fg="yellow"))
    try:
        with db.engine.begin() as conn:
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
            meta = MetaData()
            meta.reflect(bind=db.engine)
            for table in meta.sorted_tables:
                conn.execute(text(f"DROP TABLE IF EXISTS `{table.name}`"))
                click.echo(click.style(f"   Dropped {table.name}", fg="bright_black"))
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
        click.echo(click.style("✅ All tables dropped.", fg="yellow"))
    except Exception as e:
        click.echo(click.style(f"❌ Error dropping tables: {e}", fg="red"))
        click.echo(
            click.style(
                "⚠️  The database may now be in a PARTIAL state: some tables "
                "may have been dropped while others remain.\n"
                "   To recover, re-run this command once the database is "
                "reachable again (it is safe to repeat, drops use "
                "DROP TABLE IF EXISTS), or manually drop the remaining "
                "tables / re-create the schema from migrations.",
                fg="red",
            )
        )
        raise SystemExit(1)

    click.echo(click.style("📋 Recreating splent_migrations table...", fg="cyan"))
    try:
        with db.engine.begin() as conn:
            ensure_tracking_table(conn)
    except Exception as exc:
        # The drop above succeeded, so the schema is empty but the migration
        # tracking table is gone: surface the partial state instead of a raw
        # traceback, and tell the operator how to converge.
        click.echo(
            click.style(
                f"Failed to recreate the migration tracking table `{SPLENT_MIGRATIONS_TABLE}`: {exc}\n"
                "The database is empty but untracked. Re-run 'splent db:reset' once the "
                "database connection is back.",
                fg="red",
            )
        )
        raise SystemExit(1)

    # The schema is already gone: a failure here must not stop the migrations.
    # The app says where its protected uploads are, the rows of which were
    # just dropped.
    if clear_product_uploads(app):
        click.echo(
            click.style(
                "⚠️  Uploads were not cleared. The reset continues.", fg="yellow"
            )
        )

    failed: list[str] = []
    if not dirs:
        click.echo(click.style("⚠️  No feature migrations found.", fg="yellow"))
    else:
        click.echo(
            click.style(
                f"⬆️  Applying migrations for {len(dirs)} features...", fg="cyan"
            )
        )
        failed = _reapply(
            app, list(dirs.keys()), dirs, lookup, product_path, product_name
        )

    _fail_if_reapply_failed(failed)
    click.echo(click.style("\n🎉 Database reset complete.", fg="green"))


cli_command = db_reset
