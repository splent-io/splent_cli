"""What earlier runs of product:upgrade found, so a later run on the same
product does not spend the time to find it again.

Two things are kept:

* what the UI audit finds on a product, the baseline a run compares the
  pages with. The audit takes minutes and a product that has not changed
  shows the same pages;
* the upgrades that failed on a product, alone or on top of the upgrades
  the run kept. The same release on the same product fails the same way.

Each is kept for the product exactly as it was, by a fingerprint of
everything that can change what the tests and the audit see: the product's
pyproject.toml, its src/, tests/ and docker/, the working copy of every
feature it declares without a version, and the code of the framework and
the CLI. A pinned release is never rebuilt, so its name and version say
all there is. When any of that changes, nothing kept is used.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
from pathlib import Path

from splent_cli.services.product_trial import Failures
from splent_cli.utils.cache_utils import cache_dir

FILE = "memory.json"
#: The newest fingerprints kept; older ones are dropped when one is added.
KEEP = 20

_SKIP_DIRS = {
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "node_modules",
    ".git",
}


def _hash_tree(digest, root: Path, label: str) -> None:
    """Every file under *root*, by its path and its bytes, in a fixed order."""
    if not root.is_dir():
        digest.update(f"{label}: none\n".encode())
        return
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for name in sorted(files):
            if name.endswith((".pyc", ".pyo")):
                continue
            path = Path(current, name)
            digest.update(f"{label}/{path.relative_to(root).as_posix()}\n".encode())
            try:
                digest.update(path.read_bytes())
            except OSError:
                digest.update(b"<unreadable>")


from splent_cli.utils import project_toml  # noqa: E402


def _package_dir(module: str) -> Path | None:
    try:
        imported = __import__(module)
    except ImportError:
        return None
    file = getattr(imported, "__file__", None)
    return Path(file).parent if file else None


def fingerprint(product_path: Path, workspace: Path) -> str:
    """What the product's tests and audit depend on, as one hash."""
    from splent_cli.utils.feature_utils import (
        editable_feature_dir,
        parse_feature_entry,
        read_features_from_data,
    )

    digest = hashlib.sha256()
    pyproject = product_path / "pyproject.toml"
    try:
        text = pyproject.read_bytes()
    except OSError:
        text = b""
    digest.update(b"pyproject.toml\n" + text)
    for part in ("src", "tests", "docker"):
        _hash_tree(digest, product_path / part, part)

    # A feature declared without a version loads from its working copy,
    # which changes without the pyproject saying so.
    try:
        data = project_toml.loads(text.decode("utf-8"), product_path)
        entries = sorted(
            set(read_features_from_data(data, "dev"))
            | set(read_features_from_data(data, "prod"))
        )
    except (ValueError, UnicodeDecodeError):
        entries = []
    for entry in entries:
        namespace, name, version = parse_feature_entry(entry)
        if version:
            continue
        copy = editable_feature_dir(workspace, name, namespace)
        if copy:
            _hash_tree(digest, Path(copy) / "src", f"editable {name}")

    for module in ("splent_framework", "splent_cli"):
        found = _package_dir(module)
        if found:
            _hash_tree(digest, found, module)
    return digest.hexdigest()


def item_key(item) -> str:
    """One upgrade, ``namespace/name@version``: a release, which never changes."""
    return f"{item.feature.ns_fs}/{item.feature.name}@{item.target}"


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


class Memory:
    """The memory of one product, in .splent_cache/upgrade/<product>/memory.json."""

    def __init__(self, path: Path):
        self.path = path
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.data = data if isinstance(data, dict) else {}

    @classmethod
    def for_product(cls, workspace: Path, folder: str) -> "Memory":
        """The memory every run on the product checked out in *folder* shares."""
        return cls(cache_dir(workspace, "upgrade", folder, FILE))

    def _entry(self, fp: str, create: bool = False) -> dict | None:
        products = self.data.get("products")
        if not isinstance(products, dict):
            if not create:
                return None
            products = self.data["products"] = {}
        entry = products.get(fp)
        if not isinstance(entry, dict):
            if not create:
                return None
            entry = products[fp] = {}
        if create:
            entry["used"] = _now()
        return entry

    # ── the look of the pages ────────────────────────────────────────

    def audit(self, fp: str) -> tuple[Failures, dict] | None:
        """What the UI audit found on the product *fp*, and when."""
        entry = self._entry(fp) or {}
        seen = entry.get("audit")
        if not isinstance(seen, dict):
            return None
        findings = frozenset(tuple(f) for f in seen.get("findings", []) if len(f) == 3)
        return Failures(audit=findings), seen

    def remember_audit(self, fp: str, found: Failures, log) -> None:
        """Only an audit that measured every page and named everything it
        found is worth keeping."""
        if found.unexplained or found.unmeasured:
            return
        self._entry(fp, create=True)["audit"] = {
            "findings": sorted(list(f) for f in found.audit),
            "when": _now(),
            "log": str(log or ""),
        }

    # ── the upgrades that failed ─────────────────────────────────────

    def failure(self, fp: str, item) -> dict | None:
        """How the upgrade *item* failed on the product *fp*, if it did."""
        entry = self._entry(fp) or {}
        found = entry.get("failed", {}).get(item_key(item))
        return found if isinstance(found, dict) else None

    def remember_failure(self, fp: str, item, what: str, log) -> None:
        self._entry(fp, create=True).setdefault("failed", {})[item_key(item)] = {
            "what": what,
            "when": _now(),
            "log": str(log or ""),
        }

    def save(self) -> None:
        products = self.data.get("products", {})
        if len(products) > KEEP:
            newest = sorted(
                products, key=lambda fp: products[fp].get("used", ""), reverse=True
            )
            self.data["products"] = {fp: products[fp] for fp in newest[:KEEP]}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8"
        )
        tmp.replace(self.path)
