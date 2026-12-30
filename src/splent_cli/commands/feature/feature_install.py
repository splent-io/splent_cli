import os
import click
from splent_cli.services import compose, context, remote, whereabouts
from splent_cli.utils.feature_utils import (
    editable_feature_dirs,
    entry_host,
    local_ref,
    parse_feature_entry,
    read_all_feature_entries,
    with_host,
    workspace_feature_entries,
)
from splent_cli.utils.proc import run, require_docker
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.feature_requirements import requirement_names
from splent_cli.utils.ci_workflow import keeps_ci_workflows
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import short_name, unpinned


def _get_required_features(feature_pyproject: str) -> list[str]:
    """Read [tool.splent.contract.requires].features from a feature's pyproject.toml."""
    if not os.path.isfile(feature_pyproject):
        return []
    data = load_toml(feature_pyproject, what="feature pyproject.toml")
    # Names only: an entry may carry a version specifier ("auth>=1.20.0").
    return requirement_names(
        data.get("tool", {})
        .get("splent", {})
        .get("contract", {})
        .get("requires", {})
        .get("features", [])
    )


def _get_product_feature_shorts(workspace: str, product: str) -> set[str]:
    """Return short names of all features currently in the product.

    Every list counts (features, features_dev, features_prod): a dependency
    declared for one environment is declared, and installing it again would
    move it out of that list.
    """
    py_path = os.path.join(workspace, product, "pyproject.toml")
    if not os.path.isfile(py_path):
        return set()
    data = load_toml(py_path, what=f"{product} pyproject.toml")
    entries = read_all_feature_entries(data)
    shorts = set()
    for entry in entries:
        entry = local_ref(entry)
        name = entry.split("/")[-1] if "/" in entry else entry
        name = unpinned(name)
        name = short_name(name)
        shorts.add(name)
    return shorts


def _find_feature_pyproject(
    workspace: str, feature_name: str, namespace_fs: str, version: str | None
) -> str | None:
    """Locate the pyproject.toml of a feature (editable or cached)."""
    # Editable at workspace root
    candidate = os.path.join(workspace, feature_name, "pyproject.toml")
    if os.path.isfile(candidate):
        return candidate
    # Pinned in cache
    if version:
        candidate = str(
            features_cache(
                workspace, namespace_fs, f"{feature_name}@{version}", "pyproject.toml"
            )
        )
        if os.path.isfile(candidate):
            return candidate
    return None


def _get_contract_env(feature_pyproject: str) -> str | None:
    """Read [tool.splent.contract].env from a feature's pyproject.toml.

    Returns "dev", "prod", or None (all environments).
    """
    if not os.path.isfile(feature_pyproject):
        return None
    data = load_toml(feature_pyproject, what="feature pyproject.toml")
    return data.get("tool", {}).get("splent", {}).get("contract", {}).get("env")


def _check_dependencies(workspace, product, feature_pyproject):
    """Check if required features are present in the product. Returns list of missing."""
    required = _get_required_features(feature_pyproject)
    if not required:
        return []
    installed = _get_product_feature_shorts(workspace, product)
    missing = [r for r in required if r not in installed]
    return missing


def _dependency_namespace(workspace: str, feature_name: str) -> str:
    """The forge namespace to install a missing dependency from.

    A dependency is named by its short name only, so its namespace is not the
    dependent's: a third-party feature requiring auth means the core auth.
    The first of these that knows the feature wins: a declaration in a
    product of the workspace, the cache, an editable copy at the workspace
    root. Otherwise it is splent-io.

    The namespace is returned as found, never hyphenated here: the clone
    tries that spelling first and the hyphenated one after it, so an org
    whose real name has underscores is still reached.
    """
    for entries in workspace_feature_entries(workspace).values():
        for entry in entries:
            _ns_fs, name, _ = parse_feature_entry(entry)
            if name == feature_name:
                base = unpinned(local_ref(entry.strip()))
                return base.split("/", 1)[0] if "/" in base else "splent-io"

    cache = str(features_cache(workspace))
    try:
        namespaces = sorted(os.listdir(cache))
    except OSError:
        namespaces = []
    for ns_fs in namespaces:
        try:
            leaves = os.listdir(os.path.join(cache, ns_fs))
        except OSError:
            continue
        if any(unpinned(leaf) == feature_name for leaf in leaves):
            return ns_fs

    for ns_fs, name, _path in editable_feature_dirs(workspace):
        if name == feature_name:
            return ns_fs

    return "splent-io"


