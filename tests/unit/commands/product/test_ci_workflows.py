"""Every product gets continuous integration that understands its product line.

splent-validate.yml checks every push as a configuration of the line (resolve
the pinned releases, product:validate against the UVL model, generate the
deploy artifacts). splent-upgrade.yml opens a pull request with newer feature
releases that install together and keep the product valid. Neither releases
or deploys anything: the release stays a person's decision.
"""

import pytest
import yaml
from click.testing import CliRunner

from splent_cli.commands.product.product_drift import product_drift
from splent_cli.commands.product.product_sync_template import product_sync_template
from splent_cli.utils.template_drift import (
    DEFAULT_UPGRADE_SCHEDULE,
    product_ctx,
    product_groups,
    render_template,
)

VALIDATE = "product/product_ci_validate.yml.j2"
UPGRADE = "product/product_ci_upgrade.yml.j2"


@pytest.fixture(autouse=True)
def _on_the_forge(monkeypatch):
    """These are about the workflows of git.splent.io."""
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")


def _workflow(template, product="test_app"):
    return yaml.safe_load(render_template(template, product_ctx(product)))


def _steps(workflow):
    job = next(iter(workflow["jobs"].values()))
    return job, [step.get("run", "") for step in job["steps"]]


class TestValidateWorkflow:
    def test_it_runs_on_every_push_and_pull_request(self):
        wf = _workflow(VALIDATE)
        # PyYAML reads the bare key "on" as True.
        triggers = wf.get("on", wf.get(True))
        assert "push" in triggers and "pull_request" in triggers

    def test_a_push_that_only_changes_the_readme_runs_nothing(self):
        wf = _workflow(VALIDATE)
        triggers = wf.get("on", wf.get(True))
        # The root one alone: deploy/README.md is generated and checked.
        assert triggers["push"]["paths-ignore"] == ["README.md"]
        assert triggers["pull_request"]["paths-ignore"] == ["README.md"]

    def test_a_push_to_main_never_cancels_the_run_before_it(self):
        """The forge cancels the previous run of a workflow on the same
        branch unless told otherwise, and a push to main stopped the test
        job of the commit before it halfway."""
        concurrency = _workflow(VALIDATE)["concurrency"]

        assert concurrency["cancel-in-progress"] == (
            "${{ github.event_name == 'pull_request' }}"
        )
        # One group per pull request, and one per branch for the rest.
        assert "github.event.pull_request.number" in concurrency["group"]
        assert "github.ref" in concurrency["group"]

    def test_it_validates_the_product_as_a_configuration_of_its_line(self):
        job, runs = _steps(_workflow(VALIDATE))
        assert "splent product:resolve --prod --strict" in runs
        assert "splent product:validate" in runs
        assert "splent product:build --no-image" in runs
        assert runs.index("splent product:resolve --prod --strict") < runs.index(
            "splent product:validate"
        )

    def test_no_keenthemes_code_travels_in_the_product_or_its_features(self):
        # Metronic cannot be redistributed. Once the product validates, it and
        # the features it pins are searched for it, and anything found fails.
        _, runs = _steps(_workflow(VALIDATE))
        assert "splent check:vendor" in runs
        assert runs.index("splent product:validate") < runs.index("splent check:vendor")

    def test_floating_images_are_said_without_failing_the_job(self):
        # The step fails when an image floats, and the job goes on: a newer
        # release of the feature fixes it, which the product may not take yet.
        job, runs = _steps(_workflow(VALIDATE))
        step = next(
            s for s in job["steps"] if s.get("run") == "splent check:images --strict"
        )
        assert step["continue-on-error"] is True
        assert runs.index("splent product:build --no-image") < runs.index(
            "splent check:images --strict"
        )

    def test_the_features_of_development_are_searched_too(self):
        # check:vendor skips a feature with no local copy, and the job resolves
        # --prod. features_dev are resolved before it, once the build and the
        # comparison of its artifacts have seen the production set alone.
        _, runs = _steps(_workflow(VALIDATE))
        drift = next(i for i, run in enumerate(runs) if "git status --porcelain" in run)
        assert (
            runs.index("splent product:build --no-image")
            < drift
            < runs.index("splent product:resolve --dev --strict")
            < runs.index("splent check:vendor")
        )

    def test_the_workspace_is_the_job_directory_and_the_product_is_checked_out_in_it(
        self,
    ):
        job, _ = _steps(_workflow(VALIDATE))
        assert job["env"]["WORKING_DIR"] == "${{ github.workspace }}"
        assert job["env"]["SPLENT_APP"] == "test_app"
        checkout = job["steps"][0]
        assert checkout["uses"].startswith("actions/checkout")
        assert checkout["with"]["path"] == "test_app"

    def test_the_checkout_carries_the_tags(self):
        # product:build names the published image only for a released
        # product, one with a v* tag, so the comparison needs them.
        job, _ = _steps(_workflow(VALIDATE))
        assert job["steps"][0]["with"]["fetch-depth"] == 0

    def test_features_are_cloned_anonymously(self):
        job, _ = _steps(_workflow(VALIDATE))
        assert job["env"]["SPLENT_FORGE_TOKEN"] == ""
        assert job["env"]["GITHUB_TOKEN"] == ""


class TestValidateBranch:
    def test_pushes_to_main_by_default(self):
        wf = _workflow(VALIDATE)
        triggers = wf.get("on", wf.get(True))
        assert triggers["push"]["branches"] == ["main"]

    def test_the_branch_comes_from_the_product(self, product_workspace):
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text() + '\n[tool.splent.ci]\nbranch = "master"\n'
        )
        wf = _workflow(VALIDATE)
        triggers = wf.get("on", wf.get(True))
        assert triggers["push"]["branches"] == ["master"]


