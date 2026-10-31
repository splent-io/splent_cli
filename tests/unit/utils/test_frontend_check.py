"""What a product's features take from the page and what their bundles
ship, checked without Node, network or wheel (SD-01, product:validate
phase 7, docker/frontend.lock.json).

Each bundle is its own scope of modules; what can clash is on the page:
the shell's singletons, one Dropzone, a licence, a bundle that is not the
one its release built. A legacy feature declares nothing, so what it uses
is said and never fails the product.
"""

import json
from pathlib import Path

import pytest

from splent_cli.services import frontend
from splent_cli.utils import frontend_check
from splent_cli.utils.frontend_check import ERROR, INFO, WARNING, check_product, lock

APP = "shop_app"
ADMINKIT = (
    '!function(){window.theme={};var e={VERSION(){return"5.2.0"}};'
    'var f="feather feather-"+t}();\n'
)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    product = tmp_path / APP
    static = product / "src" / APP / "static"
    (static / "js").mkdir(parents=True)
    (static / "css").mkdir()
    (static / "js" / "app.js").write_text(ADMINKIT)
    (static / "css" / "app.css").write_text("body{}\n")
    (product / "src" / APP / "templates").mkdir()
    (product / "package.json").write_text('{"name": "shop_app"}\n')
    return tmp_path


def feature(
    ws: Path,
    name: str,
    *,
    package: dict | None = None,
    bundled=(),
    template: str | None = None,
    license_: str = "LGPL-3.0-or-later",
    legacy: bool = False,
    version: str | None = None,
) -> Path:
    """A feature at the workspace root, or in the cache when VERSION pins
    it, with frontend/ (PACKAGE) and the manifest a build wrote (BUNDLED,
    ``(name, version, licence)``), or a legacy webpack.config.js."""
    full = f"splent_feature_{name}"
    root = (
        ws / ".splent_cache" / "features" / "splent_io" / f"{full}@v{version}"
        if version
        else ws / full
    )
    pkg_dir = root / "src" / "splent_io" / full
    (pkg_dir / "assets" / "js").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "templates").mkdir(exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{full}"\nversion = "{version or "1.0.0"}"\n'
        f'license = "{license_}"\n'
    )
    if template is not None:
        (pkg_dir / "templates" / "page.html").write_text(template)
    if legacy:
        (pkg_dir / "assets" / "js" / "webpack.config.js").write_text("//\n")
        return root
    if package is None:
        return root
    pkg = {"name": f"@splent-io/{full}", "private": True, **package}
    pkg.setdefault("splent", {"schema": 1})
    frontend.write_package(root, pkg)
    dist = pkg_dir / "assets" / "dist"
    meta = pkg_dir / "assets" / "meta"
    dist.mkdir(parents=True, exist_ok=True)
    meta.mkdir(exist_ok=True)
    bundle = dist / f"{name}.bundle.js"
    bundle.write_text("console.log(1);\n")
    manifest = {
        "schema": 1,
        "mode": "production" if version else "development",
        "files": {
            bundle.name: {"size": 16, "sha256": frontend._sha256(bundle)},
        },
        "bundled": [{"name": n, "version": v, "license": lic} for n, v, lic in bundled],
        "lock_sha256": None,
    }
    (meta / "manifest.json").write_text(json.dumps(manifest))
    return root


def check(ws, *entries):
    return check_product(str(ws), str(ws / APP), list(entries))


def codes(result, severity=None):
    return [f.code for f in result.findings if severity in (None, f.severity)]


def messages(result):
    return "\n".join(f.message for f in result.findings)


# ── The shell ─────────────────────────────────────────────────────────


def test_the_shell_is_read_from_the_template_adminkit_build(ws):
    shell = frontend_check.product_shell(ws / APP)
    assert shell.source == f"src/{APP}/static/js/app.js"
    assert shell.provides["bootstrap"]["version"] == "5.2.0"
    assert shell.provides["bootstrap"]["global"] == "bootstrap"
    assert shell.provides["bootstrap-css"]["version"] == "5.2.0"
    assert shell.provides["icons"]["set"] == "feather"
    assert shell.describe() == "bootstrap 5.2.0, bootstrap-css 5.2.0, feather icons"


