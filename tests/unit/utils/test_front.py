"""The settings of the server in front, worked out from what the features
of a product ask (utils/front). Neither side names the other."""

import textwrap

import click
import pytest

from splent_cli.utils.feature_params import FeatureDeclaration
from splent_cli.utils.front import front_settings
from splent_framework.params.schema import parse_schema

pytest.importorskip("splent_framework.front")


def feature(name, schema, config=None, front=None):
    full = f"splent_feature_{name}"
    declared = parse_schema(full, schema, config or {})
    assert declared.errors == []
    return FeatureDeclaration(
        f"splent_io/{full}", full, "", True, declared, config or {}, set(), front or {}
    )


SERVER = feature(
    "server",
    {
        "LIMIT": {"type": "size", "front": "request_limit"},
        "SLOW": {"type": "list", "front": "long_request"},
        "FORMS": {"type": "list", "front": "guarded_form"},
    },
)


def store(default="100M", key="STORE_MAX", front=None):
    schema = {key: {"type": "size", "front": "request_size"}}
    return feature(key.lower(), schema, {key: default}, front)


def settings(tmp_path, *features, **env):
    return front_settings(features, env, str(tmp_path))


def test_a_product_without_a_server_in_front_gets_nothing(tmp_path):
    assert settings(tmp_path, store(front={"long_request": ["/a"]})) == {}


def test_the_limit_is_the_largest_size_asked_with_room_for_the_form(tmp_path):
    features = (SERVER, store("100M"), store("20M", key="PHOTO_MAX"))
    assert settings(tmp_path, *features)["LIMIT"] == "101M"


def test_the_size_is_the_one_the_product_chose(tmp_path):
    assert settings(tmp_path, SERVER, store(), STORE_MAX="1G")["LIMIT"] == "1025M"


def test_nobody_asks_and_the_limit_is_the_one_of_the_app(tmp_path):
    assert settings(tmp_path, SERVER)["LIMIT"] == "17M"
    assert settings(tmp_path, SERVER, MAX_CONTENT_LENGTH="64M")["LIMIT"] == "65M"


def test_the_product_raises_the_limit_and_it_stays(tmp_path):
    assert "LIMIT" not in settings(tmp_path, SERVER, store(), LIMIT="256M")
    assert "LIMIT" not in settings(tmp_path, SERVER, store(), LIMIT="0")


def test_a_limit_under_what_a_feature_accepts_is_refused(tmp_path):
    with pytest.raises(click.ClickException) as error:
        settings(tmp_path, SERVER, store(), LIMIT="10M")
    assert "LIMIT is 10M, and STORE_MAX accepts up to 100M" in error.value.message


def test_a_size_without_limit_asks_the_product_for_a_number(tmp_path):
    with pytest.raises(click.ClickException) as error:
        settings(tmp_path, SERVER, store("0"))
    assert "STORE_MAX has no limit" in error.value.message
    assert "Set LIMIT" in error.value.message
    assert "LIMIT" not in settings(tmp_path, SERVER, store("0"), LIMIT="2G")


def test_the_paths_come_from_every_feature_and_from_the_product(tmp_path):
    own = tmp_path / "src" / "shop"
    own.mkdir(parents=True)
    (own / "routes.py").write_text(
        '@bp.route("/import/<name>")\n@long_request\ndef load(name): ...\n'
    )
    found = settings(
        tmp_path,
        SERVER,
        store(front={"long_request": ["/store/<int:pk>/zip"]}),
        feature("accounts", {}, front={"guarded_form": ["/login"]}),
        SLOW="by/hand",
    )
    assert found["SLOW"] == r"by/hand,import/[^/]+,store/\d+/zip"
    assert found["FORMS"] == "login"


def test_working_them_out_again_adds_nothing(tmp_path):
    features = (SERVER, store(front={"long_request": ["/a/<int:pk>"]}))
    once = settings(tmp_path, *features)
    assert settings(tmp_path, *features, **once) == {
        k: v for k, v in once.items() if k != "LIMIT"
    }