class TestUpgradeWorkflow:
    def test_the_default_schedule(self):
        wf = _workflow(UPGRADE)
        triggers = wf.get("on", wf.get(True))
        assert triggers["schedule"] == [{"cron": DEFAULT_UPGRADE_SCHEDULE}]

    def test_the_schedule_comes_from_the_product(self, product_workspace):
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text()
            + '\n[tool.splent.ci]\nupgrade_schedule = "0 3 * * *"\n'
        )
        wf = _workflow(UPGRADE)
        triggers = wf.get("on", wf.get(True))
        assert triggers["schedule"] == [{"cron": "0 3 * * *"}]

    def test_a_failed_upgrade_opens_no_pull_request(self):
        _, runs = _steps(_workflow(UPGRADE))
        upgrade = next(r for r in runs if "feature:upgrade" in r)
        assert "set -o pipefail" in upgrade
        assert "splent feature:upgrade --yes" in upgrade

    def test_it_never_releases_or_deploys(self):
        _, runs = _steps(_workflow(UPGRADE))
        commands = [
            line.strip()
            for run in runs
            for line in run.splitlines()
            if line.strip().startswith(("splent ", "docker "))
        ]
        assert commands == [
            "splent product:resolve --prod --strict",
            "splent feature:upgrade --yes 2>&1 | tee upgrade.log",
            "splent product:resolve --prod --strict",
        ]


ALERT_ACTION = "https://git.splent.io/splent-io/splent_ci_alert@v1"


class TestFailureAlerts:
    """A red workflow on main went unseen for days: nothing told anyone."""

    def _alert(self, template):
        job = _workflow(template)["jobs"]["alert"]
        [step] = job["steps"]
        assert step["uses"] == ALERT_ACTION
        assert step["with"]["needs"] == "${{ toJSON(needs) }}"
        return job

    def test_validate_alerts_on_main_and_never_on_pull_requests(self):
        job = self._alert(VALIDATE)
        assert job["needs"] == ["validate", "lint", "test"]
        assert job["if"] == "always() && github.event_name != 'pull_request'"

    def test_upgrade_alerts_when_the_schedule_fails(self):
        job = self._alert(UPGRADE)
        assert job["needs"] == ["upgrade"]
        assert job["if"] == "always()"


class TestDelivery:
    def test_they_form_the_ci_group(self):
        assert set(product_groups("test_app")["ci"]) == {
            ".forgejo/workflows/splent-validate.yml",
            ".forgejo/workflows/splent-upgrade.yml",
        }

    def test_sync_template_brings_them_to_an_existing_product(self, product_workspace):
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        pyproject.write_text(pyproject.read_text() + "\n[tool.splent]\nfeatures = []\n")
        result = CliRunner().invoke(product_sync_template, ["--ci", "--yes"])
        assert result.exit_code == 0, result.output
        workflows = product_workspace / "test_app" / ".forgejo" / "workflows"
        assert (workflows / "splent-validate.yml").is_file()
        assert (workflows / "splent-upgrade.yml").is_file()
        # --ci touches nothing else.
        assert not (
            product_workspace / "test_app" / "scripts" / "00_install_features.sh"
        ).exists()


def test_product_create_renders_the_workflows_with_the_forge_and_the_schedule(
    workspace,
):
    """product:create had no forge host or schedule in its template context,
    so a new product got cron "" and an empty SPLENT_FORGE_HOST."""
    from unittest.mock import patch

    from splent_cli.commands.product.product_create import make_product
    from tests.conftest import make_spl_working_copy

    make_spl_working_copy(workspace, "demo_spl", "features\n  Root\n")
    rendered = {}

    def capture(env, template_name, filename, ctx):
        if "ci_" in template_name:
            rendered[template_name] = env.get_template(template_name).render(ctx)

    with (
        patch(
            "splent_cli.commands.product.product_create.render_and_write_file",
            side_effect=capture,
        ),
        patch("splent_cli.commands.product.product_create.copy_raw_file"),
    ):
        result = CliRunner(mix_stderr=False).invoke(
            make_product, ["newprod", "--spl", "demo_spl"]
        )
    assert result.exit_code == 0, result.stderr
    assert set(rendered) == {VALIDATE, UPGRADE}
    upgrade = yaml.safe_load(rendered[UPGRADE])
    triggers = upgrade.get("on", upgrade.get(True))
    assert triggers["schedule"] == [{"cron": DEFAULT_UPGRADE_SCHEDULE}]
    validate = yaml.safe_load(rendered[VALIDATE])
    assert validate["jobs"]["validate"]["env"]["SPLENT_FORGE_HOST"]


@pytest.mark.parametrize("template", [VALIDATE, UPGRADE])
def test_the_cli_is_installed_by_uv_with_its_overrides(template, tmp_path):
    """pip cannot override flamapy-sat's python-sat pin and compiled it for
    two minutes on every run."""
    import subprocess

    _, runs = _steps(_workflow(template))
    install = next(run for run in runs if "splent_cli[uvl]" in run)
    assert "uv pip install --system" in install and "--overrides" in install

    write = next(line for line in install.splitlines() if "printf" in line)
    out = tmp_path / "overrides"
    script = write.replace('"$overrides"', str(out))
    subprocess.run(["sh", "-c", script], check=True)
    assert out.read_text() == "python-sat>=1.8.dev19\n"


def test_the_upgrade_pull_request_targets_the_default_branch():
    """A product on master got a pull request against a main it does not have."""
    from pathlib import Path

    import splent_cli

    template = (
        Path(splent_cli.__file__).parent
        / "templates"
        / "product"
        / "product_ci_upgrade.yml.j2"
    ).read_text()
    assert '"base": "main"' not in template
    assert "default_branch" in template


