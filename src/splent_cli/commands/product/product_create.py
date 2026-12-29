import keyword
import os
import re
import shutil
import stat
import tempfile
import zlib
from pathlib import Path

import click
import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

from splent_cli.services import context, spl_store
from splent_cli.utils.ci_services import ci_test_context
from splent_cli.utils.dependency_overrides import CLI_OVERRIDES
from splent_cli.utils.io_utils import give_tree_to_its_owner
from splent_cli.utils.path_utils import PathUtils
from splent_cli.utils.running_version import cli_version as _running_cli_version
from splent_cli.utils.template_drift import (
    CI_RUFF_VERSION,
    DEFAULT_CI_BRANCH,
    DEFAULT_UPGRADE_SCHEDULE,
    finish_rendering,
    is_reserved_repo_name,
    not_a_product_reason,
)
from splent_cli.utils.template_drift import _forge_host as _template_forge_host
from splent_cli.utils.workspace_entities import package_of

_CLI_VERSION = _running_cli_version()


PRODUCT_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _runtime_versions() -> tuple[str, str]:
    """The framework and CLI versions a new product's image installs.

    The ones product:build pins, so the first build leaves them as they are.
    Empty when one cannot be read, which installs whatever PyPI serves until
    that first build pins it.
    """
    from splent_cli.commands.product.product_build import (
        cli_version,
        framework_version,
    )

    versions = []
    for read in (lambda: framework_version(str(context.workspace())), cli_version):
        try:
            versions.append(read())
        except Exception:  # noqa: BLE001 - only the default runtime pins depend on it
            versions.append("")
    return versions[0], versions[1]


def validate_product_name(name: str) -> None:
    """Refuse a name that cannot be a Python package.

    The product name is the import package under src/, the compose project
    name and the default database name, so anything but a lowercase Python
    identifier breaks one of them later, with a far less clear message.
    """
    if not PRODUCT_NAME_RE.fullmatch(name) or keyword.iskeyword(name):
        raise click.ClickException(
            f"'{name}' is not a valid product name. Use lowercase letters, "
            "digits and underscores, starting with a letter or underscore, "
            "for example my_shop."
        )


def _check_replaceable(name: str, base_path: str) -> None:
    """Refuse --force on anything that is not a product.

    The name regex lets splent_framework, splent_cli and every
    splent_feature_* through, and --force used to rmtree whatever it named.
    """
    if is_reserved_repo_name(name):
        raise click.ClickException(
            f"'{name}' is the name of a SPLENT repository, not a product. "
            "--force only replaces an existing product."
        )
    reason = not_a_product_reason(Path(base_path))
    if reason:
        raise click.ClickException(
            f"{base_path} is not a SPLENT product: {reason}. "
            "--force only replaces an existing product, so nothing was changed."
        )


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
    # The forge workflows carry the generated mark, so the commands that
    # change the features know they may rewrite them.
    content = finish_rendering(
        template_name, env.get_template(template_name).render(context)
    )
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    with open(filename, "w") as f:
        f.write(content)


def copy_raw_file(template_name, filename):
    src = os.path.join(PathUtils.get_splent_cli_templates_dir(), template_name)
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    shutil.copy(src, filename)


