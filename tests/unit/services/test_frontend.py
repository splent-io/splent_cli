"""A feature's own frontend/ and the SPLENT toolchain (SD-01).

Docker is never run here: the toolchain's steps are replaced by fakes that
write what the container would, and the docker commands are checked as
argument lists.
"""

import hashlib
import json
import re
import subprocess
from pathlib import Path

import click
import pytest

from splent_cli.services import frontend

FEATURE = "splent_feature_charts"
ASSETS = Path("src/splent_io") / FEATURE / "assets"


def _feature(root: Path, *, package=None, lock=True) -> Path:
    feature = root / FEATURE
    (feature / ASSETS / "js").mkdir(parents=True)
    (feature / ASSETS / "js" / "scripts.js").write_text(
        "import Chart from 'chart.js';\n"
    )
    (feature / "pyproject.toml").write_text(
        f'[project]\nname = "{FEATURE}"\nversion = "1.0.0"\n'
        'license = "LGPL-3.0-or-later"\n'
    )
    frontend.write_package(
        feature,
        package
        or frontend.new_package(
            "splent_io",
            FEATURE,
            license_="LGPL-3.0-or-later",
            dependencies={"chart.js": "4.5.1"},
        ),
    )
    if lock:
        (feature / "frontend" / "package-lock.json").write_text(
            '{"lockfileVersion": 3}\n'
        )
    return feature


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_build(feature: Path, *, mode="production", bundled=None, extra=None):
    """What splent-build leaves in assets/dist and assets/meta."""
    dist = feature / ASSETS / "dist"
    meta = feature / ASSETS / "meta"
    dist.mkdir(parents=True, exist_ok=True)
    meta.mkdir(parents=True, exist_ok=True)
    (dist / "charts.bundle.js").write_text("console.log(1)")
    bundled = bundled or [
        {"name": "chart.js", "version": "4.5.1", "license": "MIT", "origin": "feature"},
        {
            "name": "webpack",
            "version": "5.112.2",
            "license": "MIT",
            "origin": "toolchain",
        },
    ]
    lock = feature / "frontend" / "package-lock.json"
    manifest = {
        "schema": 1,
        "mode": mode,
        "entries": {
            "charts": {"type": "classic", "js": ["charts.bundle.js"], "css": []}
        },
        "files": {"charts.bundle.js": {"sha256": _sha(dist / "charts.bundle.js")}},
        "bundled": bundled,
        "peers": {},
        "shell": {"icons": "feather"},
        "provides": {},
        "consumes": {},
        "csp": {},
        "lock_sha256": _sha(lock) if lock.is_file() else None,
    }
    (meta / "manifest.json").write_text(json.dumps(manifest))
    if mode == "production":
        (meta / "third_party.json").write_text(
            json.dumps({"packages": bundled, "vendored": []})
        )
    for name, text in (extra or {}).items():
        (dist / name).write_text(text)
    return manifest


# ── Declaration ───────────────────────────────────────────────────────


def test_only_a_feature_with_frontend_package_json_declares_one(tmp_path):
    assert not frontend.declares(tmp_path)
    feature = _feature(tmp_path)
    assert frontend.declares(feature)


def test_a_new_package_is_private_with_the_toolchain_engines(tmp_path):
    pkg = frontend.new_package("splent_io", FEATURE, license_="GPL-3.0-or-later")
    assert pkg["name"] == "@splent-io/splent_feature_charts"
    assert pkg["private"] is True and "version" not in pkg
    assert pkg["license"] == "GPL-3.0-or-later"
    assert pkg["engines"] == {
        "node": f"^{frontend.TOOLCHAIN_NODE}",
        "npm": f"^{frontend.TOOLCHAIN_NPM}",
    }
    assert pkg["splent"] == {"schema": 1, "entries": {"charts": "./js/scripts.js"}}


def test_the_engines_are_the_versions_the_toolchain_image_has():
    dockerfile = (frontend.toolchain_context() / "Dockerfile.frontend").read_text()
    assert re.search(
        rf"^FROM node:{re.escape(frontend.TOOLCHAIN_NODE)}-", dockerfile, re.M
    )
    assert f"ARG NPM_VERSION={frontend.TOOLCHAIN_NPM}" in dockerfile
    assert re.search(r"^FROM \S+@sha256:[0-9a-f]{64}$", dockerfile, re.M), (
        "the base image is pinned by digest"
    )


