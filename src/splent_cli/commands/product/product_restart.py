"""
product:restart: restart the active product's app inside its container.

In development it detects feature changes in pyproject.toml (added, removed,
or mode changes) and reinstalls affected features before restarting Flask.
In production it restarts the web container, whose command is the entrypoint.
"""

import os
import subprocess
import time

import click

from splent_cli.services import context, compose
from splent_cli.utils.feature_utils import (
    _give_back_to_workspace_owner,
    parse_feature_entry,
    read_features_from_data,
)
from splent_cli.commands.product.product_up import _feature_plan
from splent_cli.commands.product.product_shell import _running_container
from splent_cli.utils import dag
from splent_cli.utils.proc import require_docker, run
from splent_cli.services import web_container
from splent_cli.utils import project_toml


# ── Feature change detection ─────────────────────────────────────────


def _installed_features(container_id: str) -> dict[str, dict]:
    """Read pip-installed splent_feature_* packages from the container.

    Returns {package_name: {"version": ..., "location": ...}}, the location
    being the directory an editable install points at ("" for any other).
    """
    result = subprocess.run(
        ["docker", "exec", container_id, "pip", "list", "--format=json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return {}

    import json

    installed = {}
    try:
        for pkg in json.loads(result.stdout):
            name = pkg.get("name", "")
            if name.startswith("splent-feature-") or name.startswith("splent_feature_"):
                # Normalize: pip uses hyphens, we use underscores
                normalized = name.replace("-", "_")
                installed[normalized] = {
                    "version": pkg.get("version", ""),
                    "location": (pkg.get("editable_project_location") or "").rstrip(
                        "/"
                    ),
                }
    except (json.JSONDecodeError, KeyError):
        pass
    return installed


def _declared_features(workspace: str, product: str, env: str) -> list[dict]:
    """Read the features of *env* from pyproject.toml with their mode.

    *env* is the environment the command resolved from --dev/--prod, so the
    list compared with the container is the one that environment installs.
    """
    pyproject_path = os.path.join(workspace, product, "pyproject.toml")
    if not os.path.isfile(pyproject_path):
        return []

    with open(pyproject_path, "rb") as f:
        data = project_toml.load(f)

    entries = read_features_from_data(data, env)

    result = []
    for entry in entries:
        ns, name, version = parse_feature_entry(entry)
        editable = version is None
        result.append(
            {
                "entry": entry,
                "namespace": ns,
                "name": name,
                "version": version,
                "editable": editable,
            }
        )
    return result


def _same_version(installed: str, pinned: str) -> bool:
    """Whether pip's version of a package is the one the pin names.

    Pins are tags (v1.2.0) and pip reports the normalized version (1.2.0).
    """
    from packaging.version import InvalidVersion, Version

    try:
        return Version(installed) == Version(pinned)
    except InvalidVersion:
        return installed == pinned


def _feature_link(product: str, feat: dict) -> str:
    """Container path of the product's link to a feature: features/<ns>/<name>
    for an editable one (the entrypoint installs it from there, this command
    from the workspace's copy), and <name>@<version> for a pinned one."""
    link = f"/workspace/{product}/features/{feat['namespace']}/{feat['name']}"
    return f"{link}@{feat['version']}" if feat["version"] else link


def _detect_changes(container_id, workspace, product, env):
    """The declared features the container does not have as declared:
    missing, at another version, or installed from the other copy (the
    workspace's for an editable feature, the product's pinned link for a
    pinned one). Returns (name, path_or_entry, editable) for each."""
    installed = _installed_features(container_id)
    declared = _declared_features(workspace, product, env)

    to_install = []

    for feat in declared:
        name = feat["name"]
        found = installed.get(name)

        if feat["editable"]:
            feature_path = os.path.join(workspace, name)
            copies = (f"/workspace/{name}", _feature_link(product, feat))
            if (
                found is None
                or found["location"] not in copies
                or not os.path.isdir(feature_path)
            ):
                to_install.append((name, feature_path, True))
        else:
            location = found["location"] if found else ""
            if (
                found is None
                or not _same_version(found["version"], feat["version"])
                or (location and location != _feature_link(product, feat))
            ):
                to_install.append((name, feat["entry"], False))

    return to_install


def _install_features(container_id, to_install, workspace, product, env=None):
    """Install changed features in the container.

    Returns the number of features that failed to install so the caller can
    decide whether to abort instead of silently restarting on a bad state.
    """
    from splent_cli.utils.dependency_overrides import (
        container_install,
        overrides_for_env,
    )

    overrides = overrides_for_env(workspace, product, env)
    failed = 0
    for name, path_or_entry, editable in to_install:
        short = name.replace("splent_feature_", "")
        if editable:
            # pip install -e from workspace
            feature_path = f"/workspace/{name}"
            click.echo(
                click.style("  install ", dim=True)
                + f"{short}"
                + click.style(" (editable)", fg="cyan")
            )
            install_target = feature_path
        else:
            # pip install from symlink (pinned)
            ns, name, version = parse_feature_entry(path_or_entry)
            link_dir = f"/workspace/{product}/features/{ns}"
            link_path = f"{link_dir}/{name}@{version}"
            click.echo(
                click.style("  install ", dim=True)
                + f"{short}"
                + click.style(f" @{version}", dim=True)
            )
            install_target = link_path

        cmd, stdin = container_install(
            container_id,
            ["pip", "install", "-e", install_target, "-q"],
            install_target,
            overrides,
        )
        result = run(cmd, check=False, capture=True, input=stdin)
        if result.returncode != 0:
            failed += 1
            detail = (result.stderr or result.stdout or "").strip()
            click.secho(f"    ✗ failed to install {short}", fg="red")
            if detail:
                click.secho(f"      {detail}", fg="red")
            continue
        # pip runs as root and writes the egg-info into the feature's copy.
        _give_back_to_workspace_owner(container_id, install_target)

    return failed


# The product template numbers the start scripts, so the prod one is not the
# dev one with the env swapped (see templates/product/).
START_SCRIPTS = {
    "dev": "05_0_start_app_dev.sh",
    "prod": "05_1_start_app_prod.sh",
}


def _start_script(product: str, env: str) -> str:
    """Container path of the script that starts the app in *env*."""
    name = START_SCRIPTS["prod"] if env == "prod" else START_SCRIPTS["dev"]
    return f"/workspace/{product}/scripts/{name}"


# Each pattern brackets one letter so it cannot match the 'bash -c' command
# line that carries it: 'pkill -f "flask run"' killed its own shell first.
KILL_DEV_SERVER = (
    "pkill -f '[f]lask run' ; pkill -f '[w]atchmedo' ; pkill -f '[g]unicorn' ; sleep 1"
)


# ── Waiting for the app ──────────────────────────────────────────────

# Where a development container writes what the app and the entrypoint say:
# the start script sends Flask's output to the first, and the entrypoint,
# run as root, tees its steps into the second.
DEV_LOGS = ("/var/log/entrypoint.log", "/var/log/splent/entrypoint.log")

# How long the app gets to answer after a restart. A full restart reinstalls
# the dependencies and compiles the assets first, and production runs its
# migrations before gunicorn binds (its healthcheck allows 180 s).
START_TIMEOUT = {"quick": 120, "full": 600, "prod": 180}
START_POLL = 1.0

# What only a start that failed writes. watchmedo starts Flask again every
# time it exits, so a broken app never stops, it only prints its traceback
# over and over. The entrypoint marks a failed step with FAIL.
START_FAILURES = (
    "Traceback (most recent call last)",
    "Error: While importing",
    "Error: Could not import",
    "Error: Could not locate",
    "is in use by another program",
    "  FAIL ",
)

LOG_TAIL_LINES = 25


def _exec(container_id: str, script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", container_id, "sh", "-c", script],
        capture_output=True,
        text=True,
    )


def _log_sizes(container_id: str, paths=DEV_LOGS) -> dict[str, int]:
    """Size of each log now, so only what the restart writes is read later."""
    sizes = {}
    for path in paths:
        result = _exec(container_id, f"stat -c %s {path} 2>/dev/null || echo 0")
        try:
            sizes[path] = int(result.stdout.strip() or 0)
        except ValueError:
            sizes[path] = 0
    return sizes


def _written_since(container_id: str, sizes: dict[str, int]) -> str:
    """What the logs gained since ``sizes`` were taken."""
    parts = []
    for path, size in sizes.items():
        result = _exec(
            container_id,
            f"[ -f {path} ] || exit 0; "
            f'if [ "$(stat -c %s {path})" -lt {size} ]; then cat {path}; '
            f"else tail -c +{size + 1} {path}; fi",
        )
        if result.stdout:
            parts.append(result.stdout)
    return "".join(parts)


def _http_status(container_id: str) -> int | None:
    """Status the app answers on port 5000 inside its container, or None."""
    result = _exec(
        container_id,
        "curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://localhost:5000/",
    )
    try:
        status = int(result.stdout.strip()[-3:])
    except ValueError:
        return None
    return status or None


def _container_state(container_id: str) -> tuple[str, int, int]:
    """(status, exit code, restart count) of the container."""
    result = subprocess.run(
        [
            "docker",
            "inspect",
            "-f",
            "{{.State.Status}} {{.State.ExitCode}} {{.RestartCount}}",
            container_id,
        ],
        capture_output=True,
        text=True,
    )
    fields = result.stdout.split()
    if result.returncode != 0 or len(fields) != 3:
        return "missing", 0, 0
    return fields[0], int(fields[1]), int(fields[2])


def _tail(text: str, lines: int = LOG_TAIL_LINES) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def _last_failure(text: str) -> str:
    """The end of the log from its last traceback on.

    watchmedo starts the broken app again and again, so the log repeats the
    same error; once is enough. Flask's own "Error: While importing" line,
    just above the traceback, stays with it.
    """
    at = text.rfind("Traceback (most recent call last)")
    if at < 0:
        return _tail(text)
    error = text.rfind("Error: ", 0, at)
    if error >= 0 and text.count("\n", error, at) <= 3:
        at = error
    return _tail(text[text.rfind("\n", 0, at) + 1 :])


def wait_for_dev_start(container_id, sizes, timeout, poll=START_POLL):
    """Wait for a development app to answer after a restart.

    Returns ``(None, "")`` once it answers, any status included, since a 500
    is the application's own error and the browser shows it. Otherwise
    returns why it did not start and the end of what its logs said.
    """
    deadline = time.monotonic() + timeout
    announced = False
    while True:
        if _http_status(container_id):
            return None, ""
        written = _written_since(container_id, sizes)
        if any(marker in written for marker in START_FAILURES):
            return "the app failed to start", _last_failure(written)
        if time.monotonic() >= deadline:
            return f"the app did not answer within {timeout} s", _tail(written)
        if not announced:
            click.echo(click.style("  waiting ", dim=True) + "for the app to answer...")
            announced = True
        time.sleep(poll)


def wait_for_prod_start(container_id, timeout, poll=START_POLL):
    """Wait for a restarted production container to answer below 500.

    The same bar as the image's healthcheck, which a deployment agent
    rolls back on. Returns ``(None, "")`` once it is met, otherwise why not
    and the end of the container's log.
    """
    _, _, restarts = _container_state(container_id)
    deadline = time.monotonic() + timeout
    announced = False
    reason = None
    while reason is None:
        status, exit_code, count = _container_state(container_id)
        if status in ("exited", "dead", "missing"):
            reason = f"the container stopped (exit code {exit_code})"
            break
        if count > restarts:
            reason = "the container keeps restarting"
            break
        code = _http_status(container_id) if status == "running" else None
        if code and code < 500:
            return None, ""
        if time.monotonic() >= deadline:
            reason = (
                f"the app answers HTTP {code}"
                if code
                else f"the app did not answer within {timeout} s"
            )
            break
        if not announced:
            click.echo(click.style("  waiting ", dim=True) + "for the app to answer...")
            announced = True
        time.sleep(poll)
    logs = subprocess.run(
        ["docker", "logs", "--tail", str(LOG_TAIL_LINES), container_id],
        capture_output=True,
        text=True,
    )
    return reason, _tail((logs.stdout or "") + (logs.stderr or ""))


def _report_start_failure(product, env, reason, log_tail, log_hint):
    click.secho(f"  {product} ({env}) did not start, {reason}.", fg="red")
    if log_tail:
        click.echo()
        for line in log_tail.splitlines():
            click.echo(click.style("    ", dim=True) + line)
        click.echo()
    click.echo(f"  See the whole log with  {log_hint}")
    raise SystemExit(1)


# ── Command ──────────────────────────────────────────────────────────


@click.command(
    "product:restart",
    short_help="Restart the active product's Flask app.",
)
@click.option("--dev", "env_dev", is_flag=True, help="Restart development.")
@click.option("--prod", "env_prod", is_flag=True, help="Restart production.")
@click.option(
    "--full",
    is_flag=True,
    help="Re-run the full entrypoint (reinstall deps, migrations, etc.).",
)
def product_restart(env_dev, env_prod, full):
    """Restart Flask inside the container.

    \b
    Detects feature changes before restarting, and installs each changed
    feature with pip install -e from the copy pyproject.toml names:
    - a feature added to pyproject.toml
    - a pinned feature at another version
    - a feature switched between editable (the workspace's copy) and
      pinned (the product's features/ link)
    Then kills Flask/watchmedo and restarts.

    \b
    Use --full to re-run the entire entrypoint (reinstall all deps,
    migrations, etc.).

    \b
    With --prod the web container itself is restarted: gunicorn is its main
    process, so killing it would stop the container.
    """
    product = context.require_app()
    workspace = str(context.workspace())
    env = context.resolve_env(env_dev, env_prod)
    product_path = os.path.join(workspace, product)
    require_docker()

    compose_file = compose.resolve_file(product_path, env)
    if not compose_file:
        click.secho(f"  No docker-compose file found for {product} ({env})", fg="red")
        raise SystemExit(1)

    docker_dir = os.path.join(product_path, "docker")
    project_name = compose.project_name(product, env)

    container_id = compose.find_main_container(project_name, compose_file, docker_dir)
    # In prod the product usually runs as the deployment product:deploy
    # started, under its own project, as product:shell also expects.
    if not container_id and env == "prod":
        container_id = _running_container(web_container.name(product, "prod"))
    if not container_id:
        click.secho(f"  No running container found for {product} ({env})", fg="red")
        raise SystemExit(1)

    # ── Resolve symlinks + detect and install changed features ──
    # Not in prod: the image carries its features, installed when it was built.
    if not full and env != "prod":
        # Always resolve symlinks — catches pinned→editable switches
        from splent_cli.commands.product.product_resolve import product_sync

        ctx = click.get_current_context()
        ctx.invoke(product_sync, force=False)

        to_install = _detect_changes(container_id, workspace, product, env)
        if to_install:
            click.echo(
                click.style("  detected ", dim=True)
                + f"{len(to_install)} feature(s) to install"
            )
            failed = _install_features(
                container_id, to_install, workspace, product, env
            )
            click.echo()
            if failed:
                click.secho(
                    f"  {failed} feature(s) failed to install; aborting restart.",
                    fg="red",
                )
                raise SystemExit(1)

    # ── The env file the start reads ──────────────────────────────
    # The start sources docker/.env with bash first, in a detached exec whose
    # errors nobody sees. Read it now, before the running app is stopped, so
    # a line bash cannot read is reported here and the app keeps running.
    env_check = (
        None
        if env == "prod"
        else _exec(
            container_id, f"bash -c 'set -a && . /workspace/{product}/docker/.env'"
        )
    )
    if env_check is not None and env_check.returncode != 0:
        detail = (env_check.stderr or env_check.stdout or "").strip()
        click.secho(
            f"  {product}/docker/.env cannot be read by bash, so the app would "
            "not start. Nothing was restarted.",
            fg="red",
        )
        if detail:
            click.secho(f"    {_tail(detail, 5)}", fg="red")
        click.echo(f"  Write it again with  splent product:env --merge --{env}")
        raise SystemExit(1)

    # ── Restart feature Docker containers (nginx, redis, etc.) ──
    features, depends_on = _feature_plan(workspace, product_path, env)
    stacks = {}
    for feat in features:
        clean = compose.normalize_feature_ref(feat)
        feat_docker = compose.feature_docker_dir(workspace, clean)
        feat_compose = compose.resolve_file(os.path.dirname(feat_docker), env)
        if os.path.isdir(feat_docker) and feat_compose:
            stacks[feat] = (clean, feat_docker, feat_compose)

    def restart_stack(feat):
        clean, feat_docker, feat_compose = stacks[feat]
        # Restart this product's instance of the feature stack, not the one a
        # sibling product started from the same feature version.
        feat_project = compose.feature_project_name(clean, product, env)
        return subprocess.run(
            compose.feature_compose_cmd(feat_project, feat_compose, product_path, env)
            + ["restart"],
            cwd=feat_docker,
            capture_output=True,
            text=True,
        )

    services_failed: list[str] = []

    def report_stack(feat, result):
        short = stacks[feat][0].split("/")[-1].replace("splent_feature_", "")
        head = click.style("    ⏳ ", dim=True) + click.style(short, dim=True)
        if result.returncode == 0:
            click.echo(head + click.style(" ✓", fg="green"))
            return
        click.echo(head + click.style(" ✗", fg="red"))
        detail = (result.stderr or result.stdout or "").strip()
        if detail:
            click.secho(f"      {_tail(detail, 3)}", fg="red")
        services_failed.append(short)

    # Stacks restart together unless one depends on another.
    dag.run(list(stacks), dag.restrict(stacks, depends_on), restart_stack, report_stack)

    # ── Production: restart the web container ─────────────────────
    # Its command is the entrypoint, which ends by running gunicorn in the
    # foreground. Killing gunicorn ends the container's main process and the
    # container stops; restarting the container runs the entrypoint again.
    if env == "prod":
        click.echo(
            click.style("  restarting ", dim=True) + f"{product} ({env}) container"
        )
        result = run(
            ["docker", "restart", container_id],
            check=False,
            capture=True,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            click.secho(f"  Failed to restart {product} ({env}).", fg="red")
            if detail:
                click.secho(f"    {detail}", fg="red")
            raise SystemExit(1)
        reason, log_tail = wait_for_prod_start(container_id, START_TIMEOUT["prod"])
        if reason:
            _report_start_failure(
                product,
                env,
                reason,
                log_tail,
                f"docker logs {container_id[:12]}",
            )
        _finish(services_failed)
        return

    # ── Kill existing processes ───────────────────────────────────
    subprocess.run(
        ["docker", "exec", container_id, "bash", "-c", KILL_DEV_SERVER],
        capture_output=True,
    )
    # What the logs hold now, so a failure is told from what this start writes.
    sizes = _log_sizes(container_id)

    if full:
        click.echo(
            click.style("  restarting ", dim=True)
            + f"{product} ({env}), full entrypoint"
        )
        container_entrypoint = f"/workspace/{product}/entrypoints/entrypoint.{env}.sh"
        source_cmd = f"set -a && . /workspace/{product}/docker/.env && set +a && bash {container_entrypoint}"
    else:
        click.echo(click.style("  restarting ", dim=True) + f"{product} ({env})")
        start_script = _start_script(product, env)
        source_cmd = f"set -a && . /workspace/{product}/docker/.env && set +a && bash {start_script}"

    # ``-d`` detaches, so this returncode only says whether the start could be
    # launched in the container. Whether the app came up is what the wait
    # below finds out.
    result = run(
        ["docker", "exec", "-d", container_id, "bash", "-c", source_cmd],
        check=False,
        capture=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        click.secho(f"  Failed to start {product} ({env}).", fg="red")
        if detail:
            click.secho(f"    {detail}", fg="red")
        raise SystemExit(1)

    reason, log_tail = wait_for_dev_start(
        container_id, sizes, START_TIMEOUT["full" if full else "quick"]
    )
    if reason:
        log_path = DEV_LOGS[1] if full else DEV_LOGS[0]
        _report_start_failure(
            product,
            env,
            reason,
            log_tail,
            f"docker exec {container_id[:12]} tail -n 100 {log_path}",
        )
    _finish(services_failed)


def _finish(services_failed: list[str]) -> None:
    """Say done only when everything restarted."""
    if services_failed:
        click.secho(
            f"  The app is up, but {len(services_failed)} feature service(s) did "
            f"not restart: {', '.join(services_failed)}.",
            fg="red",
        )
        raise SystemExit(1)
    click.secho("  done.", fg="green")


cli_command = product_restart
