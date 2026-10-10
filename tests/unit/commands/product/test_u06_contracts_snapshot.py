"""product:build writes <product>/splent.contracts.json (FW-5).

A production image ships the features as pip-installed packages without
their pyproject.toml, so the framework reads each feature's
[tool.splent.refinement] and [tool.splent.contract.extensible] from this
snapshot instead. The shape is the framework's format 1, checked here
against splent_framework itself.
"""

import json

from click.testing import CliRunner
from flask import Flask

from splent_framework.managers.feature_manager import (
    CONTRACTS_FORMAT,
    CONTRACTS_SNAPSHOT,
    FeatureManager,
)
from splent_framework.managers.feature_loader import FeatureEntryParser

from splent_cli.commands.product.product_build import product_build
from tests.conftest import link_pinned_feature

APP = "test_app"


def _cached_feature(ws, name, version, body=""):
    """A pinned feature as product:resolve leaves it in the cache."""
    root = ws / ".splent_cache" / "features" / "splent_io" / f"{name}@{version}"
    root.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{version.lstrip("v")}"\n' + body
    )
    link_pinned_feature(ws, APP, f"{name}@{version}")
    return root


def _product(ws, features, features_prod=()):
    listed = ", ".join(f'"{f}"' for f in features)
    prod = ", ".join(f'"{f}"' for f in features_prod)
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [{listed}]\nfeatures_prod = [{prod}]\n"
    )


BASE_BODY = """
[tool.splent.contract.extensible]
services = ["AuthService"]
templates = ["auth/login.html"]
models = ["User"]
hooks = []
routes = true
"""

REFINER_BODY = """
[tool.splent.refinement]
refines = "splent_feature_auth"

[[tool.splent.refinement.overrides.templates]]
target = "auth/login.html"
replacement = "auth_ext/login.html"
"""


def _build(ws):
    result = CliRunner(mix_stderr=False).invoke(
        product_build, ["--skip-preflight", "--no-image"]
    )
    assert result.exit_code == 0, result.output + result.stderr
    return json.loads((ws / APP / CONTRACTS_SNAPSHOT).read_text())


def test_snapshot_has_the_framework_format(product_workspace):
    ws = product_workspace
    _cached_feature(ws, "splent_feature_auth", "v1.2.0", BASE_BODY)
    _cached_feature(ws, "splent_feature_auth_ext", "v0.3.0", REFINER_BODY)
    _cached_feature(ws, "splent_feature_admin", "v2.0.0")
    _product(
        ws,
        [
            "splent-io/splent_feature_auth@v1.2.0",
            "splent-io/splent_feature_admin@v2.0.0",
        ],
        ["splent-io/splent_feature_auth_ext@v0.3.0"],
    )

    snapshot = _build(ws)

    assert snapshot == {
        "format": CONTRACTS_FORMAT,
        "features": {
            "splent_feature_auth": {
                "entry": "splent_io/splent_feature_auth@v1.2.0",
                "extensible": {
                    "services": ["AuthService"],
                    "templates": ["auth/login.html"],
                    "models": ["User"],
                    "hooks": [],
                    "routes": True,
                },
            },
            # A feature that declares neither is still listed, so the
            # framework knows it was looked at.
            "splent_feature_admin": {
                "entry": "splent_io/splent_feature_admin@v2.0.0",
            },
            "splent_feature_auth_ext": {
                "entry": "splent_io/splent_feature_auth_ext@v0.3.0",
                "refinement": {
                    "refines": "splent_feature_auth",
                    "overrides": {
                        "templates": [
                            {
                                "target": "auth/login.html",
                                "replacement": "auth_ext/login.html",
                            }
                        ]
                    },
                },
            },
        },
    }


def test_framework_reads_the_snapshot_strictly(product_workspace):
    """The framework, in strict mode, accepts the file and finds each feature
    with its version, as it does in a built image with no feature sources."""
    ws = product_workspace
    _cached_feature(ws, "splent_feature_auth", "v1.2.0", BASE_BODY)
    _cached_feature(ws, "splent_feature_auth_ext", "v0.3.0", REFINER_BODY)
    _product(
        ws,
        [
            "splent-io/splent_feature_auth@v1.2.0",
            "splent-io/splent_feature_auth_ext@v0.3.0",
        ],
    )
    _build(ws)

    manager = FeatureManager(Flask(__name__), strict=True)
    snapshot = manager._read_contracts_snapshot(str(ws / APP))
    parser = FeatureEntryParser()
    no_links = str(ws / APP / "no_features_here")
    for entry in (
        "splent-io/splent_feature_auth@v1.2.0",
        "splent-io/splent_feature_auth_ext@v0.3.0",
    ):
        ref = parser.parse(entry)
        contract = manager._read_feature_contract(no_links, ref, snapshot)
        assert contract is not None, entry
        assert parser.parse(snapshot[ref.name]["entry"]).version == ref.version
    ext, refinement = manager._read_feature_contract(
        no_links, parser.parse("splent-io/splent_feature_auth_ext@v0.3.0"), snapshot
    )
    assert refinement["refines"] == "splent_feature_auth"


def test_feature_without_pyproject_is_left_out_with_a_warning(product_workspace):
    """Listing it empty would hide it from the framework's missing-metadata
    warning; leaving it out keeps that warning honest."""
    ws = product_workspace
    _cached_feature(ws, "splent_feature_auth", "v1.2.0", BASE_BODY)
    # Resolved, so the build accepts it, but the release has no pyproject.
    link_pinned_feature(ws, APP, "splent_feature_gone@v1.0.0")
    _product(
        ws,
        [
            "splent-io/splent_feature_auth@v1.2.0",
            "splent-io/splent_feature_gone@v1.0.0",
        ],
    )
    result = CliRunner(mix_stderr=False).invoke(
        product_build, ["--skip-preflight", "--no-image"]
    )
    assert result.exit_code == 0, result.output
    snapshot = json.loads((ws / APP / CONTRACTS_SNAPSHOT).read_text())
    assert set(snapshot["features"]) == {"splent_feature_auth"}
    assert "splent_feature_gone" in result.output
    assert "product:resolve" in result.output


def test_snapshot_written_before_the_image_build(product_workspace, monkeypatch):
    ws = product_workspace
    _cached_feature(ws, "splent_feature_auth", "v1.2.0", BASE_BODY)
    _product(ws, ["splent-io/splent_feature_auth@v1.2.0"])
    (ws / APP / "docker" / f"Dockerfile.{APP}.prod").write_text("FROM scratch\n")
    seen = {}

    def fake_build(*a, **kw):
        seen["exists"] = (ws / APP / CONTRACTS_SNAPSHOT).is_file()

    monkeypatch.setattr(
        "splent_cli.commands.product.product_build.build_production_image",
        fake_build,
    )
    monkeypatch.setattr(
        "splent_cli.commands.product.product_build.write_lock_from_image",
        lambda *a: 0,
    )
    result = CliRunner(mix_stderr=False).invoke(product_build, ["--skip-preflight"])
    assert result.exit_code == 0, result.output
    assert seen == {"exists": True}
