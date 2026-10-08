import os
import shutil
import subprocess

import click
from flask_migrate import migrate as alembic_migrate
from flask_migrate import revision as alembic_revision

from splent_cli.commands.database.db_upgrade import (
    PYPROJECT_ERRORS,
    _collect_alembic_errors,
    normalize_feature_arg,
    pyproject_error,
)
from splent_cli.utils.decorators import requires_db
from splent_cli.services import context
from splent_cli.utils.lifecycle import resolve_feature_key_from_entry
from splent_cli.utils.manifest import read_manifest
from splent_framework.managers.migration_manager import MigrationManager
from splent_framework.utils.feature_utils import get_features_from_pyproject
from splent_framework.utils.path_utils import PathUtils


def _count_versions(mdir: str) -> int:
    """Count .py migration files in a versions/ directory."""
    versions_dir = os.path.join(mdir, "versions")
    if not os.path.isdir(versions_dir):
        return 0
    return len([f for f in os.listdir(versions_dir) if f.endswith(".py")])


def _is_empty_migration(path: str) -> bool:
    """Check if a migration file only contains pass in upgrade/downgrade."""
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    # Strip upgrade() and downgrade() bodies — if both are just pass, it's empty
    import re

    upgrades = re.findall(r"def upgrade\(\).*?(?=\ndef |\Z)", content, re.DOTALL)
    downgrades = re.findall(r"def downgrade\(\).*?(?=\ndef |\Z)", content, re.DOTALL)
    for body in upgrades + downgrades:
        # Remove comments, docstrings, and whitespace — if only 'pass' remains, it's empty
        lines = [
            line.strip()
            for line in body.splitlines()
            if line.strip()
            and not line.strip().startswith("#")
            and not line.strip().startswith("def ")
        ]
        if any(line != "pass" for line in lines):
            return False
    return True


def _format_migration(path: str) -> None:
    """Run ``ruff format`` on a freshly generated migration, if ruff exists.

    Alembic writes single quotes and one long create_table() call, which the
    release gate's ``ruff format --check`` then rejects: the first release of
    any feature with a model failed lint on a file nobody wrote by hand.
    """
    ruff = shutil.which("ruff")
    if not ruff:
        return
    subprocess.run([ruff, "format", "--quiet", path], check=False)


def _is_pinned(product_path: str, key: str, version: str | None) -> bool:
    """Whether a feature is a pinned (read-only) snapshot.

    The manifest is the authority, the same ``mode`` lifecycle.require_editable
    checks. A feature the manifest does not know yet is pinned when its
    pyproject entry carries a version, since that entry links to a cache
    snapshot no migration should be written into.
    """
    entry = read_manifest(product_path).get("features", {}).get(key, {})
    mode = entry.get("mode")
    if mode:
        return mode == "pinned"
    return version is not None


def _hand_to_directory_owner(path: str) -> None:
    """Give a generated migration the owner of the directory it lands in.

    The CLI runs as root inside its container, so Alembic wrote the file as
    root:root 0644. On the host that is a file the user cannot save, and a
    blank ``--empty`` migration exists precisely to be edited by hand.
    """
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return
    try:
        st = os.stat(os.path.dirname(path))
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


