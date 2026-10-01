import os
import subprocess
import time

import click
from splent_cli.services import compose, context
from splent_cli.utils.proc import require_docker, run

# The dev entrypoint starts Flask in the background and returns at once, so
# without a wait product:derive announced the URL before anything listened on
# it and the first request was refused. The first start imports every feature,
# hence the generous limit.
DEV_SERVER_TIMEOUT = 120
DEV_SERVER_POLL = 1.0
DEV_SERVER_LOG = "/var/log/entrypoint.log"


def wait_for_dev_server(container_id, timeout=DEV_SERVER_TIMEOUT, poll=DEV_SERVER_POLL):
    """Wait until Flask answers HTTP on port 5000 inside the web container.

    Any HTTP status counts, a 500 included: the server is up and the error is
    the application's, which the browser will show. Returns True when ready.
    """
    deadline = time.monotonic() + timeout
    announced = False
    while True:
        probe = subprocess.run(
            [
                "docker",
                "exec",
                container_id,
                "curl",
                "-s",
                "-o",
                "/dev/null",
                "--max-time",
                "3",
                "http://localhost:5000/",
            ],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            return True
        if time.monotonic() >= deadline:
            return False
        if not announced:
            click.echo("  waiting for the web server to answer...")
            announced = True
        time.sleep(poll)


@click.command(
    "product:run", short_help="Run the product entrypoint inside its main container."
)
@click.option(
    "--dev", "env_dev", is_flag=True, help="Run using the development environment."
)
@click.option(
    "--prod", "env_prod", is_flag=True, help="Run using the production environment."
)
def product_runc(env_dev, env_prod):
    """
    Execute the product entrypoint inside the main container.
    Only one of --dev or --prod is allowed.
    Default environment: dev
    """

    # -------------------------------------------------------------
    # 1. MUTUAL EXCLUSION CHECK
    # -------------------------------------------------------------
    if env_dev and env_prod:
        click.secho("  You cannot use --dev and --prod at the same time.", fg="red")
        raise SystemExit(1)

    # -------------------------------------------------------------
    # 2. DETERMINE ENVIRONMENT
    # -------------------------------------------------------------
    env = context.resolve_env(env_dev, env_prod)
    product = context.require_app()
    product_path = compose.product_path(product, str(context.workspace()))
    docker_dir = os.path.join(product_path, "docker")

    entrypoint = os.path.join(product_path, "entrypoints", f"entrypoint.{env}.sh")
    compose_file = os.path.join(docker_dir, f"docker-compose.{env}.yml")
    fallback_file = os.path.join(docker_dir, "docker-compose.yml")

    compose_used = compose_file if os.path.exists(compose_file) else fallback_file
    project_name = compose.project_name(product, env)

    # -------------------------------------------------------------
    # 3. VERIFY ENTRYPOINT EXISTS
    # -------------------------------------------------------------
    if not os.path.isfile(entrypoint):
        click.secho(f"  Entrypoint not found: {entrypoint}", fg="red")
        raise SystemExit(1)

    # -------------------------------------------------------------
    # 4. FIND CONTAINER
    # -------------------------------------------------------------
    require_docker()
    result = run(
        ["docker", "compose", "-p", project_name, "-f", compose_used, "ps", "-q"],
        cwd=docker_dir,
        capture=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        click.secho(
            "  Failed to query running containers via 'docker compose ps'.", fg="red"
        )
        if detail:
            click.secho(f"  {detail}", fg="red")
        raise SystemExit(result.returncode)
    container_ids = [c.strip() for c in result.stdout.splitlines() if c.strip()]

    target_id = None
    for cid in container_ids:
        mounts = (
            subprocess.run(
                [
                    "docker",
                    "inspect",
                    "-f",
                    "{{ range .Mounts }}{{ .Destination }} {{ end }}",
                    cid,
                ],
                capture_output=True,
                text=True,
            )
            .stdout.strip()
            .split()
        )
        if "/workspace" in mounts:
            target_id = cid
            break

    if not target_id and container_ids:
        target_id = container_ids[0]

    # -------------------------------------------------------------
    # 5. EXEC ENTRYPOINT
    # -------------------------------------------------------------
    if target_id:
        run(
            ["docker", "exec", "-i", target_id, "bash", "-lc", f"bash {entrypoint}"],
            check=False,
        )
        if env == "dev" and not wait_for_dev_server(target_id):
            # Flask writes to this file, not to the container's stdout, so
            # product:logs would not show why it is not answering.
            tail = subprocess.run(
                ["docker", "exec", target_id, "tail", "-n", "20", DEV_SERVER_LOG],
                capture_output=True,
                text=True,
            )
            click.secho(
                f"  The web server did not answer within {DEV_SERVER_TIMEOUT}s. "
                f"Last lines of {DEV_SERVER_LOG}:",
                fg="yellow",
            )
            click.echo((tail.stdout or tail.stderr or "").rstrip())
    else:
        click.secho(f"  No containers found, running locally ({env})", fg="yellow")
        run(["bash", entrypoint], cwd=docker_dir, check=False)
