"""A feature's own frontend (SD-01): frontend/, built in the SPLENT toolchain.

A feature with ``frontend/package.json`` at the root of its repository
declares its JavaScript dependencies there, locks them in
``frontend/package-lock.json`` and installs them into
``frontend/node_modules``, outside the Python package, so no scan of
``src/``, no pybabel and no reloader ever walks them. It never brings
webpack: the toolchain image does (``toolchain/Dockerfile.frontend``, which
ships in the CLI's package), with the SPLENT preset, and resolves nothing
outside the feature's own node_modules. A feature without the file is
legacy: its ``assets/js/webpack.config.js`` builds against the product's
node_modules in the product's web container, exactly as before, until CLI
2.0.

A build lints the feature's own code first, with eslint's ``no-undef``
against the globals of the page it declares (toolchain/frontend/splent/
lint.js), and fails on a name it never declared. It writes ``assets/dist``
and ``assets/meta/manifest.json``, the files it wrote, the packages it put
in them and the page globals its code reads. A production build adds
``assets/meta/third_party.json``, their licence texts, and a release
(:func:`release_build`) adds ``assets/meta/sbom.cdx.json`` and gates on
the licences (utils/frontend_licenses.py) and on ``npm audit``.

Every step runs in a throwaway container of the toolchain image. Only
installing (``npm ci``, ``feature:npm``) and auditing have the network; the
build runs with ``--network none``, with the sources read-only and only
assets/dist and assets/meta writable.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import click

from splent_cli.services import context
from splent_cli.utils.feature_utils import normalize_namespace
from splent_cli.utils.cache_utils import cache_dir
from splent_cli.utils.refs import short_name

FRONTEND_DIR = "frontend"
PACKAGE_JSON = "package.json"
LOCK = "package-lock.json"
# What frontend/node_modules was installed from: the sha256 of the lock.
SEAL = ".splent-lock-sha256"

TOOLCHAIN_REPOSITORY = "splent-frontend"
TOOLCHAIN_LABEL = "io.splent.toolchain"
# The Node and npm of the toolchain image (toolchain/Dockerfile.frontend).
# A feature's package.json requires their lines in "engines", which
# engine-strict enforces, so an npm of another major on the host refuses to
# rewrite the lock instead of rewriting it its own way.
TOOLCHAIN_NODE = "24.22.1"
TOOLCHAIN_NPM = "11.19.1"
_DOCKERFILE = "Dockerfile.frontend"
_CONTEXT = "frontend"

# Where the toolchain container sees the feature.
_ROOT = "/w"
_CACHE = "/cache"

# How long a step in the toolchain may take before it counts as failed.
INSTALL_TIMEOUT = 900
BUILD_TIMEOUT = 600

# npm audit: at or above BLOCKING a release stops, at WARNING it says so.
AUDIT_BLOCKING = ("critical",)
AUDIT_WARNING = ("high",)


class FrontendError(click.ClickException):
    """A step of the frontend build that could not run or failed."""


# ── What a feature declares ───────────────────────────────────────────


def declares(feature_root) -> bool:
    """Whether the feature at FEATURE_ROOT has a frontend/ of its own."""
    return (Path(feature_root) / FRONTEND_DIR / PACKAGE_JSON).is_file()


def package(feature_root) -> dict:
    """frontend/package.json of the feature at FEATURE_ROOT."""
    path = Path(feature_root) / FRONTEND_DIR / PACKAGE_JSON
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise FrontendError(f"{path} cannot be read: {e}")


def namespace_of(feature_root, feature_name: str) -> str | None:
    """The org folder under src/ that holds the package FEATURE_NAME."""
    found = sorted(
        path.parent.name
        for path in (Path(feature_root) / "src").glob(f"*/{feature_name}")
        if path.is_dir()
    )
    return found[0] if found else None


def assets_dir(feature_root, namespace: str, feature_name: str) -> Path:
    """``src/<org>/<feature>/assets`` of the feature at FEATURE_ROOT."""
    return (
        Path(feature_root)
        / "src"
        / normalize_namespace(namespace)
        / feature_name
        / "assets"
    )


def new_package(
    namespace: str,
    feature_name: str,
    *,
    license_: str | None,
    entries: dict | None = None,
    dependencies: dict | None = None,
) -> dict:
    """frontend/package.json for a feature: private, with the toolchain's
    engines and the ``splent`` block. ENTRIES defaults to the feature's
    assets/js/scripts.js, named after the feature."""
    short = short_name(feature_name)
    return {
        "name": f"@{namespace.replace('_', '-')}/{feature_name}",
        "private": True,
        "license": license_ or "LGPL-3.0-or-later",
        "engines": {"node": f"^{TOOLCHAIN_NODE}", "npm": f"^{TOOLCHAIN_NPM}"},
        "dependencies": dict(sorted((dependencies or {}).items())),
        "splent": {
            "schema": 1,
            "entries": {short: "./js/scripts.js"} if entries is None else entries,
        },
    }


def write_package(feature_root, pkg: dict) -> Path:
    """Write PKG as frontend/package.json of the feature at FEATURE_ROOT."""
    path = Path(feature_root) / FRONTEND_DIR / PACKAGE_JSON
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(pkg, indent=2, ensure_ascii=False) + "\n")
    return path


def _has_dependencies(pkg: dict) -> bool:
    return bool(pkg.get("dependencies") or pkg.get("devDependencies"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ── The toolchain image ───────────────────────────────────────────────


def toolchain_context() -> Path:
    """splent_cli/toolchain, which holds the toolchain's Dockerfile and its
    build context. It is package data, so a CLI installed from PyPI builds
    the same image a checkout does."""
    return Path(__file__).resolve().parents[1] / "toolchain"


def _toolchain_inputs() -> list[Path]:
    images = toolchain_context()
    dockerfile = images / _DOCKERFILE
    context_dir = images / _CONTEXT
    if not dockerfile.is_file() or not context_dir.is_dir():
        raise FrontendError(
            f"The frontend toolchain is not in this CLI ({images}): it ships in "
            "the package, as splent_cli/toolchain/Dockerfile.frontend and "
            "splent_cli/toolchain/frontend/. Reinstall the CLI."
        )
    files = [
        path
        for path in sorted(context_dir.rglob("*"))
        if path.is_file()
        and "node_modules" not in path.parts
        and "__pycache__" not in path.parts
    ]
    return [dockerfile, *files]


def toolchain_digest() -> str:
    """The sha256 of everything the toolchain image is built from."""
    images = toolchain_context()
    digest = hashlib.sha256()
    for path in _toolchain_inputs():
        digest.update(path.relative_to(images).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def toolchain_image() -> str:
    """The tag of the toolchain image, named after its inputs."""
    return f"{TOOLCHAIN_REPOSITORY}:{toolchain_digest()[:16]}"


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def require_docker() -> None:
    """Stop when there is no Docker daemon to run the toolchain in."""
    if not _docker_available():
        raise FrontendError(
            "A feature with frontend/ builds in the SPLENT toolchain image, and "
            "no Docker daemon answers here. Run the command from the CLI's "
            "container or from the host."
        )


def ensure_toolchain(echo=click.echo) -> str:
    """The toolchain image, built here first when this machine has not got it.

    It is pinned by content: the tag is the start of the sha256 of its
    inputs, and the image carries the whole digest as a label, which has
    to match. Building it needs the network once, for the base image and
    the toolchain's own npm packages.
    """
    require_docker()
    digest = toolchain_digest()
    image = f"{TOOLCHAIN_REPOSITORY}:{digest[:16]}"
    found = subprocess.run(
        [
            "docker",
            "image",
            "inspect",
            "--format",
            '{{ index .Config.Labels "' + TOOLCHAIN_LABEL + '" }}',
            image,
        ],
        capture_output=True,
        text=True,
    )
    if found.returncode == 0 and found.stdout.strip() == digest:
        return image
    images = toolchain_context()
    echo(f"  toolchain building {image} (once per toolchain version)...")
    built = subprocess.run(
        [
            "docker",
            "build",
            "--quiet",
            "-f",
            str(images / _DOCKERFILE),
            "--build-arg",
            f"SPLENT_TOOLCHAIN={digest}",
            "-t",
            image,
            str(images / _CONTEXT),
        ],
        capture_output=True,
        text=True,
    )
    if built.returncode != 0:
        tail = "\n".join((built.stderr or built.stdout).strip().splitlines()[-12:])
        raise FrontendError(f"The toolchain image {image} did not build:\n{tail}")
    return image


# ── Paths the docker daemon can mount ─────────────────────────────────


def _on_host() -> bool:
    return not os.getenv("SPLENT_CONTAINER") and not os.path.exists("/.dockerenv")


def host_path(path) -> str:
    """Where the docker daemon finds PATH, which this process names.

    The same path on the host. In the CLI's container the workspace is
    SPLENT_HOST_PROJECT_DIR on the host, or else whatever this container
    mounts it from, which ``docker inspect`` tells.
    """
    path = os.path.realpath(str(path))
    if _on_host():
        return path
    workspace = os.path.realpath(str(context.workspace()))
    relative = os.path.relpath(path, workspace)
    inside = relative != ".." and not relative.startswith(".." + os.sep)
    host_dir = os.getenv("SPLENT_HOST_PROJECT_DIR")
    if host_dir and inside:
        return os.path.normpath(os.path.join(host_dir, relative))
    from splent_cli.commands.feature.feature_compile import _MOUNTS_FORMAT, _host_path

    mounts = subprocess.run(
        ["docker", "inspect", "-f", _MOUNTS_FORMAT, socket.gethostname()],
        capture_output=True,
        text=True,
    )
    best = None
    for line in (mounts.stdout or "").splitlines():
        source, _, destination = line.partition("\t")
        source, destination = source.strip(), destination.strip()
        if not destination or not (
            path == destination or path.startswith(destination.rstrip("/") + "/")
        ):
            continue
        if best is None or len(destination) > len(best[1]):
            best = (source, destination)
    if best is None:
        raise FrontendError(
            f"{path} is not in a directory this container mounts from the host, "
            "so the toolchain container cannot see it. Set SPLENT_HOST_PROJECT_DIR "
            "to the workspace's path on the host."
        )
    source, destination = best
    return _host_path(source) + path[len(destination.rstrip("/")) :]


def _owner() -> tuple[int, int]:
    """The uid and gid the toolchain runs as: the workspace's owner, so the
    files it writes are theirs, whoever runs the CLI."""
    from splent_cli.services.web_container import _workspace_owner

    owner = _workspace_owner()
    return owner if owner else (os.getuid(), os.getgid())


def _npm_cache() -> Path:
    """npm's cache, a directory of the workspace the containers share."""
    cache = cache_dir(context.workspace(), "npm")
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def _docker_run(
    image: str,
    *,
    mounts,
    workdir: str,
    command,
    network: bool,
    env=None,
    name: str | None = None,
    capture: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    """Run COMMAND in a throwaway container of IMAGE, as the workspace's
    owner, with MOUNTS (``(path, target, read_only)``). NAME runs it
    detached under that name instead."""
    uid, gid = _owner()
    args = ["docker", "run", "--rm"]
    if name:
        args += ["-d", "--name", name]
    if not network:
        args += ["--network", "none"]
    args += ["--user", f"{uid}:{gid}", "-e", "HOME=/tmp"]
    for key, value in (env or {}).items():
        args += ["-e", f"{key}={value}"]
    for source, target, read_only in mounts:
        args += ["-v", f"{host_path(source)}:{target}" + (":ro" if read_only else "")]
    args += ["-w", workdir, image, *command]
    try:
        return subprocess.run(
            args, capture_output=capture, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        raise FrontendError(f"{command[0]} did not finish within {timeout} seconds.")
    except FileNotFoundError:
        raise FrontendError("docker is not installed or not on PATH.")


# ── npm ───────────────────────────────────────────────────────────────


def npm(
    feature_root,
    args,
    *,
    image: str | None = None,
    capture: bool = False,
    timeout: float | None = INSTALL_TIMEOUT,
) -> subprocess.CompletedProcess:
    """``npm ARGS`` in the feature's frontend/, in the toolchain, with the
    network and npm's cache. Only frontend/ is mounted, read-write."""
    image = image or ensure_toolchain()
    frontend = Path(feature_root) / FRONTEND_DIR
    return _docker_run(
        image,
        mounts=[
            (frontend, f"{_ROOT}/{FRONTEND_DIR}", False),
            (_npm_cache(), _CACHE, False),
        ],
        workdir=f"{_ROOT}/{FRONTEND_DIR}",
        command=["npm", *args],
        network=True,
        env={"npm_config_cache": _CACHE},
        capture=capture,
        timeout=timeout,
    )


def install(feature_root, *, image=None, force=False, echo=click.echo) -> None:
    """Install what the build takes from the network: frontend/node_modules
    from the lock, and the files splent.vendored fetches
    (:func:`fetch_vendored`), each unless it already is. FORCE installs
    anyway, as a release does."""
    _install_node_modules(feature_root, image=image, force=force, echo=echo)
    fetch_vendored(feature_root, force=force, echo=echo)


def _install_node_modules(feature_root, *, image, force, echo) -> None:
    """``npm ci --omit=peer --ignore-scripts``: exactly the lock, no peer (the
    shell provides those, so a peer the bundle forgot to declare fails as
    "Module not found" instead of shipping a second copy) and no install
    script. The sha256 of the lock it installed is sealed into node_modules,
    so the next build installs only when the lock changed.
    """
    frontend = Path(feature_root) / FRONTEND_DIR
    lock = frontend / LOCK
    if not lock.is_file():
        if _has_dependencies(package(feature_root)):
            raise FrontendError(
                "frontend/package-lock.json is missing. Install the dependencies "
                "with splent feature:npm <feature> install, which writes it."
            )
        return
    seal = frontend / "node_modules" / SEAL
    digest = _sha256(lock)
    if not force and seal.is_file() and seal.read_text().strip() == digest:
        return
    echo("  npm      installing frontend/node_modules from the lock (npm ci)...")
    result = npm(
        feature_root,
        ["ci", "--omit=peer", "--ignore-scripts", "--no-audit", "--no-fund"],
        image=image,
        capture=True,
    )
    if result.returncode != 0:
        output = result.stderr or result.stdout
        hint = ""
        if "in sync" in (output or ""):
            short = short_name(Path(feature_root).name)
            hint = (
                "\n     frontend/package.json changed after the lock was written: "
                f"splent feature:npm {short} install writes it again."
            )
        raise FrontendError("npm ci failed:\n" + _head(output, 8) + hint)
    seal.parent.mkdir(parents=True, exist_ok=True)
    seal.write_text(digest + "\n")
    _give_back(seal)


# ── Vendored files ────────────────────────────────────────────────────

# What a feature serves that is not npm's (the Python wheels an in-browser
# runtime installs), as splent.vendored declares it: {name, version,
# license, source, path, sha256}, ``path`` being where it is served, below
# assets/. One served from assets/dist is copied there by the build, from
# the feature's repository when it names ``from`` (a file of frontend/,
# such as a wheel the feature builds itself), or else from what this step
# fetched into frontend/vendored/, which no repository keeps.
VENDORED_DIR = "vendored"

# name-version(-build)?-python-abi-platform.whl
_WHEEL = re.compile(
    r"^(?P<name>[^-]+)-(?P<version>[^-]+)(?:-\d[^-]*)?"
    r"-(?P<python>[^-]+)-(?P<abi>[^-]+)-(?P<platform>[^-]+)\.whl$"
)


def vendored(pkg: dict) -> list[dict]:
    """splent.vendored of PKG, the entries it declares as dicts."""
    entries = (pkg.get("splent") or {}).get("vendored") or []
    return [entry for entry in entries if isinstance(entry, dict)]


def _pip_download_args(entry: dict, filename: str, dest: Path) -> list[str]:
    """``pip download`` of exactly FILENAME: a wheel, from PyPI when the
    entry's source is ``pypi``, or from its https URL, for the platform its
    tags name (``any`` for a pure one, ``pyodide_2024_0_wasm32`` for one
    built for Pyodide)."""
    name = entry.get("name") or "?"
    tags = _WHEEL.match(filename)
    if tags is None:
        raise FrontendError(
            f"splent.vendored {name}: {filename} is no wheel, and only wheels are "
            "fetched. Keep the file in frontend/ and name it in from."
        )
    source = str(entry.get("source") or "pypi")
    if source == "pypi":
        requirement = f"{entry.get('name')}=={entry.get('version')}"
    elif source.startswith("https://"):
        requirement = source
    else:
        raise FrontendError(
            f"splent.vendored {name}: source is pypi or the https URL of the "
            f"wheel, not {source!r}; a file the feature keeps names it in from."
        )
    args = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--no-deps",
        "--quiet",
        "--disable-pip-version-check",
        "--only-binary",
        ":all:",
        "--dest",
        str(dest),
        "--platform",
        tags["platform"],
    ]
    python = tags["python"].split(".")[0]
    if python.startswith("cp") and python[2:].isdigit():
        version = f"{python[2]}.{python[3:]}"
        args += ["--implementation", "cp", "--python-version", version]
        args += ["--abi", tags["abi"].split(".")[0]]
    return [*args, requirement]


def fetch_vendored(feature_root, *, force=False, echo=click.echo) -> None:
    """Fetch the wheels splent.vendored serves from assets/dist into
    frontend/vendored/, with ``pip download``, and check each against the
    sha256 the entry declares; and check the files the feature keeps for
    it (``from``). A file already there with its sha256 is not fetched
    again, unless FORCE, as a release does."""
    if not declares(feature_root):
        return
    entries = vendored(package(feature_root))
    frontend = Path(feature_root) / FRONTEND_DIR
    target = frontend / VENDORED_DIR
    for entry in entries:
        name = entry.get("name") or "?"
        expected = entry.get("sha256")
        if not str(entry.get("path") or "").startswith("dist/"):
            continue
        if not expected:
            raise FrontendError(f"splent.vendored {name} needs a sha256")
        if entry.get("from"):
            kept = (frontend / str(entry["from"])).resolve()
            if not kept.is_relative_to(frontend.resolve()) or not kept.is_file():
                raise FrontendError(
                    f"splent.vendored {name}: from names {entry['from']}, which is "
                    "not a file in frontend/"
                )
            if _sha256(kept) != expected:
                raise FrontendError(
                    f"splent.vendored {name}: frontend/{entry['from']} is not the "
                    "file its sha256 names"
                )
            continue
        filename = Path(str(entry["path"])).name
        path = target / filename
        if not force and path.is_file() and _sha256(path) == expected:
            continue
        echo(f"  pip      fetching {filename} (splent.vendored)...")
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target) as scratch:
            args = _pip_download_args(entry, filename, Path(scratch))
            result = subprocess.run(
                args, capture_output=True, text=True, timeout=INSTALL_TIMEOUT
            )
            got = Path(scratch) / filename
            if result.returncode != 0 or not got.is_file():
                said = _head(result.stderr or result.stdout, 4) or "     (no output)"
                found = ", ".join(sorted(p.name for p in Path(scratch).iterdir()))
                raise FrontendError(
                    f"pip download did not fetch {filename}"
                    + (f" (it fetched {found})" if found else "")
                    + f":\n{said}"
                )
            if _sha256(got) != expected:
                raise FrontendError(
                    f"splent.vendored {name}: the {filename} pip fetched has another "
                    "sha256 than the one the entry declares"
                )
            got.replace(path)
        _give_back(target)
        _give_back(path)


