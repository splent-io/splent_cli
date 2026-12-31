import contextlib
import logging
import os
import re

import click
from flask import current_app
from flask_migrate import upgrade as alembic_upgrade

from splent_cli.utils.decorators import requires_db
from splent_cli.services import context
from splent_cli.utils.feature_utils import get_normalize_feature_name_in_splent_format
from splent_cli.utils.instances import in_each_instance
from splent_cli.utils.lifecycle import (
    _ships_migrations,
    advance_state,
    resolve_feature_key_from_entry,
)
from splent_cli.utils.migration_lock import (
    DEFAULT_TIMEOUT,
    migration_lock,
    record_fresh_database,
)
from splent_framework.managers.feature_loader import FeatureError
from splent_framework.managers.migration_manager import MigrationManager
from splent_framework.utils.feature_utils import get_features_from_pyproject
from splent_framework.utils.path_utils import PathUtils


def pyproject_error(product_path: str, error: Exception) -> click.ClickException:
    """One clean line naming the product pyproject that could not be read."""
    pyproject = os.path.join(product_path, "pyproject.toml")
    return click.ClickException(f"Cannot read the features of {pyproject}: {error}")


def normalize_feature_arg(feature: str, declared) -> str:
    """Reduce a FEATURE argument to the package name it stands for.

    Accepts the pyproject forms ('splent-io/splent_feature_notes@v1.2.0',
    'splent_feature_notes@v1.2.0'), the package name and the short name
    ('notes'). A declared package matching exactly wins; otherwise the name
    gets the splent_feature_ prefix, so an undeclared feature (an orphan in
    the database) is still named the way splent_migrations names it.
    """
    _, _, name, _ = resolve_feature_key_from_entry(feature)
    declared_names = {resolve_feature_key_from_entry(e)[2] for e in declared or []}
    prefixed = get_normalize_feature_name_in_splent_format(name)
    for candidate in (name, prefixed):
        if candidate in declared_names:
            return candidate
    return prefixed


def _mark_without_migrations(
    names, entry_lookup: dict, product_path: str, product_name: str
) -> None:
    """Move declared features that ship no migrations to 'migrated'.

    There is nothing for them to apply, so once db:upgrade has run they are
    as migrated as the rest. Only a feature whose product link exists and has
    no migrations/ directory counts: one not linked yet is left alone.
    """
    for name in names:
        info = entry_lookup.get(name)
        if not info:
            continue
        key, ns, _, version = info
        if _ships_migrations(product_path, ns, name, version):
            continue
        advance_state(
            product_path,
            product_name,
            key,
            to="migrated",
            namespace=ns,
            name=name,
            version=version,
        )


def _resolve_product():
    """Return (product_path, product_name) from env."""
    product = context.active_app() or ""
    product_path = PathUtils.get_app_base_dir()
    return product_path, product


# Alembic revision ids as declared at the top of every migration script, with
# or without a type annotation ("revision = 'x'", "revision: str = 'x'").
# db:status reads the same headers through these.
_REVISION_RE = re.compile(r"^revision(?:\s*:[^=\n]*)?\s*=\s*['\"]([^'\"]+)['\"]", re.M)
# The right-hand side of down_revision: None, one id, or a tuple of ids (merge).
_DOWN_REVISION_RE = re.compile(r"^down_revision(?:\s*:[^=\n]*)?\s*=\s*(.*)$", re.M)
_QUOTED_ID_RE = re.compile(r"['\"]([^'\"]+)['\"]")

# What reading the product's feature list can raise: FeatureError from the
# framework, RuntimeError for invalid TOML, ValueError for a feature list that
# is not a list or one package declared with two versions.
PYPROJECT_ERRORS = (FeatureError, RuntimeError, ValueError)

# The error alembic raises when the database points at a script it cannot find.
_MISSING_REVISION_RE = re.compile(r"[Cc]an't locate revision identified by '([^']+)'")


class _ErrorCollector(logging.Handler):
    """Keep the ERROR records alembic and flask_migrate emit while upgrading."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@contextlib.contextmanager
def _collect_alembic_errors():
    """Yield a list that collects the errors logged during an upgrade.

    flask_migrate logs alembic's CommandError and then calls sys.exit, so the
    message only ever exists as a log record.  Collecting it is the only way to
    tell the user what alembic actually complained about.
    """
    collector = _ErrorCollector()
    loggers = [logging.getLogger("alembic"), logging.getLogger("flask_migrate")]
    for target in loggers:
        target.addHandler(collector)
    try:
        yield collector.messages
    finally:
        for target in loggers:
            target.removeHandler(collector)


def down_revisions(script: str) -> list[str]:
    """The revision ids a migration script's down_revision points at."""
    match = _DOWN_REVISION_RE.search(script)
    return _QUOTED_ID_RE.findall(match.group(1)) if match else []


