import json
import os
import subprocess

import click

from splent_cli.services import context, compose
from splent_cli.services.preflight import run_preflight
from splent_cli.utils.feature_utils import read_features_from_data
from splent_cli.utils.io_utils import load_toml
from splent_cli.commands.product.product_resolve import product_sync
from splent_cli.commands.product.product_env import product_env
from splent_cli.commands.product.product_up import product_up
from splent_cli.commands.product.product_run import product_runc
from splent_cli.commands.product.product_port import product_port
from splent_cli.commands.product.product_build import product_build
from splent_cli.commands.product.product_deploy import product_deploy
from splent_cli.utils.ci_workflow import keeps_ci_workflows


# ── Port conflict helpers ──────────────────────────────────────────────────────


def _extract_host_ports(
    compose_file: str, env_args: list[str] | None = None, env: dict | None = None
) -> list[tuple[int, str]]:
    """Return [(host_port, service_name)] declared in a docker-compose file.

    ``env_args`` is the product's ``--env-file``. A feature's compose file takes
    its host port from a variable that only the product's merged .env defines,
    with this product's offset already applied, so without it the port this
    check compares against running containers is not the one that will be
    published. ``env`` is the environment to resolve it in, when the caller
    has one (product:deploy keeps the shell's values out of it).
    """
    result = subprocess.run(
        [
            "docker",
            "compose",
            *(env_args or []),
            "-f",
            compose_file,
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        **({"env": env} if env is not None else {}),
    )
    if result.returncode != 0:
        return []
    try:
        config = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []

    ports = []
    for svc_name, svc in config.get("services", {}).items():
        for port in svc.get("ports", []):
            published = port.get("published") if isinstance(port, dict) else None
            if published:
                try:
                    ports.append((int(published), svc_name))
                except (ValueError, TypeError):
                    pass
    return ports


def _containers_using_port(
    host_port: int, own_projects: frozenset[str] = frozenset()
) -> list[tuple[str, str]]:
    """Return [(container_id, container_name)] of running containers bound to host_port.

    Containers of *own_projects* are left out: they are the stacks this very
    derive is about to bring up, and Compose reuses them. A derive interrupted
    halfway (a pull that lost the network) left the product's own redis up, and
    the next derive refused to start because of it.
    """
    result = subprocess.run(
        [
            "docker",
            "ps",
            "--format",
            '{{.ID}}\t{{.Names}}\t{{.Label "com.docker.compose.project"}}\t{{.Ports}}',
        ],
        capture_output=True,
        text=True,
    )
    conflicts = []
    for line in result.stdout.splitlines():
        parts = line.split("\t", 3)
        if len(parts) < 4:
            continue
        cid, name, project, ports_str = parts
        if project in own_projects:
            continue
        if f":{host_port}->" in ports_str:
            conflicts.append((cid, name))
    return conflicts


def _run_port_check(
    workspace: str, product: str, product_path: str, features: list, env: str
) -> list[dict]:
    """
    Scan all compose files that product:up will start and find port conflicts.
    Returns list of dicts: {port, service, containers: [(id, name)]}
    """
    conflicts = []
    seen_ports: set[int] = set()
    # Every file is read with the product's merged .env, the same one product:up
    # hands to the feature stacks, so the ports compared here are the real ones.
    env_args = compose.env_file_args(product_path, env)
    own_projects = frozenset(
        [compose.project_name(product, env)]
        + [
            compose.feature_project_name(
                compose.normalize_feature_ref(feat), product, env
            )
            for feat in features
        ]
    )

    def check_file(label, compose_file):
        for host_port, svc_name in _extract_host_ports(compose_file, env_args):
            if host_port in seen_ports:
                continue
            seen_ports.add(host_port)
            blocking = _containers_using_port(host_port, own_projects)
            if blocking:
                conflicts.append(
                    {
                        "port": host_port,
                        "service": f"{label}/{svc_name}",
                        "containers": blocking,
                    }
                )

    for feat in features:
        clean = compose.normalize_feature_ref(feat)
        docker_dir = compose.feature_docker_dir(workspace, clean)
        for fname in [f"docker-compose.{env}.yml", "docker-compose.yml"]:
            cf = os.path.join(docker_dir, fname)
            if os.path.exists(cf):
                check_file(clean, cf)
                break

    for fname in [f"docker-compose.{env}.yml", "docker-compose.yml"]:
        cf = os.path.join(os.path.join(product_path, "docker"), fname)
        if os.path.exists(cf):
            check_file(product, cf)
            break

    return conflicts


@click.command(
    "product:derive",
    short_help="Run the full setup pipeline: sync features, generate env, build, and start.",
)
@click.option("--dev", "mode", flag_value="dev", help="Derive in development mode.")
@click.option("--prod", "mode", flag_value="prod", help="Derive in production mode.")
@click.option(
    "--skip-validate",
    is_flag=True,
    help="Development only: derive although product:validate fails, to try a "
    "selection the line's model does not allow yet. Never with --prod.",
)
@keeps_ci_workflows
def product_derive(mode, skip_validate):
    """
    Full SPL product derivation pipeline.

    \b
    Runs pre-flight checks before the pipeline:
      1. product:validate   the selection of the mode being derived must be
                            satisfiable under the UVL model.
      2. product:validate   contract compatibility, and refiners that collide
                            with each other or with their bases.
      3. feature readiness  every prod feature versioned and on PyPI or tagged
                            (--prod only).
      4. port conflicts     no other running containers on the required host ports.

    \b
    --dev runs (after pre-flight):
      1. product:resolve
      2. product:env --generate --all --dev
      3. product:env --merge --dev
      4. product:up --dev
      5. product:run --dev
      6. product:port

    \b
    --prod runs (after pre-flight):
      1. product:resolve  clone the pinned releases and link them
      2. product:build    merge env + compose + build Docker image
      3. product:deploy   start production containers

    \b
    The pipeline stops at the first step that fails.

    \b
    --skip-validate, with --dev only, derives although pre-flight checks 1
    and 2 fail: a product that needs a change of the line's model can run
    before the model is published. The port check still runs. A product
    derived this way is not a valid product of its line, and its CI says so.
    """
    if not mode:
        click.secho("  error: you must specify --dev or --prod.", fg="red")
        raise SystemExit(1)
    if skip_validate and mode != "dev":
        click.secho(
            "  error: --skip-validate is for --dev only. A production deployment "
            "is always a valid product of its line.",
            fg="red",
        )
        raise SystemExit(1)

    workspace = str(context.workspace())
    product = context.require_app()
    product_dir = os.path.join(workspace, product)

    click.echo()
    click.echo(click.style(f"  Deriving {product} ({mode})", bold=True))
    click.echo()

    # ── Pre-flight checks ──────────────────────────────────────────────────
    # The SAT check validates the selection of the mode being derived, and
    # --prod also runs the feature-readiness phase product:build would run:
    # the inner product:build below skips its own pre-flight.
    preflight_failed = not run_preflight(
        interactive=True, build_mode=(mode == "prod"), env=mode
    )
    if preflight_failed and skip_validate:
        # Until now the only way past was resolve, env, up and run by hand.
        click.echo()
        click.secho(
            "  WARNING  --skip-validate: the checks above failed and the "
            f"derivation goes on.\n"
            f"           {product} is NOT a valid product of its line as it "
            "stands. Development only:\n"
            "           fix the selection or publish the model before any "
            "release, as its CI will refuse it.",
            fg="yellow",
            bold=True,
        )
        preflight_failed = False

    # ports — port conflict check
    def _identify_env(container_name: str) -> str:
        """Guess whether a container belongs to dev or prod based on naming."""
        if "_deploy" in container_name:
            return "prod"
        return "dev"

    port_conflicts = []
    if mode == "dev":
        pyproject_path = os.path.join(product_dir, "pyproject.toml")
        features = []
        if os.path.exists(pyproject_path):
            pydata = load_toml(pyproject_path, what="pyproject.toml")
            features = read_features_from_data(pydata, mode)
        port_conflicts = _run_port_check(
            workspace, product, product_dir, features, mode
        )
    elif mode == "prod":
        from splent_cli.services import deploy_bundle

        deploy_compose = deploy_bundle.compose_file(product_dir)
        prod_compose = os.path.join(product_dir, "docker", "docker-compose.prod.yml")
        compose_to_check = None
        if os.path.isfile(deploy_compose):
            compose_to_check = deploy_compose
        elif os.path.isfile(prod_compose):
            compose_to_check = prod_compose
        if compose_to_check:
            # The ports deploy/.env publishes, and only containers that are
            # not this product's own deployment: on a redeploy those hold the
            # same ports and Compose replaces them.
            own_projects = frozenset({compose.deploy_project_name(product)})
            env_args = compose.env_file_args(product_dir, "prod")
            for host_port, svc_name in _extract_host_ports(
                compose_to_check,
                env_args,
                env=deploy_bundle.inspection_env(compose_to_check),
            ):
                blocking = _containers_using_port(host_port, own_projects)
                if blocking:
                    port_conflicts.append(
                        {
                            "port": host_port,
                            "service": f"{product}/{svc_name}",
                            "containers": blocking,
                        }
                    )
        else:
            click.secho(
                "  ports    no compose file yet, product:build will generate it",
                fg="bright_black",
            )

    if not port_conflicts:
        click.echo("  ports    no conflicts detected")
    else:
        click.secho(f"  ports    {len(port_conflicts)} conflict(s) found:", fg="yellow")
        all_containers: dict[str, str] = {}  # id → name
        for conflict in port_conflicts:
            for cid, cname in conflict["containers"]:
                all_containers[cid] = cname
            container_list = ", ".join(
                f"{n} ({_identify_env(n)})" for _, n in conflict["containers"]
            )
            click.secho(
                f"           port {conflict['port']:>5} <- {conflict['service']}"
                f"  (blocked by: {container_list})",
                fg="yellow",
            )

        # Show environment-specific hint
        blocking_envs_flat = set()
        for conflict in port_conflicts:
            for _, cname in conflict["containers"]:
                blocking_envs_flat.add(_identify_env(cname))
        if mode == "dev" and "prod" in blocking_envs_flat:
            click.secho(
                "           run 'splent product:down --prod' to stop the production deployment first",
                fg="bright_black",
            )
        elif mode == "prod" and "dev" in blocking_envs_flat:
            click.secho(
                "           run 'splent product:down --dev' to stop the development environment first",
                fg="bright_black",
            )

        click.echo()
        stop_them = click.confirm(
            "  Stop and remove the conflicting containers?", default=False
        )
        if stop_them:
            for cid, cname in all_containers.items():
                click.echo(f"  ports    stopping {cname}...")
                subprocess.run(["docker", "stop", cid], capture_output=True)
                subprocess.run(["docker", "rm", cid], capture_output=True)
            click.echo("  ports    conflicting containers removed")
        else:
            click.secho(
                "  ports    cannot proceed with conflicts unresolved",
                fg="red",
            )
            preflight_failed = True

    if preflight_failed:
        click.echo()
        click.secho(
            "  Pre-flight checks failed. Fix the issues above before deriving.",
            fg="red",
        )
        click.echo()
        raise SystemExit(1)

    click.echo()

    # ── Derivation pipeline ────────────────────────────────────────────────
    ctx = click.get_current_context()

    def step(command, **kwargs):
        """Run one pipeline step and stop the derivation if it fails."""
        try:
            ctx.invoke(command, **kwargs)
        except SystemExit as exc:
            if exc.code not in (None, 0):
                click.echo()
                click.secho(f"  Derivation stopped: {command.name} failed.", fg="red")
                click.echo()
            raise
        except click.ClickException:
            # Its message follows, printed by click (product:env refusing a
            # value no environment variable can hold).
            click.echo()
            click.secho(f"  Derivation stopped: {command.name} failed.", fg="red")
            click.echo()
            raise

    if mode == "dev":
        click.echo(
            click.style("  sync     ", dim=True) + "resolving feature symlinks..."
        )
        step(product_sync, force=False, mode="dev", strict=True)

        click.echo(click.style("  env      ", dim=True) + "generating .env files")
        step(product_env, generate=True, merge=False, env_name="dev", process_all=True)

        click.echo(click.style("  env      ", dim=True) + "merging .env files")
        step(product_env, generate=False, merge=True, env_name="dev", process_all=False)

        click.echo(click.style("  up       ", dim=True) + "starting containers")
        step(product_up, dev=True, prod=False)

        click.echo(click.style("  run      ", dim=True) + "launching application")
        step(product_runc, env_dev=True, env_prod=False)

        step(product_port, env_flag="dev")

    elif mode == "prod":
        # The build reads the pinned releases from the cache and refuses
        # without them, so resolve them first, as the dev path does.
        click.echo(
            click.style("  sync     ", dim=True) + "resolving the pinned features..."
        )
        step(product_sync, force=False, mode="prod", strict=True)

        click.echo("  build    merging env + compose + Docker image")
        step(product_build, no_image=False, skip_preflight=True)

        click.echo("  deploy   starting production containers")
        # The image the build just made, not the one deploy/.env names: a
        # derive rehearses what this workspace has, before any release.
        step(product_deploy, down=False, image=f"{context.docker_name(product)}:latest")

    click.echo()
    click.secho(f"  {product} ({mode}) derived successfully.", fg="green")
    click.echo()
