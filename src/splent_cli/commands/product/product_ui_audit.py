"""
product:ui-audit, look at every page of the product in a real browser.

The checks live in services/ui_audit.py and the page itself, in
templates/ui_audit/measure.js. This is what runs them: in the product's web
container, the one place its Selenium grid can be reached from.
"""

import os
import shutil

import click

from splent_cli.services import context, ui_audit, web_container
from splent_cli.utils.cache_utils import cache_dir


class _CannotRun(Exception):
    """No browser or no app to look at, which says nothing about the pages."""


def _delegated_args(
    url,
    start,
    widths,
    themes,
    public_only,
    screenshots,
    max_pages,
    if_up,
    sessions=None,
):
    args = ["product:ui-audit"]
    if if_up:
        args.append("--if-up")
    if url:
        args += ["--url", url]
    for path in start:
        args += ["--start", path]
    for width in widths:
        args += ["--width", str(width)]
    if len(themes) == 1:
        args += ["--theme", themes[0]]
    if public_only:
        args.append("--public-only")
    if screenshots:
        args.append("--screenshots")
    if max_pages != ui_audit.MAX_PAGES:
        args += ["--max-pages", str(max_pages)]
    if sessions:
        args += ["--sessions", str(sessions)]
    return args


def render(results, out) -> int:
    """Print what RESULTS found. Returns how many distinct problems."""
    summary = ui_audit.summarize(results)
    problems = 0
    for kind, title in ui_audit.KINDS.items():
        entries = summary.get(kind)
        if not entries:
            continue
        problems += len(entries)
        click.echo()
        click.secho(f"  {title} ({len(entries)})", bold=True)
        ranked = sorted(entries.items(), key=lambda kv: -len(kv[1]["paths"]))
        for key, entry in ranked:
            click.echo(f"     {key}")
            pages = len(entry["paths"])
            more = f" and {pages - 1} more" if pages > 1 else ""
            detail = f"  {entry['detail']}" if entry["detail"] else ""
            click.secho(
                f"       [{ui_audit.where_label(entry['where'])}] "
                f"{entry['paths'][0]}{more}{detail}",
                dim=True,
            )
    failed = ui_audit.errors_of(results)
    for record in failed[:5]:
        click.secho(
            f"     could not measure {record['url']}: {record['error']}", fg="yellow"
        )
    click.echo()
    pages = {(r.get("who"), r.get("path")) for r in results if "error" not in r}
    click.echo(f"  {len(pages)} pages measured, {len(results)} measurements.")
    click.secho(f"  Report and screenshots in {out}", dim=True)
    return problems + len(failed)