@click.command("product:create", short_help="Create a new product in the workspace.")
@click.argument("name")
@click.option("--spl", "spl_name", default=None, help="SPL model to derive from.")
@click.option(
    "--spl-doi",
    default=None,
    help="DOI of the SPL model, when this workspace has never seen it before.",
)
@click.option(
    "--features-file", type=click.Path(exists=True), help="Path to features.txt"
)
@click.option(
    "--force", is_flag=True, help="Overwrite the product if it already exists."
)
@click.option(
    "--no-select",
    is_flag=True,
    help="Leave the selection as it is: create the product while another one "
    "is selected, and do not select the new one.",
)
def make_product(name, spl_name, spl_doi, features_file, force, no_select):
    # Creating never selects. Without --no-select nothing may be selected,
    # so a product is not created by mistake while working on another. With
    # it the product is created while another one is selected, and that one
    # stays selected: the workspace .env is never written here.
    if not no_select:
        context.refuse_active_app(
            "Or pass --no-select to create it and leave the selection as it is."
        )
    validate_product_name(name)
    workspace_path = context.workspace()

    if not spl_name:
        available = spl_store.known_spls(str(workspace_path))

        if not available:
            raise click.ClickException(
                "This workspace knows no SPL models.\n"
                "  Start one with: splent spl:create <name>\n"
                "  Or name one you already know by DOI: "
                "splent product:create <product> --spl <name> --spl-doi <doi>"
            )

        click.echo()
        click.echo(click.style("  Available SPL models:", bold=True))
        for i, s in enumerate(available, 1):
            click.echo(f"    {i}. {s}")
        click.echo()
        choice = click.prompt(
            "  Select SPL", type=click.IntRange(1, len(available)), default=1
        )
        spl_name = available[choice - 1]

    # Resolve the pin the product will record. Without it, a clone of this
    # product could name the model but never fetch it.
    pin = spl_store.read_pin(str(workspace_path), spl_name)
    if spl_doi and spl_doi != pin.doi:
        # The version, remote filename and concept DOI read_pin found belong
        # to the deposit it found. Carried over to another DOI they name a
        # file UVLHub does not serve, so only the mirror is kept.
        pin = spl_store.SplPin(name=spl_name, doi=spl_doi, mirror=pin.mirror)

    # Make sure the model is readable, downloading it once if it is not.
    try:
        spl_store.resolve_uvl(str(workspace_path), spl_name, pin=pin)
    except click.ClickException as e:
        click.secho(f"  {e}", fg="yellow")
        click.secho(
            "  The product is still created. Fetch the model before deriving.",
            fg="yellow",
        )

    if not pin.doi:
        click.secho(
            f"  No DOI recorded for '{spl_name}', so this product will only "
            "derive on a machine that has the model on disk.",
            fg="yellow",
        )
        click.echo(
            f"  Publish the model (splent spl:publish {spl_name}) and then run "
            "splent spl:pin."
        )

    env = setup_jinja_env()
    offset = zlib.crc32(name.encode("utf-8")) % 1000  # 0–999
    web_port = 5000 + offset
    db_port = 33060 + offset
    redis_port = 6379 + offset
    # Locust binds a fixed 8089 in the template it came from, which meant no
    # two products of a line could run in dev at the same time on one
    # machine. Running several at once is the point of a product line.
    locust_port = 8089 + offset
    mailhog_port_one = 8025 + offset
    mailhog_port_two = 1025 + offset

    # Check for port collisions with existing products
    workspace_path = context.workspace()
    for existing in workspace_path.iterdir():
        if (
            not existing.is_dir()
            or existing.name == name
            or existing.name.startswith(".")
        ):
            continue
        dev_compose = existing / "docker" / "docker-compose.dev.yml"
        if not dev_compose.is_file():
            continue
        try:
            with open(dev_compose) as cf:
                data = yaml.safe_load(cf) or {}
            for svc in data.get("services", {}).values():
                for p in svc.get("ports", []):
                    parts = str(p).split(":")
                    if len(parts) == 2:
                        existing_port = int(parts[0])
                        if existing_port in (web_port, db_port, locust_port):
                            click.secho(
                                f"\u26a0\ufe0f  Port conflict: {existing_port} already used by product '{existing.name}'.\n"
                                f"   Edit the generated docker-compose files to use different ports.",
                                fg="yellow",
                            )
        except Exception:
            pass

    runtime_framework, runtime_cli = _runtime_versions()
    from splent_cli.utils.workspace_entities import docker_name

    template_ctx = {
        "product_name": name,
        "product_docker": docker_name(name),
        "pascal_name": pascalcase(name),
        "web_port": web_port,
        "db_port": db_port,
        "redis_port": redis_port,
        "locust_port": locust_port,
        "mailhog_port_one": mailhog_port_one,
        "mailhog_port_two": mailhog_port_two,
        "cli_version": _CLI_VERSION,
        # [tool.splent.runtime]: what the production image installs. The
        # same versions product:build would write, so a new product's image
        # builds before its first product:build.
        "runtime_framework": runtime_framework,
        "runtime_cli": runtime_cli,
        "network_name": "splent_network",
        "spl_name": spl_name or "",
        "spl_mirror": pin.mirror,
        "spl_doi": pin.doi or "",
        "spl_concept_doi": pin.concept_doi or "",
        "spl_version": pin.version or "",
        # The filename on UVLHub is not always derivable from the name
        # (sample_splent_spl up to v3 published sample_splent_app.uvl).
        # Dropping it here made every product created this way fall back to
        # "<name>.uvl" and 404, with nothing local left that knew the real name.
        "spl_file": pin.file or "",
        # The forge workflows. The same values product:sync-template --ci
        # renders, so a new product does not start out drifted.
        "forge_host": _template_forge_host(),
        "upgrade_schedule": DEFAULT_UPGRADE_SCHEDULE,
        "ci_branch": DEFAULT_CI_BRANCH,
        # A new product has no features yet, so its test job runs with the
        # database alone.
        **ci_test_context(None, name, {}),
        "ruff_version": CI_RUFF_VERSION,
        "cli_overrides": CLI_OVERRIDES,
        # Production persistence. These switch on the named-volume mounts in
        # the prod compose template so uploads survive redeploys. Products
        # scaffolded before these variables existed render without them and
        # keep a compose identical to the historical one.
        "uploads_volume": True,
        "protected_uploads_dir": f"/workspace/{name}/protected_uploads",
        "archive_dir": f"/workspace/{name}/archive",
    }

    base_path = str(context.workspace() / name)

    # With --force the old product is moved aside, not deleted, until the new
    # one has been written: a failure half way puts it back untouched.
    replaced_dir = None
    if os.path.lexists(base_path):
        if not force:
            raise click.ClickException(
                f"The product '{name}' already exists at {base_path}. "
                f"Use --force to overwrite it."
            )
        _check_replaceable(name, base_path)
        replaced_dir = tempfile.mkdtemp(
            prefix=f".{name}.replaced-", dir=os.path.dirname(base_path)
        )
        os.rename(base_path, os.path.join(replaced_dir, name))

    try:
        _write_product(env, name, base_path, template_ctx)
    except BaseException:
        if replaced_dir:
            # base_path did not exist before this run wrote it.
            if os.path.lexists(base_path):
                shutil.rmtree(base_path, ignore_errors=True)
            os.rename(os.path.join(replaced_dir, name), base_path)
            shutil.rmtree(replaced_dir, ignore_errors=True)
        raise

    if replaced_dir:
        shutil.rmtree(replaced_dir, ignore_errors=True)

    click.echo(
        click.style(
            f"✅ Product '{name}' created successfully in {base_path}", fg="green"
        )
    )


