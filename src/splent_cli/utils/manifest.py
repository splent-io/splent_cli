"""
Product feature manifest, splent.manifest.json

Tracks the known lifecycle state of every feature attached to a product.
Updated automatically by CLI commands (feature:add, feature:attach,
feature:remove, feature:detach) and optionally by startup scripts.

State machine
─────────────

    (absent)
       │  feature:create / feature:clone / feature:fork
       ▼
    [cached]
       │  feature:add / feature:attach
       ▼
  [declared]  ◄──── feature:remove / feature:detach
       │  pip install / product:sync
       ▼
  [installed]  ◄──── db:rollback
       │  db:upgrade / db:migrate
       ▼
  [migrated]
       │  Flask startup (FeatureManager.register_features)
       ▼
    [active]

Optional:
  [active] → [disabled]   (feature disabled at runtime but not removed)
  [disabled] → [active]   (re-enabled)
"""

import json
import tomllib
import os
from datetime import datetime, timezone
from pathlib import Path

import click

from splent_cli.utils.feature_requirements import requirement_name
from splent_cli.utils.feature_utils import normalize_namespace, parse_feature_entry
from splent_cli.utils.io_utils import atomic_write, load_json
from splent_cli.utils import project_toml
from splent_cli.utils.refs import short_name

MANIFEST_FILENAME = "splent.manifest.json"
SCHEMA_VERSION = "1"

# Ordered list of states for progress display
STATES = ["declared", "installed", "migrated", "active"]
VALID_STATES = {"declared", "installed", "migrated", "active", "disabled"}

STATE_COLORS = {
    "declared": "yellow",
    "installed": "bright_cyan",
    "migrated": "blue",
    "active": "green",
    "disabled": "bright_black",
}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _path(product_path: str) -> Path:
    return Path(product_path) / MANIFEST_FILENAME


def _load(product_path: str) -> dict:
    p = _path(product_path)
    if not p.exists():
        return {"schema_version": SCHEMA_VERSION, "features": {}}
    # A corrupt/truncated manifest must not crash every manifest-touching
    # command with a raw JSONDecodeError. load_json raises a clear
    # ClickException naming the file; abort cleanly so the user can repair or
    # delete it (resetting silently would erase feature tracking state).
    data = load_json(p, what=MANIFEST_FILENAME)
    if not isinstance(data, dict):
        raise click.ClickException(
            f"{MANIFEST_FILENAME} is malformed (expected an object) at: {p}"
        )
    if not isinstance(data.get("features"), dict):
        data["features"] = {}
    return data


