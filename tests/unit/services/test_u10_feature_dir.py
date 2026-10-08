"""
Where compose helpers point a feature ref, and the product stack prefix.

A pinned ref (``name@version``) must resolve to the pinned copy, never to an
editable checkout of the same feature that happens to sit at the workspace
root: that checkout can be ahead of the pin, and its compose file, env and
config defaults would then reach a product that pinned something else.
"""

import subprocess
from unittest.mock import patch

import pytest

from splent_cli.services import compose

PINNED = "splent_io/splent_feature_nginx@v1.2.0"


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch):
    """The fallback warning is printed once per ref; start each test clean."""
    monkeypatch.setattr(compose, "_PIN_FALLBACK_WARNED", set())


def _cache(ws, ref=PINNED):
    path = ws / ".splent_cache" / "features" / ref
    path.mkdir(parents=True)
    return path


def _checkout(ws, name="splent_feature_nginx"):
    path = ws / name
    path.mkdir(parents=True)
    return path


class TestPinnedRefs:
    def test_a_pinned_feature_ignores_a_workspace_checkout(self, tmp_path):
        cache = _cache(tmp_path)
        _checkout(tmp_path)

        assert compose.feature_dir(str(tmp_path), PINNED) == str(cache)

    def test_the_docker_dir_of_a_pinned_feature_is_the_cached_one(self, tmp_path):
        cache = _cache(tmp_path)
        (cache / "docker").mkdir()
        (_checkout(tmp_path) / "docker").mkdir()

        assert compose.feature_docker_dir(str(tmp_path), PINNED) == str(
            cache / "docker"
        )

    def test_missing_cache_falls_back_to_the_checkout_with_a_warning(
        self, tmp_path, capsys
    ):
        root = _checkout(tmp_path)

        assert compose.feature_dir(str(tmp_path), PINNED) == str(root)

        err = capsys.readouterr().err
        assert "splent_feature_nginx@v1.2.0" in err
        assert "splent product:resolve" in err

    def test_the_fallback_warning_is_printed_once_per_ref(self, tmp_path, capsys):
        _checkout(tmp_path)

        compose.feature_dir(str(tmp_path), PINNED)
        compose.feature_docker_dir(str(tmp_path), PINNED)

        assert capsys.readouterr().err.count("splent_feature_nginx@v1.2.0") == 1

    def test_neither_present_still_names_the_cache(self, tmp_path, capsys):
        assert compose.feature_dir(str(tmp_path), PINNED) == str(
            tmp_path / ".splent_cache" / "features" / PINNED
        )
        assert capsys.readouterr().err == ""


class TestEditableRefs:
    def test_an_unversioned_ref_prefers_the_workspace_checkout(self, tmp_path):
        root = _checkout(tmp_path)
        _cache(tmp_path, "splent_io/splent_feature_nginx")

        assert compose.feature_dir(str(tmp_path), "splent_io/splent_feature_nginx") == (
            str(root)
        )

    def test_a_bare_name_resolves_to_the_checkout(self, tmp_path, capsys):
        root = _checkout(tmp_path)

        assert compose.feature_dir(str(tmp_path), "splent_feature_nginx") == str(root)
        assert capsys.readouterr().err == ""


class TestMissingEnvFileNoticeCommand:
    """The command the notice suggests has to run as written."""

    def test_dev_suggests_the_dev_flag(self, tmp_path):
        (tmp_path / "app" / "docker").mkdir(parents=True)
        notice = compose.missing_env_file_notice(str(tmp_path / "app"), "dev")
        assert notice.rstrip().endswith("splent product:env --merge --dev")

    def test_the_suggested_command_parses(self, tmp_path):
        from splent_cli.commands.product.product_env import product_env

        (tmp_path / "app" / "docker").mkdir(parents=True)
        for env in ("dev", "prod"):
            notice = compose.missing_env_file_notice(str(tmp_path / "app"), env)
            argv = notice.rsplit("splent product:env ", 1)[1].split()
            ctx = product_env.make_context("product:env", argv)
            assert ctx.params["env_name"] == env


class TestSupersededVersionNoticeSiblings:
    def _projects(self, *names):
        return subprocess.CompletedProcess([], 0, "\n".join(names) + "\n", "")

    def test_a_sibling_sharing_the_name_prefix_is_not_flagged(self):
        with patch("splent_cli.services.compose.subprocess.run") as run:
            run.return_value = self._projects(
                "p_splent_io_splent_feature_redis_insight_dev",
                "p_splent_io_splent_feature_redis_sentinel_dev",
                "p_splent_io_splent_feature_redis_dev",
            )
            notice = compose.superseded_version_notice(
                "splent_io/splent_feature_redis@v1.5.6", "p", "dev"
            )
        assert notice is None

    def test_a_versioned_leftover_is_still_reported(self):
        with patch("splent_cli.services.compose.subprocess.run") as run:
            run.return_value = self._projects(
                "p_splent_io_splent_feature_redis_insight_dev",
                "p_splent_io_splent_feature_redis_v1_5_6_dev",
            )
            notice = compose.superseded_version_notice(
                "splent_io/splent_feature_redis@v1.5.6", "p", "dev"
            )
        assert "-p p_splent_io_splent_feature_redis_v1_5_6_dev down" in notice
        assert "redis_insight" not in notice


class TestProductComposeCmd:
    def _product(self, tmp_path):
        docker = tmp_path / "test_app" / "docker"
        docker.mkdir(parents=True)
        (docker / "docker-compose.prod.yml").write_text("services: {}\n")
        (docker / "docker-compose.dev.yml").write_text("services: {}\n")
        return tmp_path / "test_app", docker

    def test_prod_reads_env_deploy(self, tmp_path):
        product, docker = self._product(tmp_path)
        (docker / ".env.deploy").write_text("SPLENT_WEB_BIND_HOST=127.0.0.1\n")

        assert compose.product_compose_args(str(product), "prod") == [
            "docker",
            "compose",
            "-p",
            "test_app_prod",
            "--env-file",
            str(docker / ".env.deploy"),
            "-f",
            str(docker / "docker-compose.prod.yml"),
        ]

    def test_dev_reads_the_dev_env(self, tmp_path):
        product, docker = self._product(tmp_path)
        (docker / ".env").write_text("X=1\n")

        cmd = compose.product_compose_args(str(product), "dev")
        assert cmd[cmd.index("--env-file") + 1] == str(docker / ".env")
        assert cmd[cmd.index("-f") + 1] == str(docker / "docker-compose.dev.yml")

    def test_an_explicit_compose_file_wins(self, tmp_path):
        product, _ = self._product(tmp_path)

        cmd = compose.product_compose_args(str(product), "prod", "/x/other.yml")
        assert cmd[cmd.index("-f") + 1] == "/x/other.yml"
        assert "--env-file" not in cmd

    def test_no_compose_file_means_no_f_flag(self, tmp_path):
        (tmp_path / "bare").mkdir()
        assert compose.product_compose_args(str(tmp_path / "bare"), "dev") == [
            "docker",
            "compose",
            "-p",
            "bare_dev",
        ]
