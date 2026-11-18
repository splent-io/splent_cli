"""_fix_pip, called directly, against a stand-in that keeps run()'s contract.

The stand-in answers like utils.proc.run: a failure with ``check=True``
raises, ``capture`` decides whether stdout comes back, and a call without a
timeout fails the test, since a hung pip or docker would hang feature:status.
"""

import subprocess
import sys

import click
import pytest

from splent_cli.utils import integrity

NAME = "splent_feature_notes"
CID = "web123"


class Run:
    """utils.proc.run, as far as _fix_pip can tell."""

    def __init__(self, install_rc=0, touch_rc=0, touch_raises=False):
        self.calls = []
        self.install_rc = install_rc
        self.touch_rc = touch_rc
        self.touch_raises = touch_raises

    def __call__(self, cmd, *, check=True, capture=False, timeout=None, **kw):
        cmd = list(cmd)
        assert timeout is not None, f"unbounded call {cmd}"
        self.calls.append((cmd, kw))
        if "touch" in cmd:
            if self.touch_raises:
                raise click.ClickException("docker went away")
            rc = self.touch_rc
        else:
            rc = self.install_rc
        if check and rc != 0:
            raise click.ClickException(f"'{cmd[0]}' failed (exit {rc}).")
        out = "" if capture else None
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=out)

    def installs(self):
        return [(c, kw) for c, kw in self.calls if "touch" not in c]

    def touches(self):
        return [c for c, _ in self.calls if "touch" in c]


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A workspace with the product shop and an editable checkout of NAME."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    product = tmp_path / "shop"
    (product / "src" / "shop").mkdir(parents=True)
    (product / "pyproject.toml").write_text('[project]\nname = "shop"\n')
    (tmp_path / NAME).mkdir()
    # Who owns what pip wrote has tests of its own.
    monkeypatch.setattr(
        "splent_cli.utils.feature_utils._give_back_to_workspace_owner",
        lambda cid, path: None,
    )
    return tmp_path


def _fix(ws, run, monkeypatch, pip_env, version=None):
    monkeypatch.setattr(integrity, "run", run)
    fixed = []
    integrity._fix_pip(
        str(ws / "shop"), str(ws), "splent_io", NAME, version, pip_env, fixed
    )
    return fixed


CONTAINER = {"kind": "container", "id": CID, "env": "dev"}