@click.command(
    "product:ui-audit",
    short_help="Look at every page in a real browser, at every width and theme.",
)
@click.option(
    "--url",
    default=None,
    help="Audit this address, such as your production site, as an anonymous "
    "visitor. Defaults to the product's development app.",
)
@click.option("--start", multiple=True, help="Start from this path. Can be repeated.")
@click.option(
    "--width",
    "widths",
    multiple=True,
    type=int,
    help="Only this width, in both themes. Can be repeated.",
)
@click.option(
    "--theme",
    type=click.Choice(["light", "dark", "both"]),
    default="both",
    help="Which theme to look at.",
)
@click.option("--public-only", is_flag=True, help="Skip the pages behind a login.")
@click.option(
    "--screenshots",
    is_flag=True,
    help="Keep a screenshot of every page, not only of those with a problem.",
)
@click.option(
    "--max-pages",
    default=ui_audit.MAX_PAGES,
    show_default=True,
    help="Stop discovering pages after this many, per visitor.",
)
@click.option(
    "--sessions",
    type=click.IntRange(min=1),
    default=None,
    help="Browsers used at once. Default: every Chrome session the grid offers.",
)
@click.option(
    "--if-up",
    is_flag=True,
    hidden=True,
    help="Pass, saying so, when there is no grid or no app to look at "
    "(used by product:test, whose tests need neither).",
)
def product_ui_audit(
    url, start, widths, theme, public_only, screenshots, max_pages, sessions, if_up
):
    """
    Look at every page of the product in a real browser.

    \b
    Walks the links from the first page and, in Chrome, at five widths from
    a wide screen to a small phone and in the light and dark themes, looks
    for what the tests cannot see: what leaves the screen, is cut off, is
    squeezed or sits under something else, text too faint to read, light
    boxes left on a dark page, and pictures that fail or fade away.

    \b
    Fails when it finds anything, so it can stop a release. product:test
    runs it too when the product has a [tool.splent.ui_audit] table.

    \b
    Examples:
      splent product:ui-audit
      splent product:ui-audit --width 390 --theme dark
      splent product:ui-audit --url https://www.example.org --screenshots
    """
    product = context.require_app()
    themes = ("light", "dark") if theme == "both" else (theme,)
    try:
        if not web_container.is_product_container():
            container = web_container.name(product)
            if not web_container.running(container):
                raise _CannotRun(
                    f"{container} is not running. Start the product with "
                    "splent product:up, then splent product:run --dev"
                )
            raise SystemExit(
                web_container.delegate(
                    product,
                    _delegated_args(
                        url,
                        start,
                        widths,
                        themes,
                        public_only,
                        screenshots,
                        max_pages,
                        if_up,
                        sessions,
                    ),
                )
            )
        audit, out = _audit_the_product(
            product,
            url,
            start,
            widths,
            themes,
            public_only,
            screenshots,
            max_pages,
            sessions,
        )
    except _CannotRun as error:
        if not if_up:
            raise click.ClickException(str(error)) from error
        click.secho(f"\n  The UI audit did not run. {error}", fg="yellow")
        return
    except ui_audit.AuditError as error:
        raise click.ClickException(str(error)) from error

    if render(audit.results, out):
        click.secho("  The audit found problems.\n", fg="red")
        raise SystemExit(1)
    click.secho("  Nothing wrong.\n", fg="green")


def _audit_the_product(
    product,
    url,
    start,
    widths,
    themes,
    public_only,
    screenshots,
    max_pages,
    sessions=None,
):
    """Run the audit here, in the web container. Returns it and where it wrote."""
    workspace = context.workspace()
    config = ui_audit.read_config(workspace / product)
    if start:
        config.start = list(start)

    grid_url = os.getenv("SELENIUM_GRID_URL")
    grid = ui_audit.Grid(grid_url) if grid_url else None
    if grid is None or not grid.ready():
        raise _CannotRun(
            "No Selenium grid answers here. It is part of the product's development "
            "stack: start it with splent product:up"
        )
    base = url or os.getenv("SELENIUM_TARGET_URL")
    if not base:
        raise _CannotRun(
            "SELENIUM_TARGET_URL is not set, so the browser does not know where the "
            "app is. Pass --url"
        )

    out = cache_dir(workspace, "ui_audit", product)
    shutil.rmtree(out, ignore_errors=True)
    audit = ui_audit.Audit(
        grid,
        base,
        config,
        out=out,
        max_pages=max_pages,
        log=lambda line: click.echo(line),
    )
    audit.every_screenshot = screenshots
    # Every Chrome session the grid offers, or fewer when asked.
    capacity = grid.capacity()
    audit.sessions = min(sessions, capacity) if sessions else capacity
    runs = ui_audit.plan(widths, themes)

    visitors = [("public", None)]
    # A login is a test account of the development app, and only there.
    if not url and not public_only:
        visitors += [
            (login.split(":", 1)[0].split("@")[0], login) for login in config.logins
        ]

    click.secho(f"\n  Auditing {base}", bold=True)
    click.secho(
        f"  {len(visitors)} visitor(s), {len(runs)} view(s) each, "
        f"{audit.sessions} browser session(s) at once\n",
        dim=True,
    )
    try:
        audit.measure_visitors(visitors, runs)
    except ui_audit.NothingAnswers as error:
        raise _CannotRun(str(error)) from error
    finally:
        audit.write_report()
    return audit, out
