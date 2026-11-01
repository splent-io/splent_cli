"""
release:resume — Finish a release that reached one channel and not the other.

A gate lowers the odds of a mid-flight failure, it does not remove them. When a
channel refuses after another one has accepted, the version is stuck: re-running
feature:release would BUMP THE VERSION AGAIN and burn a number while leaving the
broken one behind. That is exactly how several features reached v0.2.1 without
ever reaching PyPI.

This command is the other path. It never bumps. It reads the version that is
already committed, asks each channel what is actually missing, and publishes
only that.

Two rules make it usable in the state it exists for, which is a workspace where
something is already wrong:

  * a channel that is blocked never stops a channel that is not. If GitHub is
    401 and PyPI is the only thing missing, the PyPI half runs
  * it never moves the operator's checkout. When the tag is not at HEAD the
    package is built from a temporary worktree of the tag

and two more keep what it publishes equal to what the tag says:

  * the release branch on origin only ever receives the commit the tag describes, as a
    fast-forward. A divergence leaves the forge half stuck, never a tag on a
    commit no remote branch contains
  * nothing is built from uncommitted changes, and the Docker image, whose
    context is the product's checkout and not a worktree of the tag, is built
    only while HEAD is at the tag
"""

import contextlib
import os
import shutil
import subprocess
import sys
import tempfile

import click

from splent_cli.services import (
    context,
    release,
    release_gate,
    release_workspace,
    source_mirror,
)
from splent_cli.utils import forge
from splent_cli.utils.git_url import _non_interactive_env


# ── Target resolution ─────────────────────────────────────────────────


def resolve_target(target: str, workspace: str) -> tuple[str, str, str]:
    """Map a target name to (path, label, kind).

    Accepts ``cli``, ``framework``, ``product`` (the selected product),
    ``product:<name>`` (a product directory of the workspace), or a feature
    reference such as ``splent_feature_auth`` / ``splent-io/splent_feature_auth``.
    For a feature the label is ``namespace/name``, which is what the snapshot
    step needs.
    """
    alias = target.strip().lower()

    if alias in ("cli", "splent_cli"):
        return os.path.join(workspace, "splent_cli"), "splent_cli", "cli"
    if alias in ("framework", "splent_framework"):
        return (
            os.path.join(workspace, "splent_framework"),
            "splent_framework",
            "framework",
        )
    if alias == "product":
        product = context.require_app()
        return os.path.join(workspace, product), product, "product"
    if alias.startswith("product:"):
        product = target.strip().split(":", 1)[1].strip()
        return _named_product_path(product, workspace), product, "product"

    from splent_cli.commands.feature.feature_release import resolve_feature_path

    path, namespace, feature_name = resolve_feature_path(target, workspace)
    return path, f"{namespace}/{feature_name}", "feature"


def _named_product_path(product: str, workspace: str) -> str:
    """The directory of the product *product* names, or exit.

    The name comes from a command line, so it must be a plain directory name
    right under the workspace whose pyproject declares a product. Anything else
    could publish some other repository under the product's name.
    """
    path = os.path.join(workspace, product)
    is_plain_name = (
        bool(product)
        and not product.startswith(".")
        and "/" not in product
        and "\\" not in product
        and os.sep not in product
    )
    try:
        entries = os.listdir(workspace)
    except OSError:
        entries = []
    if not (
        is_plain_name
        # The exact directory entry: on a case-insensitive filesystem 'MY_APP'
        # would open my_app and then name the Docker image after 'MY_APP'.
        and product in entries
        # Not an alias of another product, whose code would then be published
        # under this name.
        and not os.path.islink(path)
        and os.path.dirname(os.path.realpath(path)) == os.path.realpath(workspace)
        and _declares_a_product(os.path.join(path, "pyproject.toml"))
    ):
        click.secho(
            f"  error: 'product:{product}' does not name a product of this "
            f"workspace ({workspace}).",
            fg="red",
        )
        click.secho(
            "  Use the name of a product directory, the one 'splent product:list' "
            "shows.",
            fg="yellow",
        )
        raise SystemExit(1)
    return path


def _declares_a_product(pyproject: str) -> bool:
    """Whether *pyproject* is a product's, the one that lists features."""
    import tomllib

    from splent_cli.utils.feature_utils import FEATURE_LIST_KEYS

    try:
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return False
    splent = data.get("tool", {}).get("splent", {})
    return isinstance(splent, dict) and any(key in splent for key in FEATURE_LIST_KEYS)


