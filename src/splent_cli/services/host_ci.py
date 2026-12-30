"""The continuous integration of the host a repository lives on.

Each host reads its CI from files of its own, and SPLENT writes the ones of
the host that has the repository. The rest of the CLI asks here which files
those are and never which host it is.
"""

from __future__ import annotations

from pathlib import Path

from splent_cli.utils import forge

_VALIDATE = "product/product_ci_validate.yml.j2"
_UPGRADE = "product/product_ci_upgrade.yml.j2"
_GITLAB = "product/product_gitlab_ci.yml.j2"
_FEATURE = "feature/feature_ci.yml.j2"
_FEATURE_GITLAB = "feature/feature_gitlab_ci.yml.j2"

#: The templates of the files written here.
TEMPLATES = frozenset({_VALIDATE, _UPGRADE, _GITLAB, _FEATURE, _FEATURE_GITLAB})

#: The workflow that releases a line, and the one that upgrades a product.
LINE_WORKFLOW = "splent-line.yml"
UPGRADE_WORKFLOW = "splent-upgrade.yml"

#: Where GitLab starts. The repository's own file, which includes SPLENT's.
GITLAB_ROOT = ".gitlab-ci.yml"


def host_of(folder: Path) -> forge.Forge:
    """The host whose CI checks the repository at *folder*: the one it lives
    on, or the default one while it lives on none."""
    from splent_cli.services import release

    home = release.home(str(folder))
    return forge.for_host(home.host) if home else forge.default()


def context(host: forge.Forge | None = None) -> dict:
    """What the templates need to know of the host that runs them, the
    default one unless it is said, and of the one the features come from."""
    host = host or forge.default()
    return {
        "forge_host": forge.default().host,
        "ci_host": host.host,
        "ci_api": host.api,
        "on_github": host.is_github,
        "host_token_var": forge.token_env_for(host.host),
    }


def folder(host: forge.Forge) -> str:
    """Where *host* looks for the files SPLENT writes."""
    if host.is_gitlab:
        return ".gitlab/ci"
    return ".github/workflows" if host.is_github else ".forgejo/workflows"


def product_files(host: forge.Forge | None = None) -> dict[str, str]:
    """The CI files of a product on *host*, the default one unless it is
    said, and their templates. The first one runs the tests."""
    host = host or forge.default()
    where = folder(host)
    if host.is_gitlab:
        return {f"{where}/splent.yml": _GITLAB}
    return {
        f"{where}/splent-validate.yml": _VALIDATE,
        f"{where}/{UPGRADE_WORKFLOW}": _UPGRADE,
    }


def feature_files(host: forge.Forge) -> dict[str, str]:
    """The CI file of a feature on *host*, and its template."""
    if host.is_gitlab:
        return {f"{folder(host)}/splent.yml": _FEATURE_GITLAB}
    return {f"{folder(host)}/splent-feature.yml": _FEATURE}


def connect(product_path: Path) -> str | None:
    """Make the host read SPLENT's file when it only looks for one of the
    repository's own. Returns what to tell the developer.

    That file is written when there is none, and never changed.
    """
    from splent_cli.utils.io_utils import atomic_write

    ours = ".gitlab/ci/splent.yml"
    if not (product_path / ours).is_file():
        return None
    root = product_path / GITLAB_ROOT
    if not root.exists():
        atomic_write(root, f"include:\n  - local: {ours}\n")
        return f"{GITLAB_ROOT} runs {ours}."
    if ours in root.read_text(encoding="utf-8", errors="replace"):
        return None
    return (
        f"{GITLAB_ROOT} is yours and does not run {ours}. "
        f"Add it with include: [{{local: {ours}}}]."
    )


def runs(path: str) -> bool:
    """Whether a host takes what it runs by itself from *path*, any of them:
    a repository may have the files of more than one."""
    return path.startswith(
        (".forgejo/", ".gitea/", ".github/", ".gitlab/", ".gitlab-ci.yml")
    )


def line_file(host: forge.Forge) -> tuple[str, str]:
    """The CI file of a line on *host*, and its template."""
    if host.is_gitlab:
        return f"{folder(host)}/splent.yml", "spl/spl_gitlab_ci.yml.j2"
    return f"{folder(host)}/{LINE_WORKFLOW}", "spl/spl_ci.yml.j2"


def schedules_itself(host: forge.Forge) -> bool:
    """Whether the CI file says when it runs. On the others it is set in the
    project."""
    return not host.is_gitlab


def docker_runner(host: forge.Forge) -> str:
    """The label of a runner that gives its jobs Docker, "" where any does."""
    if host.is_gitlab:
        return ""
    return "ubuntu-latest" if host.is_github else "lab"
