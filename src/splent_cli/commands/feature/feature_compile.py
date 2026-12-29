import dataclasses
import hashlib
import logging
import os
import posixpath
import shlex
import subprocess
from pathlib import Path

import click

from splent_cli.utils.feature_package import installed_namespace, package_dir
from splent_cli.services import compose, context, frontend
from splent_cli.utils.proc import run
from splent_cli.utils.feature_utils import (
    get_features_from_pyproject,
    get_normalize_feature_name_in_splent_format,
    normalize_namespace,
)
from splent_cli.services import web_container

logger = logging.getLogger(__name__)


def _is_product_container() -> bool:
    """Return True when running inside the product's web container (not the CLI).

    SPLENT_CONTAINER is the explicit answer when set (the CLI container says
    "cli", product images say "product"). The /.dockerenv fallback covers
    containers that predate the variable, but BuildKit does not create that
    file inside RUN steps, so image builds must set the variable.
    """
    container = os.getenv("SPLENT_CONTAINER")
    if container:
        return container != "cli"
    return os.path.exists("/.dockerenv")


def _on_host() -> bool:
    """True when this process runs on the host, in no container at all."""
    return not os.getenv("SPLENT_CONTAINER") and not os.path.exists("/.dockerenv")


# Seconds one docker probe may take before the lookup gives up on it.
_PROBE_TIMEOUT = 20
_SERVICE_FORMAT = '{{ index .Config.Labels "com.docker.compose.service" }}'
_MOUNTS_FORMAT = "{{ range .Mounts }}{{ .Source }}\t{{ .Destination }}\n{{ end }}"


def _docker(args: list[str]) -> str | None:
    """stdout of a docker command, or None when it fails or cannot run."""
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=_PROBE_TIMEOUT
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _web_container_by_label(product: str, env: str) -> str | None:
    """The product's web container, found by the labels compose put on it.

    The product's compose file is written for the CLI container. It mounts
    ``${SPLENT_HOST_PROJECT_DIR}``, which the host does not set, and reads env
    files under /workspace, so from the host ``docker compose -f`` cannot
    load it and the compose lookup finds nothing even with the product up.
    The labels need no compose file: the project names the stack and the
    service names the web container, as feature:test finds it by name.
    """
    project = compose.project_name(product, env)
    listed = _docker(
        [
            "docker",
            "ps",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project}",
        ]
    )
    web_services = {web_container.name(product), web_container.name(product, "prod")}
    for cid in (listed or "").split():
        service = _docker(["docker", "inspect", "-f", _SERVICE_FORMAT, cid]) or ""
        if service.strip() in web_services:
            return cid
    return None


# Prefixes a Docker VM puts before the host path it shares. Docker Desktop on
# macOS reports bind sources as /host_mnt/Users/..., and on Windows (WSL 2)
# as /run/desktop/mnt/host/c/... colima and Lima share host paths as they are.
_VM_MOUNT_PREFIXES = ("/host_mnt", "/run/desktop/mnt/host")


def _host_path(source: str) -> str:
    """*source* as the host spells it, without the prefix of a Docker VM.

    The prefix goes only when what remains exists on the host, so a real
    directory that happens to start the same way is left as it is.
    """
    for prefix in _VM_MOUNT_PREFIXES:
        if source.startswith(prefix + "/"):
            rest = source[len(prefix) :]
            if os.path.exists(rest):
                return rest
    return source


def _container_workspace(container_id: str, workspace: str) -> tuple[str | None, str]:
    """Where *container_id* mounts this workspace, and what it mounts at /workspace.

    Returns ``(destination, mounted)``. *destination* is None when the
    container mounts another directory, a workspace of its own such as the
    one a tutorial run starts.
    """
    out = _docker(["docker", "inspect", "-f", _MOUNTS_FORMAT, container_id]) or ""
    here = os.path.realpath(workspace)
    mounted = ""
    for line in out.splitlines():
        source, _, destination = line.partition("\t")
        source, destination = source.strip(), destination.strip()
        if not destination:
            continue
        if destination == "/workspace":
            mounted = source
        if source and os.path.realpath(_host_path(source)) == here:
            return destination, mounted
    return None, mounted