def _dependency_host(workspace: str, feature_name: str) -> str | None:
    """The host a product of the workspace declares the dependency from, if
    any, so it is installed from the same forge."""
    for entries in workspace_feature_entries(workspace).values():
        for entry in entries:
            if parse_feature_entry(entry)[1] == feature_name:
                return entry_host(entry)
    return None


def _install_dependencies(workspace, product, feature_pyproject, short):
    """Offer to install the features *short* requires and the product lacks.

    Declining, or a dependency that fails to install, stops the install.
    """
    missing = _check_dependencies(workspace, product, feature_pyproject)
    if not missing:
        return
    click.echo()
    click.secho(
        f"  {short} requires features not installed in {product}:",
        fg="yellow",
    )
    for m in missing:
        click.echo(f"    - {m}")
    click.echo()
    if not click.confirm("  Install them first?", default=True):
        click.secho("  Aborted.", fg="red")
        raise SystemExit(1)
    for m in missing:
        click.echo()
        dep_name = f"splent_feature_{m}"
        dep_ns = _dependency_namespace(workspace, dep_name)
        dep_ref = with_host(
            _dependency_host(workspace, dep_name), f"{dep_ns}/{dep_name}"
        )
        dep = run(
            ["splent", "feature:install", dep_ref],
            check=False,
        )
        if dep.returncode != 0:
            click.secho(f"  Installing dependency {m} failed.", fg="red")
            raise SystemExit(1)


def _get_available_versions(namespace: str, repo: str, limit: int = 10) -> list[str]:
    """Semver tags from the feature's host, newest first."""
    return remote.lookup(namespace, repo).versions(limit=limit)


