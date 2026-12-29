"""
product:release, a product release: version bump, tag, forge, PyPI and the image.
"""

import contextlib
import json
import os
import subprocess
import sys
import tempfile

import click
from splent_cli.commands.product.product_build import (
    CONTRACTS_SNAPSHOT,
    FRONTEND_LOCK_FILE,
    LOCK_FILE,
    SPL_STAGING_DIR,
    build_production_image,
    production_dockerfile,
    unpublished_runtime_pins,
    resolve_lock,
    stale_dockerfile,
    unresolved_pins,
    write_deploy_artifacts,
)
from splent_cli.services import (
    context,
    deploy_bundle,
    image_registry,
    release,
    release_gate,
    release_workspace,
    remote,
    source_mirror,
)
from splent_cli.commands.release.release_core import no_forge_option
from splent_cli.utils.proc import run, require_docker
from splent_cli.utils.workspace_entities import docker_name, find_product, package_of
from splent_cli.utils.git import git


def _guard_all_features_pinned(product_path: str):
    """Abort if any feature is editable (not pinned to a version).

    Every list counts. A release runs whatever features, features_dev and
    features_prod declare, so an editable entry in any of them makes the
    release irreproducible, not only one in the base list.
    """
    from splent_cli.utils.feature_utils import load_product_pyproject

    editable = release_workspace.editable_features(load_product_pyproject(product_path))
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
    """The registries this release pushes the image to, from the product's pyproject.

    The image is named after the product, its [project].name as Docker takes
    it, never after the folder it is checked out in (hub_app, not
    hub): every release before it is filed under that name.
    """
    try:
        registries, mirrors = image_registry.declared_registries(
            os.path.join(product_path, "pyproject.toml")
        )
    except image_registry.RegistryDeclarationError as e:
        click.secho(f"  error: {e}", fg="red")
        raise SystemExit(1)
    name = docker_name(package_of(product_path))
    return image_registry.image_targets(
        name, version, org, registries, mirrors, release.home(product_path)
    )


_remote_host = release.remote_host


def _refuse_a_copy_that_deploys_the_original(product_path: str) -> None:
    """Stop when the committed deploy/ runs the image of another repository.

    A copy made with the host's button, or a clone of a copy, still deploys
    the original's image. Its release would publish one image, and its server
    would go on running the other.
    """
    home = release.home(product_path)
    if home is None:
        return
    compose = git(
        product_path, "show", f"HEAD:{deploy_bundle.BUNDLE_DIR}/docker-compose.yml"
    )
    runs = deploy_bundle.published_image(compose.stdout or "")
    if compose.returncode != 0 or not runs:
        return
    targets = release_targets("", "0", product_path, home.namespace)
    if runs in {t.repository for t in targets}:
        return
    own = next(t.repository for t in targets if not t.mirror)
    raise SystemExit(
        f"  error: this product lives in {home.source}, and its deploy/ runs "
        f"{runs}, the image of another repository.\n"
        f"  If this is your copy, make deploy/ run yours, {own}:\n"
        "    splent product:build --no-image\n"
        "    git commit -am 'Run the images of this repository'\n"
        "  If you meant to release the original, clone it and release from there."
    )


def _refuse_a_mirror_as_origin(product_path: str) -> None:
    """Stop when origin is the source mirror the product declares.

    A release publishes to origin, the official repository, and copies to
    the mirror. A checkout cloned from the mirror would publish the version,
    the tag and the release to the mirror alone, and file the image under
    the mirror's organisation, which the registry does not know.
    """
    try:
        mirror = source_mirror.declared(os.path.join(product_path, "pyproject.toml"))
    except source_mirror.MirrorDeclarationError:
        return
    if mirror is None:
        return
    url = git(product_path, "config", "--get", "remote.origin.url").stdout.strip()
    origin = remote.from_url(url) if url else None
    if origin is None:
        return
    same = (
        _remote_host(url) == mirror.host.lower()
        and origin.namespace.lower() == mirror.org.lower()
        and origin.name.removesuffix(".git").lower() == mirror.repo.lower()
    )
    if same:
        raise SystemExit(
            f"  error: origin is the product's source mirror, {mirror.web_url}, not "
            "its official repository.\n"
            "  A release publishes to origin and copies to the mirror, so from this "
            "checkout it\n"
            "  would reach the mirror alone. Point origin at the official "
            "repository:\n"
            "    git remote set-url origin <its address>"
        )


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