def _save(product_path: str, product_name: str, data: dict) -> None:
    data["product"] = product_name
    data["schema_version"] = SCHEMA_VERSION
    data["updated_at"] = _now()
    # Atomic: a full disk or a Ctrl-C mid-write must not leave a truncated
    # manifest that every lifecycle command then refuses to read.
    atomic_write(_path(product_path), json.dumps(data, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def feature_key(namespace: str, name: str, version: str | None = None) -> str:
    """Build the canonical manifest key for a feature."""
    ns = normalize_namespace(namespace)
    return f"{ns}/{name}@{version}" if version else f"{ns}/{name}"


def set_feature_state(
    product_path: str,
    product_name: str,
    key: str,
    state: str,
    *,
    namespace: str,
    name: str,
    version: str | None = None,
    mode: str = "editable",
) -> None:
    """
    Insert or update a feature entry in splent.manifest.json.
    Timestamps for previous states are preserved across transitions.
    """
    if state not in VALID_STATES:
        raise ValueError(f"Unknown state '{state}'. Must be one of: {VALID_STATES}")

    data = _load(product_path)
    now = _now()
    existing = data["features"].get(key, {})

    entry: dict = {
        "namespace": normalize_namespace(namespace),
        "name": name,
        "version": version,
        "mode": mode,
        "state": state,
        "declared_at": existing.get("declared_at", now),
        "installed_at": existing.get("installed_at"),
        "migrated_at": existing.get("migrated_at"),
        "updated_at": now,
    }

    if state == "installed":
        entry["installed_at"] = existing.get("installed_at") or now
    elif state == "migrated":
        entry["installed_at"] = existing.get("installed_at") or now
        entry["migrated_at"] = existing.get("migrated_at") or now
    elif state == "active":
        entry["installed_at"] = existing.get("installed_at") or now
        entry["migrated_at"] = existing.get("migrated_at")

    data["features"][key] = entry
    _save(product_path, product_name, data)


def remove_feature(product_path: str, product_name: str, key: str) -> None:
    """Remove a feature entry from splent.manifest.json."""
    data = _load(product_path)
    data["features"].pop(key, None)
    _save(product_path, product_name, data)


def read_manifest(product_path: str) -> dict:
    """Return the full manifest dict (empty scaffold if file does not exist)."""
    return _load(product_path)


def manifest_exists(product_path: str) -> bool:
    return _path(product_path).exists()


def _short_feature_name(name: str) -> str:
    """``splent_feature_auth``, ``splent-io/splent_feature_auth@v1`` and
    ``auth`` all name the same feature: ``auth``."""
    return short_name(parse_feature_entry(name.strip())[1])


def get_dependents(product_path: str, feature_name: str) -> list[str]:
    """
    Return the names of features currently installed in this product that
    declare `feature_name` in their [tool.splent.contract.requires].features
    (or features_manual).

    Uses the manifest to discover installed features and their namespaces,
    then reads each feature's pyproject.toml via the symlink in features/,
    which is ``<name>@<version>`` for a pinned feature and ``<name>`` for an
    editable one. Contracts list requirements by short name (``"auth"``), and
    callers pass the package name (``splent_feature_auth``), so both sides
    are compared by their short name. The dependents' package names are
    returned.
    """
    manifest = _load(product_path)
    features_dir = os.path.join(product_path, "features")
    target = _short_feature_name(feature_name)
    dependents: list[str] = []

    for entry in manifest.get("features", {}).values():
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or ""
        if not isinstance(name, str) or not name:
            continue
        if _short_feature_name(name) == target or name in dependents:
            continue

        namespace = normalize_namespace(entry.get("namespace") or "")
        version = entry.get("version")
        leaves = [f"{name}@{version}", name] if version else [name]
        pyproject_path = next(
            (
                path
                for path in (
                    os.path.join(features_dir, namespace, leaf, "pyproject.toml")
                    for leaf in leaves
                )
                if os.path.exists(path)
            ),
            None,
        )
        if pyproject_path is None:
            continue

        try:
            with open(pyproject_path, "rb") as f:
                data = project_toml.load(f)
            requires = (
                data.get("tool", {})
                .get("splent", {})
                .get("contract", {})
                .get("requires", {})
            )
            declared = []
            for key in ("features", "features_manual"):
                value = requires.get(key, []) if isinstance(requires, dict) else []
                if isinstance(value, list):
                    declared.extend(r for r in value if isinstance(r, str))
            # An entry may carry a version specifier ("auth>=1.20.0").
            if any(
                _short_feature_name(requirement_name(r)) == target for r in declared
            ):
                dependents.append(name)
        except (tomllib.TOMLDecodeError, OSError):
            continue

    return dependents


def get_feature_state(product_path: str, key: str) -> str | None:
    """Return the current state of a feature from the manifest, or None if not tracked."""
    data = _load(product_path)
    entry = data.get("features", {}).get(key)
    return entry.get("state") if entry else None


def cleanup_stale_entries(
    product_path: str, product_name: str, active_keys: set[str]
) -> int:
    """Remove manifest entries whose keys are not in active_keys.

    Returns the number of entries removed.
    """
    data = _load(product_path)
    features = data.get("features", {})
    stale = [k for k in features if k not in active_keys]
    for k in stale:
        del features[k]
    if stale:
        _save(product_path, product_name, data)
    return len(stale)
