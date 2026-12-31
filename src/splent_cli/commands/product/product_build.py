import json
import os
import subprocess
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace

import yaml
import click
from splent_cli.services import context, compose, deploy_bundle
from splent_cli.services.preflight import run_preflight
from splent_cli.services.upgrade_trial import dependency_order
from splent_cli.utils.workspace_entities import docker_name, package_of
from splent_cli.utils.feature_utils import read_features_from_data
from splent_cli.utils.running_version import cli_version
from splent_cli.utils.dependency_overrides import (
    OVERRIDES_FILE,
    product_overrides,
    write_overrides,
)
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
from splent_cli.services import web_container
from splent_cli.utils.git import git
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils import project_toml
from splent_cli.utils.refs import bare_name, short_name


# ── User-tunable env vars ─────────────────────────────────────────────────────
# A comment line starting with "user-tunable" marks the key on the NEXT
# key=value line as belonging to the deployment operator, not to the template.
# The marker travels from any product/feature .env.*.example into the generated
# deploy/.env.example, and product:deploy honours it: a marked key the operator
# edited is kept, and one they deleted is not put back. Without the marker the
# template stays the source of truth, which is the historical behaviour.
USER_TUNABLE_MARKER = "user-tunable"

# The product-level snapshot of the features' refinement metadata, read by
# splent_framework.managers.feature_manager in a built image. Name and format
# are the framework's (CONTRACTS_SNAPSHOT, CONTRACTS_FORMAT).
CONTRACTS_SNAPSHOT = "splent.contracts.json"
CONTRACTS_FORMAT = 1

# What the production image installs besides the features, in the product's
# pyproject.toml beside the feature pins, where pip does not read it: the
# framework and the CLI as [project] dependencies would replace the editable
# workspace checkouts development runs on. product:build keeps the framework
# and the CLI at the versions the product is built with; the production
# Dockerfile reads the table with tomllib. A bare version means exactly that
# version, anything else is a pip specifier.
RUNTIME_TABLE = ("tool", "splent", "runtime")
RUNTIME_DEFAULTS = {"gunicorn": ">=23,<24"}
# Where those pins lived before, in a file of their own. Removed by the build
# that moves them into pyproject.toml.
LEGACY_REQUIREMENTS_FILE = "requirements.prod.txt"

# Every third-party package the production image installs, at the version the
# last build resolved, read back from the image with pip freeze. The
# Dockerfile applies it as a constraint on every pip install, so two builds of
# one commit install the same set. Versioned in docker/.
LOCK_FILE = "requirements.lock"
OVERRIDES_REL = f"docker/{OVERRIDES_FILE}"
# What the features' bundles are and ship, which the image verifies the
# installed ones against (splent_cli.utils.frontend_check). Versioned in
# docker/ too.
FRONTEND_LOCK_FILE = "frontend.lock.json"
LOCK_HEADER = (
    "# Every third-party package the production image installs, at the version\n"
    "# the last build resolved. Written by splent product:build and\n"
    "# product:release from the image itself. Do not edit it.\n"
)

# Database settings every product names the same way. A template writes <SET>
# for them, and the CLI fills them in rather than ask: nobody needs to choose
# what the database is called.
_DATABASE_NAMES = {
    "MARIADB_DATABASE": "{product}_db",
    "MARIADB_USER": "{product}_db_user",
    "MARIADB_TEST_DATABASE": "{product}_db_test",
}

# Text appended after the marker in generated files, so an operator reading
# deploy/.env.example or deploy/.env knows what the marker means.
USER_TUNABLE_COMMENT = (
    f"# {USER_TUNABLE_MARKER}: yours to edit. "
    "product:deploy keeps your value and does not re-add the key if you delete it."
)


# ── Optional operator settings ───────────────────────────────────────────────
# Settings the production container reads when they are set and does fine
# without: nothing has to be chosen for a first deploy, so a template need not
# carry them as live lines. Each one is the operator's, like a user-tunable
# key. When a deploy env file does not set one, it is written at the end as a
# commented line with its explanation, so the operator editing deploy/.env on
# the server sees what exists and what it does. Once uncommented it is kept on
# every later deploy, even though the template never names it.
OPTIONAL_DEPLOY_SETTINGS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "SPLENT_TRUSTED_PROXIES",
        "1",
        (
            "Reverse proxies whose X-Forwarded headers reach the app. 1 behind",
            "the usual TLS front, and 1 behind a proxy feature of the product",
            "that is the only hop the app talks to and forwards one value of",
            "each header, at the edge or behind that front. One more only for a",
            "proxy that adds its own value to them. 0 when nothing is in front.",
            "Unset means 0, so behind a proxy every caller shares the proxy's",
            "address and X-Forwarded-Proto is ignored.",
        ),
    ),
    (
        "GUNICORN_WORKERS",
        "4",
        (
            "Gunicorn workers. Unset means 2 x CPUs + 1, counted by nproc in the",
            "container, which does not see a --cpus quota. Each worker holds its",
            "own copy of the app in memory.",
        ),
    ),
    (
        "GUNICORN_TIMEOUT",
        "120",
        ("Seconds a worker may spend on one request. Unset means 120.",),
    ),
    (
        "SPLENT_COOKIE_SECURE",
        "true",
        (
            "Cookies marked Secure, sent over HTTPS only. Unset means Secure",
            "whenever the request arrived over HTTPS, directly or through the",
            "trusted proxy. true forces it on every cookie, false never sets it.",
        ),
    ),
    (
        "SPLENT_IMAGE",
        "git.splent.io/<org>/<product>:stable",
        (
            "Image the web service runs instead of the one docker-compose.yml",
            "names. A feature that redeploys from a registry follows it too.",
        ),
    ),
    (
        "SPLENT_WEB_PORT",
        "8080",
        ("Host port of the web app. Unset means the one docker-compose.yml names.",),
    ),
    (
        "SPLENT_DB_PORT",
        "33060",
        (
            "Host port of the database, on loopback unless SPLENT_DB_BIND_HOST",
            "says otherwise. Unset means the one docker-compose.yml names.",
        ),
    ),
    (
        "MAX_CONTENT_LENGTH",
        "64M",
        (
            "Largest request body the app reads, in bytes or with K, M or G.",
            "Bigger uploads get 413. Unset means 16 MB, 0 means no limit.",
        ),
    ),
)
OPTIONAL_DEPLOY_KEYS = frozenset(key for key, _, _ in OPTIONAL_DEPLOY_SETTINGS)


def render_deploy_env(
    env_vars: dict, tunable_keys: set, required: set | frozenset = frozenset()
) -> str:
    """The text of deploy/.env or deploy/.env.example.

    One ``KEY=value`` line per variable. A key docker compose up refuses to
    start without is preceded by the required marker, an operator-owned key by
    the user-tunable marker. Then every optional setting the file does not
    set, commented out with its explanation. product:build, product:deploy
    and product:env --merge --prod all write through this, so the files never
    disagree on what the operator is told.
    """
    owned = set(tunable_keys) | OPTIONAL_DEPLOY_KEYS

    def marker(key: str) -> str:
        if key in required:
            return f"{deploy_bundle.required_comment(key)}\n"
        if key in owned:
            return f"{USER_TUNABLE_COMMENT}\n"
        return ""

    text = "".join(marker(k) + env_line(k, v) for k, v in env_vars.items())
    unset = [item for item in OPTIONAL_DEPLOY_SETTINGS if item[0] not in env_vars]
    if unset:
        text += "\n# Optional settings. Uncomment a line to use it.\n"
        for key, example, explanation in unset:
            text += "#\n"
            text += "".join(f"# {line}\n" for line in explanation)
            text += f"# {key}={example}\n"
    return text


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

    name = context.product_name(product) or product
    return zlib.crc32(name.encode("utf-8")) % 1000


