import subprocess
import click
from splent_cli.utils.check_tally import Tally


def _run(cmd: list) -> tuple:
    """Returns (returncode, stdout, stderr)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return 1, "", "command not found"
    except subprocess.TimeoutExpired:
        return 1, "", "timed out"


@click.command(
    "check:docker",
    short_help="Verify Docker and Docker Compose are available and running.",
)
def check_docker():
    """
    Checks that Docker and Docker Compose are installed and the Docker daemon is responding.
    """
    click.echo(click.style("\n🐳 Docker Check\n", fg="cyan", bold=True))
    tally = Tally(indent="")

    # Each waits on Docker, so all four are asked at once and read in order.
    from splent_cli.utils import background

    version, compose, info, ps = (
        background.start(_run, cmd)
        for cmd in (
            ["docker", "--version"],
            ["docker", "compose", "version"],
            ["docker", "info"],
            ["docker", "ps", "--format", "{{.Names}}"],
        )
    )

    # 1. docker binary
    rc, out, _ = version.result()
    if rc == 0:
        tally.ok(f"Docker installed, {out}")
    else:
        tally.fail("Docker not found, install Docker Desktop or Docker Engine")

    # 2. docker compose
    rc, out, _ = compose.result()
    if rc == 0:
        tally.ok(f"Docker Compose available, {out}")
    else:
        # try legacy docker-compose
        rc2, out2, _ = _run(["docker-compose", "--version"])
        if rc2 == 0:
            tally.warn(f"Legacy docker-compose found, {out2}  (upgrade to Compose V2)")
        else:
            tally.fail("Docker Compose not found")

    # 3. daemon responding
    rc, _, err = info.result()
    if rc == 0:
        tally.ok("Docker daemon is running")
    else:
        msg = err.splitlines()[0] if err else "unknown error"
        tally.fail(f"Docker daemon not responding, {msg}")

    # 4. can list containers (basic permissions check)
    rc, out, err = ps.result()
    if rc == 0:
        n = len([line for line in out.splitlines() if line.strip()])
        tally.ok(f"Docker socket accessible, {n} container(s) running")
    else:
        msg = err.splitlines()[0] if err else "permission denied"
        tally.fail(f"Cannot access Docker socket, {msg}")

    click.echo()
    if not tally.failed:
        click.secho("✅ Docker environment OK.", fg="green")
    else:
        click.secho(f"❌ {tally.failed} check(s) failed.", fg="red")
        raise SystemExit(1)


cli_command = check_docker