def test_the_namespace_is_the_org_folder_under_src(tmp_path):
    feature = _feature(tmp_path)
    assert frontend.namespace_of(feature, FEATURE) == "splent_io"
    assert frontend.namespace_of(feature, "splent_feature_other") is None


# ── The toolchain image ───────────────────────────────────────────────


def _toolchain(tmp_path, monkeypatch) -> Path:
    images = tmp_path / "images"
    (images / "frontend" / "splent").mkdir(parents=True)
    (images / "Dockerfile.frontend").write_text("FROM node\n")
    (images / "frontend" / "package.json").write_text("{}")
    (images / "frontend" / "splent" / "preset.js").write_text("// preset")
    monkeypatch.setattr(frontend, "toolchain_context", lambda: images)
    return images


def test_the_image_is_named_after_the_content_it_is_built_from(tmp_path, monkeypatch):
    images = _toolchain(tmp_path, monkeypatch)
    first = frontend.toolchain_image()
    assert re.fullmatch(r"splent-frontend:[0-9a-f]{16}", first)
    assert frontend.toolchain_image() == first
    (images / "frontend" / "splent" / "preset.js").write_text("// another preset")
    assert frontend.toolchain_image() != first


def test_node_modules_of_the_context_do_not_change_the_image(tmp_path, monkeypatch):
    images = _toolchain(tmp_path, monkeypatch)
    first = frontend.toolchain_digest()
    (images / "frontend" / "node_modules" / "x").mkdir(parents=True)
    (images / "frontend" / "node_modules" / "x" / "index.js").write_text("1")
    assert frontend.toolchain_digest() == first


def test_a_cli_without_the_context_says_where_it_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(frontend, "toolchain_context", lambda: tmp_path / "none")
    with pytest.raises(click.ClickException, match="splent_cli/toolchain"):
        frontend.toolchain_digest()


def test_the_context_is_package_data_a_wheel_carries():
    """A CLI installed from PyPI builds the image too: the Dockerfile and its
    context live in the package, and pyproject.toml ships them."""
    import tomllib

    import splent_cli

    package = Path(splent_cli.__file__).parent
    assert frontend.toolchain_context() == package / "toolchain"
    assert (package / "toolchain" / "Dockerfile.frontend").is_file()
    assert (package / "toolchain" / "frontend" / "splent" / "preset.js").is_file()
    pyproject = tomllib.loads((package.parents[1] / "pyproject.toml").read_text())
    data = pyproject["tool"]["setuptools"]["package-data"]["splent_cli"]
    assert "toolchain/**/*" in data


def test_the_registry_says_which_singletons_the_shell_provides():
    registry = frontend.singletons()
    assert registry["bootstrap"] == {
        "provider": "shell",
        "global": "bootstrap",
        "capability": "bootstrap",
        "reason": "its data-API listens on document",
    }
    # One feature bundles it, and it is no global anyone takes as a peer.
    assert registry["dropzone"]["provider"] == "feature"
    assert "global" not in registry["dropzone"]


def test_the_image_is_built_once_and_reused_by_its_label(tmp_path, monkeypatch):
    _toolchain(tmp_path, monkeypatch)
    monkeypatch.setattr(frontend, "require_docker", lambda: None)
    digest = frontend.toolchain_digest()
    calls = []
    built = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["docker", "image", "inspect"]:
            label = digest if built else ""
            return subprocess.CompletedProcess(args, 0 if label else 1, label, "")
        if args[1] == "build":
            built.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(frontend.subprocess, "run", fake_run)
    image = frontend.ensure_toolchain(echo=lambda text: None)
    assert any(c[1] == "build" and f"SPLENT_TOOLCHAIN={digest}" in c for c in calls)
    calls.clear()
    assert frontend.ensure_toolchain(echo=lambda text: None) == image
    assert not any(c[1] == "build" for c in calls)


# ── Paths and docker run ──────────────────────────────────────────────


