import os

import click
from flask import current_app
from flask_migrate import downgrade as alembic_downgrade

from splent_cli.commands.database.db_migrate import _is_pinned
from splent_cli.commands.database.db_upgrade import (
    PYPROJECT_ERRORS,
    _collect_alembic_errors,
    normalize_feature_arg,
    pyproject_error,
)
from splent_cli.utils.decorators import requires_db
from splent_cli.services import context
from splent_cli.utils.lifecycle import advance_state, resolve_feature_key_from_entry
from splent_cli.utils.refinement_facts import load_order_facts
from splent_framework.managers.migration_manager import MigrationManager
from splent_framework.managers.feature_order import FeatureLoadOrderResolver
from splent_framework.utils.feature_utils import get_features_from_pyproject
from splent_framework.utils.path_utils import PathUtils
from splent_framework.utils.pyproject_reader import PyprojectReader


def _find_dependents(feature: str, product_dir: str) -> list[str]:
    """Find the features that depend on `feature`, to roll back first.

    The UVL constraints name them (``A => feature``, in constraint order, the
    logic feature:order uses), and so does the refinement metadata the boot
    reads: a refiner's migrations change its base's tables, so it is rolled
    back before its base even when the UVL does not relate them. Returns
    package names, the UVL dependents first and then any other refiner.
    """
    dependents = _uvl_dependents(feature, product_dir)
    for other in _declared_dependents(feature, product_dir):
        if other not in dependents:
            dependents.append(other)
    return dependents


def _declared_dependents(feature: str, product_dir: str) -> list[str]:
    """The product's features that refine `feature`, or whose contract
    requires it."""
    try:
        entries = PyprojectReader.for_product(product_dir).features_for_env(
            os.getenv("SPLENT_ENV")
        )
        facts = load_order_facts(product_dir, entries)
    except Exception:
        return []
    found = [refiner for refiner, base in facts["refines"].items() if base == feature]
    return found + [
        package
        for package, needs in facts.get("requires", {}).items()
        if feature in needs and package not in found
    ]


def _uvl_dependents(feature: str, product_dir: str) -> list[str]:
    """Features whose UVL constraint says they require `feature`."""
    from splent_cli.services import spl_store

    try:
        reader = PyprojectReader.for_product(product_dir)
        workspace = PathUtils.get_working_dir()

        # Resolve the UVL from disk only: a rollback must not wait on UVLHub.
        uvl_path = spl_store.product_uvl(workspace, os.path.basename(product_dir))
        if not uvl_path:
            uvl_file = reader.uvl_config.get("file")
            if uvl_file:
                uvl_path = os.path.join(product_dir, "uvl", uvl_file)

        if not uvl_path or not os.path.isfile(uvl_path):
            return []

        with open(uvl_path) as f:
            uvl_text = f.read()

        # Use the framework's UVL parser (same as feature:order)
        package_map = FeatureLoadOrderResolver._parse_package_map(uvl_text)
        constraints = FeatureLoadOrderResolver._parse_constraints(uvl_text)
        pkg_to_short = {v: k for k, v in package_map.items()}

        target_short = pkg_to_short.get(feature)
        if not target_short:
            return []

        # A => target means A depends on target
        return [
            package_map[src]
            for src, dst in constraints
            if dst == target_short and src in package_map
        ]
    except Exception:
        return []


def _target_is_pinned(product_path: str, feature: str, declared) -> bool:
    """Whether the declared entry for *feature* is a pinned snapshot."""
    for entry in declared:
        key, _, name, version = resolve_feature_key_from_entry(entry)
        if name == feature:
            return _is_pinned(product_path, key, version)
    return False


class _DowngradeFailed(RuntimeError):
    """alembic stopped a downgrade; the message is what it logged."""


def _downgrade(directory: str, revision: str) -> None:
    """Run alembic's downgrade, turning flask_migrate's sys.exit into an error.

    flask_migrate logs alembic's CommandError and calls sys.exit(1), which an
    ``except Exception`` never sees. Raising instead lets the caller report
    the partial state of a cascade.
    """
    with _collect_alembic_errors() as logged:
        try:
            alembic_downgrade(directory=directory, revision=revision)
        except SystemExit:
            raise _DowngradeFailed(
                "; ".join(logged) or "alembic exited without reporting an error"
            ) from None