def _login_failure(target, env=None) -> str | None:
    """None once logged in, else what docker said."""
    user, secret = target.credentials()
    if not user or not secret:
        return f"{' / '.join(target.credential_names())} are not set"
    command = ["docker", "login", "-u", user, "--password-stdin"]
    if target.host:
        command.insert(2, target.host)
    # check=False: proc.run turns a failed command into a ClickException,
    # which would end the release instead of leaving a mirror out.
    result = run(command, input=secret, capture=True, env=env, check=False)
    if result.returncode == 0:
        return None
    said = (result.stderr or "").strip().splitlines()
    return said[-1].strip() if said else "docker login failed"


#: What a release commits besides the version bump, so a clone of the tag
#: deploys with docker compose alone and builds the image the release pushed.
RELEASE_ARTIFACTS = (
    # Directories end in "/", so git matches directory rules against them
    # before they exist.
    f"{deploy_bundle.BUNDLE_DIR}/",
    f"docker/{LOCK_FILE}",
    f"docker/{FRONTEND_LOCK_FILE}",
    CONTRACTS_SNAPSHOT,
    f"docker/{SPL_STAGING_DIR}/",
)


def _guard_deployable(workspace: str, product: str, product_path: str) -> None:
    """Refuse, before anything changes, a release a clone could not deploy.

    Each of these is cheaper to hear about now than after the version is
    bumped: a product that does not validate or pins a feature nobody
    published, a pinned feature that is not in the cache to read its contract
    and services from, a framework or CLI version PyPI does not serve, and a
    .gitignore that would keep the deploy bundle out of the commit.
    """
    from splent_cli.services.preflight import run_preflight
    from splent_cli.utils.feature_utils import read_features_from_data
    from splent_cli.utils.io_utils import load_toml

    # What product:build checks before it builds anything: the UVL
    # configuration is satisfiable, the contracts and refiners agree, and every
    # pinned feature is published (PyPI or a tag on the forge). A release
    # publishes the image that build would make, so it checks the same.
    selected = os.environ.get("SPLENT_APP")
    os.environ["SPLENT_APP"] = product
    try:
        valid = run_preflight(interactive=True, build_mode=True)
    finally:
        if selected is None:
            os.environ.pop("SPLENT_APP", None)
        else:
            os.environ["SPLENT_APP"] = selected
    if not valid:
        click.secho(
            "  Cannot release: the product does not validate (see above).", fg="red"
        )
        raise SystemExit(1)

    data = load_toml(os.path.join(product_path, "pyproject.toml"))
    features = read_features_from_data(data, "prod")
    unresolved = unresolved_pins(workspace, product, features)
    if unresolved:
        click.secho(
            "  Cannot release: the deploy bundle is written from the pinned "
            "releases, and these are not resolved in this workspace.",
            fg="red",
        )
        for name, why in unresolved:
            click.echo(f"    {name}  {why}")
        click.echo("  Run splent product:resolve and release again.")
        raise SystemExit(1)

    unpublished = unpublished_runtime_pins(workspace)
    if unpublished:
        click.secho(
            f"  Cannot release: PyPI does not serve {', '.join(unpublished)}, and "
            "the image installs it from there. Release it first.",
            fg="red",
        )
        raise SystemExit(1)

    dockerfile = production_dockerfile(product, os.path.join(product_path, "docker"))
    stale = stale_dockerfile(dockerfile)
    if stale:
        click.secho(
            f"  Cannot release: docker/{os.path.basename(dockerfile)} comes from "
            f"an older CLI, it {stale}. Run splent product:sync-template "
            f"{product} --docker, commit it and release again.",
            fg="red",
        )
        raise SystemExit(1)

    ignored = git(
        product_path, "check-ignore", "--no-index", *RELEASE_ARTIFACTS
    ).stdout.split()
    if ignored:
        click.secho(
            f"  Cannot release: .gitignore leaves out {', '.join(ignored)}, which "
            "a clone needs to deploy and to build the image. Remove the rules "
            "that match them from the product's .gitignore.",
            fg="red",
        )
        raise SystemExit(1)

    _warn_floating_images(workspace, product, product_path, features)


