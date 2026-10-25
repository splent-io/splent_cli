import os
import shutil
import subprocess
from pathlib import Path
import click
from jinja2 import Environment, FileSystemLoader, select_autoescape
from splent_cli.utils.path_utils import PathUtils
from splent_cli.utils.feature_utils import (
    normalize_namespace,
    require_valid_feature_ref,
)
from splent_cli.services import context
from splent_cli.utils.feature_naming import product_suffix, product_suffix_message

from splent_cli.utils.running_version import cli_version as _running_cli_version

_CLI_VERSION = _running_cli_version()


FEATURE_TYPES = ("full", "light", "config", "service")

FEATURE_TYPE_HELP = {
    "full": "Complete domain feature (models, routes, services, hooks, templates, migrations, tests)",
    "light": "Lightweight feature (routes, hooks, templates, tests, no models or migrations)",
    "config": "Infrastructure feature (config.py only, no routes, services or UI)",
    "service": "Service feature (services, config, commands, signals, tests, no UI)",
}


def pascalcase(s):
    return "".join(word.capitalize() for word in s.split("_"))


def setup_jinja_env():
    env = Environment(
        loader=FileSystemLoader(searchpath=PathUtils.get_splent_cli_templates_dir()),
        autoescape=select_autoescape(["html", "xml", "j2"]),
    )
    env.filters["pascalcase"] = pascalcase
    return env


def render_and_write_file(env, template_name, filename, context):
    """Render a Jinja template and write the result to disk."""
    content = env.get_template(template_name).render(context) + "\n"
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    with open(filename, "w") as f:
        f.write(content)


# Written verbatim (never through Jinja) next to pyproject.toml, which names
# them as the feature's license files.
LICENSE_FILES = {
    "COPYING": "licenses/COPYING",
    "COPYING.LESSER": "licenses/COPYING.LESSER",
}


def write_license_files(feature_dir: str) -> None:
    """The texts of LGPL-3.0-or-later, the license a new feature starts with."""
    templates = PathUtils.get_splent_cli_templates_dir()
    for filename, source in LICENSE_FILES.items():
        shutil.copyfile(
            os.path.join(templates, source), os.path.join(feature_dir, filename)
        )


# Lines earlier releases of the scaffold wrote another way, by what the
# scaffold writes now. A file that is still exactly an earlier scaffold is as
# untouched as one written today, and feature:clean and feature:refine have
# to recognise it as such.
SCAFFOLD_EARLIER_LINES = {
    '    """An example command. Replace it with your own."""': (
        '    """Example command \u2014 replace with your own."""'
    ),
    "# Used once the feature reads environment variables below.\n"
    "import os  # noqa: F401": (
        "import os  # noqa: F401 \u2014 used when adding env vars below"
    ),
    "relationships work correctly, without going through HTTP.": (
        "relationships work correctly \u2014 without going through HTTP."
    ),
}


def earlier_scaffold(text: str) -> str:
    """``text`` as an earlier release of the scaffold wrote it."""
    for current, earlier in SCAFFOLD_EARLIER_LINES.items():
        text = text.replace(current, earlier)
    return text


def _git(path: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=path, capture_output=True, text=True, check=False
    )


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else "no output"


