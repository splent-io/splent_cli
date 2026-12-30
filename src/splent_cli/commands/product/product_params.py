"""
product:params, the parameters of the product's features, with the value
each one resolves to and the layer that decides it (01 §5.2 P8).

The values are resolved as the framework resolves them at boot, from the
files alone: each feature's default, the product's [tool.splent.config],
and the environment the product's container gets (docker/.env in
development, deploy/.env in production). product:config boots the app and
shows every key of app.config; this needs no app and shows only what a
feature declares in [tool.splent.config_schema], typed.
"""

import json
import os

import click
from dotenv import dotenv_values

from splent_cli.services import context
from splent_cli.utils.feature_params import (
    DEFAULT,
    ENVIRONMENT,
    PRODUCT,
    product_features,
    resolve_values,
)
from splent_cli.utils.front import WORKED, explain
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.redact import is_secret_key, mask_value
from splent_cli.utils.refs import short_name

_LAYER_COLORS = {
    PRODUCT: "cyan",
    DEFAULT: "yellow",
    ENVIRONMENT: "green",
    WORKED: "magenta",
}

_MAX_VALUE = 48


def _text(value) -> str:
    """A value as the product would write it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _truncate(text: str) -> str:
    return text if len(text) <= _MAX_VALUE else text[: _MAX_VALUE - 1] + "…"


def _secret(param) -> bool:
    """A secret, as the schema marks it. A string named like one
    (``..._TOKEN``) is masked too, in case its schema forgot to say so; a
    number, a bool or a list never is, whatever it is called."""
    if param.secret:
        return True
    return param.type in ("str", "text") and is_secret_key(param.key)


def _environment(product_path: str, env: str) -> tuple[dict, str]:
    """The environment the product's container gets, and the file it is in."""
    if env == "prod":
        from splent_cli.services import deploy_bundle

        path = deploy_bundle.env_file(product_path)
    else:
        path = os.path.join(product_path, "docker", ".env")
    if not os.path.isfile(path):
        return {}, os.path.relpath(path, product_path)
    values = {k: v for k, v in dotenv_values(path).items() if v is not None}
    return values, os.path.relpath(path, product_path)


