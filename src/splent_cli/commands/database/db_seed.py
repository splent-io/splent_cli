import inspect
import importlib
import os
import click

from splent_cli.utils.feature_package import import_namespace
from splent_cli.utils.decorators import requires_db
from splent_cli.services import context
from splent_cli.utils.lifecycle import resolve_feature_key_from_entry
from splent_cli.utils.refinement_facts import read_refines
from splent_cli.utils.feature_utils import (
    get_features_from_pyproject,
    parse_feature_entry,
)
from splent_framework.seeders.BaseSeeder import BaseSeeder, SeederError
from splent_framework.managers.feature_order import FeatureLoadOrderResolver
from splent_framework.utils.pyproject_reader import PyprojectReader
from splent_framework.utils.path_utils import PathUtils


def _resolve_feature_order(features_raw: list[str]) -> list[str]:
    """Return features in the order the product loads them.

    The UVL constraints order them, and every refiner comes after the
    feature it refines (the refinement metadata the boot reads), with or
    without a UVL. Features with neither keep their declared order.
    """
    splent_app = context.active_app() or ""
    working_dir = os.getenv("WORKING_DIR", "/workspace")
    product_dir = os.path.join(working_dir, splent_app) if splent_app else ""

    uvl_path = None
    if product_dir:
        from splent_cli.services import spl_store

        try:
            # Offline on purpose: seeding must not depend on UVLHub being up.
            uvl_path = spl_store.product_uvl(working_dir, splent_app)
            if not uvl_path:
                reader = PyprojectReader.for_product(product_dir)
                uvl_file = reader.uvl_config.get("file")
                if uvl_file:
                    uvl_path = os.path.join(product_dir, "uvl", uvl_file)
        except (OSError, KeyError, AttributeError):
            pass

    refines = read_refines(product_dir, features_raw) if product_dir else {}
    return FeatureLoadOrderResolver().resolve(features_raw, uvl_path, refines=refines)


def _collect_seeders(module_name):
    """Import a module and return instances of its BaseSeeder subclasses."""
    seeder_module = importlib.import_module(module_name)
    importlib.reload(seeder_module)

    found = []
    for attr in dir(seeder_module):
        obj = getattr(seeder_module, attr)
        if (
            inspect.isclass(obj)
            and issubclass(obj, BaseSeeder)
            and obj is not BaseSeeder
        ):
            found.append(obj())
    return found


def _seeders_module_missing(exc: ModuleNotFoundError, module_name: str) -> bool:
    """True when EXC says MODULE_NAME itself, or a package above it, is absent.

    That is the normal "this package ships no seeders.py" case. Any other
    missing module was imported *by* the seeders module (a renamed model, a
    dependency that is not installed) and is a real load error.
    """
    missing = getattr(exc, "name", None)
    if not missing:
        return False
    parts = module_name.split(".")
    return missing in {".".join(parts[:i]) for i in range(1, len(parts) + 1)}


def _load_seeders(module_name, errors, label=None):
    """Seeders of MODULE_NAME; a failure to import it is appended to ERRORS."""
    try:
        return _collect_seeders(module_name)
    except ModuleNotFoundError as e:
        if _seeders_module_missing(e, module_name):
            return []
        error = e
    except Exception as e:
        error = e
    errors.append((module_name, error))
    click.echo(
        click.style(
            f"❌ Error loading {label or 'seeders from ' + module_name}: {error}",
            fg="red",
        ),
        err=True,
    )
    return []


def _product_seeders(errors):
    """Seeders shipped by the PRODUCT package itself (src/<product>/seeders.py).

    Features seed the content every product of the line shares; anything a
    single product decides for itself (its about page, its own copy) belongs
    to the product. A product seeder class may declare

        replaces = ("splent_io.splent_feature_about",)

    and the seeders of those feature modules are then skipped entirely, so
    a product can take over a feature's content without forking the feature.
    They are always loaded, also when a single module is seeded, because
    their ``replaces`` decide which feature seeders may run at all.
    """
    product = context.product_name()
    if not product:
        return []
    return _load_seeders(f"{product}.seeders", errors, label="product seeders")


def _module_names(specific_module):
    """Package names MODULE may stand for: the bare name and the prefixed one.

    Accepts 'auth', 'splent_feature_auth' and the pyproject forms with an org
    and a version ('splent-io/splent_feature_auth@v1.2.0'). Matching is exact,
    so 'projects' never also selects 'splent_feature_research_projects'.
    """
    _, _, name, _ = resolve_feature_key_from_entry(specific_module)
    return {name, f"splent_feature_{name}"}


