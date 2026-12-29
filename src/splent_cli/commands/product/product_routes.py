import os

import click

from splent_cli.services import context
from splent_cli.utils.decorators import boots_the_app


def _source_label(blueprint_name: str, trace: dict) -> str:
    """Map a blueprint name to its owning feature via the trace."""
    import_name = trace.get(blueprint_name)
    if import_name:
        # "splent_io.splent_feature_auth" -> "splent_feature_auth"
        return import_name.rsplit(".", 1)[-1]
    if blueprint_name in ("static", ""):
        return "(flask)"
    return blueprint_name


def _layer(view):
    """The decorator that made ``view`` out of the function below it, as it is
    written above a screen, or None when it is not one."""
    code = getattr(view, "__code__", None)
    if code is None or not hasattr(view, "__wrapped__"):
        return None
    name = code.co_qualname.partition(".<locals>")[0].rpartition(".")[2]
    if name == "middleware":
        # @middleware makes a decorator out of a function, whose name it is.
        kept = dict(zip(code.co_freevars, view.__closure__ or ()))
        if "function" in kept:
            name = getattr(kept["function"].cell_contents, "__name__", name)
    return name


def behind(view) -> list[str]:
    """The decorators ``view`` is behind, the first to run first.

    They are read off the running function, so the ones a group puts are
    there as well as the ones written above the screen.
    """
    names = []
    while view is not None:
        name = _layer(view)
        if name == "role_required":
            # It is login_required too, and it says which roles.
            if names and names[-1] == "login_required":
                names.pop()
            name = f"role_required({', '.join(_roles(view))})"
        if name:
            names.append(name)
        view = getattr(view, "__wrapped__", None)
    return names


def _roles(view) -> tuple:
    kept = dict(zip(view.__code__.co_freevars, view.__closure__ or ()))
    return kept["roles"].cell_contents if "roles" in kept else ()


def _source_color(label: str) -> str:
    if label.startswith("splent_feature_"):
        return "yellow"
    if label == "(flask)":
        return "bright_black"
    return "white"


@boots_the_app
@click.command(
    "product:routes",
    short_help="Show all routes with feature attribution.",
)
@click.option(
    "--feature", "filter_feature", default=None, help="Filter by feature name."
)
@click.option("--group", is_flag=True, help="Group routes by feature.")
@context.requires_product
def product_routes(filter_feature, group):
    """Show all HTTP routes registered by the active product.

    Each route comes with the feature that registered it and the decorators
    it is behind, in the order they run.
    """
    product = context.require_app()

    os.environ.setdefault("SPLENT_ENV", "dev")
    from splent_cli.utils.dynamic_imports import get_app

    try:
        app = get_app()
    except Exception as exc:
        raise click.ClickException(f"could not boot app: {exc}")

    trace: dict = app.extensions.get("splent_blueprint_trace", {})

    # Build route entries: (path, method, feature, endpoint, guards)
    entries = []
    for rule in app.url_map.iter_rules():
        methods = sorted(rule.methods.difference({"HEAD", "OPTIONS"}))
        bp_name = rule.endpoint.split(".")[0] if "." in rule.endpoint else ""
        feature = _source_label(bp_name, trace)

        guards = " > ".join(behind(app.view_functions.get(rule.endpoint)))

        for method in methods:
            entries.append((rule.rule, method, feature, rule.endpoint, guards))

    entries.sort(key=lambda e: (e[0], e[1]))

    # Normalize filter
    if filter_feature:
        target = filter_feature
        if not target.startswith("splent_feature_"):
            target = f"splent_feature_{target}"
        entries = [e for e in entries if e[2] == target]

    if not entries:
        click.secho("No routes matched.", fg="yellow")
        return

    env = context.resolve_env()

    if group:
        # Group by feature
        grouped: dict[str, list[tuple]] = {}
        for path, method, feature, _, guards in entries:
            grouped.setdefault(feature, []).append((path, method, guards))

        click.echo()
        click.secho(f"  {product}  [{env}]", bold=True)
        click.echo()

        for feature in sorted(grouped.keys()):
            routes = grouped[feature]
            color = _source_color(feature)
            click.secho(f"  {feature}  ({len(routes)} routes)", fg=color, bold=True)
            width = max(len(path) for path, _, _ in routes)
            for path, method, guards in routes:
                method_styled = click.style(f"{method:<6}", fg="magenta")
                line = f"    {method_styled} {path:<{width}}  {guards}"
                click.echo(line.rstrip())
            click.echo()
        return

    # Flat table
    col_route = max(len(e[0]) for e in entries)
    col_method = 6
    col_feature = max(len(e[2]) for e in entries)
    col_endpoint = max(max(len(e[3]) for e in entries), 8)
    col_route = max(col_route, 5)
    col_feature = max(col_feature, 7)

    feature_set = {e[2] for e in entries if e[2].startswith("splent_feature_")}

    click.echo()
    click.secho(
        f"  {product}  [{env}]  {len(feature_set)} feature(s)  {len(entries)} route(s)",
        bold=True,
    )
    click.echo()

    header = f"  {'ROUTE':<{col_route}}  {'METHOD':<{col_method}}  {'FEATURE':<{col_feature}}  {'ENDPOINT':<{col_endpoint}}  BEHIND"
    click.secho(header, fg="cyan")
    click.echo(
        "  " + "\u2500" * (col_route + col_method + col_feature + col_endpoint + 14)
    )

    for path, method, feature, endpoint, guards in entries:
        color = _source_color(feature)
        feature_styled = click.style(f"{feature:<{col_feature}}", fg=color)
        method_styled = click.style(f"{method:<{col_method}}", fg="magenta")
        line = (
            f"  {path:<{col_route}}  {method_styled}  {feature_styled}  "
            f"{endpoint:<{col_endpoint}}  {guards}"
        )
        click.echo(line.rstrip())

    click.echo()


cli_command = product_routes
