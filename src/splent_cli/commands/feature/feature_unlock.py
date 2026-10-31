import os
import subprocess
import tomllib
from urllib.parse import urlsplit, urlunsplit

import click
import requests
from splent_cli.services import context, compose
from splent_cli.utils import forge
from splent_cli.utils.cache_utils import make_feature_writable
from splent_cli.utils.proc import run
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.toml_edit import write_toml
from splent_cli.utils.manifest import feature_key, remove_feature, set_feature_state
from splent_cli.utils.ci_workflow import keeps_ci_workflows


# =====================================================================
# CACHE PATH RESOLVER
# =====================================================================
def get_feature_paths(workspace: str, ns_fs: str, name: str, version: str | None):
    """Return (versioned_cache_path, editable_workspace_root_path)."""
    cache_base = os.path.join(workspace, ".splent_cache", "features", ns_fs)
    versioned = os.path.join(cache_base, f"{name}@{version}") if version else None
    editable = os.path.join(workspace, name)  # workspace root

    return versioned, editable


# =====================================================================
# GIT helpers — bypass safe.directory via -c flag (Docker UID mismatch)
# =====================================================================
_GIT_HINT = (
    "Install git and make sure it is on your PATH: https://git-scm.com/downloads"
)


def _git(path: str, *args, capture: bool = False):
    return run(
        ["git", "-C", path, "-c", "safe.directory=*", *args],
        check=False,
        capture=capture,
        tool_hint=_GIT_HINT,
    )


def _git_check(path: str, *args):
    return run(
        ["git", "-C", path, "-c", "safe.directory=*", *args],
        check=True,
        capture=True,
        tool_hint=_GIT_HINT,
    )


def _git_out(path: str, *args) -> subprocess.CompletedProcess:
    return run(
        ["git", "-C", path, "-c", "safe.directory=*", *args],
        check=False,
        capture=True,
        tool_hint=_GIT_HINT,
    )


# =====================================================================
# GIT → ensure main branch editable
# =====================================================================
def _require_own_repo(path: str) -> None:
    """Refuse *path* unless it is the top of a git repository of its own.

    ``git -C`` on a directory without ``.git`` walks up and acts on whatever
    repository encloses it (a workspace versioned in its own repo, say), and
    every step below would then rewrite that repository's origin and branch.
    """
    r = _git_out(path, "rev-parse", "--show-toplevel")
    top = (r.stdout or "").strip() if r.returncode == 0 else ""
    if not top or os.path.realpath(top) != os.path.realpath(path):
        raise click.ClickException(
            f"{path} is not a git repository of its own, so its remote and "
            "branch were left alone. Move it aside and run the command again."
        )


def _url_namespace(url: str) -> str:
    """The owner part of a git remote URL (``alice`` in ``.../alice/repo.git``)."""
    parts = url.rstrip("/").removesuffix(".git").replace(":", "/").split("/")
    return parts[-2] if len(parts) >= 2 else ""


def _without_userinfo(url: str) -> str:
    """*url* with any ``user:token@`` dropped, for printing.

    Checkouts made by older CLIs may keep the forge token in an HTTPS origin.
    SSH and scp-style URLs are returned as they are.
    """
    parts = urlsplit(url)
    if not parts.scheme or "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))


def ensure_git_main(path: str, ns_git: str, name: str):
    from splent_cli.utils.feature_utils import normalize_namespace
    from splent_cli.utils.git_url import build_git_url

    _require_own_repo(path)

    # build_git_url() resolves the host and transport through the forge module,
    # so rewriting origin here is also what repoints a checkout cloned from a
    # previous forge at the one the workspace is configured for now.
    remote_url, _ = build_git_url(ns_git, name)
    r = _git_out(path, "remote", "get-url", "origin")
    if r.returncode == 0:
        old_url = (r.stdout or "").strip()
        old_ns = _url_namespace(old_url)
        if old_ns and normalize_namespace(old_ns).lower() != (
            normalize_namespace(ns_git).lower()
        ):
            # A fork, most likely. Repointing is what unlock does, but the
            # user should know the old remote is no longer origin.
            click.secho(
                f"    origin pointed at {_without_userinfo(old_url)} and now "
                f"points at {_without_userinfo(remote_url)}. Add the old one "
                "back with 'git remote add' "
                "if you still need it.",
                fg="yellow",
            )
        _git_check(path, "remote", "set-url", "origin", remote_url)
    else:
        _git_check(path, "remote", "add", "origin", remote_url)

    # The cached snapshot was cloned with a tag-only fetch refspec, and that
    # config survives into the editable copy. Left alone, every later plain
    # `git fetch` skips the branches, origin/main goes stale, and the release
    # pipeline refuses to tag. Persist the standard refspec instead.
    _git_check(
        path, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"
    )

    # Snapshots and fresh clones are shallow (depth 1). A shallow history
    # cannot be released from, so fetch the whole of it.
    shallow = _git_out(path, "rev-parse", "--is-shallow-repository")
    if (shallow.stdout or "").strip() == "true":
        _git_check(
            path,
            "fetch",
            "--unshallow",
            "origin",
            "+refs/heads/*:refs/remotes/origin/*",
        )
    else:
        _git_check(path, "fetch", "origin", "+refs/heads/*:refs/remotes/origin/*")

    r = _git_out(path, "branch", "--list", "main")
    if not r.stdout.strip():
        _git_check(path, "checkout", "-b", "main", "origin/main")
    else:
        _git_check(path, "switch", "main")

    _git_check(path, "pull", "origin", "main")


