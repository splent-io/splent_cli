"""The forge workflows follow the product's features.

product:create wrote splent-validate.yml for a product with no features, so
its test job had MariaDB alone, and nothing wrote it again: a product made
the normal way (create, configure, resolve, derive) kept a test job that was
red once its features needed redis or elasticsearch. Now every command that
changes the selection or the pins writes again each workflow whose rendering
it changed, as product:sync-template --ci would, when the file is the one
SPLENT wrote and nobody edited since. Its first line records that, with the
sha256 of the rest of it.
"""

import os
from unittest.mock import patch

import click
import pytest
import tomli_w
import yaml
from click.testing import CliRunner

from splent_cli.commands.feature.feature_add import feature_add
from splent_cli.commands.product.product_resolve import product_sync
from splent_cli.commands.product.product_sync_template import product_sync_template
from splent_cli.utils.template_drift import GENERATED_MARK, generated_untouched

VALIDATE = os.path.join(".forgejo", "workflows", "splent-validate.yml")
UPGRADE = os.path.join(".forgejo", "workflows", "splent-upgrade.yml")

REDIS_COMPOSE = """services:
  splent_feature_redis:
    image: redis:7.4
"""
REDIS_ENV = "REDIS_URL=redis://splent_feature_redis:6379\n"
LDAP_COMPOSE = """services:
  ldap:
    image: osixia/openldap:1.5.0
"""


