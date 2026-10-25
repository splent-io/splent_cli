"""The commands around a feature's own frontend/ (SD-01), and the legacy
mode they leave as it was.

A feature with frontend/package.json builds in the SPLENT toolchain; one
without it builds as before, by its webpack.config.js in the product's web
container. Docker is never run: the toolchain's entry points are replaced.
"""

import json
import subprocess
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_compile as fc
from splent_cli.commands.feature import feature_frontend_init as fi
from splent_cli.commands.feature import feature_npm as fn
from splent_cli.commands.feature import feature_release as fr
from splent_cli.services import frontend
from splent_cli.utils.template_drift import (
    FEATURE_FILES,
    FRONTEND_FEATURE_FILES,
    feature_ctx,
    feature_files,
    render_template,
)

FEATURE = "splent_feature_charts"
PACKAGE = Path("src/splent_io") / FEATURE


def _feature(workspace: Path, *, with_frontend=True) -> Path:
    root = workspace / FEATURE
    (root / PACKAGE / "assets" / "js").mkdir(parents=True)
    (root / PACKAGE / "assets" / "js" / "scripts.js").write_text("// x\n")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{FEATURE}"\nversion = "1.0.0"\n'
        'license = "LGPL-3.0-or-later"\n'
    )
    if with_frontend:
        frontend.write_package(
            root, frontend.new_package("splent_io", FEATURE, license_="MIT")
        )
    else:
        (root / PACKAGE / "assets" / "js" / "webpack.config.js").write_text("//\n")
    return root


# ── feature:compile ───────────────────────────────────────────────────


def test_a_frontend_feature_compiles_in_the_toolchain_without_a_product(
    workspace, monkeypatch
):
    root = _feature(workspace)
    seen = []
    monkeypatch.setattr(fc, "_is_product_container", lambda: False)
    monkeypatch.setattr(frontend, "ensure_toolchain", lambda echo=None: "img:1")
    monkeypatch.setattr(frontend, "install", lambda *a, **k: seen.append("install"))
    monkeypatch.setattr(
        frontend,
        "build",
        lambda *a, **k: seen.append(("build", k["mode"]))
        or subprocess.CompletedProcess([], 0, "", ""),
    )
    monkeypatch.setattr(
        fc, "webpack_container", lambda *a: pytest.fail("legacy path taken")
    )
    result = CliRunner().invoke(fc.feature_compile, ["charts", "--prod"])
    assert result.exit_code == 0, result.output
    assert seen == ["install", ("build", "production")]
    assert root.is_dir()


def test_a_legacy_feature_still_compiles_in_the_web_container(
    product_workspace, monkeypatch
):
    _feature(product_workspace, with_frontend=False)
    calls = []
    monkeypatch.setattr(
        fc, "webpack_container", lambda *a: calls.append(a) or ("cid", "/workspace")
    )
    monkeypatch.setattr(
        fc, "_compile_in_container", lambda *a, **k: calls.append("webpack") or True
    )
    monkeypatch.setattr(
        frontend, "build", lambda *a, **k: pytest.fail("toolchain used")
    )
    result = CliRunner().invoke(fc.feature_compile, ["charts"])
    assert result.exit_code == 0, result.output
    assert calls[-1] == "webpack" and len(calls) == 2


def test_the_product_container_leaves_a_frontend_feature_to_the_cli(
    workspace, monkeypatch
):
    _feature(workspace)
    monkeypatch.setattr(fc, "_is_product_container", lambda: True)
    monkeypatch.setattr(
        frontend, "ensure_toolchain", lambda echo=None: pytest.fail("no docker here")
    )
    result = CliRunner().invoke(fc.feature_compile, ["charts", "--watch"])
    assert result.exit_code == 0
    assert "from the CLI" in result.output


def test_verify_checks_the_manifest_and_builds_nothing(workspace, monkeypatch):
    _feature(workspace)
    monkeypatch.setattr(frontend, "build", lambda *a, **k: pytest.fail("built"))
    monkeypatch.setattr(
        frontend, "verify_assets", lambda *a, **k: ["assets/dist/x changed"]
    )
    result = CliRunner().invoke(fc.feature_compile, ["charts", "--verify"])
    assert result.exit_code == 1
    assert "assets/dist/x changed" in result.output
    monkeypatch.setattr(frontend, "verify_assets", lambda *a, **k: [])
    assert CliRunner().invoke(fc.feature_compile, ["charts", "--verify"]).exit_code == 0


def test_verify_is_not_combined_with_a_build():
    result = CliRunner().invoke(fc.feature_compile, ["charts", "--verify", "--watch"])
    assert result.exit_code == 2


# ── feature:release ───────────────────────────────────────────────────


def test_the_release_builds_a_frontend_feature_in_the_toolchain(workspace, monkeypatch):
    root = _feature(workspace)
    built = frontend.ReleaseBuild(files={"a": "1"})
    monkeypatch.setattr(frontend, "release_build", lambda *a, **k: built)
    assert fr._build_bundle(str(root), "splent_io", FEATURE, "1.0.0") == {"a": "1"}


