"""feature:sync-template and feature:drift act on the copy the developer edits.

The editable copy at the workspace root comes first. A versioned snapshot in
.splent_cache is immutable, so sync-template refuses it and points to
feature:unlock; drift may read one, picked by the product's pin or by
semantic version, never by string order.
"""

from pathlib import Path

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_drift as fd
from splent_cli.commands.feature import feature_sync_template as fst
from splent_cli.utils import feature_resolution as fres

NAME = "splent_feature_auth"
ORG = "splent_io"
STALE = "# stale gitignore\n"


def _feature(root: Path, editable: bool = True) -> Path:
    pkg = root / "src" / ORG / NAME
    pkg.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "x"\n\n[tool.splent.contract]\n'
    )
    (root / ".gitignore").write_text(STALE)
    return root


@pytest.fixture
def ws(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    app = workspace / "my_app"
    app.mkdir(parents=True)
    (app / "pyproject.toml").write_text(
        '[project]\nname = "my_app"\n\n[tool.splent]\nfeatures = []\n'
    )
    monkeypatch.setenv("WORKING_DIR", str(workspace))
    monkeypatch.setenv("SPLENT_APP", "my_app")
    return workspace


def _snapshot(ws: Path, version: str) -> Path:
    return _feature(ws / ".splent_cache" / "features" / ORG / f"{NAME}@{version}")


def _pin(ws: Path, entry: str) -> None:
    (ws / "my_app" / "pyproject.toml").write_text(
        f'[project]\nname = "my_app"\n\n[tool.splent]\nfeatures = ["{entry}"]\n'
    )


def _sync(args, input_text=None):
    return CliRunner().invoke(
        fst.feature_sync_template, args, input=input_text, catch_exceptions=False
    )


def _drift(args):
    return CliRunner().invoke(fd.feature_drift, args, catch_exceptions=False)


def test_sync_template_targets_workspace_root(ws):
    root = _feature(ws / NAME)
    old = _snapshot(ws, "v1.9.0")
    new = _snapshot(ws, "v1.10.0")
    result = _sync([NAME, "--yes"])
    assert result.exit_code == 0, result.output
    assert (root / ".gitignore").read_text() != STALE
    assert (old / ".gitignore").read_text() == STALE
    assert (new / ".gitignore").read_text() == STALE


def test_sync_template_refuses_pinned_snapshot(ws):
    snap = _snapshot(ws, "v1.9.0")
    result = _sync([NAME, "--yes"])
    assert result.exit_code == 1
    assert "feature:unlock" in result.output
    assert (snap / ".gitignore").read_text() == STALE


def test_sync_template_refuses_an_explicit_version(ws):
    _feature(ws / NAME)
    snap = _snapshot(ws, "v1.9.0")
    result = _sync([f"{NAME}@v1.9.0", "--yes"])
    assert result.exit_code == 1
    assert "feature:unlock" in result.output
    assert (snap / ".gitignore").read_text() == STALE


def test_sync_template_reports_write_errors(ws, monkeypatch):
    _feature(ws / NAME)

    def _deny(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "write_text", _deny)
    result = _sync([NAME, "--yes"])
    assert result.exit_code == 1
    assert "Permission denied" in result.output
    assert "Traceback" not in result.output


def test_drift_resolves_root_editable(ws):
    root = _feature(ws / NAME)
    _snapshot(ws, "v1.9.0")
    found = fres.resolve_feature_dir(NAME, ws)
    assert found is not None and found[0] == root
    result = _drift([NAME])
    assert result.exit_code == 0, result.output
    assert "line(s) changed" in result.output


def test_drift_finds_a_root_only_feature(ws):
    other = "splent_feature_notes"
    pkg = ws / other / "src" / ORG / other
    pkg.mkdir(parents=True)
    (ws / other / "pyproject.toml").write_text(
        '[project]\nname = "x"\n\n[tool.splent.contract]\n'
    )
    found = fres.resolve_feature_dir(other, ws)
    assert found is not None and found[0] == ws / other


def test_drift_picks_snapshot_by_semver(ws):
    _snapshot(ws, "v1.9.0")
    newest = _snapshot(ws, "v1.10.0")
    found = fres.resolve_feature_dir(NAME, ws)
    assert found is not None and found[0] == newest


def test_drift_prefers_the_product_pin(ws):
    pinned = _snapshot(ws, "v1.9.0")
    _snapshot(ws, "v1.10.0")
    _pin(ws, f"splent-io/{NAME}@v1.9.0")
    found = fres.resolve_feature_dir(NAME, ws)
    assert found is not None and found[0] == pinned


def test_drift_reads_an_explicit_version(ws):
    _feature(ws / NAME)
    pinned = _snapshot(ws, "v1.9.0")
    found = fres.resolve_feature_dir(f"{NAME}@v1.9.0", ws)
    assert found is not None and found[0] == pinned
    assert fres.resolve_feature_dir(f"{NAME}@v9.9.9", ws) is None


@pytest.mark.parametrize("ref", ["auth", "splent-io/auth", "splent_io/auth"])
def test_drift_takes_a_short_name(ws, ref):
    """Only feature:contract accepted one; drift looked for a directory
    called auth and reported the feature missing."""
    _feature(ws / NAME)
    result = _drift([ref])
    assert result.exit_code == 0, result.output
    assert f"Drift report for {ORG}/{NAME}" in result.output


def test_sync_template_takes_a_short_name(ws):
    root = _feature(ws / NAME)
    result = _sync(["auth", "--yes"])
    assert result.exit_code == 0, result.output
    assert (root / ".gitignore").read_text() != STALE


def test_a_short_name_reaches_a_snapshot_and_its_version(ws):
    _snapshot(ws, "v1.9.0")
    newest = _snapshot(ws, "v1.10.0")
    assert fres.resolve_feature_ref("auth", ws)[0] == newest
    assert fres.resolve_feature_ref("splent-io/auth@v1.9.0", ws)[0] == (
        ws / ".splent_cache" / "features" / ORG / f"{NAME}@v1.9.0"
    )


def test_drift_reports_a_missing_feature(ws):
    result = _drift(["splent_feature_nope"])
    assert result.exit_code == 1
    assert "not found" in result.output


# ── Review 2: the target never leaves a feature copy ──────────────────────

PRODUCT_GITIGNORE = "product secrets ignore\n.env\n"


@pytest.mark.parametrize(
    "ident",
    [
        "splent_io/../../../my_app",
        "splent_io/..",
        "splent_io/.",
        "../my_app",
        "splent_io/sub/dir",
        "splent_io/",
    ],
)
def test_sync_template_refuses_a_path_like_identifier(ws, ident):
    (ws / "my_app" / ".gitignore").write_text(PRODUCT_GITIGNORE)
    (ws / ".splent_cache" / "features" / ORG / "sub" / "dir").mkdir(parents=True)
    result = _sync([ident, "--yes"])
    assert result.exit_code != 0, result.output
    assert (ws / "my_app" / ".gitignore").read_text() == PRODUCT_GITIGNORE
    cache = ws / ".splent_cache" / "features"
    assert not (cache / ".gitignore").exists()
    assert not (cache / ORG / ".gitignore").exists()
    assert not (cache / ORG / "sub" / "dir" / ".gitignore").exists()


def test_sync_template_refuses_a_root_symlink_into_a_snapshot(ws):
    snap = _snapshot(ws, "v1.0.0")
    (ws / NAME).symlink_to(snap, target_is_directory=True)
    result = _sync([NAME, "--yes"])
    assert result.exit_code == 1, result.output
    assert "Refusing to write" in result.output
    assert (snap / ".gitignore").read_text() == STALE


def test_resolver_ignores_a_legacy_cache_symlink_out_of_the_workspace(ws):
    (ws / "my_app" / ".gitignore").write_text(PRODUCT_GITIGNORE)
    ns_dir = ws / ".splent_cache" / "features" / ORG
    ns_dir.mkdir(parents=True)
    (ns_dir / NAME).symlink_to(ws / "my_app", target_is_directory=True)
    assert fres.resolve_feature_dir(NAME, ws) is None
    result = _sync([NAME, "--yes"])
    assert result.exit_code == 1
    assert (ws / "my_app" / ".gitignore").read_text() == PRODUCT_GITIGNORE


def test_sync_template_still_updates_a_legacy_cache_copy(ws):
    legacy = _feature(ws / ".splent_cache" / "features" / ORG / NAME)
    result = _sync([NAME, "--yes"])
    assert result.exit_code == 0, result.output
    assert (legacy / ".gitignore").read_text() != STALE


def test_writable_feature_dir(ws):
    cache = ws / ".splent_cache" / "features" / ORG
    (cache / NAME).mkdir(parents=True)
    (cache / f"{NAME}@v1.0.0").mkdir()
    # A feature at the root is one by its contract, not its folder's name.
    (ws / NAME / "src" / ORG / NAME).mkdir(parents=True)
    (ws / NAME / "pyproject.toml").write_text("[tool.splent.contract]\n")
    assert fd.writable_feature_dir(ws / NAME, ws)
    assert fd.writable_feature_dir(cache / NAME, ws)
    assert not fd.writable_feature_dir(cache / f"{NAME}@v1.0.0", ws)
    assert not fd.writable_feature_dir(ws / "my_app", ws)
    assert not fd.writable_feature_dir(cache, ws)
    assert not fd.writable_feature_dir(ws, ws)


def test_is_plain_name():
    assert fres.is_plain_name(NAME)
    for bad in ("", ".", "..", "a/b", "a\\b", "../x", "a\0b"):
        assert not fres.is_plain_name(bad)


def test_the_rules_the_developer_added_are_kept(ws):
    root = _feature(ws / NAME)
    inside = f"src/{ORG}/{NAME}"
    (root / "MANIFEST.in").write_text(
        f"recursive-include {inside}/assets/dist *.js\n"
        f"recursive-include {inside}/seed_media *.jpg *.png\n"
    )
    (root / ".gitignore").write_text("*.map\n*.mo\n.ruff_cache/\n")
    assert _sync([NAME, "--yes"]).exit_code == 0
    manifest = (root / "MANIFEST.in").read_text()
    assert manifest.endswith(f"recursive-include {inside}/seed_media *.jpg *.png\n")
    assert "assets/dist *.js" not in manifest
    assert (root / ".gitignore").read_text().endswith("own.\n.ruff_cache/\n")
    # A second run finds nothing to do.
    assert "already up to date" in _sync([NAME]).output
    drift = CliRunner().invoke(fd.feature_drift, [NAME]).output
    assert "changed" not in drift