def _git_out(path: str, args: list[str]) -> str | None:
    r = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def _is_ancestor(path: str, ancestor: str, descendant: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, descendant],
            cwd=path,
            capture_output=True,
        ).returncode
        == 0
    )


def plan_main_push(path: str, tag: str) -> tuple[str, str | None]:
    """How the release branch on origin comes to carry the commit *tag* describes.

    Returns ``(state, sha)``, where *sha* is the commit that is or will be
    tagged: the tag's commit when the tag exists locally, otherwise HEAD,
    because that is where the tag will be created. Never HEAD when a tag
    exists, since the operator may have committed more work since.

    ``contained``  origin already has it on the branch, nothing to push
    ``push``       pushing it is a fast-forward of that branch
    ``diverged``   it is neither, so no tag can be published on it
    ``unknown``    origin has no such branch to compare with, nothing is pushed
    ``timeout``    origin did not answer in time, so nothing can be compared
    """
    branch = release.release_branch(path)
    ref = (
        f"refs/tags/{tag}^{{commit}}" if release.local_tag_exists(path, tag) else "HEAD"
    )
    try:
        subprocess.run(
            ["git", "fetch", "origin", branch],
            cwd=path,
            capture_output=True,
            env=_non_interactive_env(),
            timeout=release.GIT_NETWORK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return "timeout", _git_out(path, ["rev-parse", "--verify", ref])
    sha = _git_out(path, ["rev-parse", "--verify", ref])
    remote = _git_out(path, ["rev-parse", "--verify", f"refs/remotes/origin/{branch}"])
    if not sha or not remote:
        return "unknown", sha
    if sha == remote or _is_ancestor(path, sha, remote):
        return "contained", sha
    if _is_ancestor(path, remote, sha):
        return "push", sha
    return "diverged", sha


def push_commit_to_main(path: str, sha: str) -> str | None:
    """Fast-forward the release branch on origin to *sha*. None on success, else the reason."""
    branch = release.release_branch(path)
    try:
        r = subprocess.run(
            ["git", "push", "origin", f"{sha}:refs/heads/{branch}"],
            cwd=path,
            capture_output=True,
            text=True,
            env=_non_interactive_env(),
            timeout=release.GIT_NETWORK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return (
            f"origin did not answer within {release.GIT_NETWORK_TIMEOUT // 60} minutes"
        )
    if r.returncode != 0:
        return (r.stderr or "").strip() or f"git push exited {r.returncode}"
    click.echo(f"  push     origin/{branch} updated to {sha[:12]}")
    return None


def _feature_snapshot_path(workspace: str, label: str, tag: str) -> str | None:
    """Where the read-only snapshot of a released feature version lives."""
    if "/" not in label:
        return None
    from splent_cli.utils.feature_utils import normalize_namespace

    namespace, feature_name = label.split("/", 1)
    return os.path.join(
        workspace,
        ".splent_cache",
        "features",
        normalize_namespace(namespace),
        f"{feature_name}@{tag}",
    )


@contextlib.contextmanager
def build_tree(path: str, tag: str):
    """Yield a directory holding exactly the source *tag* points at.

    When there is no such tag yet, or HEAD is already the tagged commit, that
    is the working tree itself. Otherwise a detached worktree of the tag is
    created in a temporary directory and removed afterwards, so the operator's
    checkout is never moved. In a SPLENT workspace a feature directory is
    symlinked into the running product, and checking out a tag there would
    silently change what the product serves.
    """
    if not release.local_tag_exists(path, tag) or release.head_is_at_tag(path, tag):
        yield path
        return

    tmp = tempfile.mkdtemp(prefix="splent-resume-")
    worktree = os.path.join(tmp, "src")
    r = subprocess.run(
        ["git", "worktree", "add", "--detach", worktree, tag],
        cwd=path,
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        click.secho(
            f"  error: could not check out {tag} to build it: {r.stderr.strip()}",
            fg="red",
        )
        raise SystemExit(1)
    click.secho(
        f"  build    from a temporary worktree of {tag}, this checkout is untouched",
        fg="bright_black",
    )
    try:
        yield worktree
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", worktree],
            cwd=path,
            capture_output=True,
        )
        shutil.rmtree(tmp, ignore_errors=True)


# ── Command ───────────────────────────────────────────────────────────


@click.command(
    "release:resume",
    short_help="Finish an interrupted release without bumping the version.",
)
@click.argument("target")
@click.option(
    "--yes",
    "assume_yes",
    is_flag=True,
    help="Do not ask for confirmation before publishing what is missing.",
)
@click.option(
    "--no-pypi",
    is_flag=True,
    help="Do not touch PyPI, even if something is missing there.",
)
@release.no_forge_option(
    "Do not touch the git forge, even if something is missing there."
)
@click.option(
    "--no-docker",
    is_flag=True,
    help="Products only. Do not build or push the Docker image.",
)
@click.option(
    "--wait",
    "wait",
    is_flag=True,
    help="If PyPI's new-project limit is spent, wait for it however long it takes.",
)
def release_resume(target, assume_yes, no_pypi, no_forge, no_github, no_docker, wait):
    """Publish the parts of the current version that never made it out.

    \b
    Examples:
        splent release:resume splent_feature_team
        splent release:resume splent_feature_team --no-forge
        splent release:resume splent_feature_team --wait
        splent release:resume cli
        splent release:resume product
        splent release:resume product:my_app --no-docker
    """
    no_forge = release.no_forge_requested(no_forge, no_github)
    workspace = str(context.workspace())
    path, label, kind = resolve_target(target, workspace)
    if kind == "product" and release_workspace.in_development_mode(path):
        raise SystemExit(
            release_workspace.run_from_head(
                os.path.basename(path), path, workspace, sys.argv[1:]
            )
        )

    # What the hints this run prints tell the operator to run next. A withheld
    # image stays withheld.
    hint_target = f"{target} --no-docker" if no_docker else target

    pyproject = os.path.join(path, "pyproject.toml")
    if not os.path.isfile(pyproject):
        click.secho(f"  error: pyproject.toml not found in {path}", fg="red")
        raise SystemExit(1)

    version = release.read_project_version(pyproject)
    if not version:
        click.secho(f"  error: no [project].version in {pyproject}", fg="red")
        raise SystemExit(1)

    normalized = version.lstrip("v")
    tag = f"v{normalized}"
    repo = release.get_repo_from_path(path)
    package = release.read_project_name(pyproject) or repo.split("/")[-1]
    channels = release.resolve_channels(
        path,
        no_forge=no_forge,
        no_pypi=no_pypi,
        extra=_extra_channels(kind, no_docker=no_docker),
    )
    if not channels:
        click.secho(
            "  error: every channel is turned off, nothing to resume.", fg="red"
        )
        raise SystemExit(1)

    image_targets = (
        _image_targets(label, normalized, path, repo)
        if release_gate.DOCKER in channels
        else None
    )

    click.echo()
    click.secho(f"  Resuming {label} {tag}", bold=True)
    click.secho(
        "  The version is read from pyproject.toml and is never bumped here.",
        fg="bright_black",
    )

    local_tag = release.local_tag_exists(path, tag)
    if not local_tag and not release.git_is_clean(path):
        click.echo()
        click.secho("  error: the working tree has uncommitted changes.", fg="red")
        click.secho(
            f"  There is no {tag} yet, so the tag would be created at HEAD and the "
            "package built from this tree. Commit or stash first.",
            fg="yellow",
        )
        raise SystemExit(1)

    # ── What does each channel say is missing ─────────────────────────
    report = release_gate.run_gate(
        repo=repo,
        package=package,
        version=normalized,
        channels=channels,
        resume=True,
        image_targets=image_targets,
    )
    release_gate.render(report)

    gh = report.forge
    pypi = report.pypi
    docker = report.docker

    usable = [st for st in report.statuses if st.ok]
    if not usable:
        click.echo()
        click.secho(
            "  error: no channel can be reached, so nothing can be finished.",
            fg="red",
            bold=True,
        )
        release_gate.refuse(report, resume_target=hint_target)

    # A blocked channel is reported and skipped, never allowed to stop a channel
    # that is fine. The command exists to repair a workspace where something is
    # already broken; refusing to do the reachable half is how 13 features
    # became unrecoverable behind one unrelated token.
    stuck = [st for st in report.statuses if st.blocked]

    push_tag = bool(gh and gh.ok and not gh.tag_exists)
    make_release = bool(gh and gh.ok and not gh.already_published)
    upload = bool(pypi and pypi.ok and not pypi.already_published)
    push_image = bool(docker and docker.ok and not docker.already_published)

    # A tag must describe a commit the remote branch has. Only that commit is
    # ever pushed to main, never HEAD past it, and only as a fast-forward.
    main_sha = None
    if push_tag:
        main_state, main_sha = plan_main_push(path, tag)
        if main_state in ("diverged", "timeout"):
            push_tag = make_release = False
            main_sha = None
            summary = (
                f"origin/{release.release_branch(path)} and the commit {tag} describes have diverged, so "
                "the tag was not pushed"
                if main_state == "diverged"
                else "origin did not answer 'git fetch' within "
                f"{release.GIT_NETWORK_TIMEOUT // 60} minutes, so the tag was "
                "not pushed"
            )
            hint = (
                "Publishing the tag would put a version on no branch. "
                "Reconcile main yourself, then run "
                f"'splent release:resume {hint_target}' again."
                if main_state == "diverged"
                else f"Run 'splent release:resume {hint_target}' again once the "
                "forge answers."
            )
            stuck.append(
                release_gate.ChannelStatus(
                    release_gate.FORGE, summary=summary, hints=[hint]
                )
            )
            if not local_tag:
                # The tag would have been created at HEAD. Once main is
                # reconciled it will describe another commit, so a package or
                # an image built from HEAD now would never match it.
                _withhold_builds(
                    stuck,
                    upload=upload,
                    push_image=push_image,
                    summary=f"not built, there is no {tag} to build it from",
                    hint=f"Nothing is built before {tag} exists. Reconcile "
                    f"main, then run 'splent release:resume {hint_target}' again.",
                )
                upload = push_image = False
        elif main_state != "push":
            main_sha = None

    # The forge has the tag and this checkout does not, so no tag will be
    # created at HEAD either: a package or an image built here now could be
    # any commit. The forge half does not need the tag here and still runs.
    if not local_tag and gh and gh.ok and gh.tag_exists:
        _withhold_builds(
            stuck,
            upload=upload,
            push_image=push_image,
            summary=f"not built, {tag} is on the forge but not in this checkout",
            hint=f"Run 'git fetch origin tag {tag}', then "
            f"'splent release:resume {hint_target}' again.",
        )
        upload = push_image = False

    # The package and the image must be what the tag says. With no tag here
    # that is still building anything, the tag will be created at HEAD, and the
    # clean tree was required above.
    at_tag = not local_tag or release.head_is_at_tag(path, tag)
    clean = not local_tag or release.git_is_clean(path)
    if upload and at_tag and not clean:
        click.echo()
        click.secho("  error: the working tree has uncommitted changes.", fg="red")
        click.secho(
            f"  {tag} is at HEAD, so the package would be built from this tree "
            f"and would not match {tag}. Commit or stash first.",
            fg="yellow",
        )
        raise SystemExit(1)
    if push_image and not (at_tag and clean):
        # The image context is the product's checkout, so it cannot come from
        # a worktree of the tag the way the package does.
        push_image = False
        reason = (
            f"HEAD is not at {tag}"
            if not at_tag
            else "the working tree has uncommitted changes"
        )
        stuck.append(
            release_gate.ChannelStatus(
                release_gate.DOCKER,
                summary=f"not built, {reason}",
                hints=[
                    "The image is built from the product's checkout, not from "
                    f"the tag, so it is only built while HEAD is at {tag} and "
                    "the tree is clean.",
                    f"Check out {tag} with nothing uncommitted, run "
                    f"'splent release:resume {hint_target}' again, then switch "
                    "back.",
                ],
            )
        )

    # A feature release also produces a read-only snapshot in the cache. When
    # the original run died before that, the version is unusable locally even
    # once it is published, so finishing the job includes creating it.
    # The snapshot is a clone of the tag from GitHub, so it can only be created
    # once the tag is actually there.
    tag_on_remote = bool(gh and gh.ok and (gh.tag_exists or push_tag))
    snapshot_path = (
        _feature_snapshot_path(workspace, label, tag)
        if kind == "feature" and tag_on_remote
        else None
    )
    make_snapshot = bool(snapshot_path and not os.path.isdir(snapshot_path))

    steps = []
    if main_sha:
        steps.append(
            f"push {main_sha[:12]} to origin/{release.release_branch(path)}, the commit {tag} describes"
        )
    if upload:
        steps.append(f"build and upload {package} {normalized} to PyPI")
    if push_tag:
        steps.append(f"push the tag {tag} to origin")
    if make_release:
        steps.append(f"create the release for {tag} on the forge")
    if push_image:
        refs = ", ".join(f"{t.repository}:{normalized}" for t in image_targets or [])
        steps.append(f"build and push the Docker image {refs}")
    if make_snapshot:
        steps.append(f"create the local snapshot for {tag}")

    # The product's official repository, once the forge has what it copies.
    mirror = None
    if kind == "product" and release_gate.FORGE in channels:
        try:
            mirror = source_mirror.declared(pyproject)
            if mirror:
                mirror_steps = source_mirror.missing(mirror, path, tag)
                steps.extend(mirror_steps)
                mirror = mirror if mirror_steps else None
        except source_mirror.MirrorDeclarationError as e:
            click.secho(f"  error: {e}", fg="red")
            raise SystemExit(1)
        except source_mirror.MirrorUnreachable as e:
            stuck.append(
                release_gate.ChannelStatus(
                    source_mirror.CHANNEL,
                    summary=f"could not ask {mirror.web_url} what it has ({e})",
                )
            )
            mirror = None

    click.echo()
    if not steps:
        if stuck:
            _report_stuck(stuck, label, tag)
            raise SystemExit(1)
        click.secho(
            f"  {label} {tag} is already complete on every channel it publishes to. "
            "Nothing to do.",
            fg="green",
        )
        click.echo()
        return

    click.secho("  Missing", bold=True)
    for step in steps:
        click.echo(f"    - {step}")
    if stuck:
        click.echo()
        click.secho(
            "  Cannot be finished in this run",
            fg="yellow",
            bold=True,
        )
        for st in stuck:
            click.secho(f"    {st.label:<9}{st.summary}", fg="yellow")
    click.echo()

    if not assume_yes:
        click.confirm("  Publish what is missing?", default=True, abort=True)

    failures: list[str] = []

    new_project = bool(upload and pypi.new_project)
    if new_project:
        # Before the build and before anything is pushed: creating the project
        # is the rate-limited step, and a stop here changes nothing.
        from splent_cli.services import pypi_quota

        pypi_quota.ensure_can_create(
            package,
            force_wait=wait,
            advice="Nothing was uploaded or pushed by this run. Finish it "
            "after that time with",
            command=f"splent release:resume {hint_target}",
        )

    # main goes first. With no tag here the tag is still to be created at HEAD,
    # and if main refuses HEAD it may never be: nothing is built from it then.
    if main_sha:
        failure = push_commit_to_main(path, main_sha)
        if failure:
            push_tag = make_release = make_snapshot = False
            stuck.append(
                release_gate.ChannelStatus(
                    release_gate.FORGE,
                    summary=f"could not push {main_sha[:12]} to origin/{release.release_branch(path)}, {failure}",
                    hints=[
                        f"Fix the push to origin/{release.release_branch(path)}, then run "
                        f"'splent release:resume {hint_target}' again.",
                    ],
                )
            )
            if not local_tag:
                _withhold_builds(
                    stuck,
                    upload=upload,
                    push_image=push_image,
                    summary=f"not built, there is no {tag} to build it from",
                    hint=f"Nothing is built before {tag} exists. Fix the push "
                    f"to origin/{release.release_branch(path)}, then run 'splent release:resume "
                    f"{hint_target}' again.",
                )
                upload = push_image = False

    if upload:
        from splent_cli.commands.clear.clear_build import clean_build_artifacts

        with build_tree(path, tag) as source:
            clean_build_artifacts(source, quiet=True)
            release.build_and_upload_pypi(
                source,
                resume_target=hint_target,
                # Whether a failure leaves the channels diverged depends on the
                # tag already being on the forge, which is unknown with the
                # forge off or unreachable.
                diverged=bool(gh.tag_exists) if gh and gh.ok else None,
                package=package,
                new_project=new_project,
                wait=wait,
            )

    if push_tag:
        if not release.local_tag_exists(path, tag):
            release.create_and_push_tag(path, tag)
        else:
            try:
                subprocess.run(
                    ["git", "push", "origin", tag],
                    cwd=path,
                    check=True,
                    capture_output=True,
                    env=_non_interactive_env(),
                    timeout=release.GIT_NETWORK_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                click.secho(
                    f"  error: could not push {tag}, origin did not answer within "
                    f"{release.GIT_NETWORK_TIMEOUT // 60} minutes.",
                    fg="red",
                )
                raise SystemExit(1)
            except subprocess.CalledProcessError as e:
                stderr = (
                    e.stderr.decode()
                    if isinstance(e.stderr, bytes)
                    else (e.stderr or "")
                )
                click.secho(
                    f"  error: could not push {tag}, {stderr.strip()}", fg="red"
                )
                raise SystemExit(1)
            click.echo(f"  tag      {tag} pushed to origin")

    if make_release:
        failure = release.create_github_release(
            repo,
            tag,
            forge.token(),
            on_pypi=_declares_pypi(pyproject),
            resume_target=hint_target,
            fatal=False,
            package=package,
        )
        if failure:
            failures.append(f"the release for {tag} on the forge ({failure})")

    if mirror:
        failure = source_mirror.publish(mirror, path, tag)
        if failure:
            failures.append(f"{tag} on {mirror.web_url} ({failure})")

    if push_image:
        from splent_cli.commands.product.product_release import release_docker_image

        product = label.split("/")[-1]
        release_docker_image(
            product, normalized, os.path.join(path, "docker"), image_targets
        )

    if make_snapshot:
        from splent_cli.commands.feature.feature_release import (
            create_versioned_snapshot,
        )

        namespace, feature_name = label.split("/", 1)
        create_versioned_snapshot(namespace, feature_name, tag, workspace, repo=repo)

    click.echo()
    if failures or stuck:
        if failures:
            click.secho(
                "  error: " + " and ".join(failures) + " could not be created.",
                fg="red",
                bold=True,
            )
        if stuck:
            _report_stuck(stuck, label, tag)
        click.secho("  Run this command again once that is fixed.", fg="yellow")
        click.echo()
        raise SystemExit(1)

    # Same reason feature:release asks: the index the marketplace serves lives
    # in another repository and does not hear about this one. A version that
    # was finished here rather than in one go is still a new version, and
    # leaving it out meant the marketplace kept showing the previous one until
    # the next scheduled build.
    from splent_cli.services import index_refresh

    index_refresh.request_rebuild()

    click.secho(
        f"  {label} {tag} is now published on {', '.join(channels)}.", fg="green"
    )
    click.secho("  Confirm the whole workspace with", fg="bright_black")
    click.echo("    splent check:releases")
    click.echo()


def _report_stuck(stuck, label: str, tag: str) -> None:
    names = ", ".join(st.label for st in stuck)
    click.secho(f"  {label} {tag} is still incomplete on {names}.", fg="red", bold=True)
    for st in stuck:
        click.secho(f"    {st.label:<9}{st.summary}", fg="red")
        for hint in st.hints:
            click.secho(f"             {hint}", fg="bright_black")


def _withhold_builds(stuck, *, upload: bool, push_image: bool, summary, hint):
    """Report the package and the image as stuck, for those this run wanted."""
    for channel, wanted in (
        (release_gate.PYPI, upload),
        (release_gate.DOCKER, push_image),
    ):
        if wanted:
            stuck.append(
                release_gate.ChannelStatus(channel, summary=summary, hints=[hint])
            )


def _extra_channels(kind: str, *, no_docker: bool = False):
    """A product also publishes a Docker image, so resuming has to cover it."""
    return (release_gate.DOCKER,) if kind == "product" and not no_docker else ()


def _declares_pypi(pyproject: str) -> bool:
    """Whether the package publishes to PyPI, by its own declaration.

    The forge release body is permanent and says whether the version is on
    PyPI on purpose. A resume run with --no-pypi is usually a pause (a 429,
    say), not a decision about the version, so the body follows what
    [tool.splent.release] declares and the version stays unfinished until the
    upload is done.
    """
    channels = release_gate.declared_channels(pyproject)
    return release_gate.PYPI in {release_gate.canonical_channel(c) for c in channels}


def _image_targets(label: str, version: str, path: str, repo: str):
    """The registries the product's image goes to, as product:release names them."""
    from splent_cli.commands.product.product_release import release_targets

    return release_targets(label.split("/")[-1], version, path, repo.split("/")[0])


cli_command = release_resume
