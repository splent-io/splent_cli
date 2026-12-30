"""
Shared utilities for template drift detection and sync (product:drift,
product:sync-template, feature:drift, feature:sync-template).
"""

from splent_cli.services import host_ci
from splent_cli.utils.dependency_overrides import CLI_OVERRIDES
import difflib
import hashlib
import os
import re
import zlib
from pathlib import Path

import click

from jinja2 import Environment, FileSystemLoader, select_autoescape

from splent_cli.utils.running_version import cli_version
from splent_cli.utils import project_toml

CLI_VERSION = cli_version()


# ── Jinja helpers ─────────────────────────────────────────────────────────────


def _pascalcase(s: str) -> str:
    return "".join(word.capitalize() for word in s.split("_"))


def setup_jinja_env() -> Environment:
    from splent_cli.utils.path_utils import PathUtils

    env = Environment(
        loader=FileSystemLoader(searchpath=PathUtils.get_splent_cli_templates_dir()),
        autoescape=select_autoescape(["html", "xml", "j2"]),
    )
    env.filters["pascalcase"] = _pascalcase
    return env


def render_template(template_name: str, ctx: dict) -> str:
    """Render a Jinja template and return the result as a string.

    A forge workflow comes out with its generated mark on the first line,
    see :func:`stamp_generated`.
    """
    env = setup_jinja_env()
    return finish_rendering(template_name, env.get_template(template_name).render(ctx))


def finish_rendering(template_name: str, rendered: str) -> str:
    """What a product file rendered from ``template_name`` holds."""
    content = rendered + "\n"
    if template_name in STAMPED_TEMPLATES:
        content = stamp_generated(content)
    return content


# ── Generated mark ────────────────────────────────────────────────────────────
# The forge workflows depend on the product's features (the servers of the
# test job), so the commands that change the features rewrite them, as
# product:sync-template --ci would. Only a file SPLENT wrote and nobody edited
# since may be rewritten that way. Its first line says so, with the sha256 of
# the rest of the file: an edit anywhere else no longer matches it.

GENERATED_MARK = "# splent-generated sha256 "
_GENERATED_LINE = re.compile(r"^# splent-generated sha256 ([0-9a-f]{64})$")


def stamp_generated(content: str) -> str:
    """``content`` with the generated mark in front of it."""
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return f"{GENERATED_MARK}{digest}\n{content}"


def generated_untouched(text: str) -> bool | None:
    """True for a file as SPLENT wrote it, False for one with the mark that
    was edited since, None for one without the mark (an older CLI wrote it,
    or somebody replaced it)."""
    first, _, rest = text.replace("\r\n", "\n").partition("\n")
    match = _GENERATED_LINE.match(first.strip())
    if not match:
        return None
    return hashlib.sha256(rest.encode("utf-8")).hexdigest() == match.group(1)


# ── Template context builders ─────────────────────────────────────────────────


#: When the scheduled feature-upgrade workflow runs, unless the product sets
#: upgrade_schedule under [tool.splent.ci]. Mondays at 06:00 UTC.
DEFAULT_UPGRADE_SCHEDULE = "0 6 * * *"

#: The branch whose pushes the validate workflow checks, unless the product
#: sets branch under [tool.splent.ci], for a repository whose default branch
#: is another (master).
DEFAULT_CI_BRANCH = "main"
_CI_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")

#: The Ruff the product's CI lints with: the one the CLI itself pins (dev
#: extra in its pyproject.toml), so a product formatted with `splent lint
#: --fix` passes there.
CI_RUFF_VERSION = "0.11.8"


def _name_of(folder: str) -> str:
    """The name of the product checked out in *folder*: its [project].name."""
    from pathlib import Path

    from splent_cli.utils.path_utils import PathUtils
    from splent_cli.utils.workspace_entities import product_at

    workspace = PathUtils.get_working_dir()
    product = product_at(Path(workspace) / folder) if workspace else None
    return product.name if product else folder