def webpack_container(product: str, env: str, workspace: str) -> tuple[str | None, str]:
    """Where webpack runs for *product*: ``(container id, its workspace path)``.

    The container is None inside the product's web container, where webpack
    is at hand. Elsewhere (the CLI container, the host) it is the product's
    running web container of *env*, and the path is where that container
    sees *workspace*. Raises ClickException when there is none to run in.
    feature:release --dry-run asks it too, to say whether the bundle can be
    built.
    """
    if _is_product_container():
        return None, workspace

    product_path = os.path.join(workspace, product)
    docker_dir = os.path.join(product_path, "docker")
    compose_file = compose.resolve_file(product_path, env)

    if not compose_file:
        raise click.ClickException(
            f"No docker-compose file found for {product} ({env})"
        )

    project_name = compose.project_name(product, env)
    container_id = compose.find_main_container(project_name, compose_file, docker_dir)
    host = _on_host()
    if not container_id and host:
        container_id = _web_container_by_label(product, env)

    if not container_id:
        raise click.ClickException(
            f"No running container found for {product} ({env}). "
            f"Start it with splent product:up --{env}"
        )

    if not host:
        return container_id, workspace

    # webpack runs in the container, so it needs the container's paths, and
    # only a container that mounts this workspace has the sources being
    # compiled.
    container_workspace, mounted = _container_workspace(container_id, workspace)
    if container_workspace is None and mounted:
        raise click.ClickException(
            f"The {product} web container runs the workspace at "
            f"{mounted}, not this one ({workspace}). Start this "
            "workspace's product, or compile from the workspace that "
            "runs it."
        )
    if container_workspace is None:
        raise click.ClickException(
            f"The {product} web container does not mount this "
            f"workspace ({workspace}), so webpack cannot reach the "
            "sources there."
        )
    return container_id, container_workspace


@click.command(
    "feature:compile",
    short_help="Compile frontend assets (webpack) for one or all features.",
)
@click.argument("feature_name", required=False)
@click.option("--watch", is_flag=True, help="Enable watch mode for development.")
@click.option("--dev", "env_dev", is_flag=True, help="Use development environment.")
@click.option("--prod", "env_prod", is_flag=True, help="Use production environment.")
@click.option(
    "--release",
    "release_build",
    is_flag=True,
    help="Build the bundle a release ships: production mode, into an emptied "
    "assets/dist, and fail when the feature has nothing to build. "
    "feature:release runs it.",
)
@click.option(
    "--verify",
    is_flag=True,
    help="Build nothing: check that assets/meta/manifest.json matches the "
    "files of assets/dist and the lock, for each feature with frontend/.",
)
def feature_compile(feature_name, watch, env_dev, env_prod, release_build, verify):
    if release_build and watch:
        raise click.UsageError("--release builds the bundle once; drop --watch.")
    if verify and (watch or release_build):
        raise click.UsageError("--verify builds nothing; drop --watch and --release.")
    production = (
        os.getenv("FLASK_ENV", "develop") == "production" or env_prod or release_build
    )
    workspace = str(context.workspace())

    # A feature with frontend/ of its own builds in the SPLENT toolchain and
    # needs no product at all, so naming one is enough.
    if feature_name and _frontend_root(workspace, _feature_ref(feature_name)):
        features = [_feature_ref(feature_name)]
    else:
        features = (
            [_feature_ref(feature_name)]
            if feature_name
            else get_features_from_pyproject()
        )

    if verify:
        raise SystemExit(_verify_features(features, workspace))

    frontend_features = [f for f in features if _frontend_root(workspace, f)]
    legacy_features = [f for f in features if f not in frontend_features]
    failed = [
        feature
        for feature in frontend_features
        if not _compile_frontend(
            _frontend_root(workspace, feature),
            feature,
            watch=watch,
            production=production,
            release_build=release_build,
        )
    ]

    if legacy_features:
        failed += _compile_legacy(
            legacy_features, watch, production, env_dev, env_prod, release_build
        )
    if failed and not watch:
        click.secho(
            f"Compilation failed for {len(failed)} feature(s): {', '.join(failed)}",
            fg="red",
            err=True,
        )
        raise SystemExit(1)