def _give_back(path: Path) -> None:
    """A file this process wrote as root goes to the workspace's owner."""
    if os.geteuid() != 0:
        return
    uid, gid = _owner()
    try:
        os.chown(path, uid, gid)
    except OSError:
        pass


def _head(text: str | None, lines: int) -> str:
    """The first LINES of what npm said: it names the cause first, and its
    usage of the command after."""
    kept = [
        line
        for line in (text or "").splitlines()
        if line.strip() and line.strip() not in ("npm error", "npm ERR!")
    ][:lines]
    return "\n".join(f"     {line}" for line in kept)


def _tail(text: str | None, lines: int) -> str:
    kept = [line for line in (text or "").splitlines() if line.strip()][-lines:]
    return "\n".join(f"     {line}" for line in kept)


# ── Build ─────────────────────────────────────────────────────────────


def watch_container(feature_name: str) -> str:
    """The name of the container that rebuilds FEATURE_NAME on every change."""
    return f"splent_frontend_{feature_name}"


def build(
    feature_root,
    namespace: str,
    feature_name: str,
    *,
    mode: str = "development",
    watch: bool = False,
    image: str | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess:
    """Build the feature with the preset, with the network off.

    frontend/ and src/ are read-only; assets/dist and assets/meta, which the
    build empties and rewrites, are the only writable mounts. WATCH starts
    a detached container (:func:`watch_container`) that rebuilds on every
    change and keeps its log (``docker logs -f <name>``).
    """
    image = image or ensure_toolchain()
    root = Path(feature_root)
    assets = assets_dir(root, namespace, feature_name)
    inside = f"{_ROOT}/" + assets.relative_to(root).as_posix()
    for output in ("dist", "meta"):
        (assets / output).mkdir(parents=True, exist_ok=True)
    mounts = [
        (root / FRONTEND_DIR, f"{_ROOT}/{FRONTEND_DIR}", True),
        (root / "src", f"{_ROOT}/src", True),
        (assets / "dist", f"{inside}/dist", False),
        (assets / "meta", f"{inside}/meta", False),
    ]
    command = [
        "splent-build",
        "--feature",
        feature_name,
        "--assets",
        inside,
        "--mode",
        mode,
    ]
    name = None
    if watch:
        name = watch_container(feature_name)
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True)
        command.append("--watch")
    return _docker_run(
        image,
        mounts=mounts,
        workdir=f"{_ROOT}/{FRONTEND_DIR}",
        command=command,
        network=False,
        env={"SPLENT_TOOLCHAIN_IMAGE": image},
        name=name,
        capture=capture or watch,
        timeout=None if watch else BUILD_TIMEOUT,
    )