class TestContainer:
    def test_a_clean_install_is_fixed_and_reloads_the_app(
        self, ws, monkeypatch, capsys
    ):
        run = Run()
        fixed = _fix(ws, run, monkeypatch, CONTAINER)

        out = capsys.readouterr().out
        assert fixed == ["pip"]
        assert "✔ pip install fixed" in out
        assert "Could not trigger a reload" not in out
        assert run.touches() == [
            ["docker", "exec", CID, "touch", "/workspace/shop/src/shop/__init__.py"]
        ]

    def test_a_failed_install_is_said_and_not_fixed(self, ws, monkeypatch, capsys):
        run = Run(install_rc=1)
        fixed = _fix(ws, run, monkeypatch, CONTAINER)

        out = capsys.readouterr().out
        assert fixed == []
        assert "    ✖ pip install failed.\n" in out
        assert "✔" not in out
        assert run.touches() == []

    def test_a_reload_that_fails_is_said(self, ws, monkeypatch, capsys):
        fixed = _fix(ws, Run(touch_rc=1), monkeypatch, CONTAINER)

        assert fixed == ["pip"]
        assert (
            "    Could not trigger a reload; restart the web container.\n"
            in capsys.readouterr().out
        )

    def test_a_reload_that_cannot_run_is_said(self, ws, monkeypatch, capsys):
        fixed = _fix(ws, Run(touch_raises=True), monkeypatch, CONTAINER)

        assert fixed == ["pip"]
        assert "Could not trigger a reload" in capsys.readouterr().out

    def test_overrides_go_to_the_container_on_stdin(self, ws, monkeypatch):
        (ws / "shop" / "pyproject.toml").write_text(
            '[project]\nname = "shop"\n\n'
            '[tool.uv]\noverride-dependencies = ["click==8.1.7"]\n'
        )
        run = Run()
        _fix(ws, run, monkeypatch, CONTAINER)

        [(cmd, kw)] = run.installs()
        assert cmd[:4] == ["docker", "exec", "-i", CID]
        target = f"/workspace/{NAME}"
        # sh -c SCRIPT sh TARGET pip install ... -e TARGET
        assert cmd[cmd.index("-c") + 2 : cmd.index("-c") + 4] == ["sh", target]
        assert cmd[-2:] == ["-e", target]
        assert kw["input"] == "click==8.1.7\n"

    def test_without_overrides_nothing_goes_on_stdin(self, ws, monkeypatch):
        run = Run()
        _fix(ws, run, monkeypatch, CONTAINER)

        [(cmd, kw)] = run.installs()
        assert cmd[:3] == ["docker", "exec", CID]
        assert kw.get("input") is None

    def test_the_installed_owner_is_handed_the_files(self, ws, monkeypatch):
        given = []
        monkeypatch.setattr(
            "splent_cli.utils.feature_utils._give_back_to_workspace_owner",
            lambda cid, path: given.append((cid, path)),
        )
        _fix(ws, Run(), monkeypatch, CONTAINER)

        assert given == [(CID, f"/workspace/{NAME}")]

    def test_a_failed_install_hands_nothing_back(self, ws, monkeypatch):
        given = []
        monkeypatch.setattr(
            "splent_cli.utils.feature_utils._give_back_to_workspace_owner",
            lambda cid, path: given.append((cid, path)),
        )
        _fix(ws, Run(install_rc=1), monkeypatch, CONTAINER)

        assert given == []


class TestLocal:
    def test_installs_into_this_interpreter_without_a_reload(
        self, ws, monkeypatch, capsys
    ):
        run = Run()
        fixed = _fix(ws, run, monkeypatch, {"kind": "local", "env": "dev"})

        assert fixed == ["pip"]
        [(cmd, _)] = run.installs()
        assert cmd[:3] == [sys.executable, "-m", "pip"]
        assert cmd[-2:] == ["-e", str(ws / NAME)]
        assert run.touches() == []
        assert "Could not trigger a reload" not in capsys.readouterr().out

    def test_a_failed_local_install_is_said(self, ws, monkeypatch, capsys):
        fixed = _fix(ws, Run(install_rc=1), monkeypatch, {"kind": "local"})

        assert fixed == []
        assert "    ✖ pip install failed.\n" in capsys.readouterr().out


class TestNothingIsRun:
    def test_an_unreadable_environment_says_why(self, ws, monkeypatch, capsys):
        run = Run()
        env = {"kind": "unavailable", "reason": "shop_web is not running"}
        fixed = _fix(ws, run, monkeypatch, env)

        assert (fixed, run.calls) == ([], [])
        assert (
            capsys.readouterr().out == "    ✖ pip not fixed, shop_web is not running.\n"
        )

    def test_prod_is_rebuilt_not_patched(self, ws, monkeypatch, capsys):
        run = Run()
        fixed = _fix(ws, run, monkeypatch, {**CONTAINER, "env": "prod"})

        assert (fixed, run.calls) == ([], [])
        assert capsys.readouterr().out == (
            "    ✖ In prod the image carries its features; "
            "rebuild and redeploy it with splent product:derive --prod.\n"
        )

    def test_no_source_says_why(self, ws, monkeypatch, capsys):
        run = Run()
        fixed = _fix(ws, run, monkeypatch, CONTAINER, version="v9.9.9")

        assert (fixed, run.calls) == ([], [])
        assert "Pinned snapshot splent_feature_notes@v9.9.9 not found" in (
            capsys.readouterr().out
        )

    def test_a_source_outside_the_workspace_is_refused(
        self, ws, tmp_path_factory, monkeypatch, capsys
    ):
        outside = tmp_path_factory.mktemp("elsewhere") / f"{NAME}@v1.0.0"
        outside.mkdir()
        links = ws / "shop" / "features" / "splent_io"
        links.mkdir(parents=True)
        (links / f"{NAME}@v1.0.0").symlink_to(outside)
        run = Run()

        fixed = _fix(ws, run, monkeypatch, CONTAINER, version="v1.0.0")

        assert (fixed, run.calls) == ([], [])
        assert (
            capsys.readouterr().out
            == f"    ✖ {outside.resolve()} is outside the workspace.\n"
        )


