"""product:release names the image after the product and publishes from the
official repository, whatever the folder and the clone are called.

A product was released from a checkout in hub/ cloned from its source
mirror on GitHub: the release reached the mirror alone, and the image was
named git.splent.io/acme/hub, an organisation the registry does not know,
instead of git.splent.io/splent-io/hub_app.
"""

import subprocess

import pytest

from splent_cli.commands.product import product_release as module

PYPROJECT = """\
[project]
name = "hub_app"
version = "3.0.11"

[tool.splent]
features = ["splent-io/splent_feature_auth@v1.0.0"]

[tool.splent.release]
channels = ["forge", "docker"]
registries = ["forge"]

[tool.splent.release.source_mirror]
url = "https://github.com/acme/hub"
branches = ["main"]
"""


@pytest.fixture
def product(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    path = tmp_path / "hub"
    path.mkdir()
    (path / "pyproject.toml").write_text(PYPROJECT)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    return path


def _origin(path, url):
    subprocess.run(["git", "remote", "add", "origin", url], cwd=path, check=True)


def test_the_image_is_named_after_the_product_not_its_folder(product):
    targets = module.release_targets("hub", "3.0.12", str(product), "splent-io")

    forge = next(t for t in targets if t.registry == "forge")
    assert forge.repository.endswith("/splent-io/hub_app")
    assert "3.0.12" in forge.tags


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:acme/hub.git",
        "https://github.com/acme/hub.git",
        "ssh://git@github.com/Acme/hub",
    ],
)
def test_a_checkout_of_the_mirror_is_refused(product, url):
    _origin(product, url)

    with pytest.raises(SystemExit) as exc:
        module._refuse_a_mirror_as_origin(str(product))
    assert "origin is the product's source mirror" in str(exc.value)


def test_the_official_repository_goes_on(product):
    _origin(product, "ssh://git@git.splent.io:2223/splent-io/hub_app.git")

    module._refuse_a_mirror_as_origin(str(product))  # must not raise


def test_a_product_without_a_mirror_goes_on(product):
    (product / "pyproject.toml").write_text(
        PYPROJECT.split("[tool.splent.release.source_mirror]")[0]
    )
    _origin(product, "git@github.com:acme/hub.git")

    module._refuse_a_mirror_as_origin(str(product))  # must not raise


def test_the_release_is_called_by_the_products_name(product, monkeypatch):
    """Its commit says "release hub_app", as every release before it."""
    from click.testing import CliRunner

    seen = {}

    def pipeline(name, path, version, **kwargs):
        seen["name"], seen["path"] = name, path

    monkeypatch.setattr(module.release, "run_release_pipeline", pipeline)
    monkeypatch.setattr(
        module.release_workspace, "in_development_mode", lambda p: False
    )
    monkeypatch.setattr(module, "_guard_all_features_pinned", lambda p: None)
    monkeypatch.setattr(module, "_guard_deployable", lambda *a: None)
    monkeypatch.setattr(module, "_refuse_a_mirror_as_origin", lambda p: None)
    monkeypatch.setattr(module.release, "get_repo_from_path", lambda p: "splent-io/x")
    monkeypatch.setattr(module.release, "resolve_channels", lambda *a, **k: ["forge"])
    monkeypatch.setattr(module.release, "confirm_single_channel", lambda *a, **k: None)

    # by its name, though its folder is hub
    result = CliRunner(mix_stderr=False).invoke(
        module.product_release,
        ["3.0.13", "--product", "hub_app", "--no-docker", "--no-mirror"],
    )

    assert result.exit_code == 0, result.output + result.stderr
    assert seen == {"name": "hub_app", "path": str(product)}
