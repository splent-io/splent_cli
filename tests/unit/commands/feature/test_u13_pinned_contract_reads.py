"""The product-level contract checks read the version the product pins.

product:validate's compat phase (run_all_product_check) and feature:xray
used the editable checkout at the workspace root whenever one existed, even
for a pinned ``name@version`` entry, so they analysed code several releases
ahead of what the product runs. xray also hard-coded the splent_io namespace
and, without a root copy, took the first ``name@*`` in string order
(``@v1.10.0`` before ``@v1.5.8``).
"""

import os
from unittest.mock import patch

import pytest
import tomli_w
from click.testing import CliRunner

from splent_cli.commands.feature.feature_compat import run_all_product_check
from splent_cli.commands.feature.feature_xray import feature_xray

AUTH = "splent_feature_auth"
PROFILE = "splent_feature_profile"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / "test_app").mkdir()
    return tmp_path


@pytest.fixture(autouse=True)
def no_contract_refresh():
    with patch(
        "splent_cli.utils.contract_freshness.check_and_refresh_contracts",
        lambda *a, **k: None,
    ):
        yield


def _feature(path, name, provides=None, extensible=None, refinement=None):
    path.mkdir(parents=True)
    contract = {"provides": provides or {}}
    if extensible is not None:
        contract["extensible"] = extensible
    splent = {"contract": contract}
    if refinement is not None:
        splent["refinement"] = refinement
    with open(path / "pyproject.toml", "wb") as f:
        tomli_w.dump({"project": {"name": name}, "tool": {"splent": splent}}, f)
    return path


def _snapshot(ws, ns, name, version, **kw):
    return _feature(
        ws / ".splent_cache" / "features" / ns / f"{name}@{version}", name, **kw
    )


def _link(ws, ns, leaf, target):
    links = ws / "test_app" / "features" / ns
    links.mkdir(parents=True, exist_ok=True)
    os.symlink(target, links / leaf)


def _declare(ws, entries):
    with open(ws / "test_app" / "pyproject.toml", "wb") as f:
        tomli_w.dump(
            {
                "project": {"name": "test_app"},
                "tool": {"splent": {"features": entries}},
            },
            f,
        )


class TestProductCompat:
    def test_product_check_uses_pinned_snapshot(self, ws):
        # The root checkout of auth has moved on and now serves /profile too.
        _feature(ws / AUTH, AUTH, provides={"routes": ["/login", "/profile"]})
        snap = _snapshot(
            ws, "splent_io", AUTH, "v1.0.0", provides={"routes": ["/login"]}
        )
        _link(ws, "splent_io", f"{AUTH}@v1.0.0", snap)
        _snapshot(ws, "splent_io", PROFILE, "v1.0.0", provides={"routes": ["/profile"]})
        _declare(ws, [f"splent-io/{AUTH}@v1.0.0", f"splent-io/{PROFILE}@v1.0.0"])

        findings = run_all_product_check(str(ws), str(ws / "test_app"))

        assert [f for f in findings if f["severity"] == "error"] == []

    def test_product_check_sees_a_real_collision_in_the_pinned_versions(self, ws):
        _feature(ws / AUTH, AUTH, provides={"routes": ["/login"]})
        _snapshot(
            ws, "splent_io", AUTH, "v1.0.0", provides={"routes": ["/login", "/me"]}
        )
        _snapshot(ws, "splent_io", PROFILE, "v1.0.0", provides={"routes": ["/me"]})
        _declare(ws, [f"splent-io/{AUTH}@v1.0.0", f"splent-io/{PROFILE}@v1.0.0"])

        findings = run_all_product_check(str(ws), str(ws / "test_app"))

        errors = [f for f in findings if f["severity"] == "error"]
        assert [f["values"] for f in errors] == [["/me"]]
        assert errors[0]["features"] == [f"{AUTH}@v1.0.0", f"{PROFILE}@v1.0.0"]

    def test_editable_entries_still_read_the_workspace_root(self, ws):
        _feature(ws / AUTH, AUTH, provides={"routes": ["/me"]})
        _snapshot(ws, "splent_io", PROFILE, "v1.0.0", provides={"routes": ["/me"]})
        _declare(ws, [f"splent-io/{AUTH}", f"splent-io/{PROFILE}@v1.0.0"])

        findings = run_all_product_check(str(ws), str(ws / "test_app"))

        assert [f["values"] for f in findings if f["severity"] == "error"] == [["/me"]]


class TestXray:
    def _refining_product(self, ws, pinned="v1.5.8"):
        # The pinned auth declares the service extensible; the root checkout
        # and a newer cached release no longer do.
        _feature(
            ws / AUTH,
            AUTH,
            provides={"services": ["AuthenticationService"]},
            extensible={"services": []},
        )
        _snapshot(
            ws,
            "splent_io",
            AUTH,
            pinned,
            provides={"services": ["AuthenticationService"]},
            extensible={"services": ["AuthenticationService"]},
        )
        _snapshot(
            ws,
            "splent_io",
            AUTH,
            "v1.10.0",
            provides={"services": ["AuthenticationService"]},
            extensible={"services": []},
        )
        _snapshot(
            ws,
            "splent_io",
            "splent_feature_auth_ldap",
            "v1.0.0",
            refinement={
                "refines": AUTH,
                "overrides": {
                    "services": [
                        {"target": "AuthenticationService", "replacement": "Ldap"}
                    ]
                },
            },
        )
        _declare(
            ws,
            [
                f"splent-io/{AUTH}@{pinned}",
                "splent-io/splent_feature_auth_ldap@v1.0.0",
            ],
        )

    def test_xray_reads_pinned_snapshot(self, ws):
        self._refining_product(ws)

        result = CliRunner().invoke(feature_xray, ["--validate"])

        assert result.exit_code == 0, result.output
        assert "NOT declared extensible" not in result.output

    def test_xray_reads_pinned_snapshot_without_root_copy(self, ws):
        self._refining_product(ws)
        # No editable checkout: the old fallback took name@* in string order.
        import shutil

        shutil.rmtree(ws / AUTH)

        result = CliRunner().invoke(feature_xray, ["--validate"])

        assert result.exit_code == 0, result.output

    def test_xray_honours_the_entry_namespace(self, ws):
        _snapshot(
            ws,
            "acme",
            "splent_feature_widget",
            "v1.0.0",
            provides={"services": ["WidgetService"]},
        )
        _declare(ws, ["acme/splent_feature_widget@v1.0.0"])

        result = CliRunner().invoke(feature_xray, ["splent_feature_widget", "--full"])

        assert result.exit_code == 0, result.output
        assert "WidgetService" in result.output