def test_what_the_product_declares_wins_over_what_its_build_carries(ws):
    (ws / APP / "package.json").write_text(
        json.dumps(
            {
                "name": APP,
                "splent": {
                    "provides": {
                        "bootstrap": {
                            "kind": "lib",
                            "global": "bootstrap",
                            "version": "5.3.3",
                        }
                    }
                },
            }
        )
    )
    shell = frontend_check.product_shell(ws / APP)
    assert shell.declared and shell.source == "package.json"
    assert shell.provides == {
        "bootstrap": {"kind": "lib", "global": "bootstrap", "version": "5.3.3"}
    }


# ── Peers and capabilities ────────────────────────────────────────────


def test_a_peer_in_the_range_of_the_shell_resolves(ws):
    feature(
        ws,
        "rating",
        package={
            "peerDependencies": {"bootstrap": "^5.2.0"},
            "splent": {"schema": 1, "shell": {"icons": "feather"}},
        },
    )
    result = check(ws, "splent-io/splent_feature_rating")
    assert result.ok, messages(result)
    assert result.resolved["splent_feature_rating"]["bootstrap"] == (APP, "5.2.0")


def test_a_peer_the_shell_provides_out_of_its_range_fails(ws):
    feature(ws, "wizard", package={"peerDependencies": {"bootstrap": "^5.3.0"}})
    result = check(ws, "splent_feature_wizard")
    assert codes(result, ERROR) == ["F-PEER-RANGE"]
    assert (
        "wizard needs bootstrap ^5.3.0 (peerDependency); shop_app provides 5.2.0"
        in messages(result)
    )


def test_a_peer_nothing_provides_fails(ws):
    (ws / APP / "src" / APP / "static" / "js" / "app.js").unlink()
    feature(ws, "wizard", package={"peerDependencies": {"bootstrap": "^5.2.0"}})
    result = check(ws, "splent_feature_wizard")
    assert codes(result, ERROR) == ["F-PEER-MISSING"]
    assert "nothing provides it: not the shell of shop_app" in messages(result)


def test_icons_of_another_set_fail(ws):
    feature(
        ws,
        "rating",
        package={"splent": {"schema": 1, "shell": {"icons": "bootstrap-icons"}}},
    )
    result = check(ws, "splent_feature_rating")
    assert codes(result, ERROR) == ["F-PEER-RANGE"]
    assert "draws bootstrap-icons icons" in messages(result)


def test_an_api_one_feature_consumes_from_another_resolves_in_range(ws):
    feature(
        ws,
        "editor",
        package={
            "splent": {
                "schema": 1,
                "provides": {
                    "CodeMirror": {
                        "kind": "lib",
                        "global": "CodeMirror",
                        "version": "5.65.16",
                    }
                },
            }
        },
    )
    feature(
        ws,
        "syntax",
        package={
            "splent": {
                "schema": 1,
                "consumes": {"CodeMirror": {"feature": "editor", "range": "^6"}},
            }
        },
    )
    result = check(ws, "splent_feature_editor", "splent_feature_syntax")
    assert codes(result, ERROR) == ["F-CONSUMES-RANGE"]
    assert "syntax consumes CodeMirror ^6 from editor; it provides 5.65.16" in messages(
        result
    )


def test_an_api_from_a_legacy_feature_is_one_it_cannot_provide(ws):
    feature(ws, "editor", legacy=True)
    feature(
        ws,
        "syntax",
        package={
            "splent": {
                "schema": 1,
                "consumes": {"CodeMirror": {"feature": "editor", "range": "^5"}},
            }
        },
    )
    result = check(ws, "splent_feature_editor", "splent_feature_syntax")
    assert codes(result, ERROR) == ["F-CONSUMES-RANGE"]
    assert "it builds in legacy mode and declares nothing" in messages(result)


