import click

from splent_cli.services import context, template_scan
from splent_cli.utils.io_utils import give_tree_to_its_owner
from splent_cli.utils.refs import FEATURE_LIST_KEYS


@click.command(
    "product:override",
    short_help="Copy a feature's template into the product, to change it there.",
)
@click.argument("template")
@click.option(
    "--feature",
    default=None,
    help="The feature the template is copied from, when several ship that path.",
)
@click.option(
    "--reviewed",
    is_flag=True,
    help="Keep the product's copy as it is and record that it was reviewed "
    "against the original of the version the product uses now.",
)
def product_override(template, feature, reviewed):
    """Copy TEMPLATE, a path under a feature's templates/, into the product.

    \b
    The product's templates come first, so the copy replaces the original:
      splent product:override events/detail.html

    Its first line records the feature's version and a digest of the
    original. When a later version changes the original, product:validate
    says so. Bring in what changed and run it again with --reviewed.

    To change a template for more than one product, write a refinement
    feature instead (splent feature:refine).
    """
    from splent_cli.commands.product.product_validate import (
        _declared_feature_paths,
        _load_pyproject,
    )
    from splent_cli.utils.refs import short_name

    product = context.require_app()
    workspace = str(context.workspace())
    product_dir = context.workspace() / product
    data = _load_pyproject(str(product_dir / "pyproject.toml"))
    relative = template.strip("/").removeprefix("templates/")
    if ".." in relative.split("/"):
        raise click.ClickException("TEMPLATE is a path under templates/, without '..'.")

    found = {}
    for name, directory in _declared_feature_paths(
        workspace, str(product_dir), data
    ).items():
        if feature and feature not in (name, short_name(name)):
            continue
        for root in template_scan.feature_templates(directory):
            if (root / relative).is_file():
                found[name] = root / relative
    if not found:
        where = feature or "a feature of this product"
        raise click.ClickException(
            f"{relative} is not a template of {where}. splent feature:xray shows "
            "what each one ships, and splent product:resolve downloads them."
        )
    if len(found) > 1:
        names = ", ".join(short_name(n) for n in found)
        raise click.ClickException(
            f"Several features ship {relative}, {names}. Name one with --feature."
        )

    ((name, original),) = found.items()
    source = original.read_text(encoding="utf-8")
    line = template_scan.header(_reference(data, name), source)
    target = template_scan.product_templates(product_dir) / relative
    shown = target.relative_to(product_dir)

    if reviewed:
        if not target.is_file():
            raise click.ClickException(f"The product has no {shown}.")
        body = template_scan.without_header(target.read_text(encoding="utf-8"))
        message = f"✅ {shown} recorded as reviewed against {short_name(name)}."
    elif target.exists():
        raise click.ClickException(
            f"The product already has {shown}. Add --reviewed to record the "
            "version it was compared with."
        )
    else:
        body = source
        message = f"✅ {shown} copied from {short_name(name)}. Change it there."

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(line + body, encoding="utf-8")
    give_tree_to_its_owner(str(target.parent), owner_of=workspace)
    click.secho(message, fg="green")


def _reference(data: dict, name: str) -> str:
    """The feature as the product declares it, ``name@version`` when pinned."""
    splent = data.get("tool", {}).get("splent", {})
    for key in FEATURE_LIST_KEYS:
        for entry in splent.get(key) or []:
            package, _, version = entry.rpartition("/")[2].partition("@")
            if package == name:
                return f"{name}@{version}" if version else name
    return name


cli_command = product_override