def init_git_repository(feature_dir: str, feature_name: str) -> tuple[str, str]:
    """Make the new feature a git repository with the scaffold committed.

    A release commits the version bump, tags it and pushes both, so a
    feature has to be a repository of its own before its first release, and
    nothing made it one. Returns ``(state, detail)``:

    - ``committed``: on main, the scaffold its first commit (detail: sha)
    - ``staged``: on main, the scaffold staged but not committed, because
      git has no identity or the commit failed (detail: why)
    - ``inside``: the directory already belongs to a repository (detail:
      its top level), which is left alone
    - ``no-git``: git is not installed
    - ``failed``: git init itself failed (detail: why)

    The commit uses the identity git is configured with (user.name and
    user.email). None is ever made up.
    """
    if shutil.which("git") is None:
        return "no-git", ""

    top = _git(feature_dir, "rev-parse", "--show-toplevel")
    if top.returncode == 0 and top.stdout.strip():
        return "inside", top.stdout.strip()

    init = _git(feature_dir, "init", "-q", "-b", "main")
    if init.returncode != 0:
        # git older than 2.28 has no -b
        init = _git(feature_dir, "init", "-q")
        if init.returncode == 0:
            _git(feature_dir, "symbolic-ref", "HEAD", "refs/heads/main")
    if init.returncode != 0:
        return "failed", _last_line(init.stderr or init.stdout)

    added = _git(feature_dir, "add", "-A")
    if added.returncode != 0:
        return "staged", _last_line(added.stderr or added.stdout)

    # user.useConfigOnly stops git from guessing an identity out of the user
    # and host names: only the configured one (or GIT_AUTHOR_*/GIT_COMMITTER_*
    # in the environment) is used.
    only_configured = ("-c", "user.useConfigOnly=true")
    if any(
        _git(feature_dir, *only_configured, "var", ident).returncode != 0
        for ident in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT")
    ):
        return "staged", "git has no user.name and user.email to commit with"

    commit = _git(
        feature_dir,
        *only_configured,
        "commit",
        "-q",
        "-m",
        f"feat: scaffold {feature_name} with splent feature:create",
    )
    if commit.returncode != 0:
        return "staged", _last_line(commit.stderr or commit.stdout)
    sha = _git(feature_dir, "rev-parse", "--short", "HEAD").stdout.strip()
    return "committed", sha


def _report_git(state: str, detail: str, feature_dir: str) -> None:
    if state == "committed":
        click.echo(
            click.style("     git  ", fg="cyan")
            + f"a repository on main, the scaffold its first commit ({detail})"
        )
    elif state == "staged":
        click.echo(
            click.style("     git  ", fg="cyan")
            + "a repository on main, with the scaffold staged and not committed"
        )
        click.secho(f"          {detail}.", fg="yellow")
        click.secho(
            "          Commit it yourself once git can, for example with\n"
            f"            git -C {feature_dir} commit -m 'feat: scaffold'",
            dim=True,
        )
    elif state == "inside":
        click.echo(
            click.style("     git  ", fg="cyan")
            + f"inside the repository at {detail}, so it has no repository of its own"
        )
    elif state == "no-git":
        click.secho(
            "     git  is not installed, so the feature is not a repository yet",
            fg="yellow",
        )
    elif state == "failed":
        click.secho(f"     git  init failed ({detail})", fg="yellow")


# The frontend bundle feature:create writes with --js, under the package.
JS_FILES = {
    "assets/js/scripts.js": "feature/feature_scripts.js.j2",
    "assets/js/webpack.config.js": "feature/feature_webpack.config.js.j2",
}

# What --frontend writes instead: the entry point under the package, and
# frontend/ at the root of the repository, whose package.json
# (services/frontend.py writes it) declares the bundle and its dependencies.
FRONTEND_SRC_FILES = {
    "assets/js/scripts.js": "feature/feature_frontend_scripts.js.j2",
}
FRONTEND_BASE_FILES = {
    "frontend/.npmrc": "feature/feature_frontend.npmrc.j2",
}


