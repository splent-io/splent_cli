"""
product:frontend-audit — what the product's bundles ship, audited as one set.

Each feature with frontend/ audits its own lock when it is released (npm
audit, services/frontend.py), but a bundle is immutable: an advisory
published later reaches the product only through a new release of every
feature that ships the package. This audits the union of what the bundles
ship, as docker/frontend.lock.json records it (product:build writes it),
against npm's advisory database, and names the features to release again.

npm audit needs a lock it could install, and the product has none, so the
packages go straight to the registry's bulk advisory endpoint, the one npm
audit asks, and each advisory is matched against the shipped version here.
A critical advisory fails, as it fails a feature's release; a high one is
said; an audit that cannot reach the registry fails too. --sbom writes the
CycloneDX SBOM of the whole: the product, each feature and what each one
ships, with what the features vendor outside npm when their snapshot is at
hand.
"""

import datetime
import json
import os
import uuid

import click

from splent_cli.services import compose, context, frontend
from splent_cli.utils.frontend_check import LOCK_FILE, read_lock
from splent_cli.utils.npm_semver import satisfies
from splent_cli.utils.command_loader import old_name

DEFAULT_REGISTRY = "https://registry.npmjs.org"
ADVISORIES = "/-/npm/v1/security/advisories/bulk"
REQUEST_TIMEOUT = 30
BLOCKING = ("critical",)
WARNING = ("high",)


def shipped(lock: dict) -> dict[str, dict[str, list[str]]]:
    """``{package: {version: [features]}}`` of what the bundles in LOCK ship."""
    found: dict[str, dict[str, list[str]]] = {}
    for name, feature in sorted((lock.get("features") or {}).items()):
        short = name.removeprefix("splent_feature_")
        for package, described in (feature.get("bundled") or {}).items():
            for one in str(described).split(", "):
                version = one.partition(" ")[0]
                found.setdefault(package, {}).setdefault(version, []).append(short)
    return found


def registry() -> str:
    """The npm registry, as npm's own setting names it."""
    return (os.getenv("NPM_CONFIG_REGISTRY") or DEFAULT_REGISTRY).rstrip("/")


def advisories(packages: dict) -> dict:
    """The registry's advisories for PACKAGES, ``{package: [advisory]}``.
    Raises click.ClickException when the registry cannot be asked."""
    import requests

    body = {name: sorted(versions) for name, versions in packages.items()}
    try:
        response = requests.post(
            registry() + ADVISORIES, json=body, timeout=REQUEST_TIMEOUT
        )
    except requests.RequestException as e:
        raise click.ClickException(f"The npm registry could not be asked: {e}")
    if response.status_code != 200:
        raise click.ClickException(
            f"The npm registry answered {response.status_code} to the audit."
        )
    try:
        return response.json()
    except ValueError:
        raise click.ClickException("The npm registry's answer is not JSON.")


def findings(packages: dict, found: dict) -> list[dict]:
    """Each advisory of FOUND that covers a version PACKAGES ships, with the
    features that ship it, most severe first."""
    order = {"critical": 0, "high": 1, "moderate": 2, "low": 3, "info": 4}
    result = []
    for name, versions in packages.items():
        for advisory in found.get(name) or []:
            vulnerable = advisory.get("vulnerable_versions") or "*"
            for version, features in sorted(versions.items()):
                try:
                    covered = satisfies(version, vulnerable)
                except ValueError:
                    covered = True
                if covered:
                    result.append(
                        {
                            "package": name,
                            "version": version,
                            "features": features,
                            "severity": advisory.get("severity") or "unknown",
                            "title": advisory.get("title") or "",
                            "url": advisory.get("url") or "",
                        }
                    )
    return sorted(
        result, key=lambda f: (order.get(f["severity"], 5), f["package"], f["version"])
    )


def sbom(lock: dict, workspace: str, product: str, version: str) -> dict:
    """The CycloneDX 1.5 SBOM of the product's bundles: a component for the
    product, one for each feature and one for each package a bundle ships,
    each feature depending on what it ships."""
    from splent_cli.utils.running_version import cli_version

    components: dict[str, dict] = {}
    dependencies: list[dict] = []
    for name, feature in sorted((lock.get("features") or {}).items()):
        distribution = feature.get("distribution") or name
        ref = f"pkg:pypi/{distribution}@{feature.get('version') or 'editable'}"
        components[ref] = {
            "type": "library",
            "bom-ref": ref,
            "name": distribution,
            "version": feature.get("version") or "editable",
            "purl": ref,
            "properties": [
                {
                    "name": "splent:manifest_sha256",
                    "value": feature.get("manifest_sha256"),
                }
            ],
        }
        depends = []
        for package, described in sorted((feature.get("bundled") or {}).items()):
            for one in str(described).split(", "):
                version_, _, license_ = one.partition(" ")
                purl = frontend._purl(package, version_)
                depends.append(purl)
                components.setdefault(
                    purl,
                    {
                        "type": "library",
                        "bom-ref": purl,
                        "name": package,
                        "version": version_,
                        "purl": purl,
                        "licenses": frontend._cyclonedx_licenses(
                            None if license_ in ("", "UNKNOWN") else license_
                        ),
                    },
                )
        for vendored in _vendored(workspace, feature, name):
            depends.append(vendored["bom-ref"])
            components.setdefault(vendored["bom-ref"], vendored)
        dependencies.append({"ref": ref, "dependsOn": sorted(set(depends))})
    product_ref = f"pkg:generic/{product}@{version}"
    dependencies.insert(
        0, {"ref": product_ref, "dependsOn": [d["ref"] for d in dependencies]}
    )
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
                "type": "application",
                "bom-ref": product_ref,
                "name": product,
                "version": version,
            },
        },
        "components": list(components.values()),
        "dependencies": dependencies,
    }


