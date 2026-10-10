"""product:build output in the deploy bundle, deploy/.

The web container used to get the operator's env file bind mounted from the
host, which a host that only cloned the repository does not have where the
mount expected it. Its settings come from env_file, and an old compose file
that still carries the mount loses it.

P11-12: the collectors copied a feature's supporting files only when the
destination was missing, so an upgraded feature kept its old templates and a
removed feature left its files behind. deploy/features/ is rebuilt on every
build.
"""

import os

import pytest
import yaml
from click.testing import CliRunner

from tests.conftest import link_pinned_feature

from splent_cli.commands.product.product_build import product_build

APP = "test_app"
OLD_MOUNT = (
    "${SPLENT_HOST_DOCKER_DIR:-.}/.env.deploy:/workspace/test_app/docker/.env.deploy:ro"
)


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _build(runner):
    result = runner.invoke(product_build, ["--skip-preflight", "--no-image"])
    assert result.exit_code == 0, result.output + result.stderr
    return result


def _deploy_compose(ws):
    return yaml.safe_load((ws / APP / "deploy" / "docker-compose.yml").read_text())


def test_the_web_service_gets_its_settings_from_env_file_only(
    runner, product_workspace
):
    docker = product_workspace / APP / "docker"
    (docker / "docker-compose.prod.yml").write_text(
        f"services:\n  {APP}_web_deploy:\n    image: x\n"
        "    env_file:\n      - ./.env.deploy\n"
        "    volumes:\n      - data:/data\n"
    )
    _build(runner)
    web = _deploy_compose(product_workspace)["services"][f"{APP}_web_deploy"]
    assert web["volumes"] == ["data:/data"]
    assert web["env_file"] == [".env"]


def test_an_old_env_mount_is_dropped(runner, product_workspace):
    docker = product_workspace / APP / "docker"
    (docker / "docker-compose.prod.yml").write_text(
        f"services:\n  {APP}_web_deploy:\n    image: x\n"
        f"    volumes:\n      - {OLD_MOUNT}\n"
    )
    _build(runner)
    web = _deploy_compose(product_workspace)["services"][f"{APP}_web_deploy"]
    assert "volumes" not in web


# ── P11-12 ───────────────────────────────────────────────────────────────────


def _nginx_feature(ws, template_body, with_build=False):
    root = (
        ws / ".splent_cache" / "features" / "splent_io" / "splent_feature_nginx@v1.0.0"
    )
    docker = root / "docker"
    (docker / "nginx" / "templates").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text('[project]\nname = "splent_feature_nginx"\n')
    (docker / "nginx" / "templates" / "default.conf").write_text(template_body)
    (docker / "nginx.conf").write_text(template_body)
    build = "    build: .\n" if with_build else "    image: nginx\n"
    (docker / "docker-compose.prod.yml").write_text(
        "services:\n  splent_feature_nginx:\n" + build
    )
    if with_build:
        (docker / "Dockerfile").write_text("FROM nginx\n")
    link_pinned_feature(ws, APP, "splent_feature_nginx@v1.0.0")
    return docker


def _declare(ws, features):
    listed = ", ".join(f'"{f}"' for f in features)
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [{listed}]\n"
    )


@pytest.mark.parametrize("with_build", [False, True])
def test_rebuild_refreshes_feature_assets(runner, product_workspace, with_build):
    ws = product_workspace
    _declare(ws, ["splent-io/splent_feature_nginx@v1.0.0"])
    _nginx_feature(ws, "v1\n", with_build)
    _build(runner)
    dest = ws / APP / "deploy" / "features" / "splent_feature_nginx"
    assert (dest / "nginx" / "templates" / "default.conf").read_text() == "v1\n"

    _nginx_feature(ws, "v2\n", with_build)
    _build(runner)
    assert (dest / "nginx" / "templates" / "default.conf").read_text() == "v2\n"
    assert (dest / "nginx.conf").read_text() == "v2\n"


def test_build_drops_assets_of_removed_feature(runner, product_workspace):
    ws = product_workspace
    _declare(ws, ["splent-io/splent_feature_nginx@v1.0.0"])
    _nginx_feature(ws, "v1\n")
    _build(runner)
    features_dir = ws / APP / "deploy" / "features"
    assert (features_dir / "splent_feature_nginx").is_dir()

    _declare(ws, [])
    _build(runner)
    assert not (features_dir / "splent_feature_nginx").exists()


def test_symlinked_features_dir_is_unlinked_not_followed(
    runner, product_workspace, tmp_path_factory
):
    """Clearing deploy/features/ must never delete what a link points to."""
    outside = tmp_path_factory.mktemp("outside")
    (outside / "precious.txt").write_text("keep me")
    (product_workspace / APP / "deploy").mkdir()
    features_dir = product_workspace / APP / "deploy" / "features"
    os.symlink(outside, features_dir)

    _build(runner)

    assert (outside / "precious.txt").read_text() == "keep me"
    assert not features_dir.is_symlink()


def test_rebuilt_features_dir_is_handed_to_the_owner_of_the_product(
    runner, product_workspace
):
    """Run as root in the CLI container, the rebuilt tree must go back to the
    owner of the product, or the user can no longer git pull those paths."""
    import splent_cli.commands.product.product_build as build_module

    ws = product_workspace
    _declare(ws, ["splent-io/splent_feature_nginx@v1.0.0"])
    _nginx_feature(ws, "v1\n")
    calls = []

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            build_module,
            "give_tree_to_its_owner",
            lambda root, owner_of=None: calls.append(
                (os.path.realpath(root), os.path.realpath(owner_of))
            ),
        )
        _build(runner)

    product = ws / APP
    assert (
        os.path.realpath(product / "deploy" / "features"),
        os.path.realpath(product),
    ) in calls