@click.command(
    "product:params",
    short_help="Show each parameter of the product's features, its value and where it comes from.",
)
@click.option("--dev", "env_dev", is_flag=True, help="The development environment.")
@click.option("--prod", "env_prod", is_flag=True, help="The production environment.")
@click.option(
    "--feature", "only", default=None, help="Only the parameters of this feature."
)
@click.option(
    "--show-secrets",
    is_flag=True,
    help="Show the values of secret parameters in plain text.",
)
@context.requires_product
def product_params(env_dev, env_prod, only, show_secrets):
    """Show the parameters the product's features declare, resolved.

    \b
    For each parameter in a feature's [tool.splent.config_schema]: the value
    the boot gives it and the layer that decides it, weakest first:
      default      the feature's
      product      the product's [tool.splent.config]
      environment  docker/.env (development) or deploy/.env (production)
    A setting of the server in front that the product leaves out is worked
    out from what its features ask, and its layer is "features". Under the
    table is which feature asks for each one, and with what.

    \b
    The features are those of the environment (--dev by default, or
    SPLENT_ENV). A runtime parameter may be changed afterwards in the
    settings panel, which is in the database and is not read here. A value
    the boot refuses is said under the table; product:validate checks them
    all. Secret values are masked unless --show-secrets is given.
    """
    if env_dev and env_prod:
        raise click.UsageError("--dev and --prod cannot be used together.")
    env = context.resolve_env(env_dev, env_prod)
    workspace = str(context.workspace())
    product = context.require_app()
    product_path = os.path.join(workspace, product)
    data = load_toml(
        os.path.join(product_path, "pyproject.toml"), what="pyproject.toml"
    )

    features = product_features(workspace, data, env)
    if only:
        wanted = short_name(only)
        features_shown = {f.name for f in features if f.short == wanted}
        if not features_shown:
            raise click.ClickException(
                f"{only} is not a feature of {product} in {env}."
            )
    splent = data.get("tool", {}).get("splent", {})
    product_config = splent.get("config", {}) if isinstance(splent, dict) else {}
    if not isinstance(product_config, dict):
        raise click.ClickException(
            "[tool.splent.config] must be a table of keys and values"
        )
    environment, env_file = _environment(product_path, env)

    everything = resolve_values(features, product_config, environment)
    worked, refused = {}, ""
    try:
        answers = explain(
            features, everything, product_config, environment, product_path
        )
        worked = {w.key: w for w in answers}
    except click.ClickException as e:
        refused = e.message
    resolved = [r for r in everything if not only or r.param.feature in features_shown]
    masked = False

    def shown(r) -> str:
        nonlocal masked
        text = _text(r.value)
        if text and not show_secrets and _secret(r.param):
            masked = True
            text = mask_value(text)
        return _truncate(text)

    rows = [(r, shown(r)) for r in resolved]
    owners = {r.param.feature for r in resolved}

    click.echo()
    click.secho(
        f"  {product}  [{env}]  {len(resolved)} parameter(s) of "
        f"{len(owners)} feature(s)",
        bold=True,
    )
    click.echo(
        click.style("  environment: ", dim=True)
        + (env_file if environment else f"{env_file} (not there, so none)")
    )
    click.echo()

    if not rows:
        click.secho(
            "  No feature of the product declares a [tool.splent.config_schema].",
            fg="yellow",
        )
    else:
        col_key = max(len("KEY"), *(len(r.param.key) for r, _ in rows)) + 2
        col_val = max(len("VALUE"), *(len(text) for _, text in rows))
        col_layer = len(ENVIRONMENT)
        click.secho(
            f"  {'KEY':<{col_key}}  {'VALUE':<{col_val}}  {'LAYER':<{col_layer}}  BIND",
            fg="cyan",
        )
        click.echo("  " + "─" * (col_key + col_val + col_layer + 16))
        current = None
        for r, text in rows:
            if r.param.feature != current:
                current = r.param.feature
                click.secho(f"  {r.param.short}", bold=True)
            layer = click.style(
                f"{r.layer:<{col_layer}}", fg=_LAYER_COLORS.get(r.layer, "white")
            )
            bind = click.style(r.param.bind, fg="bright_black")
            click.echo(
                f"    {r.param.key:<{col_key - 2}}  {text:<{col_val}}  {layer}  {bind}"
            )

    asked = [worked[r.param.key] for r in resolved if r.param.key in worked]
    if any(w.sources for w in asked):
        click.echo()
        click.secho("  Worked out from what the features ask:", bold=True)
        for w in asked:
            if not w.sources:
                continue
            click.echo(f"    {w.key}")
            for owner, what in w.sources:
                click.echo("      " + click.style(f"{owner}  ", dim=True) + what)
    if refused:
        click.echo()
        click.secho(f"  ✗  {refused}", fg="red")

    drifted = [r for r in resolved if r.drift]
    if drifted:
        click.echo()
        click.secho(
            "  ⚠  Drift, the environment overrides what the product decides:",
            fg="yellow",
            bold=True,
        )
        for r in drifted:
            click.echo(f"     {r.param.key} ({r.param.short})")

    problems = [r for r in resolved if r.problem]
    if problems:
        click.echo()
        for r in problems:
            click.secho(f"  ✗  {r.param.key} ({r.param.short}): {r.problem}", fg="red")

    without = sorted(
        f.short
        for f in features
        if f.found and not f.has_schema and (not only or f.name in features_shown)
    )
    if without:
        click.echo()
        click.secho(
            "  Without a [tool.splent.config_schema], so not listed: "
            + ", ".join(without),
            fg="bright_black",
        )
    if any(r.param.bind == "runtime" for r in resolved):
        click.secho(
            "  A runtime parameter may be changed in the settings panel, which is "
            "not read here.",
            fg="bright_black",
        )
    if masked:
        click.secho(
            "  Secret values are masked, use --show-secrets to reveal them.",
            fg="bright_black",
        )
    click.echo()


cli_command = product_params