@dataclass
class FeatureDefaults:
    """What a product's features bring before the product has its say."""

    values: dict[str, str] = field(default_factory=dict)
    # Keys a feature env file marks as user-tunable.
    tunable: set[str] = field(default_factory=set)
    # Keys some feature declares in its [tool.splent.config].
    declared: list[str] = field(default_factory=list)
    # The ones two features declare with different values.
    contested: set[str] = field(default_factory=set)
    # (key, original, adjusted) for every port that got the offset.
    port_adjusted: list[tuple[str, int, int]] = field(default_factory=list)


def _after_what_they_require(workspace: str, clean_refs: list[str]) -> list[str]:
    """The features as declared, each after the ones its contract requires.

    A feature that builds on another sets it up: explore turns off the page
    of search, whichever of them the product lists first.
    """
    from splent_cli.utils.feature_requirements import requirement_names

    items = []
    for clean in clean_refs:
        try:
            with open(_feature_pyproject(workspace, clean), "rb") as f:
                splent = project_toml.load(f).get("tool", {}).get("splent", {})
        except (OSError, tomllib.TOMLDecodeError):
            splent = {}
        requires = splent.get("contract", {}).get("requires", {}).get("features")
        items.append(
            SimpleNamespace(
                ref=clean,
                feature=SimpleNamespace(short=short_name(clean)),
                requires=[short_name(n) for n in requirement_names(requires or [])],
            )
        )
    return [item.ref for item in dependency_order(items)]


def collect_feature_defaults(
    workspace: str,
    features: Sequence[str],
    product: str,
    env_file_of: Callable[[str], str | None],
) -> FeatureDefaults:
    """The feature layers of a product's environment, weakest first.

      1. every feature's env file (``env_file_of(clean_ref)``)
      2. every feature's ``[tool.splent.config]``

    Within a layer a feature wins over the ones its contract requires, and
    the feature declared later over any other. A feature's pyproject beats
    every feature's env file. Port variables then get the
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
    clean_refs = _after_what_they_require(workspace, clean_refs)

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
        result.contested |= {
            k
            for k, v in declared.items()
            if k in result.declared and result.values[k] != v
        }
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
HOST_DEPLOY_DIR_VAR = deploy_bundle.HOST_DEPLOY_DIR_VAR


def host_deploy_dir_env(workspace: str, product: str) -> dict:
    """Environment for running the deploy compose from the CLI container.

    Inside the container the compose file sits under /workspace/<product>/deploy
    but the daemon binds host paths, so relative mounts would point at a
    directory the host does not have. SPLENT_HOST_PROJECT_DIR (the workspace
    path on the host) is what makes them resolvable; when it is not set the
    caller is not in the container and the compose file's own directory is the
    right answer, so nothing is exported.
    """
    host_project_dir = os.getenv("SPLENT_HOST_PROJECT_DIR")
    if not host_project_dir:
        return {}
    return {
        HOST_DEPLOY_DIR_VAR: os.path.join(
            host_project_dir, product, deploy_bundle.BUNDLE_DIR
        )
    }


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


# ── What the production image installs from PyPI ─────────────────────────────


def framework_version(workspace: str) -> str:
    """The splent_framework version this product is developed against.

    The workspace's checkout when there is one, which is what development ran,
    else the installed package. Its version only moves when the framework is
    released, so this is always a version PyPI serves or is about to.
    """
    pyproject = os.path.join(workspace, "splent_framework", "pyproject.toml")
    if os.path.isfile(pyproject):
        declared = load_toml(pyproject).get("project", {}).get("version")
        if declared:
            return str(declared)
    from splent_cli.utils.running_version import installed_version

    # An editable install's metadata keeps the version of the day it was
    # installed; installed_version reads its checkout instead.
    installed = installed_version("splent_framework")
    if installed:
        return installed
    raise click.ClickException(
        "splent_framework is neither in the workspace nor installed, so the "
        "image cannot be told which version to install."
    )


def runtime_pins(workspace: str) -> dict:
    """{package: version} the production image installs from PyPI."""
    return {
        "splent_framework": framework_version(workspace),
        "splent_cli": cli_version(),
    }


def runtime_requirement(name: str, spec: str) -> str:
    """One entry of [tool.splent.runtime] as a pip requirement."""
    spec = str(spec).strip()
    return f"{name}=={spec}" if spec[:1].isdigit() else f"{name}{spec}"


def write_runtime_pins(pyproject_path: str, workspace: str) -> dict | None:
    """Keep [tool.splent.runtime] at the framework and CLI of this build.

    Other entries (gunicorn, anything the product added) are left as they are,
    and the file is only written when something changes, through the editor
    that keeps comments and layout. Returns the table when it changed.

    A product that follows a release of its line runs the versions the line was
    tested with, so nothing is written there.
    """
    from splent_framework.utils.product_line import follows_a_line

    from splent_cli.utils.toml_edit import edit_toml

    with open(pyproject_path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    if follows_a_line(tomllib.loads(text)):
        return None
    data = load_toml(pyproject_path, what="pyproject.toml")
    splent = data.setdefault("tool", {}).setdefault("splent", {})
    current = dict(splent.get("runtime") or {})
    # The framework and the CLI first, where a reader of a new table looks.
    wanted = dict(runtime_pins(workspace))
    for name, spec in {**RUNTIME_DEFAULTS, **current}.items():
        wanted.setdefault(name, spec)
    if wanted == current:
        return None
    splent["runtime"] = wanted
    atomic_write(pyproject_path, edit_toml(text, data), newline="")
    return wanted


def _canonical(name: str) -> str:
    import re

    return re.sub(r"[-_.]+", "-", name).lower()


def lock_text(freeze_output: str, product: str) -> str:
    """docker/requirements.lock from what pip freeze reports in the image.

    SPLENT's own packages (the framework, the CLI, every feature) and the
    product are left out: their versions are pinned where they are chosen, in
    pyproject.toml, and a feature installed from its git tag is not something
    a constraints file can name.
    """
    product_name = _canonical(product)
    kept = []
    for line in freeze_output.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-")) or " @ " in line or "==" not in line:
            continue
        name = _canonical(line.split("==", 1)[0])
        if name.startswith("splent") or name == product_name:
            continue
        kept.append(line)
    return LOCK_HEADER + "".join(f"{line}\n" for line in sorted(kept, key=str.lower))


def ensure_lock(docker_path: str) -> str:
    """The lock's path, written with no pin yet when the product has none."""
    path = os.path.join(docker_path, LOCK_FILE)
    if not os.path.isfile(path):
        atomic_write(path, LOCK_HEADER, dir_owner=True)
    return path


