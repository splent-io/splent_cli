"""
product:release, a product release: version bump, tag, forge, PyPI and the image.
"""

import contextlib
import json
import os
import subprocess
import tempfile

import click
from splent_cli.commands.product.product_build import (
    build_production_image,
    production_dockerfile,
)
from splent_cli.services import context, image_registry, release, release_gate
from splent_cli.utils.proc import run, require_docker


def _guard_all_features_pinned(product_path: str):
    """Abort if any feature is editable (not pinned to a version).

    Every list counts. A release runs whatever features, features_dev and
    features_prod declare, so an editable entry in any of them makes the
    release irreproducible, not only one in the base list.
    """
    from splent_cli.utils.feature_utils import (
        FEATURE_LIST_KEYS,
        load_product_pyproject,
        read_feature_list,
    )

    data = load_product_pyproject(product_path)
    editable = [
        (key, entry)
        for key in FEATURE_LIST_KEYS
        for entry in read_feature_list(data, key)
        if "@" not in entry
    ]
    if not editable:
        return

    click.secho(
        "\n  Cannot release: the following features are editable (no version pinned):\n",
        fg="red",
    )
    for key, entry in editable:
        click.echo(f"    - {entry}  (in [tool.splent].{key})")
    click.echo(
        "\n  A product release must be reproducible. Pin all features first:\n"
        "    splent feature:release <feature>\n"
        "    splent feature:attach <feature> <version>\n"
    )
    raise SystemExit(1)


def release_targets(product: str, version: str, product_path: str, org: str):
    """The registries this release pushes the image to, from the product's pyproject."""
    try:
        registries, mirrors = image_registry.declared_registries(
            os.path.join(product_path, "pyproject.toml")
        )
    except image_registry.RegistryDeclarationError as e:
        click.secho(f"  error: {e}", fg="red")
        raise SystemExit(1)
    return image_registry.image_targets(product, version, org, registries, mirrors)


#: Docker Hub answers to these names in a client's configuration.
_DOCKER_HUB_HOSTS = ("index.docker.io", "registry-1.docker.io", "docker.io")


@contextlib.contextmanager
def registry_session(hosts=()):
    """A docker client configuration of its own for one release's logins and pushes.

    The host's configuration may hand credentials to a helper, the macOS
    keychain under Docker Desktop, and that helper refuses to store a login
    for a host the keychain already holds a git password for ("The specified
    item already exists in the keychain"), which stopped the marketplace's
    first release. A configuration of its own also keeps the release tokens
    off the machine: it is deleted when the release is done.
    """
    # An empty credsStore is not enough: the docker client then detects the
    # platform's helper again. An empty helper per host is what makes it keep
    # the login in this file.
    helpers = {host: "" for host in (*hosts, *_DOCKER_HUB_HOSTS) if host}
    with tempfile.TemporaryDirectory(prefix="splent-docker-") as config_dir:
        with open(os.path.join(config_dir, "config.json"), "w") as handle:
            json.dump({"auths": {}, "credHelpers": helpers}, handle)
        yield {**os.environ, "DOCKER_CONFIG": config_dir}


def _login(target, env=None) -> bool:
    user, secret = target.credentials()
    if not user or not secret:
        return False
    command = ["docker", "login", "-u", user, "--password-stdin"]
    if target.host:
        command.insert(2, target.host)
    try:
        run(command, input=secret, capture=True, env=env)
    except subprocess.CalledProcessError:
        return False
    return True


def release_docker_image(product: str, version: str, docker_dir: str, targets):
    """Build the production image once and push it to every registry.

    Public because release:resume has to be able to finish this channel too:
    the image is pushed last, after the forge and PyPI are already
    irreversible.

    The image is the one product:build makes, docker/Dockerfile.<product>.prod
    built with the workspace as context, so what a registry serves is what a
    deploy runs. build_production_image stages the SPL's UVL model first, so
    the pushed image ships the model the product pins even from a clean clone
    where product:build never ran.

    Each registry gets the version tag and the ``stable`` channel tag (Docker
    Hub also ``latest``). A required registry that refuses the login or the
    push stops the release here; a mirror that does is reported and skipped.
    """
    require_docker()

    dockerfile = production_dockerfile(product, docker_dir)
    if not os.path.isfile(dockerfile):
        click.secho(
            f"  error: production Dockerfile not found: {dockerfile}\n"
            "  Run 'splent product:sync-template' to generate it.",
            fg="red",
        )
        raise SystemExit(1)

    with registry_session([t.host for t in targets]) as docker_env:
        usable = []
        for target in targets:
            click.echo(f"  docker   logging into {target.label}...")
            if _login(target, docker_env):
                usable.append(target)
                continue
            if target.mirror:
                click.secho(
                    f"  docker   the {target.label} mirror is left out, its login "
                    f"failed or {' / '.join(target.credential_names())} are not set",
                    fg="yellow",
                )
                continue
            user_env, secret_env = target.credential_names()
            click.secho(
                f"  error: could not log into {target.label}. Check {user_env} and "
                f"{secret_env}.",
                fg="red",
            )
            raise SystemExit(1)

        refs = [ref for target in usable for ref in target.refs]
        click.echo("  docker   building image...")
        try:
            build_production_image(product, str(context.workspace()), docker_dir, refs)
        except subprocess.CalledProcessError:
            click.secho("  error: Docker image build failed.", fg="red")
            raise SystemExit(1)

        for target in usable:
            click.echo(f"  docker   pushing to {target.label}...")
            try:
                for ref in target.refs:
                    run(["docker", "push", ref], env=docker_env)
            except subprocess.CalledProcessError:
                if target.mirror:
                    click.secho(
                        f"  docker   the push to the {target.label} mirror failed "
                        "and is left out",
                        fg="yellow",
                    )
                    continue
                click.secho(f"  error: the push to {target.label} failed.", fg="red")
                raise SystemExit(1)
            click.echo(f"  docker   {', '.join(target.refs)}")

    click.echo("  docker   push complete")


