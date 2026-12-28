"""feature:unlock forgets the PyPI name of the release it leaves, as detach
does, and its --force is no longer offered."""

from click.testing import CliRunner

from splent_cli.commands.feature import feature_unlock


def test_the_pypi_name_of_the_pinned_release_is_forgotten(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[tool.splent]\n"
        'features = ["splent-io/splent_feature_notes@v1.2.0", "splent-io/splent_feature_auth@v2.0.0"]\n'
        "\n"
        "[tool.splent.distributions]\n"
        'splent_feature_notes = "splent-feature-notes-alice"\n'
        'splent_feature_auth = "splent-feature-auth-bob"\n'
    )

    feature_unlock.replace_pyproject_reference(
        str(pyproject), "splent_feature_notes", "v1.2.0"
    )

    text = pyproject.read_text()
    assert '"splent-io/splent_feature_notes"' in text
    assert "splent-feature-notes-alice" not in text
    assert 'splent_feature_auth = "splent-feature-auth-bob"' in text


def test_there_is_no_force_option():
    result = CliRunner().invoke(feature_unlock.feature_edit, ["notes", "--force"])
    assert result.exit_code == 2
    assert "No such option" in result.output