def write_lock_from_image(image: str, product: str, docker_path: str) -> int:
    """Pin in docker/requirements.lock what ``image`` installed. Returns how many."""
    frozen = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "pip", image, "freeze"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    text = lock_text(frozen, product)
    atomic_write(os.path.join(docker_path, LOCK_FILE), text, dir_owner=True)
    return sum(1 for line in text.splitlines() if line and not line.startswith("#"))


def resolve_lock(product: str, workspace: str, docker_path: str) -> int:
    """Resolve the third-party packages afresh and pin them in the lock.

    Builds the image's build stage with SPLENT_FRESH_LOCK=1, which leaves the
    current lock out, and reads back what it installed. product:release runs
    this before its commit, so the lock it commits is what its image installs.
    """
    tag = f"{product}:lock"
    subprocess.run(
        production_image_build_command(
            product,
            workspace,
            docker_path,
            [tag],
            extra=("--target", "builder", "--build-arg", "SPLENT_FRESH_LOCK=1"),
        ),
        check=True,
    )
    return write_lock_from_image(tag, product, docker_path)


def pypi_serves(package: str, version: str) -> bool | None:
    """Whether PyPI serves ``package==version``. None when it could not be asked."""
    import requests

    url = f"https://pypi.org/pypi/{package}/{version.lstrip('v')}/json"
    try:
        response = requests.get(url, timeout=10)
    except requests.RequestException:
        return None
    if response.status_code == 200:
        return True
    if response.status_code == 404:
        return False
    return None


def unpublished_runtime_pins(workspace: str) -> list[str]:
    """``name==version`` of every runtime pin PyPI says it does not serve."""
    return [
        f"{name}=={version}"
        for name, version in runtime_pins(workspace).items()
        if pypi_serves(name, version) is False
    ]


def production_dockerfile(product: str, docker_path: str) -> str:
    """Path of the product's production Dockerfile, docker/Dockerfile.<product>.prod."""
    return os.path.join(docker_path, f"Dockerfile.{context.product_name(product)}.prod")


# What a production Dockerfile from an older CLI does that this one cannot
# feed, each with what it says about it.
STALE_DOCKERFILE_MARKERS = (
    (
        "COPY splent_framework",
        "copies splent_framework/ from the workspace, which the product's own "
        "build context does not have",
    ),
    (
        LEGACY_REQUIREMENTS_FILE,
        f"installs docker/{LEGACY_REQUIREMENTS_FILE}, which [tool.splent.runtime] "
        "in pyproject.toml replaces",
    ),
)


