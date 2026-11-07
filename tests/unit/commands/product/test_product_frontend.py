"""The product side of SD-01's second wave: product:validate's frontend
phase, docker/frontend.lock.json, the production image's --verify against
it, and the audit of what the bundles ship as one set.
"""

import json
import sys
import types
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_compile as fc
from splent_cli.commands.product import product_frontend_audit as audit
from splent_cli.commands.product.product_build import write_frontend_lock
from splent_cli.commands.product.product_validate import product_validate
from splent_cli.services import frontend
from splent_cli.utils.template_drift import product_ctx, render_template

APP = "shop_app"
FEATURE = "splent_feature_rating"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / ".env").write_text(f"SPLENT_APP={APP}\n")
    product = tmp_path / APP
    (product / "src" / APP / "static" / "js").mkdir(parents=True)
    (product / "src" / APP / "static" / "js" / "app.js").write_text(
        'var e={VERSION(){return"5.2.0"}};var f="feather feather-";\n'
    )
    (product / "docker").mkdir()
    return tmp_path


def product(ws, entry):
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
        f'[tool.splent]\nfeatures = ["{entry}"]\n'
    )


def rating(ws, peer="^5.2.0", version=None):
    root = (
        ws / ".splent_cache" / "features" / "splent_io" / f"{FEATURE}@v{version}"
        if version
        else ws / FEATURE
    )
    assets = root / "src" / "splent_io" / FEATURE / "assets"
    (assets / "dist").mkdir(parents=True)
    (assets / "meta").mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{FEATURE}"\nversion = "{version or "1.0.0"}"\n'
        'license = "LGPL-3.0-or-later"\n'
    )
    frontend.write_package(
        root,
        {
            "name": f"@splent-io/{FEATURE}",
            "private": True,
            "peerDependencies": {"bootstrap": peer},
            "splent": {"schema": 1, "entries": {"rating": "./js/scripts.js"}},
        },
    )
    bundle = assets / "dist" / "rating.bundle.js"
    bundle.write_text("1;\n")
    (assets / "meta" / "manifest.json").write_text(
        json.dumps(
            {
                "mode": "production",
                "files": {"rating.bundle.js": {"sha256": frontend._sha256(bundle)}},
                "bundled": [
                    {"name": "webpack", "version": "5.112.2", "license": "MIT"}
                ],
                "lock_sha256": None,
            }
        )
    )
    return root


def validate():
    result = CliRunner(mix_stderr=False).invoke(
        product_validate, ["--only", "frontend"]
    )
    return result, result.output + (result.stderr or "")


# ── product:validate --only frontend ──────────────────────────────────


def test_the_frontend_phase_passes_a_peer_the_shell_provides(ws):
    product(ws, f"splent-io/{FEATURE}")
    rating(ws)
    result, out = validate()
    assert result.exit_code == 0, out
    assert "7. Frontend" in out
    assert "The shell of shop_app provides bootstrap 5.2.0" in out
    assert "1 feature with frontend/ checked" in out
    assert "Product is valid" in out


def test_the_frontend_phase_fails_a_peer_out_of_range(ws):
    product(ws, f"splent-io/{FEATURE}")
    rating(ws, peer="^5.3.0")
    result, out = validate()
    assert result.exit_code == 2, out
    assert "[F-PEER-RANGE] rating needs bootstrap ^5.3.0 (peerDependency)" in out


def test_a_legacy_feature_keeps_the_product_valid(ws):
    product(ws, "splent-io/splent_feature_wizard")
    js = ws / "splent_feature_wizard" / "src" / "splent_io" / "splent_feature_wizard"
    (js / "assets" / "js").mkdir(parents=True)
    (js / "assets" / "js" / "webpack.config.js").write_text("//\n")
    (js / "assets" / "js" / "scripts.js").write_text("toastr.success('ok');\n")
    (ws / "splent_feature_wizard" / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_wizard"\nversion = "1.0.0"\n'
    )
    result, out = validate()
    assert result.exit_code == 0, out
    assert "[F-LEGACY] 1 feature build in legacy mode" in out
    assert "toastr (Metronic's, which no feature provides, R9" in out


def test_the_pre_flight_stops_on_a_frontend_error(ws):
    from splent_cli.services.preflight import run_preflight

    product(ws, f"splent-io/{FEATURE}")
    rating(ws, peer="^6")

    @click.command()
    def cmd():
        raise SystemExit(0 if run_preflight(interactive=True) else 2)

    validate_module = "splent_cli.commands.product.product_validate"
    with (
        patch(
            f"{validate_module}._run_sat_check", return_value=(True, {"x"}, set(), None)
        ),
        patch(f"{validate_module}._run_compat_check", return_value=([], [], [])),
    ):
        result = CliRunner(mix_stderr=False).invoke(cmd, standalone_mode=False)
    out = result.output + (result.stderr or "")
    assert result.exit_code == 2, out
    assert "frontend [F-PEER-RANGE]" in out


