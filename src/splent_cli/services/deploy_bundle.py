"""The deploy bundle: what a host needs to run a product, and nothing else.

Every product carries one in ``<product>/deploy/``::

    docker-compose.yml        every service of the product and its features
    docker-compose.build.yml  builds the web image from this repository instead
    .env.example              every setting, the required ones empty
    features/<service>/       build contexts and files of the features' services
    README.md                 how to run it

A host clones the product's repository and, from ``deploy/``, runs::

    cp .env.example .env      # then fill in the required values
    docker compose up -d

It needs Docker and nothing else. No SPLENT workspace, no CLI, no framework
checkout, no network created beforehand: the compose file names its own
project, owns its network and pulls the image a release published.
``product:build`` writes the bundle, ``product:release`` commits it with the
release, and ``product:deploy`` is the same ``docker compose up`` run from a
workspace.

Settings with nothing sensible to default to (secrets, an API key issued
elsewhere) are empty in ``.env.example`` and listed under ``x-required`` in
the compose file as ``${VAR:?...}``, so ``docker compose up`` refuses to start
anything until they are set and names the one that is missing. The list only
checks: every container takes its values from ``env_file`` and nowhere else,
so a variable the shell happens to export cannot hand the web container one
password and the database another. A placeholder the
operator forgets to change would otherwise become a real value, and MariaDB
initialises its volume with whatever password it is first given.
"""

from __future__ import annotations

import copy
import os
import re

from splent_cli.services import compose
from splent_cli.services import web_container
from splent_cli.services import context

BUNDLE_DIR = "deploy"
COMPOSE_FILE = "docker-compose.yml"
BUILD_OVERRIDE_FILE = "docker-compose.build.yml"
ENV_FILE = ".env"
ENV_EXAMPLE = ".env.example"
FEATURES_DIR = "features"
README_FILE = "README.md"

#: Where the bundle used to live, inside docker/, and what it was called. Read
#: so a deployment made before the bundle keeps its values, never written.
LEGACY_COMPOSE = "docker-compose.deploy.yml"
LEGACY_ENV = ".env.deploy"
LEGACY_ENV_EXAMPLE = ".env.deploy.example"

#: The bundle's bind mounts point at ``${SPLENT_HOST_DEPLOY_DIR:-.}``. On a
#: host Compose resolves ``.`` next to the compose file, which is right. Only
#: product:deploy run from inside the CLI container sets it, because there the
#: compose file lives at /workspace/... while the daemon mounts host paths.
HOST_DEPLOY_DIR_VAR = "SPLENT_HOST_DEPLOY_DIR"

#: A comment line starting with this marks the key on the next line as one the
#: operator has to set before the first start.
REQUIRED_MARKER = "required"

#: The compose extension field that lists the required settings. Compose
#: interpolates it like the rest of the file, so a missing one stops
#: ``docker compose up``, and otherwise ignores it.
REQUIRED_SECTION = "x-required"

#: The value product and feature templates write for a setting nobody can
#: choose for the operator.
SET_PLACEHOLDER = "<SET>"


# ── Paths ─────────────────────────────────────────────────────────────────────


def bundle_dir(product_path: str) -> str:
    return os.path.join(product_path, BUNDLE_DIR)


def compose_file(product_path: str) -> str:
    return os.path.join(bundle_dir(product_path), COMPOSE_FILE)


def build_override_file(product_path: str) -> str:
    return os.path.join(bundle_dir(product_path), BUILD_OVERRIDE_FILE)


def env_file(product_path: str) -> str:
    return os.path.join(bundle_dir(product_path), ENV_FILE)


def env_example(product_path: str) -> str:
    return os.path.join(bundle_dir(product_path), ENV_EXAMPLE)


def features_dir(product_path: str) -> str:
    return os.path.join(bundle_dir(product_path), FEATURES_DIR)


def readme_file(product_path: str) -> str:
    return os.path.join(bundle_dir(product_path), README_FILE)


def legacy_env_file(product_path: str) -> str:
    return os.path.join(product_path, "docker", LEGACY_ENV)


