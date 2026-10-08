"""Severities, filters and exit codes of feature:compat, xray --validate and
feature:impact.

run_all_product_check is the compat preflight of product:validate, derive
and build, so a regression in how a finding is classified would let a real
conflict through. None of these commands had a test.
"""

import json
from unittest.mock import patch

import pytest
import tomli_w
from click.testing import CliRunner

from splent_cli.commands.feature.feature_compat import _analyse_all, feature_compat
from splent_cli.commands.feature.feature_impact import feature_impact
from splent_cli.commands.feature.feature_xray import feature_xray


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


def _feature(ws, name, provides=None, requires=None, extensible=None, refinement=None):
    path = ws / name
    path.mkdir()
    contract = {"provides": provides or {}, "requires": requires or {}}
    if extensible is not None:
        contract["extensible"] = extensible
    splent = {"contract": contract}
    if refinement is not None:
        splent["refinement"] = refinement
    with open(path / "pyproject.toml", "wb") as f:
        tomli_w.dump({"project": {"name": name}, "tool": {"splent": splent}}, f)


def _declare(ws, entries, extra=None):
    splent = {"features": entries, **(extra or {})}
    with open(ws / "test_app" / "pyproject.toml", "wb") as f:
        tomli_w.dump({"project": {"name": "test_app"}, "tool": {"splent": splent}}, f)


def _contract(**provides):
    return {"provides": provides, "requires": {}}


class TestCompatClassification:
    def _pair(self, ws):
        _feature(
            ws,
            "splent_feature_a",
            provides={
                "routes": ["/same"],
                "models": ["User"],
                "hooks": ["layout.nav"],
                "services": ["MailService"],
            },
            requires={"features": ["b"], "env_vars": ["SHARED_VAR"]},
        )
        _feature(
            ws,
            "splent_feature_b",
            provides={
                "routes": ["/same"],
                "models": ["User"],
                "hooks": ["layout.nav"],
                "services": ["MailService"],
            },
            requires={"env_vars": ["SHARED_VAR"]},
        )

    def test_compat_same_route_is_error_and_min_severity_filters(self, ws):
        self._pair(ws)

        everything = CliRunner().invoke(
            feature_compat, ["splent_feature_a", "splent_feature_b", "--json"]
        )
        assert everything.exit_code == 0, everything.output
        by_field = {}
        for finding in json.loads(everything.output):
            by_field.setdefault(finding["field"], set()).add(finding["severity"])
        assert by_field == {
            "routes": {"error"},
            "models": {"warning"},
            "services": {"warning"},
            "hooks": {"info"},
            "env_vars": {"info"},
            "requires": {"info"},
        }

        errors = CliRunner().invoke(
            feature_compat,
            [
                "splent_feature_a",
                "splent_feature_b",
                "--json",
                "--min-severity",
                "error",
            ],
        )
        assert [f["field"] for f in json.loads(errors.output)] == ["routes"]

        text = CliRunner().invoke(
            feature_compat,
            ["splent_feature_a", "splent_feature_b", "--min-severity", "warning"],
        )
        assert "Route '/same' registered by both." in text.output
        assert "Model class 'User' defined by both." in text.output
        assert "INFO" not in text.output
        assert "1 error(s)" in text.output and "2 warning(s)" in text.output

    def test_compatible_pair(self, ws):
        _feature(ws, "splent_feature_a", provides={"routes": ["/a"]})
        _feature(ws, "splent_feature_b", provides={"routes": ["/b"]})

        result = CliRunner().invoke(
            feature_compat, ["splent_feature_a", "splent_feature_b"]
        )

        assert result.exit_code == 0
        assert "Compatible." in result.output


class TestProductWideClassification:
    def test_analyse_all_severities(self):
        findings = _analyse_all(
            [
                ("splent_feature_a", _contract(routes=["/x"], blueprints=["bp"])),
                ("splent_feature_b", _contract(routes=["/x"], blueprints=["bp"])),
                ("splent_feature_c", _contract(models=["M"], hooks=["h"])),
                ("splent_feature_d", _contract(models=["M"], hooks=["h"])),
            ]
        )

        severities = [(f["field"], f["severity"]) for f in findings]
        assert severities == [
            ("routes", "error"),
            ("blueprints", "error"),
            ("models", "warning"),
            ("hooks", "info"),
        ]

    def test_missing_required_feature_is_a_warning(self):
        findings = _analyse_all(
            [
                (
                    "splent_feature_a",
                    {"provides": {}, "requires": {"features": ["mail"]}},
                )
            ]
        )

        assert findings == [
            {
                "severity": "warning",
                "field": "requires",
                "values": ["splent_feature_mail"],
                "features": ["splent_feature_a"],
                "message": "splent_feature_a requires 'splent_feature_mail' "
                "but it is not in the product.",
            }
        ]


