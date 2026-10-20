"""feature:env --generate gives a pinned feature a .env that product:env can write.

A pinned feature lives in the read-only cache. Copying its .env.example with
the mode made the new .env read-only as well, and product:env --merge then
failed with PermissionError replacing __FEATURE_HOST_DIR__ in it.
"""

import stat

from click.testing import CliRunner

from splent_cli.commands.feature.feature_env import feature_env


def test_the_env_of_a_read_only_feature_is_writable(product_workspace):
    feature = (
        product_workspace
        / ".splent_cache/features/splent_io/splent_feature_nginx@v1.2.0"
    )
    docker_dir = feature / "docker"
    docker_dir.mkdir(parents=True)
    example = docker_dir / ".env.dev.example"
    example.write_text("NGINX_CONF=__FEATURE_HOST_DIR__/nginx.conf\n")
    example.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

    product = product_workspace / "test_app"
    with open(product / "pyproject.toml", "a") as f:
        f.write(
            '\n[tool.splent]\nfeatures = ["splent-io/splent_feature_nginx@v1.2.0"]\n'
        )
    links = product / "features/splent_io"
    links.mkdir(parents=True)
    (links / "splent_feature_nginx@v1.2.0").symlink_to(feature)

    # The name product:env passes: the declared entry without its version.
    result = CliRunner().invoke(
        feature_env, ["splent-io/splent_feature_nginx", "--generate", "--dev"]
    )

    assert result.exit_code == 0, result.output
    env_file = docker_dir / ".env"
    assert env_file.read_text() == example.read_text()
    # The mode bits, not os.access: the tests run as root, which may write any
    # file, while on a Docker Desktop bind mount root acts as the host user.
    assert env_file.stat().st_mode & stat.S_IWUSR
