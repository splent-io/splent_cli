import json
import os
import subprocess
import time
import tempfile
from typing import NamedTuple

import click
import yaml

from splent_cli.services import compose, context
from splent_cli.utils import dag
from splent_cli.utils.feature_utils import read_features_from_data
from splent_cli.utils.io_utils import atomic_write
from splent_cli.utils.proc import require_docker
from splent_cli.utils import project_toml

ENVIRONMENTS = ("dev", "prod")

# Per poll of 'docker compose ps' while waiting for health checks, so a hung
# daemon cannot hold the wait past its deadline.
HEALTH_POLL_TIMEOUT = 10
# Between polls: a stack that turned healthy is noticed within half a second.
HEALTH_POLL_INTERVAL = 0.5


def _check_docker_running() -> None:
    """Abort unless Docker is installed and its daemon is reachable.

    Thin wrapper around :func:`splent_cli.utils.proc.require_docker` kept as a
    named, individually-testable unit for the "is docker running" guarantee that
    ``product:up`` depends on. Delegating to the shared helper means the
    not-installed / daemon-down / permission-denied messages stay consistent
    across the CLI (and distinct from one another).
    """
    require_docker()


def _sync_splent_env(product_path: str, env: str) -> None:
    """Write ``SPLENT_ENV=<env>`` into the product's ``docker/.env``.

    Keeps the persisted environment in sync with the ``--dev``/``--prod`` flag so a
    product that was previously deployed (which sets ``SPLENT_ENV=prod``) can return
    to development with ``product:up --dev`` / ``product:derive --dev``. The container
    is (re)created right after this, so it picks up the updated value.

    Called only once everything was validated and the feature stacks are up,
    right before the product starts: ``SPLENT_ENV=prod`` is what marks a
    product as deployed, so a run that failed must not leave it behind. The
    file holds secrets, so it is replaced atomically, never truncated first.
    """
    env_path = os.path.join(product_path, "docker", ".env")
    if not os.path.isfile(env_path):
        return
    lines = []
    found = False
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip().startswith("SPLENT_ENV="):
                lines.append(f"SPLENT_ENV={env}\n")
                found = True
            else:
                lines.append(line)
    if not found:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"SPLENT_ENV={env}\n")
    atomic_write(env_path, "".join(lines))


def _merge_a_stale_env(workspace: str, product: str) -> None:
    """Merge docker/.env again when the product's [tool.splent.config]
    changed since it was merged (product_env.declared_config_drift), so the
    stack starts with what the pyproject says and not with what it said."""
    from splent_cli.commands.product.product_env import (
        declared_config_drift,
        product_env,
    )

    stale = declared_config_drift(workspace, product, "dev")
    if not stale:
        return
    shown = ", ".join(stale[:4]) + (
        f" and {len(stale) - 4} more" if len(stale) > 4 else ""
    )
    click.echo(
        click.style("  env      ", dim=True)
        + f"docker/.env predates [tool.splent.config] ({shown}): merging it again"
    )
    click.get_current_context().invoke(
        product_env, generate=False, merge=True, env_name="dev", process_all=False
    )


def _get_feature_order(workspace, product_path, env):
    """Return features in the order the product loads them.

    UVL constraints first, and every refiner after the feature it refines,
    from the refinement metadata the boot reads, whether there is a UVL or
    not.
    """
    return _feature_plan(workspace, product_path, env)[0]


def _feature_plan(workspace, product_path, env):
    """The features in load order, and what each one must start after.

    The second value maps each feature to the features it depends on (UVL
    ``A => B`` and refinements), so features with no path between them can
    start at the same time. When the edges cannot be known, each feature
    depends on the one before it and everything starts in order.
    """
    py = os.path.join(product_path, "pyproject.toml")
    if not os.path.isfile(py):
        click.secho("  pyproject.toml not found in product path.", fg="red")
        raise SystemExit(1)

    with open(py, "rb") as f:
        data = project_toml.load(f)

    features = read_features_from_data(data, env)

    # Try to order via UVL
    try:
        from splent_framework.managers.feature_order import FeatureLoadOrderResolver
    except ImportError:
        # Framework not available: fall back to declared feature order silently.
        return features, dag.chain(features)

    from splent_cli.services import spl_store
    from splent_cli.utils.refinement_facts import read_refines

    uvl = None
    spl_name = data.get("tool", {}).get("splent", {}).get("spl")
    if spl_name:
        pin = spl_store.pin_from_pyproject(data)
        uvl = spl_store.find_uvl(
            workspace,
            spl_name,
            version=pin.version if pin else None,
            doi=pin.doi if pin else None,
        )
    try:
        resolver = FeatureLoadOrderResolver()
        refines = read_refines(product_path, features)
        ordered = resolver.resolve(features, uvl, refines=refines)
        # Frameworks before 1.31 order without saying why.
        dependencies = getattr(resolver, "dependencies", None)
        if dependencies is None:
            return ordered, dag.chain(ordered)
        return ordered, dependencies(features, uvl, refines=refines)
    except Exception as e:
        where = f"UVL load order from {uvl}" if uvl else "the feature load order"
        click.secho(
            f"  Could not resolve {where}:\n"
            f"    {e}\n"
            "  Falling back to unordered feature launch.",
            fg="yellow",
        )

    return features, dag.chain(features)


