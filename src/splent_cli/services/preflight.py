"""
Pre-flight checks shared across product commands (derive, build, deploy).

Returns True if all checks pass, False otherwise.
"""

import os
from contextlib import contextmanager

import click

from splent_cli.services import context, pypi_owner, remote
from splent_cli.utils.feature_utils import (
    feature_distribution,
    local_ref,
    read_features_from_data,
)
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.git import git
from splent_cli.utils.refs import bare_name, short_name, unpinned


def _check_pypi_exists(package: str, version: str) -> bool:
    """Check if a package@version exists on PyPI.

    Asked twice before the answer is "no": one slow answer used to read as
    "not on PyPI", and the build then announced a git tag install for a
    version PyPI serves.
    """
    import requests

    # Strip leading 'v' from version for PyPI (v1.0.0 → 1.0.0)
    pypi_version = version.lstrip("v")
    url = f"https://pypi.org/pypi/{package}/{pypi_version}/json"
    for _attempt in range(2):
        try:
            r = requests.head(url, timeout=10, allow_redirects=True)
        except requests.RequestException:
            continue
        if r.status_code == 200:
            return True
        if r.status_code == 404:
            return False
    return False


# Seconds one ``git ls-remote`` may take before the probe gives up on it.
TAG_PROBE_TIMEOUT = 20


def _check_tag_exists(namespace: str, repo: str, tag: str) -> bool:
    """Is the pinned version tagged on the hosting side?

    Asked without cloning, and without ever letting git stop to ask for
    credentials, since a wrong namespace spelling over HTTPS is answered with
    a username prompt rather than an error.

    Each spelling is probed over SSH first and HTTPS after, the order
    clone() uses, because HTTPS alone is only enough on a forge that serves
    the repository anonymously. Where the repositories need a login and no
    token is set, an HTTPS-only probe answered "not tagged" for every
    feature and blocked product:build on a workspace whose key can read all
    of them.
    """
    from splent_cli.utils.proc import CommandTimeout

    spellings = [namespace]
    if "_" in namespace:
        spellings.append(namespace.replace("_", "-"))
    for spelling in spellings:
        for url in remote.lookup(spelling, repo).clone_urls():
            try:
                result = git(
                    None,
                    "ls-remote",
                    "--tags",
                    url,
                    f"refs/tags/{tag}",
                    env=remote.batch_env(),
                    timeout=TAG_PROBE_TIMEOUT,
                )
            except CommandTimeout:
                # A stalled forge must not hang the build. Treat it as a
                # transport that could not reach the repo.
                continue
            if result.returncode != 0:
                # This transport could not reach the repo, so try the next
                # one before writing the spelling off.
                continue
            if (result.stdout or "").strip():
                return True
            # The repo answered and has no such tag. The other transport
            # would reach the same repo and the same answer, so move on to
            # the next spelling.
            break
    return False


def _host_of(namespace: str, name: str) -> str:
    """The host a feature is published on, for messages."""
    try:
        return (
            remote.lookup(namespace, name).host if namespace else remote.account().host
        )
    except Exception:
        return remote.account().host


