"""product:env --generate --all creates each feature's .env in-process."""

import os
from unittest.mock import patch

from click.testing import CliRunner

from splent_cli.commands.product.product_env import product_env


def _link_feature(ws, entry, docker_files):
    org, name_ver = entry.split("/", 1)
    cache = ws / ".splent_cache" / "features" / "splent_io" / name_ver
    (cache / "docker").mkdir(parents=True)
    for fname, content in docker_files.items():
        (cache / "docker" / fname).write_text(content)
    link_dir = ws / "test_app" / "features" / "splent_io"
    link_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(cache, link_dir / name_ver)
    return cache


def test_generate_all_creates_feature_env_without_spawning_the_cli(
    product_workspace,
):
    """It used to start a separate `splent` process per feature, over a second
    each, on every derive."""
    ws = product_workspace
    (ws / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[tool.splent]\n"
        'features = ["splent_io/splent_feature_redis@v1.0.0", '
        '"splent_io/splent_feature_auth@v1.0.0"]\n'
    )
    (ws / "test_app" / "docker" / ".env.dev.example").write_text("A=1\n")
    redis = _link_feature(
        ws,
        "splent_io/splent_feature_redis@v1.0.0",
        {".env.dev.example": "REDIS_PORT=6380\n"},
    )
    _link_feature(ws, "splent_io/splent_feature_auth@v1.0.0", {})

    with patch("subprocess.run") as spawned:
        result = CliRunner().invoke(
            product_env, ["--generate", "--dev", "--all"], catch_exceptions=False
        )

    assert result.exit_code == 0, result.output
    spawned.assert_not_called()
    assert (redis / "docker" / ".env").read_text() == "REDIS_PORT=6380\n"
    assert "splent_feature_redis .env created" in result.output
    assert "failed" not in result.output