@click.command(
    "feature:install",
    short_help="Install a feature into the active product (interactive).",
)
@click.argument("feature_identifier", required=True)
@click.option(
    "--dev",
    "env_scope",
    flag_value="dev",
    help="Add to features_dev (development only).",
)
@click.option(
    "--prod",
    "env_scope",
    flag_value="prod",
    help="Add to features_prod (production only).",
)
@click.option(
    "--editable",
    "mode",
    flag_value="editable",
    help="Clone as editable at workspace root.",
)
@click.option(
    "--pinned",
    "mode",
    flag_value="pinned",
    help="Pin a released version from cache.",
)
@click.option(
    "--version",
    "version",
    default=None,
    help="Version to pin (e.g. v1.2.3). Only for pinned mode.",
)
# feature:add and feature:attach run in processes of their own, with their
# output captured: they write the forge workflows, and this one says so.
@keeps_ci_workflows
def feature_install(feature_identifier, env_scope, mode, version):
    """
    Install a feature into the active product in one step.

    Combines clone + add/attach + env merge + Docker service startup.

    \b
    feature:add/feature:attach handle pyproject.toml, symlinks, and
    hot-reinstall (pip + Flask reload) in the web container. This command
    adds: clone if needed, env merge for new variables, and starting
    the feature's own Docker services (if any).

    \b
    Examples:
      splent feature:install splent-io/splent_feature_nginx
      splent feature:install splent-io/splent_feature_nginx --pinned --version v1.0.0
      splent feature:install splent-io/splent_feature_nginx --editable --dev
    """
    product = context.require_app()
    workspace = str(context.workspace())
    env_name = context.resolve_env()

    # ── Parse identifier ──────────────────────────────────────────────
    try:
        feature_identifier = whereabouts.full_ref(feature_identifier)
    except remote.BadReference as exc:
        raise click.ClickException(str(exc)) from exc
    namespace, namespace_remote, namespace_fs, feature_name = (
        compose.parse_feature_identifier(feature_identifier)
    )
    # The forge the feature comes from, when the identifier names it: kept in
    # every reference handed on, so feature:add writes it into the product.
    host = entry_host(feature_identifier)
    short = short_name(feature_name)

    # ── Ask mode if not specified ─────────────────────────────────────
    if not mode:
        editable_exists = os.path.isdir(os.path.join(workspace, feature_name))
        if editable_exists:
            click.echo(f"  {short} found at workspace root.")
            mode = "editable"
        else:
            choice = click.prompt(
                "  Install as",
                type=click.Choice(["editable", "pinned"]),
                default="pinned",
            )
            mode = choice

    click.echo()
    click.echo(
        click.style("  installing ", dim=True)
        + click.style(short, bold=True)
        + click.style(f" ({mode})", dim=True)
        + (click.style(f" [{env_scope}]", fg="yellow") if env_scope else "")
    )

    # ── Step 1: Ensure feature is available locally ───────────────────
    if mode == "pinned":
        # Resolve version
        if not version:
            click.echo(
                click.style("  version  ", dim=True) + "fetching available versions..."
            )
            versions = _get_available_versions(namespace_remote, feature_name)
            if not versions:
                click.secho(
                    f"  No versions found for {namespace_remote}/{feature_name}.",
                    fg="red",
                )
                raise SystemExit(1)

            # Show versions and let user pick
            click.echo()
            for i, v in enumerate(versions):
                label = click.style(" (latest)", fg="green") if i == 0 else ""
                click.echo(f"    {i + 1})  {v}{label}")
            click.echo()

            choice = click.prompt(
                "  Select version",
                type=click.IntRange(1, len(versions)),
                default=1,
            )
            version = versions[choice - 1]
            click.echo(click.style("  version  ", dim=True) + f"selected {version}")

        # Fetch exactly that version into the cache if it is not there. The
        # clone runs in process with allow_default_branch=False, as
        # feature:attach does: on its own, feature:clone falls back to the
        # default branch when a tag does not exist, and that checkout would
        # then be cached and pinned under the tag's name.
        cache_dir = str(
            features_cache(workspace, namespace_fs, f"{feature_name}@{version}")
        )
        if not os.path.isdir(cache_dir):
            from splent_cli.commands.feature.feature_clone import feature_clone
            from splent_cli.services.remote import CLONE_REF_NOT_FOUND

            click.echo(click.style("  clone    ", dim=True) + f"{short}@{version}")
            outcome = feature_clone.callback(
                full_name=with_host(
                    host, f"{namespace_remote}/{feature_name}@{version}"
                ),
                allow_default_branch=False,
            )
            if outcome == CLONE_REF_NOT_FOUND:
                click.secho(
                    f"  {feature_name} has no version {version} on the forge, "
                    "so nothing was installed.",
                    fg="red",
                )
                click.echo(
                    f"  Run 'splent feature:versions {feature_name}' to see the "
                    "versions that exist."
                )
                raise SystemExit(1)
            if not os.path.isdir(cache_dir):
                click.secho(
                    f"  {feature_name}@{version} could not be fetched, so nothing "
                    "was installed.",
                    fg="red",
                )
                raise SystemExit(1)
        else:
            click.echo(
                click.style("  cache    ", dim=True)
                + f"{short}@{version} already cached"
            )

        # Check contract env and dependencies before attaching
        feat_pyproject = _find_feature_pyproject(
            workspace, feature_name, namespace_fs, version
        )
        if feat_pyproject:
            # Auto-detect env scope from contract
            if not env_scope:
                contract_env = _get_contract_env(feat_pyproject)
                if contract_env:
                    env_scope = contract_env
                    click.echo(
                        click.style("  scope    ", dim=True)
                        + f"contract declares env={contract_env} → features_{contract_env}"
                    )

            _install_dependencies(workspace, product, feat_pyproject, short)

        # Attach to product
        click.echo(click.style("  attach   ", dim=True) + f"{short}@{version}")
        cmd = ["splent", "feature:attach", feature_identifier, version]
        if env_scope:
            cmd.append(f"--{env_scope}")
        attach = run(cmd, check=False, capture=True)
        if attach.returncode != 0:
            click.secho(
                f"  Attach failed: {(attach.stderr or attach.stdout or '').strip()}",
                fg="red",
            )
            raise SystemExit(1)

    elif mode == "editable":
        feature_dir = os.path.join(workspace, feature_name)
        if not os.path.isdir(feature_dir):
            # Clone to workspace root as editable
            click.echo(click.style("  clone    ", dim=True) + f"{short} (editable)")
            # SSH first, then HTTPS (per repo). rev=tag (None → default branch).
            repository = remote.lookup(namespace_remote, feature_name)
            tag = repository.latest()
            outcome, _used, err = repository.clone(feature_dir, rev=tag)
            if outcome == remote.CLONE_REF_NOT_FOUND:
                outcome, _used, err = repository.clone(feature_dir, rev=None)
            if outcome != remote.CLONE_SUCCESS:
                click.secho(
                    f"  Could not clone {namespace_remote}/{feature_name} "
                    f"(tried SSH and HTTPS): {err}",
                    fg="red",
                )
                raise SystemExit(1)

            # The clone is shallow and detached at the tag, which cannot be
            # committed on or released from. Leave a working copy on main
            # with its full history, as feature:unlock does.
            from splent_cli.commands.feature import feature_unlock

            try:
                feature_unlock.ensure_git_main(
                    feature_dir, namespace_remote, feature_name
                )
            except click.ClickException as e:
                click.secho(
                    f"  Could not switch {short} to its main branch.", fg="yellow"
                )
                click.secho(f"  {e.format_message()}", dim=True)
                click.secho(
                    "  The working copy stays at the release it was cloned "
                    "from. Check out main before you commit or release.",
                    fg="yellow",
                )

        # Check contract env and dependencies before adding
        feat_pyproject = _find_feature_pyproject(
            workspace, feature_name, namespace_fs, None
        )
        if feat_pyproject:
            # Auto-detect env scope from contract
            if not env_scope:
                contract_env = _get_contract_env(feat_pyproject)
                if contract_env:
                    env_scope = contract_env
                    click.echo(
                        click.style("  scope    ", dim=True)
                        + f"contract declares env={contract_env} → features_{contract_env}"
                    )

            _install_dependencies(workspace, product, feat_pyproject, short)

        # Add to product
        click.echo(click.style("  add      ", dim=True) + f"{short}")
        full_name = with_host(host, f"{namespace_remote}/{feature_name}")
        cmd = ["splent", "feature:add", full_name]
        if env_scope:
            cmd.append(f"--{env_scope}")
        add = run(cmd, check=False, capture=True)
        if add.returncode != 0:
            click.secho(
                f"  Add failed: {(add.stderr or add.stdout or '').strip()}",
                fg="red",
            )
            raise SystemExit(1)

    # ── Step 2: Env generate + merge ──────────────────────────────────
    # feature:add/attach already handled pyproject, symlink, and hot_reinstall.
    # We still need env merge for new variables (e.g. NGINX_UPSTREAM_HOST).
    click.echo(click.style("  env      ", dim=True) + "generate + merge")
    gen = run(
        ["splent", "product:env", "--generate", "--all", f"--{env_name}"],
        check=False,
        capture=True,
    )
    if gen.returncode != 0:
        click.secho(
            f"  Env generate failed: {(gen.stderr or gen.stdout or '').strip()}",
            fg="red",
        )
        raise SystemExit(1)
    merge = run(
        ["splent", "product:env", "--merge", f"--{env_name}"],
        check=False,
        capture=True,
    )
    if merge.returncode != 0:
        click.secho(
            f"  Env merge failed: {(merge.stderr or merge.stdout or '').strip()}",
            fg="red",
        )
        raise SystemExit(1)

    # ── Step 3: Start feature Docker services (if any) ────────────────
    # hot_reinstall already reloaded Flask in the web container.
    # Here we only start the feature's own Docker services (nginx, redis, etc.)
    clean_ref = compose.normalize_feature_ref(
        f"{namespace_remote}/{feature_name}" + (f"@{version}" if version else "")
    )
    docker_dir_f = compose.feature_docker_dir(workspace, clean_ref)
    base_path = os.path.dirname(docker_dir_f)
    compose_file = compose.resolve_file(base_path, env_name)

    if compose_file:
        require_docker()
        # Same project name and env file product:up would use, built from the
        # same ref: install and up have to address one single stack, or the
        # product ends up with two copies of the feature's services.
        product_path = compose.product_path(product, workspace)
        proj = compose.feature_project_name(clean_ref, product, env_name)

        # Without the product's merged values this stack would publish on a
        # port nobody can predict, so say so rather than starting quietly.
        notice = compose.missing_env_file_notice(product_path, env_name)
        if notice:
            click.secho(notice, fg="yellow")
        compose.ensure_network(compose.network_name(product))

        click.echo(click.style("  docker   ", dim=True) + f"starting {short} services")
        result = run(
            compose.feature_compose_cmd(proj, compose_file, product_path, env_name)
            + ["up", "-d"],
            cwd=docker_dir_f,
            check=False,
            capture=True,
        )
        if result.returncode != 0:
            click.secho(
                f"  Docker failed: {(result.stderr or '').strip()}",
                fg="yellow",
            )

    click.echo()
    click.secho(f"  {short} installed.", fg="green")