def test_a_path_of_the_workspace_is_named_as_the_host_names_it(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    monkeypatch.setenv("SPLENT_HOST_PROJECT_DIR", "/home/someone/workspace")
    (tmp_path / FEATURE / "frontend").mkdir(parents=True)
    assert (
        frontend.host_path(tmp_path / FEATURE / "frontend")
        == f"/home/someone/workspace/{FEATURE}/frontend"
    )


def test_on_the_host_a_path_is_its_own(tmp_path, monkeypatch):
    monkeypatch.setattr(frontend, "_on_host", lambda: True)
    assert frontend.host_path(tmp_path) == str(tmp_path.resolve())


def test_the_build_runs_offline_with_read_only_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(frontend, "host_path", lambda p: str(p))
    monkeypatch.setattr(frontend, "_owner", lambda: (1000, 1000))
    feature = _feature(tmp_path)
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(frontend.subprocess, "run", fake_run)
    frontend.build(feature, "splent_io", FEATURE, mode="production", image="img:1")
    args = seen["args"]
    assert args[:3] == ["docker", "run", "--rm"]
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("--user") + 1] == "1000:1000"
    volumes = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
    assert f"{feature / 'frontend'}:/w/frontend:ro" in volumes
    assert f"{feature / 'src'}:/w/src:ro" in volumes
    assert any(v.endswith(f"/w/{ASSETS.as_posix()}/dist") for v in volumes)
    assert any(v.endswith(f"/w/{ASSETS.as_posix()}/meta") for v in volumes)
    assert args[-7:] == [
        "splent-build",
        "--feature",
        FEATURE,
        "--assets",
        f"/w/{ASSETS.as_posix()}",
        "--mode",
        "production",
    ]


def test_npm_has_the_network_and_only_frontend(tmp_path, monkeypatch):
    monkeypatch.setattr(frontend, "host_path", lambda p: str(p))
    monkeypatch.setattr(frontend, "_owner", lambda: (1000, 1000))
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    feature = _feature(tmp_path)
    seen = {}
    monkeypatch.setattr(
        frontend.subprocess,
        "run",
        lambda args, **kw: seen.setdefault("args", args)
        and subprocess.CompletedProcess(args, 0, "", ""),
    )
    frontend.npm(feature, ["ls"], image="img:1")
    args = seen["args"]
    assert "--network" not in args
    volumes = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
    assert volumes[0] == f"{feature / 'frontend'}:/w/frontend"
    assert args[-2:] == ["npm", "ls"]


def test_install_runs_only_when_the_lock_changed(tmp_path, monkeypatch):
    feature = _feature(tmp_path)
    runs = []

    def fake_npm(root, args, **kwargs):
        runs.append(args)
        (Path(root) / "frontend" / "node_modules").mkdir(exist_ok=True)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(frontend, "npm", fake_npm)
    frontend.install(feature, image="img", echo=lambda t: None)
    frontend.install(feature, image="img", echo=lambda t: None)
    assert len(runs) == 1 and runs[0][:3] == ["ci", "--omit=peer", "--ignore-scripts"]
    (feature / "frontend" / "package-lock.json").write_text(
        '{"lockfileVersion": 3, "x": 1}'
    )
    frontend.install(feature, image="img", echo=lambda t: None)
    frontend.install(feature, image="img", force=True, echo=lambda t: None)
    assert len(runs) == 3


def test_a_lock_out_of_step_names_its_cause_and_the_fix(tmp_path, monkeypatch):
    """npm says why first and prints the usage of ci after it: the cause is
    what the error shows, with the command that writes the lock again."""
    feature = _feature(tmp_path)
    said = (
        "npm error code EUSAGE\nnpm error\nnpm error `npm ci` can only install "
        "packages when your package.json and package-lock.json are in sync.\n"
        "npm error\nnpm error Missing: bootstrap@5.3.8 from lock file\n"
        + "npm error   --install-links\n"
        * 30
    )
    monkeypatch.setattr(
        frontend,
        "npm",
        lambda root, args, **k: subprocess.CompletedProcess(args, 1, "", said),
    )
    with pytest.raises(click.ClickException) as raised:
        frontend.install(feature, image="img", echo=lambda t: None)
    message = raised.value.format_message()
    assert "Missing: bootstrap@5.3.8 from lock file" in message
    assert "splent feature:npm charts install writes it again" in message


