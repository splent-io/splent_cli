"""SPLENT_TRUSTED_PROXIES and GUNICORN_WORKERS reach production, explained.

Every SPLENT product in production sits behind a TLS reverse proxy, yet the
production env template did not mention SPLENT_TRUSTED_PROXIES, so the app
took the proxy for every caller (one address for all clients, http in every
link it built). GUNICORN_WORKERS was read by the start script and documented
nowhere an operator looks, and a value set by hand in .env.deploy was dropped
by the next product:deploy, because only template keys survived the sync.
"""

import os
import stat
import subprocess
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_build import (
    OPTIONAL_DEPLOY_KEYS,
    USER_TUNABLE_COMMENT,
    load_env_file_with_markers,
    render_deploy_env,
)
from splent_cli.commands.product.product_deploy import (
    ProxyFront,
    declared_front,
    product_deploy,
    sync_with_template,
    trusted_proxies_advice,
)
from splent_cli.utils.template_drift import product_ctx, render_template


def _rendered_env_template(tmp_path):
    path = tmp_path / ".env.prod.example"
    path.write_text(
        render_template(
            "product/product_.env.prod.example.j2", product_ctx("probe_app")
        )
    )
    return path


# ---------------------------------------------------------------------------
# The production env template
# ---------------------------------------------------------------------------


class TestTheEnvTemplate:
    def test_trusted_proxies_is_one_and_the_operators(self, tmp_path):
        values, tunable = load_env_file_with_markers(_rendered_env_template(tmp_path))
        assert values["SPLENT_TRUSTED_PROXIES"] == "1"
        assert "SPLENT_TRUSTED_PROXIES" in tunable

    def test_trusted_proxies_is_explained(self, tmp_path):
        text = _rendered_env_template(tmp_path).read_text()
        before = text.split("SPLENT_TRUSTED_PROXIES=1")[0].rsplit("\n\n", 1)[-1]
        assert "TLS front" in before
        assert "0 means nothing is in front" in before
        # With the nginx feature it stays 1: nginx forwards one value of
        # each header, and with 2 the app ignored them.
        assert "It\n# stays 1 when the product runs the nginx feature" in before
        assert "so 2 when" not in before

    def test_gunicorn_settings_are_documented_but_unset(self, tmp_path):
        path = _rendered_env_template(tmp_path)
        values, _ = load_env_file_with_markers(path)
        assert "GUNICORN_WORKERS" not in values
        text = path.read_text()
        assert "# GUNICORN_WORKERS=" in text
        assert "2 x CPUs + 1" in text
        assert "# GUNICORN_TIMEOUT=120" in text

    def test_the_framework_deploy_switches_are_documented_but_unset(self, tmp_path):
        path = _rendered_env_template(tmp_path)
        values, _ = load_env_file_with_markers(path)
        assert "SPLENT_COOKIE_SECURE" not in values
        assert "MAX_CONTENT_LENGTH" not in values
        text = path.read_text()
        assert "# SPLENT_COOKIE_SECURE=true" in text
        assert "arrived over HTTPS" in text
        assert "# MAX_CONTENT_LENGTH=64M" in text
        assert "16 MB" in text

    def test_the_framework_reads_the_value_as_one_proxy(self, tmp_path, monkeypatch):
        proxy = pytest.importorskip("splent_framework.managers.proxy_manager")
        from flask import Flask

        values, _ = load_env_file_with_markers(_rendered_env_template(tmp_path))
        monkeypatch.setenv(proxy.CONFIG_KEY, values[proxy.CONFIG_KEY])
        assert proxy.ProxyManager._hops(Flask("probe")) == 1


# ---------------------------------------------------------------------------
# .env.deploy and .env.deploy.example carry the optional settings, commented
# ---------------------------------------------------------------------------