class TestInstallSource:
    def test_a_pinned_feature_prefers_its_snapshot(self, ws):
        snap = ws / ".splent_cache" / "features" / "splent_io" / f"{NAME}@v1.0.0"
        snap.mkdir(parents=True)
        assert integrity._install_source(
            str(ws / "shop"), str(ws), "splent_io", NAME, "v1.0.0"
        ) == (str(snap), None)

    def test_a_pinned_feature_follows_the_product_link(self, ws):
        vendored = ws / "vendored" / f"{NAME}@v1.0.0"
        vendored.mkdir(parents=True)
        links = ws / "shop" / "features" / "splent_io"
        links.mkdir(parents=True)
        (links / f"{NAME}@v1.0.0").symlink_to(vendored)
        assert integrity._install_source(
            str(ws / "shop"), str(ws), "splent_io", NAME, "v1.0.0"
        ) == (str(vendored.resolve()), None)

    def test_a_pinned_feature_never_uses_the_editable_checkout(self, ws):
        source, problem = integrity._install_source(
            str(ws / "shop"), str(ws), "splent_io", NAME, "v1.0.0"
        )
        snap = ws / ".splent_cache" / "features" / "splent_io" / f"{NAME}@v1.0.0"
        assert source is None
        assert problem == (
            f"Pinned snapshot {NAME}@v1.0.0 not found at {snap}. "
            "Run 'splent product:resolve' to fetch it."
        )

    def test_an_editable_feature_uses_the_workspace_root(self, ws):
        assert integrity._install_source(
            str(ws / "shop"), str(ws), "splent_io", NAME, None
        ) == (str(ws / NAME), None)

    def test_an_editable_feature_falls_back_to_the_old_cache_place(self, ws):
        (ws / NAME).rmdir()
        legacy = ws / ".splent_cache" / "features" / "splent_io" / NAME
        legacy.mkdir(parents=True)
        assert integrity._install_source(
            str(ws / "shop"), str(ws), "splent_io", NAME, None
        ) == (str(legacy), None)

    def test_an_editable_feature_nowhere(self, ws):
        (ws / NAME).rmdir()
        assert integrity._install_source(
            str(ws / "shop"), str(ws), "splent_io", NAME, None
        ) == (None, "Cannot find feature directory to install from.")

    def test_a_file_is_not_a_source(self, ws):
        (ws / NAME).rmdir()
        (ws / NAME).write_text("not a checkout")
        assert (
            integrity._install_source(
                str(ws / "shop"), str(ws), "splent_io", NAME, None
            )[0]
            is None
        )