def operator_env_file(product_path: str) -> str | None:
    """The production settings of this product's deployment, wherever they are.

    ``deploy/.env`` is the place. A deployment made before the bundle keeps
    them in ``docker/.env.deploy`` until its next ``product:deploy`` moves them,
    and until then that file still counts.
    """
    for path in (env_file(product_path), legacy_env_file(product_path)):
        if os.path.isfile(path):
            return path
    return None


def project_name(product: str) -> str:
    """The Compose project the bundle runs as. The compose file names it."""
    return compose.deploy_project_name(product)


def network_name(product: str) -> str:
    """The network the bundle's services meet on, which Compose creates.

    The project's default network, so it never collides with the network a
    development stack of the same product created on the same machine:
    Compose refuses a network of a given name that it did not create itself.
    """
    return f"{project_name(product)}_default"


def web_service(product: str) -> str:
    return web_container.name(product, "prod")


# ── Making the merged compose file self-contained ─────────────────────────────


def required_check(key: str) -> str:
    """The interpolation that makes ``docker compose up`` refuse without ``key``."""
    return "${" + key + ":?" + f"{key} is required, set it in .env" + "}"


def _service_names_networks(svc_def: dict) -> list[str]:
    nets = svc_def.get("networks")
    if isinstance(nets, dict):
        return list(nets)
    if isinstance(nets, list):
        return [n for n in nets if isinstance(n, str)]
    return []


def _drop_networks(svc_def: dict, names: set[str]) -> None:
    nets = svc_def.get("networks")
    if isinstance(nets, dict):
        kept = {k: v for k, v in nets.items() if k not in names}
    elif isinstance(nets, list):
        kept = [n for n in nets if not (isinstance(n, str) and n in names)]
    else:
        return
    if kept:
        svc_def["networks"] = kept
    else:
        del svc_def["networks"]


def _env_file_entries(svc_def: dict) -> None:
    """Every env_file the services name becomes the bundle's own ``.env``."""
    entries = svc_def.get("env_file")
    if entries is None:
        return
    if isinstance(entries, str):
        entries = [entries]
    rewritten = []
    for entry in entries:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if isinstance(path, str) and os.path.basename(path).startswith(".env"):
            path = ENV_FILE
        if isinstance(entry, dict):
            entry = {**entry, "path": path}
        else:
            entry = path
        if entry not in rewritten:
            rewritten.append(entry)
    svc_def["env_file"] = rewritten


def _drop_env_mounts(svc_def: dict) -> None:
    """Drop the bind mount of the old env file into the web container.

    The container gets its settings from ``env_file``. Mounting the file as
    well needed a path on the host, which a host that only cloned the
    repository does not have in the place the mount expected.
    """
    volumes = svc_def.get("volumes")
    if not isinstance(volumes, list):
        return
    kept = [v for v in volumes if not (isinstance(v, str) and f"/{LEGACY_ENV}:" in v)]
    if kept:
        svc_def["volumes"] = kept
    else:
        del svc_def["volumes"]


def _parametrise_port(svc_def: dict, container_port: str, variable: str) -> None:
    """Let ``variable`` in .env choose the host port a service publishes.

    Templates written before this published a literal port; the value it had
    stays the default.
    """
    ports = svc_def.get("ports")
    if not isinstance(ports, list):
        return
    rewritten = []
    for entry in ports:
        if isinstance(entry, str):
            parts = entry.rsplit(":", 2)
            if len(parts) >= 2 and parts[-1] == container_port and parts[-2].isdigit():
                parts[-2] = "${" + variable + ":-" + parts[-2] + "}"
                entry = ":".join(parts)
        rewritten.append(entry)
    svc_def["ports"] = rewritten


def _loopback_database(svc_def: dict) -> None:
    """Publish a database port on the host's loopback unless told otherwise.

    The web container reaches the database over the project network, so the
    published port only serves tooling on the host itself. Templates written
    before this defaulted the bind host to every interface, which put the
    database of every deployment on the public internet.
    """
    ports = svc_def.get("ports")
    if not isinstance(ports, list):
        return
    loopback = "${SPLENT_DB_BIND_HOST:-127.0.0.1}"
    rewritten = []
    for p in ports:
        if isinstance(p, str):
            p = p.replace("${SPLENT_DB_BIND_HOST:-0.0.0.0}", loopback)
            # "33060:3306" names no interface, which Docker reads as all of them.
            if not p.startswith("${") and p.count(":") == 1:
                p = f"{loopback}:{p}"
        rewritten.append(p)
    svc_def["ports"] = rewritten


