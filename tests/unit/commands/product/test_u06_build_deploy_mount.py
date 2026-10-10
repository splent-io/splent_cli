"""product:build output in docker/.

P11-06 / D01-05 / D02-08: the .env.deploy bind mount was injected into a
service named <product>_web, but the prod template names it
<product>_web_deploy, so the mount never reached the compose file. It now
targets <product>_web_deploy, falls back to <product>_web for older
compose files, and warns when neither exists.

P11-12: the collectors copied a feature's supporting files only when the
destination was missing, so an upgraded feature kept its old templates and a
removed feature left its files behind. docker/features/ is now rebuilt on
every build.
"""

import os

import pytest
import yaml
from click.testing import CliRunner

from tests.conftest import link_pinned_feature

from splent_cli.commands.product.product_build import product_build

APP = "test_app"
MOUNT = (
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
    return yaml.safe_load(
        (ws / APP / "docker" / "docker-compose.deploy.yml").read_text()
    )


# ── P11-06 ───────────────────────────────────────────────────────────────────


def test_build_injects_env_deploy_mount_into_web_deploy(runner, product_workspace):
    docker = product_workspace / APP / "docker"
    (docker / "docker-compose.prod.yml").write_text(
        f"services:\n  {APP}_web_deploy:\n    image: x\n"
        "    volumes:\n      - data:/data\n"
    )
    _build(runner)
    services = _deploy_compose(product_workspace)["services"]
    assert services[f"{APP}_web_deploy"]["volumes"] == ["data:/data", MOUNT]


def test_build_falls_back_to_web_for_old_compose_files(runner, product_workspace):
    docker = product_workspace / APP / "docker"
    (docker / "docker-compose.prod.yml").write_text(
        f"services:\n  {APP}_web:\n    image: x\n"
    )
    _build(runner)
    assert _deploy_compose(product_workspace)["services"][f"{APP}_web"]["volumes"] == [
        MOUNT
    ]


def test_build_warns_when_no_web_service(runner, product_workspace):
    docker = product_workspace / APP / "docker"
    (docker / "docker-compose.prod.yml").write_text(
        "services:\n  other:\n    image: x\n"
    )
    result = _build(runner)
    assert f"No {APP}_web_deploy service" in result.output
    assert "volumes" not in _deploy_compose(product_workspace)["services"]["other"]


def test_rebuild_does_not_mount_twice(runner, product_workspace):
    docker = product_workspace / APP / "docker"
    (docker / "docker-compose.prod.yml").write_text(
        f"services:\n  {APP}_web_deploy:\n    image: x\n    volumes:\n      - {MOUNT}\n"
    )
    _build(runner)
    vols = _deploy_compose(product_workspace)["services"][f"{APP}_web_deploy"][
        "volumes"
    ]
    assert vols == [MOUNT]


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
    dest = ws / APP / "docker" / "features" / "splent_feature_nginx"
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
    features_dir = ws / APP / "docker" / "features"
    assert (features_dir / "splent_feature_nginx").is_dir()

    _declare(ws, [])
    _build(runner)
    assert not (features_dir / "splent_feature_nginx").exists()


def test_symlinked_features_dir_is_unlinked_not_followed(
    runner, product_workspace, tmp_path_factory
):
    """Clearing docker/features/ must never delete what a link points to."""
    outside = tmp_path_factory.mktemp("outside")
    (outside / "precious.txt").write_text("keep me")
    features_dir = product_workspace / APP / "docker" / "features"
    os.symlink(outside, features_dir)

    _build(runner)

    assert (outside / "precious.txt").read_text() == "keep me"
    assert not features_dir.is_symlink()


def test_rebuilt_features_dir_is_handed_to_the_owner_of_docker(
    runner, product_workspace
):
    """Run as root in the CLI container, the rebuilt tree must go back to the
    owner of docker/, or the user can no longer git pull those paths."""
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

    docker = ws / APP / "docker"
    assert (
        os.path.realpath(docker / "features"),
        os.path.realpath(docker),
    ) in calls
