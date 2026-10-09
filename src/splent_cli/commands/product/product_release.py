"""
product:release — Release a product with version bump, tag, GitHub/PyPI/Docker Hub.
"""

import os
import subprocess

import click
from splent_cli.commands.product.product_build import (
    build_production_image,
    production_dockerfile,
)
from splent_cli.services import context, release, release_gate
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


def release_docker_image(product: str, version: str, docker_dir: str):
    """Build the production image and push it to Docker Hub.

    Public because release:resume has to be able to finish this channel too:
    the image is pushed last, after the forge and PyPI are already
    irreversible.

    The image is the one product:build makes, docker/Dockerfile.<product>.prod
    built with the workspace as context, so what Docker Hub serves is what a
    deploy runs. Building ``docker_dir`` with no Dockerfile named would look
    for docker/Dockerfile, which products do not have. build_production_image
    stages the SPL's UVL model first, so the pushed image ships the model the
    product pins even from a clean clone where product:build never ran.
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

    username = os.getenv("DOCKERHUB_USERNAME")
    password = os.getenv("DOCKERHUB_PASSWORD")
    missing = [
        name
        for name, value in (
            ("DOCKERHUB_USERNAME", username),
            ("DOCKERHUB_PASSWORD", password),
        )
        if not value
    ]
    if missing:
        click.secho(
            "  error: missing Docker Hub credentials: "
            + ", ".join(missing)
            + "\n  Set them in your environment (e.g. export DOCKERHUB_USERNAME=... "
            "DOCKERHUB_PASSWORD=...) before releasing.",
            fg="red",
        )
        raise SystemExit(1)

    image_name = f"{username}/{product}"

    click.echo("  docker   logging into Docker Hub...")
    run(
        ["docker", "login", "-u", username, "--password-stdin"],
        input=password,
        capture=True,
    )

    click.echo("  docker   building image...")
    try:
        build_production_image(
            product,
            str(context.workspace()),
            docker_dir,
            [f"{image_name}:{version}", f"{image_name}:latest"],
        )
    except subprocess.CalledProcessError:
        click.secho("  error: Docker image build failed.", fg="red")
        raise SystemExit(1)

    click.echo("  docker   pushing images...")
    run(["docker", "push", f"{image_name}:{version}"])
    run(["docker", "push", f"{image_name}:latest"])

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
    short_help="Release a product: version bump, tag, forge/PyPI/Docker Hub.",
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

    # Docker Hub is a third channel, and it is the one that publishes LAST, so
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
            release_docker_image(product, ver, docker_dir)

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
        docker_image=f"{os.getenv('DOCKERHUB_USERNAME', '')}/{product}".lstrip("/")
        or None,
        post_pypi_hook=_docker_hook,
        wait=wait,
    )


cli_command = product_release