class TestRenderDeployEnv:
    def test_unset_optional_settings_are_written_commented_and_explained(self):
        text = render_deploy_env({"SECRET_KEY": "s"}, set())
        assert "# GUNICORN_WORKERS=4\n" in text
        assert "# GUNICORN_TIMEOUT=120\n" in text
        assert "# SPLENT_TRUSTED_PROXIES=1\n" in text
        assert "# SPLENT_COOKIE_SECURE=true\n" in text
        assert "# MAX_CONTENT_LENGTH=64M\n" in text
        assert "2 x CPUs + 1" in text
        assert "Uncomment a line to use it." in text

    def test_a_set_one_is_a_live_marked_line_and_not_repeated(self, tmp_path):
        text = render_deploy_env({"SECRET_KEY": "s", "GUNICORN_WORKERS": "3"}, set())
        assert f"{USER_TUNABLE_COMMENT}\nGUNICORN_WORKERS=3\n" in text
        assert "# GUNICORN_WORKERS=" not in text

    def test_the_comments_change_nothing_a_reader_sees(self, tmp_path):
        env = {"SECRET_KEY": "s", "SPLENT_TRUSTED_PROXIES": "2"}
        path = tmp_path / ".env.deploy"
        path.write_text(render_deploy_env(env, {"SPLENT_TRUSTED_PROXIES"}))
        values, tunable = load_env_file_with_markers(path)
        assert values == env
        assert tunable == {"SPLENT_TRUSTED_PROXIES"}

    def test_no_copy_uses_a_stylistic_colon_or_dash(self):
        text = render_deploy_env({}, set())
        comments = [ln for ln in text.splitlines() if ln.startswith("#")]
        for line in comments:
            body = line.lstrip("# ")
            if "=" in body and body.split("=")[0] in OPTIONAL_DEPLOY_KEYS:
                continue
            assert "—" not in body and ":" not in body, line


class TestSyncKeepsWhatTheOperatorSet:
    def test_an_uncommented_gunicorn_workers_survives_the_next_deploy(self):
        template = {"SECRET_KEY": "<SET>"}
        existing = {"SECRET_KEY": "abc", "GUNICORN_WORKERS": "3"}
        env = sync_with_template(template, set(), existing).env
        assert env["GUNICORN_WORKERS"] == "3"

    def test_a_key_dropped_from_the_template_still_goes(self):
        sync = sync_with_template({"A": "1"}, set(), {"A": "1", "OLD_KEY": "x"})
        assert "OLD_KEY" not in sync.env
        assert sync.dropped == ["OLD_KEY"]

    def test_trusted_proxies_the_operator_changed_is_kept(self):
        env = sync_with_template(
            {"SPLENT_TRUSTED_PROXIES": "1"},
            {"SPLENT_TRUSTED_PROXIES"},
            {"SPLENT_TRUSTED_PROXIES": "2"},
        ).env
        assert env["SPLENT_TRUSTED_PROXIES"] == "2"


# ---------------------------------------------------------------------------
# product:deploy writes the commented entries and says when proxies are unset
# ---------------------------------------------------------------------------


def _deploy(tmp_path, monkeypatch, deploy_env, features=None):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    docker_dir = tmp_path / "test_app" / "docker"
    docker_dir.mkdir(parents=True)
    if features is not None:
        (docker_dir.parent / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\n[tool.splent]\nfeatures = '
            + "["
            + ", ".join(f'"{f}"' for f in features)
            + "]\n"
        )
    (docker_dir.parent / "deploy").mkdir(exist_ok=True)
    (docker_dir.parent / "deploy" / ".env.example").write_text("FLASK_APP=app\n")
    (docker_dir.parent / "deploy" / ".env").write_text(deploy_env)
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
    return result, docker_dir.parent / "deploy" / ".env"


