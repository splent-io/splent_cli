"""
marketplace:status, What every published feature, line and product was proven
with, and what is behind.
"""

import json

import click

from splent_cli.services import context, line_matrix, published_status, registry
from splent_cli.services.published_status import Status

#: How many of the things a line is behind on are listed without --all.
_SOME = 6


def _newest(package: str) -> str | None:
    return published_status.newest_of(registry.pypi_versions(package))


def _title(text: str) -> None:
    click.echo()
    click.secho(f"  {text}", bold=True)


def _row(columns, widths, current: bool, said: str) -> None:
    cells = "".join(f"{c or '-':<{w + 2}}" for c, w in zip(columns, widths))
    click.echo(f"    {cells}" + click.style(said, fg="green" if current else "yellow"))


def _table(rows) -> None:
    """``(columns, current, what to say, details)`` rows, aligned."""
    if not rows:
        return
    widths = [
        max(len(c or "-") for c in column)
        for column in zip(*(columns for columns, *_ in rows))
    ]
    for columns, current, said, details in rows:
        _row(columns, widths, current, said)
        for detail in details:
            click.secho(f"      {detail}", dim=True)


def _some(items, everything: bool) -> list[str]:
    said = [str(i) for i in items]
    if everything or len(said) <= _SOME:
        return said
    return [*said[:_SOME], f"and {len(said) - _SOME} more"]


def _line_row(line, everything):
    columns = (line.name, line.release, line.framework, line.cli)
    if not line.release:
        return columns, False, "no release yet", []
    if line.current:
        return columns, True, "up to date", []
    said = []
    if line.behind:
        said.append(f"{len(line.behind)} behind")
    if line.waiting:
        said.append(f"{len(line.waiting)} not in a release")
    details = _some(line.behind, everything) + [
        f"{name} is in the model and in no release" for name in line.waiting
    ]
    return columns, False, ", ".join(said), details


def _product_row(product, everything):
    follows = f"{product.line} {product.release or ''}".strip() if product.line else "-"
    columns = (product.name, product.version, follows, product.framework, product.cli)
    if product.current:
        return columns, True, "up to date", []
    if not product.release:
        said = "follows no release of its line"
    elif product.release != product.newest:
        said = f"{product.line} is at {product.newest}"
    else:
        said = "has versions of its own"
    own = [f"{b.name} {b.has}, the release has {b.newest}" for b in product.own]
    return columns, False, said, _some(own, everything)


def _feature_row(feature):
    if not feature.proofs:
        return (feature.name, feature.version), False, "in no release of a line", []
    details = [
        f"{p.line} {p.release} has {p.version}, with framework {p.framework or '-'}"
        for p in feature.proofs
    ]
    late = [
        p
        for p in feature.proofs
        if not published_status.same(p.version, feature.version)
    ]
    said = (
        f"{len(late)} of {len(feature.proofs)} lines have an older one"
        if late
        else "up to date"
    )
    return (feature.name, feature.version), not late, said, details


def _show(status: Status, everything: bool, named: bool) -> None:
    click.echo()
    click.secho("  marketplace:status", bold=True)
    click.echo(
        f"  The newest are framework {status.framework or 'unknown'} "
        f"and CLI {status.cli or 'unknown'}"
    )
    if status.lines:
        _title("Lines, with the framework and the CLI of their release")
        _table([_line_row(x, everything) for x in status.lines])
    if status.products:
        _title("Products, with the release each one follows")
        _table([_product_row(p, everything) for p in status.products])
    late = [f for f in status.features if not f.current]
    shown = status.features if everything or named else late
    if shown:
        _title("Features" if shown is status.features else "Features behind in a line")
        rows = [_feature_row(f) for f in shown]
        if not named and not everything:
            rows = [(columns, ok, said, []) for columns, ok, said, _ in rows]
        _table(rows)
    click.echo()
    if status.features:
        click.secho(
            f"  {len(status.features) - len(late)} of {len(status.features)} features "
            "have their newest version in every line that uses them",
            dim=True,
        )
    click.echo()


@click.command(
    "marketplace:status",
    short_help="Show what everything published was proven with, and what is behind.",
)
@click.argument("name", required=False)
@click.option("--all", "everything", is_flag=True, help="List what is up to date too.")
@click.option("--json", "as_json", is_flag=True, help="Print it as JSON.")
def marketplace_status(name, everything, as_json):
    """
    Show, for every published feature, line and product, the framework and the
    CLI it was proven with and what is behind.

    \b
    A feature is proven with the framework of the line releases that have it,
    where every configuration was tested. NAME leaves only that feature, line
    or product. Nothing is changed.

    \b
    Examples:
        splent marketplace:status
        splent marketplace:status auth
        splent marketplace:status wiki_spl --all
    """
    index = line_matrix.index_for(context.workspace())
    status = published_status.read(
        index, _newest("splent_framework"), _newest("splent_cli")
    )
    if name:
        status = status.only(name)
        if not (status.lines or status.products or status.features):
            raise click.ClickException(
                f"The marketplace has no feature, line or product called {name}."
            )
    if as_json:
        click.echo(json.dumps(status.as_dict(), indent=2))
        return
    _show(status, everything, bool(name))


cli_command = marketplace_status