def test_the_release_stops_on_a_frontend_gate(workspace, monkeypatch):
    root = _feature(workspace)
    monkeypatch.setattr(
        frontend,
        "release_build",
        lambda *a, **k: frontend.ReleaseBuild(problems=["licence: x is GPL"]),
    )
    with pytest.raises(SystemExit):
        fr._build_bundle(str(root), "splent_io", FEATURE, "1.0.0")


def test_the_release_commit_carries_meta_and_a_manifest_that_matches(
    workspace, monkeypatch
):
    root = _feature(workspace)
    for sub, name in (("dist", "charts.bundle.js"), ("meta", "manifest.json")):
        (root / PACKAGE / "assets" / sub).mkdir(parents=True, exist_ok=True)
        (root / PACKAGE / "assets" / sub / name).write_text(sub)
    files = fr._bundle_files(
        str(root),
        root / PACKAGE / "assets" / "dist",
        root / PACKAGE / "assets" / "meta",
    )
    staged = []
    monkeypatch.setattr(frontend, "verify", lambda *a, **k: [])
    monkeypatch.setattr(
        fr.subprocess, "run", lambda args, **k: staged.extend(args) or None
    )
    fr._stage_bundle(str(root), "splent_io", FEATURE, files)
    assert any(path.endswith("meta/manifest.json") for path in staged)
    monkeypatch.setattr(frontend, "verify", lambda *a, **k: ["changed"])
    with pytest.raises(SystemExit):
        fr._stage_bundle(str(root), "splent_io", FEATURE, files)


def _contract(root: Path) -> dict:
    return tomllib.loads((root / "pyproject.toml").read_text())["tool"]["splent"][
        "contract"
    ]


def test_the_contract_gets_the_frontend_projection(workspace):
    root = _feature(workspace)
    meta = root / PACKAGE / "assets" / "meta"
    meta.mkdir(parents=True)
    (meta / "manifest.json").write_text(
        json.dumps(
            {
                "entries": {"charts": {}},
                "bundled": [{"name": "chart.js", "version": "4.5.1", "license": "MIT"}],
                "consumes": {"SPLENT.x.api": {"feature": "x", "range": "^1"}},
            }
        )
    )
    contract = fr.infer_contract(str(root), "splent_io", FEATURE)
    fr.write_contract(str(root / "pyproject.toml"), contract, FEATURE)
    written = _contract(root)["frontend"]
    assert written["entries"] == ["charts"]
    assert written["bundled"] == {"chart.js": "4.5.1 MIT"}
    assert written["consumes"] == {"SPLENT.x.api": {"feature": "x", "range": "^1"}}
    assert len(written["manifest_sha256"]) == 64

    # A clone with nothing built keeps what the release wrote.
    (meta / "manifest.json").unlink()
    fr.write_contract(
        str(root / "pyproject.toml"),
        fr.infer_contract(str(root), "splent_io", FEATURE),
        FEATURE,
    )
    assert _contract(root)["frontend"] == written


def test_a_legacy_contract_has_no_frontend_table(workspace):
    root = _feature(workspace, with_frontend=False)
    contract = fr.infer_contract(str(root), "splent_io", FEATURE)
    assert contract["frontend"] == {}
    fr.write_contract(str(root / "pyproject.toml"), contract, FEATURE)
    assert "frontend" not in _contract(root)
    assert "contract.frontend" not in (root / "pyproject.toml").read_text()


# ── Templates and drift ───────────────────────────────────────────────


def test_a_frontend_feature_ignores_meta_and_ships_no_map(tmp_path):
    ctx = feature_ctx("splent_io", FEATURE, frontend=True)
    gitignore = render_template("feature/feature_.gitignore.j2", ctx)
    manifest = render_template("feature/feature_MANIFEST.in.j2", ctx)
    assert "src/*/*/assets/meta/" in gitignore.splitlines()
    assert "*.map" not in manifest
    assert "include frontend/package.json frontend/package-lock.json" in manifest


def test_the_legacy_templates_render_as_they_always_did():
    ctx = feature_ctx("splent_io", FEATURE)
    gitignore = render_template("feature/feature_.gitignore.j2", ctx)
    manifest = render_template("feature/feature_MANIFEST.in.j2", ctx)
    assert "assets/meta" not in gitignore and "assets/meta" not in manifest
    assert "*.cjs *.map *.json" in manifest


def test_a_frontend_feature_owns_npmrc_and_no_webpack_config(workspace):
    assert feature_files(_feature(workspace, with_frontend=False)) == (
        FEATURE_FILES,
        {},
    )
    other = workspace / "other"
    other.mkdir()
    frontend.write_package(other, {"name": "x"})
    files, extra = feature_files(other)
    assert files is FRONTEND_FEATURE_FILES and extra == {"frontend": True}
    assert "frontend/.npmrc" in files
    assert not any("webpack.config.js" in rel for rel in files)


def test_the_npmrc_saves_exact_versions_and_runs_no_script():
    npmrc = render_template(
        "feature/feature_frontend.npmrc.j2", feature_ctx("splent_io", FEATURE)
    )
    for line in ("save-exact=true", "ignore-scripts=true", "engine-strict=true"):
        assert line in npmrc.splitlines()


