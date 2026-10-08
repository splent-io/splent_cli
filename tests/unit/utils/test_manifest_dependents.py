"""Tests for manifest.get_dependents.

The fixtures reproduce the real layout: an editable feature is linked as
``features/<ns>/<name>``, a pinned one as ``features/<ns>/<name>@<version>``,
and contracts list required features by their short name (``["auth"]``).
"""

from unittest.mock import patch
from pathlib import Path

import pytest

from splent_cli.utils.manifest import get_dependents, set_feature_state

KEY = "splent_io/splent_feature_auth@v1.0.0"
NS = "splent_io"
NAME = "splent_feature_auth"
VER = "v1.0.0"


def _make_product(tmp_path):
    product_path = str(tmp_path / "myapp")
    Path(product_path).mkdir()
    return product_path


def _add_auth_feature(product_path):
    set_feature_state(
        product_path,
        "myapp",
        KEY,
        "declared",
        namespace=NS,
        name=NAME,
        version=VER,
        mode="pinned",
    )


def _make_features_dir(product_path, leaf=f"{NAME}@{VER}"):
    d = Path(product_path) / "features" / NS / leaf
    d.mkdir(parents=True)
    return d


def _add_dependent(
    product_path,
    name,
    *,
    version=None,
    requires=None,
    requires_manual=None,
):
    """Record *name* in the manifest and write its contract behind its link."""
    key = f"{NS}/{name}@{version}" if version else f"{NS}/{name}"
    set_feature_state(
        product_path,
        "myapp",
        key,
        "active",
        namespace=NS,
        name=name,
        version=version,
        mode="pinned" if version else "editable",
    )
    leaf = f"{name}@{version}" if version else name
    d = Path(product_path) / "features" / NS / leaf
    d.mkdir(parents=True)
    lines = ["[tool.splent.contract.requires]"]
    if requires is not None:
        lines.append("features = [" + ", ".join(f'"{r}"' for r in requires) + "]")
    if requires_manual is not None:
        lines.append(
            "features_manual = [" + ", ".join(f'"{r}"' for r in requires_manual) + "]"
        )
    (d / "pyproject.toml").write_text("\n".join(lines) + "\n")
    return d


class TestGetDependentsErrorHandling:
    def test_skips_unreadable_pyproject(self, tmp_path):
        """OSError on a feature pyproject.toml is silently skipped."""
        product_path = _make_product(tmp_path)
        _add_auth_feature(product_path)
        d = _make_features_dir(product_path)
        (d / "pyproject.toml").write_text("[project]\nname = 'auth'\n")

        target = "splent_cli.utils.manifest.tomllib.load"
        with patch(target, side_effect=OSError("perm denied")):
            result = get_dependents(product_path, "some_feature")

        assert result == []

    def test_skips_malformed_toml(self, tmp_path):
        """TOMLDecodeError on a feature pyproject is silently skipped."""
        product_path = _make_product(tmp_path)
        _add_auth_feature(product_path)
        d = _make_features_dir(product_path)
        (d / "pyproject.toml").write_bytes(b"not valid toml ][[[")

        result = get_dependents(product_path, "some_feature")
        assert result == []


class TestGetDependentsRealLayout:
    @pytest.mark.parametrize("version", [None, "v1.0.0"], ids=["editable", "pinned"])
    @pytest.mark.parametrize(
        "requires", [["auth"], ["splent_feature_auth"]], ids=["short", "full"]
    )
    @pytest.mark.parametrize(
        "queried", ["splent_feature_auth", "auth"], ids=["by-package", "by-short"]
    )
    def test_dependent_is_found(self, tmp_path, version, requires, queried):
        product_path = _make_product(tmp_path)
        _add_auth_feature(product_path)
        _add_dependent(
            product_path, "splent_feature_profile", version=version, requires=requires
        )

        assert get_dependents(product_path, queried) == ["splent_feature_profile"]

    @pytest.mark.parametrize("version", [None, "v1.4.0"], ids=["editable", "pinned"])
    def test_features_manual_counts_as_a_requirement(self, tmp_path, version):
        product_path = _make_product(tmp_path)
        _add_auth_feature(product_path)
        _add_dependent(
            product_path,
            "splent_feature_edition_staff",
            version=version,
            requires=[],
            requires_manual=["auth"],
        )

        assert get_dependents(product_path, "splent_feature_auth") == [
            "splent_feature_edition_staff"
        ]

    def test_finds_pinned_and_editable_dependents_together(self, tmp_path):
        product_path = _make_product(tmp_path)
        _add_auth_feature(product_path)
        _add_dependent(
            product_path, "splent_feature_admin", version="v1.4.0", requires=["auth"]
        )
        _add_dependent(product_path, "splent_feature_profile", requires=["auth"])
        _add_dependent(product_path, "splent_feature_notes", requires=["media"])

        result = get_dependents(product_path, "splent_feature_auth")

        assert sorted(result) == ["splent_feature_admin", "splent_feature_profile"]

    def test_the_feature_itself_is_not_its_own_dependent(self, tmp_path):
        product_path = _make_product(tmp_path)
        _add_dependent(product_path, "splent_feature_auth", requires=["auth"])

        assert get_dependents(product_path, "splent_feature_auth") == []

    def test_a_feature_with_no_link_is_skipped(self, tmp_path):
        product_path = _make_product(tmp_path)
        set_feature_state(
            product_path,
            "myapp",
            f"{NS}/splent_feature_profile@v2.0.0",
            "declared",
            namespace=NS,
            name="splent_feature_profile",
            version="v2.0.0",
            mode="pinned",
        )

        assert get_dependents(product_path, "splent_feature_auth") == []