def product_ctx(product_folder: str) -> dict:
    """What the product templates are rendered with, for the product in
    *product_folder*. Its name comes from its pyproject, not the folder."""
    from splent_cli.utils.workspace_entities import docker_name

    product_name = _name_of(product_folder)
    offset = zlib.crc32(product_name.encode("utf-8")) % 1000

    # Read spl and the CI settings from product's pyproject if available
    spl_name = ""
    upgrade_schedule = DEFAULT_UPGRADE_SCHEDULE
    ci_branch = DEFAULT_CI_BRANCH
    workspace = None
    data: dict = {}
    try:
        from splent_cli.utils.path_utils import PathUtils

        workspace = PathUtils.get_working_dir()
        pyproject = os.path.join(workspace, product_folder, "pyproject.toml")
        try:
            with open(pyproject, "rb") as f:
                data = project_toml.load(f)
        except OSError:
            data = {}
        spl_name = data.get("tool", {}).get("splent", {}).get("spl", "")
        ci = data.get("tool", {}).get("splent", {}).get("ci", {})
        if isinstance(ci, dict) and str(ci.get("upgrade_schedule") or "").strip():
            upgrade_schedule = str(ci["upgrade_schedule"]).strip()
        if isinstance(ci, dict) and _CI_BRANCH.fullmatch(str(ci.get("branch") or "")):
            ci_branch = str(ci["branch"])
    except Exception:
        data = data if isinstance(data, dict) else {}

    # The test job and the servers it runs for the features, see
    # splent_cli.utils.ci_services.
    from splent_cli.utils.ci_services import ci_test_context

    ci_context = ci_test_context(workspace, product_folder, data)

    return {
        "product_name": product_name,
        # Containers, images and Compose names: Docker's rules for a name.
        "product_docker": docker_name(product_name),
        "pascal_name": _pascalcase(product_name),
        "web_port": 5000 + offset,
        "db_port": 33060 + offset,
        "redis_port": 6379 + offset,
        "mailhog_port_one": 8025 + offset,
        "mailhog_port_two": 1025 + offset,
        "cli_version": CLI_VERSION,
        "network_name": "splent_network",
        "spl_name": spl_name,
        **host_ci.context(),
        "upgrade_schedule": upgrade_schedule,
        "ci_branch": ci_branch,
        **ci_context,
        "ruff_version": CI_RUFF_VERSION,
        "cli_overrides": CLI_OVERRIDES,
        # Production persistence context, mirroring product:create. The prod
        # compose template is not drift-synced, but keeping both contexts in
        # step means any template renders the same from either path.
        "uploads_volume": True,
        "protected_uploads_dir": f"/workspace/{product_name}/protected_uploads",
        "archive_dir": f"/workspace/{product_name}/archive",
    }


def product_ci_ctx(product_folder: str) -> dict:
    """:func:`product_ctx` for the CI files, which are those of the host the
    product lives on. That takes asking git, and no other file needs it."""
    return {
        **product_ctx(product_folder),
        **host_ci.context(_ci_host_of(product_folder)),
    }


def _ci_host_of(product_folder: str):
    from splent_cli.utils.path_utils import PathUtils

    return host_ci.host_of(Path(PathUtils.get_working_dir() or ".") / product_folder)


def feature_ctx(org_safe: str, feature_name: str, frontend: bool = False) -> dict:
    short_name = feature_name
    if short_name.startswith("splent_feature_"):
        short_name = short_name[len("splent_feature_") :]
    return {
        "feature_name": feature_name,
        "short_name": short_name,
        "org_safe": org_safe,
        "feature_import": f"{org_safe}.{feature_name}",
        "cli_version": CLI_VERSION,
        # A feature with frontend/ of its own (SD-01) gets the frontend
        # variants of .gitignore and MANIFEST.in.
        "frontend": frontend,
    }


