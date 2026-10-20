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