def read_meta(
    feature_root, namespace: str, feature_name: str, name: str
) -> dict | None:
    """``assets/meta/<name>`` as JSON, or None when it is not there."""
    path = assets_dir(feature_root, namespace, feature_name) / "meta" / name
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def verify(
    feature_root, namespace: str, feature_name: str, *, production: bool = False
) -> list[str]:
    """What does not match between assets/meta/manifest.json and the files.

    Every file the manifest lists is in assets/dist with its sha256, and
    nothing else is; the lock, when the copy has one, is the one the build
    installed. PRODUCTION also needs a production build. Empty when all of
    it holds.
    """
    root = Path(feature_root)
    return verify_assets(
        assets_dir(root, namespace, feature_name),
        lock=root / FRONTEND_DIR / LOCK,
        production=production,
    )


def verify_assets(assets, *, lock=None, production: bool = False) -> list[str]:
    """:func:`verify` for the assets/ of a feature wherever it is: a working
    copy, a snapshot, or a package pip installed, which has no frontend/ and
    so no LOCK to compare."""
    assets = Path(assets)
    try:
        manifest = json.loads((assets / "meta" / "manifest.json").read_text())
    except (OSError, ValueError):
        return ["assets/meta/manifest.json is missing: the toolchain never built it"]
    problems = []
    if production and manifest.get("mode") != "production":
        problems.append(
            f"the bundle is a {manifest.get('mode') or 'unknown'} build, not a "
            "production one"
        )
    dist = assets / "dist"
    listed = manifest.get("files") or {}
    for name, entry in sorted(listed.items()):
        path = dist / name
        if not path.is_file():
            problems.append(f"assets/dist/{name} is in the manifest and not on disk")
        elif _sha256(path) != entry.get("sha256"):
            problems.append(f"assets/dist/{name} changed after the build")
    if dist.is_dir():
        for path in sorted(dist.rglob("*")):
            name = path.relative_to(dist).as_posix()
            # pip compiles the .py a bundle ships to the browser (a pyodide
            # wrapper) where it installs it: that bytecode is no file of it.
            if "__pycache__" in path.parts:
                continue
            if path.is_file() and name not in listed:
                problems.append(f"assets/dist/{name} is not in the manifest")
    if lock is not None and Path(lock).is_file():
        if _sha256(Path(lock)) != manifest.get("lock_sha256"):
            problems.append("frontend/package-lock.json changed after the build")
    return problems


