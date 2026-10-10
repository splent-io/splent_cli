"""product:env --merge and --generate.

P11-02: --merge --prod copied .env.prod.example over .env.deploy before even
reading pyproject, so the operator's passwords and SECRET_KEY went back to
<SET>. It now parses pyproject first, merges in memory with product:deploy's
sync rule, backs the old file up and writes atomically.

P11-20 / D02-17: --merge with no features returned before SPLENT_ENV,
SPLENT_NETWORK, the product's [tool.splent.config] and __PRODUCT__.

P11-21: build (prod) and merge (dev) resolve a key two features both declare
the same way, through one shared function.

P11-22: --generate with no template crashed with FileNotFoundError, and an
invalid pyproject gave a traceback.

P11-09 (coordination): --generate --all exits 1 when a feature failed.
"""

import os
import stat
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from dotenv import dotenv_values

from splent_cli.commands.product import product_env as env_module
from splent_cli.commands.product.product_build import product_build
from splent_cli.commands.product.product_env import product_env
from splent_cli.services import compose

APP = "test_app"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _pyproject(ws, features=(), config=""):
    listed = ", ".join(f'"{f}"' for f in features)
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [{listed}]\n" + config
    )


# ── P11-02 ───────────────────────────────────────────────────────────────────


PROD_TEMPLATE = (
    "SECRET_KEY=<SET>\n"
    "DB_PASSWORD=<SET>\n"
    "FLASK_APP=app\n"
    "# user-tunable: yours to edit.\n"
    "BIND_HOST=127.0.0.1\n"
)
OPERATOR_FILE = (
    'SECRET_KEY=realkey\nDB_PASSWORD="real pw#1"\nFLASK_APP=stale\nBIND_HOST=10.0.0.5\n'
)


def test_merge_prod_preserves_operator_values(runner, product_workspace):
    docker = product_workspace / APP / "docker"
    _pyproject(product_workspace)
    (docker / ".env.prod.example").write_text(PROD_TEMPLATE)
    (docker.parent / "deploy").mkdir(exist_ok=True)
    (docker.parent / "deploy" / ".env").write_text(OPERATOR_FILE)

    result = runner.invoke(product_env, ["--merge", "--prod"])

    assert result.exit_code == 0, result.output + result.stderr
    values = dotenv_values(docker.parent / "deploy" / ".env")
    assert values["SECRET_KEY"] == "realkey"
    assert values["DB_PASSWORD"] == "real pw#1"
    assert values["BIND_HOST"] == "10.0.0.5"
    assert values["FLASK_APP"] == "app"
    assert values["SPLENT_ENV"] == "prod"
    assert (docker.parent / "deploy" / ".env.bak").read_text() == OPERATOR_FILE
    assert stat.S_IMODE(os.stat(docker.parent / "deploy" / ".env").st_mode) == 0o600


def test_merge_prod_without_existing_file_starts_from_template(
    runner, product_workspace
):
    docker = product_workspace / APP / "docker"
    _pyproject(product_workspace)
    (docker / ".env.prod.example").write_text(PROD_TEMPLATE)

    result = runner.invoke(product_env, ["--merge", "--prod"])

    assert result.exit_code == 0, result.output
    values = dotenv_values(docker.parent / "deploy" / ".env")
    assert values["SECRET_KEY"] == "<SET>"
    assert values["BIND_HOST"] == "127.0.0.1"
    assert not (docker.parent / "deploy" / ".env.bak").exists()


@pytest.mark.parametrize("flag,target", [("--prod", ".env.deploy"), ("--dev", ".env")])
def test_merge_leaves_target_untouched_on_invalid_pyproject(
    runner, product_workspace, flag, target
):
    docker = product_workspace / APP / "docker"
    (product_workspace / APP / "pyproject.toml").write_text("this is = not [toml")
    (docker / ".env.prod.example").write_text(PROD_TEMPLATE)
    (docker / ".env.dev.example").write_text("FOO=template\n")
    (docker / target).write_text(OPERATOR_FILE)

    result = runner.invoke(product_env, ["--merge", flag])

    assert result.exit_code == 1
    assert "not valid TOML" in result.output + result.stderr
    assert "Traceback" not in result.output + result.stderr
    assert (docker / target).read_text() == OPERATOR_FILE


# ── P11-20 / D02-17 ──────────────────────────────────────────────────────────


def test_merge_without_features_sets_network_and_env(runner, product_workspace):
    docker = product_workspace / APP / "docker"
    _pyproject(product_workspace, config='\n[tool.splent.config]\nSITE = "x"\n')
    (docker / ".env.dev.example").write_text("SPLENT_APP=__PRODUCT__\nFOO=1\n")

    result = runner.invoke(product_env, ["--merge", "--dev"])

    assert result.exit_code == 0, result.output
    values = dotenv_values(docker / ".env")
    assert values["SPLENT_ENV"] == "dev"
    assert values["SPLENT_NETWORK"] == compose.network_name(APP)
    assert values["SITE"] == "x"
    assert values["SPLENT_APP"] == APP
    assert values["FOO"] == "1"