# ── Diff helper ───────────────────────────────────────────────────────────────


#: One variable of an env file, set or commented out as a suggestion.
_ENV_KEY = re.compile(r"^(?:#\s?)?([A-Z][A-Z0-9_]*)=")


def _env_blocks(text: str) -> list[tuple[str, str]]:
    """Each variable of an env file with the comment that explains it."""
    blocks, pending = [], []
    for line in text.splitlines():
        key = _ENV_KEY.match(line)
        if key:
            blocks.append((key.group(1), "\n".join([*pending, line])))
            pending = []
        elif line.startswith("#"):
            pending.append(line)
        else:
            pending = []
    return blocks


def owned_text(path: Path, expected: str) -> str:
    """What syncing *path* with its template leaves in it.

    A script or a Dockerfile is the template. An env example is the product's:
    it holds the values of its deployment, so it keeps every line and only
    gains the variables it lacks.
    """
    if not path.name.startswith(".env."):
        return expected
    try:
        current = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return expected
    has = {key for key, _ in _env_blocks(current)}
    missing = [block for key, block in _env_blocks(expected) if key not in has]
    if not missing:
        return current
    return "\n\n".join([current.rstrip("\n"), *missing]).lstrip("\n") + "\n"


#: What older templates wrote in .gitignore and the current one does not.
_IGNORED_BEFORE = frozenset(
    {"*.bundle.js", "*.bundle.js.map", "*.map", "*.mo", "build/", "dist/"}
)


def _rules(text: str) -> list[str]:
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _own_rule(name: str, rule: str, template: list[str]) -> bool:
    """Whether the developer added RULE, which the TEMPLATE does not have."""
    if rule in template:
        return False
    if name == ".gitignore":
        return rule not in _IGNORED_BEFORE
    verb, *rest = rule.split()
    if verb != "recursive-include" or not rest:
        return True
    # What older templates listed is under a folder the current one takes.
    folders = {r.split()[1] for r in template if r.startswith("recursive-include ")}
    return not any(rest[0] == f or rest[0].startswith(f + "/") for f in folders)


def with_own_rules(path: Path, expected: str) -> str:
    """The text of the template for MANIFEST.in or .gitignore, and after it
    the rules the developer added to the file at PATH. Without them a file
    the package needs would stop travelling in it, and nothing would say so.
    """
    if path.name not in ("MANIFEST.in", ".gitignore"):
        return expected
    try:
        current = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return expected
    template = _rules(expected)
    own = [r for r in _rules(current) if _own_rule(path.name, r, template)]
    if not own:
        return expected
    return "\n".join([expected.rstrip("\n"), "", "# This feature's own.", *own, ""])


def file_diff(path: Path, expected: str) -> list[str] | None:
    """Return unified diff lines if file differs from expected, else None."""
    try:
        current = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if current == expected:
        return None
    return list(
        difflib.unified_diff(
            current.splitlines(keepends=True),
            expected.splitlines(keepends=True),
            fromfile=f"{path.name} (current)",
            tofile=f"{path.name} (template)",
        )
    )


def print_diff_lines(diff: list[str]) -> None:
    """Print the lines of a :func:`file_diff`, indented and coloured."""
    for line in diff:
        line = line.rstrip()
        if line.startswith("+++") or line.startswith("---"):
            click.secho("        " + line, fg="bright_black")
        elif line.startswith("+"):
            click.secho("        " + line, fg="green")
        elif line.startswith("-"):
            click.secho("        " + line, fg="red")
        elif line.startswith("@@"):
            click.secho("        " + line, fg="cyan")
        else:
            click.echo("        " + line)


def count_changed_lines(diff: list[str]) -> int:
    return len(
        [
            line
            for line in diff
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
        ]
    )


# ── Stored version reader ─────────────────────────────────────────────────────


