"""splent product:locust, load testing for the active product.

Locust runs inside the product's web container, which already has
splent_framework and every installed feature importable, so no extra image is
built. Discovery is done by splent_framework's locustfile bootstrap (1.7.1+),
which finds each feature's locustfile on its own; a feature argument narrows it
through SPLENT_LOCUSTFILES.

The web interface listens on port 8089 inside the container. Products
scaffolded by this CLI publish it on a host port of their own (8089 plus the
product's port offset, see docker/docker-compose.dev.yml); the command reads
that mapping to print the URL. For an older product add "<port>:8089" to the
web service's ports and recreate the container.
"""

import os
import shlex
import time

import click
import yaml

from splent_cli.services import context
from splent_cli.utils.feature_utils import get_normalize_feature_name_in_splent_format
from splent_cli.utils.proc import require_docker, run
from splent_cli.utils.refs import bare_name

# Feature locustfile locations, relative to the product directory. Kept in
# sync with splent_framework.bootstraps.locustfile_bootstrap.DEFAULT_PATTERNS.
# A composed product links each feature in at
# features/<namespace>/<feature>[@<version>], so the feature segment is
# expanded to both spellings (see _feature_patterns).
FEATURE_LOCUSTFILE_PATTERNS = (
    "features/*/{feature}/tests/load/locustfile.py",
    "features/*/{feature}/tests/locustfile.py",
    "features/*/{feature}/src/*/*/tests/load/locustfile.py",
    "app/features/{feature}/tests/locustfile.py",
)

# Resolved inside the container: the framework bootstrap that discovers and
# re-exports every feature's HttpUser classes.
_BOOTSTRAP_FILE = (
    "\"$(python -c 'import splent_framework.bootstraps.locustfile_bootstrap as m; "
    "print(m.__file__)')\""
)

# Output of the detached Locust run, inside the container. Printed when the
# process is gone right after the start.
LOCUST_LOG = "/tmp/locust.log"

BOOTSTRAP_SNIPPET = f"locust -f {_BOOTSTRAP_FILE} --web-host 0.0.0.0 >{LOCUST_LOG} 2>&1"

# Imports the bootstrap and lists the user classes, then exits. Run before the
# detached start: it fails, with the reason on its output, when no locustfile
# loads, which the detached run would only report to a log nobody reads.
PREFLIGHT_SNIPPET = f"locust -f {_BOOTSTRAP_FILE} --list"

# Matches the process splent product:locust starts (the bootstrap path is on its
# command line) and nothing else, such as the dev reloader of a product whose
# name contains "locust".
PROCESS_PATTERN = "locustfile_bootstrap"

# How long the detached Locust gets to fail (a busy port, for instance)
# before the command checks that it is still alive.
START_GRACE_SECONDS = 2


def _web_container() -> str:
    return f"{context.require_app()}_web"


