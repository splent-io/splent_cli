"""feature:create writes the README.md its pyproject.toml names as the readme."""

import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_create import FEATURE_TYPES, make_feature

_CHOWN = "splent_cli.commands.feature.feature_create.os.chown"


@pytest.mark.parametrize("feature_type", FEATURE_TYPES)
def test_the_readme_pyproject_names_exists(workspace, feature_type, monkeypatch):
    monkeypatch.setattr(_CHOWN, lambda *a, **k: None)
    result = CliRunner().invoke(
        make_feature, ["splent-io/splent_feature_demo", "--type", feature_type]
    )
    assert result.exit_code == 0, result.output

    feature = workspace / "splent_feature_demo"
    data = tomllib.loads((feature / "pyproject.toml").read_text())
    readme = data["project"]["readme"]
    assert (feature / readme).is_file()

    text = (feature / readme).read_text()
    assert text.startswith("# splent_feature_demo")
    assert "splent feature:add splent_feature_demo" in text
    assert "--dry-run" in text
