"""Every product gets continuous integration that understands its product line.

splent-validate.yml checks every push as a configuration of the line (resolve
the pinned releases, product:validate against the UVL model, generate the
deploy artifacts). splent-upgrade.yml opens a pull request with newer feature
releases that install together and keep the product valid. Neither releases
or deploys anything: the release stays a person's decision.
"""

import yaml
from click.testing import CliRunner

from splent_cli.commands.product.product_sync_template import product_sync_template
from splent_cli.utils.template_drift import (
    DEFAULT_UPGRADE_SCHEDULE,
    PRODUCT_GROUPS,
    product_ctx,
    render_template,
)

VALIDATE = "product/product_ci_validate.yml.j2"
UPGRADE = "product/product_ci_upgrade.yml.j2"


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

    def test_it_validates_the_product_as_a_configuration_of_its_line(self):
        job, runs = _steps(_workflow(VALIDATE))
        assert "splent product:resolve --prod --strict" in runs
        assert "splent product:validate" in runs
        assert "splent product:build --no-image" in runs
        assert runs.index("splent product:resolve --prod --strict") < runs.index(
            "splent product:validate"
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

    def test_features_are_cloned_anonymously(self):
        job, _ = _steps(_workflow(VALIDATE))
        assert job["env"]["SPLENT_FORGE_TOKEN"] == ""
        assert job["env"]["GITHUB_TOKEN"] == ""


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
        ]


class TestDelivery:
    def test_they_form_the_ci_group(self):
        assert set(PRODUCT_GROUPS["ci"]) == {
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
        patch("splent_cli.commands.product.product_create.os.chown"),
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


class TestLintAndTests:
    """SD-07: the product's CI ran neither a linter nor a single test."""

    def _jobs(self, product_workspace, ci=""):
        if ci:
            pyproject = product_workspace / "test_app" / "pyproject.toml"
            pyproject.write_text(pyproject.read_text() + f"\n[tool.splent.ci]\n{ci}\n")
        return _workflow(VALIDATE)["jobs"]

    def test_validate_is_untouched_and_comes_first(self, product_workspace):
        jobs = self._jobs(product_workspace)
        assert list(jobs) == ["validate", "lint", "test"]
        assert [s.get("run") for s in jobs["validate"]["steps"] if "run" in s][:4] == [
            'pip install --quiet --upgrade "splent_cli[uvl]" splent_framework',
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
            "splent feature:test",
        ]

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

    def test_tests_false_leaves_the_job_out(self, product_workspace):
        jobs = self._jobs(product_workspace, ci="tests = false")
        assert list(jobs) == ["validate", "lint"]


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