def test_dependencies_without_a_lock_are_refused(tmp_path):
    feature = _feature(tmp_path, lock=False)
    with pytest.raises(click.ClickException, match="package-lock.json is missing"):
        frontend.install(feature, image="img")


def test_no_dependencies_and_no_lock_install_nothing(tmp_path, monkeypatch):
    feature = _feature(
        tmp_path,
        package=frontend.new_package("splent_io", FEATURE, license_="MIT", entries={}),
        lock=False,
    )
    monkeypatch.setattr(frontend, "npm", lambda *a, **k: pytest.fail("npm ran"))
    frontend.install(feature, image="img")


# ── Verify ────────────────────────────────────────────────────────────


def test_a_build_matches_its_manifest(tmp_path):
    feature = _feature(tmp_path)
    _write_build(feature)
    assert frontend.verify(feature, "splent_io", FEATURE, production=True) == []


def test_verify_finds_a_changed_file_an_extra_file_and_a_new_lock(tmp_path):
    feature = _feature(tmp_path)
    _write_build(feature, extra={"stray.js": "x"})
    (feature / ASSETS / "dist" / "charts.bundle.js").write_text("changed")
    (feature / "frontend" / "package-lock.json").write_text("{}")
    problems = frontend.verify(feature, "splent_io", FEATURE)
    assert any("charts.bundle.js changed" in p for p in problems)
    assert any("stray.js is not in the manifest" in p for p in problems)
    assert any("package-lock.json changed" in p for p in problems)


def test_the_bytecode_pip_writes_into_a_bundle_is_no_file_of_it(tmp_path):
    """pip compiles the .py a bundle ships to the browser (generator's pyodide
    wrapper) where it installs it, and the image's verify refused it."""
    feature = _feature(tmp_path)
    _write_build(feature)
    cache = feature / ASSETS / "dist" / "pyodide" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "wrapper.cpython-313.pyc").write_bytes(b"\x00")

    assert frontend.verify(feature, "splent_io", FEATURE, production=True) == []


def test_a_release_needs_a_production_build(tmp_path):
    feature = _feature(tmp_path)
    _write_build(feature, mode="development")
    assert frontend.verify(feature, "splent_io", FEATURE) == []
    assert (
        "not a production one"
        in frontend.verify(feature, "splent_io", FEATURE, production=True)[0]
    )


def test_no_manifest_is_a_bundle_never_built(tmp_path):
    feature = _feature(tmp_path)
    assert "never built" in frontend.verify(feature, "splent_io", FEATURE)[0]


# ── Contract projection and SBOM ──────────────────────────────────────


def test_the_contract_projects_the_manifest(tmp_path):
    feature = _feature(tmp_path)
    _write_build(feature)
    projection = frontend.contract_projection(feature, feature / ASSETS.parent)
    raw = (feature / ASSETS / "meta" / "manifest.json").read_bytes()
    assert projection == {
        "entries": ["charts"],
        "peers": {},
        "shell": {"icons": "feather"},
        "provides": {},
        "consumes": {},
        "csp": {},
        "bundled": {"chart.js": "4.5.1 MIT", "webpack": "5.112.2 MIT"},
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
    }


def test_a_legacy_feature_projects_nothing(tmp_path):
    feature = tmp_path / "legacy"
    (feature / "src" / "splent_io" / "legacy" / "assets" / "meta").mkdir(parents=True)
    (
        feature / "src" / "splent_io" / "legacy" / "assets" / "meta" / "manifest.json"
    ).write_text("{}")
    assert frontend.contract_projection(feature, feature / "src/splent_io/legacy") == {}


def test_the_sbom_is_cyclonedx_with_one_component_per_package():
    document = frontend.sbom(
        {
            "packages": [
                {
                    "name": "@kurkle/color",
                    "version": "0.3.4",
                    "license": "MIT",
                    "origin": "feature",
                },
                {
                    "name": "jszip",
                    "version": "3.10.1",
                    "license": "(MIT OR GPL-3.0-or-later)",
                },
            ],
            "vendored": [],
        },
        package_name=FEATURE,
        version="1.2.0",
        license_="LGPL-3.0-or-later",
    )
    assert document["bomFormat"] == "CycloneDX" and document["specVersion"] == "1.5"
    assert document["metadata"]["component"]["version"] == "1.2.0"
    color, jszip = document["components"]
    assert color["purl"] == "pkg:npm/%40kurkle/color@0.3.4"
    assert color["licenses"] == [{"license": {"id": "MIT"}}]
    assert jszip["licenses"] == [{"expression": "(MIT OR GPL-3.0-or-later)"}]


