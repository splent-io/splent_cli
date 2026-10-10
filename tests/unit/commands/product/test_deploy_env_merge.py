"""product:deploy keeps what the operator set and takes what the template changed.

The merge of .env.deploy.example into .env.deploy used to let the template win
every disagreement except secrets (<SET>) and user-tunable keys. On the
marketplace server that undid the operator twice in one deploy:
UVLHUB_API_KEY, which the template ships empty, came back empty, and
SPL_REGISTRY_PUBLISHING_ENABLED went back to false. Publishing was off and
nothing in the output said so.

The merge is now three-way. product:deploy records the template it merged
next to .env.deploy (.env.deploy.base), and the next deploy compares against
it: a value equal to the old template was never touched and follows the new
one, any other value is the operator's and stays. Without a record (a file an
older CLI wrote) the operator's value stays as well, except for the keys the
CLI derives for the product.
"""

import stat
from unittest.mock import patch

from click.testing import CliRunner

from splent_cli.commands.product.product_build import load_env_file_with_markers
from splent_cli.commands.product.product_deploy import (
    base_path,
    derived_keys,
    product_deploy,
    read_base,
    sync_with_template,
    write_base,
)


# ---------------------------------------------------------------------------
# The merge
# ---------------------------------------------------------------------------


class TestWithARecordedBase:
    def test_a_value_the_operator_never_touched_follows_the_template(self):
        sync = sync_with_template(
            {"SITE_NAME": "New name"},
            set(),
            {"SITE_NAME": "Old name"},
            base_vars={"SITE_NAME": "Old name"},
        )
        assert sync.env["SITE_NAME"] == "New name"
        assert sync.updated == ["SITE_NAME"]
        assert sync.kept == []

    def test_a_value_the_operator_changed_is_kept(self):
        sync = sync_with_template(
            {"SPL_REGISTRY_PUBLISHING_ENABLED": "false"},
            set(),
            {"SPL_REGISTRY_PUBLISHING_ENABLED": "true"},
            base_vars={"SPL_REGISTRY_PUBLISHING_ENABLED": "false"},
        )
        assert sync.env["SPL_REGISTRY_PUBLISHING_ENABLED"] == "true"
        assert sync.updated == []
        # The template did not move, so there is nothing to tell.
        assert sync.kept == []

    def test_an_edit_the_template_also_moved_is_kept_and_reported(self):
        sync = sync_with_template(
            {"INDEX_TTL": "120"},
            set(),
            {"INDEX_TTL": "30"},
            base_vars={"INDEX_TTL": "60"},
        )
        assert sync.env["INDEX_TTL"] == "30"
        assert sync.kept == ["INDEX_TTL"]

    def test_a_key_the_template_ships_empty_keeps_the_operators_value(self):
        sync = sync_with_template(
            {"UVLHUB_API_KEY": ""},
            set(),
            {"UVLHUB_API_KEY": "k" * 64},
            base_vars={"UVLHUB_API_KEY": ""},
        )
        assert sync.env["UVLHUB_API_KEY"] == "k" * 64

    def test_derived_keys_follow_the_template_unless_edited(self):
        sync = sync_with_template(
            {"MARIADB_HOSTNAME": "app_db_deploy"},
            set(),
            {"MARIADB_HOSTNAME": "old_db"},
            base_vars={"MARIADB_HOSTNAME": "old_db"},
            derived=frozenset({"MARIADB_HOSTNAME"}),
        )
        assert sync.env["MARIADB_HOSTNAME"] == "app_db_deploy"


class TestWithoutARecordedBase:
    """A .env.deploy an older CLI merged: nothing tells an edit from a default."""

    def test_the_marketplace_deploy_keeps_both_settings(self):
        template = {
            "UVLHUB_API_KEY": "",
            "SPL_REGISTRY_PUBLISHING_ENABLED": "false",
            "FLASK_APP": "app",
        }
        existing = {
            "UVLHUB_API_KEY": "k" * 64,
            "SPL_REGISTRY_PUBLISHING_ENABLED": "true",
            "FLASK_APP": "app",
        }
        sync = sync_with_template(template, set(), existing)
        assert sync.env["UVLHUB_API_KEY"] == "k" * 64
        assert sync.env["SPL_REGISTRY_PUBLISHING_ENABLED"] == "true"
        assert sorted(sync.kept) == [
            "SPL_REGISTRY_PUBLISHING_ENABLED",
            "UVLHUB_API_KEY",
        ]
        assert sync.updated == []

    def test_a_derived_key_still_follows_the_template(self):
        sync = sync_with_template(
            {"SPLENT_NETWORK": "app_network"},
            set(),
            {"SPLENT_NETWORK": "splent_network"},
            derived=frozenset({"SPLENT_NETWORK"}),
        )
        assert sync.env["SPLENT_NETWORK"] == "app_network"
        assert sync.updated == ["SPLENT_NETWORK"]

    def test_a_missing_key_comes_from_the_template(self):
        sync = sync_with_template({"A": "1", "B": "2"}, set(), {"A": "1"})
        assert sync.env == {"A": "1", "B": "2"}

    def test_a_filled_secret_is_kept_and_an_unfilled_one_still_asks(self):
        sync = sync_with_template(
            {"SECRET_KEY": "<SET>", "MARIADB_PASSWORD": "<SET>"},
            set(),
            {"SECRET_KEY": "s3cr3t", "MARIADB_PASSWORD": "<SET>"},
        )
        assert sync.env["SECRET_KEY"] == "s3cr3t"
        assert sync.env["MARIADB_PASSWORD"] == "<SET>"

    def test_a_deleted_tunable_stays_deleted(self):
        sync = sync_with_template(
            {"SPLENT_WEB_BIND_HOST": "127.0.0.1"},
            {"SPLENT_WEB_BIND_HOST"},
            {},
        )
        assert "SPLENT_WEB_BIND_HOST" not in sync.env
        assert sync.deleted_tunables == {"SPLENT_WEB_BIND_HOST"}
        assert sync.dropped == []


