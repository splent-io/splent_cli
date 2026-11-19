"""integrity, held to its exact contract.

Every call is recorded with the arguments it was made with (check, capture,
timeout and the rest), and every line is recorded with its colour. A fix that
waits forever on pip, raises where it should report, or prints a failure in
green does not break anything loudly; it only misleads whoever reads
feature:status.
"""

import os
import subprocess
import sys

import click
import pytest

from splent_cli.services import compose, web_container
from splent_cli.utils import dependency_overrides, integrity

NAME = "splent_feature_notes"
CID = "web123"
CONTAINER = {"kind": "container", "id": CID, "env": "dev"}
LOCAL = {"kind": "local", "env": "dev"}
OVERRIDES = ["dep==1.0"]
PIP = ["pip", "install", "--no-cache-dir", "--root-user-action=ignore", "-q", "-e"]
INSTALLING = (f"    Fixing pip → installing {NAME}...", None)
FIXED = (
    "    ✔ pip install fixed (restart the app or let the reloader pick it up).",
    "green",
)


class Run:
    """utils.proc.run, recording every keyword it was given."""

    def __init__(self, rc=0, raises=None, touch_rc=0, touch_raises=None):
        self.rc, self.raises = rc, raises
        self.touch_rc, self.touch_raises = touch_rc, touch_raises
        self.calls = []

    def __call__(self, cmd, *, check=True, capture=False, timeout=None, **kw):
        cmd = list(cmd)
        assert timeout is not None, f"unbounded call {cmd}"
        self.calls.append(
            (cmd, {"check": check, "capture": capture, "timeout": timeout, **kw})
        )
        touch = "touch" in cmd
        raises = self.touch_raises if touch else self.raises
        if raises:
            raise raises
        rc = self.touch_rc if touch else self.rc
        if check and rc:
            raise click.ClickException(f"'{cmd[0]}' failed (exit {rc}).")
        out = "" if capture else None
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=out)


@pytest.fixture
def said(monkeypatch):
    """What integrity printed, as (text, colour)."""
    lines = []
    monkeypatch.setattr(
        integrity.click,
        "secho",
        lambda message=None, **kw: lines.append((message, kw.get("fg"))),
    )
    monkeypatch.setattr(
        integrity.click,
        "echo",
        lambda message=None, **kw: lines.append((message, None)),
    )
    return lines


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A workspace with the product shop and an editable checkout of NAME."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    product = tmp_path / "shop"
    (product / "src" / "shop").mkdir(parents=True)
    (product / "pyproject.toml").write_text('[project]\nname = "shop"\n')
    (tmp_path / NAME).mkdir()
    return tmp_path


@pytest.fixture
def deps(monkeypatch):
    """The install helpers of dependency_overrides, recording what they got."""

    class Deps:
        overrides_asked = []
        container_asked = []
        local_asked = []
        given_back = []
        local_rc = 0

    def overrides_for_env(workspace, product, env):
        Deps.overrides_asked.append((workspace, product, env))
        return OVERRIDES

    def container_install(container_id, pip_cmd, target, overrides):
        Deps.container_asked.append((container_id, list(pip_cmd), target, overrides))
        return ["docker", "exec", "-i", container_id, "install"], "dep==1.0\n"

    def local_install(pip_cmd, target, overrides, **kwargs):
        Deps.local_asked.append((list(pip_cmd), target, overrides, kwargs))
        return subprocess.CompletedProcess(pip_cmd, Deps.local_rc)

    monkeypatch.setattr(dependency_overrides, "overrides_for_env", overrides_for_env)
    monkeypatch.setattr(dependency_overrides, "container_install", container_install)
    monkeypatch.setattr(dependency_overrides, "local_install", local_install)
    monkeypatch.setattr(
        "splent_cli.utils.feature_utils._give_back_to_workspace_owner",
        lambda cid, path: Deps.given_back.append((cid, path)),
    )
    return Deps


def _fix(ws, run, monkeypatch, pip_env, version=None):
    monkeypatch.setattr(integrity, "run", run)
    fixed = []
    integrity._fix_pip(
        str(ws / "shop"), str(ws), "splent_io", NAME, version, pip_env, fixed
    )
    return fixed