def stale_dockerfile(dockerfile: str) -> str | None:
    """Why the production Dockerfile predates this CLI, or None when it does not."""
    try:
        with open(dockerfile, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    for marker, why in STALE_DOCKERFILE_MARKERS:
        if marker in text:
            return why
    return None


def forge_build_args() -> list[str]:
    """``--build-arg`` pairs for the forge settings that are set."""
    args: list[str] = []
    for var in FORGE_BUILD_ARG_VARS:
        value = os.getenv(var)
        if value:
            args += ["--build-arg", f"{var}={value}"]
    return args


def production_image_build_command(
    product: str,
    workspace: str,
    docker_path: str,
    tags: Sequence[str],
    context: str | None = None,
    extra: Sequence[str] = (),
) -> list[str]:
    """The ``docker build`` that produces the product's production image.

    The Dockerfile is docker/Dockerfile.<product>.prod and the build context
    is the product's own repository and nothing else: whatever else the image
    needs it installs from PyPI, at pinned versions. product:build and
    product:release share this, so the image a release pushes is the image a
    clone of the repository builds. ``context`` is another copy of the product
    to build instead, such as the commit product:release exports.
    """
    if context is None:
        context = os.path.join(workspace, product)
        dockerfile = production_dockerfile(product, docker_path)
    else:
        dockerfile = production_dockerfile(product, os.path.join(context, "docker"))
    cmd = ["docker", "build"]
    for tag in tags:
        cmd += ["-t", tag]
    cmd += forge_build_args()
    cmd += list(extra)
    cmd += ["-f", dockerfile, context]
    return cmd


def export_commit(repository: str, destination: str) -> None:
    """Write the files of HEAD in ``repository`` into ``destination``.

    Exactly what a clone of the commit holds: nothing untracked, nothing
    ignored, nothing changed and not committed. Built from a directory rather
    than streamed to docker build as a tar, because Docker applies
    <Dockerfile>.dockerignore to a directory context only.
    """
    archive = subprocess.Popen(
        ["git", "archive", "--format=tar", "HEAD"],
        cwd=repository,
        stdout=subprocess.PIPE,
    )
    try:
        subprocess.run(
            ["tar", "-xf", "-", "-C", destination], stdin=archive.stdout, check=True
        )
    finally:
        if archive.stdout:
            archive.stdout.close()
        returncode = archive.wait()
    if returncode != 0:
        raise subprocess.CalledProcessError(returncode, ["git", "archive", "HEAD"])


def build_production_image(
    product: str,
    workspace: str,
    docker_path: str,
    tags: Sequence[str],
    *,
    stage_model: bool = True,
    committed: bool = False,
    fresh_lock: bool = False,
) -> None:
    """Build the production image under ``tags``.

    Stages the SPL's UVL model first (stage_spl_model), so every production
    image ships it. product:build stages it earlier, also with --no-image,
    and passes ``stage_model=False``.

    ``committed`` builds from what HEAD holds rather than from the working
    tree, which is what product:release does: the image it pushes is then the
    image a clone of the release tag builds, and no local file that git never
    saw (a CLI state file, a stray note in src/) can end up in it.

    Raises ``subprocess.CalledProcessError`` when the build fails, so each
    caller reports it in its own voice.
    """
    import tempfile

    if stage_model:
        staged = stage_spl_model(workspace, product, docker_path)
        if staged:
            click.echo(f"  Staged the UVL model: {staged}")
    extra = ("--build-arg", "SPLENT_FRESH_LOCK=1") if fresh_lock else ()
    if not committed:
        subprocess.run(
            production_image_build_command(
                product, workspace, docker_path, tags, extra=extra
            ),
            check=True,
        )
        return
    with tempfile.TemporaryDirectory(prefix="splent_image_") as tree:
        export_commit(os.path.join(workspace, product), tree)
        subprocess.run(
            production_image_build_command(
                product, workspace, docker_path, tags, context=tree, extra=extra
            ),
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
    copied Dockerfile in the deploy bundle's features/ directory.

    When ``rewrite_mounts`` is True (deploy builds), bind mounts that
    reference ``${*FEATURE_HOST_DIR}`` are rewritten to the copy under the
    deploy bundle's features/ directory, addressed as
    ``${SPLENT_HOST_DEPLOY_DIR:-.}/features/...``. The bundle is versioned
    and cloned onto hosts that have nothing but git and docker, so it must
    not carry the absolute path of the machine that built it: with the
    variable unset Compose resolves ``.`` against the compose file, which is
    right on any host that runs Compose natively. Only ``product:deploy``
    from inside the CLI container sets SPLENT_HOST_DEPLOY_DIR, because there
    the compose file lives at /workspace/... while the daemon mounts host
    paths (see ``host_deploy_dir_env``).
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
                        # The image is built here, from the copied Dockerfile.
                        # Without this Compose first tries to pull the name
                        # from Docker Hub, and an image someone published
                        # under it would run instead of the feature's.
                        svc_def.setdefault("pull_policy", "build")
                    else:
                        if "image" not in svc_def:
                            svc_def["image"] = f"splent/{svc}:latest"
                        del svc_def["build"]
                # Rewrite bind mounts from FEATURE_HOST_DIR to local features/
                if rewrite_mounts and "volumes" in svc_def:
                    new_vols = []
                    for vol in svc_def["volumes"]:
                        if isinstance(vol, str) and "FEATURE_HOST_DIR" in vol:
                            # ${PROXY_FEATURE_HOST_DIR}/docker/proxy/templates/x.conf
                            # → ./features/splent_feature_proxy/proxy/templates/x.conf
                            parts = vol.split(":", 1)
                            host_path = parts[0]
                            rest = ":" + parts[1] if len(parts) > 1 else ""
                            # Strip the env var and /docker/ prefix
                            # e.g. ${PROXY_FEATURE_HOST_DIR}/docker/proxy/... → proxy/...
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
                                f"${{{HOST_DEPLOY_DIR_VAR}:-.}}/features/{svc}/{relative}{rest}"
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
    """Empty <product>/deploy/features/ before the collectors fill it again.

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


# ── Production policies for the deploy compose ────────────────────────────────
# Without a restart policy a container that stops is never started again: a
# host reboot, a docker daemon restart or an OOM kill left the product down
# until somebody noticed. "unless-stopped" brings every service back in all of
# those cases and still respects an operator's own `docker stop`. A service
# that already says how it restarts (a feature shipping "always", "no" for a
# one-shot job, or a deploy.restart_policy) keeps its own policy. A feature
# with a one-shot service must declare restart: "no", quoted.
RESTART_POLICY = "unless-stopped"

# The web container's health probe, which product:deploy waits on too.
# Python is the one interpreter every production image has, so the probe
# needs no extra package (curl is not guaranteed). It asks the framework's
# /readyz (splent_framework 1.21 and later): 200 when the database and the
# services the product declares answer, 503 when they do not. The framework
# answers it before the app's own code runs, so TRUSTED_HOSTS never sees
# it. "/" did not do: with TRUSTED_HOSTS set it answers 400 to a request
# for 127.0.0.1, and a broken database could still serve a cached page.
# Any other answer at /readyz comes from the app's own routes: a framework
# older than 1.21, or a product that turned the probe off. That app is
# healthy when "/" answers below 500, the probe it had before.
WEB_HEALTH_PROBE = (
    "import http.client as h\n"
    "def status(path):\n"
    "    c = h.HTTPConnection('127.0.0.1', 5000, timeout=4)\n"
    "    c.request('GET', path)\n"
    "    return c.getresponse().status\n"
    "ready = status('/readyz')\n"
    "ok = ready == 200 if ready in (200, 503) else status('/') < 500\n"
    "raise SystemExit(not ok)\n"
)
# The probe CLIs before 1.41 wrote, which product:build replaces with the
# one above: a product created with them has it in its prod compose file.
LEGACY_WEB_HEALTH_PROBES = (
    "import http.client as h; "
    "c = h.HTTPConnection('127.0.0.1', 5000, timeout=4); "
    "c.request('GET', '/'); "
    "raise SystemExit(c.getresponse().status >= 500)",
)
WEB_HEALTHCHECK = {
    "test": ["CMD", "python3", "-c", WEB_HEALTH_PROBE],
    "interval": "30s",
    "timeout": "5s",
    "retries": 3,
    # A cold start waits for the database and runs every feature's
    # migrations before gunicorn binds, so failures in this window do not
    # count against the container.
    "start_period": "180s",
}

# Same probe as the scaffolded prod compose, for a database service an older
# compose file declared without one. $$ is Compose's escape for a literal $,
# so the variables are expanded by the shell inside the container.
DB_HEALTHCHECK = {
    "test": [
        "CMD-SHELL",
        "mariadb -u$${MARIADB_USER} -p$${MARIADB_PASSWORD} -e 'SELECT 1'",
    ],
    "interval": "5s",
    "timeout": "5s",
    "retries": 30,
    "start_period": "10s",
}


def _apply_restart_policy(svc_def: dict) -> None:
    """Give one service RESTART_POLICY unless it already says how it restarts.

    A feature service that must not come back once it finishes (an init or
    migration job) declares ``restart: "no"``, quoted. Unquoted, YAML reads it
    as false, which Compose rejects, so false is written back as "no" and the
    job keeps not restarting. A service with ``deploy.restart_policy`` already
    has a policy, and Compose warns about or refuses one that also sets
    ``restart``, so it is left alone.
    """
    if "restart" in svc_def:
        if svc_def["restart"] is False:
            svc_def["restart"] = "no"
        return
    deploy = svc_def.get("deploy")
    if isinstance(deploy, dict) and deploy.get("restart_policy"):
        return
    svc_def["restart"] = RESTART_POLICY


def resolve_product_placeholders(value: str, product: str, *, prod: bool) -> str:
    """Resolve ``__PRODUCT__`` in a feature's value for this product.

    ``__PRODUCT___web`` is the product's web container, which is
    ``<product>_web`` in development and ``<product>_web_deploy`` in
    production (the prod compose template names it). Every other
    ``__PRODUCT__`` is the product name. product:build and
    product:env --merge --prod both write deploy/.env, so both go through
    this: the merge used to replace the plain name only and point a feature
    at the development container's name in production.
    """
    if "__PRODUCT__" not in value:
        return value
    if prod:
        value = value.replace("__PRODUCT___web", web_container.name(product, "prod"))
    # *product* may be the folder, which need not be the product's name
    # (hub_app checked out in hub/): the CI, which checks it out
    # under its name, has to write the same deploy files.
    return value.replace("__PRODUCT__", context.docker_name(product) or product)


def local_or_registry_image(product: str) -> str:
    """The web image of a deploy: ``SPLENT_IMAGE`` when set, else the local build."""
    return "${SPLENT_IMAGE:-" + product + ":latest}"


def apply_production_policies(compose_data: dict, product: str) -> dict:
    """Give every deployed service a restart policy, and the web and database
    services a healthcheck, unless the compose file already set one. A web
    healthcheck that is the probe an older CLI wrote (it asked "/") is
    brought up to WEB_HEALTH_PROBE. The web image becomes
    ``${SPLENT_IMAGE:-<product>:latest}``, so a host can run the image a
    release published instead of building its own.

    Applied by product:build to the merged deploy compose, so every product
    gets it on its next build, whatever its docker-compose.prod.yml says and
    whichever features add services to the deploy.
    """
    services = compose_data.get("services") or {}
    for svc_def in services.values():
        if isinstance(svc_def, dict):
            _apply_restart_policy(svc_def)

    web_name = next(
        (
            n
            for n in (web_container.name(product, "prod"), web_container.name(product))
            if n in services
        ),
        None,
    )
    if web_name and isinstance(services[web_name], dict):
        healthcheck = services[web_name].setdefault(
            "healthcheck", dict(WEB_HEALTHCHECK)
        )
        test = healthcheck.get("test") if isinstance(healthcheck, dict) else None
        if isinstance(test, list) and test and test[-1] in LEGACY_WEB_HEALTH_PROBES:
            healthcheck["test"] = list(WEB_HEALTHCHECK["test"])
        # The local build, unless deploy/.env names a registry image. Only the
        # plain local name is rewritten: an image the product chose on purpose
        # is left alone.
        if services[web_name].get("image") == f"{context.docker_name(product)}:latest":
            services[web_name]["image"] = local_or_registry_image(product)

    docker = context.docker_name(product) or product
    db_name = next(
        (n for n in (f"{docker}_db_deploy", f"{docker}_db") if n in services),
        None,
    )
    if db_name and isinstance(services[db_name], dict):
        image = str(services[db_name].get("image") or "")
        if image.startswith(("mariadb", "library/mariadb")):
            services[db_name].setdefault("healthcheck", dict(DB_HEALTHCHECK))
    return compose_data


# ── The SPL model the production image ships ─────────────────────────────────
# The framework orders features, and their migrations, by the constraints of
# the product's UVL model. It looks for the model in the SPL working copy or in
# .splent_cache/spls/, and an image has neither: the build context leaves the
# cache out. Every boot and every splent command in the container then warned
# that features load in pyproject.toml order. product:build stages the model
# here, inside the product, and the production Dockerfile copies it into the
# image's cache.
SPL_STAGING_DIR = "spl"


def _working_copy_uvl(workspace: str, name: str) -> str | None:
    """The model in the SPL's editable copy, whole, the way find_uvl reads it."""
    from splent_cli.services import line_model, spl_store

    source = spl_store.source_uvl(workspace, name)
    return line_model.whole(source) if source else None


def _published_uvl(workspace: str, pin) -> str | None:
    """The model the pin names, from the cache or else from UVLHub.

    Never the working copy, which may hold edits nobody has published yet.
    """
    from splent_cli.services import spl_store

    for directory in spl_store.cache_candidates(
        workspace, pin.name, pin.version, pin.doi
    ):
        cached = directory / spl_store.uvl_filename(pin.name)
        if cached.is_file():
            return str(cached)
    if not pin.fetchable:
        return None
    try:
        return spl_store.fetch_uvl(workspace, pin, quiet=True)
    except click.ClickException:
        return None


def _same_text(left: str, right: str) -> bool:
    with open(left, "rb") as a, open(right, "rb") as b:
        return a.read() == b.read()


def _choose_spl_model(workspace: str, pin):
    """Which model the image ships, and the pin its metadata may claim.

    The image runs the model the product pins. A working copy that matches
    it, or a pin with no DOI (nothing published to compare with), ships as
    is. A working copy that differs from the published model stays out, with
    a warning. When the published model cannot be had to compare, the working
    copy ships with metadata that claims no DOI or version, so the image never
    presents unpublished edits as the pinned model.
    """
    from splent_cli.services import spl_store

    working = _working_copy_uvl(workspace, pin.name)
    if working and not pin.doi:
        return working, pin
    published = _published_uvl(workspace, pin)
    if published:
        if working and not _same_text(working, published):
            click.secho(
                f"  The working copy of '{pin.name}' differs from the published "
                f"model the product pins ({pin.doi}), so the image ships the "
                "pinned model.\n"
                "  To ship the edits, publish the model and pin the product to "
                "the new DOI.",
                fg="yellow",
            )
        return published, pin
    if working:
        click.secho(
            f"  The working copy of '{pin.name}' could not be checked against "
            f"the published model the product pins ({pin.doi}), so the image "
            "ships it as an unpublished model.\n"
            f"  Run 'splent spl:fetch {pin.name}' and build again to ship the "
            "pinned model.",
            fg="yellow",
        )
        return working, spl_store.SplPin(
            name=pin.name, mirror=pin.mirror, file=pin.file
        )
    return None, pin


def stage_spl_model(workspace: str, product: str, docker_path: str) -> str | None:
    """Copy the product's UVL model to docker/spl/<name>/ for the image.

    The layout is a cache entry, ``<name>/<name>.uvl`` beside a
    ``metadata.toml`` recording the pin, so both the framework and the CLI
    inside the container find it through their ordinary cache lookup. The
    plain ``<name>`` entry is the one both always consult, whatever version
    or DOI the product pins, and the recorded DOI is the pinned one, so it is
    never taken for another model (see _choose_spl_model for a working copy).

    Runs before every production image build (build_production_image), so
    product:release ships the model too, even from a clean clone.

    Returns the staged path, or None when the product pins no SPL or its
    model cannot be found (with a warning, since the image then runs in
    pyproject order). A copy an earlier build staged for the same pin is kept
    when the model cannot be had now, since it is versioned with the product.
    """
    import shutil

    from splent_cli.services import spl_store

    staging_root = os.path.join(docker_path, SPL_STAGING_DIR)

    def clear(keep: str | None = None) -> None:
        # Rebuilt every time, like deploy/features/: a product that changed or
        # dropped its SPL must not ship the old model.
        if os.path.islink(staging_root):
            os.unlink(staging_root)
            return
        if not os.path.isdir(staging_root):
            return
        if keep is None:
            shutil.rmtree(staging_root)
            return
        for entry in os.listdir(staging_root):
            if entry == keep:
                continue
            path = os.path.join(staging_root, entry)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.unlink(path)

    pin = spl_store.read_product_pin(workspace, product)
    if pin is None:
        clear()
        return None

    source, recorded = _choose_spl_model(workspace, pin)
    target_dir = os.path.join(staging_root, pin.name)
    target = os.path.join(target_dir, spl_store.uvl_filename(pin.name))

    if not source or not os.path.isfile(source):
        earlier = (
            not os.path.islink(staging_root)
            and os.path.isfile(target)
            and (not pin.doi or spl_store.cached_doi(target_dir) == pin.doi)
        )
        if earlier:
            clear(keep=pin.name)
            click.secho(
                f"  The UVL model of '{pin.name}' could not be fetched, so the "
                "image ships the copy staged by an earlier build.",
                fg="yellow",
            )
            return target
        clear()
        click.secho(
            f"  The UVL model of '{pin.name}' is not on this machine, so the "
            "image ships without it and features load in pyproject.toml order.\n"
            f"  Run 'splent spl:fetch {pin.name}' and build again.",
            fg="yellow",
        )
        return None

    clear()
    os.makedirs(target_dir, exist_ok=True)
    shutil.copyfile(source, target)
    spl_store.write_metadata(target_dir, recorded)
    give_tree_to_its_owner(staging_root, owner_of=docker_path)
    return target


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

    A feature's [tool.splent.config_schema] goes in too, as
    ``config_schema``: the image resolves and checks its parameters from it.
    So does its [tool.splent.schedule], as ``schedule``: the periodic jobs
    the image's scheduler runs.
    Each default is filled in from [tool.splent.config], except a secret's,
    which never goes to a file baked into the image. A schema that cannot be
    used is left for the pre-flight to report; only its usable keys go in.
    """
    from splent_framework.params.schema import read_pyproject

    features: dict[str, dict] = {}
    missing: list[str] = []
    for feat in declared_features:
        clean = compose.normalize_feature_ref(feat)
        name = bare_name(clean)
        if name in features or name in missing:
            continue
        pyproject = _feature_pyproject(workspace, clean)
        if not os.path.isfile(pyproject):
            missing.append(name)
            continue
        data = load_toml(pyproject)
        splent = data.get("tool", {}).get("splent", {})
        item: dict = {"entry": clean}
        if isinstance(splent, dict):
            if "refinement" in splent:
                item["refinement"] = splent["refinement"]
            contract = splent.get("contract")
            if isinstance(contract, dict) and "extensible" in contract:
                item["extensible"] = contract["extensible"]
            if isinstance(contract, dict) and "requires" in contract:
                # The image loads each feature after what it requires.
                needs = contract["requires"]
                needs = needs.get("features") if isinstance(needs, dict) else None
                item["requires"] = {"features": needs or []}
            declared = read_pyproject(name, data)
            if declared.declared:
                item["config_schema"] = {
                    key: param.as_dict() for key, param in declared.params.items()
                }
            if isinstance(splent.get("schedule"), dict):
                item["schedule"] = splent["schedule"]
        features[name] = item
    if missing:
        click.secho(
            f"  No pyproject.toml found for {', '.join(missing)}, so their "
            f"refinement metadata is not in {CONTRACTS_SNAPSHOT}.\n"
            "  Run 'splent product:resolve' and build again.",
            fg="yellow",
        )
    return {"format": CONTRACTS_FORMAT, "features": features}


def write_frontend_lock(
    workspace: str, product_path: str, data: dict, declared_features: Sequence[str]
) -> str:
    """Write docker/frontend.lock.json for the features the image installs.

    For each one with frontend/, the release, the sha256 of the manifest its
    bundle carries and what the bundle ships, with the provider that
    satisfies each of its peers; the shell; and the features still built in
    legacy mode (splent_cli.utils.frontend_check.lock). The production
    image checks every bundle pip installed against it, and the product's
    CI audits what they ship from it. Returns its path.
    """
    from splent_cli.utils import frontend_check

    check = frontend_check.check_product(workspace, product_path, declared_features)
    path = os.path.join(product_path, "docker", FRONTEND_LOCK_FILE)
    atomic_write(
        path,
        frontend_check.lock_text(frontend_check.lock(check, data)),
        dir_owner=True,
    )
    return path


def _not_shipped(directory, names):
    """Bytecode a local run of a feature left behind, never part of the bundle."""
    return {n for n in names if n == "__pycache__" or n.endswith(".pyc")}


_NOT_SHIPPED = _not_shipped


def _collect_feature_dockerfiles(workspace, declared_features, docker_path, env="prod"):
    """Copy feature Dockerfiles into the deploy bundle's features/ directory.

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

            # Copy to deploy/features/<svc_name>/Dockerfile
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
                    shutil.copytree(src_item, dest_item, ignore=_NOT_SHIPPED)

            build_services[svc_name] = dockerfile

            short = short_name(svc_name)
            click.echo(
                click.style("  copy  ", dim=True)
                + f"{short}/Dockerfile"
                + click.style(f" → deploy/features/{svc_name}/", dim=True)
            )

    return build_services


def _collect_feature_assets(workspace, declared_features, docker_path, env="prod"):
    """Copy non-compose, non-env supporting files (config templates, etc.)
    from every feature that has a docker/ directory into the product's
    deploy/features/<service_name>/ directory.

    This ensures files needed by bind mounts (e.g. nginx templates) are
    available in the deploy artifact, even for features that use a stock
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
                shutil.copytree(src_item, dest_item, ignore=_NOT_SHIPPED)
            copied += 1

    return copied


def unresolved_pins(
    workspace: str, product: str, features: Sequence[str]
) -> list[tuple[str, str]]:
    """Pinned features this workspace has not resolved, each with the reason.

    product:build reads every feature's env file, [tool.splent.config],
    contract and docker services from the release the product pins, which
    is product:resolve's work. Without it the build used to carry on with
    whatever copy of the feature sat at the workspace root, usually an old
    one: the deploy example lost every setting the old copy did not declare,
    and product:deploy then dropped them from the deployment's settings.
    Editable features (no version) are not pinned and are not checked.
    """
    problems = []
    for feat in features:
        clean = compose.normalize_feature_ref(feat)
        org_safe, _, name_ver = clean.partition("/")
        if "@" not in name_ver:
            continue
        cached = str(features_cache(workspace, org_safe, name_ver))
        linked = os.path.join(workspace, product, "features", org_safe, name_ver)
        if not os.path.isdir(cached):
            problems.append((name_ver, "not in .splent_cache"))
        elif not os.path.isdir(linked):
            problems.append((name_ver, f"not linked in {product}/features/"))
    return problems


@dataclass
class DeployArtifacts:
    """What write_deploy_artifacts wrote, for the commands that call it."""

    version: str
    #: The image the bundle runs, a published one when ``published``.
    image: str
    published: bool
    #: Settings docker compose up refuses to start without.
    required: list = field(default_factory=list)
    #: Files and directories written, relative to the product.
    paths: list = field(default_factory=list)


def _has_releases(product_path: str) -> bool:
    """Whether the product has been released: a v* tag in its repository."""
    try:
        tags = git(product_path, "tag", "--list", "v*", timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return tags.returncode == 0 and bool(tags.stdout.strip())


def _published_image(
    product: str, product_path: str, released: bool | None = None
) -> str | None:
    """The image a release of this product publishes on the stable channel.

    None for a product that has none to run: one never released (the bundle
    then builds the image from the repository, so a first deploy works before
    any release), or one whose repository has no remote to name the
    organisation the registry files it under. ``released`` overrides the
    first check, for the release that is about to publish the first image.
    """
    from splent_cli.services import image_registry, release

    if not (_has_releases(product_path) if released is None else released):
        return None

    home = release.home(product_path)
    if home is None:
        # A clone of the product's mirror: what the bundle runs already.
        compose = os.path.join(
            product_path, deploy_bundle.BUNDLE_DIR, "docker-compose.yml"
        )
        if not os.path.isfile(compose):
            return None
        with open(compose, encoding="utf-8") as handle:
            runs = deploy_bundle.published_image(handle.read())
        return f"{runs}:{image_registry.CHANNEL_TAG}" if runs else None
    try:
        registries, mirrors = image_registry.declared_registries(
            os.path.join(product_path, "pyproject.toml")
        )
    except image_registry.RegistryDeclarationError:
        return None
    # Named after the product, never the folder it is checked out in.
    name = docker_name(package_of(product_path))
    targets = [
        t
        for t in image_registry.image_targets(
            name, "0", home.namespace, registries, mirrors, home
        )
        if not t.mirror
    ]
    if not targets:
        return None
    return f"{targets[0].repository}:{image_registry.CHANNEL_TAG}"


def _remove_legacy_bundle(docker_path: str) -> list[str]:
    """Delete what product:build wrote into docker/ before the bundle.

    Only generated files. docker/.env.deploy holds an operator's passwords
    and is product:deploy's to move, never this command's to delete.
    """
    import shutil

    removed = []
    for name in (deploy_bundle.LEGACY_COMPOSE, deploy_bundle.LEGACY_ENV_EXAMPLE):
        path = os.path.join(docker_path, name)
        if os.path.isfile(path):
            os.remove(path)
            removed.append(f"docker/{name}")
    legacy_features = os.path.join(docker_path, "features")
    if os.path.islink(legacy_features):
        os.unlink(legacy_features)
        removed.append("docker/features")
    elif os.path.isdir(legacy_features):
        shutil.rmtree(legacy_features)
        removed.append("docker/features")
    return removed


def write_deploy_artifacts(
    workspace: str,
    product: str,
    declared_features: Sequence[str],
    *,
    publishes_image: bool | None = None,
    runtime_pins: bool = True,
) -> DeployArtifacts:
    """Write everything a host and an image build need, from the pinned releases.

    * ``deploy/``, the bundle a host runs with docker compose alone (see
      :mod:`splent_cli.services.deploy_bundle`);
    * ``[tool.splent.runtime]`` in pyproject.toml, the framework and CLI the
      image installs from PyPI;
    * ``splent.contracts.json`` and ``docker/spl/``, the refinement metadata
      and the UVL model the image reads;
    * ``docker/frontend.lock.json``, the bundles the image verifies;
    * ``docker/requirements.overrides``, the dependency overrides of the
      product and its features (see :mod:`splent_cli.utils.dependency_overrides`).

    All of them are versioned with the product. product:build and
    product:release both go through here, so a release commits exactly what
    its image was built from. ``publishes_image`` says whether the product's
    releases publish an image the bundle can run; left out, it is read from
    whether the product has been released. ``runtime_pins`` False leaves
    pyproject.toml alone, and PyPI unasked, for the refresh a pin change
    triggers (splent_cli.utils.deploy_freshness), which writes what the
    product's CI checks and nothing else.
    """
    product_path = os.path.join(workspace, product)
    docker_path = os.path.join(product_path, "docker")
    pyproject_path = os.path.join(product_path, "pyproject.toml")
    bundle_path = deploy_bundle.bundle_dir(product_path)
    os.makedirs(bundle_path, exist_ok=True)
    give_tree_to_its_owner(bundle_path, owner_of=product_path)
    written: list[str] = []

    data = load_toml(pyproject_path, what="pyproject.toml")
    version = str(data.get("project", {}).get("version") or "latest")

    # ---------------------------------------------------------
    # 1) deploy/.env.example (product + features merged)
    # ---------------------------------------------------------
    click.echo("📦 Generating deploy/.env.example...")

    product_env_file = (
        os.path.join(docker_path, ".env.prod.example")
        if os.path.isfile(os.path.join(docker_path, ".env.prod.example"))
        else os.path.join(docker_path, ".env.example")
    )

    # The product's own file is CONFIGURATION and a feature's file is a
    # DEFAULT, so they are collected separately and the product is applied
    # last. Merging them in declaration order let a feature default overwrite
    # the value the product had chosen: blog_app set COURSES_NAME_PREFIX=BLOG
    # and the deploy template came out with it empty, which would have created
    # unnamed courses with no categories in production.
    product_env, tunable_keys = load_env_file_with_markers(product_env_file)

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
    from splent_cli.utils.feature_params import product_params, read_features
    from splent_cli.utils.front import front_settings

    env_result = merge_env_dicts(
        feature_defaults,
        _declared_config(
            pyproject_path,
            product_params(workspace, load_toml(pyproject_path), "prod"),
        ),
    )
    env_result = merge_env_dicts(env_result, product_env)
    env_result.update(
        front_settings(
            read_features(workspace, declared_features), env_result, product_path
        )
    )

    # Resolve the product placeholders. A feature that talks to the product's
    # web server writes ``__PRODUCT___web`` (the dev container is
    # ``<product>_web``), but the production container is named
    # ``<product>_web_deploy`` by the prod compose template, and dev and prod
    # share the product network, so the prod service cannot simply take the
    # dev name as an alias. The CLI owns both names, so it owns the mapping.
    for k, v in env_result.items():
        env_result[k] = resolve_product_placeholders(v, product, prod=True)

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

    # Settings nobody can choose for the operator. A name the CLI derives for
    # every product (the database and its user) is written out; a secret is
    # left empty, because a value committed in an example is no secret, and
    # the compose file refuses to start until the operator sets it.
    required: list[str] = []
    for key, value in list(env_result.items()):
        if value.strip() != deploy_bundle.SET_PLACEHOLDER:
            continue
        derived = _DATABASE_NAMES.get(key)
        if derived:
            env_result[key] = derived.format(product=context.docker_name(product))
        else:
            env_result[key] = ""
            required.append(key)

    published_image = _published_image(product, product_path, publishes_image)
    image = published_image or f"{product}:{version}"
    if published_image:
        # Live, not commented: the web service reads it, and so does a
        # feature that redeploys the product from its registry, which may
        # have no default of its own.
        env_result["SPLENT_IMAGE"] = published_image
        tunable_keys.add("SPLENT_IMAGE")

    env_example_path = deploy_bundle.env_example(product_path)
    # Written as the directory's owner, not as root: the CLI runs as root in
    # its container and these files live in the user's product.
    atomic_write(
        env_example_path,
        render_deploy_env(env_result, tunable_keys, required=set(required)),
        dir_owner=True,
    )
    written.append(f"{deploy_bundle.BUNDLE_DIR}/{deploy_bundle.ENV_EXAMPLE}")
    click.echo(f"✅ Created: {env_example_path}")

    # ---------------------------------------------------------
    # 2) Feature services' files into deploy/features/
    # ---------------------------------------------------------
    # Rebuilt from scratch, once, before both collectors: they share the
    # per-service directories and skip whatever is already there.
    _reset_features_dir(bundle_path)
    build_services = _collect_feature_dockerfiles(
        workspace, declared_features, bundle_path, "prod"
    )
    if build_services:
        click.echo(
            f"✅ Copied Dockerfiles for {len(build_services)} feature service(s)."
        )
    assets_copied = _collect_feature_assets(
        workspace, declared_features, bundle_path, "prod"
    )
    if assets_copied:
        click.echo(
            f"✅ Copied {assets_copied} supporting asset(s) to deploy/features/."
        )
    # The CLI runs as root in its container: the tree it just recreated goes
    # back to the owner of the product, or the user can no longer git pull it.
    bundle_features = deploy_bundle.features_dir(product_path)
    if os.path.isdir(bundle_features) and not os.path.islink(bundle_features):
        give_tree_to_its_owner(bundle_features, owner_of=product_path)
        written.append(f"{deploy_bundle.BUNDLE_DIR}/{deploy_bundle.FEATURES_DIR}")

    # ---------------------------------------------------------
    # 3) deploy/docker-compose.yml (product + features merged)
    # ---------------------------------------------------------
    click.echo("\n🐳 Generating deploy/docker-compose.yml...")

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

    # Restart policies and healthchecks, for the product's services and for
    # every service a feature added (see apply_production_policies), then
    # everything that lets a host run it with nothing but Docker.
    apply_production_policies(compose_result, product)
    compose_result = deploy_bundle.make_self_contained(
        compose_result,
        product,
        image=image,
        build=None if published_image else deploy_bundle.local_build(product),
        required=required,
    )

    compose_path = deploy_bundle.compose_file(product_path)
    atomic_write(
        compose_path,
        yaml.safe_dump(compose_result, sort_keys=False),
        dir_owner=True,
    )
    written.append(f"{deploy_bundle.BUNDLE_DIR}/{deploy_bundle.COMPOSE_FILE}")
    click.echo(f"✅ Created: {compose_path}")

    override_path = deploy_bundle.build_override_file(product_path)
    if published_image:
        atomic_write(
            override_path,
            yaml.safe_dump(
                deploy_bundle.build_override(product, version), sort_keys=False
            ),
            dir_owner=True,
        )
        written.append(
            f"{deploy_bundle.BUNDLE_DIR}/{deploy_bundle.BUILD_OVERRIDE_FILE}"
        )
    elif os.path.isfile(override_path):
        os.remove(override_path)

    atomic_write(
        deploy_bundle.readme_file(product_path),
        deploy_bundle.readme(
            context.product_name(product) or product,
            image=image,
            published=bool(published_image),
            required=required,
        ),
        dir_owner=True,
    )
    written.append(f"{deploy_bundle.BUNDLE_DIR}/{deploy_bundle.README_FILE}")

    for legacy in _remove_legacy_bundle(docker_path):
        click.echo(click.style("  removed  ", dim=True) + f"{legacy}, now in deploy/")

    # ---------------------------------------------------------
    # 4) What the image installs and reads, pinned
    # ---------------------------------------------------------
    pins = write_runtime_pins(pyproject_path, workspace) if runtime_pins else None
    if runtime_pins:
        written.append("pyproject.toml")
    if pins:
        click.echo(
            "✅ Pinned "
            + ", ".join(f"{name} {spec}" for name, spec in pins.items())
            + " in pyproject.toml [tool.splent.runtime]"
        )
    legacy_requirements = os.path.join(docker_path, LEGACY_REQUIREMENTS_FILE)
    if os.path.isfile(legacy_requirements):
        os.remove(legacy_requirements)
        click.echo(
            click.style("  removed  ", dim=True)
            + f"docker/{LEGACY_REQUIREMENTS_FILE}, now [tool.splent.runtime]"
        )
    ensure_lock(docker_path)
    written.append(f"docker/{LOCK_FILE}")
    overrides = product_overrides(workspace, product, declared_features)
    overrides_changed = write_overrides(product_path, overrides)
    if overrides or (overrides_changed and _tracked(product_path, OVERRIDES_REL)):
        # A removed file is staged too, when git had it.
        written.append(OVERRIDES_REL)
    if overrides_changed:
        click.echo(
            f"✅ Overrides in {OVERRIDES_REL}: {', '.join(overrides)}"
            if overrides
            else f"  removed  {OVERRIDES_REL}, nothing overrides a dependency"
        )
    unpublished = unpublished_runtime_pins(workspace) if runtime_pins else []
    if unpublished:
        click.secho(
            f"  PyPI does not serve {', '.join(unpublished)}, so the image cannot "
            "install it. Release it first.",
            fg="yellow",
        )

    contracts_path = os.path.join(product_path, CONTRACTS_SNAPSHOT)
    atomic_write(
        contracts_path,
        json.dumps(_contracts_snapshot(workspace, declared_features), indent=2) + "\n",
        dir_owner=True,
    )
    written.append(CONTRACTS_SNAPSHOT)
    click.echo(f"✅ Created: {contracts_path}")

    frontend_lock = write_frontend_lock(
        workspace, product_path, data, declared_features
    )
    written.append(f"docker/{FRONTEND_LOCK_FILE}")
    click.echo(f"✅ Created: {frontend_lock}")

    staged_model = stage_spl_model(workspace, product, docker_path)
    if staged_model:
        written.append(f"docker/{SPL_STAGING_DIR}")
        click.echo(f"✅ Staged the UVL model: {staged_model}")

    _warn_ignored(product_path, written)

    return DeployArtifacts(
        version=version,
        image=image,
        published=bool(published_image),
        required=required,
        paths=written,
    )


def _tracked(product_path: str, rel: str) -> bool:
    """Whether git tracks ``rel`` in the product's repository."""
    try:
        return (
            git(product_path, "ls-files", "--error-unmatch", "--", rel).returncode == 0
        )
    except OSError:
        return False


def _warn_ignored(product_path: str, paths: Sequence[str]) -> None:
    """Say when git ignores a file a clean clone needs to deploy or build."""
    try:
        result = git(product_path, "check-ignore", *paths, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return
    ignored = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if ignored:
        click.secho(
            "  .gitignore leaves out what a clean clone needs to deploy and build "
            f"the image: {', '.join(ignored)}.\n"
            "  Remove the rules that match them from the product's .gitignore.",
            fg="yellow",
        )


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

    # Read declared features from pyproject.toml (not glob)
    pydata = load_toml(pyproject_path, what="pyproject.toml")
    declared_features = read_features_from_data(pydata, "prod")

    # ---------------------------------------------------------
    # The releases the product pins, on disk
    # ---------------------------------------------------------
    unresolved = unresolved_pins(workspace, product, declared_features)
    if unresolved:
        click.secho(
            "  The build reads the releases pyproject.toml pins, and these are "
            "not resolved in this workspace.",
            fg="red",
        )
        width = max(len(name) for name, _ in unresolved)
        for name, why in unresolved:
            click.echo(f"    {name.ljust(width)}  {why}")
        click.echo()
        click.echo("  Run splent product:resolve and build again.")
        raise SystemExit(1)

    # ---------------------------------------------------------
    # Pre-flight checks (UVL + feature contracts)
    # ---------------------------------------------------------
    if not skip_preflight:
        if not run_preflight(interactive=True, build_mode=True):
            raise SystemExit(1)

    # Features declared without a version would ship whatever PyPI serves.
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
            f"  the Dockerfile.{context.product_name(product)}.prod builder stage. Without a version\n"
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

    bundle = write_deploy_artifacts(workspace, product, declared_features)

    # ---------------------------------------------------------
    # The image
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
        elif stale := stale_dockerfile(dockerfile):
            click.secho(
                f"\n❌ docker/{os.path.basename(dockerfile)} comes from an older "
                f"CLI, it {stale}.\n"
                f"   Run 'splent product:sync-template {product} --docker' and "
                "build again.",
                fg="red",
            )
            raise SystemExit(1)
        else:
            click.echo(f"\n🐳 Building Docker image: {product}:{bundle.version}...")
            try:
                build_production_image(
                    product,
                    workspace,
                    docker_path,
                    [
                        f"{context.docker_name(product)}:{bundle.version}",
                        f"{context.docker_name(product)}:latest",
                    ],
                    stage_model=False,
                    fresh_lock=True,
                )
                click.echo(f"✅ Image built: {product}:{bundle.version}")
                pinned = write_lock_from_image(
                    f"{product}:{bundle.version}", product, docker_path
                )
                click.echo(
                    f"✅ Pinned {pinned} third-party package(s) in docker/{LOCK_FILE}"
                )
            except subprocess.CalledProcessError:
                click.secho("❌ Docker image build failed.", fg="red")
                raise SystemExit(1)

    click.echo("\n🎯 product:build completed successfully.")


cli_command = product_build
