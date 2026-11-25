"""A development .env merged before the product's [tool.splent.config]
changed is merged again by product:up, and a release held up by the UI
audit alone can leave out that audit and nothing else.

A product made its palette darker in its pyproject, and a month later its
development stack still drew the old one: product:up kept starting it with
the docker/.env merged before. The release's UI audit measured that stack,
failed on colours the product no longer had, and the only way out was
--skip-checks, which skips lint and every test too.
"""

from unittest.mock import patch

import click
import pytest

from splent_cli.commands.product import product_up
from splent_cli.commands.product.product_env import declared_config_drift, product_env
from splent_cli.services import release
from splent_cli.utils.io_utils import env_line

PYPROJECT = """\
[project]
name = "hub"
version = "1.0.0"

[tool.splent]
features = []

[tool.splent.config]
THEME = "dark"
SITE_NAME = "__PRODUCT__ site"
"""


@pytest.fixture
def product(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    path = tmp_path / "hub"
    (path / "docker").mkdir(parents=True)
    (path / "pyproject.toml").write_text(PYPROJECT)
    (path / "docker" / ".env.dev.example").write_text("DB_HOST=db\n")
    return path


def _merged(product, **values):
    (product / "docker" / ".env").write_text(
        "".join(env_line(k, v) for k, v in values.items())
    )


def test_a_value_the_pyproject_changed_since_the_merge_is_stale(product, tmp_path):
    _merged(product, DB_HOST="db", THEME="light", SITE_NAME="hub site")

    assert declared_config_drift(str(tmp_path), "hub", "dev") == ["THEME"]


def test_a_merge_of_the_pyproject_as_it_is_is_not(product, tmp_path):
    _merged(product, DB_HOST="db", THEME="dark", SITE_NAME="hub site")

    assert declared_config_drift(str(tmp_path), "hub", "dev") == []


def test_a_key_the_template_states_is_the_templates_word(product, tmp_path):
    (product / "docker" / ".env.dev.example").write_text("THEME=light\n")
    _merged(product, THEME="light", SITE_NAME="hub site")

    assert declared_config_drift(str(tmp_path), "hub", "dev") == []


def test_without_a_template_the_env_is_the_products_own(product, tmp_path):
    (product / "docker" / ".env.dev.example").unlink()
    _merged(product, THEME="light")

    assert declared_config_drift(str(tmp_path), "hub", "dev") == []


def test_without_a_merged_env_there_is_nothing_to_compare(product, tmp_path):
    assert declared_config_drift(str(tmp_path), "hub", "dev") == []


def test_product_up_merges_a_stale_env_again(product, tmp_path):
    _merged(product, DB_HOST="db", THEME="light", SITE_NAME="hub site")

    with patch.object(click, "get_current_context") as context:
        product_up._merge_a_stale_env(str(tmp_path), "hub")

    context.return_value.invoke.assert_called_once_with(
        product_env, generate=False, merge=True, env_name="dev", process_all=False
    )


def test_product_up_leaves_a_current_env_alone(product, tmp_path):
    _merged(product, DB_HOST="db", THEME="dark", SITE_NAME="hub site")

    with patch.object(click, "get_current_context") as context:
        product_up._merge_a_stale_env(str(tmp_path), "hub")

    context.return_value.invoke.assert_not_called()


def test_a_product_release_can_leave_out_the_ui_audit_alone():
    with patch.object(release, "run") as run:
        run.return_value.returncode = 0
        assert release._test_entity("product", "hub", "/x", ui_audit=False)

    assert run.call_args.args[0][-4:] == [
        "product:test",
        "--product",
        "hub",
        "--no-ui-audit",
    ]


def test_by_default_the_ui_audit_runs_with_the_tests():
    with patch.object(release, "run") as run:
        run.return_value.returncode = 0
        release._test_entity("product", "hub", "/x")

    assert "--no-ui-audit" not in run.call_args.args[0]


def test_a_failed_product_run_points_at_the_ui_audit_flag(capsys):
    with (
        patch.object(release, "_lint_path", return_value=True),
        patch.object(release, "_test_entity", return_value=False),
        pytest.raises(SystemExit),
    ):
        release.run_pre_release_checks("product", "hub", "/x")

    assert "--skip-ui-audit" in capsys.readouterr().out
