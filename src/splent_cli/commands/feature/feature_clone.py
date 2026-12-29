import os
import re
import shutil
import click
from splent_cli.services import context, remote
from splent_cli.services.remote import CLONE_REF_NOT_FOUND, CLONE_SUCCESS
from splent_cli.utils.cache_utils import make_feature_readonly
from splent_cli.utils.feature_utils import normalize_namespace, split_ref
from splent_cli.utils.proc import require_tool
from splent_cli.utils.cache_utils import features_cache


DEFAULT_NAMESPACE = os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io")


# =====================================================================
# UTILS
# =====================================================================


def _parse_full_name(full_name: str):
    """
    full_name = [<host>/]<namespace>/<repo>[@version]

    A host in front names the forge the feature comes from; it is noted for
    the clone and left out of the answer, since the cache is keyed without it.
    """
    try:
        full_name = split_ref(full_name, note=True)[1]
    except remote.BadReference as exc:
        raise SystemExit(f"❌ Invalid reference. {exc}")
    if "/" not in full_name:
        raise SystemExit("❌ Invalid format. Use <namespace>/<repo>[@version]")

    namespace, rest = full_name.split("/", 1)

    if "@" in rest:
        repo, version = rest.split("@", 1)
    else:
        repo = rest
        version = None

    return namespace, repo, version


def _validate_identifier_part(value: str, label: str):
    if not re.fullmatch(r"[a-zA-Z0-9_\-\.]+", value):
        raise SystemExit(
            f"❌ Invalid {label}: '{value}'. Only letters, digits, - _ . allowed."
        )


# =====================================================================
# MAIN
# =====================================================================


@click.command(
    "feature:clone",
    short_help="Clone a feature into the local cache.",
    help="Clone a feature into the local cache namespace.",
)
@click.argument("full_name", required=True)
def feature_clone(full_name, allow_default_branch=True):
    """
    Clone [<host>/]<namespace>/<repo> into:
      .splent_cache/features/<namespace>/<repo>@<version>

    - If version is omitted, fetches the latest tag or 'main'.
    """
    # ``allow_default_branch`` is not a CLI option. A caller that needs the
    # exact version (feature:attach, which is about to pin it) passes False
    # through the callback, and then a missing tag answers CLONE_REF_NOT_FOUND
    # instead of a checkout of the default branch filed under that tag's name.
    # The command returns CLONE_SUCCESS otherwise; click ignores the value.

    namespace, repo, version = _parse_full_name(full_name)

    _validate_identifier_part(namespace, "namespace")
    _validate_identifier_part(repo, "repo")
    if version:
        _validate_identifier_part(version, "version")

    if not version:
        click.echo(
            f"🔍 No version provided → fetching latest tag for {namespace}/{repo}..."
        )
        version = remote.lookup(namespace, repo).latest()
        if not version:
            click.secho(
                f"❌ Could not fetch tags for {namespace}/{repo}. Is the repo reachable and does it have tags?",
                fg="red",
            )
            raise SystemExit(1)

    # Local destination
    namespace_safe = normalize_namespace(namespace)
    workspace = str(context.workspace())
    cache_dir = str(features_cache(workspace, namespace_safe))
    os.makedirs(cache_dir, exist_ok=True)

    local_path = os.path.join(cache_dir, f"{repo}@{version}")

    if os.path.exists(local_path):
        click.secho(f"⚠️ Folder already exists: {local_path}", fg="yellow")
        return CLONE_SUCCESS

    # Fail early with an actionable message if git is missing, instead of
    # surfacing a raw FileNotFoundError traceback.
    require_tool(
        "git",
        "Install Git from https://git-scm.com/downloads and make sure it is on your PATH.",
    )

    click.secho(f"⬇️ Cloning {namespace}/{repo}@{version}", fg="cyan")

    # SSH first, then HTTPS with the host's token if set. The transport is
    # decided per repo from the real clone result, so a working SSH key that
    # cannot read THIS repo does not block the HTTPS path.
    repository = remote.lookup(namespace, repo)
    outcome, used_url, stderr = repository.clone(local_path, rev=version)

    # A genuinely missing tag/branch is the ONLY case where falling back to the
    # default branch is correct (the repo itself was reachable).
    if outcome == CLONE_REF_NOT_FOUND:
        if not allow_default_branch:
            # git_url.clone removed the partial checkout; make sure nothing
            # named after a version that does not exist is left in the cache.
            shutil.rmtree(local_path, ignore_errors=True)
            return CLONE_REF_NOT_FOUND
        click.secho(
            f"⚠️ Version '{version}' not found. Cloning default branch instead.",
            fg="yellow",
        )
        outcome, used_url, stderr = repository.clone(local_path, rev=None)

    if outcome != CLONE_SUCCESS:
        shutil.rmtree(local_path, ignore_errors=True)
        click.secho(
            f"❌ Repository '{namespace}/{repo}' not found or not accessible "
            "(tried SSH and HTTPS).",
            fg="red",
        )
        click.secho(
            "Check your network, that the repo exists, and that you have read "
            "access: an SSH key authorised for the repo, or a "
            f"{repository.account.token_var} with read scope "
            "in your .env.",
            fg="red",
        )
        if stderr:
            click.secho(stderr, fg="red")
        raise SystemExit(1)

    # Lock files as read-only to prevent accidental edits on pinned features
    make_feature_readonly(local_path)

    click.secho(
        f"✅ Feature '{namespace}/{repo}@{version}' cloned successfully ({used_url}).",
        fg="green",
    )
    click.secho(f"🔒 Cached (read-only) at: {local_path}", fg="blue")
    return CLONE_SUCCESS
