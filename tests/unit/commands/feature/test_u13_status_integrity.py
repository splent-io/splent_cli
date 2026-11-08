"""feature:status --integrity, --fix and --timeline.

The documented output of these branches (feature-status.md) had no unit
test, and --fix pip-installed the editable checkout at the workspace root for
a pinned feature whenever one existed, which installs code the product does
not pin.

The pip check also looked in the wrong place. It ran ``pip show`` with the
CLI's own interpreter, while a product's features are installed only in its
web container, so every feature of a healthy running product read as "not
pip-installed", and --fix then installed it into the CLI and called that a
success. The check now reads one ``pip list`` from the web container, says
"not verified" when that container is down, and --fix installs there.
"""

import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_status import feature_status
from splent_cli.utils.manifest import feature_key, set_feature_state

AUTH = "splent_feature_auth"
CID = "abc123web"


@pytest.fixture
def product(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_product")
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    path = tmp_path / "test_product"
    (path / "docker").mkdir(parents=True)
    (path / "docker" / "docker-compose.yml").write_text("services: {}\n")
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


PIP_LIST = ["pip", "list", "--format=json"]


class FakeRun:
    """Stands in for utils.proc.run: answers pip list and records the rest.

    ``installed`` maps package names to versions, as the environment that
    is asked would list them.
    """

    def __init__(self, installed=None, list_rc=0, list_stdout=None):
        self.calls = []
        self.installed = (
            {"splent-feature-auth": "1.2.7"} if installed is None else installed
        )
        self.list_rc = list_rc
        self.list_stdout = list_stdout

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        if list(cmd[-3:]) == PIP_LIST:
            stdout = self.list_stdout
            if stdout is None:
                stdout = json.dumps(
                    [{"name": n, "version": v} for n, v in self.installed.items()]
                )
            return subprocess.CompletedProcess(
                cmd, self.list_rc, stdout=stdout, stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def pip_lists(self):
        return [c for c, _ in self.calls if c[-3:] == PIP_LIST]

    def installs(self):
        return [
            c
            for c, _ in self.calls
            if "pip" in c and c[c.index("pip") + 1 : c.index("pip") + 2] == ["install"]
        ]

    def local_pip(self):
        return [c for c, _ in self.calls if c[:3] == [sys.executable, "-m", "pip"]]

    def docker(self):
        return [c for c, _ in self.calls if c[0] == "docker"]


def _invoke(*args, fake=None, container=CID, deploy=None):
    """Run feature:status with docker stood in for.

    ``container`` is what the compose lookup of the web container answers,
    ``deploy`` what the prod ``<product>_web_deploy`` lookup answers.
    """
    fake = fake or FakeRun()
    with (
        patch("splent_cli.utils.integrity.run", fake),
        patch(
            "splent_cli.services.compose.find_main_container", return_value=container
        ) as find,
        patch(
            "splent_cli.commands.product.product_shell._running_container",
            return_value=deploy,
        ) as by_name,
    ):
        result = CliRunner().invoke(feature_status, list(args))
    fake.find = find
    fake.by_name = by_name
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


def _active_editable(product, tmp_path, state="active"):
    (tmp_path / AUTH).mkdir()
    _link(product, tmp_path / AUTH, AUTH)
    _declare(product, [f"splent-io/{AUTH}"])
    _track(product, AUTH, None, state)


class TestPipEnvironment:
    """Where the pip check looks: the product's web container."""

    def test_reads_one_pip_list_from_the_web_container(self, product, tmp_path):
        _active_editable(product, tmp_path)

        result, fake = _invoke("--integrity")

        assert result.exit_code == 0, result.output
        assert "[✔] pip: 1.2.7" in result.output
        assert fake.pip_lists() == [["docker", "exec", CID, *PIP_LIST]]
        assert fake.local_pip() == []
        args = fake.find.call_args.args
        assert args[0] == "test_product_dev"
        assert args[1] == str(product / "docker" / "docker-compose.yml")
        assert "✅ All" in result.output

    def test_one_pip_list_for_several_features(self, product, tmp_path):
        for name in (AUTH, "splent_feature_mail"):
            (tmp_path / name).mkdir()
            _link(product, tmp_path / name, name)
            _track(product, name, None, "installed")
        _declare(product, [f"splent-io/{AUTH}", "splent-io/splent_feature_mail"])
        fake = FakeRun(
            installed={"splent_feature_auth": "1.2.7", "Splent.Feature-Mail": "0.3.0"}
        )

        result, fake = _invoke("--integrity", fake=fake)

        assert len(fake.pip_lists()) == 1
        assert "[✔] pip: 0.3.0" in result.output
        assert "✅ All 4 checks passed." in result.output

    def test_missing_in_the_container_is_a_failure(self, product, tmp_path):
        _active_editable(product, tmp_path)

        result, _ = _invoke("--integrity", fake=FakeRun(installed={"flask": "3.0"}))

        assert "[✖] pip: not pip-installed" in result.output
        assert "2 passed, 1 failed." in result.output

    def test_pinned_version_mismatch_is_a_failure(self, product, tmp_path):
        snap = tmp_path / ".splent_cache" / "features" / "splent_io" / f"{AUTH}@v1.2.7"
        snap.mkdir(parents=True)
        _link(product, snap, f"{AUTH}@v1.2.7")
        _declare(product, [f"splent-io/{AUTH}@v1.2.7"])
        _track(product, AUTH, "v1.2.7", "installed")

        result, _ = _invoke("--integrity", fake=FakeRun(installed={AUTH: "1.2.6"}))

        assert "[✖] pip: installed 1.2.6, product pins v1.2.7" in result.output

    def test_container_not_running_is_not_verified(self, product, tmp_path):
        _active_editable(product, tmp_path)

        result, fake = _invoke("--integrity", container=None)

        assert result.exit_code == 0, result.output
        out = result.output
        assert (
            "[-] pip: not verified, test_product_web is not running or docker "
            "is not reachable (start it with splent product:up --dev)" in out
        )
        assert "not pip-installed" not in out
        assert "All" not in out
        assert "2 passed, 1 not verified." in out
        assert fake.calls == []

    def test_fix_with_container_down_installs_nothing(self, product, tmp_path):
        _active_editable(product, tmp_path)

        result, fake = _invoke("--fix", container=None)

        assert result.exit_code == 0, result.output
        assert fake.installs() == []
        assert fake.calls == []
        assert "Fixing pip" not in result.output

    @pytest.mark.parametrize(
        "kwargs",
        [{"list_rc": 1}, {"list_stdout": "not json"}, {"list_stdout": "{}"}],
        ids=["exit-code", "bad-json", "not-a-list"],
    )
    def test_unreadable_pip_list_is_not_verified(self, product, tmp_path, kwargs):
        _active_editable(product, tmp_path)

        result, fake = _invoke("--fix", fake=FakeRun(**kwargs))

        out = result.output
        assert "[-] pip: not verified, could not read pip list from" in out
        assert "[✖] pip" not in out
        assert fake.installs() == []

    def test_docker_missing_is_not_verified(self, product, tmp_path):
        import click

        _active_editable(product, tmp_path)

        def boom(cmd, **kwargs):
            raise click.ClickException("'docker' is not installed or not on PATH.")

        result, _ = _invoke("--integrity", fake=boom)

        assert result.exit_code == 0, result.output
        assert "[-] pip: not verified, could not read pip list from" in result.output

    def test_inside_the_product_container_uses_local_pip(
        self, product, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        _active_editable(product, tmp_path)

        result, fake = _invoke("--integrity")

        assert "[✔] pip: 1.2.7" in result.output
        assert fake.pip_lists() == [[sys.executable, "-m", *PIP_LIST]]
        assert fake.docker() == []
        fake.find.assert_not_called()

    def test_fix_inside_the_product_container_installs_locally(
        self, product, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        _active_editable(product, tmp_path)

        result, fake = _invoke("--fix", fake=FakeRun(installed={}))

        installs = fake.installs()
        assert len(installs) == 1
        assert installs[0][:4] == [sys.executable, "-m", "pip", "install"]
        assert installs[0][-2:] == ["-e", str(tmp_path / AUTH)]
        assert fake.docker() == []

    @pytest.mark.parametrize("env", ["prod", "production"])
    def test_prod_falls_back_to_web_deploy(self, product, tmp_path, monkeypatch, env):
        monkeypatch.setenv("SPLENT_ENV", env)
        _active_editable(product, tmp_path)

        result, fake = _invoke("--integrity", container=None, deploy="deploy99")

        assert "[✔] pip: 1.2.7" in result.output
        fake.by_name.assert_called_once_with("test_product_web_deploy")
        assert fake.find.call_args.args[0] == "test_product_prod"
        assert fake.pip_lists() == [["docker", "exec", "deploy99", *PIP_LIST]]

    def test_prod_without_deploy_container_names_it(
        self, product, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        _active_editable(product, tmp_path)

        result, _ = _invoke("--integrity", container=None, deploy=None)

        assert (
            "not verified, test_product_web_deploy is not running or docker "
            "is not reachable (start it with splent product:up --prod)" in result.output
        )

    def test_fix_in_prod_refuses_and_installs_nothing(
        self, product, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        _active_editable(product, tmp_path)

        result, fake = _invoke(
            "--fix", fake=FakeRun(installed={}), container=None, deploy="deploy99"
        )

        assert "[✖] pip: not pip-installed" in result.output
        assert "image carries its features" in result.output
        assert "product:derive --prod" in result.output
        assert "product:build --prod" not in result.output
        assert fake.installs() == []

    def test_declared_and_installed_reports_state_behind(self, product, tmp_path):
        _active_editable(product, tmp_path, state="declared")

        result, _ = _invoke("--integrity")

        assert (
            "[✔] pip: 1.2.7 (manifest says declared, state behind; "
            "run splent product:restart)" in result.output
        )

    def test_declared_and_not_installed_is_expected(self, product, tmp_path):
        _active_editable(product, tmp_path, state="declared")

        result, _ = _invoke("--integrity", fake=FakeRun(installed={}))

        assert "[✔] pip: not installed (expected for declared state)" in result.output

    def test_declared_upgrade_with_older_version_installed_is_expected(
        self, product, tmp_path
    ):
        # feature:upgrade records the new pin as declared while the container
        # still runs the old version until the next start.
        snap = tmp_path / ".splent_cache" / "features" / "splent_io" / f"{AUTH}@v1.2.8"
        snap.mkdir(parents=True)
        _link(product, snap, f"{AUTH}@v1.2.8")
        _declare(product, [f"splent-io/{AUTH}@v1.2.8"])
        _track(product, AUTH, "v1.2.8", "declared")

        result, fake = _invoke("--fix", fake=FakeRun(installed={AUTH: "1.2.7"}))

        assert result.exit_code == 0, result.output
        assert (
            "[✔] pip: installed 1.2.7, product pins v1.2.8 (expected for declared "
            "state; run splent product:restart)" in result.output
        )
        assert "[✖]" not in result.output
        assert "failed" not in result.output
        assert "✅ All 2 checks passed." in result.output
        assert fake.installs() == []

    @pytest.mark.parametrize(
        "pin,listed", [("v1.0.0-rc1", "1.0.0rc1"), ("v1.0", "1.0.0")]
    )
    def test_pinned_version_compares_normalized(self, product, tmp_path, pin, listed):
        snap = tmp_path / ".splent_cache" / "features" / "splent_io" / f"{AUTH}@{pin}"
        snap.mkdir(parents=True)
        _link(product, snap, f"{AUTH}@{pin}")
        _declare(product, [f"splent-io/{AUTH}@{pin}"])
        _track(product, AUTH, pin, "installed")

        result, _ = _invoke("--integrity", fake=FakeRun(installed={AUTH: listed}))

        assert f"[✔] pip: {listed}" in result.output

    def test_fix_in_prod_inside_the_product_container_refuses(
        self, product, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        monkeypatch.setenv("SPLENT_ENV", "prod")
        _active_editable(product, tmp_path)

        result, fake = _invoke("--fix", fake=FakeRun(installed={}))

        assert "image carries its features" in result.output
        assert fake.installs() == []

    def test_state_fix_key_is_gone(self, product, tmp_path):
        from splent_cli.utils.integrity import check_feature_integrity

        _active_editable(product, tmp_path, state="declared")
        pip_env = {"kind": "local", "installed": {AUTH: "1.2.7"}}

        results = check_feature_integrity(
            str(product), "splent_io", AUTH, None, "declared", pip_env=pip_env
        )

        assert all("state_fix" not in r for r in results)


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
        self._pinned(product, tmp_path)

        result, fake = _invoke("--fix", fake=FakeRun(installed={}))

        assert result.exit_code == 0, result.output
        installs = fake.installs()
        assert installs == [
            [
                "docker",
                "exec",
                CID,
                "pip",
                "install",
                "--no-cache-dir",
                "--root-user-action=ignore",
                "-q",
                "-e",
                f"/workspace/.splent_cache/features/splent_io/{AUTH}@v1.2.7",
            ]
        ]
        assert fake.local_pip() == []
        assert "✔ pip install fixed" in result.output

    def test_fix_pip_pinned_without_snapshot_fails_clearly(self, product, tmp_path):
        self._pinned(product, tmp_path, snapshot=False)
        # The product link is not the snapshot either: drop it.
        os.unlink(product / "features" / "splent_io" / f"{AUTH}@v1.2.7")
        (tmp_path / AUTH).mkdir(exist_ok=True)

        result, fake = _invoke("--fix", fake=FakeRun(installed={}))

        assert fake.installs() == []
        assert f"Pinned snapshot {AUTH}@v1.2.7 not found" in result.output
        assert "product:resolve" in result.output

    def test_fix_pip_editable_uses_workspace_root(self, product, tmp_path):
        _active_editable(product, tmp_path, state="installed")

        result, fake = _invoke("--fix", fake=FakeRun(installed={}))

        assert result.exit_code == 0, result.output
        installs = fake.installs()
        assert len(installs) == 1
        assert installs[0][:3] == ["docker", "exec", CID]
        assert installs[0][-2:] == ["-e", f"/workspace/{AUTH}"]
        assert fake.local_pip() == []
        touches = [c for c in fake.docker() if "touch" in c]
        assert touches == [
            [
                "docker",
                "exec",
                CID,
                "touch",
                "/workspace/test_product/src/test_product/__init__.py",
            ]
        ]

    def test_fix_pip_source_outside_workspace_is_refused(self, product, tmp_path):
        outside = tmp_path.parent / f"outside_{tmp_path.name}"
        snap = outside / f"{AUTH}@v1.2.7"
        snap.mkdir(parents=True)
        _link(product, snap, f"{AUTH}@v1.2.7")
        _declare(product, [f"splent-io/{AUTH}@v1.2.7"])
        _track(product, AUTH, "v1.2.7", "installed")

        result, fake = _invoke("--fix", fake=FakeRun(installed={}))

        assert fake.installs() == []
        assert "outside the workspace" in result.output

    def test_fix_pip_through_a_symlinked_working_dir(
        self, product, tmp_path, monkeypatch
    ):
        # WORKING_DIR reached through a symlink (macOS /tmp is /private/tmp);
        # the product link to a vendored copy resolves to the real path.
        alias = tmp_path.parent / f"alias_{tmp_path.name}"
        os.symlink(tmp_path, alias)
        monkeypatch.setenv("WORKING_DIR", str(alias))
        vendored = tmp_path / "vendored" / f"{AUTH}@v1.2.7"
        vendored.mkdir(parents=True)
        _link(product, vendored, f"{AUTH}@v1.2.7")
        _declare(product, [f"splent-io/{AUTH}@v1.2.7"])
        _track(product, AUTH, "v1.2.7", "installed")

        result, fake = _invoke("--fix", fake=FakeRun(installed={}))

        assert "outside the workspace" not in result.output
        assert fake.installs()[0][-2:] == ["-e", f"/workspace/vendored/{AUTH}@v1.2.7"]

    def test_fix_pip_error_does_not_stop_the_other_features(self, product, tmp_path):
        import click

        for name in (AUTH, "splent_feature_mail"):
            (tmp_path / name).mkdir()
            _link(product, tmp_path / name, name)
            _track(product, name, None, "installed")
        _declare(product, [f"splent-io/{AUTH}", "splent-io/splent_feature_mail"])

        class TimingOut(FakeRun):
            def __call__(self, cmd, **kwargs):
                if "install" in cmd:
                    self.calls.append((list(cmd), kwargs))
                    raise click.ClickException("Command timed out after 600s")
                return super().__call__(cmd, **kwargs)

        result, fake = _invoke("--fix", fake=TimingOut(installed={}))

        assert result.exit_code == 0, result.output
        assert len(fake.installs()) == 2
        assert (
            result.output.count("✖ pip install failed, Command timed out after 600s")
            == 2
        )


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
        assert "Feature timeline · test_product" in out
        # Same second: one time label, a tree of two rows.
        assert out.count("10:00:00") == 1
        assert out.count("10:01:00") == 1
        assert "┬─" in out and "└─" in out
        # A gap over 30 s is labelled.
        assert "+60s" in out
        assert "2 feature(s)" in out


class TestReinstallHint:
    """The declared-state hint names a command that works in that environment."""

    def test_dev_restarts_the_product(self):
        from splent_cli.utils.integrity import _reinstall_hint

        assert _reinstall_hint({"kind": "container", "env": "dev"}) == (
            "run splent product:restart"
        )

    def test_prod_rebuilds_and_redeploys(self):
        from splent_cli.utils.integrity import _reinstall_hint

        hint = _reinstall_hint({"kind": "container", "env": "prod"})
        assert "product:derive --prod" in hint
        assert "product:restart" not in hint