# ── docker/frontend.lock.json ─────────────────────────────────────────


def test_the_build_writes_the_lock_of_the_bundles(ws):
    product(ws, f"splent-io/{FEATURE}@v0.6.0")
    rating(ws, version="0.6.0")
    path = write_frontend_lock(
        str(ws), str(ws / APP), {}, [f"splent-io/{FEATURE}@v0.6.0"]
    )
    assert path == str(ws / APP / "docker" / "frontend.lock.json")
    document = json.loads((ws / APP / "docker" / "frontend.lock.json").read_text())
    assert document["features"][FEATURE]["version"] == "0.6.0"
    assert document["features"][FEATURE]["peers"]["bootstrap"]["version"] == "5.2.0"


def test_a_pin_change_rewrites_the_lock_with_the_other_artifacts():
    from splent_cli.utils.deploy_freshness import CHECKED_PATHS

    assert "docker/frontend.lock.json" in CHECKED_PATHS


def test_a_release_of_the_product_commits_the_lock():
    from splent_cli.commands.product.product_release import RELEASE_ARTIFACTS

    assert "docker/frontend.lock.json" in RELEASE_ARTIFACTS


# ── feature:compile --verify in the image ─────────────────────────────


def _installed(tmp_path, monkeypatch, *, tampered=False, version="0.6.0"):
    """The feature as pip installs it in the image: a package with its
    assets and no frontend/, and no product link."""
    site = tmp_path / "site"
    package = site / "splent_io" / FEATURE
    (package / "assets" / "dist").mkdir(parents=True)
    (package / "assets" / "meta").mkdir()
    bundle = package / "assets" / "dist" / "rating.bundle.js"
    bundle.write_text("1;\n")
    manifest = package / "assets" / "meta" / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "mode": "production",
                "files": {"rating.bundle.js": {"sha256": frontend._sha256(bundle)}},
            }
        )
    )
    sha = frontend._sha256(manifest)
    if tampered:
        bundle.write_text("2;\n")
    spec = types.SimpleNamespace(submodule_search_locations=[str(package)])
    monkeypatch.setattr(
        "importlib.util.find_spec",
        lambda name: spec if name == f"splent_io.{FEATURE}" else None,
    )
    monkeypatch.setattr("importlib.metadata.version", lambda name: version)
    return sha


def _lock(ws, sha, version="0.6.0"):
    (ws / APP / "docker" / "frontend.lock.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "features": {
                    FEATURE: {
                        "namespace": "splent_io",
                        "distribution": FEATURE,
                        "version": version,
                        "manifest_sha256": sha,
                    }
                },
            }
        )
    )


def test_the_image_verifies_an_installed_bundle_against_the_lock(ws, monkeypatch):
    product(ws, f"splent-io/{FEATURE}@v0.6.0")
    _lock(ws, _installed(ws, monkeypatch))
    result = CliRunner().invoke(fc.feature_compile, ["--verify"])
    assert result.exit_code == 0, result.output
    assert "the bundle matches its manifest" in result.output


def test_the_image_refuses_a_bundle_that_changed(ws, monkeypatch):
    product(ws, f"splent-io/{FEATURE}@v0.6.0")
    _lock(ws, _installed(ws, monkeypatch, tampered=True))
    result = CliRunner().invoke(fc.feature_compile, ["--verify"])
    assert result.exit_code == 1
    assert "assets/dist/rating.bundle.js changed after the build" in result.output


def test_the_image_refuses_another_manifest_or_version_than_the_lock(ws, monkeypatch):
    product(ws, f"splent-io/{FEATURE}@v0.6.0")
    _installed(ws, monkeypatch, version="0.5.0")
    _lock(ws, "0" * 64)
    result = CliRunner().invoke(fc.feature_compile, ["--verify"])
    assert result.exit_code == 1
    assert "is not the one docker/frontend.lock.json names" in result.output
    assert (
        "pip installed 0.5.0, and docker/frontend.lock.json names 0.6.0"
        in result.output
    )


def test_the_image_refuses_a_locked_feature_that_is_not_installed(ws, monkeypatch):
    product(ws, "splent-io/splent_feature_other@v1.0.0")
    monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
    _lock(ws, "0" * 64)
    result = CliRunner().invoke(fc.feature_compile, ["--verify"])
    assert result.exit_code == 1
    assert "lists it, and it is neither here nor installed" in result.output


