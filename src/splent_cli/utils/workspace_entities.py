"""What each folder of a workspace is, read from what it holds.

A folder's name says nothing. A repository called ``hub`` holds the
product ``hub_app``; one called ``OFELIA`` may hold a feature whose
package is ``ofelia``. So nothing here looks at a folder's name:

* a **feature** has a ``pyproject.toml`` with ``[tool.splent.contract]``. Its
  name is its package, the one directory under ``src/<namespace>/`` (the
  one matching ``[project].name`` when there are several), because that is
  what Python imports and what a product's ``namespace/name@version`` means;
* a **product** has a ``pyproject.toml`` whose ``[tool.splent]`` lists
  ``features`` or names an ``spl``. Its name is ``[project].name``;
* a **product line** (SPL) working copy has a ``metadata.toml`` with an
  ``[spl]`` table. Its name is ``[spl].name``;
* the **toolchain** is the framework and the CLI, by ``[project].name``.

Docker has its own rules for names: images and Compose projects take lower
case letters, digits, ``_``, ``-`` and ``.`` only. :func:`docker_name` turns
any product name into one, so a product called ``POPEYE`` runs as
``popeye``; a name that already follows the rules is kept as it is.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from splent_cli.utils import project_toml
from splent_cli.utils.refs import short_name

FEATURE = "feature"
PRODUCT = "product"
SPL = "spl"
TOOLCHAIN = "toolchain"
OTHER = "other"
KINDS = (TOOLCHAIN, FEATURE, SPL, PRODUCT, OTHER)

TOOLCHAIN_PROJECTS = frozenset({"splent_cli", "splent_framework"})

_DOCKER_BAD = re.compile(r"[^a-z0-9_.-]+")


def docker_name(name: str) -> str:
    """*name* as Docker accepts it for an image or a Compose project."""
    slug = _DOCKER_BAD.sub("_", name.strip().lower()).strip("_.-")
    return slug or "splent"


def _toml(path: Path) -> dict | None:
    try:
        with open(path, "rb") as f:
            return project_toml.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name).lower()


@dataclass(frozen=True)
class Product:
    folder: str
    path: Path
    #: ``[project].name``: the product's package and what SPLENT_APP holds.
    name: str
    version: str = "?"

    @property
    def docker(self) -> str:
        """The product's name as Docker takes it."""
        return docker_name(self.name)


@dataclass(frozen=True)
class Feature:
    folder: str
    path: Path
    namespace: str
    #: The package under ``src/<namespace>/``, what product entries name.
    name: str
    version: str = "?"

    @property
    def short(self) -> str:
        return short_name(self.name)


@dataclass(frozen=True)
class ProductLine:
    folder: str
    path: Path
    name: str


@dataclass(frozen=True)
class Entity:
    folder: str
    path: Path
    kind: str
    name: str
    product: Product | None = None
    feature: Feature | None = None
    spl: ProductLine | None = None


def _feature_package(path: Path, project_name: str | None) -> tuple[str, str] | None:
    """``(namespace, package)`` of the feature checked out at *path*."""
    src = path / "src"
    if not src.is_dir():
        return None
    candidates: list[tuple[str, str]] = []
    for ns in sorted(os.listdir(src)):
        ns_dir = src / ns
        if ns.startswith(("_", ".")) or "." in ns or not ns_dir.is_dir():
            continue
        for pkg in sorted(os.listdir(ns_dir)):
            pkg_dir = ns_dir / pkg
            if pkg.startswith(("_", ".")) or "." in pkg or not pkg_dir.is_dir():
                continue
            candidates.append((ns, pkg))
    if not candidates:
        return None
    # A package with an __init__.py goes before a bare folder.
    candidates.sort(key=lambda c: not (src / c[0] / c[1] / "__init__.py").is_file())
    if project_name:
        wanted = _canonical(project_name)
        for ns, pkg in candidates:
            if _canonical(pkg) == wanted:
                return ns, pkg
    return candidates[0]


def is_product_data(data: dict) -> bool:
    splent = (data.get("tool") or {}).get("splent")
    return isinstance(splent, dict) and ("features" in splent or "spl" in splent)


def is_feature_data(data: dict) -> bool:
    splent = (data.get("tool") or {}).get("splent")
    return isinstance(splent, dict) and isinstance(splent.get("contract"), dict)


def entity_at(path: str | os.PathLike) -> Entity:
    """What the folder at *path* is."""
    path = Path(path)
    folder = path.name
    data = _toml(path / "pyproject.toml")
    if data is not None:
        project = data.get("project") or {}
        project_name = project.get("name") if isinstance(project, dict) else None
        version = str(project.get("version") or "?") if project_name else "?"
        if is_feature_data(data):
            found = _feature_package(path, project_name)
            if found:
                ns, pkg = found
                feature = Feature(folder, path, ns, pkg, version)
                return Entity(folder, path, FEATURE, pkg, feature=feature)
        if is_product_data(data):
            product = Product(folder, path, project_name or folder, version)
            return Entity(folder, path, PRODUCT, product.name, product=product)
        if project_name in TOOLCHAIN_PROJECTS:
            return Entity(folder, path, TOOLCHAIN, project_name)
    meta = _toml(path / "metadata.toml")
    if meta is not None and isinstance(meta.get("spl"), dict):
        name = meta["spl"].get("name") or folder
        line = ProductLine(folder, path, str(name))
        return Entity(folder, path, SPL, line.name, spl=line)
    return Entity(folder, path, OTHER, folder)


@dataclass
class Workspace:
    root: Path
    entities: list[Entity] = field(default_factory=list)

    def of(self, kind: str) -> list[Entity]:
        return [e for e in self.entities if e.kind == kind]

    @property
    def products(self) -> list[Product]:
        return [e.product for e in self.entities if e.product]

    @property
    def features(self) -> list[Feature]:
        return [e.feature for e in self.entities if e.feature]

    @property
    def spls(self) -> list[ProductLine]:
        return [e.spl for e in self.entities if e.spl]


def scan(workspace: str | os.PathLike) -> Workspace:
    """Every folder at the workspace root, hidden ones left out."""
    root = Path(workspace)
    found = Workspace(root)
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return found
    for name in names:
        path = root / name
        if name.startswith(".") or not path.is_dir():
            continue
        found.entities.append(entity_at(path))
    return found


def product_at(path: str | os.PathLike) -> Product | None:
    return entity_at(path).product


def package_of(product_dir: str | os.PathLike) -> str:
    """The package of the product checked out at *product_dir*: the folder
    under ``src/`` that Python imports, its ``[project].name``.

    The folder's own name when it holds no product, so a caller can still
    report what it looked for.
    """
    product = product_at(product_dir)
    return product.name if product else os.path.basename(os.path.normpath(product_dir))


def find_product(workspace: str | os.PathLike, ref: str) -> Product | None:
    """The product whose folder, or else whose name, is *ref*."""
    if not ref or "/" in ref or "\\" in ref or ref in (".", ".."):
        return None
    direct = product_at(Path(workspace) / ref)
    if direct:
        return direct
    for product in scan(workspace).products:
        if product.name == ref:
            return product
    return None


def editable_features(workspace: str | os.PathLike) -> list[Feature]:
    """The features checked out at the workspace root, sorted by name."""
    return sorted(scan(workspace).features, key=lambda f: (f.name, f.folder))