class TestXrayValidate:
    def test_xray_validate_exits_1_on_refinement_of_non_extensible_target(self, ws):
        _feature(
            ws,
            "splent_feature_base",
            provides={"services": ["BaseService"]},
            extensible={"services": [], "routes": False},
        )
        _feature(
            ws,
            "splent_feature_refiner",
            refinement={
                "refines": "splent_feature_base",
                "overrides": {
                    "services": [{"target": "BaseService", "replacement": "Better"}]
                },
                "extends": {"routes": [{"blueprint": "base_bp", "module": "extra"}]},
            },
        )
        _declare(ws, ["splent_feature_base", "splent_feature_refiner"])

        result = CliRunner().invoke(feature_xray, ["--validate"])

        assert result.exit_code == 1
        assert (
            "splent_feature_refiner overrides splent_feature_base/BaseService"
            " — NOT declared extensible" in result.output
        )
        assert (
            "splent_feature_refiner adds routes to splent_feature_base"
            " — not declared extensible" in result.output
        )
        assert "2 issue(s) found" in result.output

    def test_xray_validate_passes_a_declared_refinement(self, ws):
        _feature(
            ws,
            "splent_feature_base",
            provides={"services": ["BaseService"]},
            extensible={"services": ["BaseService"]},
        )
        _feature(
            ws,
            "splent_feature_refiner",
            refinement={
                "refines": "splent_feature_base",
                "overrides": {
                    "services": [{"target": "BaseService", "replacement": "Better"}]
                },
            },
        )
        _declare(ws, ["splent_feature_base", "splent_feature_refiner"])

        result = CliRunner().invoke(feature_xray, ["--validate"])

        assert result.exit_code == 0, result.output
        assert "checks passed" in result.output

    def test_xray_validate_flags_a_route_collision(self, ws):
        _feature(ws, "splent_feature_a", provides={"routes": ["/same"]})
        _feature(ws, "splent_feature_b", provides={"routes": ["/same"]})
        _declare(ws, ["splent_feature_a", "splent_feature_b"])

        result = CliRunner().invoke(feature_xray, ["--validate"])

        assert result.exit_code == 1
        assert "Route '/same' — collision: splent_feature_a, splent_feature_b" in (
            result.output
        )


UVL = """features
    app
        optional
            a {org 'splent-io', package 'splent_feature_a'}
            b {org 'splent-io', package 'splent_feature_b'}
            c {org 'splent-io', package 'splent_feature_c'}
constraints
    a => b
    b => c
"""


class TestImpact:
    @pytest.fixture
    def product(self, ws):
        (ws / "test_app" / "uvl").mkdir()
        (ws / "test_app" / "uvl" / "app.uvl").write_text(UVL)
        _declare(
            ws,
            [
                "splent-io/splent_feature_a",
                "splent-io/splent_feature_b",
                "splent-io/splent_feature_c",
            ],
            extra={"uvl": {"file": "app.uvl"}},
        )
        return ws

    def test_impact_reports_transitive_dependents(self, product):
        result = CliRunner().invoke(feature_impact, ["c"])

        assert result.exit_code == 0, result.output
        assert "← b  (direct)" in result.output
        assert "← a  (transitive)" in result.output
        assert "Removing c would break 2 feature(s)." in result.output

    def test_impact_reports_transitive_dependencies(self, product):
        result = CliRunner().invoke(feature_impact, ["splent_feature_a"])

        assert result.exit_code == 0, result.output
        assert "→ b  (direct)" in result.output
        assert "→ c  (transitive)" in result.output
        assert "Removing a has no impact on other features." in result.output

    def test_impact_on_undeclared_feature_exits_1(self, product):
        result = CliRunner().invoke(feature_impact, ["zzz"])

        assert result.exit_code == 1
        assert "'zzz' is not declared in this product." in result.output