def _left_out_flags(channels) -> list[str]:
    """The release:resume flags for the channels this run does not publish to."""
    return [
        flag
        for channel, flag in (
            (release_gate.PYPI, "--no-pypi"),
            (release_gate.FORGE, "--no-forge"),
            (release_gate.DOCKER, "--no-docker"),
        )
        if channel not in channels
    ]


@click.command(
    "product:release",
    short_help="Release a product: version bump, tag, forge, PyPI and image registries.",
)
@click.argument("version", required=False, default=None)
@click.option("--product", default=None, help="Override SPLENT_APP.")
@click.option(
    "--skip-checks",
    is_flag=True,
    help="Skip the pre-release lint + tests gate (emergencies only).",
)
@click.option(
    "--no-pypi",
    is_flag=True,
    help="Publish to the git forge only. The product will NOT exist on PyPI for this version.",
)
@release.no_forge_option(
    "Publish to PyPI only. Nothing at all is pushed to the git forge for this version."
)
@click.option(
    "--no-docker",
    is_flag=True,
    help="Do not build or push the Docker image for this version.",
)
@click.option(
    "--allow-unfinished",
    is_flag=True,
    help="Release even though the previous version never finished publishing.",
)
@click.option(
    "--wait",
    is_flag=True,
    help="If PyPI's new-project limit is spent, wait for it however long it takes.",
)
@context.requires_product
def product_release(
    version,
    product,
    skip_checks,
    no_pypi,
    no_forge,
    no_github,
    no_docker,
    allow_unfinished,
    wait,
):
    no_forge = release.no_forge_requested(no_forge, no_github)
    product = product or os.getenv("SPLENT_APP")
    if not product:
        click.secho("  error: no product specified and SPLENT_APP not set", fg="red")
        raise SystemExit(1)

    product_path = str(context.workspace() / product)
    docker_dir = os.path.join(product_path, "docker")

    if not os.path.isfile(os.path.join(product_path, "pyproject.toml")):
        click.secho(f"  error: pyproject.toml not found in {product}", fg="red")
        raise SystemExit(1)

    _guard_all_features_pinned(product_path)

    # Determine org/repo for the semver wizard
    repo = release.get_repo_from_path(product_path)
    parts = repo.split("/")
    if len(parts) != 2 or not all(parts):
        click.secho(
            f"  error: unexpected repository format '{repo}'; expected 'org/repo'.\n"
            "  Check the 'origin' remote URL with: git remote -v",
            fg="red",
        )
        raise SystemExit(1)
    org, repo_name = parts

    # The image is a third channel, and it is the one that publishes LAST, so
    # it is the one most able to diverge. It goes through the gate with the
    # others instead of being discovered at the end.
    channels = release.resolve_channels(
        product_path,
        no_forge=no_forge,
        no_pypi=no_pypi,
        extra=() if no_docker else (release_gate.DOCKER,),
    )
    release.confirm_single_channel(channels, no_forge=no_forge, no_pypi=no_pypi)
    if no_docker:
        click.secho(
            "  WARNING  no Docker image will be published for this version "
            "(--no-docker).",
            fg="yellow",
        )

    # The resume hint names the product, so it finishes this product and not
    # whichever one is selected when it runs. The pipeline adds the flags of
    # the channels this run leaves out; the wizard prints its target as given,
    # so it gets them here, the same ones, so the resume checks exactly the
    # channels the wizard found unfinished.
    resume_target = f"product:{product}"
    wizard_resume_target = " ".join([resume_target, *_left_out_flags(channels)])

    if not version:
        version = release.semver_wizard(
            org,
            repo_name,
            package=release.read_project_name(
                os.path.join(product_path, "pyproject.toml")
            )
            or product,
            channels=channels,
            resume_target=wizard_resume_target,
            path=product_path,
        )

    def _docker_hook(_path, ver):
        if release_gate.DOCKER in channels:
            release_docker_image(
                product,
                ver,
                docker_dir,
                release_targets(product, ver, product_path, org),
            )

    release.run_release_pipeline(
        product,
        product_path,
        version,
        kind="product",
        require_docker=release_gate.DOCKER in channels,
        skip_checks=skip_checks,
        channels=channels,
        resume_target=resume_target,
        allow_unfinished=allow_unfinished,
        image_targets=release_targets(product, version, product_path, org)
        if release_gate.DOCKER in channels
        else None,
        post_pypi_hook=_docker_hook,
        wait=wait,
    )


cli_command = product_release