def test_two_providers_of_one_thing_fail(ws):
    feature(
        ws,
        "shellish",
        package={
            "splent": {
                "schema": 1,
                "provides": {"bootstrap": {"kind": "lib", "version": "5.3.0"}},
            }
        },
    )
    result = check(ws, "splent_feature_shellish")
    assert codes(result, ERROR) == ["F-PROVIDER-DUP"]


# ── What the bundles ship ─────────────────────────────────────────────


def test_a_bundle_that_ships_the_shells_bootstrap_fails(ws):
    feature(ws, "wizard", package={}, bundled=[("bootstrap", "5.3.3", "MIT")])
    result = check(ws, "splent_feature_wizard")
    assert codes(result, ERROR) == ["F-SINGLETON-BUNDLED"]
    assert "which the shell provides as window.bootstrap" in messages(result)


def _shell_feature(ws, *, bootstrap_global="bootstrap"):
    """A feature that is the product's shell: it bundles Bootstrap and
    feather, and provides them under the globals the registry names. The
    product's own package.json then provides nothing."""
    (ws / APP / "package.json").write_text(
        json.dumps({"name": APP, "splent": {"provides": {}}})
    )
    feature(
        ws,
        "frame",
        package={
            "splent": {
                "schema": 1,
                "provides": {
                    "bootstrap": {
                        "kind": "lib",
                        "global": bootstrap_global,
                        "version": "5.2.0",
                    },
                    "icons": {"kind": "icons", "set": "feather", "global": "feather"},
                },
            }
        },
        bundled=[("bootstrap", "5.2.0", "MIT"), ("feather-icons", "4.29.0", "MIT")],
    )


def test_the_feature_that_is_the_shell_bundles_what_it_provides(ws):
    _shell_feature(ws)
    feature(
        ws,
        "wizard",
        package={"peerDependencies": {"bootstrap": "^5.2.0"}},
    )
    result = check(ws, "splent_feature_frame", "splent_feature_wizard")
    assert result.ok, messages(result)
    assert result.resolved["splent_feature_wizard"]["bootstrap"] == ("frame", "5.2.0")


def test_only_the_shell_bundles_its_singletons(ws):
    _shell_feature(ws)
    feature(ws, "wizard", package={}, bundled=[("bootstrap", "5.3.3", "MIT")])
    result = check(ws, "splent_feature_frame", "splent_feature_wizard")
    assert codes(result, ERROR) == ["F-SINGLETON-BUNDLED"]
    assert "wizard bundles bootstrap 5.3.3" in messages(result)
    assert "frame bundles" not in messages(result)


def test_a_provider_under_another_global_does_not_bundle_the_singleton(ws):
    _shell_feature(ws, bootstrap_global="Bootstrap")
    result = check(ws, "splent_feature_frame")
    assert codes(result, ERROR) == ["F-SINGLETON-BUNDLED"]
    assert "frame bundles bootstrap 5.2.0" in messages(result)


def test_one_feature_may_bundle_dropzone_and_two_may_not(ws):
    feature(ws, "files", package={}, bundled=[("dropzone", "5.9.3", "MIT")])
    assert check(ws, "splent_feature_files").ok
    feature(ws, "gallery", package={}, bundled=[("dropzone", "6.0.0-beta.2", "MIT")])
    result = check(ws, "splent_feature_files", "splent_feature_gallery")
    assert codes(result, ERROR) == ["F-SINGLETON-BUNDLED"]
    assert "files and gallery each bundle dropzone" in messages(result)


def test_a_licence_the_feature_cannot_ship_fails(ws):
    feature(ws, "notes", package={}, bundled=[("tinymce", "8.9.1", "GPL-2.0-or-later")])
    result = check(ws, "splent_feature_notes")
    assert codes(result, ERROR) == ["F-LICENSE"]


