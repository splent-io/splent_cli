"""The menu keys a product names, checked against the entries its features
register (product:validate, phase 5).

collect() builds the app and tells which feature registered each key by
wrapping the step of the boot that runs init_feature. classify() sorts the
named keys into unknown ones and ones only an environment's features
register, reading the features of the other environment from source.
run_report() builds the app in a process of its own, here or in the
product's web container.
"""

from __future__ import annotations

import importlib
import json
import sys
import threading
import textwrap

import pytest

from splent_cli.utils import menu_keys
from tests.conftest import make_cache_entry

menus = pytest.importorskip("splent_framework.nav.menu_registry")
if not hasattr(menus, "unknown_menu_keys"):  # pragma: no cover
    pytest.skip("the menu registry came with framework 1.20.0", allow_module_level=True)

from flask import Flask  # noqa: E402
from splent_framework.managers.feature_loader import FeatureIntegrator  # noqa: E402

NS = "menu_keys_test_ns"


@pytest.fixture(autouse=True)
def clean_registry():
    menus.clear_menus()
    yield
    menus.clear_menus()


@pytest.fixture
def feature(tmp_path, monkeypatch):
    """Write a feature package whose init_feature runs ``body``."""
    root = tmp_path / "src"
    (root / NS).mkdir(parents=True)
    monkeypatch.syspath_prepend(str(root))

    def make(name: str, body: str) -> str:
        package = root / NS / name
        package.mkdir()
        (package / "__init__.py").write_text(
            "from splent_framework.nav.menu_registry import (\n"
            "    register_menu_item,\n"
            "    register_user_menu_item,\n"
            ")\n\n\n"
            "def init_feature(app):\n" + textwrap.indent(body, "    ") + "\n"
        )
        importlib.invalidate_caches()
        return f"{NS}.{name}"

    yield make
    for module in list(sys.modules):
        if module == NS or module.startswith(NS + "."):
            del sys.modules[module]


def _app_of(import_names, hide=(), order=None):
    """A build_app for collect(): a bare app, its menu table, and the
    features integrated as the boot does it."""

    def build():
        app = Flask("menu_keys_test")
        app.config[menus.LAYOUT_MENU_CONFIG] = {
            "hide": list(hide),
            "order": dict(order or {}),
        }
        menus.clear_menus()
        integrator = FeatureIntegrator(app, strict=False)
        for name in import_names:
            integrator.integrate(importlib.import_module(name), name)
        return app

    return build


def _data(features=(), dev=(), prod=(), hide=(), order=None):
    return {
        "tool": {
            "splent": {
                "features": list(features),
                "features_dev": list(dev),
                "features_prod": list(prod),
                "layout": {"menu": {"hide": list(hide), "order": dict(order or {})}},
            }
        }
    }


ALPHA = (
    'register_menu_item("alpha", "Alpha", href="/alpha")\n'
    'register_user_menu_item("user_alpha", "Alpha", href="/me")\n'
)


class TestCollect:
    def test_it_reports_the_named_keys_and_who_registers_each(self, feature):
        alpha = feature("splent_feature_alpha", ALPHA)
        devtool = feature(
            "splent_feature_devtool",
            'register_menu_item("devtool", "Dev", href="/dev", section="admin")',
        )

        report = menu_keys.collect(
            _app_of(
                [alpha, devtool],
                hide=["alpha", "devtool", "ghost"],
                order={"user_alpha": 5},
            )
        )

        assert report["ok"] is True
        assert report["loaded"] == ["splent_feature_alpha", "splent_feature_devtool"]
        assert report["named"] == ["alpha", "devtool", "ghost", "user_alpha"]
        assert report["unknown"] == ["ghost"]
        assert report["owners"] == {
            "alpha": ["splent_feature_alpha"],
            "devtool": ["splent_feature_devtool"],
            "user_alpha": ["splent_feature_alpha"],
        }

    def test_a_feature_registering_a_key_again_owns_it_too(self, feature):
        alpha = feature("splent_feature_alpha", ALPHA)
        refiner = feature(
            "splent_feature_alpha_plus",
            'register_menu_item("alpha", "Alpha+", href="/alpha-plus")',
        )

        report = menu_keys.collect(_app_of([alpha, refiner], hide=["alpha"]))

        assert report["owners"] == {
            "alpha": ["splent_feature_alpha", "splent_feature_alpha_plus"]
        }

    def test_a_failed_build_names_the_missing_package(self):
        from splent_framework.managers.feature_loader import FeatureError

        def build():
            try:
                raise ModuleNotFoundError("No module named 'authlib'", name="authlib")
            except ModuleNotFoundError as e:
                raise FeatureError("Cannot import splent_io.orcid") from e

        report = menu_keys.collect(build)

        assert report["ok"] is False
        assert report["missing"] == "authlib"
        assert "Cannot import" in report["error"]

    def test_the_keys_checked_are_those_of_the_table_given(self, feature):
        alpha = feature("splent_feature_alpha", ALPHA)

        report = menu_keys.collect(
            _app_of([alpha], hide=["ghost"]), layout={"hide": ["alpha", "beta"]}
        )

        assert report["named"] == ["alpha", "beta"]
        assert report["unknown"] == ["beta"]

    def test_the_boot_is_left_as_it_was(self, feature):
        original = FeatureIntegrator.integrate

        menu_keys.collect(_app_of([feature("splent_feature_alpha", ALPHA)]))
        menu_keys.collect(lambda: 1 / 0)

        assert FeatureIntegrator.integrate is original

    def test_main_prints_the_report_after_the_prefix(self, monkeypatch, capsys):
        seen = []

        def collect(layout=None):
            seen.append(layout)
            return {"ok": True, "named": []}

        monkeypatch.setattr(menu_keys, "collect", collect)
        monkeypatch.setenv(menu_keys.LAYOUT_ENV, '{"hide": ["x"], "order": {}}')

        assert menu_keys.main() == 0
        assert seen == [{"hide": ["x"], "order": {}}]

        last = capsys.readouterr().out.splitlines()[-1]
        assert last.startswith(menu_keys.REPORT_PREFIX)
        assert json.loads(last[len(menu_keys.REPORT_PREFIX) :]) == {
            "ok": True,
            "named": [],
        }