def _build_file_map(feature_type, short_name, docker=False, js=False, frontend=False):
    """Return (src_files, base_files) dicts for the given feature type.

    ``js`` adds the webpack entry point and config (JS_FILES). Code that
    recognises what feature:create wrote passes it: a feature created with
    --js, or by a CLI that always wrote them, has them. ``frontend`` adds the
    entry point and frontend/ of a feature built by the SPLENT toolchain.
    """
    T = "feature/"  # template prefix

    # ── Common to ALL types ──────────────────────────────────────────
    src_common = {
        "tests/conftest.py": f"{T}feature_tests_conftest.py.j2",
        "tests/unit/__init__.py": None,
        "tests/unit/test_services.py": f"{T}feature_tests_unit.py.j2",
    }
    base_common = {
        ".gitignore": f"{T}feature_.gitignore.j2",
        "MANIFEST.in": f"{T}feature_MANIFEST.in.j2",
        # pyproject.toml names it as the readme, and the package build reads
        # it as the long description PyPI shows. Without the file the build
        # warned and the published page was blank.
        "README.md": f"{T}feature_README.md.j2",
    }

    if feature_type == "full":
        src = {
            "__init__.py": f"{T}feature_init.py.j2",
            "config.py": f"{T}feature_config.py.j2",
            "routes.py": f"{T}feature_routes.py.j2",
            "models.py": f"{T}feature_models.py.j2",
            "repositories.py": f"{T}feature_repositories.py.j2",
            "services.py": f"{T}feature_services.py.j2",
            "forms.py": f"{T}feature_forms.py.j2",
            "seeders.py": f"{T}feature_seeders.py.j2",
            "hooks.py": f"{T}feature_hooks.py.j2",
            "signals.py": f"{T}feature_signals.py.j2",
            "commands.py": f"{T}feature_commands.py.j2",
            f"templates/{short_name}/index.html": f"{T}feature_templates_index.html.j2",
            "tests/integration/__init__.py": None,
            "tests/integration/test_repositories.py": f"{T}feature_tests_integration.py.j2",
            "tests/functional/__init__.py": None,
            "tests/functional/test_routes.py": f"{T}feature_tests_functional.py.j2",
            "tests/e2e/__init__.py": None,
            "tests/e2e/test_browser.py": f"{T}feature_tests_e2e.py.j2",
            "tests/load/locustfile.py": f"{T}feature_tests_locustfile.py.j2",
            "migrations/env.py": f"{T}feature_migrations_env.py.j2",
            "migrations/alembic.ini": f"{T}feature_migrations_alembic.ini.j2",
            "migrations/script.py.mako": f"{T}feature_migrations_script.py.mako.j2",
            "migrations/versions/.gitkeep": None,
            "translations/.gitkeep": None,
        }
        base = {"pyproject.toml": f"{T}feature_pyproject.toml.j2"}

    elif feature_type == "light":
        src = {
            "__init__.py": f"{T}feature_init_light.py.j2",
            "routes.py": f"{T}feature_routes.py.j2",
            "hooks.py": f"{T}feature_hooks.py.j2",
            f"templates/{short_name}/index.html": f"{T}feature_templates_index.html.j2",
            "tests/functional/__init__.py": None,
            "tests/functional/test_routes.py": f"{T}feature_tests_functional.py.j2",
        }
        base = {"pyproject.toml": f"{T}feature_pyproject.toml.j2"}

    elif feature_type == "config":
        src = {
            "__init__.py": f"{T}feature_init_config.py.j2",
            "config.py": f"{T}feature_config.py.j2",
        }
        base = {"pyproject.toml": f"{T}feature_pyproject_minimal.toml.j2"}

    elif feature_type == "service":
        src = {
            "__init__.py": f"{T}feature_init_service.py.j2",
            "config.py": f"{T}feature_config.py.j2",
            # No models, so no repository for the service to wrap.
            "services.py": f"{T}feature_services_service.py.j2",
            "signals.py": f"{T}feature_signals.py.j2",
            "commands.py": f"{T}feature_commands.py.j2",
        }
        base = {"pyproject.toml": f"{T}feature_pyproject_minimal.toml.j2"}

    else:
        raise ValueError(f"Unknown feature type: {feature_type}")

    # ── A stack of the feature's own ─────────────────────────────────
    # Orthogonal to the archetype: a feature of any type may need a server,
    # and the three files always come together. .env.example is not optional
    # here — without it product:env has no default to offset per product, the
    # host port variable arrives unset, and Compose quietly publishes on a
    # random port instead of failing.
    if docker:
        base_common = {
            **base_common,
            "docker/docker-compose.dev.yml": f"{T}feature_docker-compose.dev.yml.j2",
            "docker/docker-compose.prod.yml": f"{T}feature_docker-compose.prod.yml.j2",
            "docker/.env.example": f"{T}feature_docker.env.example.j2",
        }

    # ── A frontend bundle of its own ─────────────────────────────────
    # Only when asked, and of any type. Most features ship no JavaScript,
    # and every webpack.config.js is a webpack that runs: a watcher at each
    # development start of a product with the feature editable
    # (feature:compile --watch), and a build at each release. The
    # scaffold's scripts.js was a comment, so a full feature paid for both
    # for nothing.
    if js:
        src = {**src, **JS_FILES}
    if frontend:
        src = {**src, **FRONTEND_SRC_FILES}
        base_common = {**base_common, **FRONTEND_BASE_FILES}

    # Merge common files (type-specific wins on conflict)
    merged_src = {**src_common, **src}
    merged_base = {**base_common, **base}
    return merged_src, merged_base