def get_stored_cli_version(pyproject_path: Path) -> str | None:
    """Read the cli_version stored in [tool.splent] from a pyproject.toml."""
    try:
        with open(pyproject_path, "rb") as f:
            data = project_toml.load(f)
        return data.get("tool", {}).get("splent", {}).get("cli_version")
    except Exception:
        return None


# ── Product directory checks ──────────────────────────────────────────────────
# product:create --force, product:sync-template and product:drift write into or
# replace <workspace>/<name>. They must only ever touch a product, never the
# framework, the CLI or a feature that happens to sit in the same workspace.

# Names that belong to SPLENT's own repositories, never to a product.
RESERVED_REPO_NAMES = frozenset({"splent_framework", "splent_cli", "splent_docs"})
RESERVED_REPO_PREFIXES = ("splent_feature_", "splent_spl_")


def is_reserved_repo_name(name: str) -> bool:
    """True for the name of a SPLENT repository (framework, CLI, feature, SPL)."""
    return name in RESERVED_REPO_NAMES or name.startswith(RESERVED_REPO_PREFIXES)


def not_a_product_reason(product_dir: Path) -> str | None:
    """Why ``product_dir`` is not a SPLENT product, or None when it is one.

    A product's pyproject.toml has a [tool.splent] table. A feature's has one
    too, but it also declares [tool.splent.contract], which no product does.
    """
    import tomllib

    pyproject = Path(product_dir) / "pyproject.toml"
    if not pyproject.is_file():
        return "it has no pyproject.toml"
    try:
        with open(pyproject, "rb") as f:
            data = project_toml.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return "its pyproject.toml cannot be read"
    splent = data.get("tool", {}).get("splent")
    if not isinstance(splent, dict):
        return "its pyproject.toml has no [tool.splent] table"
    if "contract" in splent:
        return "its pyproject.toml declares [tool.splent.contract], so it is a feature"
    return None


def resolve_product_dir(workspace: Path, product_name: str) -> Path:
    """Return <workspace>/<product_name> once it is known to be a product.

    Raises ClickException for a name that is not a product name, a path that
    leaves the workspace, a missing directory or one that is not a product.
    """
    import click

    from splent_cli.commands.product.product_create import validate_product_name

    validate_product_name(product_name)
    workspace = Path(workspace).resolve()
    product_path = workspace / product_name
    if not product_path.is_dir():
        raise click.ClickException(f"Product '{product_name}' not found.")
    if product_path.resolve().parent != workspace:
        raise click.ClickException(
            f"'{product_name}' does not resolve to a directory directly under "
            f"the workspace ({workspace})."
        )
    if is_reserved_repo_name(product_name):
        raise click.ClickException(
            f"'{product_name}' is the name of a SPLENT repository, not a product."
        )
    reason = not_a_product_reason(product_path)
    if reason:
        raise click.ClickException(
            f"'{product_name}' is not a SPLENT product: {reason}."
        )
    return product_path


# ── Product file groups ───────────────────────────────────────────────────────
# Maps relative path (from product root) → Jinja template name.
# {name} in the key is replaced with the actual product name at runtime.