def make_self_contained(
    compose_data: dict,
    product: str,
    *,
    image: str,
    build: dict | None,
    required: list[str],
) -> dict:
    """The merged deploy compose, made to run with nothing but Docker.

    ``image`` is what the web service runs unless ``SPLENT_IMAGE`` says
    otherwise, and ``build`` how to build it when no registry publishes it
    (None when one does). ``required`` are the settings ``docker compose up``
    refuses to start without.

    The changes, all of them so a host that cloned the repository needs
    nothing else:

    * the project is named in the file, so it is the same whichever directory
      the operator runs Compose from, and so are its volume names;
    * networks a file declared ``external`` (the development network every
      SPLENT compose file joins) are dropped, and every service meets on the
      project's own network, which Compose creates;
    * every ``env_file`` is the bundle's ``.env``;
    * the database is published on loopback by default.
    """
    data = copy.deepcopy(compose_data)
    services = data.get("services") or {}

    top_networks = data.get("networks") or {}
    external = {
        name
        for name, spec in top_networks.items()
        if isinstance(spec, dict) and spec.get("external")
    }
    for svc_def in services.values():
        if not isinstance(svc_def, dict):
            continue
        _drop_networks(svc_def, external)
        _env_file_entries(svc_def)
        _drop_env_mounts(svc_def)
    for name in external:
        top_networks.pop(name, None)
    if top_networks:
        data["networks"] = top_networks
    else:
        data.pop("networks", None)

    web = services.get(web_service(product))
    if isinstance(web, dict):
        _parametrise_port(web, "5000", "SPLENT_WEB_PORT")
        # Only the product's own image is replaced. One the product chose on
        # purpose in docker-compose.prod.yml stays what it is.
        if str(web.get("image") or "") in _default_images(product):
            web["image"] = "${SPLENT_IMAGE:-" + image + "}"
            if build:
                web["build"] = dict(build)
            else:
                web.pop("build", None)
    db = services.get(f"{product}_db_deploy")
    if isinstance(db, dict):
        _loopback_database(db)
        _parametrise_port(db, "3306", "SPLENT_DB_PORT")

    # The project name first, where a reader looks for it, then what has to
    # be set before anything starts.
    head = {"name": project_name(product)}
    if required:
        head[REQUIRED_SECTION] = {key: required_check(key) for key in required}
    rest = {k: v for k, v in data.items() if k not in ("name", REQUIRED_SECTION)}
    return {**head, **rest}


def _default_images(product: str) -> set:
    """How a product's compose files name the image product:build makes."""
    return {
        "",
        f"{context.docker_name(product)}:latest",
        "${SPLENT_IMAGE:-" + product + ":latest}",
    }


#: What a required setting reads as while only asking Compose about the
#: bundle (config, ps, down), which creates nothing and needs no secret.
INSPECTION_PLACEHOLDER = "unset"