@click.command(
    "feature:create",
    short_help="Create a new feature in the workspace.",
)
@click.argument("full_name")
@click.option(
    "--type",
    "feature_type",
    type=click.Choice(FEATURE_TYPES, case_sensitive=False),
    default="full",
    help="Scaffold type: full (default), light, config, or service.",
)
@click.option(
    "--docker",
    is_flag=True,
    default=False,
    help="Also scaffold docker/ for a feature that runs a server of its own.",
)
@click.option(
    "--js",
    is_flag=True,
    default=False,
    help="Also scaffold assets/js (scripts.js and webpack.config.js) for a "
    "feature with a JavaScript bundle of its own.",
)
@click.option(
    "--frontend",
    is_flag=True,
    default=False,
    help="Also scaffold frontend/ (package.json and .npmrc) and assets/js/scripts.js "
    "for a feature whose bundle the SPLENT toolchain builds, with JavaScript "
    "dependencies of its own.",
)
@click.option(
    "--no-git",
    is_flag=True,
    default=False,
    help="Do not make the feature a git repository.",
)
def make_feature(full_name, feature_type, docker, js, frontend, no_git):
    """
    Creates a new feature in the workspace.
    The name must follow the pattern <namespace>/<feature_name>.

    \b
    Types:
      full     Complete domain feature (models, routes, services, hooks, templates, migrations)
      light    Lightweight feature (routes, hooks, templates, no models or migrations)
      config   Infrastructure feature (config.py only, no routes, services or UI)
      service  Service feature (services, config, commands, signals, no UI)

    \b
    --docker adds docker/ with a compose stack per environment and the
    .env.example that gives it its defaults. Every product that installs the
    feature gets its own instance of that stack. Independent of the type: a
    feature of any archetype may need a server.

    \b
    --js adds assets/js/scripts.js, the entry point webpack compiles into
    assets/dist/<feature>.bundle.js, and its webpack.config.js. Without it
    the feature has no bundle, and nothing compiles one for it. Plain
    stylesheets and vendored libraries need neither (register_asset).

    \b
    --frontend adds frontend/package.json, which declares the bundle and the
    npm packages it imports (splent feature:npm <feature> install <package>),
    frontend/.npmrc and assets/js/scripts.js. The SPLENT toolchain builds it,
    against the feature's own frontend/node_modules, with no webpack config
    of the feature's. Not with --js, which writes the legacy one.

    \b
    The feature becomes a git repository on main, with the scaffold as its
    first commit made with your git identity, unless it is created inside a
    repository already or --no-git is given.

    \b
    Examples:
      splent feature:create splent-io/splent_feature_billing
      splent feature:create splent-io/splent_feature_redis --type config
      splent feature:create splent-io/splent_feature_sidebar --type light
      splent feature:create splent-io/splent_feature_email_queue --type service
      splent feature:create splent-io/splent_feature_rabbitmq --type service --docker
      splent feature:create splent-io/splent_feature_charts --js
      splent feature:create splent-io/splent_feature_charts --frontend
    """
    if js and frontend:
        raise click.UsageError(
            "--js writes the legacy webpack.config.js and --frontend the "
            "toolchain's frontend/: choose one."
        )

    # --- Validate input pattern ---
    if "/" not in full_name:
        click.echo("❌ Invalid format. Use: <namespace>/<feature_name>")
        raise SystemExit(1)

    namespace, feature_name = full_name.split("/", 1)
    # The name becomes a folder at the workspace root and a Python package,
    # the namespace a folder under src/: refuse anything that is not a plain
    # identifier before writing a single file.
    require_valid_feature_ref(namespace, feature_name)
    org_safe = normalize_namespace(namespace)

    # --- Target directory (workspace root for editable features) ---
    workspace = str(context.workspace())

    product = product_suffix(feature_name, workspace)
    if product:
        click.secho(f"❌ {product_suffix_message(feature_name, product)}", fg="red")
        raise SystemExit(1)

    feature_dir = os.path.join(workspace, feature_name)
    src_path = os.path.join(feature_dir, "src", org_safe, feature_name)

    # --- Validation ---
    if os.path.exists(feature_dir):
        click.secho(
            f"❌ The feature '{full_name}' already exists at {feature_dir}.\n"
            "   Remove it (or pick another name) before scaffolding again; "
            "a partial directory from a failed run will NOT be completed.",
            fg="red",
        )
        raise SystemExit(1)

    # --- Jinja setup ---
    templates_dir = PathUtils.get_splent_cli_templates_dir()
    if not os.path.isdir(templates_dir):
        click.secho(
            f"❌ Templates directory not found: {templates_dir}\n"
            "   Ensure the CLI is installed correctly.",
            fg="red",
        )
        raise SystemExit(1)
    env = setup_jinja_env()
    # Derive short name: splent_feature_notes → notes
    short_name = feature_name
    if short_name.startswith("splent_feature_"):
        short_name = short_name[len("splent_feature_") :]

    # PascalCase for class names: notes_tags → NotesTags
    pascal_name = "".join(w.capitalize() for w in short_name.split("_"))

    env_prefix = short_name.upper()

    template_ctx = {
        "feature_name": feature_name,
        "short_name": short_name,
        "pascal_name": pascal_name,
        "org_safe": org_safe,
        "feature_import": f"{org_safe}.{feature_name}",
        "cli_version": _CLI_VERSION,
        # Prefix for this feature's environment variables, and the reference
        # a compose file makes to its host port. Built here rather than in
        # the template because "${" opens a Jinja expression and escaping it
        # inline turns a line that has to be read literally into noise.
        "env_prefix": env_prefix,
        "host_port_ref": "${" + env_prefix + "_HOST_PORT}",
        "frontend": frontend,
    }

    # --- Build file maps for the selected type ---
    src_files, base_files = _build_file_map(
        feature_type, short_name, docker=docker, js=js, frontend=frontend
    )

    # --- Create src structure ---
    for filename, template in src_files.items():
        full_path = os.path.join(src_path, filename)
        if template:
            render_and_write_file(env, template, full_path, template_ctx)
        else:
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            Path(full_path).touch()

    # --- Create base files ---
    for filename, template in base_files.items():
        full_path = os.path.join(feature_dir, filename)
        if template:
            render_and_write_file(env, template, full_path, template_ctx)
        else:
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            Path(full_path).touch()

    write_license_files(feature_dir)

    if frontend:
        from splent_cli.services import frontend as toolchain

        toolchain.write_package(
            feature_dir,
            toolchain.new_package(org_safe, feature_name, license_="LGPL-3.0-or-later"),
        )

    # --- src/__init__.py (namespace root) ---
    src_root = os.path.join(feature_dir, "src")
    os.makedirs(src_root, exist_ok=True)
    open(os.path.join(src_root, "__init__.py"), "a").close()

    # --- A repository of its own, before the ownership pass so .git gets it
    git_state = None if no_git else init_git_repository(feature_dir, feature_name)

    # --- Permissions (UID:GID 1000:1000) ---
    uid, gid = 1000, 1000
    chown_failed = False
    for root, dirs, files in os.walk(feature_dir):
        try:
            os.chown(root, uid, gid)
        except PermissionError:
            chown_failed = True
        for d in dirs:
            try:
                os.chown(os.path.join(root, d), uid, gid)
            except PermissionError:
                chown_failed = True
        for f in files:
            try:
                os.chown(os.path.join(root, f), uid, gid)
            except PermissionError:
                chown_failed = True

    # --- Summary ---
    click.echo()
    click.echo(
        click.style(f"  ✅ Feature '{full_name}' created ", fg="green")
        + click.style(f"({feature_type})", fg="cyan")
    )
    click.echo(click.style(f"     {feature_dir}", fg="bright_black"))
    if git_state:
        _report_git(*git_state, feature_dir)
    click.echo()

    if frontend:
        click.echo(
            click.style("     frontend/  ", fg="cyan")
            + "add a dependency with "
            + click.style(f"feature:npm {short_name} install <package>", bold=True)
            + ", build with "
            + click.style(f"feature:compile {short_name}", bold=True)
        )
        click.echo()

    if docker:
        click.echo(
            click.style("     docker/  ", fg="cyan")
            + "one stack per product. Replace every CHANGEME, then run "
            + click.style("check:infra", bold=True)
        )
        click.echo()

    if chown_failed:
        click.secho(
            "  ⚠️  Could not set ownership 1000:1000 on some files.\n"
            "     If running outside the Docker container, this is expected.",
            fg="yellow",
        )


cli_command = make_feature
