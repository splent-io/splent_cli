import os
import subprocess
import click
from splent_cli.services import compose, context
from splent_cli.commands.product.product_build import host_deploy_dir_env
from splent_cli.services import deploy_bundle
from splent_cli.utils.feature_utils import read_features_from_data
from splent_cli.utils.proc import require_docker
from splent_cli.utils import project_toml


@click.command(
    "product:down",
    short_help="Stop the product and its features (optionally removing volumes).",
)
@click.option("--dev", is_flag=True, help="Stop development environment.")
@click.option("--prod", is_flag=True, help="Stop production deployment.")
@click.option("--v", is_flag=True, help="Remove all volumes (requires confirmation).")
def product_down(dev, prod, v):
    """Stop the product and its features using Docker Compose.

    \b
    --dev   stops the development containers (features + product).
    --prod  stops the production deployment (deploy/docker-compose.yml) and
            the stacks product:up --prod started (<product>_prod).

    If neither flag is given, stops whichever is currently running.
    """
    if dev and prod:
        click.secho("❌ You cannot specify both --dev and --prod.", fg="red")
        raise SystemExit(1)

    product = context.require_app()
    workspace = str(context.workspace())
    product_path = compose.product_path(product, workspace)
    docker_dir = os.path.join(product_path, "docker")

    require_docker()

    # The deployment runs under its own project and env file (product:deploy).
    # Without them Compose named the project after the directory, "docker",
    # found nothing to stop, and this still reported the deployment stopped.
    deploy_dir = deploy_bundle.bundle_dir(product_path)
    deploy_compose = deploy_bundle.compose_file(product_path)
    if not os.path.isfile(deploy_compose):
        # A product built before the deploy bundle.
        legacy_compose = os.path.join(docker_dir, deploy_bundle.LEGACY_COMPOSE)
        if os.path.isfile(legacy_compose):
            deploy_compose, deploy_dir = legacy_compose, docker_dir
    deploy_env = deploy_bundle.operator_env_file(product_path)
    deploy_project = compose.deploy_project_name(product)
    deploy_cmd = ["docker", "compose", "-p", deploy_project]
    if deploy_env:
        deploy_cmd += ["--env-file", deploy_env]
    deploy_cmd += ["-f", deploy_compose]
    has_deploy = os.path.isfile(deploy_compose)

    # product:up --prod starts another stack, <product>_prod, from
    # docker-compose.prod.yml. It is production too, and nothing else stops it.
    prod_compose = compose.resolve_file(product_path, "prod")
    prod_cmd = (
        compose.product_compose_args(product_path, "prod", prod_compose)
        if prod_compose
        else None
    )

    # Auto-detect if no flag given
    detected = None
    if not dev and not prod:
        probes = []
        if has_deploy:
            probes.append((deploy_project, deploy_cmd))
        if prod_cmd:
            probes.append((compose.project_name(product, "prod"), prod_cmd))
        for project, base_cmd in probes:
            try:
                result = subprocess.run(
                    base_cmd + ["ps", "-q"],
                    capture_output=True,
                    text=True,
                    cwd=docker_dir,
                    timeout=compose.PROBE_TIMEOUT,
                    env=deploy_bundle.inspection_env(deploy_compose)
                    if base_cmd is deploy_cmd
                    else None,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if result.returncode == 0 and result.stdout.strip():
                prod = True
                detected = project
                break

        if not prod:
            dev = True

    env = "prod" if prod else "dev"
    prod_projects = []
    if prod:
        if has_deploy:
            prod_projects.append(deploy_project)
        if prod_cmd:
            prod_projects.append(compose.project_name(product, "prod"))
        if not prod_projects:
            click.secho(
                f"  No production stack found for {product}: neither "
                "deploy/docker-compose.yml nor docker/docker-compose.prod.yml exists.",
                fg="yellow",
            )
            return

    # Volume removal confirmation. It names what is about to be wiped: the
    # autodetection may have picked production on its own.
    remove_volumes = False
    if v:
        if detected:
            click.secho(
                f"  Production is running ({detected}), so this stops production. "
                "Use --dev to stop development instead.",
                fg="yellow",
            )
        if prod:
            question = (
                "Remove the volumes of the PRODUCTION deployment "
                f"{' and '.join(prod_projects)} (database, uploads)?"
            )
        else:
            question = (
                "Remove the volumes of the development stack "
                f"{compose.project_name(product, 'dev')} and its feature stacks "
                "(database, uploads)?"
            )
        if not click.confirm(question, default=False):
            click.echo("❎ Operation cancelled.")
            return
        remove_volumes = True
        click.echo("🧹 Volumes will be removed.")

    failures = []

    def _down(name, args, **kwargs):
        if remove_volumes:
            args = args + ["-v"]
        result = subprocess.run(args, check=False, **kwargs)
        if result.returncode != 0:
            failures.append(name)
            click.secho(
                f"  {name}: 'docker compose down' failed (exit {result.returncode}).",
                fg="red",
            )
            return False
        return True

    def shutdown(name, base_path, feature=False):
        compose_file = compose.resolve_file(base_path, env)
        if compose_file is None:
            return

        # Stop the stack this product started. A feature's stack is per product,
        # so stopping it must not reach into another product's containers.
        if feature:
            project_name = compose.feature_project_name(name, product, env)
            base_cmd = compose.feature_compose_cmd(
                project_name, compose_file, product_path, env
            )
        else:
            base_cmd = compose.product_compose_args(product_path, env, compose_file)
        if _down(name, base_cmd + ["down"]):
            click.echo(f"🛑  {name}: stopped successfully")

        # Whatever this feature left behind under the old shared name keeps
        # running after this command; point at it instead of hiding it.
        if feature:
            notice = compose.legacy_feature_stack_notice(name, env, compose_file)
            if notice:
                click.secho(notice, fg="yellow")

    def shutdown_features():
        py = os.path.join(product_path, "pyproject.toml")
        if not os.path.exists(py):
            click.echo("⚠️ pyproject.toml not found.")
            return
        with open(py, "rb") as f:
            data = project_toml.load(f)
        for feat in read_features_from_data(data, env):
            clean = compose.normalize_feature_ref(feat)
            feat_docker = compose.feature_docker_dir(workspace, clean)
            shutdown(clean, os.path.dirname(feat_docker), feature=True)

    def finish(success_message):
        if failures:
            click.secho(
                f"  {len(failures)} stack(s) did not stop: {', '.join(failures)}.",
                fg="red",
            )
            raise SystemExit(1)
        click.secho(success_message, fg="green")

    # --prod: stop the deployment, then what product:up --prod started
    if prod:
        if has_deploy:
            if _down(
                deploy_project,
                deploy_cmd + ["down"],
                cwd=deploy_dir,
                env=deploy_bundle.inspection_env(
                    deploy_compose,
                    {**os.environ, **host_deploy_dir_env(workspace, product)},
                ),
            ):
                click.echo(f"🛑  {deploy_project}: stopped successfully")
        if prod_cmd:
            shutdown(product, product_path)
            shutdown_features()
        finish("🛑 Production deployment stopped.")
        return

    # --dev: stop development containers
    shutdown(product, product_path)
    shutdown_features()
    finish("🛑 Development environment stopped.")


cli_command = product_down