def app_package_files(name: str) -> tuple[dict[str, str], dict[str, str]]:
    """The product's own package, src/<name>/, as ``(rendered, copied)``.

    Each maps a path inside the product to its template. product:create
    writes them, and so does the neutral app feature:test runs a feature
    in, which is a product created with that feature and nothing else
    (services/neutral_app.py).
    """
    rendered = {
        f"src/{name}/__init__.py": "product/product_init.py.j2",
        f"src/{name}/config.py": "product/product_config.py.j2",
        f"src/{name}/errors.py": "product/product_errors.py.j2",
        f"src/{name}/logging.py": "product/product_logging.py.j2",
    }
    copied = {
        f"src/{name}/static/css/app.css": "product/product_app.css",
        f"src/{name}/static/css/dropzone.css": "product/product_dropzone.css",
        f"src/{name}/static/css/own.css": "product/product_own.css",
        f"src/{name}/static/favicon.svg": "product/product_favicon.svg",
        f"src/{name}/static/js/app.js": "product/product_app.js",
        # 400/401 are the framework fallback's lookups; 404/500 come from
        # the theme (errors/404.html, errors/500.html) so they wear the skin.
        # There is no 403.html. Without one the framework draws the 403
        # inside base_template.html, so the account keeps its sidebar.
        f"src/{name}/templates/400.html": "product/product_400.html",
        f"src/{name}/templates/401.html": "product/product_401.html",
        f"src/{name}/templates/base_template.html": "product/product_base_template.html",
    }
    return rendered, copied