def test_an_env_file_gives_the_paths_back_as_they_were(tmp_path):
    from splent_cli.commands.product.product_build import load_env_file_with_markers
    from splent_cli.utils.io_utils import env_line

    front = {"long_request": ["/a/<int:pk>", "/b/<name>", "/c/<path:rest>"]}
    value = settings(tmp_path, SERVER, store(front=front))["SLOW"]
    path = tmp_path / ".env"
    path.write_text(env_line("SLOW", value))
    assert load_env_file_with_markers(str(path))[0] == {"SLOW": value}


@pytest.fixture
def product(tmp_path, monkeypatch):
    """A product with a server in front and a feature that asks it for room."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "shop")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / ".env").write_text("SPLENT_APP=shop\n")
    declared = {
        "server": """
            [tool.splent.config_schema]
            LIMIT = { type = "size", front = "request_limit" }
            SLOW = { type = "list", front = "long_request" }
            """,
        "store": """
            [tool.splent.config]
            STORE_MAX = "100M"

            [tool.splent.config_schema]
            STORE_MAX = { type = "size", front = "request_size" }

            [tool.splent.contract.front]
            long_request = ["/store/<int:pk>/zip"]
            """,
    }
    for name, tables in declared.items():
        root = tmp_path / f"splent_feature_{name}"
        root.mkdir()
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "splent_feature_{name}"\nversion = "1.0.0"\n'
            + textwrap.dedent(tables)
        )
    docker = tmp_path / "shop" / "docker"
    docker.mkdir(parents=True)
    (docker / ".env.example").write_text("FLASK_APP_NAME=shop\n")
    (docker / "docker-compose.yml").write_text(
        "services:\n  web:\n    image: python:3.13\n"
    )
    (tmp_path / "shop" / "pyproject.toml").write_text(
        '[project]\nname = "shop"\nversion = "1.0.0"\n\n[tool.splent]\nfeatures = '
        '["splent-io/splent_feature_server", "splent-io/splent_feature_store"]\n\n'
        '[tool.splent.config]\nSTORE_MAX = "200M"\n'
    )
    return tmp_path


def test_development_and_the_deploy_template_get_the_same(product):
    from click.testing import CliRunner

    from splent_cli.commands.product.product_build import (
        load_env_file_with_markers,
        write_deploy_artifacts,
    )
    from splent_cli.commands.product.product_env import product_env

    result = CliRunner().invoke(product_env, ["--merge", "--dev"])
    assert result.exit_code == 0, result.output
    write_deploy_artifacts(
        str(product),
        "shop",
        ["splent-io/splent_feature_server", "splent-io/splent_feature_store"],
        publishes_image=False,
        runtime_pins=False,
    )

    for path in ("docker/.env", "deploy/.env.example"):
        env, _ = load_env_file_with_markers(str(product / "shop" / path))
        assert (env["LIMIT"], env["SLOW"]) == ("201M", r"store/\d+/zip"), path


def test_product_params_says_who_asked_for_each_value(product):
    from click.testing import CliRunner

    from splent_cli.commands.product.product_env import product_env
    from splent_cli.commands.product.product_params import product_params

    def shown():
        result = CliRunner().invoke(product_params, ["--feature", "server"])
        assert result.exit_code == 0, result.output
        return result.output

    before = shown()
    assert CliRunner().invoke(product_env, ["--merge", "--dev"]).exit_code == 0
    for text in (before, shown()):
        lines = [" ".join(line.split()) for line in text.splitlines()]
        assert "LIMIT 201M features derivation" in lines
        assert "store STORE_MAX = 200M" in lines
        assert "store /store/<int:pk>/zip" in lines

    pyproject = product / "shop" / "pyproject.toml"
    pyproject.write_text(pyproject.read_text() + 'LIMIT = "512M"\n')
    decided = shown()
    assert "LIMIT 512M product derivation" in " ".join(decided.split())
    assert "STORE_MAX" not in decided

    pyproject.write_text(pyproject.read_text() + 'SLOW = ["by/hand"]\n')
    assert CliRunner().invoke(product_env, ["--merge", "--dev"]).exit_code == 0
    again = " ".join(shown().split())
    assert "LIMIT 512M product derivation" in again
    assert r"SLOW by/hand,store/\d+/zip features derivation" in again

    pyproject.write_text(pyproject.read_text().replace("512M", "10M"))
    assert "LIMIT is 10M, and STORE_MAX accepts up to 200M" in shown()