def test_the_upgrade_pull_request_has_what_follows_from_the_versions():
    """With the pins alone, the validation of the merged product failed on
    splent.contracts.json."""
    _, runs = _steps(_workflow(UPGRADE))
    upgrade = next(r for r in runs if "feature:upgrade" in r)
    assert upgrade.index("feature:upgrade") < upgrade.rindex("product:resolve")
    commit = next(r for r in runs if "git commit" in r)
    assert "git add -u\n" in commit


class TestDeployArtifactsDrift:
    """SD-06: the build regenerated deploy/ and the CI never compared it with
    the versioned copy, so a stale bundle passed."""

    def test_the_build_output_is_compared_with_the_versioned_files(self):
        job, runs = _steps(_workflow(VALIDATE))
        build = runs.index("splent product:build --no-image")
        check = next(i for i, run in enumerate(runs) if "git status --porcelain" in run)
        assert check > build
        for path in ("deploy", "docker/requirements.lock", "splent.contracts.json"):
            assert path in runs[check]
        assert "exit 1" in runs[check]
        assert job["steps"][check]["working-directory"] == "test_app"


# Records the connection and the statements the CI's script makes, with
# its arguments quoted the way pymysql quotes a string.
PYMYSQL_STUB = """
import json
import os


def _log(line):
    with open(os.environ["LOG"], "a") as f:
        f.write(line + "\\n")


class _Cursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=None):
        _log(sql % tuple(repr(a) for a in args) if args else sql)


class _Connection:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def __enter__(self):
        _log(json.dumps(self.kwargs))
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _Cursor()


def connect(**kwargs):
    return _Connection(**kwargs)
"""