def test_a_licence_exception_with_an_expiry_ships_with_a_warning(ws):
    feature(
        ws,
        "models",
        package={
            "splent": {
                "schema": 1,
                "licenseExceptions": [
                    {
                        "package": "parser",
                        "reason": "asked upstream",
                        "expires": "2999-01-01",
                    }
                ],
            }
        },
        bundled=[("parser", "0.5.0", None)],
        license_="GPL-3.0-or-later",
    )
    result = check(ws, "splent_feature_models")
    assert result.ok, messages(result)
    assert codes(result, WARNING) == ["F-LICENSE-REVIEW"]


# ── The bundle against its manifest ───────────────────────────────────


def test_a_release_whose_bundle_changed_fails(ws):
    root = feature(ws, "charts", package={}, version="1.2.0")
    (
        root / "src/splent_io/splent_feature_charts/assets/dist/charts.bundle.js"
    ).write_text("tampered\n")
    result = check(ws, "splent-io/splent_feature_charts@v1.2.0")
    assert codes(result, ERROR) == ["F-DIST-STALE"]
    assert "charts 1.2.0 does not carry the bundle its release built" in messages(
        result
    )


def test_a_release_without_its_manifest_fails(ws):
    root = feature(ws, "charts", package={}, version="1.2.0")
    (root / "src/splent_io/splent_feature_charts/assets/meta/manifest.json").unlink()
    result = check(ws, "splent-io/splent_feature_charts@v1.2.0")
    assert codes(result, ERROR) == ["F-DIST-MISSING"]


def test_a_working_copy_built_before_its_sources_changed_is_a_warning(ws):
    root = feature(ws, "charts", package={})
    (root / "src/splent_io/splent_feature_charts/assets/dist/stale.js").write_text("1")
    result = check(ws, "splent_feature_charts")
    assert result.ok
    assert codes(result, WARNING) == ["F-DIST-STALE"]
    assert "Run splent feature:compile charts" in messages(result)


# ── Legacy features, globals and origins ──────────────────────────────


LEGACY_PAGE = """
<script src="https://cdn.jsdelivr.net/npm/d3@7"></script>
<a href="https://github.com/org/repo">the code</a>
{# <script src="https://unpkg.com/commented-out"></script> #}
<script>
  new bootstrap.Modal(el).show();
  KTStepper.getInstance(el);
</script>
"""


def test_a_legacy_feature_validates_with_warnings_only(ws):
    feature(ws, "wizard", legacy=True, template=LEGACY_PAGE)
    result = check(ws, "splent_feature_wizard")
    assert result.ok
    assert sorted(codes(result, WARNING)) == [
        "F-CDN",
        "F-GLOBAL-UNDECLARED",
        "F-LEGACY",
    ]
    said = messages(result)
    assert (
        "bootstrap (the shell's: declare a peerDependency; templates/page.html)" in said
    )
    assert "KTStepper (Metronic's, which no feature provides, R9" in said
    assert "https://cdn.jsdelivr.net/npm/d3@7 (templates/page.html)" in said
    # A navigation link loads nothing, and a commented-out tag is no tag.
    assert "github.com" not in said
    assert "unpkg.com" not in said
    assert "1 feature build in legacy mode" in said


def test_a_template_of_a_frontend_feature_takes_no_undeclared_global(ws):
    feature(
        ws,
        "rating",
        package={},
        template="<script>bootstrap.Tooltip.getOrCreateInstance(b)</script>",
    )
    result = check(ws, "splent_feature_rating")
    assert codes(result, ERROR) == ["F-GLOBAL-UNDECLARED"]
    feature(
        ws,
        "rating",
        package={"peerDependencies": {"bootstrap": "^5.2.0"}},
        template="<script>bootstrap.Tooltip.getOrCreateInstance(b)</script>",
    )
    assert check(ws, "splent_feature_rating").ok


