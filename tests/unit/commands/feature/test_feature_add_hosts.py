"""feature:add keeps the host the user typed in the product's references."""

from click.testing import CliRunner

from splent_cli.commands.feature.feature_add import feature_add
from splent_cli.services import compose


def test_a_reference_with_a_host_keeps_it(product_workspace, tmp_path, monkeypatch):
    monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: None)
    (product_workspace / "splent_feature_notes").mkdir()

    result = CliRunner(mix_stderr=False).invoke(
        feature_add, ["github.com/drorganvidez/splent_feature_notes"]
    )

    assert result.exit_code == 0, result.output
    content = (tmp_path / "test_app" / "pyproject.toml").read_text()
    assert '"github.com/drorganvidez/splent_feature_notes"' in content
    link = tmp_path / "test_app" / "features" / "drorganvidez" / "splent_feature_notes"
    assert link.is_symlink()