class TestLintAndTests:
    """SD-07: the product's CI ran neither a linter nor a single test."""

    def _jobs(self, product_workspace, ci=""):
        if ci:
            pyproject = product_workspace / "test_app" / "pyproject.toml"
            pyproject.write_text(pyproject.read_text() + f"\n[tool.splent.ci]\n{ci}\n")
        return _workflow(VALIDATE)["jobs"]

    def test_validate_is_untouched_and_comes_first(self, product_workspace):
        jobs = self._jobs(product_workspace)
        assert list(jobs) == ["validate", "lint", "test", "alert"]
        runs = [s.get("run") for s in jobs["validate"]["steps"] if "run" in s]
        assert '"splent_cli[uvl]"' in runs[0]
        assert runs[1:4] == [
            "splent product:resolve --prod --strict",
            "splent product:validate",
            "splent product:build --no-image",
        ]

    def test_lint_runs_the_ruff_the_cli_pins_on_the_products_code(
        self, product_workspace
    ):
        import tomllib
        from pathlib import Path

        from splent_cli.utils.template_drift import CI_RUFF_VERSION

        lint = self._jobs(product_workspace)["lint"]
        runs = [s.get("run", "") for s in lint["steps"]]
        assert any(f'"ruff=={CI_RUFF_VERSION}"' in r for r in runs)
        assert "splent lint --target app" in runs
        cli_pyproject = Path(__file__).resolve().parents[4] / "pyproject.toml"
        with open(cli_pyproject, "rb") as f:
            dev = tomllib.load(f)["project"]["optional-dependencies"]["dev"]
        assert f"ruff=={CI_RUFF_VERSION}" in dev

    def test_the_tests_run_after_validate_where_the_web_container_would(
        self, product_workspace
    ):
        test = self._jobs(product_workspace)["test"]
        assert test["needs"] == "validate"
        env = test["env"]
        assert env["SPLENT_CONTAINER"] == "product"
        assert env["SPLENT_ENV"] == "dev"
        assert env["MARIADB_HOSTNAME"] == "db"
        assert "test" in env["MARIADB_TEST_DATABASE"]
        assert env["MARIADB_TEST_DATABASE"] != env["MARIADB_DATABASE"]
        db = test["services"]["db"]
        assert db["env"]["MARIADB_DATABASE"] == env["MARIADB_TEST_DATABASE"]
        assert db["env"]["MARIADB_USER"] == env["MARIADB_USER"]
        assert db["env"]["MARIADB_PASSWORD"] == env["MARIADB_PASSWORD"]
        commands = [
            line.strip()
            for step in test["steps"]
            for line in step.get("run", "").splitlines()
            if line.strip().startswith("splent ")
        ]
        assert commands == [
            "splent product:resolve --dev --strict",
            "splent feature:pip-install",
            "splent db:upgrade",
            "splent product:test",
        ]

    def test_the_lines_model_is_fetched_before_the_migrations(self, product_workspace):
        """Without the model the features loaded in pyproject.toml order,
        and a migration naming a table of a feature loaded later failed."""
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text().replace(
                "[project.optional-dependencies]",
                '[tool.splent]\nspl = "notes_spl"\n\n[project.optional-dependencies]',
            )
        )

        steps = self._jobs(product_workspace)["test"]["steps"]

        runs = [s.get("run", "") for s in steps]
        fetch = runs.index("splent spl:fetch notes_spl")
        assert fetch < next(i for i, r in enumerate(runs) if "db:upgrade" in r)
        assert fetch > next(i for i, r in enumerate(runs) if "pip-install" in r)
        # spl:fetch runs with no product selected.
        assert steps[fetch]["env"] == {"SPLENT_APP": ""}

    def test_a_product_without_a_line_fetches_no_model(self, product_workspace):
        steps = self._jobs(product_workspace)["test"]["steps"]

        assert not [s for s in steps if "spl:fetch" in s.get("run", "")]

    def test_the_migrations_are_applied_to_an_empty_database_first(
        self, product_workspace, tmp_path
    ):
        """FW-7. The tests build their tables from the models, so a migration
        that failed on an empty database passed them. The script the job runs
        creates that database, run here against a stand-in for pymysql."""
        import subprocess
        import sys

        test = self._jobs(product_workspace)["test"]
        step = next(s for s in test["steps"] if "db:upgrade" in s.get("run", ""))
        script, after = step["run"].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)
        assert after.strip() == "splent db:upgrade"

        stub = tmp_path / "stub"
        stub.mkdir()
        (stub / "pymysql.py").write_text(PYMYSQL_STUB)
        env = {k: str(v) for k, v in test["env"].items()}
        log = tmp_path / "sql.log"
        subprocess.run(
            [sys.executable, "-c", script],
            env={**env, "PYTHONPATH": str(stub), "LOG": str(log)},
            check=True,
        )

        connected, create, grant = log.read_text().splitlines()
        assert '"user": "root"' in connected
        assert test["services"]["db"]["env"]["MARIADB_ROOT_PASSWORD"] in connected
        database = env["MARIADB_DATABASE"]
        assert database != env["MARIADB_TEST_DATABASE"]
        assert create.startswith(f"CREATE DATABASE `{database}` ")
        assert grant == (
            f"GRANT ALL PRIVILEGES ON `{database}`.* TO '{env['MARIADB_USER']}'@'%'"
        )

    def test_the_install_follows_the_runtime_pins(self, product_workspace, tmp_path):
        """The script the job runs, run here against a product's pyproject."""
        import subprocess
        import sys

        test = self._jobs(product_workspace)["test"]
        install = next(
            s["run"] for s in test["steps"] if "runtime.txt" in s.get("run", "")
        )
        script = install.split("<<'PY' > runtime.txt\n", 1)[1].split("\nPY\n", 1)[0]
        job_dir = tmp_path / "job"
        product = job_dir / "test_app"
        product.mkdir(parents=True)
        (product / "pyproject.toml").write_text(
            "[tool.splent.runtime]\n"
            'splent_framework = "1.18.2"\n'
            'splent_cli = "1.34.1"\n'
            'gunicorn = ">=23,<24"\n'
        )
        out = subprocess.run(
            [sys.executable, "-c", script],
            cwd=job_dir,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        assert out == [
            "splent_framework[dev]==1.18.2",
            "splent_cli==1.34.1",
            "gunicorn>=23,<24",
        ]

    def test_uv_is_there_before_the_features_install(self, product_workspace):
        """feature:pip-install falls back to pip without uv, and pip cannot
        apply docker/requirements.overrides, so a feature whose dependency
        the overrides lift failed to install. uv goes in before the lock
        binds pip."""
        steps = [
            s.get("run", "") for s in self._jobs(product_workspace)["test"]["steps"]
        ]
        runtime = next(i for i, r in enumerate(steps) if "runtime.txt" in r)
        features = next(i for i, r in enumerate(steps) if "feature:pip-install" in r)
        assert runtime < features
        lines = steps[runtime].splitlines()
        uv = lines.index("pip install --quiet uv")
        assert uv < next(i for i, line in enumerate(lines) if "PIP_CONSTRAINT" in line)

    def test_tests_false_leaves_the_job_out(self, product_workspace):
        jobs = self._jobs(product_workspace, ci="tests = false")
        assert list(jobs) == ["validate", "lint", "alert"]
        assert jobs["alert"]["needs"] == ["validate", "lint"]


class TestAPinnedCliWithoutTheOwnTests:
    """The test job installs the splent_cli [tool.splent.runtime] pins, and
    up to 1.36.0 its product:test ran the features' tests alone. A product
    with tests of its own that pins one of those got a green job that never
    ran them, and nothing said so."""

    def _product(self, product_workspace, cli=None, tests=True):
        product = product_workspace / "test_app"
        pyproject = product / "pyproject.toml"
        text = pyproject.read_text() + "\n[tool.splent]\nfeatures = []\n"
        if cli is not None:
            text += f'\n[tool.splent.runtime]\nsplent_cli = "{cli}"\n'
        pyproject.write_text(text)
        if tests:
            (product / "tests").mkdir()
            (product / "tests" / "test_urls.py").write_text("def test_x():\n    pass\n")

    @pytest.mark.parametrize("cli", ["1.34.1", "1.36.0", "==1.36.0"])
    def test_sync_template_says_the_own_tests_never_run(self, product_workspace, cli):
        self._product(product_workspace, cli)

        result = CliRunner().invoke(product_sync_template, ["--ci", "--yes"])

        assert result.exit_code == 0, result.output
        out = " ".join(result.output.split())
        version = cli.removeprefix("==")
        assert (
            f"The test job installs splent_cli {version}, which [tool.splent.runtime] "
            "pins, and its product:test runs only the features' tests, so the "
            "product's own under tests/ never run there. Pin a splent_cli later "
            "than 1.36.0; product:build pins the one it runs." in out
        )
        # Said, not written: the job still runs product:test.
        workflow = product_workspace / "test_app/.forgejo/workflows/splent-validate.yml"
        test = yaml.safe_load(workflow.read_text())["jobs"]["test"]
        assert test["steps"][-1]["run"] == "splent product:test"

    @pytest.mark.parametrize(
        "cli, tests",
        [
            ("1.36.1", True),
            ("1.37.0", True),
            (None, True),  # unpinned: the job installs the latest release
            (">=1.30", True),  # a range is left to whoever wrote it
            ("1.34.1", False),  # no tests of its own to skip
        ],
    )
    def test_nothing_is_said_otherwise(self, product_workspace, cli, tests):
        self._product(product_workspace, cli, tests)

        assert product_ctx("test_app")["ci_messages"] == []

    def test_nothing_is_said_when_the_job_is_left_out(self, product_workspace):
        self._product(product_workspace, "1.34.1")
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text() + "\n[tool.splent.ci]\ntests = false\n"
        )

        assert product_ctx("test_app")["ci_messages"] == []


