"""What a workspace holds, at a glance: workspace:status.

Built from :mod:`splent_cli.utils.workspace_entities`, so every folder is
what its content says it is, never what its name suggests. For each feature
it tells which products use it and how: from its checkout at the workspace
root (editable) or at a released version (pinned).
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from splent_cli.utils import workspace_entities as entities
from splent_cli.utils.feature_utils import (
    FEATURE_LIST_KEYS,
    normalize_namespace,
    parse_feature_entry,
    read_feature_list,
)
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.proc import run


@dataclass
class Use:
    """How one product declares one feature."""

    product: str  # the product's folder
    version: str | None  # None: editable, the checkout at the root
    lists: list[str] = field(default_factory=list)  # features, features_dev...

    @property
    def editable(self) -> bool:
        return self.version is None


@dataclass
class Git:
    branch: str | None = None  # None: detached or not a repository
    dirty: bool = False
    repository: bool = True


@dataclass
class ProductRow:
    folder: str
    name: str
    version: str
    features: int
    editable: int
    spl: str | None
    selected: bool
    git: Git | None = None


@dataclass
class FeatureRow:
    name: str
    namespace: str
    folder: str | None  # None: not checked out at the root
    version: str | None
    uses: list[Use] = field(default_factory=list)
    git: Git | None = None

    @property
    def short(self) -> str:
        return self.name.removeprefix("splent_feature_")


@dataclass
class Status:
    root: str
    selected: str | None
    products: list[ProductRow] = field(default_factory=list)
    features: list[FeatureRow] = field(default_factory=list)
    spls: list[dict] = field(default_factory=list)
    toolchain: list[dict] = field(default_factory=list)
    other: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        for row, out in zip(self.features, data["features"]):
            for use in out["uses"]:
                use["editable"] = use["version"] is None
            out["short"] = row.short
        return data


def git_state(path: Path) -> Git:
    """The branch and whether tracked files changed, without a fetch."""
    if not (path / ".git").exists():
        return Git(repository=False)
    result = run(
        ["git", "-C", str(path), "status", "--porcelain", "--branch"],
        check=False,
        capture=True,
        timeout=20,
    )
    if result.returncode != 0:
        return Git(repository=False)
    lines = (result.stdout or "").splitlines()
    head = lines[0][3:] if lines and lines[0].startswith("## ") else ""
    branch = head.split("...", 1)[0].strip()
    if not branch or branch.startswith("HEAD") or "no branch" in branch:
        branch = None
    dirty = any(line and not line.startswith(("##", "??")) for line in lines)
    return Git(branch=branch, dirty=dirty)


def _declared(product: entities.Product) -> list[tuple[str, str, str | None, str]]:
    """``(namespace, name, version, list key)`` for every declaration."""
    try:
        data = load_toml(product.path / "pyproject.toml", what="pyproject.toml")
    except (SystemExit, Exception):
        return []
    found = []
    for key in FEATURE_LIST_KEYS:
        for entry in read_feature_list(data, key):
            ns, name, version = parse_feature_entry(entry)
            found.append((normalize_namespace(ns or ""), name, version, key))
    return found


def _spl_of(product: entities.Product) -> str | None:
    try:
        data = load_toml(product.path / "pyproject.toml", what="pyproject.toml")
    except (SystemExit, Exception):
        return None
    spl = ((data.get("tool") or {}).get("splent") or {}).get("spl")
    return spl if isinstance(spl, str) else None


def collect(
    workspace: str | os.PathLike, selected: str | None, *, with_git: bool = True
) -> Status:
    scanned = entities.scan(workspace)
    status = Status(str(scanned.root), selected)

    features: dict[tuple[str, str], FeatureRow] = {}
    for feature in scanned.features:
        key = (normalize_namespace(feature.namespace), feature.name)
        features[key] = FeatureRow(
            feature.name,
            feature.namespace,
            feature.folder,
            feature.version if feature.version != "?" else None,
            git=git_state(feature.path) if with_git else None,
        )

    for product in sorted(scanned.products, key=lambda p: p.folder.lower()):
        declared = _declared(product)
        uses: dict[tuple[str, str], Use] = {}
        for ns, name, version, key in declared:
            use = uses.setdefault((ns, name), Use(product.folder, version))
            use.lists.append(key)
        for (ns, name), use in uses.items():
            row = features.get((ns, name))
            if row is None:
                row = features[(ns, name)] = FeatureRow(name, ns, None, None)
            row.uses.append(use)
        status.products.append(
            ProductRow(
                product.folder,
                product.name,
                product.version,
                features=len(uses),
                editable=sum(1 for u in uses.values() if u.editable),
                spl=_spl_of(product),
                selected=product.folder == selected,
                git=git_state(product.path) if with_git else None,
            )
        )

    status.features = sorted(
        features.values(), key=lambda f: (f.folder is None, f.short, f.namespace)
    )
    status.spls = [
        {"folder": line.folder, "name": line.name}
        for line in sorted(scanned.spls, key=lambda s: s.name)
    ]
    status.toolchain = [
        {"folder": e.folder, "name": e.name} for e in scanned.of(entities.TOOLCHAIN)
    ]
    status.other = [e.folder for e in scanned.of(entities.OTHER)]
    return status