class TestDerivedKeys:
    def test_they_come_from_the_clis_production_template(self):
        keys = derived_keys("probe_app")
        for key in (
            "SPLENT_APP",
            "FLASK_APP",
            "PYTHONPATH",
            "WORKING_DIR",
            "MARIADB_HOSTNAME",
            "SPLENT_ENV",
            "SPLENT_NETWORK",
        ):
            assert key in keys

    def test_secrets_and_tunables_are_never_derived(self):
        keys = derived_keys("probe_app")
        for key in (
            "SECRET_KEY",
            "MARIADB_PASSWORD",
            "SPLENT_WEB_BIND_HOST",
            "SPLENT_TRUSTED_PROXIES",
        ):
            assert key not in keys


class TestTheRecordedBase:
    def test_it_round_trips_and_is_private(self, tmp_path):
        env_path = str(tmp_path / ".env.deploy")
        assert read_base(env_path) is None
        write_base(env_path, {"A": "1", "SITE_NAME": "Two words"})
        assert read_base(env_path) == {"A": "1", "SITE_NAME": "Two words"}
        mode = stat.S_IMODE((tmp_path / ".env.deploy.base").stat().st_mode)
        assert mode == 0o600
        assert base_path(env_path).endswith(".env.deploy.base")


# ---------------------------------------------------------------------------
# product:deploy, end to end
# ---------------------------------------------------------------------------


def _deploy(tmp_path, monkeypatch, example, existing=None):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    docker_dir = tmp_path / "test_app" / "docker"
    docker_dir.mkdir(parents=True, exist_ok=True)
    (docker_dir.parent / "deploy").mkdir(exist_ok=True)
    (docker_dir.parent / "deploy" / ".env.example").write_text(example)
    if existing is not None:
        (docker_dir.parent / "deploy" / ".env").write_text(existing)
    (docker_dir.parent / "deploy" / "docker-compose.yml").write_text(
        "services:\n  web:\n    image: test\n"
    )
    with (
        patch("splent_cli.commands.product.product_deploy.require_docker"),
        patch(
            "splent_cli.commands.product.product_derive._extract_host_ports",
            return_value=[],
        ),
        patch("splent_cli.commands.product.product_deploy.subprocess.run"),
        patch("splent_cli.services.compose.ensure_network"),
        patch(
            "splent_cli.services.compose.legacy_deploy_project_notice",
            return_value=None,
        ),
    ):
        result = CliRunner(mix_stderr=False).invoke(product_deploy, ["--ci"])
    assert result.exit_code == 0, result.output + result.stderr
    values, _ = load_env_file_with_markers(docker_dir.parent / "deploy" / ".env")
    return result, values, docker_dir


class TestProductDeploy:
    def test_the_marketplace_incident_does_not_happen_again(
        self, tmp_path, monkeypatch
    ):
        result, values, _ = _deploy(
            tmp_path,
            monkeypatch,
            "UVLHUB_API_KEY=\nSPL_REGISTRY_PUBLISHING_ENABLED=false\n",
            "UVLHUB_API_KEY=" + "k" * 64 + "\nSPL_REGISTRY_PUBLISHING_ENABLED=true\n",
        )
        assert values["UVLHUB_API_KEY"] == "k" * 64
        assert values["SPL_REGISTRY_PUBLISHING_ENABLED"] == "true"
        assert "kept your value for 2 variable(s)" in result.output
        # Names only: the value is a credential.
        assert "k" * 64 not in result.output

    def test_it_records_the_template_it_merged(self, tmp_path, monkeypatch):
        _, _, docker_dir = _deploy(tmp_path, monkeypatch, "SITE_NAME=One\n")
        base, _ = load_env_file_with_markers(docker_dir.parent / "deploy" / ".env.base")
        assert base == {"SITE_NAME": "One"}

    def test_a_product_setting_change_reaches_the_next_deploy(
        self, tmp_path, monkeypatch
    ):
        _deploy(tmp_path, monkeypatch, "SITE_NAME=One\nMODE=a\n")
        result, values, _ = _deploy(tmp_path, monkeypatch, "SITE_NAME=Two\nMODE=a\n")
        assert values["SITE_NAME"] == "Two"
        assert "updated 1 variable(s) from the template: SITE_NAME" in result.output

    def test_an_operator_edit_survives_the_next_deploy(self, tmp_path, monkeypatch):
        _, _, docker_dir = _deploy(
            tmp_path, monkeypatch, "SPL_REGISTRY_PUBLISHING_ENABLED=false\n"
        )
        env_file = docker_dir.parent / "deploy" / ".env"
        env_file.write_text(
            env_file.read_text().replace(
                "SPL_REGISTRY_PUBLISHING_ENABLED=false",
                "SPL_REGISTRY_PUBLISHING_ENABLED=true",
            )
        )
        result, values, _ = _deploy(
            tmp_path, monkeypatch, "SPL_REGISTRY_PUBLISHING_ENABLED=false\n"
        )
        assert values["SPL_REGISTRY_PUBLISHING_ENABLED"] == "true"
        assert "updated" not in result.output

    def test_a_key_the_template_dropped_is_named(self, tmp_path, monkeypatch):
        result, values, _ = _deploy(tmp_path, monkeypatch, "A=1\n", "A=1\nGONE_KEY=x\n")
        assert "GONE_KEY" not in values
        assert "dropped 1 variable(s) the template no longer has: GONE_KEY" in (
            result.output
        )