def _check_features_ready(workspace: str, product_dir: str, interactive: bool) -> bool:
    """Check that every prod feature is versioned and can reach the image.

    This is not a formality. The production image installs features with pip
    (``splent feature:pip-install`` in the builder stage of
    ``Dockerfile.<product>.prod``), so a feature neither channel serves cannot
    get into the image, and one declared without a version is installed as a
    bare package name, meaning pip serves whatever PyPI has rather than the
    code in this workspace.

    PyPI is not the only channel. A release tags the commit and uploads the
    package built from it, so the tag is the same artifact and pip-install
    falls back to it. Refusing to build over a missing PyPI project would
    block a product whose code is tagged and reachable, which is what
    happened when PyPI rate-limited the creation of new projects.

    Returns True if all features pass.
    """
    pyproject_path = os.path.join(product_dir, "pyproject.toml")
    data = load_toml(pyproject_path, what="pyproject.toml")

    features = read_features_from_data(data, "prod")
    if not features:
        return True

    issues = []
    from_tag = []
    for entry in features:
        entry = local_ref(entry, note=True)
        namespace = entry.split("/")[0] if "/" in entry else ""
        name = entry.split("/")[-1] if "/" in entry else entry
        bare_name = unpinned(name)
        short = short_name(bare_name)

        # Check versioned
        if "@" not in name:
            issues.append(
                (
                    short,
                    "no version, so the image would install whatever PyPI has "
                    "under that name, and there is no tag to fall back to. "
                    "Release it first",
                )
            )
            continue

        version = name.split("@")[1]

        # Under the name it was published as, which is not always its own.
        # In doubt, what PyPI has there may be another organization's.
        on_pypi = (
            pypi_owner.pypi_serves(namespace, bare_name, version)
            if pypi_owner.in_doubt(namespace, bare_name, data)
            else _check_pypi_exists(feature_distribution(data, bare_name), version)
        )
        if on_pypi:
            continue

        # Not on PyPI. The tag is the other half of the same release, so the
        # build still works, but say which features arrive that way.
        if namespace and _check_tag_exists(namespace, bare_name, version):
            from_tag.append((short, version))
        else:
            issues.append(
                (
                    short,
                    f"@{version} is on neither channel, not on PyPI and not "
                    f"tagged on {_host_of(namespace, bare_name)}, so the image cannot install it",
                )
            )

    if interactive:
        for short, version in from_tag:
            click.secho(
                f"  features  {short}: not on PyPI, the image will install its "
                f"git tag {version}",
                fg="yellow",
            )

    if not issues:
        if interactive:
            source = "on PyPI" if not from_tag else "on PyPI or tagged"
            click.echo(
                f"  features  all {len(features)} feature(s) versioned and {source}"
            )
        return True

    if interactive:
        for short, problem in issues:
            click.secho(f"  features  {short}: {problem}", fg="red")
    return False


@contextmanager
def _splent_env(env: str):
    """Set SPLENT_ENV to *env* for the duration of the block, then restore it.

    product:validate's SAT check picks the feature list from SPLENT_ENV, and
    pre-flight has to check the list of the environment being derived or
    built, which is not always the one SPLENT_ENV names: a dev workspace
    building the production image, or a SPLENT_ENV=prod left by a deploy
    followed by derive --dev.
    """
    previous = os.environ.get("SPLENT_ENV")
    os.environ["SPLENT_ENV"] = env
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("SPLENT_ENV", None)
        else:
            os.environ["SPLENT_ENV"] = previous


