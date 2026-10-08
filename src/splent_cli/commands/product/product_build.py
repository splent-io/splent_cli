import json
import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import yaml
import click
from splent_cli.services import context, compose
from splent_cli.services.preflight import run_preflight
from splent_cli.utils.feature_utils import read_features_from_data
from splent_cli.utils.io_utils import (
    atomic_write,
    env_line,
    give_tree_to_its_owner,
    load_toml,
    parse_env_line,
)
from splent_cli.commands.product.product_env import (
    _declared_config,
    _feature_pyproject,
    _is_port_var,
)


# ── User-tunable env vars ─────────────────────────────────────────────────────
# A comment line starting with "user-tunable" marks the key on the NEXT
# key=value line as belonging to the deployment operator, not to the template.
# The marker travels from any product/feature .env.*.example into the generated
# .env.deploy.example, and product:deploy honours it: a marked key the operator
# edited is kept, and one they deleted is not put back. Without the marker the
# template stays the source of truth, which is the historical behaviour.
USER_TUNABLE_MARKER = "user-tunable"

# The product-level snapshot of the features' refinement metadata, read by
# splent_framework.managers.feature_manager in a built image. Name and format
# are the framework's (CONTRACTS_SNAPSHOT, CONTRACTS_FORMAT).
CONTRACTS_SNAPSHOT = "splent.contracts.json"
CONTRACTS_FORMAT = 1

# Text appended after the marker in generated files, so an operator reading
# .env.deploy.example or .env.deploy knows what the marker means.
USER_TUNABLE_COMMENT = (
    f"# {USER_TUNABLE_MARKER}: yours to edit. "
    "product:deploy keeps your value and does not re-add the key if you delete it."
)


def is_user_tunable_marker(line: str) -> bool:
    """True if ``line`` is a comment marking the next key as user-tunable."""
    stripped = line.strip()
    if not stripped.startswith("#"):
        return False
    return stripped.lstrip("#").strip().lower().startswith(USER_TUNABLE_MARKER)


def _load_yaml_file(path):
    """Load a YAML file, raising a clear ClickException on malformed input."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
        raise click.ClickException(f"{path} is not valid YAML:\n  {e}")


def load_env_file_with_markers(path):
    """Parse an .env.example-like file into (values, user_tunable_keys).

    Values come back as docker compose and dotenv read them, quotes removed
    (see ``parse_env_line``). Keeping the quotes made every write through
    ``env_line`` add one more layer, so a quoted label or a password with a
    space grew a pair of literal quotes on each deploy.
    """
    if not os.path.isfile(path):
        return {}, set()

    env = {}
    tunable = set()
    marked_next = False
    with open(path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()

            if is_user_tunable_marker(line):
                marked_next = True
                continue

            parsed = parse_env_line(line)
            if parsed is None:
                # Blank lines and comments do not break the marker/key
                # pairing, so a marker may sit above a key with a blank line
                # between them. Anything else does.
                if line and not line.startswith("#"):
                    marked_next = False
                continue

            key, value = parsed
            env[key] = value
            if marked_next:
                tunable.add(key)
            marked_next = False

    return env, tunable


def load_env_file(path):
    """Returns dict of key=value pairs from .env.example-like file."""
    return load_env_file_with_markers(path)[0]


def merge_env_dicts(base, override):
    """Merge two env dicts. 'override' keys win."""
    result = dict(base)
    result.update(override)
    return result


def port_offset(product: str) -> int:
    """The offset added to a feature's host ports in this product, so two
    products sharing a feature default do not fight over the same port."""
    import zlib

    return zlib.crc32(product.encode("utf-8")) % 1000


@dataclass
class FeatureDefaults:
    """What a product's features bring before the product has its say."""

    values: dict[str, str] = field(default_factory=dict)
    # Keys a feature env file marks as user-tunable.
    tunable: set[str] = field(default_factory=set)
    # Keys some feature declares in its [tool.splent.config].
    declared: list[str] = field(default_factory=list)
    # (key, original, adjusted) for every port that got the offset.
    port_adjusted: list[tuple[str, int, int]] = field(default_factory=list)