@pytest.fixture(autouse=True)
def _on_the_forge(monkeypatch):
    """These are about the workflows of git.splent.io."""
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _redis_feature(root, name="splent_feature_redis"):
    """A feature whose development compose file runs redis."""
    (root / name / "docker").mkdir(parents=True)
    (root / name / "docker" / "docker-compose.yml").write_text(REDIS_COMPOSE)
    (root / name / "docker" / ".env.example").write_text(REDIS_ENV)
    (root / name / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    return root / name


def _ldap_feature(root, name="splent_feature_ldap"):
    """A feature whose development compose file runs a server the CI does
    not know how to run."""
    (root / name / "docker").mkdir(parents=True)
    (root / name / "docker" / "docker-compose.yml").write_text(LDAP_COMPOSE)
    (root / name / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    return root / name


def _pyproject(product_dir, features=()):
    with open(product_dir / "pyproject.toml", "wb") as f:
        tomli_w.dump(
            {
                "project": {"name": product_dir.name, "version": "1.0.0"},
                "tool": {"splent": {"features": list(features)}},
            },
            f,
        )


def _test_job(product_dir):
    workflow = yaml.safe_load((product_dir / VALIDATE).read_text())
    return workflow["jobs"].get("test")


def _write_workflows(product, runner):
    result = runner.invoke(product_sync_template, [product, "--ci", "--yes"])
    assert result.exit_code == 0, result.output + result.stderr


# ── product:create ───────────────────────────────────────────────────


@pytest.fixture
def created(workspace, monkeypatch, runner):
    """A product made by product:create, selected."""
    from splent_cli.commands.product.product_create import make_product
    from tests.conftest import make_spl_working_copy

    make_spl_working_copy(workspace, "demo_spl", "features\n  Root\n")
    result = runner.invoke(make_product, ["newprod", "--spl", "demo_spl"])
    assert result.exit_code == 0, result.output + result.stderr
    monkeypatch.setenv("SPLENT_APP", "newprod")
    return workspace / "newprod"


class TestCreate:
    def test_its_workflows_say_splent_wrote_them(self, created, runner):
        for rel in (VALIDATE, UPGRADE):
            text = (created / rel).read_text()
            assert text.startswith(GENERATED_MARK)
            assert generated_untouched(text) is True
        # And they are what product:sync-template --ci writes.
        result = runner.invoke(product_sync_template, ["newprod", "--ci", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert "already up to date" in result.output

    def test_a_feature_added_later_brings_its_server(self, created, workspace, runner):
        _redis_feature(workspace)
        assert list(_test_job(created)["services"]) == ["db"]

        with patch("splent_cli.commands.feature.feature_add.hot_reinstall"):
            result = runner.invoke(feature_add, ["splent-io/splent_feature_redis"])

        assert result.exit_code == 0, result.output + result.stderr
        test = _test_job(created)
        assert list(test["services"]) == ["db", "splent_feature_redis"]
        assert test["env"]["REDIS_URL"] == "redis://splent_feature_redis:6379"
        assert (
            "Updated .forgejo/workflows/splent-validate.yml for the product's "
            "features." in result.output
        )
        assert generated_untouched((created / VALIDATE).read_text()) is True


# ── product:configure ────────────────────────────────────────────────


class TestConfigure:
    """The configurator with its walk and Flamapy mocked, as in
    test_product_configure_atomic.py, selecting a feature whose compose
    file runs redis."""

    PYPI = "splent_feature_redis (1.2.3)\nAvailable versions: 1.2.3\n"

    @pytest.fixture
    def configure(self, product_workspace, monkeypatch, runner):
        from unittest.mock import MagicMock

        from splent_cli.commands.product.product_configure import (
            SPLFeature,
            SPLModel,
            product_configure,
        )
        from tests.conftest import make_spl_working_copy
        from tests.unit.commands.product.test_product_configure_atomic import (
            _patch_flow,
        )

        ws = product_workspace
        product = ws / "test_app"
        with open(product / "pyproject.toml", "wb") as f:
            tomli_w.dump(
                {
                    "project": {"name": "test_app", "version": "0.1.0"},
                    "tool": {"splent": {"spl": "MySpl", "features": []}},
                },
                f,
            )
        make_spl_working_copy(ws, "MySpl", "features\n\tMyProduct\n")
        _write_workflows("test_app", runner)

        model = SPLModel(root_name="MyProduct", uvl_path="/fake/MySpl.uvl")
        model.features = {
            "MyProduct": SPLFeature(name="MyProduct", package=""),
            "Redis": SPLFeature(
                name="Redis",
                org="splent-io",
                package="splent_feature_redis",
                parent="MyProduct",
            ),
        }
        # The latest release on PyPI, for a feature the cache does not hold.
        pip_run = MagicMock(return_value=MagicMock(returncode=0, stdout=self.PYPI))
        _patch_flow(monkeypatch, model, selected={"Redis"}, pip_run=pip_run)
        import splent_cli.commands.uvl.uvl_utils as uvl_utils

        monkeypatch.setattr(
            uvl_utils,
            "list_all_features_from_uvl",
            lambda path: (["Redis"], "MyProduct"),
        )

        def run():
            return runner.invoke(product_configure, input="y\n")

        return ws, product, run

    def test_it_writes_the_servers_of_the_selection(self, configure):
        ws, product, run = configure
        _redis_feature(
            ws / ".splent_cache" / "features" / "splent_io",
            "splent_feature_redis@v1.2.3",
        )

        result = run()

        assert result.exit_code == 0, result.output + result.stderr
        test = _test_job(product)
        assert list(test["services"]) == ["db", "splent_feature_redis"]
        assert test["env"]["REDIS_URL"] == "redis://splent_feature_redis:6379"
        assert "Updated .forgejo/workflows/splent-validate.yml" in result.output

    def test_a_release_not_fetched_yet_waits_for_resolve(self, configure):
        """Tutorial 1: configure pins releases that product:resolve fetches."""
        ws, product, run = configure
        before = (product / VALIDATE).read_text()

        result = run()

        assert result.exit_code == 0, result.output + result.stderr
        assert (
            "splent-io/splent_feature_redis@v1.2.3"
            in (product / "pyproject.toml").read_text()
        )
        assert (product / VALIDATE).read_text() == before
        assert (
            ".forgejo/workflows/splent-validate.yml is updated once splent "
            "product:resolve fetches splent_feature_redis." in result.output
        )


# ── product:resolve ──────────────────────────────────────────────────


def _cloning_redis(ws):
    """feature:clone as product:resolve invokes it, writing the release."""

    @click.command("feature:clone")
    @click.argument("full_name")
    def fake_clone(full_name):
        name_ver = full_name.split("/", 1)[1]
        _redis_feature(ws / ".splent_cache" / "features" / "splent_io", name_ver)

    return fake_clone


class TestResolve:
    def test_it_writes_the_workflow_once_the_features_are_here(
        self, product_workspace, runner
    ):
        ws = product_workspace
        product = ws / "test_app"
        _pyproject(product)
        _write_workflows("test_app", runner)
        # product:configure pinned a release product:resolve has not fetched.
        _pyproject(product, ["splent-io/splent_feature_redis@v1.0.0"])

        with patch(
            "splent_cli.commands.product.product_resolve.feature_clone",
            _cloning_redis(ws),
        ):
            result = runner.invoke(product_sync, [])

        assert result.exit_code == 0, result.output + result.stderr
        test = _test_job(product)
        assert list(test["services"]) == ["db", "splent_feature_redis"]
        assert "Updated .forgejo/workflows/splent-validate.yml" in result.output

    def test_product_derive_writes_it_once(self, product_workspace, runner):
        """derive runs product:resolve, which keeps the workflows in step;
        derive itself then finds nothing left to do."""
        ws = product_workspace
        product = ws / "test_app"
        _pyproject(product)
        _write_workflows("test_app", runner)
        _pyproject(product, ["splent-io/splent_feature_redis@v1.0.0"])

        from splent_cli.utils.ci_workflow import keeps_ci_workflows

        @click.command("product:derive")
        @click.pass_context
        @keeps_ci_workflows
        def derive(ctx):
            ctx.invoke(product_sync, force=False, mode="dev", strict=True)

        with patch(
            "splent_cli.commands.product.product_resolve.feature_clone",
            _cloning_redis(ws),
        ):
            result = runner.invoke(derive, [])

        assert result.exit_code == 0, result.output + result.stderr
        assert result.output.count("Updated .forgejo/workflows") == 1
        assert list(_test_job(product)["services"]) == ["db", "splent_feature_redis"]


# ── A file SPLENT did not write as it is ─────────────────────────────


class TestAFileSomebodyEdited:
    @pytest.fixture
    def product(self, product_workspace, runner):
        ws = product_workspace
        product = ws / "test_app"
        _pyproject(product)
        _write_workflows("test_app", runner)
        _redis_feature(ws)
        return product

    def _add_redis(self, runner):
        with patch("splent_cli.commands.feature.feature_add.hot_reinstall"):
            return runner.invoke(feature_add, ["splent-io/splent_feature_redis"])

    def test_an_edited_workflow_is_left_alone_with_a_warning(self, product, runner):
        path = product / VALIDATE
        edited = path.read_text().replace(
            "name: SPLENT validate", "name: SPLENT validate (ours)"
        )
        path.write_text(edited)

        result = self._add_redis(runner)

        assert result.exit_code == 0, result.output + result.stderr
        assert path.read_text() == edited
        assert (
            ".forgejo/workflows/splent-validate.yml was edited by hand, so it is "
            "left as it is. splent product:drift test_app -v shows what SPLENT "
            "would write." in result.output
        )
        assert "Updated" not in result.output

    def test_one_without_the_mark_is_left_alone_too(self, product, runner):
        path = product / VALIDATE
        legacy = path.read_text().split("\n", 1)[1]
        path.write_text(legacy)

        result = self._add_redis(runner)

        assert path.read_text() == legacy
        assert "was written by an older CLI or by hand" in result.output
        assert "splent product:sync-template test_app --ci rewrites it" in (
            result.output
        )

    def test_no_warning_when_the_command_changes_nothing_in_it(
        self, product, product_workspace, runner
    ):
        path = product / VALIDATE
        path.write_text(path.read_text() + "# ours\n")
        (product_workspace / "splent_feature_notes").mkdir()

        with patch("splent_cli.commands.feature.feature_add.hot_reinstall"):
            result = runner.invoke(feature_add, ["splent-io/splent_feature_notes"])

        assert result.exit_code == 0, result.output + result.stderr
        assert "left as it is" not in result.output

    def test_each_file_is_judged_by_its_own_mark(self, product, runner):
        upgrade = product / UPGRADE
        edited = upgrade.read_text() + "# ours\n"
        upgrade.write_text(edited)

        result = self._add_redis(runner)

        assert upgrade.read_text() == edited
        assert list(_test_job(product)["services"]) == ["db", "splent_feature_redis"]
        # The upgrade workflow does not depend on the features, so the
        # command changed nothing there and says nothing about it.
        assert "splent-upgrade.yml" not in result.output


class TestACommandThatChangesNothingThere:
    def test_writes_nothing_even_when_the_templates_moved_on(
        self, product_workspace, runner
    ):
        """A dry run, or a feature without servers, must not rewrite a
        workflow an older CLI generated: that is product:sync-template's
        job, after a CLI upgrade."""
        from splent_cli.utils.template_drift import stamp_generated

        ws = product_workspace
        product = ws / "test_app"
        _pyproject(product)
        _write_workflows("test_app", runner)
        older = stamp_generated(
            (product / VALIDATE)
            .read_text()
            .split("\n", 1)[1]
            .replace("name: SPLENT validate", "name: SPLENT validation")
        )
        (product / VALIDATE).write_text(older)
        (ws / "splent_feature_notes").mkdir()

        with patch("splent_cli.commands.feature.feature_add.hot_reinstall"):
            result = runner.invoke(feature_add, ["splent-io/splent_feature_notes"])

        assert result.exit_code == 0, result.output + result.stderr
        assert (product / VALIDATE).read_text() == older
        assert "Updated" not in result.output


# ── A server the CI cannot run ───────────────────────────────────────


class TestAServerTheCICannotRun:
    def test_the_reason_and_the_advice_follow_the_updated_line(
        self, created, workspace, runner
    ):
        """It said only "Updated", and the test job was gone without a
        word on why or how to put it back."""
        from splent_cli.utils.template_drift import product_ctx

        _ldap_feature(workspace)

        with patch("splent_cli.commands.feature.feature_add.hot_reinstall"):
            result = runner.invoke(feature_add, ["splent-io/splent_feature_ldap"])

        assert result.exit_code == 0, result.output + result.stderr
        assert _test_job(created) is None
        lines = [line.strip() for line in result.output.splitlines()]
        updated = lines.index(
            "Updated .forgejo/workflows/splent-validate.yml for the product's features."
        )
        messages = product_ctx("newprod")["ci_messages"]
        assert lines[updated + 1 : updated + 1 + len(messages)] == messages
        assert messages == [
            "The test job is left out of splent-validate.yml. splent_feature_ldap "
            "runs ldap (image osixia/openldap:1.5.0), a service the CI does not "
            "know how to run.",
            "To run the tests anyway, set tests = true under [tool.splent.ci].",
            "If they need ldap, add [tool.splent.ci.services.ldap] with "
            'image = "osixia/openldap:1.5.0".',
        ]
        # The lines product:sync-template --ci prints.
        sync = runner.invoke(product_sync_template, ["newprod", "--ci", "--dry-run"])
        assert all(line in sync.output for line in messages)


# ── One command that runs another ────────────────────────────────────


class TestSaidOnce:
    def test_derive_warns_about_an_edited_workflow_once(
        self, product_workspace, runner
    ):
        """product:resolve warned inside product:derive, and derive warned
        again about the same file."""
        from splent_cli.utils.ci_workflow import keeps_ci_workflows

        ws = product_workspace
        product = ws / "test_app"
        _pyproject(product)
        _write_workflows("test_app", runner)
        path = product / VALIDATE
        edited = path.read_text() + "# ours\n"
        path.write_text(edited)
        _pyproject(product, ["splent-io/splent_feature_redis@v1.0.0"])

        @click.command("product:derive")
        @click.pass_context
        @keeps_ci_workflows
        def derive(ctx):
            ctx.invoke(product_sync, force=False, mode="dev", strict=True)

        with patch(
            "splent_cli.commands.product.product_resolve.feature_clone",
            _cloning_redis(ws),
        ):
            result = runner.invoke(derive, [])

        assert result.exit_code == 0, result.output + result.stderr
        assert path.read_text() == edited
        assert result.output.count("was edited by hand") == 1


def _child_process(seen):
    """feature:install's run(), with feature:add in a process of its own
    as `splent feature:add` is, its output captured."""
    import subprocess
    import sys
    from pathlib import Path

    import splent_cli

    src = str(Path(splent_cli.__file__).resolve().parents[1])
    bootstrap = (
        "import sys\n"
        "from unittest.mock import patch\n"
        "from splent_cli.commands.feature.feature_add import feature_add\n"
        "with patch('splent_cli.commands.feature.feature_add.hot_reinstall'):\n"
        "    feature_add.main(sys.argv[1:], prog_name='splent feature:add')\n"
    )

    def run(cmd, check=False, capture=False, cwd=None, **kwargs):
        if list(cmd[:2]) != ["splent", "feature:add"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        child = subprocess.run(
            [sys.executable, "-c", bootstrap, *cmd[2:]],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": src},
        )
        seen.append(child)
        return child

    return run


class TestFeatureInstall:
    def test_it_says_what_feature_add_wrote_in_its_own_process(
        self, product_workspace, runner
    ):
        """feature:install runs feature:add with its output captured, so
        the Updated line was lost."""
        from splent_cli.commands.feature.feature_install import feature_install

        ws = product_workspace
        product = ws / "test_app"
        _pyproject(product)
        _write_workflows("test_app", runner)
        _redis_feature(ws)
        children = []

        with (
            patch(
                "splent_cli.commands.feature.feature_install.run",
                _child_process(children),
            ),
            patch("splent_cli.commands.feature.feature_install.require_docker"),
            patch("splent_cli.services.compose.ensure_network"),
        ):
            result = runner.invoke(
                feature_install, ["splent-io/splent_feature_redis", "--editable"]
            )

        assert result.exit_code == 0, result.output + result.stderr
        [child] = children
        assert child.returncode == 0, child.stdout + child.stderr
        # feature:add wrote the workflow in its process, and left the line
        # to feature:install.
        assert list(_test_job(product)["services"]) == ["db", "splent_feature_redis"]
        assert "Updated" not in child.stdout
        assert (
            result.output.count(
                "Updated .forgejo/workflows/splent-validate.yml for the product's "
                "features."
            )
            == 1
        )


# ── An editable feature that is not at the workspace root ────────────


class TestAnEditableFeatureNotClonedYet:
    def test_it_says_what_clones_it_and_that_command_writes_it(
        self, product_workspace, runner
    ):
        """product:resolve only links an editable feature, so waiting for
        one meant waiting for ever."""
        from splent_cli.commands.feature.feature_install import feature_install
        from splent_cli.utils.ci_workflow import keeps_ci_workflows

        ws = product_workspace
        product = ws / "test_app"
        _pyproject(product)
        _write_workflows("test_app", runner)
        before = (product / VALIDATE).read_text()

        @click.command("feature:declare")
        @keeps_ci_workflows
        def declare():
            _pyproject(product, ["splent-io/splent_feature_redis"])

        result = runner.invoke(declare, [])

        assert result.exit_code == 0, result.output + result.stderr
        assert (product / VALIDATE).read_text() == before
        assert (
            ".forgejo/workflows/splent-validate.yml is updated once splent "
            "feature:install splent-io/splent_feature_redis --editable clones "
            "splent_feature_redis at the workspace root." in result.output
        )
        assert "product:resolve" not in result.output

        def clone(namespace, name, dest, ref=None, **kw):
            from splent_cli.utils.git_url import CLONE_SUCCESS

            _redis_feature(ws, name)
            return CLONE_SUCCESS, "ssh", ""

        with (
            patch(
                "splent_cli.services.registry.latest_semver_tag",
                return_value="v1.0.0",
            ),
            patch("splent_cli.utils.git_url.clone", clone),
            patch(
                "splent_cli.commands.feature.feature_unlock.ensure_git_main",
            ),
            patch(
                "splent_cli.commands.feature.feature_install.run",
                _child_process([]),
            ),
            patch("splent_cli.commands.feature.feature_install.require_docker"),
            patch("splent_cli.services.compose.ensure_network"),
        ):
            result = runner.invoke(
                feature_install, ["splent-io/splent_feature_redis", "--editable"]
            )

        assert result.exit_code == 0, result.output + result.stderr
        assert list(_test_job(product)["services"]) == ["db", "splent_feature_redis"]
        assert "Updated .forgejo/workflows/splent-validate.yml" in result.output