# ── P11-21 ───────────────────────────────────────────────────────────────────


def _feature(ws, name, env_example, config=""):
    root = ws / name
    (root / "docker").mkdir(parents=True)
    (root / "docker" / ".env.example").write_text(env_example)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "0.1.0"\n' + config
    )


def test_build_and_merge_agree_on_cross_feature_keys(runner, product_workspace):
    ws = product_workspace
    docker = ws / APP / "docker"
    _feature(
        ws,
        "splent_feature_aaa",
        "SHARED=from-a-env\nONLY_A=1\n",
        '\n[tool.splent.config]\nSHARED2 = "from-a-config"\n',
    )
    _feature(ws, "splent_feature_bbb", "SHARED=from-b-env\nSHARED2=from-b-env\n")
    _pyproject(ws, ["splent_io/splent_feature_aaa", "splent_io/splent_feature_bbb"])
    (docker / ".env.dev.example").write_text("FLASK_APP=app\n")
    (docker / ".env.prod.example").write_text("FLASK_APP=app\n")

    merged = runner.invoke(product_env, ["--merge", "--dev"])
    assert merged.exit_code == 0, merged.output + merged.stderr
    built = runner.invoke(
        product_build, ["--skip-preflight", "--no-image"], input="y\n"
    )
    assert built.exit_code == 0, built.output + built.stderr

    dev = dotenv_values(docker / ".env")
    prod = dotenv_values(docker.parent / "deploy" / ".env.example")
    for key in ("SHARED", "SHARED2", "ONLY_A"):
        assert dev[key] == prod[key], key
    # One rule: every feature env file, then every feature pyproject, and the
    # later declared feature wins within each layer.
    assert dev["SHARED"] == "from-b-env"
    assert dev["SHARED2"] == "from-a-config"


# ── P11-22 ───────────────────────────────────────────────────────────────────


def test_generate_without_template_warns_cleanly(runner, product_workspace):
    result = runner.invoke(product_env, ["--generate", "--dev"])
    assert result.exit_code == 0, result.output
    assert "no .env template found" in result.output
    assert "Traceback" not in result.output + result.stderr
    assert not (product_workspace / APP / "docker" / ".env").exists()


def test_generate_uses_the_generic_template(runner, product_workspace):
    docker = product_workspace / APP / "docker"
    (docker / ".env.example").write_text("A=1\n")
    result = runner.invoke(product_env, ["--generate", "--dev"])
    assert result.exit_code == 0, result.output
    assert (docker / ".env").read_text() == "A=1\n"


def test_generate_all_with_invalid_pyproject_is_clean(runner, product_workspace):
    (product_workspace / APP / "pyproject.toml").write_text("this is = not [toml")
    (product_workspace / APP / "docker" / ".env.dev.example").write_text("A=1\n")
    result = runner.invoke(product_env, ["--generate", "--dev", "--all"])
    assert result.exit_code == 1
    assert "not valid TOML" in result.output + result.stderr
    assert "Traceback" not in result.output + result.stderr


# ── P11-09 coordination ──────────────────────────────────────────────────────


def test_generate_all_exits_1_when_a_feature_failed(runner, product_workspace):
    _pyproject(product_workspace, ["splent_io/splent_feature_aaa@v1.0.0"])
    (product_workspace / APP / "docker" / ".env.dev.example").write_text("A=1\n")
    with patch.object(env_module, "_generate_feature_env", return_value=(1, "boom")):
        result = runner.invoke(product_env, ["--generate", "--dev", "--all"])
    assert result.exit_code == 1
    assert "1 failed" in result.output + result.stderr


def test_merge_prod_backup_of_world_readable_file_is_private(runner, product_workspace):
    """An .env.deploy left 0644 by an earlier CLI is tightened to 0600, and
    its backup, which holds the same secrets, must not stay world readable."""
    docker = product_workspace / APP / "docker"
    _pyproject(product_workspace)
    (docker / ".env.prod.example").write_text(PROD_TEMPLATE)
    (docker.parent / "deploy").mkdir(exist_ok=True)
    (docker.parent / "deploy" / ".env").write_text(OPERATOR_FILE)
    os.chmod(docker.parent / "deploy" / ".env", 0o644)

    result = runner.invoke(product_env, ["--merge", "--prod"])

    assert result.exit_code == 0, result.output + result.stderr
    assert stat.S_IMODE(os.stat(docker.parent / "deploy" / ".env").st_mode) == 0o600
    assert (
        stat.S_IMODE(os.stat(docker.parent / "deploy" / ".env.bak").st_mode) & 0o077
        == 0
    )
    assert (docker.parent / "deploy" / ".env.bak").read_text() == OPERATOR_FILE