def collect_feature_defaults(
    workspace: str,
    features: Sequence[str],
    product: str,
    env_file_of: Callable[[str], str | None],
) -> FeatureDefaults:
    """The feature layers of a product's environment, weakest first.

      1. every feature's env file (``env_file_of(clean_ref)``)
      2. every feature's ``[tool.splent.config]``

    Within a layer the feature declared later wins, and a feature's
    pyproject beats every feature's env file. Port variables then get the
    product's port offset. The product's own layers go on top of this.

    product:env --merge (dev) and product:build (prod) both call this, so a
    key two features declare comes out the same in both. They used to
    resolve it differently, and a shared value that worked in dev could
    change in production.
    """
    result = FeatureDefaults()
    clean_refs: list[str] = []
    for feat in features:
        clean = compose.normalize_feature_ref(feat)
        if clean not in clean_refs:
            clean_refs.append(clean)

    for clean in clean_refs:
        env_file = env_file_of(clean)
        if env_file:
            values, tunable = load_env_file_with_markers(env_file)
            result.values.update(values)
            result.tunable |= tunable

    # Outside any docker/ check on purpose: most features ship no docker/ at
    # all, and those are the ones with nowhere else to state a default.
    for clean in clean_refs:
        declared = _declared_config(_feature_pyproject(workspace, clean))
        result.values.update(declared)
        result.declared.extend(k for k in declared if k not in result.declared)

    offset = port_offset(product)
    for k, v in result.values.items():
        if _is_port_var(k, v):
            try:
                adjusted = int(v) + offset
            except ValueError:
                continue
            result.values[k] = str(adjusted)
            result.port_adjusted.append((k, int(v), adjusted))
    return result


def load_compose_file(path):
    if not os.path.isfile(path):
        return {}
    return _load_yaml_file(path)


# Interpolation variable the deploy compose uses to locate the product's
# docker/ directory on the docker host. Unset means "next to the compose
# file", the ordinary case on a production host.
HOST_DOCKER_DIR_VAR = "SPLENT_HOST_DOCKER_DIR"


def host_docker_dir_env(workspace: str, product: str) -> dict:
    """Environment for running the deploy compose from the CLI container.

    Inside the container the compose file sits under /workspace/<product>/docker
    but the daemon binds host paths, so relative mounts would point at a
    directory the host does not have. SPLENT_HOST_PROJECT_DIR (the workspace
    path on the host) is what makes them resolvable; when it is not set the
    caller is not in the container and the compose file's own directory is the
    right answer, so nothing is exported.
    """
    host_project_dir = os.getenv("SPLENT_HOST_PROJECT_DIR")
    if not host_project_dir:
        return {}
    return {HOST_DOCKER_DIR_VAR: os.path.join(host_project_dir, product, "docker")}


# Build args the production Dockerfile accepts, so a feature that is not on
# PyPI can be installed from its git tag on the right forge. The build sees
# none of the workspace environment, so whichever of these is configured is
# forwarded. The token is deliberately not among them: a build arg is recorded
# in the image metadata, so the repositories reached this way must be readable
# anonymously.
FORGE_BUILD_ARG_VARS = (
    "SPLENT_FORGE_HOST",
    "SPLENT_FORGE_SSH_HOST",
    "SPLENT_FORGE_SSH_PORT",
    "SPLENT_FORGE_API",
)


def production_dockerfile(product: str, docker_path: str) -> str:
    """Path of the product's production Dockerfile, docker/Dockerfile.<product>.prod."""
    return os.path.join(docker_path, f"Dockerfile.{product}.prod")


def forge_build_args() -> list[str]:
    """``--build-arg`` pairs for the forge settings that are set."""
    args: list[str] = []
    for var in FORGE_BUILD_ARG_VARS:
        value = os.getenv(var)
        if value:
            args += ["--build-arg", f"{var}={value}"]
    return args


