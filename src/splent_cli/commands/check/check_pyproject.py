"""
check:pyproject, Validate the active product's pyproject.toml.
"""

import os

import click
from packaging.requirements import InvalidRequirement, Requirement

from splent_cli.services import context
from splent_cli.utils.feature_utils import normalize_namespace
from splent_cli.utils.check_tally import Tally
from splent_cli.utils import project_toml
from splent_cli.utils.refs import short_name, unpinned


def _requirement_names(deps: list) -> tuple[list[str], list[str]]:
    """Split PEP 508 dependency strings into (names to check, invalid strings).

    The distribution name is what gets looked up, never the raw string: a
    marker (``click ; python_version >= "3.8"``) or a direct URL
    (``click @ https://...``) is not part of it. A dependency whose marker
    excludes this interpreter or platform is not needed here, so it is not
    checked at all. Empty strings are ignored.
    """
    names: list[str] = []
    invalid: list[str] = []
    for dep in deps:
        if not isinstance(dep, str) or not dep.strip():
            continue
        try:
            req = Requirement(dep)
        except InvalidRequirement:
            invalid.append(dep)
            continue
        if req.marker is not None and not req.marker.evaluate({"extra": ""}):
            continue
        names.append(req.name)
    return names, invalid


def _find_missing_pkgs(deps: list) -> list:
    import importlib.metadata

    missing = []
    for pkg in _requirement_names(deps)[0]:
        try:
            importlib.metadata.version(pkg)
        except Exception:
            missing.append(pkg)
    return missing


@click.command(
    "check:pyproject", short_help="Validate pyproject.toml and dependencies."
)
def check_pyproject():
    """Parse pyproject.toml, check dependencies, and validate feature declarations."""
    workspace = str(context.workspace())
    product = context.require_app()
    pyproject_path = os.path.join(workspace, product, "pyproject.toml")

    tally = Tally()

    click.echo()

    # Parse
    if not os.path.exists(pyproject_path):
        tally.fail("pyproject.toml not found")
        raise SystemExit(1)

    try:
        with open(pyproject_path, "rb") as f:
            data = project_toml.load(f)
        tally.ok("pyproject.toml parsed successfully")
    except Exception as e:
        tally.fail(f"Invalid pyproject.toml: {e}")
        raise SystemExit(1)

    # Project metadata
    name = data.get("project", {}).get("name")
    version = data.get("project", {}).get("version")
    if name:
        tally.ok(f"Project name: {name}")
    else:
        tally.warn("No project name declared")
    if version:
        tally.ok(f"Project version: {version}")
    else:
        tally.warn("No project version declared")

    # Dependencies
    deps = data.get("project", {}).get("dependencies", [])
    names, invalid = _requirement_names(deps)
    for dep in invalid:
        tally.fail(f"Invalid dependency '{dep}' (not a PEP 508 requirement)")
    missing = _find_missing_pkgs(deps)
    if missing:
        tally.fail(f"Missing dependencies: {', '.join(missing)}")
    elif not invalid:
        tally.ok(f"All {len(names)} dependencies satisfied")

    # Features
    splent = data.get("tool", {}).get("splent", {})
    base_feats = splent.get("features", [])
    dev_feats = splent.get("features_dev", [])
    prod_feats = splent.get("features_prod", [])

    tally.ok(f"{len(base_feats)} features in [tool.splent].features")
    if dev_feats:
        tally.ok(f"{len(dev_feats)} dev-only features")
    if prod_feats:
        tally.ok(f"{len(prod_feats)} prod-only features")

    # Check for duplicates across feature lists
    def _bare_name(entry):
        name = entry.split("/")[-1] if "/" in entry else entry
        return unpinned(name)

    all_entries = base_feats + dev_feats + prod_feats
    seen_names = {}
    for entry in all_entries:
        bare = _bare_name(entry)
        seen_names.setdefault(bare, []).append(entry)

    for bare, entries in seen_names.items():
        if len(entries) > 1:
            short = short_name(bare)
            tally.fail(f"Duplicate feature '{short}': {', '.join(entries)}")

    # Check for inconsistent namespaces: one org spelled more than one way
    # (splent_io and splent-io). Features from different orgs are fine.
    spellings: dict[str, set[str]] = {}
    for entry in all_entries:
        if "/" in entry:
            ns = entry.split("/")[0]
            spellings.setdefault(normalize_namespace(ns), set()).add(ns)
    for org in sorted(spellings):
        if len(spellings[org]) > 1:
            tally.warn(
                f"Inconsistent namespaces: {', '.join(sorted(spellings[org]))}. "
                f"Use one spelling consistently"
            )

    # SPL / UVL
    spl_name = splent.get("spl")
    if spl_name:
        from splent_cli.services import spl_store

        pin = spl_store.read_pin(workspace, spl_name, product=product)
        uvl_path = spl_store.find_uvl(
            workspace, spl_name, version=pin.version, doi=pin.doi
        )
        if uvl_path:
            tally.ok(f"SPL model {spl_name} (UVL found at {uvl_path})")
        elif pin.fetchable:
            tally.warn(
                f"SPL model {spl_name} not downloaded yet, run: "
                f"splent spl:fetch {spl_name}"
            )
        else:
            tally.fail(
                f"SPL model {spl_name} has no UVL on disk and no DOI recorded. "
                f"Add [tool.splent.spl_model] with the DOI, or run: "
                f"splent spl:create {spl_name}"
            )
    else:
        # Legacy fallback
        uvl_cfg = splent.get("uvl", {})
        uvl_file = uvl_cfg.get("file")
        if uvl_file:
            app_path = os.path.join(workspace, product)
            uvl_path = os.path.join(app_path, "uvl", uvl_file)
            if os.path.exists(uvl_path):
                tally.ok(f"UVL file found: uvl/{uvl_file} (legacy)")
            else:
                tally.fail(f"UVL file not found: uvl/{uvl_file}")
        else:
            tally.warn("No SPL configured, set [tool.splent].spl in pyproject.toml")

    click.echo()
    tally.exit_if_failed()


cli_command = check_pyproject