class TestProductDeploy:
    def test_env_deploy_gets_the_commented_entries(self, tmp_path, monkeypatch):
        _, env_path = _deploy(tmp_path, monkeypatch, "FLASK_APP=app\n")
        text = env_path.read_text()
        assert "# GUNICORN_WORKERS=4" in text
        assert "# SPLENT_TRUSTED_PROXIES=1" in text

    def test_an_unset_proxy_count_is_reported(self, tmp_path, monkeypatch):
        result, _ = _deploy(tmp_path, monkeypatch, "FLASK_APP=app\n")
        assert "SPLENT_TRUSTED_PROXIES is not set" in result.output

    def test_the_notice_is_repeated_in_the_final_summary(self, tmp_path, monkeypatch):
        """In a CI log the notice scrolls away under the compose output, so
        the deploy ends with it as well."""
        result, _ = _deploy(tmp_path, monkeypatch, "FLASK_APP=app\n")
        tail = result.output[result.output.index("deploying") :]
        assert "SPLENT_TRUSTED_PROXIES is not set" in tail
        assert "deploy/.env" in tail
        assert tail.rstrip().endswith("product:deploy again.")

    def test_operator_values_survive_and_silence_the_notice(
        self, tmp_path, monkeypatch
    ):
        result, env_path = _deploy(
            tmp_path,
            monkeypatch,
            "FLASK_APP=app\nGUNICORN_WORKERS=3\nSPLENT_TRUSTED_PROXIES=0\n",
        )
        values, _ = load_env_file_with_markers(env_path)
        assert values["GUNICORN_WORKERS"] == "3"
        assert values["SPLENT_TRUSTED_PROXIES"] == "0"
        assert "SPLENT_TRUSTED_PROXIES is not set" not in result.output

    def test_two_proxies_with_a_front_that_declares_one_are_reported_twice(
        self, tmp_path, monkeypatch
    ):
        _released(
            tmp_path, "splent_feature_gateway", "v1.4.0", "SPLENT_TRUSTED_PROXIES = 1"
        )
        result, _ = _deploy(
            tmp_path,
            monkeypatch,
            "FLASK_APP=app\nSPLENT_TRUSTED_PROXIES=2\n",
            features=["splent-io/splent_feature_gateway@v1.4.0"],
        )
        head = result.output[: result.output.index("deploying")]
        tail = result.output[result.output.index("deploying") :]
        for part in (head, tail):
            assert "SPLENT_TRUSTED_PROXIES is 2 in deploy/.env" in part
            assert "Set it to 1." in part
        assert tail.rstrip().endswith("product:deploy again.")

    def test_two_proxies_without_a_front_are_left_alone(self, tmp_path, monkeypatch):
        _released(tmp_path, "splent_feature_notes", "v1.22.0")
        result, _ = _deploy(
            tmp_path,
            monkeypatch,
            "FLASK_APP=app\nSPLENT_TRUSTED_PROXIES=2\n",
            features=["splent-io/splent_feature_notes@v1.22.0"],
        )
        assert "SPLENT_TRUSTED_PROXIES" not in result.output


# ---------------------------------------------------------------------------
# What product:deploy says about SPLENT_TRUSTED_PROXIES
# ---------------------------------------------------------------------------


class TestTheProxyAdvice:
    """A proxy feature that is the only hop the app talks to says how many
    values of each X-Forwarded header reach the app, in its
    [tool.splent.config], so the number is that one with it, edge or behind
    a TLS front. The 2 the CLI used to suggest there made the app ignore the
    headers: http:// links, cookies without Secure, no HSTS. The advice names
    the feature that declares it, never a feature of the catalogue."""

    FRONT = ProxyFront("gateway", 1)

    def test_unset_with_a_front_asks_for_what_it_declares(self):
        advice = " ".join(trusted_proxies_advice({}, self.FRONT))
        assert "is not set" in advice
        assert "The product runs gateway" in advice
        assert "set it to 1" in advice
        assert "2" not in advice

    def test_unset_without_one_counts_the_proxies(self):
        advice = " ".join(trusted_proxies_advice({}, None))
        assert "is not set" in advice
        assert "1 behind the usual TLS front" in advice
        assert "0 when nothing is in front" in advice

    @pytest.mark.parametrize("value", ["2", "3"])
    def test_more_than_the_front_declares_is_wrong(self, value):
        advice = trusted_proxies_advice({"SPLENT_TRUSTED_PROXIES": value}, self.FRONT)
        assert f"SPLENT_TRUSTED_PROXIES is {value}" in advice[0]
        assert "talks to gateway alone" in advice[0]
        assert "Set it to 1." in advice[1]
        assert len(advice) == 2

    def test_a_front_that_declares_two(self):
        front = ProxyFront("gateway", 2)
        assert trusted_proxies_advice({"SPLENT_TRUSTED_PROXIES": "2"}, front) == []
        advice = trusted_proxies_advice({"SPLENT_TRUSTED_PROXIES": "3"}, front)
        assert "Set it to 2." in advice[1]

    @pytest.mark.parametrize(
        "value, front",
        [
            ("1", FRONT),
            ("0", FRONT),
            ("2", None),
            ("1", None),
            ("0", None),
            ("many", FRONT),
        ],
    )
    def test_a_value_that_fits_says_nothing(self, value, front):
        assert trusted_proxies_advice({"SPLENT_TRUSTED_PROXIES": value}, front) == []


