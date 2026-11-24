"""
check:images, Find the images a product would deploy that can change under it.

A tag is a name its publisher can move, so a product that runs redis:7.4 or
nginx:latest deploys different bytes on different days from the same commit.
Only a digest (``@sha256:...``) names fixed bytes. This reads the compose
file the build would use, the product's and each feature's, as written, and
the Dockerfiles of the services that build their image.
"""

import os

import click

from splent_cli.services import context


@click.command(
    "check:images",
    short_help="Find the images the product would deploy by a tag instead of a digest.",
)
@click.option(
    "--env",
    "env",
    type=click.Choice(["prod", "dev"]),
    default="prod",
    show_default=True,
    help="The build whose compose files are read.",
)
@click.option("--strict", is_flag=True, help="Exit 1 when any image floats.")
def check_images(env, strict):
    """
    List the images the active product would run by a tag or latest
    instead of a digest, grouped by the product or the feature they come
    from, at the copy the product runs (the pinned release, or the working
    copy of an editable feature). A service that builds an image is judged
    by its Dockerfile, and by whether it sets pull_policy: build.

    \b
    Reports and exits 0. --strict exits 1 when anything floats.
    product:release warns about the same before it changes anything.

    \b
    Examples:
      splent check:images
      splent check:images --strict
      splent check:images --env dev
    """
    from splent_cli.utils import image_pins
    from splent_cli.utils.feature_utils import read_features_from_data
    from splent_cli.utils.io_utils import load_toml

    workspace = str(context.workspace())
    product = context.require_app()
    product_dir = os.path.join(workspace, product)
    data = load_toml(os.path.join(product_dir, "pyproject.toml"))
    features = read_features_from_data(data, env)
    found = image_pins.product_findings(workspace, product_dir, features, env)

    click.echo()
    click.echo(click.style(f"  check:images  {product} ({env})", bold=True))
    click.echo(click.style(f"  {'-' * 60}", fg="bright_black"))
    tone = "red" if strict else "yellow"
    for owner in found.owners:
        click.secho(f"  {owner}", bold=True)
        for who, finding in found.findings:
            if who == owner:
                click.secho(f"    {finding}", fg=tone)
    if found.unchecked:
        click.secho(
            f"  Not read, no local copy: {', '.join(found.unchecked)}. "
            "Run splent product:resolve first.",
            fg="bright_black",
        )
    click.echo()
    if not found.findings:
        click.secho("  Every image is pinned by digest", fg="green")
        click.echo()
        return
    click.secho(
        f"  {len(found.findings)} image(s) can be different bytes on every pull",
        fg=tone,
        bold=True,
    )
    click.echo(
        "    Pin each one by version and digest (name:1.2.3@sha256:...). For an\n"
        "    image of a feature, run splent feature:outdated first: a newer\n"
        "    release may pin it already."
    )
    click.echo()
    if strict:
        raise SystemExit(1)


cli_command = check_images