def production_image_build_command(
    product: str, workspace: str, docker_path: str, tags: Sequence[str]
) -> list[str]:
    """The ``docker build`` that produces the product's production image.

    The Dockerfile is docker/Dockerfile.<product>.prod and the build context
    is the WORKSPACE, not the product: the Dockerfile copies <product>/ and
    splent_framework/ from there. product:build and product:release share
    this, so the image a release pushes to Docker Hub is the image a deploy
    runs.
    """
    cmd = ["docker", "build"]
    for tag in tags:
        cmd += ["-t", tag]
    cmd += forge_build_args()
    cmd += ["-f", production_dockerfile(product, docker_path), workspace]
    return cmd


def build_production_image(
    product: str, workspace: str, docker_path: str, tags: Sequence[str]
) -> None:
    """Build the production image under ``tags``.

    Raises ``subprocess.CalledProcessError`` when the build fails, so each
    caller reports it in its own voice.
    """
    subprocess.run(
        production_image_build_command(product, workspace, docker_path, tags),
        check=True,
    )


def merge_compose(
    base,
    override,
    label="",
    build_services=None,
    rewrite_mounts=False,
):
    """Merge two docker-compose YAML dicts. Reports conflicts via warnings.

    For services with custom builds, rewrites ``build:`` to point to the
    copied Dockerfile in the product's docker/features/ directory.

    When ``rewrite_mounts`` is True (deploy builds), bind mounts that
    reference ``${*FEATURE_HOST_DIR}`` are rewritten to the copy under the
    product's docker/features/ directory, addressed as
    ``${SPLENT_HOST_DOCKER_DIR:-.}/features/...``. The artifact is versioned
    and cloned onto hosts that have nothing but git and docker, so it must
    not carry the absolute path of the machine that built it: with the
    variable unset Compose resolves ``.`` against the compose file, which is
    right on any host that runs Compose natively. Only ``product:deploy``
    from inside the CLI container sets SPLENT_HOST_DOCKER_DIR, because there
    the compose file lives at /workspace/... while the daemon mounts host
    paths (see ``host_docker_dir_env``).
    """
    if build_services is None:
        build_services = set()
    result = dict(base)

    for key, value in override.items():
        if key == "services":
            result.setdefault("services", {})
            for svc, svc_def in value.items():
                if svc in result["services"]:
                    click.secho(
                        f"  ⚠️  Service '{svc}' overridden by: {label}",
                        fg="yellow",
                    )
                svc_def = dict(svc_def)
                if "build" in svc_def:
                    if svc in build_services:
                        # Context = feature dir, dockerfile = original name
                        df_name = build_services[svc]
                        svc_def["build"] = {
                            "context": f"features/{svc}",
                            "dockerfile": df_name,
                        }
                        if "image" not in svc_def:
                            svc_def["image"] = f"splent/{svc}:latest"
                    else:
                        if "image" not in svc_def:
                            svc_def["image"] = f"splent/{svc}:latest"
                        del svc_def["build"]
                # Rewrite bind mounts from FEATURE_HOST_DIR to local features/
                if rewrite_mounts and "volumes" in svc_def:
                    new_vols = []
                    for vol in svc_def["volumes"]:
                        if isinstance(vol, str) and "FEATURE_HOST_DIR" in vol:
                            # ${NGINX_FEATURE_HOST_DIR}/docker/nginx/templates/x.conf
                            # → ./features/splent_feature_nginx/nginx/templates/x.conf
                            parts = vol.split(":", 1)
                            host_path = parts[0]
                            rest = ":" + parts[1] if len(parts) > 1 else ""
                            # Strip the env var and /docker/ prefix
                            # e.g. ${NGINX_FEATURE_HOST_DIR}/docker/nginx/... → nginx/...
                            idx = host_path.find("/docker/")
                            if idx != -1:
                                relative = host_path[idx + len("/docker/") :]
                            else:
                                relative = (
                                    host_path.split("/", 1)[-1]
                                    if "/" in host_path
                                    else host_path
                                )
                            new_vols.append(
                                f"${{{HOST_DOCKER_DIR_VAR}:-.}}/features/{svc}/{relative}{rest}"
                            )
                        else:
                            new_vols.append(vol)
                    svc_def["volumes"] = new_vols
                result["services"][svc] = svc_def
        elif key in ("networks", "volumes"):
            result.setdefault(key, {})
            result[key].update(value)
        else:
            result[key] = value

    return result