# =====================================================================
# PYPROJECT UPDATE
# =====================================================================
def replace_pyproject_reference(pyproject_path: str, name: str, version: str):
    """Drop the ``@version`` from a feature entry in pyproject.toml.

    Operates on the parsed TOML feature lists (matching the exact ``name`` and
    ``version`` of each entry) instead of a raw substring replace, which could
    corrupt unrelated entries on a substring collision.
    """
    from splent_cli.utils.feature_utils import parse_feature_entry

    data = load_toml(pyproject_path, what="pyproject.toml")

    # All places a feature entry may live, keyed by their containers.
    splent = data.get("tool", {}).get("splent", {})
    opt_deps = data.get("project", {}).get("optional-dependencies", {})
    targets = [
        (splent, "features"),
        (splent, "features_dev"),
        (splent, "features_prod"),
        (opt_deps, "features"),
    ]

    changed = False
    for container, key in targets:
        entries = container.get(key)
        if not isinstance(entries, list):
            continue
        new_entries = []
        for entry in entries:
            if isinstance(entry, str):
                _, e_name, e_version = parse_feature_entry(entry)
                if e_name == name and e_version == version:
                    # Strip the version suffix, preserving any namespace prefix.
                    new_entries.append(entry.split("@", 1)[0])
                    changed = True
                    continue
            new_entries.append(entry)
        container[key] = new_entries

    if not changed:
        return
    # Back to the editable checkout, which is never installed from PyPI, so
    # the PyPI name the pinned release had is forgotten, as detach does.
    from splent_cli.utils.feature_utils import set_feature_distribution

    set_feature_distribution(data, name, None)

    write_toml(pyproject_path, data)


# =====================================================================
# HOT REINSTALL — delegated to shared utility
# =====================================================================
def _hot_reinstall(workspace: str, product_path: str, editable_path: str, name: str):
    from splent_cli.utils.feature_utils import hot_reinstall

    hot_reinstall(product_path, f"/workspace/{name}", name)


