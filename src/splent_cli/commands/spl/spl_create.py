import os
import re

import click

from splent_cli.services import context, spl_store

#: The name is the directory, the metadata.toml value and the model's root
#: feature, so it has to be all three. Same rule as product:create.
SPL_NAME_RE = re.compile(r"[a-z_][a-z0-9_]*")

#: Words UVL reads as structure, never as a feature name.
UVL_KEYWORDS = {
    "namespace",
    "features",
    "imports",
    "include",
    "constraints",
    "as",
    "mandatory",
    "optional",
    "alternative",
    "or",
    "cardinality",
    "true",
    "false",
}


@click.command(
    "spl:create",
    short_help="Start a new SPL model in its own workspace directory.",
)
@click.argument("name")
@context.requires_detached
def spl_create(name):
    """Scaffold a new Software Product Line at splent_spl_<name>/.

    The model lives at the workspace root next to splent_feature_<name>/
    directories, because it is authored the same way they are: it is yours, it
    can be its own git repository, and it is the source of truth until you
    publish it.

    A brand new model has no DOI. Everything keeps working without one, and
    spl:publish fills it in the first time you push the model out.
    """
    if not SPL_NAME_RE.fullmatch(name) or name in UVL_KEYWORDS:
        click.secho(
            f"  '{name}' is not a valid SPL name. Use lowercase letters, digits "
            "and underscores, starting with a letter or underscore, for "
            "example cms_spl.",
            fg="red",
        )
        raise SystemExit(1)

    workspace = str(context.workspace())
    spl_dir = spl_store.working_copy_candidates(workspace, name)[0]

    existing = spl_store.working_copy(workspace, name)
    if existing is not None:
        click.secho(f"  SPL '{name}' already exists at {existing}", fg="red")
        raise SystemExit(1)

    # A working copy wins over the cache for every product of the line, so an
    # empty one here would leave all of them with nothing but the root.
    published = spl_store.read_pin(workspace, name).doi
    if published:
        click.secho(f"  SPL '{name}' is already published (DOI {published}).", fg="red")
        click.echo(
            "  To change it, download it and edit it in a working copy with "
            f"splent spl:fetch {name} and then "
            f"splent spl:add-feature {name} <feature>."
        )
        raise SystemExit(1)

    os.makedirs(spl_dir, exist_ok=True)

    spl_store.write_metadata(spl_dir, spl_store.SplPin(name=name))

    # A fresh SPL has no features yet, so emit a minimal VALID model (just the
    # root, no empty 'mandatory'/'optional' group, which UVL rejects). Tabs are
    # used for indentation, consistent with spl:add-feature.
    uvl_path = spl_dir / spl_store.uvl_filename(name)
    uvl_path.write_text(f"features\n\t{name}\n", encoding="utf-8")

    # The model itself is tracked here. Only the backups spl:add-feature
    # leaves behind are noise.
    (spl_dir / ".gitignore").write_text("*.uvl.bak\n", encoding="utf-8")

    click.secho(f"  SPL '{name}' created at {spl_dir}", fg="green")
    click.echo(f"  Model  {uvl_path}")
    click.echo("  Publish it with: splent spl:publish " + name)


cli_command = spl_create