def test_every_splent_command_the_workflows_run_exists(product_workspace):
    """A renamed command or option would fail every product's CI."""
    import shlex

    import click

    from splent_cli.cli import cli

    ctx = click.Context(cli)
    for template in (VALIDATE, UPGRADE):
        for job in _workflow(template)["jobs"].values():
            for step in job["steps"]:
                for line in step.get("run", "").splitlines():
                    line = line.strip()
                    if not line.startswith("splent "):
                        continue
                    words = shlex.split(line.split("|")[0].split("2>&1")[0])
                    command = cli.get_command(ctx, words[1])
                    assert command is not None, line
                    options = {o for p in command.params for o in p.opts}
                    for word in words[2:]:
                        if word.startswith("-"):
                            assert word in options, line


# ── The servers the features' tests need ─────────────────────────────


REDIS_COMPOSE = """services:
  splent_feature_redis:
    image: redis:7.4
    ports:
      - "${REDIS_HOST_PORT}:6379"
"""

ES_DEV_COMPOSE = """services:
  splent_feature_elasticsearch:
    image: docker.elastic.co/elasticsearch/elasticsearch:8.18.4
    environment:
      - discovery.type=single-node
      - xpack.security.enabled=false
      - ES_JAVA_OPTS=-Xms256m -Xmx512m
      - ES_PATH_CONF=${ES_CONF:-/etc}
    volumes:
      - elasticsearch_data:/usr/share/elasticsearch/data
volumes:
  elasticsearch_data:
"""


