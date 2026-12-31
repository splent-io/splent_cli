import click
from splent_framework.utils.workspace_env import load_workspace_env
import os

from splent_cli.services import context
from splent_cli.utils import db_client
from splent_cli.utils.decorators import reaches_product_services
from splent_cli.utils.instances import database_name
from splent_cli.utils.proc import run, require_tool


@reaches_product_services
@click.command(
    "db:console", short_help="Open a MariaDB console with credentials from .env."
)
@context.requires_product
def db_console():
    load_workspace_env()

    mariadb_hostname = os.getenv("MARIADB_HOSTNAME")
    mariadb_user = os.getenv("MARIADB_USER")
    mariadb_password = os.getenv("MARIADB_PASSWORD")
    mariadb_database = database_name()

    missing = [
        name
        for name, val in {
            "MARIADB_HOSTNAME": mariadb_hostname,
            "MARIADB_USER": mariadb_user,
            "MARIADB_PASSWORD": mariadb_password,
            "MARIADB_DATABASE": mariadb_database,
        }.items()
        if not val
    ]
    if missing:
        click.secho("❌ Missing required environment variables:", fg="red")
        for var in missing:
            click.secho(f"   - {var}", fg="red")
        click.secho(
            "\n   Make sure the product .env is loaded: splent product:env --merge --dev",
            fg="yellow",
        )
        raise SystemExit(1)

    tool = db_client.client_tool()
    require_tool(tool, db_client.INSTALL_HINT)

    # The password goes in MYSQL_PWD, as in db:dump and db:restore, so it
    # never shows up in the process list.
    result = run(
        [
            tool,
            f"-h{mariadb_hostname}",
            f"-u{mariadb_user}",
            mariadb_database,
        ],
        check=False,
        env={**os.environ, "MYSQL_PWD": mariadb_password},
    )
    if result.returncode != 0:
        click.secho(
            f"❌ Could not open the MariaDB console ({tool} exited {result.returncode}).",
            fg="red",
        )
        click.secho(
            "   Is the database container running and reachable?\n"
            f"   Tried to connect to host '{mariadb_hostname}' as user "
            f"'{mariadb_user}'.\n"
            "   Start it with: splent product:up   (or check 'docker ps').",
            fg="yellow",
        )
        raise SystemExit(1)


cli_command = db_console
