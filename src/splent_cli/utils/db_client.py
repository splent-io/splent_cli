"""Which MariaDB client binaries to run for db:dump, db:restore and db:console.

The database is MariaDB, and MariaDB names its tools ``mariadb`` and
``mariadb-dump``. The ``mysql`` and ``mysqldump`` names are compatibility
links that Debian ships today in ``mariadb-client`` and upstream has
deprecated, while a developer machine may only have a MySQL client that
answers to the old names. So the MariaDB name is used when it is on PATH and
the MySQL name otherwise. When neither is there, the MySQL name is returned,
and running it fails with the usual "not found" message and install hint.
"""

import shutil

DUMP_TOOLS = ("mariadb-dump", "mysqldump")
CLIENT_TOOLS = ("mariadb", "mysql")

INSTALL_HINT = (
    "Install the MariaDB client tools (the 'mariadb-client' package provides "
    "'mariadb' and 'mariadb-dump'; a MySQL client's 'mysql' and 'mysqldump' "
    "also work)."
)


def _first_on_path(names: tuple[str, ...]) -> str:
    for name in names:
        if shutil.which(name):
            return name
    return names[-1]


def dump_tool() -> str:
    """``mariadb-dump`` when available, else ``mysqldump``."""
    return _first_on_path(DUMP_TOOLS)


def client_tool() -> str:
    """``mariadb`` when available, else ``mysql``."""
    return _first_on_path(CLIENT_TOOLS)