def _script_revisions(migrations_dir: str) -> set[str]:
    """Return every revision id shipped under <migrations_dir>/versions."""
    versions_dir = os.path.join(migrations_dir, "versions")
    revisions: set[str] = set()
    if not os.path.isdir(versions_dir):
        return revisions
    for fname in sorted(os.listdir(versions_dir)):
        if not fname.endswith(".py"):
            continue
        try:
            with open(os.path.join(versions_dir, fname), encoding="utf-8") as f:
                revisions.update(_REVISION_RE.findall(f.read()))
        except OSError:
            continue
    return revisions


def _db_revision(app, feature: str) -> str | None:
    """Return the revision recorded in alembic_<feature>, or None if unreadable."""
    try:
        engine = app.extensions["migrate"].db.engine
        return MigrationManager.get_current_feature_revision(feature, engine)
    except Exception:
        # No app context, no DB, no migrate extension — diagnosis is best effort.
        return None


def _out_of_sync_message(feature: str, db_revision: str, known: set[str]) -> str:
    """Explain that the database is ahead of the pinned code, and how to get out."""
    shipped = ", ".join(sorted(known)) if known else "no revisions at all"
    return (
        f"  ❌ {feature} is out of sync with the database.\n"
        f"     The database is at revision '{db_revision}' and the installed code "
        f"does not contain the script that created it.\n"
        f"     The pinned version of {feature} ships {shipped}.\n"
        f"     Ways out\n"
        f"       - splent feature:unlock {feature}, to go back to the editable "
        f"version that produced that revision\n"
        f"       - splent db:rollback {feature} --to-base, to undo its "
        f"migrations while the code that created them is still installed\n"
        f"       - splent db:reset, to wipe the development database and migrate "
        f"again from scratch"
    )


def _diagnose_upgrade_failure(
    app, feature: str, migrations_dir: str, error=None
) -> str:
    """Turn a failed (or silently exited) alembic upgrade into a readable error.

    The common cause after pinning a feature is a database that is ahead of the
    code: alembic cannot find the revision the DB points at, flask_migrate logs
    the CommandError and calls sys.exit, and the user sees nothing at all.
    """
    detail = str(error) if error is not None else ""

    # Prefer the revision alembic itself complained about, fall back to the DB.
    match = _MISSING_REVISION_RE.search(detail)
    db_revision = match.group(1) if match else _db_revision(app, feature)
    known = _script_revisions(migrations_dir)

    if db_revision and db_revision not in known:
        return _out_of_sync_message(feature, db_revision, known)

    if not detail:
        detail = "alembic exited without reporting an error."
    return f"  ❌ {feature}: {detail}"


@requires_db
@click.command(
    "db:upgrade",
    short_help="Apply pending migrations (all features or a single one).",
)
@click.argument("feature", required=False, default=None)
@click.option(
    "--fresh-marker",
    type=click.Path(dir_okay=False),
    default=None,
    help="Create this file when the database had no tables before the "
    "upgrade, and remove it when it had. The start seeds on it, outside "
    "production.",
)
@click.option(
    "--lock-timeout",
    type=click.IntRange(min=0),
    default=DEFAULT_TIMEOUT,
    show_default=True,
    help="Seconds to wait for another db:upgrade migrating the same database.",
)
@context.requires_product
def db_upgrade(feature, fresh_marker, lock_timeout):
    """Apply the pending migrations of every feature, or of FEATURE.

    \b
    The whole upgrade holds a lock of the database server (GET_LOCK on
    MariaDB), so two replicas starting together never run the same
    migration at once: the second waits, then finds nothing to apply.
    --fresh-marker is decided under that lock, before anything is migrated,
    so only the replica that migrates an empty database finds it fresh.

    \b
    A product with instances has a database for each: they are all
    migrated, unless SPLENT_INSTANCE names one.
    """
    app = current_app
    plan = _plan(feature)
    if plan is not None or fresh_marker:
        engine = app.extensions["migrate"].db.engine
        with migration_lock(engine, lock_timeout):
            if fresh_marker:
                record_fresh_database(engine, fresh_marker)
            if plan is not None:
                _apply(app, *plan)
    in_each_instance(app, "db:upgrade", *([feature] if feature else []))


