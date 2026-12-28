import os
from pathlib import Path

import click

from splent_cli.services import context
from splent_cli.utils.feature_utils import read_features_from_data
from splent_cli.commands.uvl.uvl_utils import (
    read_splent_app as _read_splent_app,
    load_pyproject as _load_pyproject,
    resolve_uvl_path as _resolve_uvl_path,
    normalize_feature_name as _normalize_feature_name,
    list_all_features_from_uvl as _list_all_features_from_uvl,
    extract_implications_from_uvl_text as _extract_implications_from_uvl_text,
    print_uvl_header as _print_uvl_header,
    parameter_nodes_of as _parameter_nodes_of,
    parameters_to_set as _parameters_to_set,
)
from splent_cli.services.missing_features import add_missing
from splent_cli.utils.ci_workflow import keeps_ci_workflows


@click.command(
    "product:missing",
    short_help="List the features the model requires and the product lacks, or add them.",
)
@click.option("--pyproject", default=None, help="Override pyproject.toml path")
@click.option(
    "--fail", is_flag=True, help="Exit with code 2 if missing dependencies are found"
)
@click.option("--add", is_flag=True, help="Add them to pyproject.toml, after asking.")
@click.option("--yes", is_flag=True, help="With --add, do not ask.")
@click.option(
    "--default-org",
    default=None,
    help="With --add, leave the org/ prefix out of the entries of this org.",
)
@keeps_ci_workflows
def product_missing(pyproject, fail, add, yes, default_org):
    """List the features the constraints of the model require and the active
    product does not declare. With --add, declare them.

    \b
    Examples:
        splent product:missing
        splent product:missing --add
    """
    if add:
        if fail:
            raise click.UsageError("--fail only reports. Leave out --add.")
        add_missing(pyproject, default_org, yes)
        return
    if yes or default_org:
        raise click.UsageError("--yes and --default-org go with --add.")
    context.require_app()
    workspace = str(context.workspace())
    app_name = _read_splent_app(workspace=workspace)
    product_path = os.path.join(workspace, app_name)

    pyproject_path = pyproject or os.path.join(product_path, "pyproject.toml")
    data = _load_pyproject(pyproject_path)

    local_uvl = _resolve_uvl_path(workspace, app_name, data)

    # universe + root
    universe, root_name = _list_all_features_from_uvl(local_uvl)

    # selection from pyproject: the one product:validate checks, the base list
    # plus the list of the current environment (dev when SPLENT_ENV is unset)
    env = context.resolve_env()
    deps = read_features_from_data(data, env)
    selected = {_normalize_feature_name(d) for d in deps}
    selected.add(root_name)  # always selected

    # sanity: selected must exist
    unknown = sorted([f for f in selected if f not in universe])
    if unknown:
        raise click.ClickException(
            f"pyproject contains features not present in UVL: {', '.join(unknown)}"
        )

    # The nodes the product's values select, as product:validate selects
    # them: their constraints count, and one a constraint asks for is a
    # value to set, not a feature to add.
    nodes, chosen = _parameter_nodes_of(workspace, data, local_uvl, selected, env)
    features = set(selected)
    selected |= set(chosen)

    # parse implications from UVL text
    uvl_text = Path(local_uvl).read_text(encoding="utf-8", errors="replace")
    implications = _extract_implications_from_uvl_text(uvl_text)

    # compute missing
    violations = []
    missing_features = set()
    missing_values = set()

    for a, b in implications:
        if a in selected and b not in selected:
            violations.append((a, b))
            (missing_values if b in nodes else missing_features).add(b)

    _print_uvl_header("missing", app_name, local_uvl, len(universe))
    click.echo(f"Selected : {', '.join(sorted(features))}")
    if chosen:
        click.echo(
            "Values   : "
            + ", ".join(f"{name} ({why})" for name, why in sorted(chosen.items()))
        )
    click.echo()

    if not violations:
        click.echo("OK: no missing dependencies (implication constraints satisfied).")
        click.echo()
        return

    click.echo("Missing dependencies detected:")
    for a, b in violations:
        why = f" ({chosen[a]})" if a in chosen else ""
        click.echo(f"- {a}{why} requires {b}")

    click.echo()
    if missing_features:
        click.echo(f"Missing features to add: {', '.join(sorted(missing_features))}")
        click.echo("Add them with: splent product:missing --add")
    if missing_values:
        to_set = _parameters_to_set(missing_values, nodes, workspace, data, env)
        click.echo(f"Values to set in [tool.splent.config]: {', '.join(to_set)}")
    click.echo()

    if fail:
        click.secho("Missing dependencies found", fg="red", err=True)
        raise SystemExit(2)


cli_command = product_missing
