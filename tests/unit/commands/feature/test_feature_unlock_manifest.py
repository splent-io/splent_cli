"""feature:unlock moves the manifest record along with the declaration.

The git, pip and webpack steps are stubbed; what matters here is the
bookkeeping the command leaves in the product.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_unlock as module
from splent_cli.utils.manifest import read_manifest, set_feature_state


FEATURE = "splent_feature_notes"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def pinned_product(product_workspace, monkeypatch):
    """A product pinning v1.0.0, with the snapshot in the cache and no network."""
    snapshot = (
        product_workspace
        / ".splent_cache"
        / "features"
        / "splent_io"
        / f"{FEATURE}@v1.0.0"
    )
    snapshot.mkdir(parents=True)
    (snapshot / "pyproject.toml").write_text(f'[project]\nname = "{FEATURE}"\n')
    (product_workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        f'[tool.splent]\nfeatures = ["splent_io/{FEATURE}@v1.0.0"]\n'
    )
    product_path = str(product_workspace / "test_app")
    set_feature_state(
        product_path,
        "test_app",
        f"splent_io/{FEATURE}@v1.0.0",
        "installed",
        namespace="splent_io",
        name=FEATURE,
        version="v1.0.0",
        mode="pinned",
    )
    monkeypatch.setattr(module, "ensure_git_main", lambda *a, **k: None)
    monkeypatch.setattr(module, "_hot_reinstall", lambda *a, **k: None)
    monkeypatch.setattr(module, "_compile_assets", lambda *a, **k: None)
    monkeypatch.setattr(module, "_warn_no_push_access", lambda *a, **k: None)
    return product_workspace


def test_the_pinned_record_becomes_the_editable_one(runner, pinned_product):
    """It used to leave the pinned record in place and write no editable one,
    so the product reported a version it no longer declared and had no
    record of the copy it actually ran."""
    product_path = str(pinned_product / "test_app")

    result = runner.invoke(module.feature_edit, [FEATURE])

    assert result.exit_code == 0, result.output
    features = read_manifest(product_path)["features"]
    assert f"splent_io/{FEATURE}@v1.0.0" not in features
    editable = features[f"splent_io/{FEATURE}"]
    assert editable["mode"] == "editable"
    assert editable["version"] is None
    assert editable["state"] == "declared"


def test_the_declaration_and_the_link_move_too(runner, pinned_product):
    runner.invoke(module.feature_edit, [FEATURE])

    pyproject = (pinned_product / "test_app" / "pyproject.toml").read_text()
    assert f'"splent_io/{FEATURE}"' in pyproject
    assert "@v1.0.0" not in pyproject
    links = sorted(os.listdir(pinned_product / "test_app" / "features" / "splent_io"))
    assert links == [FEATURE]
    assert (pinned_product / FEATURE / "pyproject.toml").is_file()
