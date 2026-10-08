"""feature:status --integrity, --fix and --timeline.

The documented output of these branches (feature-status.md) had no unit
test, and --fix pip-installed the editable checkout at the workspace root for
a pinned feature whenever one existed, which installs code the product does
not pin.
"""

import json
import os
import subprocess
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_status import feature_status
from splent_cli.utils.manifest import feature_key, set_feature_state

AUTH = "splent_feature_auth"


@pytest.fixture
def product(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_product")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    path = tmp_path / "test_product"
    path.mkdir()
    return path


@pytest.fixture(autouse=True)
def no_migration_dirs():
    with patch(
        "splent_framework.managers.migration_manager.MigrationManager"
        ".get_feature_migration_dir",
        return_value=None,
    ):
        yield


def _declare(product, entries):
    body = ", ".join(json.dumps(e) for e in entries)
    (product / "pyproject.toml").write_text(
        f'[project]\nname = "test_product"\n\n[tool.splent]\nfeatures = [{body}]\n'
    )


def _track(product, name, version, state):
    set_feature_state(
        str(product),
        "test_product",
        feature_key("splent_io", name, version),
        state,
        namespace="splent_io",
        name=name,
        version=version,
        mode="pinned" if version else "editable",
    )


def _link(product, target, leaf):
    links = product / "features" / "splent_io"
    links.mkdir(parents=True, exist_ok=True)
    os.symlink(target, links / leaf)


class FakeRun:
    """Stands in for utils.proc.run: answers pip show and records the rest."""

    def __init__(self, pip_show_ok=True, version="1.2.7"):
        self.calls = []
        self.pip_show_ok = pip_show_ok
        self.version = version

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        if cmd[1:4] == ["-m", "pip", "show"]:
            if self.pip_show_ok:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"Name: x\nVersion: {self.version}\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def installs(self):
        return [c for c, _ in self.calls if c[1:4] == ["-m", "pip", "install"]]


def _invoke(*args, fake=None):
    fake = fake or FakeRun()
    with patch("splent_cli.utils.integrity.run", fake):
        result = CliRunner().invoke(feature_status, list(args))
    return result, fake


class TestIntegrity:
    def test_integrity_reports_missing_symlink(self, product):
        _declare(product, [f"splent-io/{AUTH}@v1.2.7"])
        _track(product, AUTH, "v1.2.7", "installed")

        result, _ = _invoke("--integrity")

        assert result.exit_code == 0, result.output
        assert "Integrity check" in result.output
        assert "[✖] Symlink: symlink missing or broken" in result.output
        assert "[✔] pip: 1.2.7" in result.output
        assert "1 passed, 1 failed." in result.output

    def test_integrity_all_good(self, product, tmp_path):
        snap = tmp_path / ".splent_cache" / "features" / "splent_io" / f"{AUTH}@v1.2.7"
        snap.mkdir(parents=True)
        _link(product, snap, f"{AUTH}@v1.2.7")
        _declare(product, [f"splent-io/{AUTH}@v1.2.7"])
        _track(product, AUTH, "v1.2.7", "installed")

        result, _ = _invoke("--integrity")

        assert "✅ All 2 checks passed." in result.output

    def test_fix_runs_resolve_for_missing_symlink(self, product):
        _declare(product, [f"splent-io/{AUTH}@v1.2.7"])
        _track(product, AUTH, "v1.2.7", "installed")

        result, fake = _invoke("--fix")

        assert result.exit_code == 0, result.output
        resolves = [
            (c, k)
            for c, k in fake.calls
            if c[1:] == ["-m", "splent_cli", "product:resolve"]
        ]
        assert len(resolves) == 1
        assert resolves[0][1]["env"]["SPLENT_APP"] == "test_product"
        assert "✔ Symlink fixed." in result.output


class TestFixPip:
    def _pinned(self, product, tmp_path, snapshot=True):
        (tmp_path / AUTH).mkdir()  # an editable checkout with the same name
        snap = tmp_path / ".splent_cache" / "features" / "splent_io" / f"{AUTH}@v1.2.7"
        if snapshot:
            snap.mkdir(parents=True)
            _link(product, snap, f"{AUTH}@v1.2.7")
        else:
            _link(product, tmp_path / AUTH, f"{AUTH}@v1.2.7")
        _declare(product, [f"splent-io/{AUTH}@v1.2.7"])
        _track(product, AUTH, "v1.2.7", "installed")
        return snap

    def test_fix_pip_uses_snapshot_for_pinned(self, product, tmp_path):
        snap = self._pinned(product, tmp_path)

        result, fake = _invoke("--fix", fake=FakeRun(pip_show_ok=False))

        assert result.exit_code == 0, result.output
        installs = fake.installs()
        assert len(installs) == 1
        assert installs[0][4:6] == ["-e", str(snap)]
        assert "✔ pip install fixed." in result.output

    def test_fix_pip_pinned_without_snapshot_fails_clearly(self, product, tmp_path):
        self._pinned(product, tmp_path, snapshot=False)
        # The product link is not the snapshot either: drop it.
        os.unlink(product / "features" / "splent_io" / f"{AUTH}@v1.2.7")
        (tmp_path / AUTH).mkdir(exist_ok=True)

        result, fake = _invoke("--fix", fake=FakeRun(pip_show_ok=False))

        assert fake.installs() == []
        assert f"Pinned snapshot {AUTH}@v1.2.7 not found" in result.output
        assert "product:resolve" in result.output

    def test_fix_pip_editable_uses_workspace_root(self, product, tmp_path):
        (tmp_path / AUTH).mkdir()
        _link(product, tmp_path / AUTH, AUTH)
        _declare(product, [f"splent-io/{AUTH}"])
        _track(product, AUTH, None, "installed")

        result, fake = _invoke("--fix", fake=FakeRun(pip_show_ok=False))

        assert result.exit_code == 0, result.output
        assert fake.installs()[0][4:6] == ["-e", str(tmp_path / AUTH)]


class TestTimeline:
    def test_timeline_groups_same_second_and_labels_gap(self, product):
        _declare(
            product, [f"splent-io/{AUTH}@v1.2.7", "splent-io/splent_feature_notes"]
        )

        def entry(name, version, **ts):
            return {
                "namespace": "splent_io",
                "name": name,
                "version": version,
                "mode": "pinned" if version else "editable",
                "state": "installed",
                "declared_at": None,
                "installed_at": None,
                "migrated_at": None,
                "updated_at": None,
                **ts,
            }

        manifest = {
            "schema_version": "1",
            "product": "test_product",
            "features": {
                f"splent_io/{AUTH}@v1.2.7": entry(
                    AUTH,
                    "v1.2.7",
                    declared_at="2026-01-01T10:00:00+00:00",
                    installed_at="2026-01-01T10:01:00+00:00",
                ),
                "splent_io/splent_feature_notes": entry(
                    "splent_feature_notes",
                    None,
                    declared_at="2026-01-01T10:00:00+00:00",
                    installed_at="2026-01-01T10:01:00+00:00",
                ),
            },
        }
        (product / "splent.manifest.json").write_text(json.dumps(manifest))

        result, _ = _invoke("--timeline")

        assert result.exit_code == 0, result.output
        out = result.output
        assert "Feature timeline — test_product" in out
        # Same second: one time label, a tree of two rows.
        assert out.count("10:00:00") == 1
        assert out.count("10:01:00") == 1
        assert "┬─" in out and "└─" in out
        # A gap over 30 s is labelled.
        assert "+60s" in out
        assert "2 feature(s)" in out
