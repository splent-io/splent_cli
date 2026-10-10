"""A production host can run the image a release published, not only its own build.

The deploy compose names the web image ``${SPLENT_IMAGE:-<product>:latest}``.
Unset, the host runs what product:build made there, as before. Set to a
registry image (the release's stable channel), product:deploy pulls it first,
because Compose only pulls an image it does not have and would otherwise
redeploy an older copy of the same tag.
"""

from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from splent_cli.commands.product.product_deploy import product_deploy
from splent_cli.utils.template_drift import product_ctx, render_template


def test_the_prod_compose_template_follows_splent_image():
    text = render_template(
        "product/product_docker-compose.prod.yml.j2", product_ctx("probe_app")
    )
    assert "image: ${SPLENT_IMAGE:-probe_app:latest}" in text


def _deploy(tmp_path, monkeypatch, env_text, pull_rc=0):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    docker_dir = tmp_path / "test_app" / "docker"
    docker_dir.mkdir(parents=True)
    (docker_dir.parent / "deploy").mkdir(exist_ok=True)
    (docker_dir.parent / "deploy" / ".env.example").write_text("FLASK_APP=app\n")
    (docker_dir.parent / "deploy" / ".env").write_text(env_text)
    (docker_dir.parent / "deploy" / "docker-compose.yml").write_text(
        "services:\n  test_app_web_deploy:\n    image: ${SPLENT_IMAGE:-test_app:latest}\n"
    )
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        result = MagicMock()
        result.returncode = pull_rc if "pull" in cmd else 0
        result.stdout, result.stderr = "", "denied: requested access is refused"
        return result

    with (
        patch("splent_cli.commands.product.product_deploy.require_docker"),
        patch(
            "splent_cli.commands.product.product_derive._extract_host_ports",
            return_value=[],
        ),
        patch(
            "splent_cli.commands.product.product_deploy.subprocess.run",
            side_effect=fake_run,
        ),
        patch("splent_cli.services.compose.ensure_network"),
        patch(
            "splent_cli.services.compose.legacy_deploy_project_notice",
            return_value=None,
        ),
    ):
        result = CliRunner(mix_stderr=False).invoke(product_deploy, ["--ci"])
    return result, calls


def test_a_registry_image_is_pulled_before_the_containers_start(tmp_path, monkeypatch):
    image = "git.splent.io/splent-io/test_app:stable"
    result, calls = _deploy(
        tmp_path, monkeypatch, f"FLASK_APP=app\nSPLENT_IMAGE={image}\n"
    )
    assert result.exit_code == 0, result.output + result.stderr
    pulls = [c for c in calls if "pull" in c]
    assert pulls and pulls[0][-1] == "test_app_web_deploy"
    assert calls.index(pulls[0]) < next(i for i, c in enumerate(calls) if "up" in c)
    assert f"pulling {image}" in result.output


def test_without_splent_image_nothing_is_pulled(tmp_path, monkeypatch):
    result, calls = _deploy(tmp_path, monkeypatch, "FLASK_APP=app\n")
    assert result.exit_code == 0, result.output + result.stderr
    assert not [c for c in calls if "pull" in c]


def test_a_failed_pull_stops_the_deploy(tmp_path, monkeypatch):
    result, calls = _deploy(
        tmp_path,
        monkeypatch,
        "FLASK_APP=app\nSPLENT_IMAGE=git.splent.io/o/test_app:stable\n",
        pull_rc=1,
    )
    assert result.exit_code == 1
    assert "Could not pull git.splent.io/o/test_app:stable" in result.output
    assert not [c for c in calls if "up" in c]


def test_an_older_product_compose_gets_splent_image_at_build():
    from splent_cli.commands.product.product_build import apply_production_policies

    data = {"services": {"app_web_deploy": {"image": "app:latest"}}}
    apply_production_policies(data, "app")
    assert data["services"]["app_web_deploy"]["image"] == "${SPLENT_IMAGE:-app:latest}"


def test_an_image_the_product_chose_is_left_alone():
    from splent_cli.commands.product.product_build import apply_production_policies

    data = {"services": {"app_web_deploy": {"image": "registry.example/app:2"}}}
    apply_production_policies(data, "app")
    assert data["services"]["app_web_deploy"]["image"] == "registry.example/app:2"