class TestFixFeature:
    def _resolve(self, rc):
        calls = []

        def run(cmd, *, check=True, capture=False, timeout=None, env=None, **kw):
            assert timeout is not None
            calls.append((list(cmd), env))
            if check and rc:
                raise click.ClickException("failed")
            return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

        return run, calls

    def test_a_broken_link_runs_resolve_for_this_product(self, ws, monkeypatch, capsys):
        run, calls = self._resolve(0)
        monkeypatch.setattr(integrity, "run", run)
        issues = [{"check": "Symlink", "ok": False}]

        fixed = integrity.fix_feature(
            str(ws / "shop"), str(ws), "splent_io", NAME, None, issues, pip_env={}
        )

        assert fixed == ["symlink"]
        [(cmd, env)] = calls
        assert cmd == [sys.executable, "-m", "splent_cli", "product:resolve"]
        assert env["SPLENT_APP"] == "shop"
        assert "✔ Symlink fixed." in capsys.readouterr().out

    def test_a_resolve_that_fails_is_said(self, ws, monkeypatch, capsys):
        run, _ = self._resolve(1)
        monkeypatch.setattr(integrity, "run", run)
        issues = [{"check": "Symlink", "ok": False}]

        fixed = integrity.fix_feature(
            str(ws / "shop"), str(ws), "splent_io", NAME, None, issues, pip_env={}
        )

        assert fixed == []
        assert "    ✖ Could not fix symlink.\n" in capsys.readouterr().out

    def test_only_failed_checks_are_fixed(self, ws, monkeypatch):
        run, calls = self._resolve(0)
        monkeypatch.setattr(integrity, "run", run)
        issues = [
            {"check": "Symlink", "ok": None},
            {"check": "Symlink", "ok": True},
            {"check": "pip", "ok": None},
        ]

        fixed = integrity.fix_feature(
            str(ws / "shop"),
            str(ws),
            "splent_io",
            NAME,
            None,
            issues,
            pip_env=CONTAINER,
        )

        assert (fixed, calls) == ([], [])

    def test_a_failed_pip_check_installs(self, ws, monkeypatch):
        run = Run()
        monkeypatch.setattr(integrity, "run", run)
        issues = [{"check": "pip", "ok": False}]

        fixed = integrity.fix_feature(
            str(ws / "shop"),
            str(ws),
            "splent_io",
            NAME,
            None,
            issues,
            pip_env=CONTAINER,
        )

        assert fixed == ["pip"]
        assert len(run.installs()) == 1


class TestCheckMigrations:
    def _check(self, monkeypatch, mdir):
        from splent_framework.managers.migration_manager import MigrationManager

        asked = []

        def where(name):
            asked.append(name)
            return None if mdir is None else str(mdir)

        monkeypatch.setattr(MigrationManager, "get_feature_migration_dir", where)
        result = integrity._check_migrations(NAME, "/unused")
        assert asked == [NAME]
        return result

    def test_no_migration_dir(self, monkeypatch):
        assert self._check(monkeypatch, None) == (True, "no migrations")

    def test_a_dir_that_is_not_there(self, monkeypatch, tmp_path):
        assert self._check(monkeypatch, tmp_path / "gone") == (True, "no migrations")

    def test_no_versions_folder(self, monkeypatch, tmp_path):
        assert self._check(monkeypatch, tmp_path) == (True, "no migration versions")

    def test_only_package_files(self, monkeypatch, tmp_path):
        versions = tmp_path / "versions"
        versions.mkdir()
        (versions / "__init__.py").write_text("")
        (versions / "notes.txt").write_text("")
        assert self._check(monkeypatch, tmp_path) == (True, "no migration files")

    def test_migration_files_are_counted(self, monkeypatch, tmp_path):
        versions = tmp_path / "versions"
        versions.mkdir()
        for f in ("001_a.py", "002_b.py", "__init__.py", "003.pyc", "README"):
            (versions / f).write_text("")
        assert self._check(monkeypatch, tmp_path) == (
            True,
            "2 migration file(s) present (DB revision not verified)",
        )


class TestReadPipList:
    def _read(self, monkeypatch, *, rc=0, stdout="[]", raises=None):
        seen = {}

        def run(cmd, *, check=True, capture=False, timeout=None, **kw):
            seen.update(check=check, capture=capture, timeout=timeout)
            if raises:
                raise raises
            if check and rc:
                raise click.ClickException("failed")
            return subprocess.CompletedProcess(
                cmd, rc, stdout=stdout if capture else None, stderr=""
            )

        monkeypatch.setattr(integrity, "run", run)
        result = integrity._read_pip_list(["pip", "list", "--format=json"])
        assert seen["timeout"] is not None
        return result

    def test_names_are_canonical(self, monkeypatch):
        listed = '[{"name": "Splent-Feature.Notes", "version": "1.0.0"}]'
        assert self._read(monkeypatch, stdout=listed) == {
            "splent_feature_notes": "1.0.0"
        }

    def test_nothing_installed_is_an_empty_map(self, monkeypatch):
        assert self._read(monkeypatch, stdout="[]") == {}

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"rc": 1},
            {"stdout": ""},
            {"stdout": "not json"},
            {"stdout": '{"name": "x"}'},
            {"stdout": '[{"name": "x"}]'},
            {"stdout": "[1]"},
            {"raises": click.ClickException("docker is gone")},
            {"raises": OSError("no such file")},
            {"raises": subprocess.TimeoutExpired("pip", 60)},
        ],
    )
    def test_any_failure_is_none_never_empty(self, monkeypatch, kwargs):
        assert self._read(monkeypatch, **kwargs) is None