# =====================================================================
# WEBPACK COMPILATION
# =====================================================================
def _compile_assets(workspace: str, product_path: str, name: str):
    """Compile webpack assets using the product's node_modules via the web container.

    A feature with frontend/ of its own builds in the SPLENT toolchain
    instead, and its frontend/node_modules is never searched for a config.
    """
    import shlex

    from splent_cli.services import frontend

    product = os.path.basename(product_path)
    env = os.getenv("SPLENT_ENV", "dev")

    # Find webpack config
    editable_path = os.path.join(workspace, name)
    if frontend.declares(editable_path):
        namespace = frontend.namespace_of(editable_path, name)
        if namespace is None:
            return
        click.echo(
            click.style("    compiling assets in the SPLENT toolchain...", dim=True)
        )
        try:
            frontend.install(editable_path, echo=lambda text: None)
            built = frontend.build(editable_path, namespace, name, capture=True)
        except click.ClickException:
            built = None
        if built is None or built.returncode != 0:
            click.secho("    asset compilation failed.", fg="yellow")
        return
    webpack_file = None
    for root, dirs, files in os.walk(editable_path):
        if "webpack.config.js" in files:
            webpack_file = os.path.join(root, "webpack.config.js")
            break
    if not webpack_file:
        return

    # Find the web container
    compose_file = compose.resolve_file(product_path, env)
    if not compose_file:
        return
    docker_dir = os.path.join(product_path, "docker")
    pname = compose.project_name(product, env)
    container_id = compose.find_main_container(pname, compose_file, docker_dir)
    if not container_id:
        return

    click.echo(click.style("    compiling assets...", dim=True))
    product_root = f"/workspace/{product}"
    cmd = f"cd {shlex.quote(product_root)} && npx webpack --config {shlex.quote(webpack_file)} --mode development"
    from splent_cli.services.web_container import workspace_user

    # webpack writes the bundle into the feature's copy, which stayed root's
    # when the exec ran as the image's user.
    result = subprocess.run(
        [
            "docker",
            "exec",
            *workspace_user(container_id),
            container_id,
            "bash",
            "-c",
            cmd,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        click.secho("    asset compilation failed.", fg="yellow")


# =====================================================================
# WRITE ACCESS WARNING
# =====================================================================
def _warn_no_push_access(ns_git: str, name: str):
    """Print a warning if the user cannot push to the repo. Non-blocking."""
    token = forge.token()
    if not token:
        return  # no token = can't check, don't nag

    headers = {
        "Accept": (
            "application/vnd.github+json" if forge.is_github() else "application/json"
        ),
        "Authorization": f"token {token}",
        "User-Agent": "splent-cli",
    }
    try:
        resp = requests.get(
            f"{forge.api_base()}/repos/{ns_git}/{name}",
            headers=headers,
            timeout=5,
        )
        if resp.status_code == 200:
            perms = resp.json().get("permissions", {})
            if not perms.get("push", False):
                click.secho(
                    f"    note: no push access to {ns_git}/{name}\n"
                    f"    use 'splent feature:fork' to work on your own copy",
                    fg="yellow",
                )
    except requests.RequestException:
        pass  # network error — don't block


# =====================================================================
# CORE LOGIC (single feature)
# =====================================================================
def _edit_one(
    workspace: str,
    product_path: str,
    pyproject_path: str,
    match: str,
    *,
    force: bool = False,
):
    """Convert one pyproject feature entry to editable. Returns True on success."""

    _, ns_git, ns_fs, rest = compose.parse_feature_identifier(match)
    if "@" in rest:
        name, version = rest.split("@", 1)
    else:
        name, version = rest, None

    if not version:
        click.echo(click.style(f"  {name}", dim=True) + " already editable")
        return True

    short = name.replace("splent_feature_", "")
    click.echo(f"  {short} ({version}) -> editable")

    versioned_path, editable_path = get_feature_paths(workspace, ns_fs, name, version)

    if not os.path.exists(versioned_path):
        click.secho(f"    cached version not found: {versioned_path}", fg="red")
        return False

    import shutil

    # Track whether *we* created the editable copy so we can roll it back if a
    # later step (git fetch/checkout/pull) fails, avoiding half-converted state.
    copied_here = False
    if not os.path.exists(editable_path):
        click.echo(click.style("    copying to workspace root...", dim=True))
        try:
            shutil.copytree(versioned_path, editable_path, symlinks=True)
            copied_here = True
        except OSError as e:
            shutil.rmtree(editable_path, ignore_errors=True)
            click.secho(f"    failed to copy feature: {e}", fg="red")
            return False

    def _rollback():
        if copied_here:
            # cache files are read-only; make writable so rmtree can't die.
            make_feature_writable(editable_path)
            shutil.rmtree(editable_path, ignore_errors=True)

    # Always ensure editable copy is writable (cache files are read-only)
    make_feature_writable(editable_path)

    try:
        ensure_git_main(editable_path, ns_git, name)
    except click.ClickException as e:
        _rollback()
        click.secho(f"    git setup failed: {e.format_message()}", fg="red")
        return False

    # The pyproject edit refuses, and writes nothing, when it cannot be made
    # exactly. The copy made above goes too, so the feature stays pinned.
    try:
        replace_pyproject_reference(pyproject_path, name, version)
    except click.ClickException as e:
        _rollback()
        click.secho(f"    {e.format_message()}", fg="red")
        return False

    product_features_dir = os.path.join(product_path, "features", ns_fs)
    os.makedirs(product_features_dir, exist_ok=True)

    old = os.path.join(product_features_dir, f"{name}@{version}")
    new = os.path.join(product_features_dir, name)

    if os.path.islink(old):
        os.unlink(old)
    # Always recreate the symlink to ensure it points to workspace root
    rel_target = os.path.relpath(editable_path, product_features_dir)
    try:
        os.symlink(rel_target, new)
    except FileExistsError:
        os.unlink(new)
        os.symlink(rel_target, new)

    # The manifest is keyed on the version. Without this the product kept
    # reporting the feature as pinned at a version it no longer declared,
    # and the editable copy it now runs had no record at all.
    product = os.path.basename(product_path)
    remove_feature(product_path, product, feature_key(ns_fs, name, version))
    set_feature_state(
        product_path,
        product,
        feature_key(ns_fs, name),
        "declared",
        namespace=ns_fs,
        name=name,
        version=None,
        mode="editable",
    )

    # Reinstall via pip in the product's web container so the running
    # Flask process picks up the new location without a manual restart.
    _hot_reinstall(workspace, product_path, editable_path, name)

    # Compile webpack assets via the product's web container
    _compile_assets(workspace, product_path, name)

    # Non-blocking warning if user can't push
    _warn_no_push_access(ns_git, name)

    click.secho("    ready.", fg="green")
    return True


# =====================================================================
# MAIN COMMAND
# =====================================================================
@click.command(
    "feature:unlock",
    short_help="Convert a released feature into a local editable version.",
)
@click.argument("feature_name", required=False, default=None)
@click.option(
    "--all",
    "edit_all",
    is_flag=True,
    help="Convert all versioned features to editable.",
)
@click.option(
    "--force",
    is_flag=True,
    hidden=True,
    help="Accepted for scripts that pass it; there is no check to bypass.",
)
@keeps_ci_workflows
def feature_edit(feature_name, edit_all, force):
    workspace = str(context.workspace())
    product = context.require_app()

    product_path = os.path.join(workspace, product)
    pyproject_path = os.path.join(product_path, "pyproject.toml")

    if not os.path.exists(pyproject_path):
        click.secho("  pyproject.toml not found.", fg="red")
        raise SystemExit(1)

    if not feature_name and not edit_all:
        raise click.UsageError("Provide a <feature_name> or use --all.")

    if feature_name and edit_all:
        raise click.UsageError("Cannot use --all with a feature name.")

    with open(pyproject_path, "rb") as f:
        data = tomllib.load(f)

    # Look across all feature lists (features, features_dev, features_prod) so
    # that dev/prod-only features (e.g. admin) can also be unlocked, not just
    # the default `features` list.
    splent_cfg = data.get("tool", {}).get("splent", {})
    features = [
        entry
        for key in ("features", "features_dev", "features_prod")
        for entry in (splent_cfg.get(key) or [])
        if isinstance(entry, str)
    ]

    # ── Single feature ────────────────────────────────────────────────
    if feature_name:
        if "/" in feature_name:
            _, feature_name = feature_name.split("/", 1)

        match = next(
            (f for f in features if f.split("@")[0].split("/")[-1] == feature_name),
            None,
        )
        if not match:
            click.secho(f"  {feature_name} not found in pyproject.", fg="red")
            raise SystemExit(1)

        click.echo()
        converted = _edit_one(
            workspace, product_path, pyproject_path, match, force=force
        )
        click.echo()
        if not converted:
            raise SystemExit(1)
        return

    # ── All features ──────────────────────────────────────────────────
    versioned = [f for f in features if "@" in f.split("/")[-1]]
    already_editable = [f for f in features if "@" not in f.split("/")[-1]]

    click.echo()
    if already_editable:
        click.echo(
            click.style(
                f"  {len(already_editable)} feature(s) already editable, skipping.",
                dim=True,
            )
        )

    if not versioned:
        click.secho("  All features are already editable.", fg="green")
        click.echo()
        return

    click.echo(f"  Converting {len(versioned)} feature(s) to editable:")
    click.echo()
    ok = 0
    for match in versioned:
        if _edit_one(workspace, product_path, pyproject_path, match, force=force):
            ok += 1
        click.echo()

    click.secho(
        f"  {ok}/{len(versioned)} converted.",
        fg="green" if ok == len(versioned) else "yellow",
    )

    if ok > 0:
        # Resolve symlinks and restart Flask
        click.echo()
        from splent_cli.commands.product.product_resolve import product_sync
        from splent_cli.commands.product.product_restart import product_restart

        ctx = click.get_current_context()
        ctx.invoke(product_sync, force=False)
        ctx.invoke(product_restart, env_dev=False, env_prod=False, full=False)

    click.echo()
    if ok < len(versioned):
        raise SystemExit(1)