def _feature(root, name, files):
    for rel, text in files.items():
        path = root / name / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (root / name / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')


def _comment_text(text):
    """The comments at the level of the jobs, as one line."""
    return " ".join(
        line.strip().lstrip("#").strip()
        for line in text.splitlines()
        if line.startswith("  # ")
    )


class TestTheFeaturesServers:
    """The test job had MariaDB alone, so every product whose features need
    redis or elasticsearch in their tests got a red CI by default."""

    @pytest.fixture
    def ws(self, product_workspace):
        ws = product_workspace
        _feature(
            ws,
            "splent_feature_redis",
            {
                "docker/docker-compose.yml": REDIS_COMPOSE,
                "docker/.env.example": "REDIS_HOST_PORT=6380\n"
                "REDIS_URL=redis://splent_feature_redis:6379\n",
            },
        )
        _feature(
            ws / ".splent_cache" / "features" / "splent_io",
            "splent_feature_elasticsearch@v0.1.2",
            {
                "docker/docker-compose.dev.yml": ES_DEV_COMPOSE,
                "docker/docker-compose.prod.yml": "services:\n  other:\n"
                "    image: unknown/thing:1\n",
                "docker/.env.example": "ELASTICSEARCH_HOST_PORT=9201\n"
                "ELASTICSEARCH_URL=http://splent_feature_elasticsearch:9200\n"
                "ELASTICSEARCH_INDEX_PREFIX=__PRODUCT__\n",
            },
        )
        _feature(
            ws,
            "splent_feature_nginx",
            {
                "docker/docker-compose.dev.yml": "services:\n  web_proxy:\n    image: nginx:1.27\n"
            },
        )
        _feature(
            ws,
            "splent_feature_autodeploy",
            {"docker/docker-compose.prod.yml": "services:\n  agent:\n    build: .\n"},
        )
        _feature(ws, "splent_feature_notes", {"src/x.py": ""})
        _feature(
            ws,
            "splent_feature_mailhog",
            {
                "docker/docker-compose.yml": "services:\n  splent_feature_mailhog:\n"
                "    image: mailhog/mailhog:latest\n",
                "docker/.env.example": "MAILHOG_HOST=splent_feature_mailhog\n"
                "MAILHOG_SMTP_PORT=1025\n",
            },
        )
        _feature(
            ws,
            "splent_feature_ldap",
            {
                "docker/docker-compose.yml": "services:\n  splent_feature_ldap:\n"
                "    image: osixia/openldap:1.5.0\n",
                "docker/.env.example": "LDAP_URL=ldap://splent_feature_ldap:389\n",
            },
        )
        return ws

    def _product(self, ws, features, dev=(), prod=(), extra=""):
        def toml_list(entries):
            return "[" + ", ".join(f'"{e}"' for e in entries) + "]"

        (ws / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            f"[tool.splent]\nfeatures = {toml_list(features)}\n"
            f"features_dev = {toml_list(dev)}\n"
            f"features_prod = {toml_list(prod)}\n" + extra
        )

    def _render(self):
        return render_template(VALIDATE, product_ctx("test_app"))

    BASE = [
        "splent-io/splent_feature_redis",
        "splent-io/splent_feature_elasticsearch@v0.1.2",
        "splent-io/splent_feature_nginx",
        "splent-io/splent_feature_autodeploy",
        "splent-io/splent_feature_notes",
    ]

    def test_each_server_runs_under_its_compose_name(self, ws):
        self._product(ws, self.BASE)

        test = yaml.safe_load(self._render())["jobs"]["test"]

        assert list(test["services"]) == [
            "db",
            "splent_feature_redis",
            "splent_feature_elasticsearch",
        ]
        redis = test["services"]["splent_feature_redis"]
        assert redis["image"] == "redis:7.4"
        assert "redis-cli ping" in redis["options"]
        es = test["services"]["splent_feature_elasticsearch"]
        # Docker Hub's official image, the same one: splent-io's runner
        # cannot pull from docker.elastic.co, and the job did not start.
        assert es["image"] == "elasticsearch:8.18.4"
        # What the compose file sets, without what it interpolates.
        assert es["env"] == {
            "discovery.type": "single-node",
            "xpack.security.enabled": "false",
            "ES_JAVA_OPTS": "-Xms256m -Xmx512m",
        }
        assert "_cluster/health" in es["options"]

    def test_a_pinned_server_keeps_its_digest_unless_it_changes_registry(self, ws):
        redis = ws / "splent_feature_redis" / "docker" / "docker-compose.yml"
        redis.write_text(
            REDIS_COMPOSE.replace("redis:7.4", "redis:7.4.12@sha256:" + "a" * 64)
        )
        es = (
            ws
            / ".splent_cache/features/splent_io/splent_feature_elasticsearch@v0.1.2"
            / "docker/docker-compose.dev.yml"
        )
        es.write_text(ES_DEV_COMPOSE.replace("8.18.4", "8.18.4@sha256:" + "b" * 64))
        self._product(ws, self.BASE)

        services = yaml.safe_load(self._render())["jobs"]["test"]["services"]

        assert services["splent_feature_redis"]["image"] == (
            "redis:7.4.12@sha256:" + "a" * 64
        )
        # docker.elastic.co's digest names nothing on Docker Hub.
        assert services["splent_feature_elasticsearch"]["image"] == (
            "elasticsearch:8.18.4"
        )

    def test_the_job_gets_the_urls_the_features_read(self, ws):
        self._product(ws, self.BASE)

        env = yaml.safe_load(self._render())["jobs"]["test"]["env"]

        assert env["REDIS_URL"] == "redis://splent_feature_redis:6379"
        assert env["ELASTICSEARCH_URL"] == "http://splent_feature_elasticsearch:9200"
        # Only what names the server, not the host ports or the settings.
        assert "REDIS_HOST_PORT" not in env
        assert "ELASTICSEARCH_INDEX_PREFIX" not in env

    def test_a_url_the_example_does_not_give_comes_from_the_cli(self, ws):
        (ws / "splent_feature_redis" / "docker" / ".env.example").unlink()
        self._product(ws, ["splent-io/splent_feature_redis"])

        env = yaml.safe_load(self._render())["jobs"]["test"]["env"]

        assert env["REDIS_URL"] == "redis://splent_feature_redis:6379"

    def test_the_development_features_count_and_production_ones_do_not(self, ws):
        self._product(
            ws,
            ["splent-io/splent_feature_redis"],
            dev=["splent-io/splent_feature_mailhog"],
            prod=["splent-io/splent_feature_ldap"],
        )

        test = yaml.safe_load(self._render())["jobs"]["test"]

        assert list(test["services"]) == [
            "db",
            "splent_feature_redis",
            "splent_feature_mailhog",
        ]
        assert test["env"]["MAILHOG_HOST"] == "splent_feature_mailhog"

    def test_mail_is_sent_through_mailhog(self, ws):
        """splent_feature_mail reads MAIL_HOST and MAIL_PORT, by default
        localhost:1025, where the job has no SMTP server."""
        self._product(ws, ["splent-io/splent_feature_mailhog"])

        env = yaml.safe_load(self._render())["jobs"]["test"]["env"]

        assert env["MAIL_HOST"] == "splent_feature_mailhog"
        assert env["MAIL_PORT"] == "1025"
        assert env["MAIL_USE_TLS"] == "false"

    def test_a_server_the_ci_cannot_run_leaves_the_job_out(self, ws):
        self._product(ws, [*self.BASE, "splent-io/splent_feature_ldap"])

        text = self._render()
        jobs = yaml.safe_load(text)["jobs"]

        assert list(jobs) == ["validate", "lint", "alert"]
        comment = _comment_text(text)
        assert "The test job is left out." in comment
        assert (
            "splent_feature_ldap runs splent_feature_ldap (image "
            "osixia/openldap:1.5.0)" in comment
        )
        assert "set tests = true under [tool.splent.ci]" in comment
        assert "[tool.splent.ci.services.splent_feature_ldap]" in comment
        assert 'image = "osixia/openldap:1.5.0"' in comment

    def test_sync_template_says_which_feature_and_how_to_opt_in(self, ws):
        self._product(ws, ["splent-io/splent_feature_ldap"])

        result = CliRunner().invoke(product_sync_template, ["--ci", "--yes"])

        assert result.exit_code == 0, result.output
        out = " ".join(result.output.split())
        assert (
            "The test job is left out of splent-validate.yml. splent_feature_ldap "
            "runs splent_feature_ldap (image osixia/openldap:1.5.0), a service "
            "the CI does not know how to run." in out
        )
        assert "set tests = true under [tool.splent.ci]" in out
        assert "[tool.splent.ci.services.splent_feature_ldap]" in out
        written = (
            ws / "test_app" / ".forgejo" / "workflows" / "splent-validate.yml"
        ).read_text()
        assert "test" not in yaml.safe_load(written)["jobs"]

    def test_tests_true_runs_the_job_without_it(self, ws):
        self._product(
            ws,
            ["splent-io/splent_feature_redis", "splent-io/splent_feature_ldap"],
            extra="[tool.splent.ci]\ntests = true\n",
        )

        text = self._render()
        test = yaml.safe_load(text)["jobs"]["test"]

        assert list(test["services"]) == ["db", "splent_feature_redis"]
        assert "runs the tests without what this job cannot provide" in (
            _comment_text(text)
        )

    def test_the_product_can_provide_the_server(self, ws):
        self._product(
            ws,
            ["splent-io/splent_feature_ldap"],
            extra="[tool.splent.ci.services.splent_feature_ldap]\n"
            'image = "osixia/openldap:1.5.0"\n'
            'env = { LDAP_ORGANISATION = "Test & Co" }\n'
            'options = "--health-cmd \\"ldapsearch -x\\""\n',
        )

        test = yaml.safe_load(self._render())["jobs"]["test"]

        ldap = test["services"]["splent_feature_ldap"]
        assert ldap == {
            "image": "osixia/openldap:1.5.0",
            "env": {"LDAP_ORGANISATION": "Test & Co"},
            "options": '--health-cmd "ldapsearch -x"',
        }
        assert test["env"]["LDAP_URL"] == "ldap://splent_feature_ldap:389"

    def test_another_image_for_a_known_server_keeps_the_rest(self, ws):
        """A runner whose kernel lacks seccomp cannot boot Elasticsearch
        8.15 or later, so a product runs an older one in its CI alone. The
        image changes; the environment, the health check and the URL the
        tests read stay those the CLI and the feature set."""
        self._product(
            ws,
            ["splent-io/splent_feature_elasticsearch@v0.1.2"],
            extra="[tool.splent.ci.services.splent_feature_elasticsearch]\n"
            'image = "elasticsearch:8.14.3"\n'
            'env = { ES_JAVA_OPTS = "-Xms128m -Xmx256m" }\n',
        )

        test = yaml.safe_load(self._render())["jobs"]["test"]

        es = test["services"]["splent_feature_elasticsearch"]
        assert es["image"] == "elasticsearch:8.14.3"
        assert es["env"]["discovery.type"] == "single-node"
        assert es["env"]["ES_JAVA_OPTS"] == "-Xms128m -Xmx256m"
        assert "_cluster/health" in es["options"]
        assert (
            test["env"]["ELASTICSEARCH_URL"]
            == "http://splent_feature_elasticsearch:9200"
        )

    def test_a_feature_not_in_the_workspace_stops_the_rendering(self, ws):
        """It is not a server the job cannot run: product:resolve fetches
        it, and the workflow is computed then (test_ci_workflow_in_step)."""
        self._product(
            ws,
            ["splent-io/splent_feature_redis", "splent-io/splent_feature_ghost@v1.0.0"],
        )

        ctx = product_ctx("test_app")

        assert ctx["ci_unresolved"] == ["splent_feature_ghost"]
        assert ctx["ci_messages"] == []

    def test_every_missing_server_gets_its_own_line(self, ws):
        _feature(
            ws,
            "splent_feature_worker",
            {
                "docker/docker-compose.yml": "services:\n  worker:\n"
                "    image: example/worker:2\n"
            },
        )
        self._product(
            ws, ["splent-io/splent_feature_ldap", "splent-io/splent_feature_worker"]
        )

        result = CliRunner().invoke(product_sync_template, ["--ci", "--yes"])
        text = self._render()

        lines = [line.strip() for line in result.output.splitlines()]
        assert (
            "If they need splent_feature_ldap, add "
            "[tool.splent.ci.services.splent_feature_ldap] with "
            'image = "osixia/openldap:1.5.0".' in lines
        )
        assert (
            "If they need worker, add [tool.splent.ci.services.worker] with "
            'image = "example/worker:2".' in lines
        )
        comment = _comment_text(text)
        assert "[tool.splent.ci.services.splent_feature_ldap]" in comment
        assert "[tool.splent.ci.services.worker]" in comment

    def test_tests_false_still_wins(self, ws):
        self._product(
            ws,
            ["splent-io/splent_feature_redis"],
            extra="[tool.splent.ci]\ntests = false\n",
        )

        assert list(yaml.safe_load(self._render())["jobs"]) == [
            "validate",
            "lint",
            "alert",
        ]

    def test_nothing_may_take_the_name_of_the_database(self, ws):
        _feature(
            ws,
            "splent_feature_cache",
            {"docker/docker-compose.yml": "services:\n  db:\n    image: redis:7\n"},
        )
        self._product(
            ws,
            ["splent-io/splent_feature_cache"],
            extra='[tool.splent.ci.services.db]\nimage = "postgres:16"\n',
        )

        text = self._render()

        assert list(yaml.safe_load(text)["jobs"]) == ["validate", "lint", "alert"]
        assert "postgres" not in text


def _pin(product_dir, features=()):
    import tomli_w

    with open(product_dir / "pyproject.toml", "wb") as f:
        tomli_w.dump(
            {
                "project": {"name": product_dir.name, "version": "1.0.0"},
                "tool": {"splent": {"features": list(features)}},
            },
            f,
        )


VALIDATE_FILE = ".forgejo/workflows/splent-validate.yml"


# ── A feature that is not in the workspace yet ───────────────────────


class TestAFeatureNotFetchedYet:
    """Its compose files cannot be read, so the servers the test job needs
    are not known. product:sync-template --ci wrote the workflow without
    the job and printed a yellow line, so the coverage was lost unnoticed,
    and the file depended on what the machine that wrote it had fetched."""

    def test_sync_template_stops_and_asks_for_resolve(self, product_workspace, runner):
        product = product_workspace / "test_app"
        _pin(product, ["splent-io/splent_feature_ghost@v1.0.0"])

        result = runner.invoke(product_sync_template, ["--ci", "--yes"])

        assert result.exit_code == 1
        message = " ".join(result.stderr.split())
        assert "splent_feature_ghost is not in the workspace" in message
        assert (
            "Run splent product:resolve, then splent product:sync-template "
            "test_app --ci again." in message
        )
        assert not (product / VALIDATE_FILE).exists()

    def test_the_leave_out_rule_stays_for_a_server_it_cannot_run(
        self, product_workspace, runner
    ):
        ws = product_workspace
        (ws / "splent_feature_ldap" / "docker").mkdir(parents=True)
        (ws / "splent_feature_ldap" / "docker" / "docker-compose.yml").write_text(
            "services:\n  ldap:\n    image: osixia/openldap:1.5.0\n"
        )
        product = ws / "test_app"
        _pin(
            product,
            ["splent-io/splent_feature_ghost@v1.0.0", "splent-io/splent_feature_ldap"],
        )

        result = runner.invoke(product_sync_template, ["--ci", "--yes"])

        assert result.exit_code == 0, result.output + result.stderr
        assert (
            "test" not in yaml.safe_load((product / VALIDATE_FILE).read_text())["jobs"]
        )

    def test_drift_does_not_compare_it(self, product_workspace, runner):
        product = product_workspace / "test_app"
        _pin(product)
        written = runner.invoke(product_sync_template, ["--ci", "--yes"])
        assert written.exit_code == 0, written.output
        _pin(product, ["splent-io/splent_feature_ghost@v1.0.0"])

        result = runner.invoke(product_drift, [])

        assert result.exit_code == 0, result.output
        line = next(
            line for line in result.output.splitlines() if "splent-validate" in line
        )
        assert "run splent product:resolve to compare" in line

    def test_drift_says_it_was_not_compared_instead_of_all_clear(
        self, product_workspace, runner
    ):
        product = product_workspace / "test_app"
        _pin(product)
        written = runner.invoke(product_sync_template, ["--yes"])
        assert written.exit_code == 0, written.output
        _pin(product, ["splent-io/splent_feature_ghost@v1.0.0"])

        result = runner.invoke(product_drift, [])

        out = " ".join(result.output.split())
        assert "All SPLENT-owned files are up to date" not in out
        assert "The other SPLENT-owned files are up to date." in out
        assert (
            "splent-validate.yml was not compared, because splent_feature_ghost "
            "is not in the workspace. Run splent product:resolve, then splent "
            "product:drift test_app again." in out
        )

    def test_sync_template_without_flags_syncs_the_rest(
        self, product_workspace, runner
    ):
        """Only the ci group waits for the features, and the exit code says
        it did."""
        product = product_workspace / "test_app"
        _pin(product, ["splent-io/splent_feature_ghost@v1.0.0"])

        result = runner.invoke(product_sync_template, ["--yes"])

        assert result.exit_code == 1, result.output
        assert (product / "scripts" / "00_install_features.sh").is_file()
        assert (product / "entrypoints" / "entrypoint.dev.sh").is_file()
        assert not (product / VALIDATE_FILE).exists()
        assert not (product / ".forgejo" / "workflows" / "splent-upgrade.yml").exists()
        # The product does not match this CLI's templates yet.
        assert "cli_version" not in (product / "pyproject.toml").read_text()
        message = " ".join(result.stderr.split())
        assert (
            "splent_feature_ghost is not in the workspace, so the servers "
            "splent-validate.yml has to run for their tests are not known, and "
            ".forgejo/workflows/ was left as it is. Run splent product:resolve, "
            "then splent product:sync-template test_app --ci." in message
        )

    def test_sync_template_without_flags_with_nothing_else_to_do(
        self, product_workspace, runner
    ):
        product = product_workspace / "test_app"
        _pin(product)
        assert runner.invoke(product_sync_template, ["--yes"]).exit_code == 0
        _pin(product, ["splent-io/splent_feature_ghost@v1.0.0"])

        result = runner.invoke(product_sync_template, ["--yes"])

        assert result.exit_code == 1
        assert "All SPLENT-owned files are already up to date" not in result.output
        assert "The other SPLENT-owned files are already up to date." in (result.output)
        assert "splent_feature_ghost is not in the workspace" in result.stderr

    def test_a_dry_run_lists_the_rest_and_says_so_too(self, product_workspace, runner):
        product = product_workspace / "test_app"
        _pin(product, ["splent-io/splent_feature_ghost@v1.0.0"])

        result = runner.invoke(product_sync_template, ["--dry-run"])

        assert result.exit_code == 1
        assert "scripts/00_install_features.sh  (new file)" in result.output
        assert "splent-validate.yml  (new file)" not in result.output
        assert not (product / "scripts").exists()
        assert "splent_feature_ghost is not in the workspace" in result.stderr


class TestAnEditableFeatureNotClonedYet:
    """product:resolve fetches a pinned feature, but an editable one it
    only links from the workspace root, so asking for a resolve sent the
    developer round in circles."""

    def test_it_is_not_one_product_resolve_fetches(self, product_workspace):
        _pin(
            product_workspace / "test_app",
            ["splent-io/splent_feature_notes", "splent-io/splent_feature_ghost@v1.0.0"],
        )

        ctx = product_ctx("test_app")

        assert ctx["ci_unresolved"] == ["splent_feature_notes", "splent_feature_ghost"]
        assert ctx["ci_unresolved_editable"] == ["splent-io/splent_feature_notes"]

    def test_sync_template_asks_to_clone_it(self, product_workspace, runner):
        _pin(product_workspace / "test_app", ["splent-io/splent_feature_notes"])

        result = runner.invoke(product_sync_template, ["--ci", "--yes"])

        assert result.exit_code == 1
        message = " ".join(result.stderr.split())
        assert "product:resolve, then" not in message
        assert (
            "splent_feature_notes is editable, and product:resolve does not "
            "fetch an editable feature. Run splent feature:install "
            "splent-io/splent_feature_notes --editable, then splent "
            "product:sync-template test_app --ci again." in message
        )

    def test_with_a_pinned_one_both_commands_are_named(self, product_workspace, runner):
        _pin(
            product_workspace / "test_app",
            ["splent_feature_notes", "splent-io/splent_feature_ghost@v1.0.0"],
        )

        result = runner.invoke(product_sync_template, ["--ci", "--yes"])

        message = " ".join(result.stderr.split())
        assert (
            "Run splent product:resolve and splent feature:install "
            "splent-io/splent_feature_notes --editable, then" in message
        )

    def test_drift_asks_to_clone_it(self, product_workspace, runner):
        product = product_workspace / "test_app"
        _pin(product)
        assert runner.invoke(product_sync_template, ["--ci", "--yes"]).exit_code == 0
        _pin(product, ["splent-io/splent_feature_notes"])

        result = runner.invoke(product_drift, [])

        line = next(
            line for line in result.output.splitlines() if "splent-validate" in line
        )
        assert (
            "run splent feature:install splent-io/splent_feature_notes "
            "--editable to compare" in line
        )