def get_installed_seeders(specific_module=None):
    """Return ``(seeders, load_errors)`` for the whole product or one MODULE.

    MODULE selects one declared feature or the product itself. A feature
    that a product seeder ``replaces`` is skipped, and when that feature is
    the one selected, the product seeders that replace it run instead.
    ``load_errors`` lists ``(module_name, exception)`` for every seeders
    module that exists but could not be imported.
    """
    errors = []
    features_raw = get_features_from_pyproject()
    if not features_raw:
        click.echo(click.style("⚠️  No features found in pyproject.toml", fg="yellow"))
        return [], errors

    ordered = _resolve_feature_order(features_raw)

    product_seeders = _product_seeders(errors)
    replaced = tuple(
        prefix
        for seeder in product_seeders
        for prefix in getattr(seeder, "replaces", ())
    )

    targets = _module_names(specific_module) if specific_module else None
    if targets and targets & {context.active_app(), context.product_name()}:
        return product_seeders, errors

    product_dir = PathUtils.get_app_base_dir()
    seeders = []
    replacing = []
    for feature in ordered:
        # "splent-io/splent_feature_auth@v1.0.0" → splent_io.splent_feature_auth.seeders
        org_safe, base_name, version = parse_feature_entry(feature)
        namespace = import_namespace(product_dir, org_safe, base_name, version)
        module_name = f"{namespace}.{base_name}.seeders"

        if targets and base_name not in targets:
            continue
        if replaced and module_name.startswith(replaced):
            click.echo(
                click.style(
                    f"  ↷ {base_name}: seeder replaced by the product",
                    fg="bright_black",
                )
            )
            if targets:
                replacing.extend(
                    seeder
                    for seeder in product_seeders
                    if module_name.startswith(tuple(getattr(seeder, "replaces", ())))
                    and seeder not in replacing
                )
            continue

        seeders.extend(_load_seeders(module_name, errors))

    # Feature order is already topological; the product seeds last, once the
    # shared content it builds on is in place.
    return seeders + (replacing if targets else product_seeders), errors


def _caused_by_integrity_error(exc: BaseException) -> bool:
    """True when an IntegrityError sits anywhere in the exception chain.

    BaseSeeder.seed() wraps the IntegrityError it catches in a SeederError,
    so the duplicate-data hint has to look through ``__cause__`` and
    ``__context__`` instead of only at the exception that reached us.
    """
    from sqlalchemy.exc import IntegrityError

    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, IntegrityError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _report_duplicate_data(seeder) -> None:
    click.echo(
        click.style(
            f"❌ {seeder.__class__.__name__}: duplicate data detected.\n"
            f"   The database already contains seeded data.\n"
            f"   Run: splent db:seed --reset",
            fg="red",
        )
    )


def _truncate_data():
    """Delete all row data from feature tables, preserving schema and migrations."""
    from splent_framework.db import db
    from sqlalchemy import text, MetaData
    from splent_framework.managers.migration_manager import SPLENT_MIGRATIONS_TABLE

    skip_prefixes = ("alembic_",)
    skip_names = (SPLENT_MIGRATIONS_TABLE,)

    meta = MetaData()
    meta.reflect(bind=db.engine)

    with db.engine.connect() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
        for table in reversed(meta.sorted_tables):
            if table.name.startswith(skip_prefixes) or table.name in skip_names:
                continue
            conn.execute(table.delete())
            click.echo(click.style(f"  🗑️  Cleared {table.name}", fg="bright_black"))
        conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
        conn.commit()


@requires_db
@click.command(
    "db:seed", short_help="Populate the database using feature-level seeders."
)
@click.option(
    "--reset",
    is_flag=True,
    help="Clear all data before seeding (keeps schema and migrations).",
)
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation prompts.")
@click.argument("module", required=False)
@context.requires_product
@context.refuses_production
def db_seed(reset, yes, module):
    # Resolve the seeders first: a misspelled MODULE or a seeders module that
    # does not import must stop the command before --reset deletes anything.
    seeders, load_errors = get_installed_seeders(specific_module=module)
    if load_errors:
        click.secho(
            f"❌ {len(load_errors)} seeders module(s) could not be loaded. "
            "Nothing was cleared or seeded.",
            fg="red",
        )
        raise SystemExit(1)
    if not seeders:
        if module:
            click.secho(
                f"❌ No seeders found for '{module}'. Nothing was cleared or seeded.\n"
                "   MODULE must be a feature the product declares, with a "
                "seeders.py, or the product itself.",
                fg="red",
            )
            raise SystemExit(1)
        click.echo(click.style("⚠️  No seeders found.", fg="yellow"))
        return

    if reset:
        if yes or click.confirm(
            click.style(
                "⚠️  This will delete all data (tables and migrations are preserved). Continue?",
                fg="red",
            ),
            abort=True,
        ):
            click.echo(click.style("🔄 Clearing data...", fg="yellow"))
            _truncate_data()
            click.secho("✅ Data cleared.\n", fg="yellow")
        else:
            click.echo(click.style("❌ Cancelled.", fg="yellow"))
            return

    click.echo(
        click.style(
            f"🌱 Seeding {'feature ' + module if module else 'all features'}...",
            fg="green",
        )
    )

    from sqlalchemy.exc import IntegrityError

    success = True
    for seeder in seeders:
        try:
            seeder.run()
            click.echo(
                click.style(f"✔ {seeder.__class__.__name__} completed.", fg="blue")
            )
        except IntegrityError:
            _report_duplicate_data(seeder)
            success = False
            break
        except SeederError as e:
            # The recommended pattern (self.seed([...])) raises SeederError
            # with the IntegrityError as its cause.
            if _caused_by_integrity_error(e):
                _report_duplicate_data(seeder)
            else:
                click.echo(
                    click.style(
                        f"❌ Error in {seeder.__class__.__name__}: {e}", fg="red"
                    )
                )
            success = False
            break
        except Exception as e:
            click.echo(
                click.style(f"❌ Error in {seeder.__class__.__name__}: {e}", fg="red")
            )
            success = False
            break

    if not success:
        # Non-zero, like db:upgrade: the container entrypoint and CI must not
        # take a half-seeded database for a successful seed.
        raise SystemExit(1)
    click.echo(click.style("✅ Database successfully populated.", fg="green"))


cli_command = db_seed