def _container_running(name: str) -> bool:
    result = run(
        ["docker", "ps", "-q", "-f", f"name=^{name}$"], check=False, capture=True
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def _locust_installed(name: str) -> bool:
    result = run(
        ["docker", "exec", name, "python", "-c", "import locust"],
        check=False,
        capture=True,
    )
    return result.returncode == 0


def _locust_process(name: str) -> int:
    """pgrep's return code for the Locust process: 0 running, 1 not running."""
    result = run(
        ["docker", "exec", name, "pgrep", "-f", PROCESS_PATTERN],
        check=False,
        capture=True,
    )
    return result.returncode


def _feature_name(argument: str) -> str:
    """The feature package name for a short, package or pyproject-style name.

    'notes', 'splent_feature_notes', 'splent_feature_notes@v1.2.0' and
    'splent-io/splent_feature_notes' all give 'splent_feature_notes'. The
    version is dropped because the patterns already try '<feature>@*'.
    """
    name = bare_name(argument.strip())
    return get_normalize_feature_name_in_splent_format(name)


def _output_of(result) -> str:
    return "\n".join(
        part.strip()
        for part in (getattr(result, "stdout", ""), getattr(result, "stderr", ""))
        if part and part.strip()
    )


def _feature_patterns(feature: str) -> list[str]:
    """Glob patterns for one feature's locustfiles, relative to the product.

    The feature directory is named ``<feature>`` for an editable feature and
    ``<feature>@<version>`` for a pinned one, so both are tried.
    """
    return [
        pattern.format(feature=segment)
        for segment in (feature, f"{feature}@*")
        for pattern in FEATURE_LOCUSTFILE_PATTERNS
    ]


def _container_patterns(product: str, feature: str) -> str:
    """The SPLENT_LOCUSTFILES value for the container.

    The framework bootstrap resolves these against WORKING_DIR, which is the
    workspace (/workspace) inside the container, so the product name goes in
    front of each pattern.
    """
    return ",".join(f"{product}/{p}" for p in _feature_patterns(feature))


def _feature_has_locustfile(product_dir: str, feature: str) -> bool:
    import glob

    for pattern in _feature_patterns(feature):
        if glob.glob(os.path.join(product_dir, pattern)):
            return True
    return False


LOCUST_CONTAINER_PORT = 8089


def _locust_host_port(product_dir: str) -> int | None:
    """The host port the product's dev compose publishes for Locust.

    Reads docker/docker-compose.dev.yml (docker-compose.yml as a fallback)
    and returns the host side of the mapping whose container port is 8089.
    None when no service publishes it, which is the case for products
    scaffolded before the Locust port was part of the template.
    """
    docker_dir = os.path.join(product_dir, "docker")
    for name in ("docker-compose.dev.yml", "docker-compose.yml"):
        path = os.path.join(docker_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except (OSError, yaml.YAMLError):
            continue
        for svc in (data.get("services") or {}).values():
            for mapping in (svc or {}).get("ports") or []:
                if isinstance(mapping, dict):
                    if str(mapping.get("target")) == str(LOCUST_CONTAINER_PORT):
                        try:
                            return int(mapping.get("published"))
                        except (TypeError, ValueError):
                            return None
                    continue
                # "8089:8089", "5591:5000" or "127.0.0.1:8089:8089"; the
                # container port is the last segment and the host port the
                # one before it.
                parts = str(mapping).split(":")
                if len(parts) >= 2 and parts[-1].split("/")[0] == str(
                    LOCUST_CONTAINER_PORT
                ):
                    try:
                        return int(parts[-2])
                    except ValueError:
                        return None
    return None


@click.command(
    "product:locust",
    short_help="Start or stop Locust load tests in the product's web container.",
)
@click.argument("feature", required=False)
@click.option("--stop", is_flag=True, help="Stop the Locust that is running.")
@context.requires_product
def product_locust(feature, stop):
    """Start Locust in the web container, with the load tests of every feature
    or only FEATURE's, and print the address of its page."""
    if stop:
        if feature:
            raise click.UsageError("--stop stops Locust whole, without a FEATURE.")
        _stop()
        return
    require_docker()
    container = _web_container()

    if not _container_running(container):
        raise click.ClickException(
            f"Container '{container}' is not running. Start the product first: splent product:up"
        )

    if not _locust_installed(container):
        raise click.ClickException(
            f"locust is not installed in '{container}'.\n"
            'Add "locust" to [project.optional-dependencies].dev in the product\'s '
            "pyproject.toml and rebuild (splent product:derive), or install it once "
            f"with: docker exec {container} pip install locust"
        )

    product = context.require_app()
    product_dir = str(context.workspace() / product)
    env_args = ["-e", "WORKING_DIR=/workspace"]
    if feature:
        feature = _feature_name(feature)
        if not _feature_has_locustfile(product_dir, feature):
            raise click.ClickException(
                f"No locustfile found for feature '{feature}' in {product}. "
                "Looked under: "
                + ", ".join(FEATURE_LOCUSTFILE_PATTERNS)
                + " (the feature directory may also be named <feature>@<version>)"
            )
        env_args += [
            "-e",
            f"SPLENT_LOCUSTFILES={_container_patterns(product, feature)}",
        ]

    if _locust_process(container) == 0:
        click.echo("Locust is already running in the product container.")
        return

    preflight = run(
        ["docker", "exec", *env_args, container, "sh", "-c", PREFLIGHT_SNIPPET],
        check=False,
        capture=True,
    )
    if preflight.returncode != 0:
        raise click.ClickException(
            "Locust could not load the locustfiles, so it was not started.\n"
            + (_output_of(preflight) or f"exit code {preflight.returncode}")
        )

    cmd = ["docker", "exec", "-d", *env_args, container, "sh", "-c", BOOTSTRAP_SNIPPET]
    click.echo(f"Command: {' '.join(shlex.quote(c) for c in cmd)}")
    run(cmd)

    time.sleep(START_GRACE_SECONDS)
    if _locust_process(container) == 1:
        tail = run(
            ["docker", "exec", container, "tail", "-n", "20", LOCUST_LOG],
            check=False,
            capture=True,
        )
        raise click.ClickException(
            f"Locust exited right after it started. Last lines of {LOCUST_LOG} "
            f"in {container}:\n" + (_output_of(tail) or "(the log is empty)")
        )

    host_port = _locust_host_port(product_dir)
    if host_port is None:
        click.secho(
            f"Locust is running, but {product}/docker/docker-compose.dev.yml does not "
            f'publish port {LOCUST_CONTAINER_PORT}. Add "<port>:{LOCUST_CONTAINER_PORT}" '
            "to the web service's ports and recreate the container to reach the web UI.",
            fg="yellow",
        )
    else:
        click.echo(
            click.style(
                f"Locust is running at http://localhost:{host_port}", fg="green"
            )
        )
    click.echo("Stop it with: splent product:locust --stop")


def _stop() -> None:
    require_docker()
    container = _web_container()

    if not _container_running(container):
        click.echo(f"Container '{container}' is not running; nothing to stop.")
        return

    # pkill exits 0 when it signalled a process and 1 when none matched.
    result = run(
        ["docker", "exec", container, "pkill", "-f", PROCESS_PATTERN],
        check=False,
        capture=True,
    )
    if result.returncode == 0:
        click.echo("Locust stopped.")
    elif result.returncode == 1:
        click.echo("No Locust process was running.")
    else:
        raise click.ClickException(
            f"Could not stop Locust in '{container}'.\n"
            + (_output_of(result) or f"pkill exit code {result.returncode}")
        )


cli_command = product_locust
