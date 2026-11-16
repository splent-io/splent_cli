import os
import subprocess
import sys

import click
from splent_cli.services import compose, context
from splent_cli.utils.proc import require_docker
from splent_cli.services import web_container

# docker exec answers 126 (cannot execute) or 127 (not found) when the image
# has no bash. Only the interactive shell falls back to sh on them: for --cmd
# they are the user's own command failing, and its exit code is the answer.
NO_SHELL_CODES = (126, 127)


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

    require_docker()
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
        _exec_and_exit(exec_cmd, interactive=cmd is None)
        return

    container_id = compose.find_main_container(project_name, compose_file, docker_dir)

    # In prod the product usually runs as the deployment product:deploy
    # started, not as product:up --prod. It has its own project, and its web
    # container mounts nothing, so the lookup above cannot see it.
    if not container_id and env == "prod":
        container_id = _running_container(web_container.name(product, "prod"))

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

    _exec_and_exit(shell_cmd, interactive=cmd is None)


def _exec_and_exit(exec_cmd: list[str], interactive: bool) -> None:
    """Run the exec and leave with its exit code, so scripts see failures.

    The interactive shell is retried with sh when bash is missing; a --cmd is
    never rewritten.
    """
    result = subprocess.run(exec_cmd, check=False)
    if interactive and result.returncode in NO_SHELL_CODES:
        exec_cmd = exec_cmd[:-1] + ["sh"]
        result = subprocess.run(exec_cmd, check=False)
    if result.returncode != 0:
        raise SystemExit(result.returncode)


def _running_container(name: str) -> str | None:
    """Id of the running container called exactly *name*, or None."""
    try:
        result = subprocess.run(
            ["docker", "ps", "-q", "-f", f"name=^{name}$"],
            capture_output=True,
            text=True,
            timeout=compose.PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


cli_command = product_shell