def _reset_features_dir(docker_path: str) -> None:
    """Empty <product>/docker/features/ before the collectors fill it again.

    The collectors copy a supporting file only when it is not there yet, so
    without this an upgraded feature kept the templates of its old version
    and a removed feature left its files behind, both served through the
    deploy compose's bind mounts. Only that one directory is removed: a
    symlink in its place is unlinked, never followed.
    """
    import shutil

    features_dir = os.path.join(docker_path, "features")
    if os.path.islink(features_dir):
        os.unlink(features_dir)
        return
    if not os.path.isdir(features_dir):
        return
    expected = os.path.join(os.path.realpath(docker_path), "features")
    if os.path.realpath(features_dir) != expected:
        raise click.ClickException(
            f"Refusing to clear {features_dir}, because it does not resolve to {expected}."
        )
    shutil.rmtree(features_dir)


def _contracts_snapshot(workspace: str, declared_features: Sequence[str]) -> dict:
    """The refinement metadata of every feature the build uses.

    A production image installs the features with pip, so their
    pyproject.toml is not in it, and the framework reads
    [tool.splent.refinement] and [tool.splent.contract.extensible] from
    <product>/splent.contracts.json instead. The format is the framework's
    (splent_framework.managers.feature_manager, CONTRACTS_FORMAT).

    A feature that declares neither is still listed, so the framework knows
    it was looked at. One whose pyproject cannot be found is left out with a
    warning, and the framework then reports it as missing.
    """
    features: dict[str, dict] = {}
    missing: list[str] = []
    for feat in declared_features:
        clean = compose.normalize_feature_ref(feat)
        name = clean.split("/")[-1].split("@")[0]
        if name in features or name in missing:
            continue
        pyproject = _feature_pyproject(workspace, clean)
        if not os.path.isfile(pyproject):
            missing.append(name)
            continue
        splent = load_toml(pyproject).get("tool", {}).get("splent", {})
        item: dict = {"entry": clean}
        if isinstance(splent, dict):
            if "refinement" in splent:
                item["refinement"] = splent["refinement"]
            contract = splent.get("contract")
            if isinstance(contract, dict) and "extensible" in contract:
                item["extensible"] = contract["extensible"]
        features[name] = item
    if missing:
        click.secho(
            f"  No pyproject.toml found for {', '.join(missing)}, so their "
            f"refinement metadata is not in {CONTRACTS_SNAPSHOT}.\n"
            "  Run 'splent product:resolve' and build again.",
            fg="yellow",
        )
    return {"format": CONTRACTS_FORMAT, "features": features}