class TestResolvePipEnv:
    LISTED = '[{"name": "splent_feature_notes", "version": "1.0.0"}]'

    @pytest.fixture
    def shop(self, ws, monkeypatch):
        from splent_cli.services import compose, web_container

        product = ws / "shop"
        (product / "docker").mkdir()
        self.looked = []
        self.found = None
        self.prod_found = None
        monkeypatch.setattr(web_container, "is_product_container", lambda: False)
        monkeypatch.setattr(compose, "resolve_file", lambda path, env: "c.yml")

        def find(project, compose_file, docker_dir):
            self.looked.append((project, compose_file, docker_dir))
            return self.found

        monkeypatch.setattr(compose, "find_main_container", find)
        monkeypatch.setattr(
            "splent_cli.commands.product.product_shell._running_container",
            lambda name: self.prod_found if name == "shop_web_deploy" else None,
        )
        self.pip_calls = []

        def run(cmd, **kw):
            self.pip_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=self.LISTED, stderr="")

        monkeypatch.setattr(integrity, "run", run)
        return product

    def test_the_running_web_container(self, shop):
        self.found = CID
        env = integrity.resolve_pip_env("shop", str(shop), "dev")

        assert env == {
            "kind": "container",
            "id": CID,
            "name": "shop_web",
            "env": "dev",
            "installed": {"splent_feature_notes": "1.0.0"},
        }
        assert self.looked == [("shop_dev", "c.yml", str(shop / "docker"))]
        assert self.pip_calls == [
            ["docker", "exec", CID, "pip", "list", "--format=json"]
        ]

    def test_prod_falls_back_to_the_deploy_container(self, shop):
        self.prod_found = "deploy1"
        env = integrity.resolve_pip_env("shop", str(shop), "prod")

        assert (env["kind"], env["id"], env["name"]) == (
            "container",
            "deploy1",
            "shop_web_deploy",
        )

    def test_dev_has_no_such_fallback(self, shop):
        self.prod_found = "deploy1"
        env = integrity.resolve_pip_env("shop", str(shop), "dev")

        assert env == {
            "kind": "unavailable",
            "reason": "shop_web is not running or docker is not reachable "
            "(start it with splent product:up --dev)",
        }

    def test_an_unreadable_list_is_unavailable(self, shop, monkeypatch):
        self.found = CID
        self.LISTED = "garbage"
        env = integrity.resolve_pip_env("shop", str(shop), "dev")

        assert env == {
            "kind": "unavailable",
            "reason": "could not read pip list from shop_web",
        }

    def test_inside_the_product_container_reads_this_interpreter(
        self, shop, monkeypatch
    ):
        from splent_cli.services import web_container

        monkeypatch.setattr(web_container, "is_product_container", lambda: True)
        env = integrity.resolve_pip_env("shop", str(shop), "dev")

        assert env == {
            "kind": "local",
            "env": "dev",
            "installed": {"splent_feature_notes": "1.0.0"},
        }
        assert self.pip_calls == [
            [sys.executable, "-m", "pip", "list", "--format=json"]
        ]
        assert self.looked == []

    def test_inside_with_an_unreadable_list(self, shop, monkeypatch):
        from splent_cli.services import web_container

        monkeypatch.setattr(web_container, "is_product_container", lambda: True)
        self.LISTED = ""
        assert integrity.resolve_pip_env("shop", str(shop), "dev") == {
            "kind": "unavailable",
            "reason": "could not read pip list in this container",
        }