def test_an_import_is_no_global(ws):
    root = feature(ws, "files", legacy=True)
    (root / "src/splent_io/splent_feature_files/assets/js/zone.js").write_text(
        'import Dropzone from "dropzone";\nDropzone.autoDiscover = false;\n'
    )
    assert "F-GLOBAL-UNDECLARED" not in codes(check(ws, "splent_feature_files"))


def test_a_cdn_named_in_a_script_is_a_load(ws):
    root = feature(ws, "label", legacy=True)
    (root / "src/splent_io/splent_feature_label/assets/js/scripts.js").write_text(
        "var IMPORTS = ['https://fonts.googleapis.com/css2?family=Libre+Franklin'];\n"
        "// a comment about https://unpkg.com/x\n"
    )
    said = messages(check(ws, "splent_feature_label"))
    assert "https://fonts.googleapis.com/css2?family=Libre+Franklin" in said
    assert "unpkg" not in said


def test_a_frontend_feature_that_loads_from_another_origin_fails(ws):
    root = feature(ws, "label", package={})
    (root / "src/splent_io/splent_feature_label/assets/js/scripts.js").write_text(
        'import("https://esm.run/@scope/lib");\n'
    )
    result = check(ws, "splent_feature_label")
    assert codes(result, ERROR) == ["F-CDN"]
    assert "ships what it loads" in messages(result)


def test_the_product_templates_loading_from_another_origin_only_warn(ws):
    (ws / APP / "src" / APP / "templates" / "base.html").write_text(
        '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=X">'
    )
    result = check(ws)
    assert result.ok and codes(result, WARNING) == ["F-CDN"]


def _models(ws, csp):
    root = feature(ws, "models", package={"splent": {"schema": 1, "csp": csp}})
    (root / "src/splent_io/splent_feature_models/assets/js/scripts.js").write_text(
        'fetch("https://weights.example.org/m/v1/a.bin");\n'
    )
    return root


def test_a_host_the_feature_asks_for_in_splent_csp_is_no_cdn(ws):
    _models(ws, {"connect-src": ["https://*.example.org"]})
    result = check_product(
        str(ws),
        str(ws / APP),
        ["splent_feature_models"],
        csp_approvals={"models": ["connect-src https://*.example.org"]},
    )
    assert result.ok and not result.warnings, messages(result)


def test_what_the_product_does_not_approve_is_said(ws):
    _models(
        ws,
        {
            "script-src": ["'wasm-unsafe-eval'"],
            "connect-src": ["https://weights.example.org"],
        },
    )
    result = check_product(
        str(ws),
        str(ws / APP),
        ["splent_feature_models"],
        csp_approvals={"models": ["script-src 'wasm-unsafe-eval'"]},
    )
    assert result.ok
    assert codes(result, WARNING) == ["F-CSP-UNAPPROVED"]
    assert 'models = ["connect-src https://weights.example.org"]' in messages(result)


def test_a_product_without_the_table_approves_nothing(ws):
    _models(
        ws,
        {
            "connect-src": ["https://weights.example.org", "https://*.example.org"],
            "script-src": ["'wasm-unsafe-eval'"],
        },
    )
    result = check(ws, "splent_feature_models")
    assert codes(result, WARNING) == ["F-CSP-UNAPPROVED"]
    # One line per directive, as [tool.splent.csp] is written.
    assert (
        'models = ["connect-src https://weights.example.org https://*.example.org", '
        "\"script-src 'wasm-unsafe-eval'\"]" in messages(result)
    )


def test_a_source_the_policy_never_takes_fails_whoever_asks(ws):
    _models(
        ws, {"script-src": ["'unsafe-eval'"], "connect-src": ["https://*.example.org"]}
    )
    result = check_product(
        str(ws),
        str(ws / APP),
        ["splent_feature_models"],
        csp_approvals={"models": ["connect-src https://*.example.org", "img-src *"]},
    )
    assert codes(result, ERROR) == ["F-CSP-FORBIDDEN", "F-CSP-FORBIDDEN"]
    said = messages(result)
    assert "models asks for 'unsafe-eval' in script-src" in said
    assert '"img-src *"' in said