def _compile_legacy(features, watch, production, env_dev, env_prod, release_build):
    """Compile features without frontend/ (legacy mode): their own
    webpack.config.js, run in the product's web container against the
    product's node_modules. The features that failed."""
    env = context.resolve_env(env_dev, env_prod)
    product = context.require_app()
    workspace = str(context.workspace())

    # If running inside the product's web container, webpack is available locally.
    # Otherwise (CLI container or host), delegate to the product container via docker exec.
    container_id, container_workspace = webpack_container(product, env, workspace)

    # Every feature is attempted, so one run reports every broken bundle, and
    # the exit code then says whether any failed: the production Dockerfile
    # chains `splent feature:compile && ...` and must stop on a failure.
    return [
        feature
        for feature in features
        if not _compile_in_container(
            container_id,
            feature,
            watch,
            production,
            workspace,
            product,
            container_workspace=container_workspace,
            release_build=release_build,
        )
    ]


def _split_ref(feature: str) -> tuple[str, str, str | None]:
    """``(namespace, name, version)`` of a feature ref, splent_io by default."""
    parts = feature.split("/")
    if len(parts) == 2:
        org_raw, name_version = parts
        org_safe = normalize_namespace(org_raw)
    else:
        org_safe, name_version = "splent_io", parts[0]
    base_name, _, version = name_version.partition("@")
    return org_safe, base_name, version or None


def _frontend_root(workspace: str, feature: str) -> str | None:
    """The working copy at the workspace root of an unpinned FEATURE when it
    has frontend/ of its own, else None. A pinned one is never compiled."""
    _, base_name, version = _split_ref(feature)
    if version:
        return None
    root = os.path.join(workspace, base_name)
    return root if frontend.declares(root) else None


def _compile_frontend(root, feature, *, watch, production, release_build) -> bool:
    """Build one feature's frontend/ in the SPLENT toolchain. False only
    when the build failed or could not run.

    Inside the product's web container there is no Docker daemon to run the
    toolchain in. Its startup script compiles every feature with --watch,
    and a feature with frontend/ is left to the CLI there, with a note.
    """
    namespace, base_name, _ = _split_ref(feature)
    if _is_product_container() and not release_build:
        click.secho(
            f"    {feature} builds in the SPLENT toolchain, not in this container: "
            f"run splent feature:compile {base_name} --watch from the CLI.",
            fg="bright_black",
        )
        return True

    mode = "production" if production else "development"
    click.echo(
        click.style(f"🚀 Compiling {feature} in the SPLENT toolchain...", fg="cyan")
    )
    try:
        image = frontend.ensure_toolchain()
        frontend.install(root, image=image, force=release_build)
        result = frontend.build(
            root,
            namespace,
            base_name,
            mode=mode,
            watch=watch and not production,
            image=image,
        )
    except click.ClickException as e:
        click.secho(f"❌ Error compiling {feature}: {e.format_message()}", fg="red")
        return False
    if watch and not production:
        if result.returncode != 0:
            click.secho(
                f"❌ The watch container of {feature} did not start:\n"
                f"{(result.stderr or '').strip()}",
                fg="red",
            )
            return False
        name = frontend.watch_container(base_name)
        click.echo(click.style(f"👀 Watching {feature} in {mode} mode...", fg="blue"))
        click.echo(
            click.style(
                f"    log: docker logs -f {name}    stop: docker stop {name}",
                fg="bright_black",
            )
        )
        return True
    if result.returncode != 0:
        click.secho(f"❌ Error compiling {feature}: the build failed", fg="red")
        return False
    click.echo(
        click.style(f"✅ Successfully compiled {feature} in {mode} mode!", fg="green")
    )
    return True