def leave_shell_to_features(product_dir: str | Path) -> list[str]:
    """Delete the shell product:create wrote when a feature brings its own.

    The product's templates come first, so its base_template.html would hide
    the feature's, and its app.js would load Bootstrap twice. A file somebody
    changed is the product's and stays, with all that goes with it.
    """
    from splent_cli.services.template_scan import feature_templates

    product_dir = Path(product_dir)
    shipped = {
        page.name
        for feature in (product_dir / "features").glob("*/*")
        for folder in feature_templates(feature)
        for page in folder.glob("*.html")
    }
    if "base_template.html" not in shipped:
        return []
    package = package_of(product_dir)
    templates = Path(PathUtils.get_splent_cli_templates_dir())
    own = {
        product_dir / path: (templates / template).read_bytes()
        for path, template in app_package_files(package)[1].items()
    }
    folder = product_dir / "src" / package
    base = folder / "templates" / "base_template.html"
    if not base.is_file() or base.read_bytes() != own[base]:
        return []
    pages = [
        folder / "templates" / name
        for name in ("base_template.html", "400.html", "401.html")
    ]
    gone = [p for p in pages if p.name in shipped]
    gone += [folder / "static" / "js" / "app.js", folder / "static" / "css" / "app.css"]
    gone = [p for p in gone if p.is_file() and p.read_bytes() == own[p]]
    for path in gone:
        path.unlink()
    return [p.relative_to(product_dir).as_posix() for p in gone]


def _write_product(env, name, base_path, template_ctx):
    """Render the product tree into base_path, which does not exist yet."""
    for subdir in [
        "docker",
        "entrypoints",
        "scripts",
        f"src/{name}",
        f"src/{name}/static",
        f"src/{name}/static/css",
        f"src/{name}/static/fonts",
        f"src/{name}/static/js",
        f"src/{name}/templates",
    ]:
        os.makedirs(os.path.join(base_path, subdir), exist_ok=True)

    Path(os.path.join(base_path, "src", "__init__.py")).touch()

    jinja_templates = {
        "docker/.env.dev.example": "product/product_.env.dev.example.j2",
        "docker/.env.prod.example": "product/product_.env.prod.example.j2",
        "docker/docker-compose.dev.yml": "product/product_docker-compose.dev.yml.j2",
        "docker/docker-compose.prod.yml": "product/product_docker-compose.prod.yml.j2",
        f"docker/Dockerfile.{name}.dev": "product/product_Dockerfile.dev.j2",
        f"docker/Dockerfile.{name}.dev.dockerignore": "product/product_Dockerfile.dev.dockerignore.j2",
        f"docker/Dockerfile.{name}.prod": "product/product_Dockerfile.prod.j2",
        f"docker/Dockerfile.{name}.prod.dockerignore": "product/product_Dockerfile.prod.dockerignore.j2",
        "entrypoints/entrypoint.dev.sh": "product/product_entrypoint.dev.sh.j2",
        "entrypoints/entrypoint.prod.sh": "product/product_entrypoint.prod.sh.j2",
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
        ".gitignore": "product/product_.gitignore.j2",
        ".forgejo/workflows/splent-validate.yml": "product/product_ci_validate.yml.j2",
        ".forgejo/workflows/splent-upgrade.yml": "product/product_ci_upgrade.yml.j2",
        "package.json": "product/product_package.json.j2",
        "pyproject.toml": "product/product_pyproject.toml.j2",
        "README.md": "product/product_README.md.j2",
    }
    package_templates, raw_files = app_package_files(name)
    jinja_templates.update(package_templates)

    for rel_path, tpl in jinja_templates.items():
        abs_path = os.path.join(base_path, rel_path)
        render_and_write_file(env, tpl, abs_path, template_ctx)

    for rel_path, tpl in raw_files.items():
        abs_path = os.path.join(base_path, rel_path)
        copy_raw_file(tpl, abs_path)

    # chmod keeps owner write so the generated tree stays editable.
    dir_mode = stat.S_IRWXU | stat.S_IRWXG | stat.S_IROTH | stat.S_IXOTH
    file_mode = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IWGRP | stat.S_IROTH
    os.chmod(base_path, dir_mode)
    for root, dirs, files in os.walk(base_path):
        for d in dirs:
            os.chmod(os.path.join(root, d), dir_mode)
        for f in files:
            os.chmod(os.path.join(root, f), file_mode)

    # Root in the CLI's container hands the product to whoever owns the
    # workspace, so it can be edited from the host.
    give_tree_to_its_owner(base_path, owner_of=os.path.dirname(base_path))
