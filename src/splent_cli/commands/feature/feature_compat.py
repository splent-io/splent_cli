"""
splent feature:compat, Compare two features and report compatibility issues.

Usage:
  splent feature:compat splent_feature_auth splent_feature_profile
"""

import json
import os
import click
from pathlib import Path

from splent_cli.services import context
from splent_cli.utils.feature_requirements import (
    parse_requirement,
    requirement_names,
    satisfies,
)
from splent_cli.utils.feature_utils import local_ref, normalize_namespace
from splent_cli.utils.io_utils import load_toml


DEFAULT_NAMESPACE = os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io")

SEVERITY_ICON = {
    "error": click.style("🚨 ERROR  ", fg="red", bold=True),
    "warning": click.style("⚠️  WARNING", fg="yellow", bold=True),
    "info": click.style("ℹ️  INFO   ", fg="cyan"),
}

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


# ─────────────────────────────────────────────────────────────────────────────
# Resolution
# ─────────────────────────────────────────────────────────────────────────────


def _resolve_feature(
    feature_ref: str, workspace: str
) -> tuple[Path, str, str, str | None]:
    """Resolve a feature_ref to (path, ns, name, version)."""
    base, _, version = local_ref(feature_ref, note=True).partition("@")
    version = version or None

    if "/" in base:
        ns_raw, name = base.split("/", 1)
        ns = normalize_namespace(ns_raw)
    else:
        ns = DEFAULT_NAMESPACE
        name = base

    # Workspace root first (editable)
    root_path = Path(workspace) / name
    if root_path.exists():
        return root_path, ns, name, version

    # Then cache
    cache_root = Path(workspace) / ".splent_cache" / "features" / ns

    if version:
        candidate = cache_root / f"{name}@{version}"
        if candidate.exists():
            return candidate, ns, name, version
        raise SystemExit(f"❌ Not found: {candidate}")

    candidate = cache_root / name
    if candidate.exists():
        return candidate, ns, name, None

    if cache_root.is_dir():
        for entry in sorted(cache_root.iterdir()):
            if entry.name.startswith(name + "@"):
                return entry, ns, name, entry.name.split("@")[1]

    raise SystemExit(f"❌ Not found: {name}")


