"""
workspace:status — What the workspace holds: products, features, product
lines, the toolchain, and which features each product uses editable or pinned.
"""

import json

import click

from splent_cli.services import context
from splent_cli.services import workspace_status as wstatus

SECTIONS = ("products", "features", "spls", "toolchain", "other")


def _git(git) -> str:
    if git is None:
        return ""
    if not git.repository:
        return click.style("no git", dim=True)
    branch = git.branch or click.style("detached", fg="yellow")
    return f"{branch} " + (
        click.style("modified", fg="yellow")
        if git.dirty
        else click.style("✓", dim=True)
    )


def _table(headers: list[str], rows: list[list[str]], indent: str = "    ") -> None:
    """Columns as wide as their widest cell, ignoring the colour codes."""
    plain = [[click.unstyle(c) for c in row] for row in rows]
    widths = [max([len(h)] + [len(r[i]) for r in plain]) for i, h in enumerate(headers)]
    click.echo(
        indent
        + click.style(
            "  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip(), dim=True
        )
    )
    for row, bare in zip(rows, plain):
        cells = [c + " " * (w - len(b)) for c, b, w in zip(row, bare, widths)]
        click.echo(indent + "  ".join(cells).rstrip())


def _uses(row, verbose: bool) -> str:
    if not row.uses:
        return click.style("no product", dim=True)
    parts = []
    for use in row.uses:
        how = (
            click.style("editable", fg="green")
            if use.editable
            else click.style(use.version, fg="cyan")
        )
        extra = ""
        if verbose and use.lists != ["features"]:
            extra = click.style(f" ({', '.join(use.lists)})", dim=True)
        parts.append(f"{use.product} {how}{extra}")
    return " · ".join(parts)


@click.command(
    "workspace:status",
    short_help="Show the workspace's products, features and how each product uses them.",
)
@click.option(
    "--only",
    "only",
    multiple=True,
    type=click.Choice(SECTIONS),
    help="Show only these sections (repeatable).",
)
@click.option(
    "--no-git", is_flag=True, help="Leave out the git state of each checkout."
)
@click.option("--json", "as_json", is_flag=True, help="Print the status as JSON.")
@click.option(
    "--verbose", "-v", is_flag=True, help="Name the lists (features_dev...) too."
)
def workspace_status(only, no_git, as_json, verbose):
    """
    Show what the workspace holds, read from each folder's content.

    \b
    A folder is a product when its pyproject.toml lists features or names an
    spl, a feature when it has a [tool.splent.contract], a product line when
    its metadata.toml has an [spl] table. Its name says nothing.

    \b
    For every feature: whether it is checked out at the workspace root, and
    which products use it, editable (from that checkout) or pinned to a
    version (from the cache).
    """
    workspace = context.workspace()
    status = wstatus.collect(workspace, context.active_app(), with_git=not no_git)

    if as_json:
        click.echo(json.dumps(status.to_dict(), indent=2, ensure_ascii=False))
        return

    shown = set(only) or set(SECTIONS)
    click.echo()
    click.echo(click.style("  workspace:status", bold=True) + f"  {status.root}")
    click.echo(click.style(f"  {'─' * 60}", fg="bright_black"))

    if "products" in shown:
        click.echo()
        selected = status.selected or "none (detached)"
        click.echo(
            click.style(f"  Products ({len(status.products)})", bold=True)
            + click.style(f"   selected: {selected}", dim=True)
        )
        if status.products:
            rows = []
            for p in status.products:
                mark = click.style("▶", fg="green") if p.selected else " "
                name = p.name if p.name != p.folder else click.style("=", dim=True)
                rows.append(
                    [
                        f"{mark} {p.folder}",
                        name,
                        p.version,
                        f"{p.features} ({p.editable} editable)",
                        p.spl or "",
                        _git(p.git),
                    ]
                )
            _table(["  Folder", "Name", "Version", "Features", "SPL", "Git"], rows)

    root_features = [f for f in status.features if f.folder]
    cached = [f for f in status.features if not f.folder]
    if "features" in shown:
        click.echo()
        click.echo(
            click.style(
                f"  Features checked out at the root ({len(root_features)})", bold=True
            )
        )
        if root_features:
            rows = [
                [
                    f.short,
                    f.namespace,
                    f.version or "?",
                    (f.folder if f.folder != f.name else click.style("=", dim=True)),
                    _git(f.git),
                    _uses(f, verbose),
                ]
                for f in root_features
            ]
            _table(
                ["Feature", "Namespace", "Version", "Folder", "Git", "Used by"], rows
            )
        if cached:
            click.echo()
            click.echo(
                click.style(
                    f"  Features the products pin, not checked out ({len(cached)})",
                    bold=True,
                )
            )
            rows = [[f.short, f.namespace, _uses(f, verbose)] for f in cached]
            _table(["Feature", "Namespace", "Used by"], rows)

    if "spls" in shown and status.spls:
        click.echo()
        click.echo(click.style(f"  Product lines ({len(status.spls)})", bold=True))
        _table(
            ["Name", "Folder"],
            [[s["name"], s["folder"]] for s in status.spls],
        )

    if "toolchain" in shown and status.toolchain:
        click.echo()
        click.echo(click.style("  Toolchain", bold=True))
        _table(
            ["Name", "Folder"],
            [[t["name"], t["folder"]] for t in status.toolchain],
        )

    if "other" in shown and status.other:
        click.echo()
        click.echo(click.style(f"  Other folders ({len(status.other)})", bold=True))
        click.echo("    " + ", ".join(status.other))

    click.echo()
    editable_uses = sum(1 for f in status.features for u in f.uses if u.editable)
    click.echo(
        click.style(
            f"  {len(status.products)} products · {len(root_features)} features "
            f"checked out · {len(cached)} pinned only · {editable_uses} editable "
            "declarations",
            dim=True,
        )
    )
    click.echo()


cli_command = workspace_status