def run_preflight(
    *, interactive: bool = True, build_mode: bool = False, env: str | None = None
) -> bool:
    """
    Run product:validate as pre-flight check.

    Parameters
    ----------
    interactive : bool
        When True, prints output. When False, silent (returns result only).
    build_mode : bool
        When True, additionally checks that all prod features are versioned
        and available (for product:build / product:deploy).
    env : str, optional
        The environment whose feature selection the SAT check validates
        (base list plus ``features_<env>``). Defaults to ``"prod"`` in build
        mode, since the image is built from the prod list, and to ``"dev"``
        otherwise.

    Returns True if all checks pass.
    """
    if env is None:
        env = "prod" if build_mode else "dev"

    workspace = str(context.workspace())
    product = context.require_app()
    product_dir = os.path.join(workspace, product)

    # Run the full product:validate programmatically
    from splent_cli.commands.uvl.uvl_utils import (
        read_splent_app as _read_splent_app,
        load_pyproject as _load_pyproject,
    )
    from splent_cli.commands.product.product_validate import (
        _run_sat_check,
        _run_compat_check,
        _run_refinement_check,
        _unsat_reasons,
    )

    app_name = _read_splent_app(workspace=workspace)
    pyproject_path = os.path.join(product_dir, "pyproject.toml")
    data = _load_pyproject(pyproject_path)

    failed = False

    # Phase 0: pyproject sanity (duplicates, namespaces, SPL)
    splent_cfg = data.get("tool", {}).get("splent", {})
    base_feats = splent_cfg.get("features", [])
    dev_feats = splent_cfg.get("features_dev", [])
    prod_feats = splent_cfg.get("features_prod", [])

    all_entries = base_feats + dev_feats + prod_feats
    seen = {}
    for entry in all_entries:
        bare = bare_name(entry) if "/" in entry else unpinned(entry)
        seen.setdefault(bare, []).append(entry)

    duplicates = {k: v for k, v in seen.items() if len(v) > 1}
    if duplicates:
        if interactive:
            for bare, entries in duplicates.items():
                short = short_name(bare)
                click.secho(
                    f"  pyproject duplicate '{short}': {', '.join(entries)}", fg="red"
                )
        failed = True
    else:
        namespaces = set()
        for entry in all_entries:
            if "/" in entry:
                namespaces.add(entry.split("/")[0])
        if len(namespaces) > 1:
            if interactive:
                click.secho(
                    f"  pyproject inconsistent namespaces: {', '.join(sorted(namespaces))}",
                    fg="yellow",
                )

    spl_name = splent_cfg.get("spl")
    if spl_name:
        from splent_cli.services import spl_store

        # Allowed to fetch: a fresh clone has the DOI in its pyproject and
        # nothing on disk, and that has to be enough to derive.
        if not spl_store.product_uvl(workspace, product, allow_fetch=True, quiet=False):
            if interactive:
                click.secho(
                    f"  pyproject SPL '{spl_name}' has no model available", fg="red"
                )
                for line in spl_store.missing_model_message(
                    workspace, spl_name
                ).splitlines():
                    click.secho(f"           {line}", fg="bright_black")
            failed = True

    if failed:
        return False

    # Phase 1: SAT
    try:
        with _splent_env(env):
            sat_ok, selected, _, uvl_path = _run_sat_check(
                workspace, app_name, data, None, False
            )
    except Exception as exc:
        # A crash in the SAT checker is NOT a clean "not satisfiable" result —
        # surface it so a broken checker is never reported as a normal failure.
        if interactive:
            click.secho(f"  validate SAT check crashed: {exc}", fg="red")
            click.secho(
                "           run 'splent product:validate' to inspect", fg="bright_black"
            )
        failed = True
    else:
        if sat_ok:
            if interactive:
                click.echo("  validate UVL configuration is satisfiable")
        else:
            if interactive:
                click.secho("  validate UVL configuration is NOT satisfiable", fg="red")
                for reason in _unsat_reasons(uvl_path, selected, workspace, data):
                    click.secho(f"           {reason}", fg="red")
                click.secho(
                    "           run 'splent product:validate' to inspect",
                    fg="bright_black",
                )
            failed = True

    # Phase 2: Contracts. The version floors follow SPLENT_ENV too, so they
    # are checked across the features of the environment being built.
    try:
        with _splent_env(env):
            findings, errors, warnings = _run_compat_check(workspace, product_dir)
    except Exception as exc:
        # An empty `errors` list reads as a clean PASS — a checker crash must
        # never be swallowed into that. Treat the crash as a failure and say so.
        if interactive:
            click.secho(f"  contract checker crashed: {exc}", fg="red")
            click.secho(
                "           run 'splent product:validate' to inspect",
                fg="bright_black",
            )
        failed = True
    else:
        if not errors:
            if interactive:
                if warnings:
                    click.echo(
                        f"  contract no conflicts, {len(warnings)} warning(s), "
                        "run 'splent product:validate' to review"
                    )
                else:
                    click.echo("  contract no conflicts detected")
        else:
            if interactive:
                for err in errors:
                    click.secho(
                        f"  contract [{err['field']}] {err['message']}", fg="red"
                    )
                click.secho(
                    "           run 'splent product:validate' to inspect",
                    fg="bright_black",
                )
            failed = True

    # Phase 2b: Refiners, the product part of product:validate phase 4.
    # Colliding refiners stop the product at boot, so they stop the
    # derivation here, before anything is built or started.
    try:
        refinement = _run_refinement_check(workspace, product_dir, data=data, env=env)
    except Exception as exc:
        if interactive:
            click.secho(f"  refiners check crashed: {exc}", fg="red")
            click.secho(
                "           run 'splent product:validate' to inspect",
                fg="bright_black",
            )
        failed = True
    else:
        if refinement.ok:
            if interactive:
                count = len(refinement.refiners)
                noun = "refiner" if count == 1 else "refiners"
                click.echo(f"  refiners no collisions detected ({count} {noun})")
        else:
            if interactive:
                for error in refinement.errors:
                    click.secho(f"  refiners {error}", fg="red")
                for conflict in refinement.conflicts:
                    click.secho(
                        f"  refiners [{conflict.code}] {conflict.message}", fg="red"
                    )
                click.secho(
                    "           run 'splent product:validate' to inspect",
                    fg="bright_black",
                )
            failed = True
        if refinement.unchecked and interactive:
            click.secho(
                "  refiners not checked, no local copy of "
                + ", ".join(refinement.unchecked),
                fg="yellow",
            )

    # Phase 2c: Parameters, product:validate phase 6 for the features of
    # the environment being derived or built. A value a feature's schema
    # refuses would stop the app at boot, and a required key left unset
    # too, so they stop the derivation here. Warnings stay in validate.
    from splent_cli.commands.product.product_validate import _run_params_check

    try:
        params = _run_params_check(workspace, product_dir, data, env)
    except Exception as exc:
        if interactive:
            click.secho(f"  params   check crashed: {exc}", fg="red")
            click.secho(
                "           run 'splent product:validate' to inspect",
                fg="bright_black",
            )
        failed = True
    else:
        if params.ok:
            if interactive and params.checked:
                fit = "value fits" if params.checked == 1 else "values fit"
                click.echo(f"  params   {params.checked} {fit} the features' schemas")
        else:
            if interactive:
                for error in params.errors:
                    click.secho(f"  params   {error}", fg="red")
                click.secho(
                    "           run 'splent product:validate --only params' to inspect",
                    fg="bright_black",
                )
            failed = True

    # Phase 2d: Frontend, product:validate phase 7 for the features of the
    # environment being derived or built. A peer the shell does not provide
    # at a version in range, or a bundle that is not the one its release
    # built, breaks the pages that load it, so they stop the derivation
    # here. Legacy features and origins are warnings, left to validate.
    from splent_cli.commands.product.product_validate import _run_frontend_check

    try:
        frontend_check = _run_frontend_check(workspace, product_dir, data, env)
    except Exception as exc:
        if interactive:
            click.secho(f"  frontend check crashed: {exc}", fg="red")
            click.secho(
                "           run 'splent product:validate --only frontend' to inspect",
                fg="bright_black",
            )
        failed = True
    else:
        if not frontend_check.ok:
            if interactive:
                for finding in frontend_check.errors:
                    click.secho(
                        f"  frontend [{finding.code}] {finding.message}", fg="red"
                    )
                click.secho(
                    "           run 'splent product:validate --only frontend' to inspect",
                    fg="bright_black",
                )
            failed = True

    # Phase 2e: Templates, product:validate phase 9. The image installs the
    # framework the product pins, so a template that calls a later global
    # answers 500 there. Development mounts its own framework.
    if build_mode:
        from splent_cli.commands.product.product_validate import (
            _newer_global_message,
            _run_templates_check,
        )

        templates = _run_templates_check(workspace, product_dir, data)
        if not templates.ok:
            if interactive:
                for found in templates.newer:
                    click.secho(
                        "  templates "
                        + _newer_global_message(found, templates.framework),
                        fg="red",
                    )
            failed = True

    # Phase 3: Feature readiness (build/deploy only)
    if build_mode:
        if not _check_features_ready(workspace, product_dir, interactive):
            failed = True

    return not failed
