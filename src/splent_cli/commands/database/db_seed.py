import inspect
import importlib
import os
import click

from splent_cli.utils.decorators import requires_db
from splent_cli.services import context
from splent_cli.utils.feature_utils import (
    get_features_from_pyproject,
    normalize_namespace,
)
from splent_framework.seeders.BaseSeeder import BaseSeeder, SeederError
from splent_framework.managers.feature_order import FeatureLoadOrderResolver
from splent_framework.utils.pyproject_reader import PyprojectReader


def _resolve_feature_order(features_raw: list[str]) -> list[str]:
    """Return features in topological order using the product's UVL constraints.

    Falls back to the declared order in pyproject.toml if no UVL is available.
    """
    splent_app = os.getenv("SPLENT_APP", "")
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

    return FeatureLoadOrderResolver().resolve(features_raw, uvl_path)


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


def _product_seeders(specific_module=None):
    """Seeders shipped by the PRODUCT package itself (src/<product>/seeders.py).

    Features seed the content every product of the line shares; anything a
    single product decides for itself (its about page, its own copy) belongs
    to the product. A product seeder class may declare

        replaces = ("splent_io.splent_feature_about",)

    and the seeders of those feature modules are then skipped entirely, so
    a product can take over a feature's content without forking the feature.
    """
    product = os.getenv("SPLENT_APP", "")
    if not product:
        return []
    if specific_module and not product.endswith(specific_module):
        return []
    try:
        return _collect_seeders(f"{product}.seeders")
    except ModuleNotFoundError:
        return []
    except Exception as e:
        click.echo(
            click.style(f"❌ Error loading product seeders: {e}", fg="red"),
            err=True,
        )
        return []


def get_installed_seeders(specific_module=None):
    features_raw = get_features_from_pyproject()
    if not features_raw:
        click.echo(click.style("⚠️  No features found in pyproject.toml", fg="yellow"))
        return []

    ordered = _resolve_feature_order(features_raw)

    product_seeders = _product_seeders(specific_module)
    replaced = tuple(
        prefix
        for seeder in product_seeders
        for prefix in getattr(seeder, "replaces", ())
    )

    seeders = []
    for feature in ordered:
        # Handle "splent-io/splent_feature_auth@v1.0.0" → org_safe.base_name.seeders
        base_name = feature.split("@")[0]
        if "/" in base_name:
            org_raw, base_name = base_name.split("/", 1)
            org_safe = normalize_namespace(org_raw)
        else:
            org_safe = "splent_io"
        module_name = f"{org_safe}.{base_name}.seeders"

        if specific_module and not base_name.endswith(specific_module):
            continue
        if replaced and module_name.startswith(replaced):
            click.echo(
                click.style(
                    f"  ↷ {base_name}: seeder replaced by the product",
                    fg="bright_black",
                )
            )
            continue

        try:
            seeders.extend(_collect_seeders(module_name))
        except ModuleNotFoundError:
            # feature simply has no seeders.py
            continue
        except Exception as e:
            click.echo(
                click.style(
                    f"❌ Error loading seeders from {module_name}: {e}", fg="red"
                ),
                err=True,
            )

    # Feature order is already topological; the product seeds last, once the
    # shared content it builds on is in place.
    return seeders + product_seeders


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

    seeders = get_installed_seeders(specific_module=module)
    if not seeders:
        click.echo(click.style("⚠️  No seeders found.", fg="yellow"))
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

    if success:
        click.echo(click.style("✅ Database successfully populated.", fg="green"))


cli_command = db_seed