def _verify_features(features, workspace: str) -> int:
    """feature:compile --verify: 1 when the bundle of any feature with
    frontend/ does not match its manifest, else 0.

    A working copy is checked at the workspace root, a pinned feature in the
    copy the product links, which is what its app serves, and where neither
    is, as in the production image, in the package pip installed. When the
    product has docker/frontend.lock.json (product:build writes it), every
    feature it lists is checked too, and has to carry the manifest the lock
    names, of the version it names: the bundle its release built.
    """
    from splent_cli.utils.frontend_check import read_lock

    product = context.active_app(workspace)
    lock = read_lock(os.path.join(workspace, product)) if product else None
    locked = (lock or {}).get("features") or {}
    refs = list(features)
    named = {_split_ref(feature)[1] for feature in refs}
    for name, entry in sorted(locked.items()):
        if name not in named:
            version = entry.get("version")
            namespace = entry.get("namespace") or "splent_io"
            refs.append(f"{namespace}/{name}" + (f"@v{version}" if version else ""))

    failed = 0
    for feature in refs:
        namespace, base_name, version = _split_ref(feature)
        entry = locked.get(base_name)
        copy = _copy_of(workspace, product, namespace, base_name, version)
        if copy is None and entry is not None:
            failed += 1
            click.secho(
                f"❌ {feature}: docker/frontend.lock.json lists it, and it is "
                "neither here nor installed",
                fg="red",
            )
            continue
        if entry is None and (copy is None or not copy.declares):
            click.echo(
                click.style(
                    f"    {feature} has no frontend/, nothing to verify.",
                    fg="bright_black",
                )
            )
            continue
        problems = frontend.verify_assets(
            copy.assets, lock=copy.lock, production=bool(version) or copy.installed
        )
        if entry is not None:
            problems += _against_lock(copy, entry, base_name)
        if problems:
            failed += 1
            click.secho(
                f"❌ {feature}: the bundle does not match its manifest", fg="red"
            )
            for problem in problems:
                click.secho(f"     {problem}", fg="red")
        else:
            click.secho(f"✅ {feature}: the bundle matches its manifest", fg="green")
    return 1 if failed else 0


@dataclasses.dataclass
class _Copy:
    """The copy of a feature --verify checks: its assets/, its frontend
    lock (a package pip installed has none), whether pip installed it, and
    whether it declares frontend/ (an installed one does when it carries a
    manifest)."""

    assets: Path
    lock: Path | None
    installed: bool
    declares: bool


def _copy_of(workspace, product, namespace, base_name, version) -> _Copy | None:
    """The working copy, the product's link to a pinned release, or else
    the package pip installed. None when there is none."""
    if version:
        root = (
            os.path.join(
                workspace, product, "features", namespace, f"{base_name}@{version}"
            )
            if product
            else None
        )
    else:
        root = os.path.join(workspace, base_name)
    if root and os.path.isdir(root):
        return _Copy(
            frontend.assets_dir(root, namespace, base_name),
            Path(root) / frontend.FRONTEND_DIR / frontend.LOCK,
            False,
            frontend.declares(root),
        )
    import importlib.util

    try:
        package = f"{installed_namespace(base_name, namespace)}.{base_name}"
        spec = importlib.util.find_spec(package)
    except (ImportError, ValueError):
        spec = None
    if spec is None or not spec.submodule_search_locations:
        return None
    assets = Path(list(spec.submodule_search_locations)[0]) / "assets"
    return _Copy(assets, None, True, (assets / "meta" / "manifest.json").is_file())