def _plan(feature):
    """What to apply: ``(dirs, entry_lookup, product_path, product_name)``,
    or None when there is nothing, having said why."""
    product_path, product_name = _resolve_product()
    try:
        declared = get_features_from_pyproject() or []
        if not feature:
            dirs = MigrationManager.get_all_feature_migration_dirs()
    except PYPROJECT_ERRORS as e:
        raise pyproject_error(product_path, e)

    # Build entry→key lookup for manifest updates
    entry_lookup = {}
    for entry in declared:
        key, ns, name, version = resolve_feature_key_from_entry(entry)
        entry_lookup[name] = (key, ns, name, version)

    if feature:
        feature = normalize_feature_arg(feature, declared)
        dirs = {}
        mdir = MigrationManager.get_feature_migration_dir(feature)
        if not mdir:
            info = entry_lookup.get(feature)
            if info and not _ships_migrations(product_path, info[1], feature, info[3]):
                click.echo(
                    click.style(
                        f"  {feature} has no migrations, nothing to apply.",
                        fg="yellow",
                    )
                )
                _mark_without_migrations(
                    [feature], entry_lookup, product_path, product_name
                )
                return None
            click.echo(
                click.style(
                    f"❌ No migrations directory found for '{feature}'.", fg="red"
                )
            )
            raise SystemExit(1)
        dirs[feature] = mdir
    else:
        # Declared features without migrations have nothing to apply.
        _mark_without_migrations(
            [name for name in entry_lookup if name not in dirs],
            entry_lookup,
            product_path,
            product_name,
        )
        if not dirs:
            click.echo(
                click.style("⚠️  No feature migrations directories found.", fg="yellow")
            )
            return None

    return dirs, entry_lookup, product_path, product_name


def _apply(app, dirs, entry_lookup, product_path, product_name):
    """Run each feature's upgrade, under the lock db_upgrade holds."""
    # Suppress Alembic's verbose INFO output
    logging.getLogger("alembic").setLevel(logging.WARNING)
    logging.getLogger("alembic.runtime.migration").setLevel(logging.WARNING)

    def _upgrade_one(feat: str, mdir: str) -> str | None:
        """Run one feature's upgrade. Returns None on success, else the
        message that explains the failure (printed only when final)."""
        try:
            logging.getLogger("alembic.runtime.migration").setLevel(logging.WARNING)
            with _collect_alembic_errors() as logged:
                try:
                    alembic_upgrade(directory=mdir)
                except SystemExit:
                    # flask_migrate swallows alembic's CommandError and calls
                    # sys.exit(1), so catching the exit is the only way to say
                    # anything at all instead of failing in silence.
                    return _diagnose_upgrade_failure(
                        app, feat, mdir, "; ".join(logged) or None
                    )
            revision = MigrationManager.get_current_feature_revision(
                feat, app.extensions["migrate"].db.engine
            )
            MigrationManager.update_feature_status(app, feat, revision)
            click.echo(click.style(f"    {feat} -> {revision or 'head'}", fg="green"))

            # Advance lifecycle state to "migrated"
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
            return None
        except ImportError as e:
            if "models" in str(e):
                # Feature has migrations/ dir but no models module — skip silently
                return None
            return f"  ❌ {feat}: {e}"
        except Exception as e:
            return _diagnose_upgrade_failure(app, feat, mdir, e)

    # Features migrate one Alembic branch each, and a branch may create a
    # foreign key onto a table another feature's branch creates (slider and
    # partners reference media_item). The declaration order in pyproject is
    # not a dependency order, so on a fresh database the first pass can fail
    # for the dependents and succeed for their dependencies. Whatever failed
    # is retried while a pass still makes progress; only what fails when
    # nothing else can move is reported.
    pending = dict(dirs)
    failures: dict[str, str] = {}
    while pending:
        failures = {}
        for feat, mdir in pending.items():
            message = _upgrade_one(feat, mdir)
            if message is not None:
                failures[feat] = message
        if not failures or len(failures) == len(pending):
            break
        click.echo(
            click.style(
                f"    retrying {', '.join(failures)} now that the rest has migrated",
                dim=True,
            )
        )
        pending = {feat: dirs[feat] for feat in failures}

    for message in failures.values():
        click.echo(click.style(message, fg="red"))

    if failures:
        raise click.ClickException(
            "Migration upgrade failed for: " + ", ".join(failures)
        )


cli_command = db_upgrade