def _vendored(workspace: str, feature: dict, name: str) -> list[dict]:
    """The components a feature's release SBOM lists as vendored (files of
    a third party that come from no npm package), when its copy is here."""
    entry = f"{feature.get('namespace') or 'splent_io'}/{name}"
    if feature.get("version"):
        entry += f"@v{feature['version']}"
    root = compose.feature_dir(workspace, entry)
    assets = frontend.assets_dir(root, feature.get("namespace") or "splent_io", name)
    try:
        document = json.loads((assets / "meta" / "sbom.cdx.json").read_text())
    except (OSError, ValueError):
        return []
    return [
        component
        for component in document.get("components") or []
        if {"name": "splent:origin", "value": "vendored"}
        in (component.get("properties") or [])
    ]


@click.command(
    "product:frontend-audit",
    short_help="Audit what the product's bundles ship against npm's advisories.",
)
@click.option(
    "--sbom",
    "sbom_path",
    default=None,
    type=click.Path(dir_okay=False, writable=True),
    help="Also write the CycloneDX SBOM of the product's bundles to this file.",
)
def product_frontend_audit(sbom_path):
    """
    Audit the packages the product's bundles ship, as one set.

    \b
    Reads docker/frontend.lock.json, which product:build writes, and asks
    npm's registry for the advisories of every package any bundle ships.
    Each one that covers a shipped version is listed with the features
    that ship it, which a fix reaches only through a new release of each.
    A critical advisory fails, a high one is said, the rest are counted.
    An audit that cannot reach the registry fails too.

    \b
    --sbom writes the CycloneDX SBOM of the whole: the product, each
    feature and what it ships.

    \b
    Examples:
      splent product:frontend-audit
      splent product:frontend-audit --sbom frontend.sbom.cdx.json
    """
    product = context.require_app()
    workspace = str(context.workspace())
    product_dir = os.path.join(workspace, product)
    lock = read_lock(product_dir)
    if lock is None:
        raise click.ClickException(
            f"{product} has no docker/{LOCK_FILE}. Run splent product:build, which "
            "writes it."
        )

    packages = shipped(lock)
    count = sum(len(versions) for versions in packages.values())
    click.echo()
    click.echo(
        click.style(f"  Auditing what the bundles of {product} ship...", bold=True)
    )
    click.echo()

    if sbom_path:
        document = sbom(lock, workspace, product, _product_version(product_dir))
        with open(sbom_path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(document, indent=2) + "\n")
        click.secho(
            f"     ℹ️  SBOM of {len(document['components'])} component(s) written to "
            f"{sbom_path}",
            fg="bright_black",
        )

    failed = False
    if packages:
        found = findings(packages, advisories(packages))
        for item in found:
            line = (
                f"{item['package']} {item['version']} ({item['severity']}): "
                f"{item['title']} {item['url']}".rstrip()
                + f". Shipped by {', '.join(item['features'])}, to release again "
                "with a fixed version."
            )
            if item["severity"] in BLOCKING:
                click.secho(f"     ❌ {line}", fg="red")
                failed = True
            elif item["severity"] in WARNING:
                click.secho(f"     ⚠️  {line}", fg="yellow")
        rest = [f for f in found if f["severity"] not in BLOCKING + WARNING]
        if rest:
            click.secho(
                f"     ℹ️  {len(rest)} advisory(ies) of lower severity, which do not "
                "fail the audit",
                fg="bright_black",
            )
        if not found:
            click.secho(
                f"     ✅ No advisory covers the {count} package version(s) the "
                f"bundles of {len(lock.get('features') or {})} feature(s) ship",
                fg="green",
            )
    else:
        click.secho(
            "     ✅ No bundle of this product ships an npm package", fg="green"
        )

    click.echo()
    if failed:
        click.secho(
            "  ❌ A bundle ships a package with a critical advisory.",
            fg="red",
            bold=True,
        )
        click.echo()
        raise SystemExit(1)


def _product_version(product_dir: str) -> str:
    import tomllib

    try:
        with open(os.path.join(product_dir, "pyproject.toml"), "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return "unknown"
    return str(data.get("project", {}).get("version") or "unknown")


cli_commands = [
    product_frontend_audit,
    old_name("product:frontend:audit", product_frontend_audit),
]
