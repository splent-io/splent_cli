"""spl:pin records which SPL model the active product derives from.

A product declares the NAME of its SPL, and a name is not resolvable on its
own. This is what writes the rest: the DOI that pins the exact model, the
concept DOI that identifies the line across versions, and the version, which
is there so a human reading the file knows what they are looking at.
"""

from __future__ import annotations

import os

import click

from splent_cli.services import context, spl_store


@click.command(
    "spl:pin",
    short_help="Record the SPL model DOI in the active product's pyproject.",
)
@click.argument("spl_name", required=False)
@click.option("--doi", default=None, help="Version DOI of the model to pin.")
@click.option(
    "--concept-doi",
    default=None,
    help="DOI of the line, stable across versions. Used to report drift.",
)
@click.option(
    "--version", default=None, help="Version label, for humans reading the file."
)
@click.option("--mirror", default=None, help=f"Defaults to {spl_store.DEFAULT_MIRROR}.")
@click.option(
    "--switch",
    is_flag=True,
    help="Move the product to another SPL line, updating [tool.splent].spl.",
)
@context.requires_product
def spl_pin(spl_name, doi, concept_doi, version, mirror, switch):
    """Write [tool.splent.spl_model] into the active product.

    \b
    With no options it adopts the model this workspace holds (the working
    copy, else the cache, else the pin the CLI ships when the product pins
    nothing yet), which after spl:publish is the DOI that was just minted. It
    only moves a product forward: a product already pinning a newer model
    keeps it, and when nothing says which is newer it refuses and prints both.

    \b
    With --doi it pins exactly what you say, which is what a deployment
    reproducing an older build needs. The version and file are taken only
    from a source that records that same DOI.
    """
    workspace = str(context.workspace())
    product = context.require_app()
    pyproject = os.path.join(workspace, product, "pyproject.toml")

    if not os.path.isfile(pyproject):
        raise click.ClickException(f"Product pyproject.toml not found: {pyproject}")

    declared = spl_store.read_product_pin(workspace, product)
    name = spl_name or (declared.name if declared else None)
    if not name:
        raise click.ClickException(
            f"'{product}' does not name an SPL. Set [tool.splent].spl first, or "
            "pass the name: splent spl:pin <spl_name>"
        )
    if declared and declared.name != name and not switch:
        raise click.ClickException(
            f"'{product}' declares the SPL '{declared.name}', not '{name}'. "
            f"Nothing was written.\n"
            f"  To move the product to '{name}', pass --switch: "
            f"splent spl:pin {name} --switch --doi <DOI>"
        )
    current = declared if declared and declared.name == name else None

    if doi:
        known = spl_store.read_pin(workspace, name, product=product, doi=doi)
    else:
        known = _adopt(workspace, product, name, current)

    pin = spl_store.SplPin(
        name=name,
        doi=known.doi,
        concept_doi=concept_doi or known.concept_doi,
        version=version or known.version,
        mirror=mirror or known.mirror,
        file=known.file,
    )

    if not pin.doi:
        click.secho(f"  Nothing records a DOI for '{name}'.", fg="yellow")
        click.echo(
            "  That is fine while you are authoring it locally, but a clone of "
            "this product will not be able to resolve the model."
        )
        click.echo(f"  Publish it first: splent spl:publish {name}")

    spl_store.write_product_pin(pyproject, pin, allow_switch=switch)

    click.echo()
    click.secho(f"  {product} now pins {name}", fg="green")
    if current and current.doi and current.doi != pin.doi:
        click.echo(f"    was          {_label(current)}")
    click.echo(f"    doi          {pin.doi or '(none)'}")
    click.echo(f"    concept doi  {pin.concept_doi or '(none)'}")
    click.echo(f"    version      {pin.version or '(none)'}")
    click.echo(f"    recorded in  {pyproject}")
    click.echo()


def _label(pin: spl_store.SplPin) -> str:
    if pin.version and pin.doi:
        return f"{pin.version} ({pin.doi})"
    return pin.version or pin.doi or "(none)"


def _adopt(
    workspace: str, product: str, name: str, current: spl_store.SplPin | None
) -> spl_store.SplPin:
    """The pin to record when no DOI was given.

    The reference is what this workspace holds (working copy, else cache),
    never a sibling product's pin, which may well be older, and never the pin
    the CLI ships. The product moves only when the reference is provably
    newer than what it pins. It keeps its pin when nothing is held, when the
    reference is the same model or when its own pin is provably newer, and the
    command refuses when the two differ and nothing says which is newer.
    """
    if not current or not current.doi:
        return spl_store.read_pin(workspace, name, include_products=False)
    keep = spl_store.read_pin(workspace, name, product=product, include_products=False)
    held = spl_store.workspace_model(workspace, name)
    if held is None or held.doi == current.doi:
        return keep
    reference = spl_store.read_pin(
        workspace, name, include_products=False, doi=held.doi
    )
    order = spl_store.compare_versions(reference.version, current.version)
    if order == 1:
        return reference
    if order == -1:
        click.echo(
            f"  '{product}' already pins {name} {_label(current)}, newer than "
            f"the {_label(reference)} this workspace holds. Keeping it."
        )
        return keep

    raise click.ClickException(
        f"'{product}' pins {name} {_label(current)}, and this workspace holds "
        f"{_label(reference)}. Nothing shows the workspace model is newer, so "
        "nothing was written.\n"
        f"  To pin it anyway, name the DOI: splent spl:pin {name} "
        f"--doi {reference.doi}"
    )


cli_command = spl_pin