def _report(named, unknown=(), owners=None, loaded=()):
    return {
        "ok": True,
        "named": sorted(named),
        "unknown": list(unknown),
        "owners": owners or {},
        "loaded": list(loaded),
    }


def _cached_feature(workspace, name, body, version="v1.0.0"):
    """A release of a feature in the cache, as product:resolve leaves it."""
    root = make_cache_entry(workspace, "splent_io", name, version)
    (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    package = root / "src" / "splent_io" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(body)
    return f"splent-io/{name}@{version}"


class TestClassify:
    def test_a_key_a_base_feature_registers_is_known(self, tmp_path):
        data = _data(features=["splent-io/splent_feature_auth@v1.0.0"], hide=["login"])
        report = _report(
            ["login"],
            owners={"login": ["splent_feature_auth"]},
            loaded=["splent_feature_auth"],
        )

        check = menu_keys.classify(report, data, str(tmp_path), str(tmp_path / "p"))

        assert check.unknown == [] and check.env_only == {}

    def test_a_key_no_feature_registers_is_unknown(self, tmp_path):
        data = _data(features=["splent-io/splent_feature_auth@v1.0.0"], hide=["logn"])
        report = _report(["logn"], unknown=["logn"], loaded=["splent_feature_auth"])

        check = menu_keys.classify(report, data, str(tmp_path), str(tmp_path / "p"))

        assert check.unknown == ["logn"]
        assert check.hide == ["logn"]

    def test_a_key_only_a_dev_feature_registers_is_dev_only(self, tmp_path):
        data = _data(
            features=["splent-io/splent_feature_auth@v1.0.0"],
            dev=["splent-io/splent_feature_mailhog@v1.1.0"],
            hide=["mailhog"],
        )
        report = _report(
            ["mailhog"],
            owners={"mailhog": ["splent_feature_mailhog"]},
            loaded=["splent_feature_auth", "splent_feature_mailhog"],
        )

        check = menu_keys.classify(report, data, str(tmp_path), str(tmp_path / "p"))

        assert check.unknown == []
        assert check.env_only == {"mailhog": (["dev"], ["splent_feature_mailhog"])}

    def test_built_for_prod_a_dev_feature_is_read_from_its_source(self, tmp_path):
        mailhog = _cached_feature(
            tmp_path,
            "splent_feature_mailhog",
            "def init_feature(app):\n"
            "    register_menu_item(\n"
            '        "mailhog", "Mailhog", href="http://localhost:8025"\n'
            "    )\n",
        )
        data = _data(
            features=["splent-io/splent_feature_auth@v1.0.0"],
            dev=[mailhog],
            hide=["mailhog", "ghost"],
        )
        report = _report(
            ["mailhog", "ghost"],
            unknown=["ghost", "mailhog"],
            loaded=["splent_feature_auth"],
        )

        check = menu_keys.classify(report, data, str(tmp_path), str(tmp_path / "p"))

        assert check.env_only == {"mailhog": (["dev"], ["splent_feature_mailhog"])}
        assert check.unknown == ["ghost"]
        assert check.unchecked == {}

    def test_a_key_a_feature_with_no_local_copy_may_register_is_not_checked(
        self, tmp_path
    ):
        # Built for prod, with no copy of phpmyadmin to read: its key may be
        # there, so it is not called unknown.
        data = _data(
            features=["splent-io/splent_feature_auth@v1.0.0"],
            dev=["splent-io/splent_feature_phpmyadmin@v1.0.3"],
            hide=["phpmyadmin"],
        )
        report = _report(
            ["phpmyadmin"], unknown=["phpmyadmin"], loaded=["splent_feature_auth"]
        )

        check = menu_keys.classify(report, data, str(tmp_path), str(tmp_path / "p"))

        assert check.unknown == []
        assert check.unchecked == {"phpmyadmin": ["splent_feature_phpmyadmin"]}

    def test_a_key_with_an_entry_is_not_held_back_by_a_feature_not_read(self, tmp_path):
        data = _data(
            features=["splent-io/splent_feature_auth@v1.0.0"],
            dev=["splent-io/splent_feature_phpmyadmin@v1.0.3"],
            hide=["login"],
        )
        report = _report(
            ["login"],
            owners={"login": ["splent_feature_auth"]},
            loaded=["splent_feature_auth"],
        )

        check = menu_keys.classify(report, data, str(tmp_path), str(tmp_path / "p"))

        assert check.unknown == [] and check.unchecked == {}
        assert check.env_only == {}

    def test_only_the_keys_no_feature_read_registers_wait_on_one_not_read(
        self, tmp_path
    ):
        mailhog = _cached_feature(
            tmp_path,
            "splent_feature_mailhog",
            'register_menu_item("mailhog", "Mailhog", href="/m")\n',
        )
        data = _data(
            features=["splent-io/splent_feature_auth@v1.0.0"],
            dev=[mailhog, "splent-io/splent_feature_phpmyadmin@v1.0.3"],
            hide=["mailhog", "phpmyadmin"],
        )
        report = _report(
            ["mailhog", "phpmyadmin"],
            unknown=["mailhog", "phpmyadmin"],
            loaded=["splent_feature_auth"],
        )

        check = menu_keys.classify(report, data, str(tmp_path), str(tmp_path / "p"))

        assert check.env_only == {"mailhog": (["dev"], ["splent_feature_mailhog"])}
        assert check.unchecked == {"phpmyadmin": ["splent_feature_phpmyadmin"]}
        assert check.unknown == []

    def test_a_key_registered_outside_init_feature_is_known(self, tmp_path):
        data = _data(dev=["splent-io/splent_feature_mailhog@v1.1.0"], hide=["x"])
        report = _report(["x"], loaded=["splent_feature_mailhog"])

        check = menu_keys.classify(report, data, str(tmp_path), str(tmp_path / "p"))

        assert check.unknown == [] and check.env_only == {}

    def test_a_key_both_environments_register_is_not_env_only(self, tmp_path):
        relay = _cached_feature(
            tmp_path,
            "splent_feature_relay",
            'register_menu_item(key="mail_admin", label="Mail", href="/m")\n',
        )
        data = _data(
            dev=["splent-io/splent_feature_mailhog@v1.1.0"],
            prod=[relay],
            hide=["mail_admin"],
        )
        report = _report(
            ["mail_admin"],
            owners={"mail_admin": ["splent_feature_mailhog"]},
            loaded=["splent_feature_mailhog"],
        )

        check = menu_keys.classify(report, data, str(tmp_path), str(tmp_path / "p"))

        assert check.unknown == [] and check.env_only == {}


class _Result:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


class TestRun:
    def test_the_report_is_found_among_what_the_app_logs(self, monkeypatch):
        out = "INFO loading\n" + menu_keys.REPORT_PREFIX + '{"ok": true}\nbye\n'
        monkeypatch.setattr(
            "splent_cli.utils.proc.run", lambda *a, **k: _Result(stdout=out)
        )

        assert menu_keys._run(["x"], where="here", timeout=1) == {"ok": True}

    def test_an_older_cli_in_the_container_is_named(self, monkeypatch):
        err = f"/usr/bin/python: No module named {menu_keys.MODULE}\n"
        monkeypatch.setattr(
            "splent_cli.utils.proc.run",
            lambda *a, **k: _Result(stderr=err, returncode=1),
        )

        with pytest.raises(menu_keys.Unavailable, match="1.37.0 or later"):
            menu_keys._run(["x"], where="in demo_web", timeout=1)

    def test_no_report_says_how_the_build_ended(self, monkeypatch):
        monkeypatch.setattr(
            "splent_cli.utils.proc.run",
            lambda *a, **k: _Result(stderr="Traceback\nKeyError: 'X'\n", returncode=1),
        )

        with pytest.raises(menu_keys.Unavailable, match="KeyError: 'X'"):
            menu_keys._run(["x"], where="here", timeout=1)


LAYOUT = {"hide": ["a"], "order": {}}


class TestRunReport:
    @pytest.fixture
    def calls(self, monkeypatch):
        calls = []
        replies = {}

        def fake_run(cmd, *, where, timeout, env=None):
            calls.append((cmd, where))
            return replies[cmd[0]]

        monkeypatch.setattr(menu_keys, "_run", fake_run)
        monkeypatch.setattr(
            "splent_cli.services.web_container.is_product_container", lambda: False
        )
        return calls, replies

    def test_an_app_built_here_is_reported_from_here(self, calls, monkeypatch):
        calls, replies = calls
        replies[sys.executable] = {"ok": True, "named": []}

        assert menu_keys.run_report("demo", LAYOUT) == ({"ok": True, "named": []}, None)
        assert len(calls) == 1

    def test_a_missing_package_moves_the_check_to_the_web_container(
        self, calls, monkeypatch
    ):
        calls, replies = calls
        replies[sys.executable] = {
            "ok": False,
            "error": "x",
            "missing": "a_package_nobody_has",
        }
        replies["docker"] = {"ok": True, "named": ["a"]}
        monkeypatch.setattr(menu_keys, "_web_container_running", lambda name: True)

        report, container = menu_keys.run_report("demo", LAYOUT)

        assert (report, container) == ({"ok": True, "named": ["a"]}, "demo_web")
        cmd, where = calls[-1]
        assert cmd[:2] == ["docker", "exec"] and "demo_web" in cmd
        assert cmd[-1] == f"python -m {menu_keys.MODULE}"
        assert f"{menu_keys.LAYOUT_ENV}={json.dumps(LAYOUT)}" in cmd
        assert where == "in demo_web"

    def test_without_the_web_container_the_failure_is_returned(
        self, calls, monkeypatch
    ):
        calls, replies = calls
        failure = {"ok": False, "error": "x", "missing": "a_package_nobody_has"}
        replies[sys.executable] = failure
        monkeypatch.setattr(menu_keys, "_web_container_running", lambda name: False)

        assert menu_keys.run_report("demo", LAYOUT) == (failure, None)
        assert len(calls) == 1

    def test_after_a_missing_package_both_places_build_at_once(
        self, calls, monkeypatch
    ):
        calls, replies = calls
        replies[sys.executable] = {
            "ok": False,
            "error": "x",
            "missing": "a_package_nobody_has",
        }
        replies["docker"] = {"ok": True, "named": ["a"]}
        monkeypatch.setattr(menu_keys, "_web_container_running", lambda name: True)
        menu_keys.run_report("demo", LAYOUT)
        both = threading.Barrier(2, timeout=5)

        def fake_run(cmd, *, where, timeout, env=None):
            both.wait()  # the one here and the one there run together
            return replies[cmd[0]]

        monkeypatch.setattr(menu_keys, "_run", fake_run)

        assert menu_keys.run_report("demo", LAYOUT) == (
            {"ok": True, "named": ["a"]},
            "demo_web",
        )

    def test_an_app_built_here_again_wins_and_is_remembered(self, calls, monkeypatch):
        calls, replies = calls
        replies[sys.executable] = {
            "ok": False,
            "error": "x",
            "missing": "a_package_nobody_has",
        }
        replies["docker"] = {"ok": True, "named": ["there"]}
        monkeypatch.setattr(menu_keys, "_web_container_running", lambda name: True)
        menu_keys.run_report("demo", LAYOUT)

        replies[sys.executable] = {"ok": True, "named": ["here"]}
        assert menu_keys.run_report("demo", LAYOUT) == (
            {"ok": True, "named": ["here"]},
            None,
        )
        calls.clear()
        assert menu_keys.run_report("demo", LAYOUT) == (
            {"ok": True, "named": ["here"]},
            None,
        )
        assert [where for _, where in calls] == ["here"]

    def test_the_build_here_sees_the_shell_not_the_workspace_env(self, monkeypatch):
        import splent_cli

        monkeypatch.setattr(splent_cli, "SHELL_ENV", {"PATH": "/bin"})
        monkeypatch.setenv("SPLENT_ENV", "from-the-workspace-env")
        monkeypatch.setenv("WORKING_DIR", "/ws")
        monkeypatch.delenv("SPLENT_APP", raising=False)
        monkeypatch.delenv("SPLENT_HOST_PROJECT_DIR", raising=False)

        env = menu_keys._child_env("demo", '{"hide": []}')

        assert env == {
            "PATH": "/bin",
            "WORKING_DIR": "/ws",
            "SPLENT_APP": "demo",
            menu_keys.LAYOUT_ENV: '{"hide": []}',
        }
