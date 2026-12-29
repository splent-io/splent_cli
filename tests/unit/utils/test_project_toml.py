"""A product that follows its line, through the CLI's one way to read it."""

import click
import pytest

from splent_cli.utils.feature_utils import load_product_pyproject
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.toml_edit import write_toml

RELEASE = """
[line]
name = "wiki_spl"
version = "1.0.0"
[runtime]
splent_framework = "1.46.0"
[features.auth]
package = "splent_io/splent_feature_auth"
version = "v1.0.0"
always = true
[features.mail]
package = "splent_io/splent_feature_mail"
version = "v2.0.0"
"""
PRODUCT = """\
[project]
name = "my_wiki"

[tool.splent]
# The release of the line this wiki follows.
line = "wiki_spl@1.0.0"
select = []

[tool.splent.config]
SITE_NAME = "My wiki"  # shown in the header
"""
AUTH = "splent_io/splent_feature_auth@v1.0.0"
MAIL = "splent_io/splent_feature_mail@v2.0.0"


@pytest.fixture
def product(tmp_path):
    (tmp_path / "pyproject.toml").write_text(PRODUCT)
    (tmp_path / "splent.line.toml").write_text(RELEASE)
    return tmp_path


def _features(data):
    return data["tool"]["splent"]["features"]


def test_every_reader_sees_the_features_of_the_line(product):
    path = product / "pyproject.toml"
    assert _features(load_toml(path)) == [AUTH]
    assert _features(load_product_pyproject(str(product))) == [AUTH]


def test_a_command_that_adds_a_feature_writes_a_choice(product):
    path = product / "pyproject.toml"
    data = load_toml(path)
    _features(data).append(MAIL)
    write_toml(path, data)

    text = path.read_text()
    assert text.replace('["mail"]', "[]") == PRODUCT
    assert _features(load_toml(path)) == [AUTH, MAIL]


def test_reading_and_writing_leaves_the_file_as_it_was(product):
    path = product / "pyproject.toml"
    write_toml(path, load_toml(path))
    assert path.read_text() == PRODUCT


def test_what_does_not_fit_is_said_without_a_traceback(product):
    path = product / "pyproject.toml"
    data = load_toml(path)
    data["tool"]["splent"]["features"] = []
    with pytest.raises(click.ClickException, match="auth cannot be taken out"):
        write_toml(path, data)
    assert path.read_text() == PRODUCT
    (product / "splent.line.toml").unlink()
    with pytest.raises(click.ClickException, match="is missing"):
        load_toml(path)