def manifest_sha256(assets) -> str | None:
    """The sha256 of assets/meta/manifest.json, which the contract's
    projection and docker/frontend.lock.json record. None without one."""
    path = Path(assets) / "meta" / "manifest.json"
    return _sha256(path) if path.is_file() else None


def singletons() -> dict:
    """The registry of singletons the toolchain builds with, as
    ``{package: {provider, global, capability, reason}}``.

    The shell provides the ones whose provider is ``"shell"``, each as the
    global it names, and a feature takes them as peers. One feature at most
    bundles each of the others, since a page holds one of it.
    """
    path = toolchain_context() / _CONTEXT / "splent" / "singletons.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise FrontendError(f"{path} cannot be read: {e}")


# ── Audit, licences, SBOM ─────────────────────────────────────────────


@dataclasses.dataclass
class Audit:
    """What ``npm audit`` found. ``error`` when it could not run."""

    ran: bool = False
    counts: dict = dataclasses.field(default_factory=dict)
    findings: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    error: str | None = None

    def at(self, levels) -> list[str]:
        return [name for name, severity in self.findings if severity in levels]


def audit(feature_root, *, image=None) -> Audit:
    """``npm audit --omit=dev --omit=peer`` over the lock, with the network.

    Nothing to audit when the feature has no lock (no dependency).
    """
    if not (Path(feature_root) / FRONTEND_DIR / LOCK).is_file():
        return Audit()
    result = npm(
        feature_root,
        ["audit", "--omit=dev", "--omit=peer", "--json"],
        image=image,
        capture=True,
    )
    try:
        report = json.loads(result.stdout or "{}")
    except ValueError:
        report = {}
    if "error" in report or "metadata" not in report:
        error = report.get("error", {})
        summary = error.get("summary") if isinstance(error, dict) else None
        return Audit(
            error=summary
            or _tail(result.stderr or result.stdout, 3).strip()
            or "no report"
        )
    vulnerabilities = report.get("vulnerabilities") or {}
    return Audit(
        ran=True,
        counts=report["metadata"].get("vulnerabilities", {}),
        findings=sorted(
            (name, entry.get("severity", "unknown"))
            for name, entry in vulnerabilities.items()
        ),
    )