@requires_db
@click.command(
    "db:rollback",
    short_help="Roll back migrations for a feature.",
)
@click.argument("feature")
@click.option(
    "--steps", default=1, show_default=True, help="Number of migrations to roll back."
)
@click.option(
    "--to-base",
    is_flag=True,
    help="Roll back every migration of the feature (and of its dependents "
    "with --cascade). Use instead of --steps.",
)
@click.option("--cascade", is_flag=True, help="Also rollback dependent features.")
@context.requires_product
@context.refuses_production
def db_rollback(feature, steps, to_base, cascade):
    app = current_app
    product_path = PathUtils.get_app_base_dir()
    product_name = context.active_app() or ""

    if to_base:
        source = click.get_current_context().get_parameter_source("steps")
        if source == click.core.ParameterSource.COMMANDLINE:
            raise click.UsageError("Use either --steps or --to-base, not both.")
    revision_target = "base" if to_base else f"-{steps}"

    # Verify feature exists in the product, by exact package name.
    try:
        declared = list(get_features_from_pyproject() or [])
    except PYPROJECT_ERRORS as e:
        raise pyproject_error(product_path, e)
    feature = normalize_feature_arg(feature, declared)
    declared_names = {resolve_feature_key_from_entry(e)[2] for e in declared}
    feature_found = feature in declared_names

    mdir = MigrationManager.get_feature_migration_dir(feature)

    if not feature_found:
        # Check if it's an orphan (DB entry but not declared)
        try:
            all_status = MigrationManager.get_all_status(app)
            has_db_entry = any(f == feature for f, _ in all_status)
        except Exception:
            has_db_entry = False

        if has_db_entry:
            click.secho(
                f"  ⚠️  Feature '{feature}' is not declared but has a DB entry (orphan).",
                fg="yellow",
            )
            if not click.confirm(
                "  Remove the orphan entry from splent_migrations?", default=False
            ):
                click.echo("  ❎ Cancelled.")
                raise SystemExit(1)
            MigrationManager.delete_feature_status(app, feature)
            click.secho(f"  ✅ Removed '{feature}' from splent_migrations.", fg="green")
            return
        else:
            click.secho(
                f"❌ Feature '{feature}' is not declared in this product.", fg="red"
            )
            raise SystemExit(1)

    if not mdir or not os.path.isdir(mdir):
        click.secho(
            f"  ℹ️  Feature '{feature}' has no migrations, nothing to roll back.",
            fg="yellow",
        )
        return

    # Dependents already rolled back, for the partial-state report.
    rolled_back: list[str] = []

    # Check for dependent features
    dependents = _find_dependents(feature, product_path)
    # Filter to only those with applied migrations
    migrated_dependents = []
    for dep in dependents:
        dep_rev = MigrationManager.get_current_feature_revision(
            dep, app.extensions["migrate"].db.engine
        )
        if dep_rev is not None:
            migrated_dependents.append(dep)

    if migrated_dependents:
        click.secho(
            f"  ⚠️  These features depend on {feature} and have applied migrations:",
            fg="yellow",
        )
        for dep in migrated_dependents:
            click.echo(f"     • {dep}")
        click.echo()

        if not cascade:
            if not click.confirm(
                "  Roll back dependents first, then this feature?", default=False
            ):
                click.echo("  ❎ Cancelled.")
                raise SystemExit(1)

        # Rollback dependents first (reverse order).
        # NOTE: there is no cross-feature transaction — if a later dependent
        # fails, earlier ones have already been rolled back. Track progress so
        # the failure message can tell the user the partial state to recover.
        for dep in reversed(migrated_dependents):
            dep_mdir = MigrationManager.get_feature_migration_dir(dep)
            if dep_mdir:
                click.echo(
                    click.style(f"  ⬇️  Rolling back {dep} (dependent)...", fg="cyan")
                )
                try:
                    _downgrade(dep_mdir, revision_target)
                    dep_rev = MigrationManager.get_current_feature_revision(
                        dep, app.extensions["migrate"].db.engine
                    )
                    MigrationManager.update_feature_status(app, dep, dep_rev)
                    click.secho(f"  ✅ {dep} → {dep_rev or 'base'}", fg="green")
                    rolled_back.append(dep)

                    for entry in get_features_from_pyproject() or []:
                        key, ns, name, version = resolve_feature_key_from_entry(entry)
                        if name == dep:
                            target = "installed" if dep_rev is None else "migrated"
                            advance_state(
                                product_path,
                                product_name,
                                key,
                                to=target,
                                namespace=ns,
                                name=name,
                                version=version,
                            )
                            break
                except Exception as e:
                    click.secho(f"  ❌ {dep}: {e}", fg="red")
                    click.secho(
                        f"  ⚠️  Partial rollback: '{feature}' was NOT rolled back.",
                        fg="yellow",
                    )
                    if rolled_back:
                        click.secho(
                            "     Already rolled back (not restored): "
                            + ", ".join(rolled_back),
                            fg="yellow",
                        )
                        click.secho(
                            "     To recover, re-apply their migrations with "
                            + ", ".join(f"'splent db:upgrade {d}'" for d in rolled_back)
                            + ", or fix the error above and re-run db:rollback.",
                            fg="yellow",
                        )
                    raise SystemExit(1)

    # Rollback the target feature
    what = "to base" if to_base else f"{steps} step(s)"
    click.echo(click.style(f"  ⬇️  Rolling back {feature} {what}...", fg="cyan"))
    try:
        _downgrade(mdir, revision_target)
        revision = MigrationManager.get_current_feature_revision(
            feature, app.extensions["migrate"].db.engine
        )
        MigrationManager.update_feature_status(app, feature, revision)
        click.secho(f"  ✅ {feature} → {revision or 'base'}", fg="green")

        for entry in get_features_from_pyproject() or []:
            key, ns, name, version = resolve_feature_key_from_entry(entry)
            if name == feature:
                target = "installed" if revision is None else "migrated"
                advance_state(
                    product_path,
                    product_name,
                    key,
                    to=target,
                    namespace=ns,
                    name=name,
                    version=version,
                )
                break
    except Exception as e:
        click.secho(f"  ❌ {feature}: {e}", fg="red")
        if rolled_back:
            click.secho(
                "  ⚠️  Partial rollback: dependent feature(s) were already "
                "rolled back but '" + feature + "' failed.",
                fg="yellow",
            )
            click.secho(
                "     The product is in a mixed state. Fix the error above and "
                "re-run db:rollback, or restore the rolled-back dependents with "
                + ", ".join(f"'splent db:upgrade {d}'" for d in rolled_back)
                + ".",
                fg="yellow",
            )
        raise SystemExit(1)

    # Offer to delete migration files if fully rolled back to base. A pinned
    # feature's migrations live in the shared cache snapshot every product
    # pinning that version reads, so they are never offered for deletion.
    if revision is None and _target_is_pinned(product_path, feature, declared):
        click.secho(
            f"  {feature} is pinned (read-only), so its migration files stay. "
            f"Run 'splent feature:unlock {feature}' to edit them.",
            dim=True,
        )
    elif revision is None:
        versions_dir = os.path.join(mdir, "versions")
        if os.path.isdir(versions_dir):
            migration_files = [
                f
                for f in os.listdir(versions_dir)
                if f.endswith(".py") and not f.startswith("__")
            ]
            if migration_files:
                click.secho(
                    "  ⚠️  Deleting migration files is IRREVERSIBLE, the "
                    "files cannot be recovered and the feature will need new "
                    "migrations to be re-applied.",
                    fg="yellow",
                )
            if migration_files and click.confirm(
                f"  Permanently delete {len(migration_files)} migration "
                "file(s)? (irreversible)",
                default=False,
            ):
                for f in migration_files:
                    os.remove(os.path.join(versions_dir, f))
                click.echo(
                    click.style("  deleted: ", dim=True)
                    + f"{len(migration_files)} file(s)"
                )


cli_command = db_rollback