def _warn_floating_images(
    workspace: str, product: str, product_path: str, features: list[str]
) -> None:
    """Say which images the release would deploy by a tag or ``latest``
    instead of a digest, and whose they are. Two deploys of this version a
    month apart would run different bytes. A warning, not a refusal: the fix
    is often a newer release of the feature, which the product may not take
    yet."""
    from splent_cli.utils import image_pins

    found = image_pins.product_findings(workspace, product_path, features)
    if not found.findings:
        return
    click.echo()
    click.secho(
        f"  WARNING  {product} would deploy {len(found.findings)} image(s) that "
        "can be different bytes on every pull, so this release is not "
        "reproducible.",
        fg="yellow",
    )
    for owner in found.owners:
        click.secho(f"    {owner}", fg="yellow", bold=True)
        for who, finding in found.findings:
            if who == owner:
                click.secho(f"      {finding}", fg="yellow")
    if any(owner != product for owner in found.owners):
        click.echo(
            "  A newer release of a feature may already pin them. See what there is\n"
            "  with splent feature:outdated and take it with splent product:upgrade."
        )
    if product in found.owners:
        click.echo(
            "  The product's own ones are pinned in its docker/ compose file, by\n"
            "  version and digest (name:1.2.3@sha256:...)."
        )
    click.echo()


def write_release_artifacts(
    workspace: str, product: str, product_path: str, publishes_image: bool = True
) -> None:
    """Rewrite the deploy bundle and the pins for the version being released,
    and stage them, so the release commit carries them."""
    from splent_cli.utils.feature_utils import read_features_from_data
    from splent_cli.utils.io_utils import load_toml

    data = load_toml(os.path.join(product_path, "pyproject.toml"))
    bundle = write_deploy_artifacts(
        workspace,
        product,
        read_features_from_data(data, "prod"),
        # The release about to publish the first image has no tag yet.
        publishes_image=publishes_image,
    )
    if publishes_image:
        # Resolved afresh for every release, so each one picks up the
        # third-party fixes PyPI has, and committed, so a rebuild of the tag
        # installs exactly what the release did.
        require_docker()
        click.echo("  lock     resolving the third-party packages...")
        try:
            pinned = resolve_lock(
                product, workspace, os.path.join(product_path, "docker")
            )
        except subprocess.CalledProcessError:
            click.secho(
                "  error: the image's build stage did not build, so the "
                "third-party packages could not be pinned. Nothing was "
                "committed; the version bump in pyproject.toml is still to "
                "undo or to release again.",
                fg="red",
            )
            raise SystemExit(1)
        click.echo(
            f"  lock     {pinned} third-party package(s) pinned in docker/{LOCK_FILE}"
        )
    git(product_path, "add", "--", *bundle.paths, check=True)


