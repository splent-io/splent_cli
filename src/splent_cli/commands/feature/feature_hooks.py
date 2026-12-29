"""
splent feature:hooks

List all template hook registrations declared in a feature's hooks.py.
"""

import json
import os
import click
from pathlib import Path

from splent_cli.utils.feature_package import package_dir
from splent_cli.services import context
from splent_cli.commands.feature.feature_hook_add import parse_hooks
from splent_cli.utils.feature_utils import local_ref, normalize_namespace
from splent_cli.utils.cache_utils import features_cache


DEFAULT_NAMESPACE = os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io")


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


def _resolve_feature(
    feature_ref: str, workspace: str
) -> tuple[Path, str, str, str | None]:
    """
    Resolve a feature_ref to (cache_path, ns, name, version).

    Accepts:
      splent_feature_auth
      splent-io/splent_feature_auth
      splent_feature_auth@v1.1.1
      splent-io/splent_feature_auth@v1.1.1
      github.com/acme/splent_feature_x@v1.0.0 (the host is noted, not kept)
    """
    base, _, version = local_ref(feature_ref, note=True).partition("@")
    version = version or None

    if "/" in base:
        ns_raw, name = base.split("/", 1)
        ns = normalize_namespace(ns_raw)
    else:
        ns = DEFAULT_NAMESPACE
        name = base

    cache_root = features_cache(workspace, ns)

    if version:
        candidate = cache_root / f"{name}@{version}"
        if candidate.exists():
            return candidate, ns, name, version
        raise SystemExit(
            f"❌ Versioned feature not found in cache: {candidate}\n"
            f"   Run: splent feature:attach {ns.replace('_', '-')}/{name} {version}"
        )

    # Editable feature at workspace root
    ws_root = Path(workspace) / name
    if ws_root.exists():
        return ws_root, ns, name, None

    # Legacy: editable in cache
    candidate = cache_root / name
    if candidate.exists():
        return candidate, ns, name, None

    raise SystemExit(
        f"❌ Feature not found at workspace root or cache: {name}\n"
        f"   Run: splent feature:create {ns.replace('_', '-')}/{name}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Command
# ─────────────────────────────────────────────────────────────────────────────


@click.command(
    "feature:hooks",
    short_help="List template hooks registered by a feature.",
)
@click.argument("feature_ref")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON array.")
@context.requires_product
def feature_hooks(feature_ref, as_json):
    """
    List all template hook registrations declared in a feature's hooks.py.

    \b
    FEATURE_REF accepts:
      splent_feature_auth
      splent-io/splent_feature_auth
      splent_feature_auth@v1.1.1

    Example:
      splent feature:hooks splent_feature_auth
    """
    workspace = str(context.workspace())
    cache_path, ns, name, version = _resolve_feature(feature_ref, workspace)

    hooks_path = package_dir(cache_path, name, ns) / "hooks.py"
    hooks = [{"slot": slot, "function": func} for slot, func in parse_hooks(hooks_path)]

    if as_json:
        click.echo(json.dumps(hooks, indent=2))
        return

    label = f"{name}@{version}" if version else name

    click.echo()
    click.echo(click.style(f"  Template hooks · {label}", bold=True))
    click.echo(click.style(f"  {'─' * 60}", fg="bright_black"))

    if not hooks:
        if not hooks_path.exists():
            click.echo(click.style("  hooks.py not found.", fg="yellow"))
        else:
            click.echo("  No hooks registered.")
    else:
        click.echo(f"  {'Slot':<42} Function")
        click.echo(click.style(f"  {'─' * 60}", fg="bright_black"))
        for h in hooks:
            click.echo(f"  {h['slot']:<42} {h['function']}")

    click.echo()
    click.echo(
        click.style("  Manage hooks with:", fg="bright_black")
        + f"  splent feature:hook-add {name} <slot> <function>"
    )
    click.echo()


cli_command = feature_hooks