def _against_lock(copy: _Copy, entry: dict, base_name: str) -> list[str]:
    """What does not match between a feature's bundle and its entry in
    docker/frontend.lock.json."""
    problems = []
    wanted = entry.get("manifest_sha256")
    found = frontend.manifest_sha256(copy.assets)
    if wanted and found and found != wanted:
        problems.append(
            "assets/meta/manifest.json is not the one docker/frontend.lock.json "
            "names: run splent product:build"
        )
    if not copy.installed:
        return problems
    import importlib.metadata

    distribution = entry.get("distribution") or base_name
    try:
        installed = importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        installed = None
    if entry.get("version") and installed != entry["version"]:
        problems.append(
            f"pip installed {installed or 'no version'}, and "
            f"docker/frontend.lock.json names {entry['version']}"
        )
    if found is None:
        problems.append(
            f"it was installed {_channel(distribution)}, without the bundle its "
            "release built: release it again, so its wheel and its tag carry it"
        )
    return problems


def _channel(distribution: str) -> str:
    """How pip installed DISTRIBUTION: from its git tag (git+) or a wheel."""
    import importlib.metadata
    import json

    try:
        direct = importlib.metadata.distribution(distribution).read_text(
            "direct_url.json"
        )
        url = json.loads(direct or "{}")
    except (importlib.metadata.PackageNotFoundError, ValueError):
        url = {}
    if "vcs_info" in url:
        return f"from its git tag (git+{url.get('url', '')})"
    return "from a wheel"


def _feature_ref(name: str) -> str:
    """*name* as typed, with the ``splent_feature_`` prefix on the feature's
    own name: ``auth`` and ``splent_io/auth`` are ``splent_feature_auth``
    and ``splent_io/splent_feature_auth``. feature:release passes the
    namespaced ref, and prefixing the whole of it looked for
    ``splent_feature_splent_io/...`` and found no webpack config."""
    namespace, sep, base = name.rpartition("/")
    return f"{namespace}{sep}{get_normalize_feature_name_in_splent_format(base)}"


def _find_webpack(workspace, product, org_safe, base_name, version):
    """Locate webpack.config.js for an editable feature.

    Only searches workspace root, pinned features are never compiled.
    """
    # Workspace root (editable features live here)
    package = package_dir(os.path.join(workspace, base_name), base_name, org_safe)
    candidate = str(package / "assets" / "js" / "webpack.config.js")
    if os.path.exists(candidate):
        return candidate

    return None


def _one_watcher(webpack_file: str, product_root: str, shell_cmd: str) -> str:
    """The shell line that watches ``webpack_file`` and stops its watcher
    before, where webpack runs.

    Each start of a product in development (product:run --dev) compiles
    with --watch again, and a watcher used to outlive the one that started
    it: eight starts left eight generations of npm, sh and webpack, 2.4 GB
    of a 7.8 GB Docker VM. The watcher now runs in a session of its own
    (setsid), whose id it leaves in a file named after its bundle, and the
    next start ends that whole group first, if it is still a webpack one.
    """
    folder = "/tmp/splent-watch-$(id -u)"
    name = hashlib.sha1(webpack_file.encode()).hexdigest()[:16]
    pidfile = f"{folder}/{name}.pid"
    inner = f'echo $$ > "{pidfile}"; exec {shell_cmd}'
    return (
        f'mkdir -p "{folder}"; '
        f'if [ -f "{pidfile}" ]; then '
        f'old="$(cat "{pidfile}")"; '
        f'if grep -qa webpack "/proc/$old/cmdline" 2>/dev/null; then '
        f'kill -TERM -- "-$old" 2>/dev/null || true; fi; fi; '
        f"cd {shlex.quote(product_root)} && exec setsid bash -c {shlex.quote(inner)}"
    )


