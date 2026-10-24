"""feature:test in a neutral app (SD-12, SD-13).

A feature the active product does not declare used to be refused ("is not
declared in uvlhub_splent"), so feature:release could not gate it. It now
runs in a neutral app, automatically, and --neutral chooses that app for a
feature the product declares.

The neutral app ran in the product's image and refused a feature whose
dependencies that image lacks (backup: pyrage, boto3), which only a release
pinned by the product could put there. The run installs them in a virtual
environment of its own now.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement

from splent_cli.commands.feature import feature_test
from splent_cli.services import neutral_app
from splent_cli.services.neutral_app import Member


def _member(workspace: Path, name: str, version=None) -> Member:
    root = workspace / (
        f".splent_cache/features/splent_io/{name}@{version}" if version else name
    )
    (root / "src" / "splent_io" / name).mkdir(parents=True, exist_ok=True)
    return Member("splent_io", name, version, root)


@pytest.fixture
def shop(workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "shop")
    monkeypatch.setattr(feature_test.context, "require_app", lambda: "shop")
    monkeypatch.setattr(
        feature_test,
        "get_features_from_pyproject",
        lambda: [
            "splent-io/splent_feature_auth@v1.22.0",
            "splent-io/splent_feature_theme",
        ],
    )
    return workspace


def test_the_product_declares_a_feature_by_any_name(shop):
    assert feature_test.declaring_product("theme") == "shop"
    assert feature_test.declaring_product("splent-io/splent_feature_auth") == "shop"
    assert feature_test.declaring_product("recaptcha") is None


class TestFromTheCliContainer:
    @pytest.fixture
    def delegated(self, shop, monkeypatch):
        monkeypatch.setenv("SPLENT_CONTAINER", "cli")
        seen = []

        def delegate(argv):
            seen.append(argv)
            raise SystemExit(0)

        monkeypatch.setattr(feature_test, "_delegate_to_web_container", delegate)
        members = [
            _member(shop, "splent_feature_auth", "v1.22.0"),
            _member(shop, "splent_feature_recaptcha"),
        ]
        planned = []
        monkeypatch.setattr(
            feature_test,
            "neutral_plan",
            lambda ref, with_refs=(): planned.append((ref, with_refs)) or members,
        )
        return SimpleNamespace(argv=seen, planned=planned)

    def test_an_undeclared_feature_is_planned_here_and_run_there(
        self, runner, delegated
    ):
        result = runner.invoke(feature_test.feature_test, ["recaptcha", "--unit"])

        assert result.exit_code == 0, result.output
        assert delegated.planned == [("recaptcha", ())]
        assert delegated.argv == [
            [
                "recaptcha",
                "--unit",
                "--neutral",
                "--neutral-member",
                "splent-io/splent_feature_auth@v1.22.0",
                "--neutral-member",
                "splent-io/splent_feature_recaptcha",
            ]
        ]

    def test_a_declared_feature_runs_in_the_product(self, runner, delegated):
        result = runner.invoke(feature_test.feature_test, ["theme"])

        assert result.exit_code == 0, result.output
        assert delegated.planned == []
        assert delegated.argv == [["theme"]]

    def test_neutral_chooses_the_neutral_app_for_a_declared_one(
        self, runner, delegated
    ):
        result = runner.invoke(
            feature_test.feature_test, ["theme", "--neutral", "--with", "settings"]
        )

        assert result.exit_code == 0, result.output
        assert delegated.planned == [("theme", ("settings",))]
        assert delegated.argv[0][:4] == ["theme", "--with", "settings", "--neutral"]

    def test_neutral_needs_a_feature(self, runner, delegated):
        result = runner.invoke(feature_test.feature_test, ["--neutral"])

        assert result.exit_code == 2
        assert "Name it" in result.output + result.stderr
        assert delegated.argv == []


class TestInTheProductContainer:
    @pytest.fixture
    def inside(self, shop, monkeypatch):
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        monkeypatch.setattr(
            feature_test,
            "_delegate_to_web_container",
            lambda argv: pytest.fail("must not delegate inside the container"),
        )
        monkeypatch.setattr(
            feature_test,
            "_validate_testing_environment",
            lambda: pytest.fail("the product's app is not built for a neutral run"),
        )
        monkeypatch.setattr(feature_test, "_is_prod_active", lambda *a: False)
        monkeypatch.setenv("MARIADB_TEST_DATABASE", "shop_db_test")
        monkeypatch.setenv("MARIADB_DATABASE", "shop_db")
        monkeypatch.setenv("MEDIA_PUBLIC_GALLERY", "false")
        runs = []
        monkeypatch.setattr(
            feature_test,
            "run",
            lambda cmd, **kw: runs.append((cmd, kw)) or SimpleNamespace(returncode=0),
        )
        monkeypatch.setattr(neutral_app, "unmet_requirements", lambda members: [])
        installed = []

        def install(directory, unmet):
            installed.append([str(u.requirement) for u in unmet])
            return Path(directory) / "venv"

        monkeypatch.setattr(neutral_app, "install_requirements", install)
        auth = _member(shop, "splent_feature_auth", "v1.22.0")
        recaptcha = _member(shop, "splent_feature_recaptcha")
        unit = recaptcha.root / "src/splent_io/splent_feature_recaptcha/tests/unit"
        unit.mkdir(parents=True)
        (unit / "test_x.py").write_text("def test_x():\n    pass\n")
        return SimpleNamespace(
            runs=runs, auth=auth, recaptcha=recaptcha, installed=installed
        )

    def _invoke(self, runner, *args):
        return runner.invoke(
            feature_test.feature_test,
            [
                "recaptcha",
                *args,
                "--neutral-member",
                "splent-io/splent_feature_auth@v1.22.0",
                "--neutral-member",
                "splent-io/splent_feature_recaptcha",
            ],
        )

    def test_the_tests_run_in_the_neutral_app_with_its_environment(
        self, runner, inside
    ):
        result = self._invoke(runner, "--unit")

        assert result.exit_code == 0, result.output
        assert "in a neutral app" in result.output
        [(cmd, kwargs)] = inside.runs
        assert cmd[0] == "pytest"
        env = kwargs["env"]
        assert env["SPLENT_APP"] == neutral_app.APP_NAME
        assert env["MARIADB_TEST_DATABASE"] == "shop_db_test"
        assert "MEDIA_PUBLIC_GALLERY" not in env
        assert env["PYTHONPATH"].split(":")[1] == str(inside.recaptcha.root / "src")
        # The app lives in a temporary directory, gone after the run.
        assert not Path(env["WORKING_DIR"]).exists()

    def test_end_to_end_tests_are_refused(self, runner, inside):
        result = self._invoke(runner, "--e2e")

        assert result.exit_code == 1
        assert "never served" in result.output
        assert inside.runs == []

    def test_a_database_that_is_not_a_test_one_is_refused(
        self, runner, inside, monkeypatch
    ):
        monkeypatch.setenv("MARIADB_TEST_DATABASE", "shop_db")

        result = self._invoke(runner)

        assert result.exit_code == 1
        assert "'test' in its name" in result.output
        assert inside.runs == []

    def _unmet(self, monkeypatch, *requirements):
        unmet = [
            neutral_app.Unmet(Requirement(r), "recaptcha", None) for r in requirements
        ]
        monkeypatch.setattr(neutral_app, "unmet_requirements", lambda members: unmet)

    def test_what_the_image_lacks_is_installed_for_the_run(
        self, runner, inside, monkeypatch
    ):
        self._unmet(monkeypatch, "stripe>=5")

        result = self._invoke(runner, "--unit")

        assert result.exit_code == 0, result.output
        assert "stripe>=5 (recaptcha needs it, not installed)" in result.output
        assert inside.installed == [["stripe>=5"]]
        [(cmd, kwargs)] = inside.runs
        venv_dir = Path(kwargs["env"]["WORKING_DIR"]) / "venv"
        assert cmd[:3] == [str(venv_dir / "bin" / "python"), "-m", "pytest"]
        assert kwargs["env"]["VIRTUAL_ENV"] == str(venv_dir)
        assert kwargs["env"]["PATH"].startswith(str(venv_dir / "bin"))

    def test_a_splent_package_is_never_installed_over_the_workspace(
        self, runner, inside, monkeypatch
    ):
        self._unmet(monkeypatch, "splent_framework>=9", "stripe>=5")

        result = self._invoke(runner)

        assert result.exit_code == 1
        assert "splent_framework>=9 (recaptcha needs it, not installed)" in (
            result.output
        )
        assert "Update the" in result.output
        assert inside.installed == []
        assert inside.runs == []

    def test_an_install_that_fails_stops_the_run(self, runner, inside, monkeypatch):
        self._unmet(monkeypatch, "stripe>=5")

        def fail(directory, unmet):
            raise neutral_app.NeutralAppError("pip could not install it: offline")

        monkeypatch.setattr(neutral_app, "install_requirements", fail)

        result = self._invoke(runner)

        assert result.exit_code == 1
        assert "pip could not install it: offline" in result.output
        assert inside.runs == []


def test_with_needs_a_working_copy_even_in_the_neutral_app(workspace, capsys):
    with pytest.raises(SystemExit):
        feature_test._neutral_working_copies(("signup",), workspace)

    assert "splent feature:unlock signup" in capsys.readouterr().out
