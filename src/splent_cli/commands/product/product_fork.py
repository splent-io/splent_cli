import os

import click

from splent_cli.services import context, forking, remote
from splent_cli.utils import toml_edit
from splent_cli.utils.feature_utils import split_ref
from splent_cli.utils.git import git
from splent_cli.utils.io_utils import (
    atomic_write,
    give_tree_to_its_owner,
    load_toml,
)
from splent_cli.utils.refs import unpinned

UPSTREAM = "upstream"


@click.command(
    "product:fork",
    short_help="Fork a product on the forge and clone it, with images of its own.",
)
@click.argument("product", required=True)
@click.option(
    "--as",
    "folder",
    default=None,
    help="Folder of the workspace to clone it into (default: the product's name).",
)
def product_fork(product, folder):
    """Fork [<host>/][<namespace>/]<product> into your account and clone the fork.

    \b
    Without a namespace the product comes from SPLENT_DEFAULT_ORG (splent-io).
      splent product:fork innosoft_app
      splent product:fork github.com/some-lab/their_app --as their_fork

    \b
    The clone has the whole history and two remotes:
      origin    your fork, where you push and release
      upstream  the original, to bring its changes in

    The deployment files of the fork name the images of the fork, so a
    server set up from it follows your releases and never the original's.
    A repository the original's releases also publish to
    ([tool.splent.release.source_mirror]) is taken out of the fork. Both
    changes are left uncommitted for you to review.
    """
    try:
        local = unpinned(split_ref(product, note=True)[1])
    except remote.BadReference as exc:
        raise click.ClickException(str(exc)) from exc
    owner, _, name = local.rpartition("/")
    owner = owner or os.getenv("SPLENT_DEFAULT_ORG", "splent-io")

    workspace = context.workspace()
    folder = folder or name
    if "/" in folder or "\\" in folder or folder in (".", ".."):
        raise click.ClickException("--as takes the name of a folder, not a path.")
    target = workspace / folder
    if target.exists():
        raise click.ClickException(
            f"{folder} is already in the workspace. Give another name with --as."
        )

    upstream = remote.lookup(owner, name)
    fork = forking.fork(upstream)

    outcome, _url, stderr = fork.clone(str(target), depth=None)
    if outcome != remote.CLONE_SUCCESS:
        raise click.ClickException(
            f"The fork is at {fork.web_url} but it could not be cloned: "
            f"{remote.redact(stderr).strip()}"
        )
    git(str(target), "remote", "add", UPSTREAM, upstream.https_url)

    changed = own_releases(str(target), upstream, fork)
    give_tree_to_its_owner(str(target), owner_of=str(workspace))

    click.echo()
    click.secho(f"✅ {folder} is your fork of {upstream.path}.", fg="green")
    for line in changed:
        click.echo(f"   {line}")
    click.echo()
    click.echo("Next steps")
    click.echo(f"   splent product:select {folder}")
    click.echo("   splent product:resolve")
    click.echo("   splent product:derive --dev")
    click.echo()
    click.echo("To bring in what changes in the original")
    click.echo(f"   git fetch {UPSTREAM} && git merge {UPSTREAM}/main")


def own_releases(
    product_dir: str, upstream: remote.Repository, fork: remote.Repository
) -> list[str]:
    """Point the product's deployment at the images of FORK, and stop its
    releases from reaching the original's mirror. Returns what changed."""
    changed = []
    old = f"{upstream.account.registry_host}/{upstream.namespace.lower()}/"
    new = f"{fork.account.registry_host}/{fork.namespace.lower()}/"
    pyproject = os.path.join(product_dir, "pyproject.toml")
    data = load_toml(pyproject, what="pyproject.toml")
    package = (data.get("project") or {}).get("name") or upstream.name

    deploy = os.path.join(product_dir, "deploy")
    for name in ("docker-compose.yml", ".env.example", "README.md"):
        path = os.path.join(deploy, name)
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        if f"{old}{package}:" in text:
            atomic_write(path, text.replace(f"{old}{package}:", f"{new}{package}:"))
            changed.append(f"deploy/{name} uses {new}{package}")

    release = data.get("tool", {}).get("splent", {}).get("release") or {}
    if "source_mirror" in release:
        del release["source_mirror"]
        toml_edit.write_toml(pyproject, data)
        changed.append("[tool.splent.release.source_mirror] removed")
    return changed


cli_command = product_fork