def _compile_in_container(
    container_id,
    feature,
    watch,
    production,
    workspace,
    product,
    container_workspace=None,
    release_build=False,
):
    """Compile one feature's assets. False only when webpack itself failed;
    a skipped feature (pinned, or without webpack.config.js) is not a failure.

    *container_workspace* is where the container that runs webpack sees the
    workspace. It differs from *workspace* only when the command runs on the
    host and delegates to the product's container.

    *release_build* is feature:release's build (``--release``): webpack
    empties assets/dist before it writes the bundle, so nothing a former
    build left there ships with it, and a feature that would be skipped is a
    failure, because the release would otherwise go on with whatever bundle
    was there.
    """
    parts = feature.split("/")
    if len(parts) == 2:
        org_raw, name_version = parts
        org_safe = normalize_namespace(org_raw)
    else:
        org_safe, name_version = "splent_io", parts[0]

    base_name, _, version = name_version.partition("@")
    version = version or None

    # Pinned features are immutable — never compile them.
    # Assets must be included at release time via feature:release.
    if version:
        if release_build:
            click.secho(
                f"❌ {feature} is pinned ({version}): a release builds the "
                "bundle of the working copy at the workspace root.",
                fg="red",
            )
            return False
        click.echo(
            click.style(
                f"    {feature} is pinned ({version}), skipping.",
                fg="bright_black",
            )
        )
        return True

    webpack_file = _find_webpack(workspace, product, org_safe, base_name, version)

    if not webpack_file:
        if release_build:
            click.secho(
                f"❌ No webpack.config.js found in {feature} at the workspace "
                "root, so there is no bundle to build.",
                fg="red",
            )
            return False
        click.echo(
            click.style(
                f"⚠ No webpack.config.js found in {feature}, skipping...", fg="yellow"
            )
        )
        return True

    click.echo(click.style(f"🚀 Compiling {feature}...", fg="cyan"))

    mode = "production" if production else "development"
    inside = container_workspace or workspace

    def _there(path: str) -> str:
        if inside == workspace:
            return path
        relative = os.path.relpath(path, workspace).replace(os.sep, "/")
        return posixpath.join(inside, relative)

    product_root = _there(os.path.join(workspace, product))
    webpack_file = _there(webpack_file)

    cmd_parts = ["npx", "webpack", "--config", webpack_file, "--mode", mode, "--color"]
    if watch and not production:
        cmd_parts.append("--watch")
    if not production:
        cmd_parts.extend(["--devtool=source-map", "--no-cache"])
    if release_build:
        cmd_parts.append("--output-clean")

    shell_cmd = " ".join(shlex.quote(p) for p in cmd_parts)
    cd_cmd = f"cd {shlex.quote(product_root)} && {shell_cmd}"
    if watch and not production:
        cd_cmd = _one_watcher(webpack_file, product_root, shell_cmd)

    # Inside a container: run webpack directly.
    # From the host: run via `docker exec` so webpack uses the container's
    # node_modules.
    if container_id:
        # As the workspace's owner, as feature:test runs there: an exec runs
        # as root in a development image, and a file webpack creates in
        # assets/dist (a release's <bundle>.LICENSE.txt) stayed root's.
        from splent_cli.commands.feature.feature_test import workspace_user

        run_cmd = [
            "docker",
            "exec",
            *workspace_user(container_id),
            container_id,
            "bash",
            "-c",
            cd_cmd,
        ]
        tool_hint = (
            "Install Docker Desktop or Docker Engine: "
            "https://docs.docker.com/get-docker/"
        )
    else:
        run_cmd = ["bash", "-c", cd_cmd]
        tool_hint = "Install 'bash' and make sure it is on your PATH."

    if watch:
        try:
            subprocess.Popen(
                run_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except FileNotFoundError:
            raise click.ClickException(
                f"'{run_cmd[0]}' is not installed or not on PATH.\n{tool_hint}"
            )
        click.echo(click.style(f"👀 Watching {feature} in {mode} mode...", fg="blue"))
        return True
    else:
        result = run(run_cmd, check=False, tool_hint=tool_hint)
        if result.returncode != 0:
            click.echo(
                click.style(
                    f"❌ Error compiling {feature}: webpack exited with "
                    f"code {result.returncode}",
                    fg="red",
                )
            )
            return False
        click.echo(
            click.style(
                f"✅ Successfully compiled {feature} in {mode} mode!", fg="green"
            )
        )
        return True
