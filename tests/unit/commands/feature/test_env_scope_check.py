"""A feature confined to one environment cannot sit in a list for the other.

A product had mailhog and phpmyadmin, whose contracts say env = "dev", in the
base list, so the production image installed them: phpMyAdmin with autologin
to the database. product:build read the base list and said nothing.
"""

from splent_cli.commands.feature.feature_compat import env_scope_findings


def _feature(workspace, name, env=None):
    path = workspace / name
    path.mkdir()
    contract = f'env = "{env}"\n' if env else ""
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n[tool.splent.contract]\n{contract}'
    )


def _product(workspace, features="", dev="", prod=""):
    product = workspace / "app"
    product.mkdir()
    (product / "pyproject.toml").write_text(
        "[tool.splent]\n"
        f"features = [{features}]\n"
        f"features_dev = [{dev}]\n"
        f"features_prod = [{prod}]\n"
    )
    return str(product)


def test_a_dev_tool_in_the_base_list_is_an_error(tmp_path):
    _feature(tmp_path, "splent_feature_mailhog", env="dev")
    _feature(tmp_path, "splent_feature_auth")
    product = _product(
        tmp_path,
        features='"splent-io/splent_feature_auth", "splent-io/splent_feature_mailhog"',
    )

    [finding] = env_scope_findings(str(tmp_path), product)

    assert finding["severity"] == "error"
    assert finding["features"] == ["mailhog"]
    assert "features_dev" in finding["message"]


def test_a_dev_tool_in_features_prod_is_an_error(tmp_path):
    _feature(tmp_path, "splent_feature_phpmyadmin", env="dev")
    product = _product(tmp_path, prod='"splent-io/splent_feature_phpmyadmin"')

    assert [f["features"] for f in env_scope_findings(str(tmp_path), product)] == [
        ["phpmyadmin"]
    ]


def test_a_prod_only_feature_in_features_dev_is_an_error(tmp_path):
    _feature(tmp_path, "splent_feature_autodeploy", env="prod")
    product = _product(tmp_path, dev='"splent-io/splent_feature_autodeploy"')

    [finding] = env_scope_findings(str(tmp_path), product)

    assert "features_prod" in finding["message"]


def test_each_feature_in_its_own_list_is_fine(tmp_path):
    _feature(tmp_path, "splent_feature_mailhog", env="dev")
    _feature(tmp_path, "splent_feature_autodeploy", env="prod")
    _feature(tmp_path, "splent_feature_auth")
    product = _product(
        tmp_path,
        features='"splent-io/splent_feature_auth"',
        dev='"splent-io/splent_feature_mailhog"',
        prod='"splent-io/splent_feature_autodeploy"',
    )

    assert env_scope_findings(str(tmp_path), product) == []


SHARED = """services:
  splent_feature_mailhog:
    image: mailhog/mailhog
    networks:
      - splent_network
networks:
  splent_network:
    external: true
"""


def test_a_service_on_the_shared_network_is_an_error(tmp_path):
    from splent_cli.commands.feature.feature_compat import network_findings

    _feature(tmp_path, "splent_feature_mailhog", env="dev")
    (tmp_path / "splent_feature_mailhog" / "docker").mkdir()
    (tmp_path / "splent_feature_mailhog" / "docker" / "docker-compose.yml").write_text(
        SHARED
    )
    product = _product(tmp_path, dev='"splent-io/splent_feature_mailhog"')

    [finding] = network_findings(str(tmp_path), product)

    assert finding["features"] == ["mailhog"]
    assert "SPLENT_NETWORK" in finding["message"]


def test_a_service_on_the_products_network_is_fine(tmp_path):
    from splent_cli.commands.feature.feature_compat import network_findings

    _feature(tmp_path, "splent_feature_redis")
    (tmp_path / "splent_feature_redis" / "docker").mkdir()
    (tmp_path / "splent_feature_redis" / "docker" / "docker-compose.yml").write_text(
        SHARED + "    name: ${SPLENT_NETWORK:-splent_network}\n"
    )
    product = _product(tmp_path, features='"splent-io/splent_feature_redis"')

    assert network_findings(str(tmp_path), product) == []