def inspection_env(compose_path: str, base: dict | None = None) -> dict:
    """An environment in which Compose can read the bundle without its secrets.

    ``x-required`` makes every Compose command fail until the required
    settings are set, ``config``, ``ps`` and ``down`` included. Those create
    nothing, so a stand-in value is right for them: without it the port check
    before a first deploy checked nothing, silently, and stopping a deployment
    whose settings were never completed failed.
    """
    import yaml

    env = dict(os.environ if base is None else base)
    try:
        with open(compose_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except (OSError, yaml.YAMLError):
        return env
    for key in data.get(REQUIRED_SECTION) or {}:
        env.setdefault(key, INSPECTION_PLACEHOLDER)
    return env


def build_override(product: str, version: str) -> dict:
    """``docker-compose.build.yml``: build the web image here instead of pulling it.

    The name is only the tag the build gets, so ``pull_policy: build`` keeps
    ``docker compose pull`` from asking a registry for an image of that name.
    """
    return {
        "services": {
            web_service(product): {
                "image": f"{product}:{version}",
                "build": local_build(product),
                "pull_policy": "build",
            }
        }
    }


def local_build(product: str) -> dict:
    """How the bundle builds the web image from the repository it sits in.

    With the forge this workspace uses, so a feature PyPI does not serve is
    installed from its tag on the same forge. None of them is a credential.
    They are written the same wherever the forge is the same, whichever
    variables spell it out (remote.image_build_args), so the bundle a
    workspace writes is the one the product's CI writes.
    """
    from splent_cli.services import remote

    return {
        "context": "..",
        "dockerfile": f"docker/Dockerfile.{context.product_name(product)}.prod",
        "args": remote.image_build_args(),
    }


# ── The operator's file ───────────────────────────────────────────────────────


def is_required_marker(line: str) -> bool:
    stripped = line.strip()
    if not stripped.startswith("#"):
        return False
    return stripped.lstrip("#").strip().lower().startswith(REQUIRED_MARKER)


REQUIRED_COMMENT = (
    f"# {REQUIRED_MARKER}: docker compose up refuses to start until this is set. "
    "A long random string will do: openssl rand -hex 32"
)
REQUIRED_ISSUED_COMMENT = (
    f"# {REQUIRED_MARKER}: docker compose up refuses to start until this is set."
)

#: Endings of a setting that is a secret anybody can choose, so a random
#: string is the right value. Anything else required (an API key, a host) is
#: issued elsewhere, and the comment does not suggest making one up.
_CHOOSABLE_SECRET_ENDINGS = ("_PASSWORD", "_SECRET")


def required_comment(key: str) -> str:
    """The marker comment above a required setting in .env.example."""
    if key == "SECRET_KEY" or key.endswith(_CHOOSABLE_SECRET_ENDINGS):
        return REQUIRED_COMMENT
    return REQUIRED_ISSUED_COMMENT


def readme(product: str, *, image: str, published: bool, required: list[str]) -> str:
    """The bundle's README.md, for whoever runs the product."""
    lines = [
        f"# Running {product}",
        "",
        "Everything a host needs is in this directory. It takes Docker with the",
        "Compose plugin, and nothing else.",
        "",
        "```bash",
        "cp .env.example .env",
        "# fill in the required values in .env",
        "docker compose up -d",
        "```",
        "",
    ]
    if required:
        lines += [
            "`docker compose up` refuses to start until these are set in `.env`,",
            "and names the one that is missing.",
            "",
            *[f"- `{key}`" for key in required],
            "",
            "A long random string is right for any of them that is a secret, for",
            "example the output of `openssl rand -hex 32`. Choose the database",
            "passwords before the first start, because the database keeps the",
            "ones it starts with.",
            "",
        ]
    if published:
        lines += [
            f"The web service runs `{image}`, the image the product's releases",
            "publish. `SPLENT_IMAGE` in `.env` names another one. To build the",
            "image from this repository instead, run",
            "",
            "```bash",
            f"docker compose -f {COMPOSE_FILE} -f {BUILD_OVERRIDE_FILE} up -d --build",
            "```",
            "",
        ]
    else:
        lines += [
            "The web image is built from this repository on the first",
            "`docker compose up`. The framework, the CLI and every feature are",
            "installed from PyPI, at the versions the repository pins.",
            "",
        ]
    upgrade = (
        ["git pull", "docker compose pull", "docker compose up -d"]
        if published
        else ["git pull", "docker compose up -d --build"]
    )
    lines += [
        "Every other setting in `.env` has a working default. The optional ones",
        "at the end are commented out, each with what it does.",
        "",
        "To upgrade, run these from this directory.",
        "",
        "```bash",
        *upgrade,
        "```",
        "",
        "The database and the uploaded files live on named volumes, so they",
        "survive it, and the app applies its migrations when it starts.",
        "",
        "This directory is generated. Change the product instead and build it",
        "again with `splent product:build`.",
        "",
    ]
    return "\n".join(lines)


_PUBLISHED_IMAGE_RE = re.compile(r"\$\{SPLENT_IMAGE:-(?P<name>[^}\s]+?)(?::[^:/}]+)?\}")


def published_image(compose: str) -> str | None:
    """The image a registry serves that the web service of *compose* runs,
    without its tag, or ``None`` when the service builds its own."""
    found = _PUBLISHED_IMAGE_RE.search(compose)
    if not found or "/" not in found["name"]:
        return None
    return found["name"]