def _purl(name: str, version: str) -> str:
    return f"pkg:npm/{name.replace('@', '%40', 1)}@{version}"


def _cyclonedx_licenses(expression: str | None) -> list[dict]:
    if not expression:
        return []
    from splent_cli.utils.frontend_licenses import canonical

    if canonical(expression) == expression:
        return [{"license": {"id": expression}}]
    return [{"expression": expression}]


def sbom(
    third_party: dict, *, package_name: str, version: str, license_: str | None
) -> dict:
    """A CycloneDX 1.5 SBOM of what the release ships in its bundle."""
    from splent_cli.utils.running_version import cli_version

    components = []
    for entry in third_party.get("packages", []):
        components.append(
            {
                "type": "library",
                "bom-ref": _purl(entry["name"], entry["version"]),
                "name": entry["name"],
                "version": entry["version"],
                "purl": _purl(entry["name"], entry["version"]),
                "licenses": _cyclonedx_licenses(entry.get("license")),
                "properties": [{"name": "splent:origin", "value": entry.get("origin")}],
            }
        )
    for entry in third_party.get("vendored", []):
        component = {
            "type": "library",
            "bom-ref": f"vendored:{entry.get('name')}@{entry.get('version')}",
            "name": entry.get("name"),
            "version": entry.get("version"),
            "licenses": _cyclonedx_licenses(entry.get("license")),
            "properties": [{"name": "splent:origin", "value": "vendored"}],
        }
        if entry.get("sha256"):
            component["hashes"] = [{"alg": "SHA-256", "content": entry["sha256"]}]
        components.append(component)
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": datetime.datetime.now(datetime.timezone.utc)
            .replace(microsecond=0)
            .isoformat(),
            "tools": {
                "components": [
                    {
                        "type": "application",
                        "name": "splent_cli",
                        "version": cli_version(),
                    }
                ]
            },
            "component": {
                "type": "library",
                "bom-ref": f"pkg:pypi/{package_name}@{version}",
                "name": package_name,
                "version": version,
                "purl": f"pkg:pypi/{package_name}@{version}",
                "licenses": _cyclonedx_licenses(license_),
            },
        },
        "components": components,
    }