def _released(workspace, name, version, config=""):
    root = workspace / ".splent_cache" / "features" / "splent_io" / f"{name}@{version}"
    root.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{version[1:]}"\n'
        + (f"\n[tool.splent.config]\n{config}\n" if config else "")
    )


class TestTheFrontIsTheFeatureThatDeclaresIt:
    def _product(self, workspace, features):
        product = workspace / "my_app"
        product.mkdir()
        (product / "pyproject.toml").write_text(features)
        return str(product)

    def test_found_among_the_production_features(self, tmp_path):
        _released(tmp_path, "splent_feature_notes", "v1.0.0")
        _released(
            tmp_path, "splent_feature_gateway", "v1.4.0", "SPLENT_TRUSTED_PROXIES = 1"
        )
        product = self._product(
            tmp_path,
            "[tool.splent]\n"
            'features = ["splent-io/splent_feature_notes@v1.0.0"]\n'
            'features_prod = ["splent-io/splent_feature_gateway@v1.4.0"]\n',
        )
        assert declared_front(product) == ProxyFront("gateway", 1)

    def test_none_declares_it(self, tmp_path):
        _released(tmp_path, "splent_feature_gateway", "v1.4.0", 'OTHER = "x"')
        product = self._product(
            tmp_path,
            '[tool.splent]\nfeatures = ["splent-io/splent_feature_gateway@v1.4.0"]\n',
        )
        assert declared_front(product) is None
        assert declared_front(str(tmp_path / "missing")) is None

    def test_one_only_in_development_is_not_in_front_of_production(self, tmp_path):
        _released(
            tmp_path, "splent_feature_gateway", "v1.4.0", "SPLENT_TRUSTED_PROXIES = 1"
        )
        product = self._product(
            tmp_path,
            "[tool.splent]\nfeatures = []\n"
            'features_dev = ["splent-io/splent_feature_gateway@v1.4.0"]\n',
        )
        assert declared_front(product) is None

    def test_a_value_that_is_not_a_number_is_no_declaration(self, tmp_path):
        _released(
            tmp_path,
            "splent_feature_gateway",
            "v1.4.0",
            'SPLENT_TRUSTED_PROXIES = "some"',
        )
        product = self._product(
            tmp_path,
            '[tool.splent]\nfeatures = ["splent-io/splent_feature_gateway@v1.4.0"]\n',
        )
        assert declared_front(product) is None


# ---------------------------------------------------------------------------
# The start script honours GUNICORN_WORKERS and computes the default
# ---------------------------------------------------------------------------


@pytest.fixture
def start_script(tmp_path):
    script = tmp_path / "05_1_start_app_prod.sh"
    script.write_text(
        render_template(
            "product/product_05_1_start_app_prod.sh.j2", product_ctx("probe_app")
        )
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Stand-ins: gunicorn prints the arguments it was given, nproc reports 3.
    for name, body in {
        "gunicorn": 'printf "%s\\n" "$@"\n',
        "nproc": "echo 3\n",
    }.items():
        tool = bin_dir / name
        tool.write_text("#!/bin/sh\n" + body)
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    return script, bin_dir


def _run_start(start_script, **env):
    script, bin_dir = start_script
    full_env = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin", **env}
    out = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=full_env, timeout=20
    )
    assert out.returncode == 0, out.stderr
    args = out.stdout.split()
    return args[args.index("--workers") + 1], args[args.index("--timeout") + 1]


class TestStartScript:
    def test_gunicorn_workers_is_used_when_set(self, start_script):
        assert _run_start(start_script, GUNICORN_WORKERS="2")[0] == "2"

    def test_default_is_two_per_cpu_plus_one(self, start_script):
        assert _run_start(start_script)[0] == "7"

    def test_an_empty_value_falls_back_to_the_default(self, start_script):
        assert _run_start(start_script, GUNICORN_WORKERS="")[0] == "7"

    def test_gunicorn_timeout_is_used_when_set(self, start_script):
        assert _run_start(start_script, GUNICORN_TIMEOUT="30")[1] == "30"
        assert _run_start(start_script)[1] == "120"
