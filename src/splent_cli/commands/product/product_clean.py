import os
import click
from splent_cli.services import compose, context
from splent_cli.utils.feature_utils import read_features_from_data
from splent_cli.utils.proc import run, require_docker
from splent_cli.utils import project_toml


def _docker_down(name: str, base_path: str, env: str, product_path: str | None = None):
    """Stop one stack and delete its volumes.

    ``product_path`` marks the stack as a feature's: it is then named after the
    product that owns it, so wiping this product's data never wipes the volumes
    of a sibling product running the same feature version.
    """
    compose_file = compose.resolve_file(base_path, env)
    if compose_file is None:
        return True
    if product_path is not None:
        product = os.path.basename(product_path)
        project_name = compose.feature_project_name(name, product, env)
        base_cmd = compose.feature_compose_cmd(
            project_name, compose_file, product_path, env
        )
    else:
        project_name = compose.project_name(name, env)
        base_cmd = ["docker", "compose", "-p", project_name, "-f", compose_file]
    # Destructive: 'down -v' removes all volumes/data. Do not silence stderr;
    # surface failures instead of always reporting success.
    result = run(
        base_cmd + ["down", "-v"],
        check=False,
    )
    if result.returncode != 0:
        click.secho(
            f"  ⚠️  {name}: 'docker compose down -v' failed "
            f"(exit {result.returncode}), see the output above.",
            fg="yellow",
        )
        return False
    click.echo(f"  🛑  {name} stopped and volumes removed.")
    return True


@click.command(
    "product:clean",
    short_help="DESTRUCTIVE: stop containers, wipe volumes and the DB, clear files.",
)
@click.option("--dev", "env_dev", is_flag=True, help="Use development environment.")
@click.option("--prod", "env_prod", is_flag=True, help="Use production environment.")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def product_clean(env_dev, env_prod, yes):
    """
    Nuclear reset of the active product's environment:

    \b
    1. Docker Compose down --volumes (product + all features), which also
       deletes the database volume
    2. Empty the protected uploads (clear:uploads)
    3. Clear application log

    Use when you want a completely clean slate.
    """
    if env_dev and env_prod:
        click.secho("❌ Cannot specify both --dev and --prod.", fg="red")
        raise SystemExit(1)

    env = context.resolve_env(env_dev, env_prod)
    workspace = str(context.workspace())
    product = context.require_app()

    click.secho(f"\n⚠️  This will completely wipe {product} ({env}):", fg="yellow")
    click.echo(
        "  - Stop all Docker containers and DELETE ALL VOLUMES/DATA, "
        "the database included (irreversible)"
    )
    click.echo("  - Empty the protected uploads and the application log")
    click.echo()

    if not yes and not click.confirm("Continue?"):
        click.echo("❎ Cancelled.")
        raise SystemExit(0)

    product_path = os.path.join(workspace, product)

    # ── 1. Docker down --volumes ─────────────────────────────────────
    click.secho("\n🐳 Stopping containers and removing volumes...", fg="cyan")

    require_docker()

    pyproject_path = os.path.join(product_path, "pyproject.toml")
    features = []
    if os.path.exists(pyproject_path):
        with open(pyproject_path, "rb") as f:
            data = project_toml.load(f)
        features = read_features_from_data(data, env)

    ok = _docker_down(product, product_path, env)
    for feat in features:
        clean = compose.normalize_feature_ref(feat)
        feat_docker = compose.feature_docker_dir(workspace, clean)
        ok &= _docker_down(
            clean, os.path.dirname(feat_docker), env, product_path=product_path
        )

    # 'down -v' already deleted the database volume, so there is no database
    # left to reset: the next start creates it and applies the migrations.

    # The subcommands act on the environment chosen here, not on whatever
    # SPLENT_ENV the calling shell happens to export.
    sub_env = {**os.environ, "SPLENT_ENV": env}

    # ── 2. Clear uploads ─────────────────────────────────────────────
    click.secho("\n🗂️  Clearing uploads...", fg="cyan")
    # Confirmed above, together with the rest.
    result = run(["splent", "clear:uploads", "--yes"], check=False, env=sub_env)
    if result.returncode == 0:
        click.secho("  ✔ Uploads cleared.", fg="green")
    else:
        ok = False
        click.secho(
            "  ⚠️  clear:uploads exited with errors, uploads may not be cleared.",
            fg="yellow",
        )

    # ── 3. Clear log ─────────────────────────────────────────────────
    click.secho("\n📋 Clearing application log...", fg="cyan")
    result = run(["splent", "clear:log"], check=False, env=sub_env)
    if result.returncode == 0:
        click.secho("  ✔ Log cleared.", fg="green")
    else:
        ok = False
        click.secho(
            "  ⚠️  clear:log exited with errors, the log may not be cleared.",
            fg="yellow",
        )

    click.echo()
    if not ok:
        click.secho(
            f"  {product} ({env}) was not fully cleaned; see the warnings above.",
            fg="red",
        )
        raise SystemExit(1)

    if env == "dev":
        restart_hint = "Run 'splent product:derive --dev' to start fresh."
    else:
        restart_hint = (
            f"Run 'splent product:up --{env}' and then "
            f"'splent product:run --{env}' to start fresh."
        )
    click.secho(f"✅ {product} ({env}) fully cleaned. {restart_hint}", fg="green")


cli_command = product_clean
