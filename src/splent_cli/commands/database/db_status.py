import os

import click
from flask import current_app

from splent_cli.commands.database.db_upgrade import (
    PYPROJECT_ERRORS,
    _REVISION_RE,
    down_revisions,
    pyproject_error,
)
from splent_cli.utils.decorators import requires_db
from splent_cli.services import context
from splent_framework.managers.migration_manager import MigrationManager
from splent_framework.utils.path_utils import PathUtils
from splent_cli.utils.instances import in_each_instance
from splent_cli.utils.refs import unpinned


def _get_filesystem_heads(mdir: str) -> list[str]:
    """Walk the migration chain on disk and return its heads, sorted.

    The headers are read with the same patterns db:upgrade uses, typed
    ("revision: str = ...") and merge ("down_revision = ('a', 'b')") forms
    included. A feature normally has one head; two are returned in a fixed
    order instead of the order the directory happens to list them.
    """
    versions_dir = os.path.join(mdir, "versions")
    if not os.path.isdir(versions_dir):
        return []

    # Parse all migration files: revision + the revisions it follows
    revisions: dict[str, list[str]] = {}
    for f in os.listdir(versions_dir):
        if not f.endswith(".py"):
            continue
        path = os.path.join(versions_dir, f)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                content = fh.read()
        except (OSError, UnicodeDecodeError):
            continue
        rev_m = _REVISION_RE.search(content)
        if rev_m:
            revisions[rev_m.group(1)] = down_revisions(content)

    # Head = revision that is not a down_revision of any other
    all_down = {d for downs in revisions.values() for d in downs}
    return sorted(r for r in revisions if r not in all_down)


def _get_filesystem_head(mdir: str) -> str | None:
    """The head revision on disk (the first in sorted order if there are two)."""
    heads = _get_filesystem_heads(mdir)
    return heads[0] if heads else None


@requires_db
@click.command(
    "db:status",
    short_help="Show migration status for all features.",
)
@click.option(
    "--check",
    is_flag=True,
    help="Exit 1 when a feature's schema is not at the head of its migrations "
    "(pending, not applied, or applied from scripts that are gone).",
)
@context.requires_product
def db_status(check):
    """Show migration status: DB revision vs filesystem head for each feature.

    \b
    --check is for a start that must not serve on a schema older than its
    code: the product's entrypoint runs it with SPLENT_MIGRATE_ON_START=check,
    when a deploy agent migrates in a step of its own. An orphan (a feature
    no longer declared) does not count.
    """
    app = current_app

    click.echo(click.style("\n📊 Migration Status\n", fg="cyan", bold=True))

    try:
        rows = MigrationManager.get_all_status(app)
    except Exception as e:
        click.echo(click.style(f"❌ Could not read splent_migrations: {e}", fg="red"))
        raise SystemExit(1)

    # Get all feature migration dirs for filesystem cross-check
    try:
        dirs = MigrationManager.get_all_feature_migration_dirs()
    except PYPROJECT_ERRORS as e:
        raise pyproject_error(PathUtils.get_app_base_dir(), e)

    # Declared feature names (from pyproject.toml) — used to detect orphans
    declared_features = set(dirs.keys())
    try:
        from splent_framework.utils.pyproject_reader import PyprojectReader

        product_dir = os.path.join(str(context.workspace()), context.require_app())
        reader = PyprojectReader.for_product(product_dir)
        env = os.getenv("SPLENT_ENV")
        for entry in reader.features_for_env(env):
            name = unpinned(entry)
            if "/" in name:
                name = name.split("/")[-1]
            declared_features.add(name)
    except Exception:
        pass

    # Merge: features from DB + features from filesystem
    all_features = set(feat for feat, _ in rows) | set(dirs.keys())

    if not all_features:
        click.echo(click.style("  (no features tracked yet)", fg="yellow"))
        return

    db_revisions = {feat: rev for feat, rev in rows}

    col_feat = max(len(f) for f in all_features)
    col_feat = max(col_feat, len("Feature"))
    col_rev = 14

    click.echo(
        f"  {'Feature':<{col_feat}}  {'Applied':<{col_rev}}  {'Latest':<{col_rev}}  Status"
    )
    click.echo(f"  {'-' * col_feat}  {'-' * col_rev}  {'-' * col_rev}  {'-' * 12}")

    issues = 0
    orphans = []
    for feat in sorted(all_features):
        db_rev = db_revisions.get(feat)
        mdir = dirs.get(feat)
        fs_heads = _get_filesystem_heads(mdir) if mdir else []
        # With two heads the database may sit on either of them.
        fs_head = db_rev if db_rev in fs_heads else (fs_heads[0] if fs_heads else None)

        # Cut to the column, not to 12: a hex revision is 12 characters but a
        # named one is not, and "auth0002_role" showed as "auth0002_rol".
        db_display = db_rev[:col_rev] if db_rev else "-"
        fs_display = fs_head[:col_rev] if fs_head else "-"

        if db_rev and fs_head and db_rev == fs_head:
            status = click.style("✔ synced", fg="green")
        elif db_rev and fs_head and db_rev != fs_head:
            status = click.style("⚠ pending", fg="yellow")
            issues += 1
        elif db_rev and not fs_head and feat not in declared_features:
            # Feature has a DB entry but is no longer declared — orphan
            status = click.style("⚠ orphan", fg="red")
            orphans.append(feat)
        elif db_rev and not fs_head:
            status = click.style("⚠ no files", fg="yellow")
            issues += 1
        elif not db_rev and fs_head:
            status = click.style("⚠ not applied", fg="yellow")
            issues += 1
        else:
            status = click.style("none", fg="bright_black")

        click.echo(
            f"  {feat:<{col_feat}}  {db_display:<{col_rev}}  {fs_display:<{col_rev}}  {status}"
        )

    click.echo()
    if issues:
        click.secho(
            f"  {issues} feature(s) out of sync. Run 'splent db:upgrade' to apply pending migrations.",
            fg="red" if check else "yellow",
        )
        click.echo()
    if orphans:
        click.secho(
            f"  {len(orphans)} orphan(s) in DB no longer declared: {', '.join(orphans)}",
            fg="red",
        )
        click.secho(
            "  Their tables are still there. To drop them, add the feature back and "
            "run 'splent db:rollback <feature> --to-base'. Without adding it back, "
            "db:rollback only forgets the entry.",
            fg="red",
        )
        click.echo()
    if check and issues:
        raise SystemExit(1)
    if check:
        in_each_instance(app, "db:status", "--check")


cli_command = db_status
