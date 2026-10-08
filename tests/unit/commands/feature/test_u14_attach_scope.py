"""A new version, or an editable copy, stays in the list its feature is
declared in, unless --dev, --prod or the feature's contract env says otherwise.

Releasing a dev-only feature with `feature:release --attach` used to move it
into `features`, and with it into the production image.
"""

import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_add import feature_add
from splent_cli.commands.feature.feature_attach import feature_attach

NAME = "splent_feature_fakedata"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture(autouse=True)
def no_web_container(monkeypatch):
    from splent_cli.services import compose

    monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: None)


def _write(workspace, body):
    path = workspace / "test_app" / "pyproject.toml"
    path.write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n[tool.splent]\n' + body
    )
    return path


def _splent(workspace):
    text = (workspace / "test_app" / "pyproject.toml").read_text()
    return tomllib.loads(text)["tool"]["splent"]


def _cache(workspace, version, contract_env=None):
    d = workspace / ".splent_cache" / "features" / "splent_io" / f"{NAME}@{version}"
    d.mkdir(parents=True)
    text = f'[project]\nname = "{NAME}"\nversion = "1.0.0"\n'
    if contract_env:
        text += f'\n[tool.splent.contract]\nenv = "{contract_env}"\n'
    (d / "pyproject.toml").write_text(text)
    return d


def _editable(workspace, contract_env=None):
    d = workspace / NAME
    d.mkdir()
    text = f'[project]\nname = "{NAME}"\nversion = "1.0.0"\n'
    if contract_env:
        text += f'\n[tool.splent.contract]\nenv = "{contract_env}"\n'
    (d / "pyproject.toml").write_text(text)
    return d


class TestAttach:
    def test_a_new_version_stays_in_features_dev(self, runner, product_workspace):
        _write(
            product_workspace,
            'features = ["splent_io/splent_feature_auth@v1.0.0"]\n'
            f'features_dev = ["splent_io/{NAME}@v1.0.0"]\n',
        )
        _cache(product_workspace, "v1.1.0")

        result = runner.invoke(feature_attach, [f"splent_io/{NAME}", "v1.1.0"])

        assert result.exit_code == 0, result.output
        splent = _splent(product_workspace)
        assert splent["features"] == ["splent_io/splent_feature_auth@v1.0.0"]
        assert splent["features_dev"] == [f"splent_io/{NAME}@v1.1.0"]

    def test_a_feature_in_two_env_lists_stays_in_both(self, runner, product_workspace):
        _write(
            product_workspace,
            f'features_dev = ["splent_io/{NAME}@v1.0.0"]\n'
            f'features_prod = ["splent_io/{NAME}@v1.0.0"]\n',
        )
        _cache(product_workspace, "v1.1.0")

        result = runner.invoke(feature_attach, [f"splent_io/{NAME}", "v1.1.0"])

        assert result.exit_code == 0, result.output
        splent = _splent(product_workspace)
        assert splent["features_dev"] == [f"splent_io/{NAME}@v1.1.0"]
        assert splent["features_prod"] == [f"splent_io/{NAME}@v1.1.0"]
        assert splent.get("features", []) == []

    def test_a_flag_still_moves_it(self, runner, product_workspace):
        _write(product_workspace, f'features_dev = ["splent_io/{NAME}@v1.0.0"]\n')
        _cache(product_workspace, "v1.1.0")

        result = runner.invoke(
            feature_attach, [f"splent_io/{NAME}", "v1.1.0", "--prod"]
        )

        assert result.exit_code == 0, result.output
        splent = _splent(product_workspace)
        assert splent["features_dev"] == []
        assert splent["features_prod"] == [f"splent_io/{NAME}@v1.1.0"]

    def test_the_contract_env_still_decides(self, runner, product_workspace):
        _write(product_workspace, f'features = ["splent_io/{NAME}@v1.0.0"]\n')
        _cache(product_workspace, "v1.1.0", contract_env="dev")

        result = runner.invoke(feature_attach, [f"splent_io/{NAME}", "v1.1.0"])

        assert result.exit_code == 0, result.output
        splent = _splent(product_workspace)
        assert splent["features"] == []
        assert splent["features_dev"] == [f"splent_io/{NAME}@v1.1.0"]

    def test_a_first_attach_goes_to_features(self, runner, product_workspace):
        _write(product_workspace, "features = []\n")
        _cache(product_workspace, "v1.1.0")

        result = runner.invoke(feature_attach, [f"splent_io/{NAME}", "v1.1.0"])

        assert result.exit_code == 0, result.output
        assert _splent(product_workspace)["features"] == [f"splent_io/{NAME}@v1.1.0"]

    def test_the_same_version_in_its_list_is_already_there(
        self, runner, product_workspace
    ):
        _write(product_workspace, f'features_dev = ["splent_io/{NAME}@v1.1.0"]\n')
        _cache(product_workspace, "v1.1.0")

        result = runner.invoke(feature_attach, [f"splent_io/{NAME}", "v1.1.0"])

        assert result.exit_code == 0, result.output
        assert "already in features_dev" in result.output
        assert _splent(product_workspace)["features_dev"] == [
            f"splent_io/{NAME}@v1.1.0"
        ]


class TestAdd:
    def test_an_editable_copy_stays_in_features_dev(self, runner, product_workspace):
        _write(
            product_workspace,
            'features = ["splent_io/splent_feature_auth@v1.0.0"]\n'
            f'features_dev = ["splent_io/{NAME}@v1.0.0"]\n',
        )
        _editable(product_workspace)

        result = runner.invoke(feature_add, [f"splent_io/{NAME}"])

        assert result.exit_code == 0, result.output
        splent = _splent(product_workspace)
        assert splent["features"] == ["splent_io/splent_feature_auth@v1.0.0"]
        assert splent["features_dev"] == [f"splent_io/{NAME}"]

    def test_a_flag_still_moves_it(self, runner, product_workspace):
        _write(product_workspace, f'features_dev = ["splent_io/{NAME}@v1.0.0"]\n')
        _editable(product_workspace)

        result = runner.invoke(feature_add, [f"splent_io/{NAME}", "--prod"])

        assert result.exit_code == 0, result.output
        splent = _splent(product_workspace)
        assert splent["features_dev"] == []
        assert splent["features_prod"] == [f"splent_io/{NAME}"]

    def test_the_contract_env_still_decides(self, runner, product_workspace):
        _write(product_workspace, f'features = ["splent_io/{NAME}@v1.0.0"]\n')
        _editable(product_workspace, contract_env="prod")

        result = runner.invoke(feature_add, [f"splent_io/{NAME}"])

        assert result.exit_code == 0, result.output
        splent = _splent(product_workspace)
        assert splent["features"] == []
        assert splent["features_prod"] == [f"splent_io/{NAME}"]

    def test_a_first_add_goes_to_features(self, runner, product_workspace):
        _write(product_workspace, "features = []\n")
        _editable(product_workspace)

        result = runner.invoke(feature_add, [f"splent_io/{NAME}"])

        assert result.exit_code == 0, result.output
        assert _splent(product_workspace)["features"] == [f"splent_io/{NAME}"]