def _check_vendored(assets: Path, third_party: dict) -> list[str]:
    """Each file splent.vendored declares is there, with its sha256."""
    problems = []
    for entry in third_party.get("vendored", []):
        name = entry.get("name") or "?"
        relative, expected = entry.get("path"), entry.get("sha256")
        if not relative or not expected:
            problems.append(f"splent.vendored {name} needs a path and a sha256")
            continue
        path = assets / relative
        if not path.is_file():
            problems.append(f"splent.vendored {name}: assets/{relative} is missing")
        elif _sha256(path) != expected:
            problems.append(
                f"splent.vendored {name}: assets/{relative} has another sha256"
            )
    return problems


# ── The release's build ───────────────────────────────────────────────


@dataclasses.dataclass
class ReleaseBuild:
    """What :func:`release_build` built and found. ``problems`` stop the
    release; ``files`` is the sha256 of each file of assets/dist and
    assets/meta, by path relative to the feature."""

    files: dict = dataclasses.field(default_factory=dict)
    problems: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)
    output: str = ""
    licenses: dict = dataclasses.field(default_factory=dict)
    bundled: list = dataclasses.field(default_factory=list)
    audit: Audit | None = None


def built_files(feature_root, namespace: str, feature_name: str) -> dict[str, str]:
    """The sha256 of every file of assets/dist and assets/meta."""
    root = Path(feature_root)
    assets = assets_dir(root, namespace, feature_name)
    found = {}
    for output in ("dist", "meta"):
        directory = assets / output
        if directory.is_dir():
            for path in sorted(directory.rglob("*")):
                if path.is_file():
                    found[path.relative_to(root).as_posix()] = _sha256(path)
    return found