def test_an_approval_nobody_asks_for_is_said(ws):
    feature(ws, "plain", package={})
    result = check_product(
        str(ws),
        str(ws / APP),
        ["splent_feature_plain"],
        csp_approvals={
            "plain": ["img-src https://x.org"],
            "absent": ["img-src https://y.org"],
        },
    )
    assert codes(result, WARNING) == ["F-CSP-UNAPPROVED"]
    said = messages(result)
    assert "for absent, which is not a feature with frontend/" in said


def test_an_approval_for_a_feature_that_asks_from_its_code_is_said(ws):
    """csp.ask is in the feature's code, which no file declares: the
    approval may be what a page gets, so it is no warning."""
    feature(ws, "plain", package={})
    result = check_product(
        str(ws),
        str(ws / APP),
        ["splent_feature_plain"],
        csp_approvals={"plain": ["frame-src https://x.org"]},
    )
    assert result.ok and not result.warnings, messages(result)
    assert codes(result, INFO) == ["F-CSP-ASKED-IN-CODE"]
    assert "approves frame-src https://x.org for plain" in messages(result)
    assert "(csp.ask)" in messages(result)


# ── docker/frontend.lock.json ─────────────────────────────────────────


def test_the_lock_records_each_bundle_its_peers_and_the_legacy_features(ws):
    feature(
        ws,
        "rating",
        package={"peerDependencies": {"bootstrap": "^5.2.0"}},
        bundled=[("webpack", "5.112.2", "MIT")],
        version="0.6.0",
    )
    feature(ws, "wizard", legacy=True)
    result = check(
        ws, "splent-io/splent_feature_rating@v0.6.0", "splent_feature_wizard"
    )
    document = lock(result, {})
    entry = document["features"]["splent_feature_rating"]
    assert entry["version"] == "0.6.0"
    assert entry["distribution"] == "splent_feature_rating"
    assert entry["bundled"] == {"webpack": "5.112.2 MIT"}
    assert entry["peers"] == {
        "bootstrap": {"range": "^5.2.0", "provider": APP, "version": "5.2.0"}
    }
    assert entry["manifest_sha256"] == frontend.manifest_sha256(
        frontend.assets_dir(
            ws / ".splent_cache/features/splent_io/splent_feature_rating@v0.6.0",
            "splent_io",
            "splent_feature_rating",
        )
    )
    assert document["legacy"] == ["splent_feature_wizard"]
    assert document["shell"]["provides"]["bootstrap"]["version"] == "5.2.0"
    # Written the same way every time, for the CI that compares it.
    assert frontend_check.lock_text(document) == frontend_check.lock_text(
        lock(
            check(
                ws, "splent-io/splent_feature_rating@v0.6.0", "splent_feature_wizard"
            ),
            {},
        )
    )


def test_a_release_is_read_from_the_projection_its_tag_carries(ws):
    root = feature(ws, "charts", package={}, version="0.6.0")
    (root / "pyproject.toml").write_text(
        (root / "pyproject.toml").read_text() + "\n[tool.splent.contract.frontend]\n"
        'entries = ["charts"]\npeers = { bootstrap = "^5.2.0" }\nshell = {}\n'
        'provides = {}\nconsumes = {}\ncsp = {}\nbundled = { "chart.js" = "4.5.1 MIT" }\n'
        f'manifest_sha256 = "{frontend.manifest_sha256(frontend.assets_dir(root, "splent_io", "splent_feature_charts"))}"\n'
    )
    result = check(ws, "splent-io/splent_feature_charts@v0.6.0")
    assert result.ok, messages(result)
    entry = lock(result, {})["features"]["splent_feature_charts"]
    assert entry["bundled"] == {"chart.js": "4.5.1 MIT"}
    assert entry["peers"]["bootstrap"]["version"] == "5.2.0"