def release_docker_image(product: str, version: str, docker_dir: str, targets):
    """Build the production image once and push it to every registry.

    Public because release:resume has to be able to finish this channel too:
    the image is pushed last, after the forge and PyPI are already
    irreversible.

    The image is the one product:build makes, docker/Dockerfile.<product>.prod
    built with the product's repository as its only context, so what a
    registry serves is what a clone of the release tag builds.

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
            failure = _login_failure(target, docker_env)
            if failure is None:
                usable.append(target)
                continue
            if target.mirror:
                click.secho(
                    f"  docker   the {target.label} mirror is left out, its login "
                    f"failed. {failure}",
                    fg="yellow",
                )
                continue
            user_env, secret_env = target.credential_names()
            click.secho(
                f"  error: could not log into {target.label}. {failure}\n"
                f"  If it refused the credentials, check {user_env} and {secret_env}.",
                fg="red",
            )
            raise SystemExit(1)

        refs = [ref for target in usable for ref in target.refs]
        click.echo("  docker   building image...")
        try:
            # From what the release committed, exported from HEAD: the
            # model and the pins were written before the commit, and nothing
            # git does not track reaches the image.
            build_production_image(
                product,
                str(context.workspace()),
                docker_dir,
                refs,
                stage_model=False,
                committed=True,
            )
        except subprocess.CalledProcessError:
            click.secho("  error: Docker image build failed.", fg="red")
            raise SystemExit(1)

        for target in usable:
            click.echo(f"  docker   pushing to {target.label}...")
            pushed = all(
                run(["docker", "push", ref], env=docker_env, check=False).returncode
                == 0
                for ref in target.refs
            )
            if not pushed:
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
    "--skip-ui-audit",
    is_flag=True,
    help="Leave out the UI audit of the pre-release tests; lint and every test "
    "still run.",
)
@click.option(
    "--no-pypi",
    is_flag=True,
    help="Publish to the git forge only. The product will NOT exist on PyPI for this version.",
)
@no_forge_option(
    "Publish to PyPI only. Nothing at all is pushed to the git forge for this version."
)
@click.option(
    "--no-docker",
    is_flag=True,
    help="Do not build or push the Docker image for this version.",
)
@click.option(
    "--no-mirror",
    is_flag=True,
    help="Do not publish to [tool.splent.release.source_mirror] now, for when it "
    "is down. splent release:resume does it later.",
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
def product_release(
    version,
    product,
    skip_checks,
    skip_ui_audit,
    no_pypi,
    no_forge,
    no_docker,
    no_mirror,
    allow_unfinished,
    wait,
):
    product = product or context.active_app()
    if not product:
        click.secho("  error: no product specified and SPLENT_APP not set", fg="red")
        raise SystemExit(1)
    # --product may name the product or its folder; the folder holds it, the
    # name is what its releases are called (hub_app, in hub/).
    found = find_product(context.workspace(), product)
    if found is not None:
        product = found.folder
    name = found.name if found is not None else product

    product_path = str(context.workspace() / product)
    docker_dir = os.path.join(product_path, "docker")

    if not os.path.isfile(os.path.join(product_path, "pyproject.toml")):
        click.secho(f"  error: pyproject.toml not found in {product}", fg="red")
        raise SystemExit(1)

    if release_workspace.in_development_mode(product_path):
        raise SystemExit(
            release_workspace.run_from_head(
                product, product_path, str(context.workspace()), sys.argv[1:]
            )
        )

    _guard_all_features_pinned(product_path)
    _guard_deployable(str(context.workspace()), product, product_path)
    _refuse_a_mirror_as_origin(product_path)
    _refuse_a_copy_that_deploys_the_original(product_path)
    mirror = None if no_mirror else _declared_source_mirror(product_path)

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
        name,
        product_path,
        version,
        kind="product",
        require_docker=release_gate.DOCKER in channels,
        skip_checks=skip_checks,
        skip_ui_audit=skip_ui_audit,
        channels=channels,
        resume_target=resume_target,
        allow_unfinished=allow_unfinished,
        image_targets=release_targets(product, version, product_path, org)
        if release_gate.DOCKER in channels
        else None,
        pre_commit_hook=lambda _path, _ver: write_release_artifacts(
            str(context.workspace()),
            product,
            product_path,
            publishes_image=release_gate.DOCKER in channels,
        ),
        post_pypi_hook=_docker_hook,
        wait=wait,
        source_mirror=mirror,
    )


def _declared_source_mirror(product_path: str):
    try:
        return source_mirror.declared(os.path.join(product_path, "pyproject.toml"))
    except source_mirror.MirrorDeclarationError as e:
        click.secho(f"  error: {e}", fg="red")
        raise SystemExit(1)


cli_command = product_release