def test_the_prod_dockerfile_verifies_after_pip_installs_the_features():
    text = render_template("product/product_Dockerfile.prod.j2", product_ctx("shop"))
    assert text.index("RUN splent feature:compile --verify") > text.index(
        "PIP_USER=1 splent feature:pip-install"
    )
    assert "npm install --no-audit" not in text


# ── product:frontend-audit ────────────────────────────────────────────


class _Answer:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


def _audit_lock(ws):
    _lock(ws, "a" * 64)
    path = ws / APP / "docker" / "frontend.lock.json"
    document = json.loads(path.read_text())
    document["features"][FEATURE]["bundled"] = {
        "chart.js": "2.9.3 MIT",
        "webpack": "5.112.2 MIT",
    }
    path.write_text(json.dumps(document))


def _post(answer, asked):
    requests = types.ModuleType("requests")

    class RequestException(Exception):
        pass

    def post(url, json=None, timeout=None):
        asked.append((url, json))
        if isinstance(answer, Exception):
            raise answer
        return answer

    requests.post = post
    requests.RequestException = RequestException
    return requests


def test_the_audit_names_the_features_that_ship_an_advisory(ws, monkeypatch, tmp_path):
    product(ws, f"splent-io/{FEATURE}@v0.6.0")
    _audit_lock(ws)
    asked = []
    advisory = {
        "chart.js": [
            {
                "severity": "high",
                "title": "Prototype pollution in chart.js",
                "url": "https://github.com/advisories/GHSA-h68q-55jf-x68w",
                "vulnerable_versions": "<2.9.4",
            }
        ]
    }
    monkeypatch.setitem(sys.modules, "requests", _post(_Answer(200, advisory), asked))
    sbom = tmp_path / "sbom.json"
    result = CliRunner().invoke(audit.product_frontend_audit, ["--sbom", str(sbom)])
    assert result.exit_code == 0, result.output
    assert asked[0][1] == {"chart.js": ["2.9.3"], "webpack": ["5.112.2"]}
    assert "chart.js 2.9.3 (high): Prototype pollution in chart.js" in result.output
    assert "Shipped by rating" in result.output
    document = json.loads(sbom.read_text())
    assert document["bomFormat"] == "CycloneDX"
    refs = {c["bom-ref"] for c in document["components"]}
    assert "pkg:npm/chart.js@2.9.3" in refs
    assert f"pkg:pypi/{FEATURE}@0.6.0" in refs


def test_a_critical_advisory_fails_the_audit(ws, monkeypatch):
    product(ws, f"splent-io/{FEATURE}@v0.6.0")
    _audit_lock(ws)
    advisory = {"webpack": [{"severity": "critical", "vulnerable_versions": "*"}]}
    monkeypatch.setitem(sys.modules, "requests", _post(_Answer(200, advisory), []))
    result = CliRunner().invoke(audit.product_frontend_audit, [])
    assert result.exit_code == 1
    assert "webpack 5.112.2 (critical)" in result.output


def test_an_advisory_of_another_version_is_not_reported(ws, monkeypatch):
    product(ws, f"splent-io/{FEATURE}@v0.6.0")
    _audit_lock(ws)
    advisory = {"webpack": [{"severity": "critical", "vulnerable_versions": "<5.0.0"}]}
    monkeypatch.setitem(sys.modules, "requests", _post(_Answer(200, advisory), []))
    result = CliRunner().invoke(audit.product_frontend_audit, [])
    assert result.exit_code == 0, result.output
    assert "No advisory covers the 2 package version(s)" in result.output


def test_an_audit_that_cannot_reach_the_registry_fails(ws, monkeypatch):
    product(ws, f"splent-io/{FEATURE}@v0.6.0")
    _audit_lock(ws)
    requests = _post(None, [])
    requests.post = lambda *a, **k: (_ for _ in ()).throw(
        requests.RequestException("offline")
    )
    monkeypatch.setitem(sys.modules, "requests", requests)
    result = CliRunner().invoke(audit.product_frontend_audit, [])
    assert result.exit_code == 1
    assert "The npm registry could not be asked" in result.output


def test_the_audit_needs_the_lock(ws):
    product(ws, f"splent-io/{FEATURE}@v0.6.0")
    result = CliRunner().invoke(audit.product_frontend_audit, [])
    assert result.exit_code == 1
    assert "Run splent product:build" in result.output


def test_the_ci_checks_the_lock_and_audits_the_bundles():
    text = render_template(
        "product/product_ci_validate.yml.j2", {**product_ctx("shop"), "ci_tests": False}
    )
    assert "docker/frontend.lock.json" in text
    assert "splent product:frontend-audit --sbom frontend.sbom.cdx.json" in text
    assert text.index("product:frontend-audit") > text.index("product:build --no-image")
