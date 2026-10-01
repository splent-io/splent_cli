import os
import subprocess
import sys

import click
from splent_cli.services import compose, context


@click.command(
    "product:shell", short_help="Open a shell inside the active product's container."
)
@click.option("--dev", "env_dev", is_flag=True, help="Use development environment.")
@click.option("--prod", "env_prod", is_flag=True, help="Use production environment.")
@click.option("--service", default=None, help="Target a specific service by name.")
@click.option(
    "--cmd",
    default=None,
    help="Run a specific command instead of an interactive shell.",
)
def product_shell(env_dev, env_prod, service, cmd):
    """
    Open an interactive shell (bash/sh) inside the active product's main container.

    The main container is identified as the one with /workspace mounted.
    Use --service to target a different container by service name.
    Use --cmd to run a one-off command instead of an interactive shell.
    """
    if env_dev and env_prod:
        click.secho("❌ Cannot specify both --dev and --prod.", fg="red")
        raise SystemExit(1)

    env = context.resolve_env(env_dev, env_prod)
    product = context.require_app()
    product_path = str(context.workspace() / product)
    docker_dir = os.path.join(product_path, "docker")
    compose_file = compose.resolve_file(product_path, env)

    if not compose_file:
        click.secho(f"❌ No docker-compose file found for {product} ({env}).", fg="red")
        raise SystemExit(1)

    project_name = compose.project_name(product, env)

    if service:
        # Use docker compose exec directly by service name
        exec_cmd = [
            "docker",
            "compose",
            "-p",
            project_name,
            "-f",
            compose_file,
            "exec",
            service,
        ]
        if cmd:
            exec_cmd += ["sh", "-c", cmd]
        else:
            exec_cmd += ["bash"]
        try:
            subprocess.run(exec_cmd, check=False)
        except FileNotFoundError:
            exec_cmd[-1] = "sh"
            subprocess.run(exec_cmd, check=False)
        return

    container_id = compose.find_main_container(project_name, compose_file, docker_dir)

    # In prod the product usually runs as the deployment product:deploy
    # started, not as product:up --prod. It has its own project, and its web
    # container mounts nothing, so the lookup above cannot see it.
    if not container_id and env == "prod":
        container_id = _running_container(f"{product}_web_deploy")

    if not container_id:
        click.secho(f"❌ No running containers found for {product} ({env}).", fg="red")
        click.secho("   Run: splent product:up --" + env, fg="yellow")
        raise SystemExit(1)

    click.secho(
        f"🐚 Opening shell in container {container_id[:12]} ({env})...", fg="cyan"
    )

    # -t only with a terminal: under a pipe or CI docker refuses the whole
    # command ("the input device is not a TTY"), which made --cmd unusable
    # from a script.
    shell_cmd = ["docker", "exec", "-it" if sys.stdin.isatty() else "-i", container_id]
    if cmd:
        shell_cmd += ["sh", "-c", cmd]
    else:
        shell_cmd.append("bash")

    result = subprocess.run(shell_cmd, check=False)
    if result.returncode == 126 or result.returncode == 127:
        # bash not found, try sh
        shell_cmd[-1] = "sh"
        subprocess.run(shell_cmd, check=False)


def _running_container(name: str) -> str | None:
    result = subprocess.run(
        ["docker", "ps", "-q", "-f", f"name=^{name}$"],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() or None


cli_command = product_shell
