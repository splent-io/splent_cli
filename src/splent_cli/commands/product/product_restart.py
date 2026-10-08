"""
product:restart: restart the active product's app inside its container.

In development it detects feature changes in pyproject.toml (added, removed,
or mode changes) and reinstalls affected features before restarting Flask.
In production it restarts the web container, whose command is the entrypoint.
"""

import os
import subprocess
import tomllib

import click

from splent_cli.services import context, compose
from splent_cli.utils.feature_utils import parse_feature_entry, read_features_from_data
from splent_cli.commands.product.product_up import _get_feature_order
from splent_cli.commands.product.product_shell import _running_container
from splent_cli.utils.proc import require_docker, run


# ── Feature change detection ─────────────────────────────────────────


def _installed_features(container_id: str) -> dict[str, str]:
    """Read pip-installed splent_feature_* packages from the container.

    Returns {package_name: version_or_path} dict.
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
                installed[normalized] = pkg.get("version", "")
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
        data = tomllib.load(f)

    entries = read_features_from_data(data, env)

    result = []
    for entry in entries:
        ns, name, version = parse_feature_entry(entry)
        editable = version is None
        result.append(
            {
                "entry": entry,
                "name": name,
                "version": version,
                "editable": editable,
            }
        )
    return result


def _detect_changes(container_id, workspace, product, env):
    """Compare declared features with installed ones. Returns lists of features to install."""
    installed = _installed_features(container_id)
    declared = _declared_features(workspace, product, env)

    to_install = []  # (name, path_or_entry, editable)

    for feat in declared:
        name = feat["name"]
        editable = feat["editable"]

        if editable:
            # Editable: check if it's installed as editable (pip shows local path)
            feature_path = os.path.join(workspace, name)
            if name not in installed or not os.path.isdir(feature_path):
                to_install.append((name, feature_path, True))
        else:
            # Pinned: check if version matches
            if name not in installed:
                to_install.append((name, feat["entry"], False))

    return to_install


def _install_features(container_id, to_install, workspace, product):
    """Install changed features in the container.

    Returns the number of features that failed to install so the caller can
    decide whether to abort instead of silently restarting on a bad state.
    """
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

        result = run(
            [
                "docker",
                "exec",
                container_id,
                "pip",
                "install",
                "-e",
                install_target,
                "-q",
            ],
            check=False,
            capture=True,
        )
        if result.returncode != 0:
            failed += 1
            detail = (result.stderr or result.stdout or "").strip()
            click.secho(f"    ✗ failed to install {short}", fg="red")
            if detail:
                click.secho(f"      {detail}", fg="red")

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
    Detects feature changes before restarting:
    - New features in pyproject.toml → pip install
    - Features switched to editable → pip install -e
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
        container_id = _running_container(f"{product}_web_deploy")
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
            failed = _install_features(container_id, to_install, workspace, product)
            click.echo()
            if failed:
                click.secho(
                    f"  {failed} feature(s) failed to install; aborting restart.",
                    fg="red",
                )
                raise SystemExit(1)

    # ── Restart feature Docker containers (nginx, redis, etc.) ──
    features = _get_feature_order(workspace, product_path, env)
    restarted = 0
    for feat in features:
        clean = compose.normalize_feature_ref(feat)
        feat_docker = compose.feature_docker_dir(workspace, clean)
        feat_base = os.path.dirname(feat_docker)

        if not os.path.isdir(feat_docker):
            continue

        feat_compose = compose.resolve_file(feat_base, env)
        if not feat_compose:
            continue

        # Restart this product's instance of the feature stack, not the one a
        # sibling product started from the same feature version.
        feat_project = compose.feature_project_name(clean, product, env)
        short = clean.split("/")[-1] if "/" in clean else clean
        short = short.replace("splent_feature_", "")

        click.echo(
            click.style("    ⏳ ", dim=True) + click.style(short, dim=True),
            nl=False,
        )
        result = subprocess.run(
            compose.feature_compose_cmd(feat_project, feat_compose, product_path, env)
            + ["restart"],
            cwd=feat_docker,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            click.echo(click.style(" ✓", fg="green"))
            restarted += 1
        else:
            click.echo(click.style(" ✗", fg="red"))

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
        click.secho("  done.", fg="green")
        return

    # ── Kill existing processes ───────────────────────────────────
    subprocess.run(
        ["docker", "exec", container_id, "bash", "-c", KILL_DEV_SERVER],
        capture_output=True,
    )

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

    # ``-d`` detaches, so this returncode reflects whether the app could be
    # *launched* in the container (container reachable, exec accepted), not the
    # eventual health of the app. A non-zero exit here means the start never
    # happened, so don't claim success.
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

    click.secho("  done.", fg="green")


cli_command = product_restart