def _services(data) -> dict:
    """The ``services`` mapping of a parsed compose file, or {}.

    ``services:`` with nothing under it parses as None, and a list is not a
    mapping either. A malformed file still fails later in ``docker compose
    up`` with Compose's own message, which is the right place for it.
    """
    services = data.get("services") if isinstance(data, dict) else None
    return services if isinstance(services, dict) else {}


def _has_healthcheck(docker_dir, env):
    """Check if a feature's compose file declares a healthcheck on any service."""
    compose_file = compose.resolve_file(os.path.dirname(docker_dir), env)
    if not compose_file:
        return False

    try:
        with open(compose_file) as f:
            data = yaml.safe_load(f) or {}
    except (yaml.YAMLError, OSError) as e:
        click.secho(
            f"  Could not parse compose file {compose_file}:\n"
            f"    {e}\n"
            "  Skipping health-wait for this feature.",
            fg="yellow",
        )
        return False
    for svc_def in _services(data).values():
        if isinstance(svc_def, dict) and "healthcheck" in svc_def:
            return True
    return False


def _has_build(docker_dir, env):
    """Check if a feature's compose file uses build: directive."""
    compose_file = compose.resolve_file(os.path.dirname(docker_dir), env)
    if not compose_file:
        return False

    try:
        with open(compose_file) as f:
            data = yaml.safe_load(f) or {}
    except (yaml.YAMLError, OSError) as e:
        click.secho(
            f"  Could not parse compose file {compose_file}:\n"
            f"    {e}\n"
            "  Assuming no build directive for this feature.",
            fg="yellow",
        )
        return False
    for svc_def in _services(data).values():
        if isinstance(svc_def, dict) and "build" in svc_def:
            return True
    return False


def _get_service_names(docker_dir, env):
    """Return list of service names from a feature's compose file."""
    compose_file = compose.resolve_file(os.path.dirname(docker_dir), env)
    if not compose_file:
        return []

    try:
        with open(compose_file) as f:
            data = yaml.safe_load(f) or {}
    except (yaml.YAMLError, OSError) as e:
        click.secho(
            f"  Could not parse compose file {compose_file}:\n    {e}",
            fg="yellow",
        )
        return []
    return list(_services(data).keys())


def _standalone_services(docker_dir, env):
    """Services of a compose file that need nothing to start.

    An image of its own (no ``build``) and no ``depends_on``: a database, a
    browser for the tests. None of them reaches a feature stack while it
    starts, so they can start while the feature stacks do.
    """
    compose_file = compose.resolve_file(os.path.dirname(docker_dir), env)
    if not compose_file:
        return []
    try:
        with open(compose_file) as f:
            data = yaml.safe_load(f) or {}
    except (yaml.YAMLError, OSError):
        return []
    return [
        name
        for name, svc in _services(data).items()
        if isinstance(svc, dict)
        and svc.get("image")
        and "build" not in svc
        and not svc.get("depends_on")
        and not svc.get("profiles")
    ]


