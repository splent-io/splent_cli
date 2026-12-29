import os
import shutil

import click

from splent_cli.commands.feature.feature_add import feature_add
from splent_cli.commands.feature.feature_create import (
    _report_git,
    init_git_repository,
    make_feature,
)
from splent_cli.services import context, extraction
from splent_cli.utils.feature_utils import normalize_namespace
from splent_cli.utils.io_utils import give_tree_to_its_owner
from splent_cli.utils.workspace_entities import package_of


@click.command(
    "feature:extract",
    short_help="Move code of the active product into a new feature.",
)
@click.argument("full_name")
@click.argument("paths", nargs=-1, required=True)
@click.option(
    "--dry-run", is_flag=True, help="Say what would move, and change nothing."
)
@click.option("--no-git", is_flag=True, help="Do not make the feature a repository.")
def feature_extract(full_name, paths, dry_run, no_git):
    """Move PATHS of the active product into the new feature FULL_NAME.

    \b
    Each path is a module, a template, a static file or a folder of them,
    under src/<product>/:
      splent feature:extract splent-io/splent_feature_stories \\
        stories.py templates/stories static/js/stories.js

    \b
    The feature is created at the workspace root and added to the product as
    an editable one. Python modules keep their name, templates stay under
    templates/ and static files go to assets/. The product's imports of what
    moved are rewritten, so it works as it did.

    \b
    What a move cannot decide is listed at the end, such as the address of a
    static file. Then move the calls that register the code from the
    product's create_app into the feature's init_feature, and any other
    product can use it.

    The modules that move cannot import code that stays in the product.
    Include that code too, or cut the import first.
    """
    product = context.require_app()
    product_dir = context.workspace() / product
    package_dir = product_dir / "src" / package_of(product_dir)
    if "/" not in full_name:
        raise click.ClickException("Give the name as <namespace>/<feature_name>.")
    namespace, name = full_name.split("/", 1)

    try:
        found = extraction.plan(package_dir, list(paths))
    except (extraction.ExtractionError, SyntaxError) as e:
        raise click.ClickException(str(e)) from e
    if found.ties:
        click.secho("❌ These modules use code that would stay behind:", fg="red")
        for tie in found.ties:
            click.echo(f"   {tie}")
        click.echo("   Add it to the command, or cut the import first.")
        raise SystemExit(1)
    for old, new in found.moves.items():
        click.echo(f"   {old} → {new}")
    if dry_run:
        return

    ctx = click.get_current_context()
    ctx.invoke(make_feature, full_name=full_name, feature_type="light", no_git=True)
    feature_dir = context.workspace() / name
    org = normalize_namespace(namespace)
    package = feature_dir / "src" / org / name
    _drop_example(package)
    left = extraction.apply(package_dir, package, f"{org}.{name}", found)
    give_tree_to_its_owner(str(feature_dir), owner_of=str(context.workspace()))
    if not no_git:
        message = f"feat: {name}, extracted from {product}"
        done = init_git_repository(str(feature_dir), name, message)
        _report_git(*done, str(feature_dir))
    ctx.invoke(feature_add, full_name=full_name)

    click.echo()
    click.secho(f"✅ {len(found.moves)} files moved to {name}.", fg="green")
    if left:
        click.echo()
        click.secho("Left for you to change", bold=True)
        for note in left:
            click.echo(f"   {note}")


def _drop_example(package) -> None:
    """Remove the page the scaffold starts with, which nobody asked for."""
    for relative in ("routes.py", "hooks.py", "tests/functional/test_routes.py"):
        path = package / relative
        if path.is_file():
            os.remove(path)
    shutil.rmtree(package / "templates", ignore_errors=True)


cli_command = feature_extract