PRODUCT_GROUPS: dict[str, dict[str, str]] = {
    "scripts": {
        "scripts/00_core_requirements_dev.sh": "product/product_00_core_requirements_dev.sh.j2",
        "scripts/00_install_features.sh": "product/product_00_install_features.sh.j2",
        "scripts/01_compile_assets.sh": "product/product_01_compile_assets.sh.j2",
        "scripts/02_0_db_wait_connection.sh": "product/product_02_0_db_wait_connection.sh.j2",
        "scripts/02_1_db_create_db_test.sh": "product/product_02_1_db_create_db_test.sh.j2",
        "scripts/02_2_db_create_splent_migrations.sh": "product/product_02_2_db_create_splent_migrations.sh.j2",
        "scripts/03_initialize_migrations.sh": "product/product_03_initialize_migrations.sh.j2",
        "scripts/04_handle_migrations.sh": "product/product_04_handle_migrations.sh.j2",
        "scripts/05_0_start_app_dev.sh": "product/product_05_0_start_app_dev.sh.j2",
        "scripts/05_1_start_app_prod.sh": "product/product_05_1_start_app_prod.sh.j2",
    },
    "entrypoints": {
        "entrypoints/entrypoint.dev.sh": "product/product_entrypoint.dev.sh.j2",
        "entrypoints/entrypoint.prod.sh": "product/product_entrypoint.prod.sh.j2",
    },
    "docker": {
        "docker/Dockerfile.{name}.dev": "product/product_Dockerfile.dev.j2",
        "docker/Dockerfile.{name}.dev.dockerignore": "product/product_Dockerfile.dev.dockerignore.j2",
        "docker/Dockerfile.{name}.prod": "product/product_Dockerfile.prod.j2",
        # Keeps the env files (credentials) out of the image
        # product:release pushes, and the development links and the deploy
        # bundle out of its context, which is the product's repository.
        "docker/Dockerfile.{name}.prod.dockerignore": "product/product_Dockerfile.prod.dockerignore.j2",
        "docker/.env.dev.example": "product/product_.env.dev.example.j2",
        "docker/.env.prod.example": "product/product_.env.prod.example.j2",
    },
}


def product_groups(product_folder: str) -> dict[str, dict[str, str]]:
    """Every group of files SPLENT owns in the product, with the CI files of
    the host it lives on."""
    ci = host_ci.product_files(_ci_host_of(product_folder))
    return {**PRODUCT_GROUPS, "ci": ci}


def validate_workflow(product_folder: str) -> str:
    """The CI file whose test job follows the features."""
    return next(iter(host_ci.product_files(_ci_host_of(product_folder))))


#: The templates whose files carry the generated mark.
STAMPED_TEMPLATES = host_ci.TEMPLATES

GROUP_LABELS = {
    "scripts": "scripts/",
    "entrypoints": "entrypoints/",
    "docker": "docker/",
    "ci": "CI",
}


def resolve_product_rel(rel_tpl: str, product_folder: str) -> str:
    """The file a template renders to in the product of *product_folder*.

    ``{name}`` is the product's name (docker/Dockerfile.<name>.dev), which
    need not be its folder's.
    """
    return rel_tpl.replace("{name}", _name_of(product_folder))


# ── Feature file groups ───────────────────────────────────────────────────────
# Maps relative path (from feature cache root) → Jinja template name.
# {org} and {name} are replaced at runtime.

FEATURE_FILES: dict[str, str] = {
    ".gitignore": "feature/feature_.gitignore.j2",
    "MANIFEST.in": "feature/feature_MANIFEST.in.j2",
    "src/{org}/{name}/assets/js/webpack.config.js": "feature/feature_webpack.config.js.j2",
}


# A feature with frontend/ of its own builds with the preset of the SPLENT
# toolchain, so there is no webpack.config.js of its for SPLENT to own, and
# frontend/.npmrc is SPLENT's instead.
FRONTEND_FEATURE_FILES: dict[str, str] = {
    ".gitignore": "feature/feature_.gitignore.j2",
    "MANIFEST.in": "feature/feature_MANIFEST.in.j2",
    "frontend/.npmrc": "feature/feature_frontend.npmrc.j2",
}


def feature_files(feature_root) -> tuple[dict[str, str], dict]:
    """The scaffold files SPLENT owns in the feature at FEATURE_ROOT, and
    whether it has frontend/ of its own: ``(files, extra context)``."""
    from splent_cli.services import frontend

    if frontend.declares(feature_root):
        return FRONTEND_FEATURE_FILES, {"frontend": True}
    return FEATURE_FILES, {}


def resolve_feature_rel(rel_tpl: str, org_safe: str, feature_name: str) -> str:
    return rel_tpl.replace("{org}", org_safe).replace("{name}", feature_name)
