"""product:env --merge reads pinned features from the normalised cache path,
and product:resolve links features with relative symlinks.

Both run the real code: the merge through the command, the link through
product:resolve's own helper and through the command itself.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_env import product_env
from splent_cli.commands.product.product_resolve import _create_symlink, product_sync


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _declare(ws, *features):
    entries = ", ".join(f'"{f}"' for f in features)
    (ws / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = [{entries}]\n"
    )


class TestProductEnvMergeOrgNormalization:
    def test_merge_reads_feature_env_from_normalized_cache_path(
        self, product_workspace, runner
    ):
        """'splent-io' in the entry, 'splent_io' on disk: the value arrives."""
        ws = product_workspace
        _declare(ws, "splent-io/splent_feature_redis@v1.2.7")
        (ws / "test_app" / "docker" / ".env.dev.example").write_text(
            "APP_NAME=test_app\n"
        )
        cache_docker = (
            ws
            / ".splent_cache"
            / "features"
            / "splent_io"
            / "splent_feature_redis@v1.2.7"
            / "docker"
        )
        cache_docker.mkdir(parents=True)
        (cache_docker / ".env.example").write_text("REDIS_DB_NAME=cache_from_feature\n")

        result = runner.invoke(product_env, ["--merge", "--dev"])

        assert result.exit_code == 0, result.output + result.stderr
        merged = (ws / "test_app" / "docker" / ".env").read_text()
        assert "REDIS_DB_NAME=cache_from_feature" in merged
        assert "APP_NAME=test_app" in merged
        # Nothing was looked up, let alone created, under the dashed spelling.
        assert not (ws / ".splent_cache" / "features" / "splent-io").exists()


class TestProductEnvMergeRefreshesTheProcess:
    @pytest.fixture
    def loaded(self, product_workspace, monkeypatch):
        """A process that read the product's docker/.env on import, as the CLI does."""
        from splent_cli.utils import dynamic_imports

        monkeypatch.setattr(dynamic_imports, "_product_env_files", set())
        monkeypatch.setattr(dynamic_imports, "_product_env_changes", {})
        docker = product_workspace / "test_app" / "docker"
        (docker / ".env").write_text(
            "NGINX_FEATURE_HOST_DIR=/cache/splent_feature_nginx@v1.2.0\n"
        )
        dynamic_imports._load_product_env()
        yield product_workspace
        for key, (original, _) in dynamic_imports._product_env_changes.items():
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_a_moved_pin_reaches_the_process_environment(self, loaded, runner):
        """derive starts the stacks from this process, and Compose lets it beat
        --env-file: the old path mounted the old feature's files."""
        ws = loaded
        _declare(ws, "splent-io/splent_feature_nginx@v1.6.0")
        (ws / "test_app" / "docker" / ".env.dev.example").write_text(
            "APP_NAME=test_app\n"
        )
        cache_docker = (
            ws
            / ".splent_cache"
            / "features"
            / "splent_io"
            / "splent_feature_nginx@v1.6.0"
            / "docker"
        )
        cache_docker.mkdir(parents=True)
        (cache_docker / ".env.example").write_text(
            "NGINX_FEATURE_HOST_DIR=__FEATURE_HOST_DIR__\n"
        )

        result = runner.invoke(product_env, ["--merge", "--dev"])

        assert result.exit_code == 0, result.output + result.stderr
        assert os.environ["NGINX_FEATURE_HOST_DIR"].endswith(
            "splent_feature_nginx@v1.6.0"
        )


class TestProductSyncRelativeSymlinks:
    def test_create_symlink_is_relative(self, tmp_path):
        cache = tmp_path / ".splent_cache" / "features" / "splent_io" / "feat@v1.0.0"
        cache.mkdir(parents=True)
        features_dir = tmp_path / "test_app" / "features" / "splent_io"
        link_path = features_dir / "feat@v1.0.0"

        _create_symlink(str(cache), str(features_dir), str(link_path))

        assert not os.path.isabs(os.readlink(link_path))
        assert link_path.resolve() == cache.resolve()

    def test_create_symlink_replaces_an_existing_link(self, tmp_path):
        old = tmp_path / "old"
        new = tmp_path / "new"
        old.mkdir()
        new.mkdir()
        features_dir = tmp_path / "test_app" / "features" / "splent_io"
        features_dir.mkdir(parents=True)
        link_path = features_dir / "feat"
        os.symlink(old, link_path)

        _create_symlink(str(new), str(features_dir), str(link_path))

        assert link_path.resolve() == new.resolve()
        assert not os.path.isabs(os.readlink(link_path))

    def test_resolve_creates_relative_symlink(self, product_workspace, runner):
        ws = product_workspace
        _declare(ws, "splent-io/splent_feature_demo@v1.0.0")
        cache = (
            ws
            / ".splent_cache"
            / "features"
            / "splent_io"
            / "splent_feature_demo@v1.0.0"
        )
        cache.mkdir(parents=True)

        result = runner.invoke(product_sync, [])

        assert result.exit_code == 0, result.output + result.stderr
        link = ws / "test_app" / "features" / "splent_io" / "splent_feature_demo@v1.0.0"
        assert os.path.islink(link)
        assert not os.path.isabs(os.readlink(link))
        assert link.resolve() == cache.resolve()