def _collect_feature_dockerfiles(workspace, declared_features, docker_path, env="prod"):
    """Copy feature Dockerfiles into the product's docker/features/ directory.

    Returns dict of {service_name: dockerfile_name} for services with custom builds.
    """
    import shutil

    features_build_dir = os.path.join(docker_path, "features")
    build_services = {}

    for feat in declared_features:
        clean = compose.normalize_feature_ref(feat)
        f_docker = compose.feature_docker_dir(workspace, clean)
        if not os.path.isdir(f_docker):
            continue

        compose_file = (
            os.path.join(f_docker, f"docker-compose.{env}.yml")
            if os.path.isfile(os.path.join(f_docker, f"docker-compose.{env}.yml"))
            else os.path.join(f_docker, "docker-compose.yml")
        )

        if not os.path.isfile(compose_file):
            continue

        data = _load_yaml_file(compose_file)

        for svc_name, svc_def in data.get("services", {}).items():
            build_cfg = svc_def.get("build")
            if not build_cfg:
                continue

            # Resolve source Dockerfile path
            if isinstance(build_cfg, str):
                build_context = os.path.normpath(os.path.join(f_docker, build_cfg))
                dockerfile = "Dockerfile"
            else:
                ctx = build_cfg.get("context", ".")
                build_context = os.path.normpath(os.path.join(f_docker, ctx))
                dockerfile = build_cfg.get("dockerfile", "Dockerfile")

            src_df = os.path.join(build_context, dockerfile)
            if not os.path.isfile(src_df):
                click.secho(
                    f"  ⚠️  Dockerfile not found for {svc_name}: {src_df}",
                    fg="yellow",
                )
                continue

            # Copy to product docker/features/<svc_name>/Dockerfile
            dest_dir = os.path.join(features_build_dir, svc_name)
            os.makedirs(dest_dir, exist_ok=True)
            dest_df = os.path.join(dest_dir, "Dockerfile")
            shutil.copy2(src_df, dest_df)

            # Also copy any other files in the build context that the Dockerfile might need
            # (e.g., config files, scripts) — copy the whole docker/ dir of the feature
            for item in os.listdir(f_docker):
                src_item = os.path.join(f_docker, item)
                if item.startswith("docker-compose") or item.startswith(".env"):
                    continue  # Skip compose files and env files
                dest_item = os.path.join(dest_dir, item)
                if os.path.isfile(src_item) and not os.path.exists(dest_item):
                    shutil.copy2(src_item, dest_item)
                elif os.path.isdir(src_item) and not os.path.exists(dest_item):
                    shutil.copytree(src_item, dest_item)

            build_services[svc_name] = dockerfile

            short = svc_name.replace("splent_feature_", "")
            click.echo(
                click.style("  copy  ", dim=True)
                + f"{short}/Dockerfile"
                + click.style(f" → docker/features/{svc_name}/", dim=True)
            )

    return build_services


def _collect_feature_assets(workspace, declared_features, docker_path, env="prod"):
    """Copy non-compose, non-env supporting files (config templates, etc.)
    from every feature that has a docker/ directory into the product's
    docker/features/<service_name>/ directory.

    This ensures files needed by bind mounts (e.g. nginx templates) are
    available in the deploy artifact — even for features that use a stock
    image without a custom Dockerfile.
    """
    import shutil

    features_dir = os.path.join(docker_path, "features")
    copied = 0

    for feat in declared_features:
        clean = compose.normalize_feature_ref(feat)
        f_docker = compose.feature_docker_dir(workspace, clean)
        if not os.path.isdir(f_docker):
            continue

        compose_file = (
            os.path.join(f_docker, f"docker-compose.{env}.yml")
            if os.path.isfile(os.path.join(f_docker, f"docker-compose.{env}.yml"))
            else os.path.join(f_docker, "docker-compose.yml")
        )
        if not os.path.isfile(compose_file):
            continue

        # Determine service name(s) from compose
        data = _load_yaml_file(compose_file)
        services = list(data.get("services", {}).keys())
        if not services:
            continue

        # Use first service name as directory name
        svc_name = services[0]
        dest_dir = os.path.join(features_dir, svc_name)

        for item in os.listdir(f_docker):
            src_item = os.path.join(f_docker, item)
            if item.startswith("docker-compose") or item.startswith(".env"):
                continue
            dest_item = os.path.join(dest_dir, item)
            if os.path.exists(dest_item):
                continue  # Already copied by _collect_feature_dockerfiles
            os.makedirs(dest_dir, exist_ok=True)
            if os.path.isfile(src_item):
                shutil.copy2(src_item, dest_item)
            elif os.path.isdir(src_item):
                shutil.copytree(src_item, dest_item)
            copied += 1

    return copied


