from pathlib import Path
import click
from splent_cli.utils.feature_utils import get_normalize_feature_name_in_splent_format
from splent_cli.services import context
from splent_cli.utils.git import git
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import unpinned


def _find_feature_root(pkg: str, workspace: Path, product: str) -> Path | None:
    # 1. Product symlinks
    features_base = workspace / product / "features"
    if features_base.is_dir():
        for ns_dir in features_base.iterdir():
            if not ns_dir.is_dir():
                continue
            for entry in ns_dir.iterdir():
                if unpinned(entry.name) == pkg:
                    return entry.resolve()

    # 2. Cache directly
    cache_root = features_cache(workspace)
    if cache_root.is_dir():
        for ns_dir in cache_root.iterdir():
            if not ns_dir.is_dir():
                continue
            for entry in ns_dir.iterdir():
                if entry.is_dir() and unpinned(entry.name) == pkg:
                    return entry

    # 3. Its working copy at the workspace root, found by what it holds
    from splent_cli.utils.feature_utils import editable_feature_dir

    path = editable_feature_dir(workspace, pkg)
    return Path(path) if path else None


@click.command(
    "feature:git",
    short_help="Run a git command inside a feature's directory.",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.argument("feature_ref")
@click.argument("git_args", nargs=-1, type=click.UNPROCESSED)
def feature_git(feature_ref, git_args):
    """
    Run any git command inside the resolved feature directory.

    \b
    FEATURE_REF  Feature name (e.g. auth, splent_feature_auth)
    GIT_ARGS     Any git subcommand and its arguments

    Examples:
        splent feature:git auth status
        splent feature:git auth commit -m "fix test patch path"
        splent feature:git auth push
        splent feature:git auth log --oneline -5
        splent feature:git auth diff HEAD~1
    """
    workspace = context.workspace()
    product = context.require_app()

    if not git_args:
        click.secho("❌ No git command provided.", fg="red")
        raise SystemExit(1)

    pkg = get_normalize_feature_name_in_splent_format(feature_ref)
    root = _find_feature_root(pkg, workspace, product)

    if not root:
        click.secho(f"❌ Feature '{pkg}' not found in cache or workspace.", fg="red")
        raise SystemExit(1)

    click.secho(f"  📁 {root}", fg="bright_black")
    # The user's own git command: its output is theirs and it takes its time.
    result = git(root, *git_args, capture=False, timeout=None)
    raise SystemExit(result.returncode)


cli_command = feature_git
