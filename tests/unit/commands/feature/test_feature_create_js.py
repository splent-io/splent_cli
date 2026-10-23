"""feature:create writes a JavaScript bundle only when asked (FW-8).

Every full feature got assets/js/scripts.js, a comment, and the
webpack.config.js that compiles it. A webpack runs for each such config, a
watcher at every development start of a product with the feature editable
and a build at each release, so a feature with no JavaScript paid for both
for nothing.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_clean import _scaffold_names
from splent_cli.commands.feature.feature_create import (
    FEATURE_TYPES,
    JS_FILES,
    make_feature,
)
from splent_cli.commands.feature.feature_refine import _scaffold_renderings

_CHOWN = "splent_cli.commands.feature.feature_create.os.chown"
PACKAGE = "src/splent_io/splent_feature_demo"


@pytest.fixture
def create(workspace, monkeypatch):
    monkeypatch.setattr(_CHOWN, lambda *a, **k: None)

    def run(*args):
        result = CliRunner().invoke(
            make_feature, ["splent-io/splent_feature_demo", "--no-git", *args]
        )
        assert result.exit_code == 0, result.output
        return workspace / "splent_feature_demo" / PACKAGE

    return run


@pytest.mark.parametrize("feature_type", FEATURE_TYPES)
def test_no_feature_gets_one_unasked(create, feature_type):
    package = create("--type", feature_type)

    assert not (package / "assets").exists()


@pytest.mark.parametrize("feature_type", FEATURE_TYPES)
def test_js_gives_any_feature_its_entry_point_and_config(create, feature_type):
    package = create("--type", feature_type, "--js")

    for rel in JS_FILES:
        assert (package / rel).is_file(), rel
    config = (package / "assets/js/webpack.config.js").read_text()
    assert "splent_feature_demo.bundle.js" in config


def test_clean_and_refine_still_know_the_files_as_scaffold(create):
    """A feature created with --js, or by a CLI that always wrote them, has
    them, and feature:clean and feature:refine tell them from real code."""
    package = create("--js")

    assert "assets" in _scaffold_names()
    for rel in JS_FILES:
        text = (package / rel).read_text().strip()
        assert text in _scaffold_renderings(str(package / rel)), rel