class TestFixPipInTheContainer:
    def test_installs_with_the_overrides_and_reloads(self, ws, deps, said, monkeypatch):
        run = Run()
        assert _fix(ws, run, monkeypatch, CONTAINER) == ["pip"]

        target = f"/workspace/{NAME}"
        assert deps.overrides_asked == [(str(ws), "shop", "dev")]
        assert deps.container_asked == [(CID, [*PIP, target], target, OVERRIDES)]
        assert run.calls == [
            (
                ["docker", "exec", "-i", CID, "install"],
                {
                    "check": False,
                    "capture": True,
                    "timeout": 600,
                    "input": "dep==1.0\n",
                },
            ),
            (
                [
                    "docker",
                    "exec",
                    CID,
                    "touch",
                    "/workspace/shop/src/shop/__init__.py",
                ],
                {"check": False, "capture": True, "timeout": 60},
            ),
        ]
        assert deps.given_back == [(CID, target)]
        assert said == [INSTALLING, FIXED]

    def test_a_path_with_a_space_keeps_it(self, ws, deps, said, monkeypatch):
        source = ws / "my features" / "notes"
        source.mkdir(parents=True)
        monkeypatch.setattr(
            integrity, "_install_source", lambda *a: (str(source), None)
        )

        _fix(ws, Run(), monkeypatch, CONTAINER)

        [(_, _, target, _)] = deps.container_asked
        assert target == "/workspace/my features/notes"

    def test_the_workspace_parent_is_outside(self, ws, deps, said, monkeypatch):
        monkeypatch.setattr(
            integrity, "_install_source", lambda *a: (str(ws.parent), None)
        )
        run = Run()

        assert _fix(ws, run, monkeypatch, CONTAINER) == []
        assert said == [(f"    ✖ {ws.parent} is outside the workspace.", "red")]
        assert run.calls == []

    def test_an_install_that_raises_is_reported(self, ws, deps, said, monkeypatch):
        run = Run(raises=click.ClickException("timed out after 600s"))

        assert _fix(ws, run, monkeypatch, CONTAINER) == []
        assert said == [
            INSTALLING,
            ("    ✖ pip install failed, timed out after 600s", "red"),
        ]

    def test_an_install_that_fails_is_reported(self, ws, deps, said, monkeypatch):
        assert _fix(ws, Run(rc=1), monkeypatch, CONTAINER) == []
        assert said == [INSTALLING, ("    ✖ pip install failed.", "red")]
        assert deps.given_back == []

    @pytest.mark.parametrize(
        "run",
        [Run(touch_rc=1), Run(touch_raises=click.ClickException("docker gone"))],
        ids=["touch fails", "docker goes away"],
    )
    def test_a_reload_that_cannot_be_triggered_is_said(
        self, ws, deps, said, monkeypatch, run
    ):
        assert _fix(ws, run, monkeypatch, CONTAINER) == ["pip"]
        assert said == [
            INSTALLING,
            FIXED,
            ("    Could not trigger a reload; restart the web container.", "yellow"),
        ]


class TestFixPipHere:
    def test_installs_into_this_interpreter(self, ws, deps, said, monkeypatch):
        run = Run()
        assert _fix(ws, run, monkeypatch, LOCAL) == ["pip"]

        source = str(ws / NAME)
        assert deps.overrides_asked == [(str(ws), "shop", "dev")]
        assert deps.local_asked == [
            (
                [sys.executable, "-m", *PIP, source],
                source,
                OVERRIDES,
                {"run": run, "check": False, "capture": True, "timeout": 600},
            )
        ]
        assert deps.given_back == []
        assert run.calls == []
        assert said == [INSTALLING, FIXED]

    def test_a_failure_here_is_reported(self, ws, deps, said, monkeypatch):
        deps.local_rc = 2
        assert _fix(ws, Run(), monkeypatch, LOCAL) == []
        assert said == [INSTALLING, ("    ✖ pip install failed.", "red")]


class TestFixPipRefuses:
    def test_without_an_environment(self, ws, deps, said, monkeypatch):
        pip_env = {"kind": "unavailable", "reason": "shop_web is not running"}
        assert _fix(ws, Run(), monkeypatch, pip_env) == []
        assert said == [("    ✖ pip not fixed, shop_web is not running.", "red")]

    def test_in_prod(self, ws, deps, said, monkeypatch):
        pip_env = {**CONTAINER, "env": "prod"}
        assert _fix(ws, Run(), monkeypatch, pip_env) == []
        assert said == [
            (
                "    ✖ In prod the image carries its features; "
                "rebuild and redeploy it with splent product:derive --prod.",
                "red",
            )
        ]

    def test_without_a_source(self, ws, deps, said, monkeypatch):
        assert _fix(ws, Run(), monkeypatch, CONTAINER, version="v9.0.0") == []
        [(text, colour)] = said
        assert text.startswith(f"    ✖ Pinned snapshot {NAME}@v9.0.0 not found at ")
        assert colour == "red"