def _project(feature_root) -> dict:
    import tomllib

    try:
        data = tomllib.loads((Path(feature_root) / "pyproject.toml").read_text())
    except (OSError, ValueError):
        return {}
    return data.get("project", {})


def release_build(
    feature_root, namespace: str, feature_name: str, version: str, *, echo=click.echo
) -> ReleaseBuild:
    """The bundle a release ships, and its gates.

    1. ``npm ci`` from the lock and ``npm audit``, with the network.
    2. The production build, into an emptied assets/dist and assets/meta,
       offline. A failed build is a problem.
    3. The manifest against the files (:func:`verify`), the licence gate
       over what the bundle ships, the audit gate (critical stops, high
       warns), and ``assets/meta/sbom.cdx.json`` for VERSION.
    """
    root = Path(feature_root)
    assets = assets_dir(root, namespace, feature_name)
    found = ReleaseBuild()
    image = ensure_toolchain(echo)
    for output in ("dist", "meta"):
        shutil.rmtree(assets / output, ignore_errors=True)

    install(root, image=image, force=True, echo=echo)
    found.audit = audit(root, image=image)

    built = build(
        root, namespace, feature_name, mode="production", image=image, capture=True
    )
    found.output = "\n".join(part for part in (built.stdout, built.stderr) if part)
    if built.returncode != 0:
        found.problems.append("the production build failed")
        return found

    found.problems += verify(root, namespace, feature_name, production=True)
    third_party = read_meta(root, namespace, feature_name, "third_party.json")
    if third_party is None:
        found.problems.append("the build wrote no assets/meta/third_party.json")
        return found
    found.bundled = third_party.get("packages", [])

    from splent_cli.utils.frontend_licenses import check

    project = _project(root)
    pkg = package(root)
    licenses = check(
        third_party,
        project.get("license"),
        (pkg.get("splent") or {}).get("licenseExceptions", []),
    )
    found.licenses = licenses.licenses
    found.problems += [f"licence: {problem}" for problem in licenses.problems]
    found.warnings += [f"licence: {warning}" for warning in licenses.warnings]
    found.problems += _check_vendored(assets, third_party)

    if found.audit.error:
        found.problems.append(f"npm audit could not run: {found.audit.error}")
    for name in found.audit.at(AUDIT_BLOCKING):
        found.problems.append(f"npm audit: {name} has a critical vulnerability")
    for name in found.audit.at(AUDIT_WARNING):
        found.warnings.append(f"npm audit: {name} has a high vulnerability")

    document = sbom(
        third_party,
        package_name=project.get("name") or feature_name,
        version=version,
        license_=project.get("license"),
    )
    (assets / "meta" / "sbom.cdx.json").write_text(
        json.dumps(document, indent=2) + "\n"
    )
    found.files = built_files(root, namespace, feature_name)
    return found


# ── The contract ──────────────────────────────────────────────────────


def contract_projection(feature_root, src_dir) -> dict:
    """``[tool.splent.contract.frontend]``: a compact projection of
    assets/meta/manifest.json, which product:validate reads from a tag
    without Node, network or wheel. Empty for a legacy feature, and for one
    no build has written a manifest for yet."""
    if not declares(feature_root):
        return {}
    path = Path(src_dir) / "assets" / "meta" / "manifest.json"
    try:
        raw = path.read_bytes()
        manifest = json.loads(raw)
    except (OSError, ValueError):
        return {}
    bundled: dict[str, str] = {}
    for entry in manifest.get("bundled", []):
        name, version = entry.get("name"), entry.get("version")
        if not name:
            continue
        described = f"{version} {entry.get('license') or 'UNKNOWN'}"
        bundled[name] = (
            f"{bundled[name]}, {described}" if name in bundled else described
        )
    return {
        "entries": sorted(manifest.get("entries") or {}),
        "peers": manifest.get("peers") or {},
        "shell": manifest.get("shell") or {},
        "provides": manifest.get("provides") or {},
        "consumes": manifest.get("consumes") or {},
        "csp": manifest.get("csp") or {},
        "bundled": bundled,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
    }