# ── feature:create --frontend ─────────────────────────────────────────


def test_create_frontend_writes_frontend_and_no_webpack_config(workspace):
    from splent_cli.commands.feature.feature_create import make_feature

    result = CliRunner().invoke(
        make_feature, ["splent-io/splent_feature_charts", "--frontend", "--no-git"]
    )
    assert result.exit_code == 0, result.output
    root = workspace / FEATURE
    pkg = json.loads((root / "frontend" / "package.json").read_text())
    assert pkg["splent"]["entries"] == {"charts": "./js/scripts.js"}
    assert (root / "frontend" / ".npmrc").is_file()
    assets = root / "src" / "splent_io" / FEATURE / "assets" / "js"
    assert "SPLENT toolchain" in (assets / "scripts.js").read_text()
    assert not (assets / "webpack.config.js").exists()
    assert "src/*/*/assets/meta/" in (root / ".gitignore").read_text()


def test_create_refuses_js_with_frontend(workspace):
    from splent_cli.commands.feature.feature_create import make_feature

    result = CliRunner().invoke(
        make_feature, ["splent-io/splent_feature_charts", "--frontend", "--js"]
    )
    assert result.exit_code == 2


# ── feature:npm ───────────────────────────────────────────────────────


def test_npm_install_saves_exact_and_runs_no_script(workspace, monkeypatch):
    _feature(workspace)
    seen = {}
    monkeypatch.setattr(
        frontend,
        "npm",
        lambda root, args, **k: seen.setdefault("args", args)
        and subprocess.CompletedProcess(args, 0, "", ""),
    )
    result = CliRunner().invoke(fn.feature_npm, ["charts", "install", "chart.js@4.5.1"])
    assert result.exit_code == 0, result.output
    assert seen["args"] == [
        "install",
        "chart.js@4.5.1",
        "--ignore-scripts",
        "--save-exact",
    ]


def test_npm_refuses_a_pinned_version_and_a_feature_without_frontend(
    workspace, monkeypatch
):
    _feature(workspace, with_frontend=False)
    assert CliRunner().invoke(fn.feature_npm, ["charts@v1.0.0", "ls"]).exit_code == 2
    result = CliRunner().invoke(fn.feature_npm, ["charts", "ls"])
    assert result.exit_code == 1 and "feature:frontend:init" in result.output


# ── feature:frontend:init ─────────────────────────────────────────────


def test_init_takes_the_entry_and_bundle_name_of_the_legacy_config(workspace):
    root = _feature(workspace, with_frontend=False)
    assets = root / PACKAGE / "assets"
    described = {
        "entry": {"main": f"{PACKAGE}/assets/js/scripts.js"},
        "filename": "charts.bundle.js",
        "module": True,
    }
    assert fi._entries(described, assets, root, "charts") == {
        "charts": {"import": "./js/scripts.js", "type": "module"}
    }
    assert fi._entries(None, assets, root, "charts") == {"charts": "./js/scripts.js"}


def test_adopt_vendor_turns_vendored_packages_into_dependencies(workspace):
    root = _feature(workspace, with_frontend=False)
    assets = root / PACKAGE / "assets"
    npm = assets / "vendor" / "npm" / "mustache"
    npm.mkdir(parents=True)
    (npm / "package.json").write_text('{"name": "mustache", "version": "4.2.0"}')
    (assets / "vendor" / "chart.js-4.5.1.umd.min.js").write_text("x")
    (assets / "vendor" / "chart.js.LICENSE.md").write_text("MIT")
    (assets / "vendor" / "nameless.js").write_text("x")
    described = {
        "alias": {
            "chart.js/auto$": f"{PACKAGE}/assets/vendor/chart.js-4.5.1.umd.min.js",
            "nameless$": f"{PACKAGE}/assets/vendor/nameless.js",
        },
        "modules": [f"{PACKAGE}/assets/vendor/npm", "node_modules"],
        "other": [],
    }
    deps, remove, kept = fi._adopt(assets, root, described)
    assert deps == {"mustache": "4.2.0", "chart.js": "4.5.1"}
    assert {p.name for p in remove} == {
        "mustache",
        "chart.js-4.5.1.umd.min.js",
        "chart.js.LICENSE.md",
    }
    assert kept == ["nameless$"]
    left = fi._leftovers(described, root, assets, True, kept)
    assert left == [
        f"resolve.alias nameless$: the name of {PACKAGE}/assets/vendor/nameless.js "
        "has no version, so install the package with feature:npm"
    ]


def test_without_adopt_vendor_the_aliases_stay_to_carry_over(workspace):
    root = _feature(workspace, with_frontend=False)
    assets = root / PACKAGE / "assets"
    described = {
        "alias": {"chart.js$": f"{PACKAGE}/assets/vendor/chart.js-4.5.1.js"},
        "modules": [],
        "other": ["plugins"],
    }
    assert fi._leftovers(described, root, assets, False) == [
        "plugins",
        "resolve.alias chart.js$",
    ]
