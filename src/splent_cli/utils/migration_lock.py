"""One migration of a database at a time.

Two replicas of a product start together, and each entrypoint runs
db:upgrade. Alembic has no lock of its own: both read the same revision,
both run the same scripts, and the second fails halfway on a table the
first has just created, which leaves that replica down and its feature's
alembic table behind. A named lock of the database server (MariaDB's
GET_LOCK) makes the second wait for the first, and then find nothing left
to apply.

The lock belongs to the connection that takes it, so it is held on a
connection of its own for as long as the migration runs, and the server
drops it if the process dies.
"""

import contextlib
import os

import click
from sqlalchemy import inspect, text

from splent_framework.managers.migration_manager import SPLENT_MIGRATIONS_TABLE

# How long a second db:upgrade waits for the first, in seconds. A start that
# applies every migration of a hub to an empty database takes well under
# a minute; ten leave room for a slow disk without hanging forever.
DEFAULT_TIMEOUT = 600

# The dialects whose server has named locks. SQLite, which some tests use,
# has one writer at a time anyway.
_LOCKING_DIALECTS = ("mysql", "mariadb")


def lock_name(engine) -> str:
    """The lock's name, one per database (MariaDB allows 64 characters)."""
    return f"splent_migrate:{engine.url.database or ''}"[:64]


@contextlib.contextmanager
def migration_lock(engine, timeout: int = DEFAULT_TIMEOUT):
    """Hold the database's migration lock while the block runs.

    Waits up to ``timeout`` seconds for a migration running elsewhere, saying
    so, and raises ClickException when it does not finish in that time. On a
    server without named locks the block simply runs.
    """
    if engine.dialect.name not in _LOCKING_DIALECTS:
        yield
        return

    name = lock_name(engine)
    with engine.connect() as conn:
        acquired = conn.execute(text("SELECT GET_LOCK(:name, 0)"), {"name": name})
        if acquired.scalar() != 1:
            click.echo(
                click.style(
                    "    another db:upgrade is migrating this database, "
                    f"waiting for it (lock {name})...",
                    dim=True,
                )
            )
            acquired = conn.execute(
                text("SELECT GET_LOCK(:name, :timeout)"),
                {"name": name, "timeout": timeout},
            )
            if acquired.scalar() != 1:
                raise click.ClickException(
                    f"Another db:upgrade held the migration lock {name} for "
                    f"more than {timeout}s. Nothing was migrated. If no other "
                    "replica or command is migrating, the lock belongs to a "
                    "connection that is still open: find it with "
                    f"SELECT IS_USED_LOCK('{name}') and SHOW PROCESSLIST."
                )
        try:
            yield
        finally:
            # Closing the connection releases it too; this only does it now.
            with contextlib.suppress(Exception):
                conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})


def record_fresh_database(engine, marker: str) -> bool:
    """Create ``marker`` when the database has no tables yet, remove it if not.

    Run under the migration lock and before anything is migrated, so of two
    replicas starting together only the one that migrates the empty database
    finds it empty, and only that one seeds it. The table SPLENT tracks the
    migrations in does not count: the entrypoint creates it first.
    """
    tables = set(inspect(engine).get_table_names()) - {SPLENT_MIGRATIONS_TABLE}
    fresh = not tables
    if fresh:
        with open(marker, "w", encoding="utf-8"):
            pass
    else:
        with contextlib.suppress(FileNotFoundError):
            os.remove(marker)
    return fresh