@click.command(
    "product:build",
    short_help="Build deployment artifacts: env, compose, and Docker image.",
)
@click.option("--no-image", is_flag=True, help="Skip Docker image build.")
@click.option(
    "--skip-preflight",
    is_flag=True,
    hidden=True,
    help="Skip pre-flight checks (used internally by product:derive).",
)
def product_build(no_image, skip_preflight):
    product = context.require_app()
    workspace = str(context.workspace())
    product_path = os.path.join(workspace, product)
    docker_path = os.path.join(product_path, "docker")
    pyproject_path = os.path.join(product_path, "pyproject.toml")

    if not os.path.isdir(docker_path):
        click.echo("❌ Product has no docker/ directory.")
        raise SystemExit(1)

    click.echo(f"🏗️  Building deployment artifacts for product: {product}\n")

    # ---------------------------------------------------------
    # Pre-flight checks (UVL + feature contracts)
    # ---------------------------------------------------------
    if not skip_preflight:
        if not run_preflight(interactive=True, build_mode=True):
            raise SystemExit(1)

    # ---------------------------------------------------------
    # 1) .env.deploy.example (product + features merged)
    # ---------------------------------------------------------
    click.echo("📦 Generating .env.deploy.example...")

    product_env_file = (
        os.path.join(docker_path, ".env.prod.example")
        if os.path.isfile(os.path.join(docker_path, ".env.prod.example"))
        else os.path.join(docker_path, ".env.example")
    )

    # The product's own file is CONFIGURATION and a feature's file is a
    # DEFAULT, so they are collected separately and the product is applied
    # last. Merging them in declaration order let a feature default overwrite
    # the value the product had chosen: isia_wiki set COURSES_NAME_PREFIX=ISIA
    # and the deploy template came out with it empty, which would have created
    # unnamed courses with no categories in production.
    product_env, tunable_keys = load_env_file_with_markers(product_env_file)

    # Read declared features from pyproject.toml (not glob)
    pydata = load_toml(pyproject_path, what="pyproject.toml")
    declared_features = read_features_from_data(pydata, "prod")

    # Unversioned features, and what actually happens to them.
    #
    # This warning used to say the build would fail. It does not, and that is
    # worse. The production image runs `splent feature:pip-install`, which
    # turns each entry in [tool.splent].features into a pip requirement: with a
    # version it becomes `name==version`, and WITHOUT one it becomes a bare
    # `name`. A bare name resolves to whatever PyPI happens to be serving under
    # that package, which is not the code in your workspace and may be years
    # old. The image builds, the app starts, and it is running something else.
    #
    # The local checkout is not consulted here. Only the dev path installs from
    # disk: scripts/00_install_features.sh does `pip install -e` against
    # <product>/features/<org>/<name>, which product:resolve fills by cloning
    # from GitHub at the tag, and entrypoint.dev.sh is the only thing that runs
    # that script.
    editable = [f for f in declared_features if "@" not in f.split("/")[-1]]
    if editable:
        names = ", ".join(f.split("/")[-1] if "/" in f else f for f in editable)
        click.secho(
            f"  The following features are declared without a version:\n"
            f"    {names}\n\n"
            f"  The production image installs features with pip, from PyPI, in\n"
            f"  the Dockerfile.{product}.prod builder stage. Without a version\n"
            f"  the requirement is a bare package name, so pip installs whatever\n"
            f"  PyPI already has under that name and NOT your local checkout.\n"
            f"  If the name was never published, that step fails; if it was, the\n"
            f"  image quietly ships a different version of the feature.\n\n"
            f"  Your local code only reaches a container in dev, where\n"
            f"  scripts/00_install_features.sh runs pip install -e against\n"
            f"  {product}/features/, which product:resolve fills from the forge.\n\n"
            f"  Release them first (splent feature:release) or remove them\n"
            f"  from the product (splent feature:remove).",
            fg="yellow",
        )
        if not click.confirm("\n  Continue anyway?", default=False):
            raise SystemExit(1)
        click.echo()

    def prod_env_file(clean: str) -> str | None:
        f_docker = compose.feature_docker_dir(workspace, clean)
        if not os.path.isdir(f_docker):
            return None
        prod_example = os.path.join(f_docker, ".env.prod.example")
        if os.path.isfile(prod_example):
            return prod_example
        return os.path.join(f_docker, ".env.example")

    # Feature env files, then feature pyprojects, with the product's port
    # offset on feature port variables. Only on those: a port the product
    # wrote itself is already the port it means.
    defaults = collect_feature_defaults(
        workspace, declared_features, product, prod_env_file
    )
    feature_defaults = defaults.values
    tunable_keys |= defaults.tunable

    # And what the product decides about those features, which beats their
    # defaults and loses to the product's own env file, exactly as in
    # product:env --merge. The two paths have to agree: a deploy template
    # that disagreed with dev would only be found in production.
    env_result = merge_env_dicts(feature_defaults, _declared_config(pyproject_path))
    env_result = merge_env_dicts(env_result, product_env)

    # Resolve the product placeholders. A feature that talks to the product's
    # web server writes ``__PRODUCT___web`` (the dev container is
    # ``<product>_web``), but the production container is named
    # ``<product>_web_deploy`` by the prod compose template, and dev and prod
    # share the product network, so the prod service cannot simply take the
    # dev name as an alias. The CLI owns both names, so it owns the mapping.
    for k, v in env_result.items():
        if "__PRODUCT__" in v:
            env_result[k] = v.replace(
                "__PRODUCT___web", f"{product}_web_deploy"
            ).replace("__PRODUCT__", product)

    # Remove __FEATURE_HOST_DIR__ variables — not needed in prod
    # (templates are baked into Docker images, no bind mounts)
    env_result = {
        k: v
        for k, v in env_result.items()
        if "__FEATURE_HOST_DIR__" not in v and "FEATURE_HOST_DIR" not in k
    }

    # Ensure SPLENT_ENV is set to prod in deploy artifacts
    env_result["SPLENT_ENV"] = "prod"

    # The network this product's containers meet on, derived rather than
    # chosen. It matters most here: several products of one line are deployed
    # to the same host, and on a shared network their service names collide,
    # so each product's web container resolves a name that may answer from a
    # sibling product's container.
    env_result["SPLENT_NETWORK"] = compose.network_name(product)

    # Drop markers for keys that the merge removed, so the example never
    # advertises a tunable that is not in the file.
    tunable_keys &= set(env_result)

    env_deploy_path = os.path.join(docker_path, ".env.deploy.example")
    # Written as the directory's owner, not as root: the CLI runs as root in
    # its container and these files live in the user's product.
    atomic_write(
        env_deploy_path,
        "".join(
            (f"{USER_TUNABLE_COMMENT}\n" if k in tunable_keys else "") + env_line(k, v)
            for k, v in env_result.items()
        ),
        dir_owner=True,
    )

    click.echo(f"✅ Created: {env_deploy_path}")

    # ---------------------------------------------------------
    # 2) Copy feature Dockerfiles into product docker/features/
    # ---------------------------------------------------------
    # Rebuilt from scratch, once, before both collectors: they share the
    # per-service directories and skip whatever is already there.
    _reset_features_dir(docker_path)
    build_services = _collect_feature_dockerfiles(
        workspace, declared_features, docker_path, "prod"
    )
    if build_services:
        click.echo(
            f"✅ Copied Dockerfiles for {len(build_services)} feature service(s)."
        )

    # Copy supporting files (config templates, etc.) for ALL features with docker/
    assets_copied = _collect_feature_assets(
        workspace, declared_features, docker_path, "prod"
    )
    if assets_copied:
        click.echo(
            f"✅ Copied {assets_copied} supporting asset(s) to docker/features/."
        )
    # The CLI runs as root in its container: the tree it just recreated goes
    # back to the owner of docker/, or the user can no longer git pull it.
    features_dir = os.path.join(docker_path, "features")
    if os.path.isdir(features_dir) and not os.path.islink(features_dir):
        give_tree_to_its_owner(features_dir, owner_of=docker_path)

    # ---------------------------------------------------------
    # 3) docker-compose.deploy.yml (product + features merged)
    # ---------------------------------------------------------
    click.echo("\n🐳 Generating docker-compose.deploy.yml...")

    product_compose_file = (
        os.path.join(docker_path, "docker-compose.prod.yml")
        if os.path.isfile(os.path.join(docker_path, "docker-compose.prod.yml"))
        else os.path.join(docker_path, "docker-compose.yml")
    )

    compose_result = load_compose_file(product_compose_file)

    seen_compose: set[str] = set()
    for feat in declared_features:
        clean = compose.normalize_feature_ref(feat)
        if clean in seen_compose:
            continue
        seen_compose.add(clean)

        f_docker = compose.feature_docker_dir(workspace, clean)
        if not os.path.isdir(f_docker):
            continue

        feature_compose_file = (
            os.path.join(f_docker, "docker-compose.prod.yml")
            if os.path.isfile(os.path.join(f_docker, "docker-compose.prod.yml"))
            else os.path.join(f_docker, "docker-compose.yml")
        )

        feature_compose = load_compose_file(feature_compose_file)
        label = clean.split("/")[-1] if "/" in clean else clean
        compose_result = merge_compose(
            compose_result,
            feature_compose,
            label=label,
            build_services=build_services,
            rewrite_mounts=True,
        )

    # Check for port conflicts in merged result
    port_map: dict[str, list[str]] = {}  # "host_port" -> [service_names]
    for svc_name, svc_def in compose_result.get("services", {}).items():
        for p in svc_def.get("ports", []):
            # Entries may be "5123:5000" or "<bind host>:5123:5000", and the
            # bind host may itself contain ":" when written as ${VAR:-default},
            # so take the host port from the right-hand end.
            parts = str(p).split(":")
            host_port = parts[-2] if len(parts) >= 2 else parts[0]
            port_map.setdefault(host_port, []).append(svc_name)

    for port, services in port_map.items():
        if len(services) > 1:
            click.secho(
                f"  ⚠️  Port {port} declared by multiple services: {', '.join(services)}",
                fg="yellow",
            )

    # Inject .env.deploy volume mount into the web service so the
    # entrypoint can sync deploy vars over the baked dev .env. The prod
    # template names that service <product>_web_deploy; <product>_web is what
    # compose files generated before that rename still call it.
    env_deploy_mount = (
        f"${{{HOST_DOCKER_DIR_VAR}:-.}}/.env.deploy"
        f":/workspace/{product}/docker/.env.deploy:ro"
    )
    services = compose_result.get("services") or {}
    web_name = next(
        (n for n in (f"{product}_web_deploy", f"{product}_web") if n in services),
        None,
    )
    if web_name is None:
        click.secho(
            f"  No {product}_web_deploy service in the deploy compose, so "
            ".env.deploy is not mounted into the app container.",
            fg="yellow",
        )
    else:
        web_def = services[web_name]
        volumes = web_def.get("volumes") or []
        if env_deploy_mount not in volumes:
            web_def["volumes"] = [*volumes, env_deploy_mount]

    deploy_compose_path = os.path.join(docker_path, "docker-compose.deploy.yml")
    atomic_write(
        deploy_compose_path,
        yaml.safe_dump(compose_result, sort_keys=False),
        dir_owner=True,
    )

    click.echo(f"✅ Created: {deploy_compose_path}")

    # ---------------------------------------------------------
    # 4) splent.contracts.json, before the image that ships it
    # ---------------------------------------------------------
    contracts_path = os.path.join(product_path, CONTRACTS_SNAPSHOT)
    atomic_write(
        contracts_path,
        json.dumps(_contracts_snapshot(workspace, declared_features), indent=2) + "\n",
        dir_owner=True,
    )
    click.echo(f"✅ Created: {contracts_path}")

    # ---------------------------------------------------------
    # 5) Docker image build
    # ---------------------------------------------------------
    if no_image:
        click.echo("\n⏩ Skipping Docker image build (--no-image).")
    else:
        dockerfile = production_dockerfile(product, docker_path)
        if not os.path.isfile(dockerfile):
            click.secho(
                f"\n⚠️  Dockerfile not found: {dockerfile}\n"
                f"   Run 'splent product:sync-template' to generate it.",
                fg="yellow",
            )
        else:
            data = load_toml(pyproject_path, what="pyproject.toml")
            version = data.get("project", {}).get("version", "latest")

            click.echo(f"\n🐳 Building Docker image: {product}:{version}...")

            try:
                build_production_image(
                    product,
                    workspace,
                    docker_path,
                    [f"{product}:{version}", f"{product}:latest"],
                )
                click.echo(f"✅ Image built: {product}:{version}")
            except subprocess.CalledProcessError:
                click.secho("❌ Docker image build failed.", fg="red")
                raise SystemExit(1)

    click.echo("\n🎯 product:build completed successfully.")


cli_command = product_build