# ── The release build ─────────────────────────────────────────────────


def _fake_toolchain(monkeypatch, *, bundled=None, audit=None, build_ok=True):
    monkeypatch.setattr(frontend, "ensure_toolchain", lambda echo=None: "img:1")
    monkeypatch.setattr(frontend, "install", lambda *a, **k: None)
    monkeypatch.setattr(frontend, "audit", lambda *a, **k: audit or frontend.Audit())

    def fake_build(root, namespace, name, **kwargs):
        if build_ok:
            _write_build(Path(root), bundled=bundled)
        return subprocess.CompletedProcess([], 0 if build_ok else 1, "built", "")

    monkeypatch.setattr(frontend, "build", fake_build)


def test_a_clean_release_build_ships_dist_meta_and_an_sbom(tmp_path, monkeypatch):
    feature = _feature(tmp_path)
    (feature / ASSETS / "dist").mkdir(parents=True)
    (feature / ASSETS / "dist" / "old.bundle.js").write_text("stale")
    _fake_toolchain(monkeypatch)
    built = frontend.release_build(feature, "splent_io", FEATURE, "1.2.0")
    assert built.problems == []
    assert f"{ASSETS.as_posix()}/meta/sbom.cdx.json" in built.files
    assert f"{ASSETS.as_posix()}/dist/charts.bundle.js" in built.files
    assert not (feature / ASSETS / "dist" / "old.bundle.js").exists()
    sbom = json.loads((feature / ASSETS / "meta" / "sbom.cdx.json").read_text())
    assert sbom["metadata"]["component"]["version"] == "1.2.0"


def test_a_gpl_package_in_an_lgpl_feature_stops_the_release(tmp_path, monkeypatch):
    feature = _feature(tmp_path)
    _fake_toolchain(
        monkeypatch,
        bundled=[
            {"name": "tinymce", "version": "8.9.1", "license": "GPL-2.0-or-later"}
        ],
    )
    built = frontend.release_build(feature, "splent_io", FEATURE, "1.2.0")
    assert any(p.startswith("licence: tinymce 8.9.1") for p in built.problems)


def test_audit_stops_at_critical_and_warns_at_high(tmp_path, monkeypatch):
    feature = _feature(tmp_path)
    found = frontend.Audit(
        ran=True,
        counts={"critical": 1, "high": 1, "total": 2},
        findings=[("bad", "critical"), ("risky", "high")],
    )
    _fake_toolchain(monkeypatch, audit=found)
    built = frontend.release_build(feature, "splent_io", FEATURE, "1.2.0")
    assert "npm audit: bad has a critical vulnerability" in built.problems
    assert "npm audit: risky has a high vulnerability" in built.warnings


def test_an_audit_that_cannot_run_stops_the_release(tmp_path, monkeypatch):
    feature = _feature(tmp_path)
    _fake_toolchain(monkeypatch, audit=frontend.Audit(error="ENOTFOUND registry"))
    built = frontend.release_build(feature, "splent_io", FEATURE, "1.2.0")
    assert "npm audit could not run: ENOTFOUND registry" in built.problems


def test_a_failed_build_is_reported_with_its_output(tmp_path, monkeypatch):
    feature = _feature(tmp_path)
    _fake_toolchain(monkeypatch, build_ok=False)
    built = frontend.release_build(feature, "splent_io", FEATURE, "1.2.0")
    assert built.problems == ["the production build failed"] and built.output == "built"


def test_the_audit_report_is_read_from_npm_json(tmp_path, monkeypatch):
    feature = _feature(tmp_path)
    report = {
        "vulnerabilities": {"lodash": {"severity": "high"}},
        "metadata": {"vulnerabilities": {"high": 1, "total": 1}},
    }
    monkeypatch.setattr(
        frontend,
        "npm",
        lambda *a, **k: subprocess.CompletedProcess([], 1, json.dumps(report), ""),
    )
    found = frontend.audit(feature, image="img")
    assert found.ran and found.findings == [("lodash", "high")]
    assert found.counts["total"] == 1