@requires_db
@click.command(
    "db:migrate",
    short_help="Generate a new migration from model changes (db:upgrade applies it).",
)
@click.argument("feature", required=False, default=None)
@click.option(
    "-m", "message", default=None, help="Migration message (defaults to feature name)."
)
@click.option(
    "--empty",
    is_flag=True,
    help=(
        "Generate a blank migration (no autogenerate) and keep it for manual "
        "editing. Required for refinement features that add columns to a base "
        "feature's table — Alembic cannot autodetect runtime-injected mixins."
    ),
)
@context.requires_product
def db_migrate(feature, message, empty):
    """
    Generate new migration files for features that have schema changes.
    Nothing is applied: run ``splent db:upgrade`` for that.

    Empty migrations (no schema changes detected) are automatically removed,
    unless ``--empty`` is passed, in which case a blank migration is created
    and kept so you can write ``upgrade()``/``downgrade()`` by hand.
    """
    if empty and not feature:
        click.echo(click.style("❌ --empty requires a FEATURE argument.", fg="red"))
        raise SystemExit(1)

    product_path = PathUtils.get_app_base_dir()
    try:
        declared = get_features_from_pyproject() or []
        if not feature:
            dirs = MigrationManager.get_all_feature_migration_dirs()
    except PYPROJECT_ERRORS as e:
        raise pyproject_error(product_path, e)

    if feature:
        feature = normalize_feature_arg(feature, declared)
        dirs = {}
        mdir = MigrationManager.get_feature_migration_dir(feature)
        if not mdir:
            click.echo(
                click.style(
                    f"❌ No migrations directory found for '{feature}'.", fg="red"
                )
            )
            raise SystemExit(1)
        dirs[feature] = mdir
    elif not dirs:
        click.echo(
            click.style("⚠️  No feature migrations directories found.", fg="yellow")
        )
        return

    # Build entry→key lookup for manifest updates
    entry_lookup = {}
    for entry in declared:
        key, ns, name, version = resolve_feature_key_from_entry(entry)
        entry_lookup[name] = (key, ns, name, version)

    failed: list[str] = []
    for feat, mdir in dirs.items():
        # A pinned (read-only) feature is skipped, not refused: generating
        # migrations for every feature at once must not stop on it.
        info = entry_lookup.get(feat)
        if info:
            key, _, _, version = info
            if _is_pinned(product_path, key, version):
                click.echo(
                    click.style(
                        f"  skipping {feat} (pinned, run feature:unlock to "
                        "generate migrations for it)",
                        fg="bright_black",
                    )
                )
                continue

        before = _count_versions(mdir)

        # Suppress Alembic's verbose output during generation
        import logging

        alembic_logger = logging.getLogger("alembic")
        prev_level = alembic_logger.level
        alembic_logger.setLevel(logging.WARNING)

        gen_error = None
        try:
            with _collect_alembic_errors() as logged:
                try:
                    if empty:
                        alembic_revision(directory=mdir, message=message or feat)
                    else:
                        alembic_migrate(directory=mdir, message=message or feat)
                except SystemExit:
                    # flask_migrate logs alembic's CommandError and calls
                    # sys.exit(1): keep the message and go on with the rest.
                    gen_error = (
                        "; ".join(logged) or "alembic exited without reporting an error"
                    )
        except Exception as e:
            gen_error = e
        finally:
            alembic_logger.setLevel(prev_level)

        # Always surface generation failures — never report "up to date" when the
        # migration actually failed to generate. Show a one-line error (full
        # detail only under SPLENT_DEBUG).
        if gen_error is not None:
            failed.append(feat)
            click.echo(
                click.style(
                    f"  ❌ {feat}: migration generation failed ({gen_error})",
                    fg="red",
                )
            )
            if os.getenv("SPLENT_DEBUG") and isinstance(gen_error, Exception):
                import traceback

                click.echo(
                    "".join(
                        traceback.format_exception(
                            type(gen_error), gen_error, gen_error.__traceback__
                        )
                    )
                )
            continue

        after = _count_versions(mdir)

        newest = None
        if after > before:
            versions_dir = os.path.join(mdir, "versions")
            newest = max(
                (
                    os.path.join(versions_dir, f)
                    for f in os.listdir(versions_dir)
                    if f.endswith(".py")
                ),
                key=os.path.getmtime,
            )

        # A blank migration requested with --empty is intentional: keep it so the
        # user can fill in upgrade()/downgrade() by hand (e.g. refinement columns).
        if empty:
            if newest:
                _format_migration(newest)
                _hand_to_directory_owner(newest)
                click.echo(
                    click.style(
                        f"  📝 {feat}: blank migration generated — "
                        f"edit upgrade()/downgrade() and run 'splent db:upgrade'",
                        fg="cyan",
                    )
                )
            else:
                click.echo(click.style(f"  ✔ {feat}: up to date", fg="green"))
            continue

        # If a new file was generated, check if it's empty (no real schema changes)
        if newest:
            if _is_empty_migration(newest):
                os.remove(newest)
                click.echo(click.style(f"  ✔ {feat}: up to date", fg="green"))
            else:
                _format_migration(newest)
                _hand_to_directory_owner(newest)
                click.echo(
                    click.style(f"  📝 {feat}: new migration generated", fg="cyan")
                )
        else:
            click.echo(click.style(f"  ✔ {feat}: up to date", fg="green"))

    if failed:
        raise click.ClickException(
            "Migration generation failed for: " + ", ".join(failed)
        )


cli_command = db_migrate