class TestFixFeatureSymlink:
    def _fix(self, ws, monkeypatch, run, issues):
        monkeypatch.setattr(integrity, "run", run)
        return integrity.fix_feature(
            str(ws / "shop"), str(ws), "splent_io", NAME, None, issues, pip_env={}
        )

    def test_runs_resolve_for_this_product(self, ws, said, monkeypatch):
        run = Run()
        issues = [{"check": "Symlink", "ok": True}, {"check": "Symlink", "ok": False}]

        assert self._fix(ws, monkeypatch, run, issues) == ["symlink"]
        assert run.calls == [
            (
                [sys.executable, "-m", "splent_cli", "product:resolve"],
                {
                    "check": False,
                    "capture": True,
                    "timeout": 300,
                    "env": {**os.environ, "SPLENT_APP": "shop"},
                },
            )
        ]
        assert said == [
            ("    Fixing symlink → running product:resolve...", None),
            ("    ✔ Symlink fixed.", "green"),
        ]

    def test_a_resolve_that_fails_is_red(self, ws, said, monkeypatch):
        issues = [{"check": "Symlink", "ok": False}]

        assert self._fix(ws, monkeypatch, Run(rc=1), issues) == []
        assert said[-1] == ("    ✖ Could not fix symlink.", "red")


class TestCheckFeatureIntegrity:
    @pytest.fixture
    def product(self, ws, monkeypatch):
        (ws / "shop" / "features" / "splent_io" / NAME).mkdir(parents=True)
        self.migrations_asked = []

        def check_migrations(name, product_path):
            self.migrations_asked.append((name, product_path))
            return True, "2 migration file(s) present (DB revision not verified)"

        monkeypatch.setattr(integrity, "_check_migrations", check_migrations)
        return str(ws / "shop")

    def test_a_migrated_feature_gets_every_check(self, product):
        pip_env = {"kind": "local", "env": "dev", "installed": {NAME: "1.0.0"}}

        results = integrity.check_feature_integrity(
            product, "splent_io", NAME, None, "migrated", pip_env=pip_env
        )

        assert results == [
            {"check": "Symlink", "ok": True, "detail": "OK"},
            {"check": "pip", "ok": True, "detail": "1.0.0"},
            {
                "check": "Migrations",
                "ok": True,
                "detail": "2 migration file(s) present (DB revision not verified)",
            },
        ]
        assert self.migrations_asked == [(NAME, product)]


def test_a_missing_feature_beside_others_is_missing(tmp_path):
    (tmp_path / "features" / "splent_io" / "splent_feature_other").mkdir(parents=True)

    assert integrity._check_symlink(str(tmp_path), "splent_io", NAME, None) == (
        False,
        "symlink missing or broken",
    )


class TestSameVersion:
    def test_text_versions_lose_only_the_leading_v(self):
        assert integrity._same_version("abc", "vabc") is True
        assert integrity._same_version("abc", "abc") is True

    def test_different_text_versions_differ(self):
        assert integrity._same_version("abc", "vabd") is False


def test_the_pip_list_is_read_with_a_bound(monkeypatch):
    run = Run()
    monkeypatch.setattr(integrity, "run", run)

    integrity._read_pip_list(["pip", "list", "--format=json"])

    assert run.calls == [
        (
            ["pip", "list", "--format=json"],
            {"check": False, "capture": True, "timeout": 60},
        )
    ]


def test_the_compose_file_is_the_one_of_this_env(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(web_container, "is_product_container", lambda: False)

    def resolve_file(path, env):
        asked.append((path, env))
        return None

    monkeypatch.setattr(compose, "resolve_file", resolve_file)

    integrity.resolve_pip_env("shop", str(tmp_path), "dev")

    assert asked == [(str(tmp_path), "dev")]


def test_the_prod_hint_rebuilds():
    assert integrity._reinstall_hint({"env": "prod"}) == (
        "rebuild and redeploy with splent product:derive --prod"
    )
    assert integrity._reinstall_hint({"env": "dev"}) == "run splent product:restart"