def _probe_command(container_id):
    """The healthcheck a container declares, as a command to exec, or None."""
    try:
        result = subprocess.run(
            [
                "docker",
                "inspect",
                "--format",
                "{{json .Config.Healthcheck}}",
                container_id,
            ],
            capture_output=True,
            text=True,
            timeout=HEALTH_POLL_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    try:
        test = (json.loads(result.stdout) or {}).get("Test") or []
    except (json.JSONDecodeError, AttributeError):
        return None
    if len(test) >= 2 and test[0] == "CMD-SHELL":
        return ["/bin/sh", "-c", test[1]]
    if len(test) >= 2 and test[0] == "CMD":
        return test[1:]
    return None


def _probe(container, probes):
    """Whether a container still starting already passes its healthcheck.

    Docker runs the check every ``interval`` (5 to 30 seconds in most
    stacks, ``start_interval`` only on recent engines and only if the stack
    sets it), so a server listening after one second is reported healthy
    many seconds later. Running the same check here answers as soon as it
    passes. Docker's own status catches up on its next run.
    """
    cid = container.get("ID") or container.get("Name")
    if not cid:
        return False
    if cid not in probes:
        probes[cid] = _probe_command(cid)
    command = probes[cid]
    if not command:
        return False
    try:
        result = subprocess.run(
            ["docker", "exec", cid, *command],
            capture_output=True,
            timeout=HEALTH_POLL_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


def _wait_for_healthy(base_cmd, docker_dir, timeout=60):
    """Wait for all services in a compose project to be healthy.

    Only waits for services that declare a healthcheck. Services without
    healthcheck are considered ready immediately.

    ``base_cmd`` is the full ``docker compose`` prefix the caller used to bring
    the stack up, so this polls the very project it started. For a feature that
    means this product's own stack, not another product's.
    """
    deadline = time.time() + timeout
    probes = {}

    while time.time() < deadline:
        try:
            result = subprocess.run(
                base_cmd + ["ps", "--format", "json"],
                cwd=docker_dir,
                capture_output=True,
                text=True,
                timeout=max(1, min(HEALTH_POLL_TIMEOUT, deadline - time.time())),
            )
        except subprocess.TimeoutExpired:
            continue
        if result.returncode != 0:
            time.sleep(HEALTH_POLL_INTERVAL)
            continue

        all_healthy = True
        for line in result.stdout.strip().splitlines():
            try:
                container = json.loads(line)
            except json.JSONDecodeError:
                continue
            health = container.get("Health", "")
            if not health or health == "healthy":
                continue
            if health == "starting" and _probe(container, probes):
                continue
            all_healthy = False
            break

        if all_healthy:
            return True

        time.sleep(HEALTH_POLL_INTERVAL)

    return False


@click.command(
    "product:up",
    short_help="Start the active product and all its features with Docker Compose.",
)
@click.option("--dev", is_flag=True, help="Run in development mode.")
@click.option("--prod", is_flag=True, help="Run in production mode.")
def product_up(dev, prod):
    """Start the product and its features using Docker Compose.

    \b
    A feature stack starts once the stacks it depends on (UVL and
    refinements) are up, and healthy if they declare a healthcheck.
    Unrelated stacks start together, and the product's image builds
    meanwhile. The product starts last.
    """
    if dev and prod:
        click.secho("  You cannot specify both --dev and --prod.", fg="red")
        raise SystemExit(1)

    if not dev and not prod and not os.getenv("SPLENT_ENV"):
        click.secho(
            "  No environment specified. Use --dev, --prod or set SPLENT_ENV.",
            fg="red",
        )
        raise SystemExit(1)

    env = context.resolve_env(dev, prod)
    if env not in ENVIRONMENTS:
        click.secho(
            f"  Unknown environment '{env}'. Use --dev or --prod, "
            "or set SPLENT_ENV to dev or prod.",
            fg="red",
        )
        raise SystemExit(1)

    _check_docker_running()

    # Back to development from a deployment, the process still holds what it
    # read from deploy/.env, and every stack below would start with it.
    from splent_cli.utils import dynamic_imports

    dynamic_imports.use_product_env(env)

    product = context.require_app()
    workspace = str(context.workspace())
    product_path = compose.product_path(product, workspace)

    if env == "dev":
        _merge_a_stale_env(workspace, product)

    if compose.resolve_file(product_path, env) is None:
        click.secho(
            f"  No Docker Compose file found for {product} ({env}). Expected "
            f"{product}/docker/docker-compose.{env}.yml or "
            f"{product}/docker/docker-compose.yml.",
            fg="red",
        )
        raise SystemExit(1)

    def stack_cmd(name, base_path, feature):
        compose_file = compose.resolve_file(base_path, env)
        if compose_file is None:
            return None
        # A feature's stack is one instance per product, so it is named after
        # the product too and reads the product's merged .env. The product's own
        # stack keeps the name it has always had.
        if feature:
            project = compose.feature_project_name(name, product, env)
            return compose.feature_compose_cmd(project, compose_file, product_path, env)
        return compose.product_compose_args(product_path, env, compose_file)

    def launch(name, base_path, wait_health=False, feature=False, build=None):
        """Start one stack and say how it went, as a line to print.

        ``build`` is the product's image build already running in the
        background: the stack waits for it and starts without building again.
        """
        base_cmd = stack_cmd(name, base_path, feature)
        if base_cmd is None:
            return _Launch(True, None)
        docker_dir = os.path.join(base_path, "docker")
        short = name.split("/")[-1] if "/" in name else name
        head = click.style("    ⏳ ", dim=True) + click.style(short, dim=True)

        if build is not None:
            returncode, stderr = build.wait()
            if returncode != 0:
                return _Launch(False, head + click.style(" ✗", fg="red"), stderr)
            cmd = base_cmd + ["up", "-d"]
        else:
            cmd = base_cmd + ["up", "-d"]
            if os.path.isdir(docker_dir) and _has_build(docker_dir, env):
                cmd.append("--build")

        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            return _Launch(False, head + click.style(" ✗", fg="red"), result.stderr)

        if not wait_health:
            return _Launch(True, head + click.style(" ✓", fg="green"))
        healthy = _wait_for_healthy(base_cmd, docker_dir)
        tail = (
            click.style(" ✓", fg="green")
            if healthy
            else click.style(" timeout", fg="yellow")
        )
        return _Launch(True, head + click.style(" waiting...", dim=True) + tail)

    def report(name, outcome):
        if outcome.line is None:
            return
        click.echo(outcome.line)
        if not outcome.ok:
            for line in (outcome.stderr or "").strip().splitlines():
                click.echo(f"       {line}")

    # Get features in UVL dependency order
    features, depends_on = _feature_plan(workspace, product_path, env)

    # Said before anything starts, not after. A stack that comes up without
    # the product's values reports success and listens on an unpredictable
    # port, and a leftover container from the shared era competes for the
    # service name the new one wants; both explain a failure below, and a
    # warning printed underneath the failure it explains is no warning.
    notice = compose.missing_env_file_notice(product_path, env)
    if notice:
        click.secho(notice, fg="yellow")

    for feat in features:
        clean = compose.normalize_feature_ref(feat)
        feat_docker = compose.feature_docker_dir(workspace, clean)
        cf = compose.resolve_file(os.path.dirname(feat_docker), env)
        if cf is None:
            continue
        legacy = compose.legacy_feature_stack_notice(clean, env, cf)
        if legacy:
            click.secho(legacy, fg="yellow")
        superseded = compose.superseded_version_notice(clean, product, env)
        if superseded:
            click.secho(superseded, fg="yellow")

    # Every compose file declares its network external, so it has to exist
    # before the first container starts.
    compose.ensure_network(compose.network_name(product))

    # The product's image does not depend on the feature stacks, only its
    # containers do: it builds while they start.
    product_docker = os.path.join(product_path, "docker")
    product_cmd = stack_cmd(product, product_path, False)
    build = None
    if _has_build(product_docker, env):
        build = _Background(product_cmd + ["build"])
    # Its database and the like need nothing from the features either: they
    # start now and are healthy by the time the product's app starts.
    standalone = _standalone_services(product_docker, env)
    early = _Background(product_cmd + ["up", "-d", *standalone]) if standalone else None

    # Each feature stack starts once the stacks it depends on are up (and
    # healthy, when they say how); unrelated stacks start together.
    stacks = {}
    for feat in features:
        clean = compose.normalize_feature_ref(feat)
        feat_docker = compose.feature_docker_dir(workspace, clean)
        if os.path.isdir(feat_docker):
            stacks[feat] = (clean, feat_docker)

    try:
        outcomes = dag.run(
            list(stacks),
            dag.restrict(stacks, depends_on),
            lambda feat: launch(
                stacks[feat][0],
                os.path.dirname(stacks[feat][1]),
                wait_health=_has_healthcheck(stacks[feat][1], env),
                feature=True,
            ),
            report,
        )
    except BaseException:
        # Ctrl+C or a crash: the build would outlive this process.
        if build is not None:
            build.stop()
        if early is not None:
            early.wait()
        raise
    failed = [stacks[f][0] for f, outcome in outcomes.items() if not outcome.ok]

    if failed:
        if build is not None:
            build.stop()
        if early is not None:
            early.wait()
        click.secho(
            f"\n  {len(failed)} service(s) failed to start: {', '.join(failed)}\n"
            "  The product was not launched. Fix the failing services and retry.",
            fg="red",
        )
        raise SystemExit(1)

    # Persist the resolved environment so a previously deployed (prod) product can
    # cleanly return to dev. Only now: SPLENT_ENV=prod marks the product as
    # deployed, so a run that failed above must not leave it behind. The
    # product container is recreated next, with the new value.
    _sync_splent_env(product_path, env)

    # Launch product last. Two 'up' on one project at once race for its
    # containers, so the early one finishes first; if it failed, the full
    # 'up' below meets the same problem and says so.
    if early is not None:
        early.wait()
    outcome = launch(product, product_path, build=build)
    report(product, outcome)

    if not outcome.ok:
        raise SystemExit(1)


class _Background:
    """A ``docker compose`` command running while the caller does other work.

    Its output goes to a temporary file, not a pipe nobody reads until the
    end, which would stall the build once the pipe filled.
    """

    def __init__(self, cmd):
        self._log = tempfile.TemporaryFile(mode="w+")
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=self._log, text=True
        )

    def wait(self):
        """The command's return code and what it printed."""
        returncode = self._proc.wait()
        self._log.seek(0)
        stderr = self._log.read()
        self._log.close()
        return returncode, stderr

    def stop(self):
        """Abandon the command: nothing will start from it."""
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._log.close()


class _Launch(NamedTuple):
    ok: bool
    line: str | None
    stderr: str | None = None


cli_command = product_up
