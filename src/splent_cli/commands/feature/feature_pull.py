import subprocess
import click
from pathlib import Path
from splent_cli.services import context
from splent_cli.utils.feature_utils import (
    editable_feature_dirs,
    get_normalize_feature_name_in_splent_format,
    local_ref,
    normalize_namespace,
)


def _git_pull(path: Path) -> tuple:
    """Run git pull in path. Returns (success, message)."""
    git_dir = path / ".git"
    if not git_dir.exists():
        return False, "not a git repo"
    try:
        r = subprocess.run(
            ["git", "-C", str(path), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = r.stdout.strip() or r.stderr.strip()
        return r.returncode == 0, output
    except subprocess.TimeoutExpired:
        return False, "timed out"
    except FileNotFoundError:
        return False, "git not found"


@click.command(
    "feature:pull",
    short_help="Git pull on one or all editable features at the workspace root.",
)
@click.argument("feature_ref", required=False)
@context.requires_product
def feature_pull(feature_ref):
    """
    Run git pull on the editable features, the checkouts at the workspace root.

    \b
    With no arguments, pulls all editable features.
    With FEATURE_REF (e.g. splent_io/splent_feature_auth), pulls only that one.
    """
    workspace = context.workspace()

    # Editable copies live at the workspace root. This used to walk
    # .splent_cache/features/ for directories without a version, where they
    # were kept before, and so always found nothing.
    all_features = [
        (ns, name, Path(path)) for ns, name, path in editable_feature_dirs(workspace)
    ]

    if not all_features:
        click.secho("ℹ️  No editable features at the workspace root.", fg="yellow")
        return

    if feature_ref:
        ns_filter = None
        name_filter = local_ref(feature_ref, note=True)
        if "/" in name_filter:
            ns_filter, name_filter = name_filter.split("/", 1)
            ns_filter = normalize_namespace(ns_filter)
        name_filter = get_normalize_feature_name_in_splent_format(name_filter)

        targets = [
            f
            for f in all_features
            if f[1] == name_filter and (ns_filter is None or f[0] == ns_filter)
        ]
        if not targets:
            click.secho(
                f"⚠️  No editable copy of '{feature_ref}' at the workspace root.",
                fg="yellow",
            )
            return
    else:
        targets = all_features

    click.secho(f"Pulling {len(targets)} editable feature(s):\n", fg="cyan")

    ok = 0
    for ns, name, path in targets:
        success, msg = _git_pull(path)
        label = click.style(f"{ns}/{name}", bold=True)
        if success:
            status = click.style("✔", fg="green")
            ok += 1
        else:
            status = click.style("✖", fg="red")
        click.echo(f"  {status}  {label}  {msg}")

    total = len(targets)
    click.echo()
    click.secho(
        f"{ok}/{total} pulled successfully.",
        fg="green" if ok == total else "yellow",
    )

    if ok < total:
        raise SystemExit(1)


cli_command = feature_pull