def product_feature_dir(
    workspace: str, product_dir: str, ns: str, name: str, version: str | None
) -> Path | None:
    """The directory holding the code a product runs for one feature entry.

    A pinned entry (``name@version``) is the product's
    ``features/<ns>/<name>@<version>`` symlink or the exact cache snapshot,
    never an editable checkout at the workspace root that shares its name,
    which can be any number of releases ahead. Only an unversioned entry is
    the workspace root (or the product symlink to it, or the legacy cache
    location). None when nothing is there.
    """
    ns = normalize_namespace(ns)
    cache_root = Path(workspace) / ".splent_cache" / "features" / ns
    links_root = Path(product_dir) / "features" / ns
    if version:
        leaf = f"{name}@{version}"
        candidates = [links_root / leaf, cache_root / leaf]
    else:
        candidates = [Path(workspace) / name, links_root / name, cache_root / name]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def _read_contract(cache_path: Path) -> dict:
    """Read [tool.splent.contract] from a feature's pyproject.toml."""
    pyproject = cache_path / "pyproject.toml"
    if not pyproject.exists():
        return {"description": "", "provides": {}, "requires": {}}

    data = load_toml(pyproject, what=f"pyproject.toml for {cache_path.name}")

    raw = data.get("tool", {}).get("splent", {}).get("contract", {})
    return {
        "description": raw.get("description", ""),
        "provides": {
            "routes": raw.get("provides", {}).get("routes", []),
            "blueprints": raw.get("provides", {}).get("blueprints", []),
            "models": raw.get("provides", {}).get("models", []),
            "commands": raw.get("provides", {}).get("commands", []),
            "hooks": raw.get("provides", {}).get("hooks", []),
            "services": raw.get("provides", {}).get("services", []),
            "docker": raw.get("provides", {}).get("docker", []),
        },
        "requires": {
            # Names only: an entry may carry a version specifier
            # ("auth>=1.20.0"), which version_floor_findings reads.
            "features": requirement_names(raw.get("requires", {}).get("features", [])),
            "env_vars": raw.get("requires", {}).get("env_vars", []),
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# Analysis
# ─────────────────────────────────────────────────────────────────────────────


def _overlap(a: list, b: list) -> list:
    return sorted(set(a) & set(b))


def _analyse_pair(
    contract_a: dict, contract_b: dict, label_a: str, label_b: str
) -> list[dict]:
    """Compare two feature contracts and return findings."""
    findings = []
    prov_a = contract_a["provides"]
    prov_b = contract_b["provides"]
    req_a = contract_a["requires"]
    req_b = contract_b["requires"]

    for route in _overlap(prov_a["routes"], prov_b["routes"]):
        findings.append(
            {
                "severity": "error",
                "field": "routes",
                "values": [route],
                "features": [label_a, label_b],
                "message": f"Route '{route}' registered by both.",
            }
        )

    for bp in _overlap(prov_a["blueprints"], prov_b["blueprints"]):
        findings.append(
            {
                "severity": "error",
                "field": "blueprints",
                "values": [bp],
                "features": [label_a, label_b],
                "message": f"Blueprint '{bp}' declared by both.",
            }
        )

    for model in _overlap(prov_a["models"], prov_b["models"]):
        findings.append(
            {
                "severity": "warning",
                "field": "models",
                "values": [model],
                "features": [label_a, label_b],
                "message": f"Model class '{model}' defined by both.",
            }
        )

    for svc in _overlap(prov_a.get("services", []), prov_b.get("services", [])):
        findings.append(
            {
                "severity": "warning",
                "field": "services",
                "values": [svc],
                "features": [label_a, label_b],
                "message": f"Service class '{svc}' defined by both.",
            }
        )

    for slot in _overlap(prov_a.get("hooks", []), prov_b.get("hooks", [])):
        findings.append(
            {
                "severity": "info",
                "field": "hooks",
                "values": [slot],
                "features": [label_a, label_b],
                "message": f"Hook slot '{slot}' has callbacks in both, both will run.",
            }
        )

    for var in _overlap(req_a["env_vars"], req_b["env_vars"]):
        findings.append(
            {
                "severity": "info",
                "field": "env_vars",
                "values": [var],
                "features": [label_a, label_b],
                "message": f"Env var '{var}' required by both.",
            }
        )

    short_b = label_b.split("splent_feature_", 1)[-1].split("@")[0]
    short_a = label_a.split("splent_feature_", 1)[-1].split("@")[0]

    if short_b in req_a["features"]:
        findings.append(
            {
                "severity": "info",
                "field": "requires",
                "values": [short_b],
                "features": [label_a],
                "message": f"{label_a} declares a dependency on {label_b}.",
            }
        )
    if short_a in req_b["features"]:
        findings.append(
            {
                "severity": "info",
                "field": "requires",
                "values": [short_a],
                "features": [label_b],
                "message": f"{label_b} declares a dependency on {label_a}.",
            }
        )

    return findings


# ─────────────────────────────────────────────────────────────────────────────
# All-product analysis (used by product:validate)
# ─────────────────────────────────────────────────────────────────────────────


def _parse_pyproject_entry(entry: str) -> tuple[str, str, str | None]:
    base, _, version = local_ref(entry).partition("@")
    if "/" in base:
        ns_raw, name = base.split("/", 1)
        ns = normalize_namespace(ns_raw)
    else:
        ns = DEFAULT_NAMESPACE
        name = base
    return ns, name, version or None


def _product_reader(product_dir: str, pyproject_path: str | None = None):
    """The reader of the product's pyproject.toml, or of PYPROJECT_PATH, a
    candidate pyproject checked in its place (product:validate --pyproject)."""
    from splent_framework.utils.pyproject_reader import PyprojectReader

    if pyproject_path:
        return PyprojectReader(pyproject_path)
    return PyprojectReader.for_product(product_dir)


def _resolve_all_product_features(
    product_dir: str, workspace: str, pyproject_path: str | None = None
) -> list[tuple[str, Path]]:
    """Read all features from the product and resolve to (label, path)."""
    try:
        features_raw = _product_reader(product_dir, pyproject_path).features
    except FileNotFoundError:
        raise SystemExit("❌ pyproject.toml not found in product.")

    if not features_raw:
        raise SystemExit("  No features declared in pyproject.toml.")

    return _resolve_entries(features_raw, product_dir, workspace)


def _resolve_entries(
    entries: list[str], product_dir: str, workspace: str
) -> list[tuple[str, Path]]:
    """Feature entries of the product as ``(label, path)``, skipping, with a
    warning, those that are not in the workspace."""
    resolved = []
    for entry in entries:
        ns, name, version = _parse_pyproject_entry(entry)
        label = f"{name}@{version}" if version else name
        if version:
            # The contract of the version the product pins, not of whatever
            # checkout of the same feature sits at the workspace root.
            path = product_feature_dir(workspace, product_dir, ns, name, version)
            if path is None:
                click.secho(f"  ⚠️  {label} not found, skipped.", fg="yellow")
                continue
            resolved.append((label, path))
            continue
        try:
            path, _, _, _ = _resolve_feature(f"{ns}/{name}", workspace)
            resolved.append((label, path))
        except SystemExit:
            click.secho(f"  ⚠️  {label} not found, skipped.", fg="yellow")

    return resolved


def _analyse_all(labeled_contracts: list[tuple[str, dict]]) -> list[dict]:
    """Check all N features for conflicts."""
    from collections import defaultdict

    findings = []
    routes_idx = defaultdict(list)
    blueprints_idx = defaultdict(list)
    models_idx = defaultdict(list)
    services_idx = defaultdict(list)
    hooks_idx = defaultdict(list)
    env_vars_idx = defaultdict(list)
    feature_requires = {}

    for label, contract in labeled_contracts:
        prov = contract["provides"]
        req = contract["requires"]
        for r in prov.get("routes", []):
            routes_idx[r].append(label)
        for b in prov.get("blueprints", []):
            blueprints_idx[b].append(label)
        for m in prov.get("models", []):
            models_idx[m].append(label)
        for s in prov.get("services", []):
            services_idx[s].append(label)
        for h in prov.get("hooks", []):
            hooks_idx[h].append(label)
        for v in req.get("env_vars", []):
            env_vars_idx[v].append(label)
        feature_requires[label] = req.get("features", [])

    short_to_label = {
        label.split("splent_feature_", 1)[-1].split("@")[0]: label
        for label, _ in labeled_contracts
    }

    for route, labels in routes_idx.items():
        if len(labels) > 1:
            findings.append(
                {
                    "severity": "error",
                    "field": "routes",
                    "values": [route],
                    "features": sorted(labels),
                    "message": f"Route '{route}' registered by {len(labels)} features.",
                }
            )

    for bp, labels in blueprints_idx.items():
        if len(labels) > 1:
            findings.append(
                {
                    "severity": "error",
                    "field": "blueprints",
                    "values": [bp],
                    "features": sorted(labels),
                    "message": f"Blueprint '{bp}' declared by {len(labels)} features.",
                }
            )

    for model, labels in models_idx.items():
        if len(labels) > 1:
            findings.append(
                {
                    "severity": "warning",
                    "field": "models",
                    "values": [model],
                    "features": sorted(labels),
                    "message": f"Model '{model}' defined by {len(labels)} features.",
                }
            )

    for svc, labels in services_idx.items():
        if len(labels) > 1:
            findings.append(
                {
                    "severity": "warning",
                    "field": "services",
                    "values": [svc],
                    "features": sorted(labels),
                    "message": f"Service '{svc}' defined by {len(labels)} features.",
                }
            )

    for label, required_shorts in feature_requires.items():
        for short in required_shorts:
            if short not in short_to_label:
                findings.append(
                    {
                        "severity": "warning",
                        "field": "requires",
                        "values": [f"splent_feature_{short}"],
                        "features": [label],
                        "message": f"{label} requires 'splent_feature_{short}' but it is not in the product.",
                    }
                )

    for slot, labels in hooks_idx.items():
        if len(labels) > 1:
            findings.append(
                {
                    "severity": "info",
                    "field": "hooks",
                    "values": [slot],
                    "features": sorted(labels),
                    "message": f"Hook '{slot}' has {len(labels)} contributors, both will run.",
                }
            )

    for var, labels in env_vars_idx.items():
        if len(labels) > 1:
            findings.append(
                {
                    "severity": "info",
                    "field": "env_vars",
                    "values": [var],
                    "features": sorted(labels),
                    "message": f"Env var '{var}' required by {len(labels)} features.",
                }
            )

    return sorted(findings, key=lambda f: SEVERITY_ORDER[f["severity"]])


def _contract_env(path: Path) -> str | None:
    """The environment a feature's contract confines it to, if any."""
    pyproject = path / "pyproject.toml"
    if not pyproject.exists():
        return None
    data = load_toml(pyproject, what=f"pyproject.toml for {path.name}")
    return data.get("tool", {}).get("splent", {}).get("contract", {}).get("env")


def env_scope_findings(
    workspace: str, product_dir: str, pyproject_path: str | None = None
) -> list[dict]:
    """Features confined to one environment, in a list that installs them in
    the other.

    mailhog and phpmyadmin declare env = "dev" in their contract. In the base
    list the production image installed them too, phpMyAdmin with autologin
    to the database, and nothing said so.
    """
    reader = _product_reader(product_dir, pyproject_path)
    lists = {
        "features": reader.features,
        "features_dev": reader.features_dev,
        "features_prod": reader.features_prod,
    }
    findings = []
    for key, entries in lists.items():
        for entry in entries:
            ns, name, version = _parse_pyproject_entry(entry)
            path = product_feature_dir(workspace, product_dir, ns, name, version)
            if path is None:
                continue
            scope = _contract_env(path)
            short = name.removeprefix("splent_feature_")
            if scope == "dev" and key != "features_dev":
                message = (
                    f"{short} is a development tool (its contract says env = "
                    f'"dev"), but [tool.splent] {key} puts it in the production '
                    "image too. Move it to features_dev."
                )
            elif scope == "prod" and key == "features_dev":
                message = (
                    f"{short} only runs in production (its contract says env = "
                    '"prod"), but it is in [tool.splent] features_dev. Move it '
                    "to features_prod."
                )
            else:
                continue
            findings.append(
                {
                    "severity": "error",
                    "field": "env",
                    "message": message,
                    "features": [short],
                }
            )
    return findings


def _joins_the_shared_network(compose_file: Path) -> bool:
    """Whether a compose file puts its services on the shared splent_network
    instead of the product's own (``name: ${SPLENT_NETWORK:-splent_network}``)."""
    import yaml

    try:
        data = yaml.safe_load(compose_file.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return False
    networks = data.get("networks") or {}
    spec = networks.get("splent_network")
    if not isinstance(spec, dict) or not spec.get("external"):
        return False
    return "SPLENT_NETWORK" not in str(spec.get("name", ""))


def network_findings(
    workspace: str, product_dir: str, pyproject_path: str | None = None
) -> list[dict]:
    """Feature services the product cannot reach.

    Each product has a network of its own, and a feature's services join it
    through SPLENT_NETWORK. mailhog and phpmyadmin named the shared network
    instead, so the app could not send mail to Mailhog and phpMyAdmin could
    not reach the database, and nothing said why.
    """
    reader = _product_reader(product_dir, pyproject_path)
    findings = []
    for entry in reader.features + reader.features_dev + reader.features_prod:
        ns, name, version = _parse_pyproject_entry(entry)
        path = product_feature_dir(workspace, product_dir, ns, name, version)
        if path is None:
            continue
        files = sorted((path / "docker").glob("docker-compose*.yml"))
        if any(_joins_the_shared_network(f) for f in files):
            short = name.removeprefix("splent_feature_")
            findings.append(
                {
                    "severity": "error",
                    "field": "docker",
                    "message": (
                        f"{short}'s services join the shared splent_network, "
                        "where the product's app cannot reach them. Its compose "
                        "file needs name: ${SPLENT_NETWORK:-splent_network} "
                        "under networks.splent_network."
                    ),
                    "features": [short],
                }
            )
    return findings


def naming_findings(
    workspace: str, product_dir: str, pyproject_path: str | None = None
) -> list[dict]:
    """Features named after a product (auth_acmehub). A warning, so the debt
    shows in every validation until the product drops them."""
    from splent_cli.utils.feature_naming import product_suffix, product_suffix_message

    reader = _product_reader(product_dir, pyproject_path)
    findings = []
    for entry in reader.features + reader.features_dev + reader.features_prod:
        _, name, _ = _parse_pyproject_entry(entry)
        product = product_suffix(name, workspace)
        if product:
            findings.append(
                {
                    "severity": "warning",
                    "field": "name",
                    "message": product_suffix_message(name, product),
                    "features": [name.removeprefix("splent_feature_")],
                }
            )
    return findings


def _written_requires(path: Path) -> dict[str, list]:
    """The requires lists of a feature's contract, entries as written."""
    pyproject = path / "pyproject.toml"
    if not pyproject.exists():
        return {}
    data = load_toml(pyproject, what=f"pyproject.toml for {path.name}")
    requires = (
        data.get("tool", {}).get("splent", {}).get("contract", {}).get("requires", {})
    )
    if not isinstance(requires, dict):
        return {}
    return {
        key: requires.get(key)
        for key in ("features", "features_manual", "features_optional")
        if isinstance(requires.get(key), list)
    }


def _project_version(path: Path) -> str | None:
    pyproject = path / "pyproject.toml"
    if not pyproject.exists():
        return None
    data = load_toml(pyproject, what=f"pyproject.toml for {path.name}")
    version = data.get("project", {}).get("version")
    return str(version) if version else None


def version_floor_findings(labeled_paths: list[tuple[str, Path]]) -> list[dict]:
    """Requirements whose version specifier the product's copy does not meet.

    A requires entry may say which releases of another feature it works with
    (``auth>=1.20.0``), because it calls an API that release added. Against
    a version the product pins, a miss is an error: the product would run a
    release the feature was never written for. Against an editable feature
    it is a warning, read from the working copy's ``[project].version``,
    since that copy is not released yet. A specifier that is not PEP 440 is
    an error, and a feature the product lacks is reported elsewhere.
    """
    present: dict[str, tuple[str, Path, str | None]] = {}
    for label, path in labeled_paths:
        name, _, version = label.partition("@")
        present[name.removeprefix("splent_feature_")] = (label, path, version or None)

    findings: list[dict] = []
    for label, path in labeled_paths:
        short = label.split("@", 1)[0].removeprefix("splent_feature_")
        seen: set[tuple[str, str]] = set()
        for key, entries in _written_requires(path).items():
            for entry in entries:
                try:
                    req = parse_requirement(entry)
                except ValueError as e:
                    findings.append(
                        {
                            "severity": "error",
                            "field": "requires",
                            "values": [str(entry)],
                            "features": [label],
                            "message": f"In {short}'s requires.{key}, {e}.",
                        }
                    )
                    continue
                if not req.specifier or (req.name, req.specifier) in seen:
                    continue
                seen.add((req.name, req.specifier))
                target = present.get(req.name)
                if target is None:
                    continue
                target_label, target_path, pinned = target
                if pinned:
                    met = satisfies(req.specifier, pinned)
                    if met is None:
                        findings.append(
                            {
                                "severity": "warning",
                                "field": "requires",
                                "values": [str(req)],
                                "features": [label, target_label],
                                "message": (
                                    f"{short} requires {req}, and the product pins "
                                    f"{req.name} at {pinned}, which is not a "
                                    "version that can be compared."
                                ),
                            }
                        )
                    elif not met:
                        findings.append(
                            {
                                "severity": "error",
                                "field": "requires",
                                "values": [str(req)],
                                "features": [label, target_label],
                                "message": (
                                    f"{short} requires {req}, but the product pins "
                                    f"{req.name} at {pinned}. Pin a release of "
                                    f"{req.name} that satisfies it."
                                ),
                            }
                        )
                    continue
                working = _project_version(target_path)
                met = satisfies(req.specifier, working) if working else None
                if met is False or met is None:
                    found = (
                        f"the working copy of {req.name} is {working}"
                        if working
                        else f"the version of the working copy of {req.name} "
                        "cannot be read"
                    )
                    findings.append(
                        {
                            "severity": "warning",
                            "field": "requires",
                            "values": [str(req)],
                            "features": [label, target_label],
                            "message": (
                                f"{short} requires {req}, and {found} "
                                f"([project].version). Release {req.name} at a "
                                "version that satisfies it before the product "
                                "pins it."
                            ),
                        }
                    )
    return findings


def _environment_only_features(
    product_dir: str, workspace: str, env: str | None, pyproject_path: str | None = None
) -> list[tuple[str, Path]]:
    """The features ``features_<env>`` adds to the base list, resolved."""
    env = context.normalize_env(env)
    if not env:
        return []
    try:
        reader = _product_reader(product_dir, pyproject_path)
        base = set(reader.features)
        extra = [e for e in reader.features_for_env(env) if e not in base]
    except (FileNotFoundError, ValueError):
        return []
    return _resolve_entries(extra, product_dir, workspace)


def run_all_product_check(
    workspace: str,
    product_dir: str,
    env: str | None = None,
    pyproject_path: str | None = None,
) -> list[dict]:
    """Run the full product compatibility check. Returns findings list.

    The collisions are checked between the base features. The version
    floors are checked across the features the product loads in ``env``
    (SPLENT_ENV when None, ``dev`` when that is unset too), base plus
    ``features_dev`` or ``features_prod``, the selection phase 1 checks.
    ``pyproject_path`` names a candidate pyproject to read the features
    from instead of the product's.
    """
    try:
        labeled_paths = _resolve_all_product_features(
            product_dir, workspace, pyproject_path
        )
    except SystemExit:
        return []
    if not labeled_paths:
        return []
    if env is None:
        env = context.resolve_env()
    labeled_contracts = [(lbl, _read_contract(path)) for lbl, path in labeled_paths]
    findings = _analyse_all(labeled_contracts) + version_floor_findings(
        labeled_paths
        + _environment_only_features(product_dir, workspace, env, pyproject_path)
    )
    return sorted(findings, key=lambda f: SEVERITY_ORDER[f["severity"]])


# ─────────────────────────────────────────────────────────────────────────────
# Output
# ─────────────────────────────────────────────────────────────────────────────


def _print_findings(findings: list[dict], min_severity: str) -> None:
    min_level = SEVERITY_ORDER[min_severity.lower()]
    findings = [f for f in findings if SEVERITY_ORDER[f["severity"]] <= min_level]
    findings.sort(key=lambda f: SEVERITY_ORDER[f["severity"]])

    if not findings:
        click.secho("  ✅ Compatible.", fg="green")
        click.echo()
        return

    for finding in findings:
        icon = SEVERITY_ICON[finding["severity"]]
        field = click.style(f"[{finding['field']}]", fg="bright_black")
        click.echo(f"  {icon}  {field}")
        click.echo(f"           {finding['message']}")
        if len(finding.get("features", [])) > 1:
            feats = click.style(", ".join(finding["features"]), fg="bright_black")
            click.echo(f"           Features: {feats}")
        click.echo()

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    infos = [f for f in findings if f["severity"] == "info"]

    parts = []
    if errors:
        parts.append(click.style(f"{len(errors)} error(s)", fg="red", bold=True))
    if warnings:
        parts.append(click.style(f"{len(warnings)} warning(s)", fg="yellow", bold=True))
    if infos:
        parts.append(click.style(f"{len(infos)} info", fg="cyan"))

    click.echo(click.style(f"  {'─' * 70}", fg="bright_black"))
    click.echo("  " + "  •  ".join(parts))
    click.echo()


# ─────────────────────────────────────────────────────────────────────────────
# Command
# ─────────────────────────────────────────────────────────────────────────────


@click.command(
    "feature:compat",
    short_help="Compare two features and report compatibility issues.",
)
@click.argument("feature_ref_a")
@click.argument("feature_ref_b")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
@click.option(
    "--min-severity",
    type=click.Choice(["error", "warning", "info"], case_sensitive=False),
    default="info",
    show_default=True,
)
@context.requires_product
def feature_compat(feature_ref_a, feature_ref_b, as_json, min_severity):
    """
    Compare two features and report potential conflicts.

    \b
    Examples:
      splent feature:compat splent_feature_auth splent_feature_profile
      splent feature:compat splent_feature_auth splent_feature_profile --min-severity error
    """
    workspace = str(context.workspace())

    path_a, _, name_a, ver_a = _resolve_feature(feature_ref_a, workspace)
    path_b, _, name_b, ver_b = _resolve_feature(feature_ref_b, workspace)

    label_a = f"{name_a}@{ver_a}" if ver_a else name_a
    label_b = f"{name_b}@{ver_b}" if ver_b else name_b

    contract_a = _read_contract(path_a)
    contract_b = _read_contract(path_b)

    findings = _analyse_pair(contract_a, contract_b, label_a, label_b)

    if as_json:
        min_level = SEVERITY_ORDER[min_severity.lower()]
        click.echo(
            json.dumps(
                [f for f in findings if SEVERITY_ORDER[f["severity"]] <= min_level],
                indent=2,
            )
        )
        return

    click.echo()
    click.echo(click.style(f"  Compatibility · {label_a}  vs  {label_b}", bold=True))
    click.echo(click.style(f"  {'─' * 70}", fg="bright_black"))

    if contract_a["description"]:
        click.echo(
            f"  {label_a}: {click.style(contract_a['description'], fg='bright_black')}"
        )
    if contract_b["description"]:
        click.echo(
            f"  {label_b}: {click.style(contract_b['description'], fg='bright_black')}"
        )
    click.echo()

    _print_findings(findings, min_severity)


cli_command = feature_compat
