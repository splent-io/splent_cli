"""
marketplace:upgrade, Have every line and product that is behind catch up now.
"""

from dataclasses import dataclass

import click

from splent_cli.services import (
    context,
    host_ci,
    line_history,
    line_matrix,
    published_status,
    remote,
)
from splent_cli.commands.marketplace.marketplace_status import newest


@dataclass(frozen=True)
class _Step:
    """A workflow to start, and why."""

    name: str
    repository: remote.Repository
    workflow: str
    why: str


def _lines(status) -> list[_Step]:
    steps = []
    for line in status.lines:
        news = [b for b in line.behind if not b.why]
        if not line.release or not (news or line.waiting):
            continue
        said = [str(b) for b in news] + [f"{name} is new" for name in line.waiting]
        steps.append(
            _Step(
                line.name,
                line_history.repository(line.name),
                host_ci.LINE_WORKFLOW,
                ", ".join(said[:3])
                + (f" and {len(said) - 3} more" if said[3:] else ""),
            )
        )
    return steps


def _products(status, index) -> list[_Step]:
    refs = {p["name"]: p.get("ref") or p["id"] for p in index.get("products") or []}
    return [
        _Step(
            product.name,
            remote.lookup(refs[product.name]),
            host_ci.UPGRADE_WORKFLOW,
            f"{product.line} {product.release} -> {product.newest}",
        )
        for product in status.products
        if product.release and published_status.older(product.release, product.newest)
    ]


def _show(title: str, steps: list[_Step], nothing: str) -> None:
    click.echo()
    click.secho(f"  {title}", bold=True)
    if not steps:
        click.secho(f"    {nothing}", fg="green")
        return
    width = max(len(s.name) for s in steps) + 2
    for step in steps:
        click.echo(f"    {step.name:<{width}}{step.why}")


def _start(step: _Step) -> bool:
    try:
        step.repository.run_workflow(step.workflow)
    except remote.RemoteError as e:
        click.secho(f"    {step.name} could not be started: {e}", fg="red")
        return False
    click.echo(f"    {step.name}  {step.repository.web_url}/actions")
    return True


@click.command(
    "marketplace:upgrade",
    short_help="Have the lines and products that are behind catch up now.",
)
@click.argument("name", required=False)
@click.option("--yes", is_flag=True, help="Start them. Without it, only the plan.")
def marketplace_upgrade(name, yes):
    """
    Show which lines and products are behind and, with --yes, start the CI
    that brings each one up to date.

    \b
    A line tests what is new and publishes the versions that pass. A product
    gets a pull request with the newest release of its line. No product is
    published from here.

    \b
    NAME leaves only that line or product, or the lines with that feature and
    the products of those lines.

    \b
    Examples:
        splent marketplace:upgrade
        splent marketplace:upgrade notes --yes
    """
    index = line_matrix.index_for(context.workspace())
    whole = published_status.read(
        index, newest("splent_framework"), newest("splent_cli")
    )
    status = whole.only(name) if name else whole
    if name and not (status.lines or status.products):
        raise click.ClickException(
            f"No line or product is called {name}, and no line has that feature."
        )
    if status.features and not status.products:
        with_it = {line.name for line in status.lines}
        products = [p for p in whole.products if p.line in with_it]
        status = published_status.Status(
            status.framework, status.cli, status.lines, products, status.features
        )
    lines, products = _lines(status), _products(status, index)
    click.echo()
    click.secho("  marketplace:upgrade", bold=True)
    _show("Lines to test and publish", lines, "None is behind")
    held = [
        f"{line.name}  {b.name} {b.newest}, {b.why}"
        for line in status.lines
        for b in line.behind
        if b.why
    ]
    if held:
        click.echo()
        click.secho("  Tested already and left out", bold=True)
        for row in held:
            click.secho(f"    {row}", fg="yellow")
    _show("Products to get a pull request", products, "None is behind")
    click.echo()
    if not lines and not products:
        return
    if not yes:
        click.echo("  Nothing was started. --yes starts them.\n")
        return
    click.secho("  Started", bold=True)
    started = [_start(step) for step in lines + products]
    if lines:
        click.echo(
            "\n  The products of those lines follow when the release is published."
        )
    click.echo()
    if not all(started):
        raise SystemExit(1)


cli_command = marketplace_upgrade