# ── The SPLENT plugin ─────────────────────────────────────────────────

_THIRD_PARTY = r"""
const { SplentPlugin } = require(process.argv[2]);
const [frontend, dir] = [process.argv[3], process.argv[4]];
const pkg = JSON.parse(require("fs").readFileSync(frontend + "/package.json", "utf8"));
const plugin = new SplentPlugin({ frontend, assets: "", feature: "f", mode: "production", pkg });
const bundled = [{ name: "parser", version: "0.5.0", license: null, origin: "feature", dir }];
try {
  process.stdout.write(JSON.stringify(plugin.thirdParty(bundled)));
} catch (error) {
  process.stdout.write(JSON.stringify({ error: error.message }));
}
"""


def _third_party(tmp_path, license_texts):
    import shutil

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    frontend_dir = tmp_path / "frontend"
    (frontend_dir / "licenses").mkdir(parents=True, exist_ok=True)
    (frontend_dir / "licenses" / "parser.LICENSE").write_text("LGPL-3.0 text\n")
    (frontend_dir / "package.json").write_text(
        json.dumps({"splent": {"licenseTexts": license_texts}})
    )
    package = frontend_dir / "node_modules" / "parser"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"name": "parser", "version": "0.5.0"}')
    harness = tmp_path / "harness.js"
    harness.write_text(_THIRD_PARTY)
    plugin = frontend.toolchain_context() / "frontend" / "splent" / "plugin.js"
    result = subprocess.run(
        [node, str(harness), str(plugin), str(frontend_dir), str(package)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_a_package_published_without_its_licence_takes_the_one_the_feature_keeps(
    tmp_path,
):
    found = _third_party(tmp_path, {"parser": "licenses/parser.LICENSE"})
    assert found["packages"][0]["texts"] == {"parser.LICENSE": "LGPL-3.0 text\n"}


def test_a_licence_text_outside_frontend_stops_the_build(tmp_path):
    found = _third_party(tmp_path, {"parser": "../../etc/passwd"})
    assert "not a file in frontend/" in found["error"]


_PROVIDES = r"""
const { providesSingleton } = require(process.argv[2]);
const registry = JSON.parse(require("fs").readFileSync(process.argv[3], "utf8"));
const cases = JSON.parse(process.argv[4]);
process.stdout.write(
  JSON.stringify(cases.map(([name, provides]) => providesSingleton(provides, registry[name])))
);
"""


def test_the_plugin_lets_only_the_shell_bundle_its_singletons(tmp_path):
    import shutil

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(_PROVIDES)
    splent = frontend.toolchain_context() / "frontend" / "splent"
    cases = [
        ["bootstrap", {"bootstrap": {"kind": "lib", "global": "bootstrap"}}],
        ["bootstrap", {}],
        ["bootstrap", {"bootstrap": {"kind": "lib", "global": "Bootstrap"}}],
        ["feather-icons", {"icons": {"kind": "icons", "global": "feather"}}],
        ["feather-icons", {"icons": {"kind": "icons", "set": "feather"}}],
    ]
    result = subprocess.run(
        [
            node,
            str(harness),
            str(splent / "plugin.js"),
            str(splent / "singletons.json"),
            json.dumps(cases),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [True, False, False, True, False]


_LINT = r"""
const { pageGlobals, suppressions } = require(process.argv[2]);
const registry = JSON.parse(require("fs").readFileSync(process.argv[3], "utf8"));
const shell = Object.fromEntries(
  Object.entries(registry).filter(([, s]) => s.provider === "shell")
);
const [pkg, text] = JSON.parse(process.argv[4]);
process.stdout.write(
  JSON.stringify({ page: pageGlobals(pkg, shell), suppressed: suppressions(text) })
);
"""


def _lint(tmp_path, pkg, text=""):
    import shutil

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path / "lint_harness.js"
    harness.write_text(_LINT)
    splent = frontend.toolchain_context() / "frontend" / "splent"
    result = subprocess.run(
        [
            node,
            str(harness),
            str(splent / "lint.js"),
            str(splent / "singletons.json"),
            json.dumps([pkg, text]),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_the_page_globals_a_feature_reads_are_the_ones_it_declares(tmp_path):
    found = _lint(
        tmp_path,
        {
            "peerDependencies": {"bootstrap": "^5.2.0"},
            "splent": {
                "shell": {"icons": "feather"},
                "provides": {"Editor": {"kind": "lib", "global": "Editor"}},
                "consumes": {"SPLENT.uploads.upload": {"feature": "uploads"}},
            },
        },
    )["page"]
    assert sorted(found) == ["Editor", "SPLENT", "bootstrap", "feather"]


def test_nothing_declared_is_the_splent_runtime_alone(tmp_path):
    assert list(_lint(tmp_path, {})["page"]) == ["SPLENT"]


def test_another_icon_set_does_not_declare_feather(tmp_path):
    found = _lint(tmp_path, {"splent": {"shell": {"icons": "bootstrap-icons"}}})
    assert "feather" not in found["page"]


def test_a_splent_global_line_adds_a_name_with_its_reason(tmp_path):
    text = "// splent-global: Plotly drawn by the product's layout\n// splent-global: Bare\n"
    found = _lint(tmp_path, {}, text)["suppressed"]
    assert found["names"] == {"Plotly": "drawn by the product's layout"}
    assert found["problems"] == [
        {"line": 2, "message": "splent-global: Bare gives no reason"}
    ]


# ── Vendored files ────────────────────────────────────────────────────

_PURE = "parser-2.5.0-py3-none-any.whl"
_PYODIDE = "solver-1.8-cp312-cp312-pyodide_2024_0_wasm32.whl"


def _args(entry, filename, tmp_path):
    return frontend._pip_download_args(entry, filename, tmp_path)


def test_a_pure_wheel_is_fetched_from_pypi_for_any_platform(tmp_path):
    args = _args(
        {"name": "parser", "version": "2.5.0", "source": "pypi"}, _PURE, tmp_path
    )
    assert args[1:4] == ["-m", "pip", "download"]
    assert "--no-deps" in args and args[args.index("--only-binary") + 1] == ":all:"
    assert args[args.index("--platform") + 1] == "any"
    assert "--python-version" not in args
    assert args[-1] == "parser==2.5.0"


def test_a_wheel_built_for_pyodide_is_fetched_for_its_platform(tmp_path):
    url = f"https://example.org/full/{_PYODIDE}"
    args = _args(
        {"name": "solver", "version": "1.8", "source": url}, _PYODIDE, tmp_path
    )
    assert args[args.index("--platform") + 1] == "pyodide_2024_0_wasm32"
    assert args[args.index("--implementation") + 1] == "cp"
    assert args[args.index("--python-version") + 1] == "3.12"
    assert args[args.index("--abi") + 1] == "cp312"
    assert args[-1] == url


@pytest.mark.parametrize(
    "entry, filename, said",
    [
        ({"name": "lib", "source": "pypi"}, "lib.min.js", "no wheel"),
        (
            {"name": "lib", "source": "http://example.org/x.whl"},
            _PURE,
            "pypi or the https",
        ),
    ],
)
def test_what_pip_cannot_fetch_is_refused(tmp_path, entry, filename, said):
    with pytest.raises(click.ClickException, match=said):
        _args(entry, filename, tmp_path)


def _vendoring(tmp_path, entries) -> Path:
    pkg = frontend.new_package("splent_io", FEATURE, license_="GPL-3.0-or-later")
    pkg["splent"]["vendored"] = entries
    return _feature(tmp_path, package=pkg, lock=False)


def _fake_pip(monkeypatch, content=b"wheel bytes"):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        dest = Path(args[args.index("--dest") + 1])
        (dest / _PURE).write_bytes(content)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(frontend.subprocess, "run", run)
    return calls


def _entry(sha256, **extra):
    return {
        "name": "parser",
        "version": "2.5.0",
        "license": "GPL-3.0-only",
        "source": "pypi",
        "path": f"dist/runtime/{_PURE}",
        "sha256": sha256,
        **extra,
    }


def test_a_vendored_wheel_is_fetched_once_and_checked(tmp_path, monkeypatch):
    sha = hashlib.sha256(b"wheel bytes").hexdigest()
    feature = _vendoring(tmp_path, [_entry(sha)])
    calls = _fake_pip(monkeypatch)
    frontend.fetch_vendored(feature, echo=lambda text: None)
    fetched = feature / "frontend" / "vendored" / _PURE
    assert fetched.read_bytes() == b"wheel bytes"
    frontend.fetch_vendored(feature, echo=lambda text: None)
    assert len(calls) == 1
    frontend.fetch_vendored(feature, force=True, echo=lambda text: None)
    assert len(calls) == 2


def test_a_fetched_wheel_with_another_sha256_stops_the_build(tmp_path, monkeypatch):
    feature = _vendoring(tmp_path, [_entry("0" * 64)])
    _fake_pip(monkeypatch)
    with pytest.raises(click.ClickException, match="another sha256"):
        frontend.fetch_vendored(feature, echo=lambda text: None)
    assert not (feature / "frontend" / "vendored" / _PURE).exists()


def test_a_wheel_the_feature_keeps_is_checked_not_fetched(tmp_path, monkeypatch):
    feature = _vendoring(tmp_path, [])
    kept = feature / "frontend" / "wheels" / _PURE
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"own build")
    sha = hashlib.sha256(b"own build").hexdigest()
    pkg = frontend.package(feature)
    pkg["splent"]["vendored"] = [_entry(sha, **{"from": f"wheels/{_PURE}"})]
    frontend.write_package(feature, pkg)
    monkeypatch.setattr(
        frontend.subprocess, "run", lambda *a, **k: pytest.fail("fetched")
    )
    frontend.fetch_vendored(feature, echo=lambda text: None)
    kept.write_bytes(b"changed")
    with pytest.raises(click.ClickException, match="not the file its sha256 names"):
        frontend.fetch_vendored(feature, echo=lambda text: None)


def test_a_vendored_file_outside_dist_is_left_to_the_repository(tmp_path, monkeypatch):
    entry = _entry("0" * 64)
    entry["path"] = "vendor/parser.js"
    feature = _vendoring(tmp_path, [entry])
    monkeypatch.setattr(
        frontend.subprocess, "run", lambda *a, **k: pytest.fail("fetched")
    )
    frontend.fetch_vendored(feature, echo=lambda text: None)


_WHEEL_LICENSES = r"""
const { wheelLicenses } = require(process.argv[2]);
process.stdout.write(JSON.stringify(wheelLicenses(process.argv[3])));
"""


def test_the_plugin_reads_the_licence_a_wheel_carries(tmp_path):
    import shutil
    import zipfile

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    wheel = tmp_path / _PURE
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as whl:
        whl.writestr("parser/__init__.py", "x = 1\n")
        whl.writestr("parser-2.5.0.dist-info/METADATA", "Name: parser\n")
        whl.writestr("parser-2.5.0.dist-info/licenses/LICENSE", "GPL text\n" * 50)
        whl.writestr("parser-2.5.0.dist-info/COPYING", "stored\n")
        whl.writestr("parser/vendored/LICENSE", "not the wheel's own\n")
    harness = tmp_path / "wheel_harness.js"
    harness.write_text(_WHEEL_LICENSES)
    plugin = frontend.toolchain_context() / "frontend" / "splent" / "plugin.js"
    result = subprocess.run(
        [node, str(harness), str(plugin), str(wheel)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "parser-2.5.0.dist-info/licenses/LICENSE": "GPL text\n" * 50,
        "parser-2.5.0.dist-info/COPYING": "stored\n",
    }


def test_a_package_takes_every_licence_file_the_feature_keeps_for_it(tmp_path):
    (tmp_path / "frontend" / "licenses").mkdir(parents=True)
    (tmp_path / "frontend" / "licenses" / "runtime.NOTICE").write_text("notice\n")
    found = _third_party(
        tmp_path, {"parser": ["licenses/parser.LICENSE", "licenses/runtime.NOTICE"]}
    )
    assert found["packages"][0]["texts"] == {
        "parser.LICENSE": "LGPL-3.0 text\n",
        "runtime.NOTICE": "notice\n",
    }
