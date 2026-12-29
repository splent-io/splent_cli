"""A product is checked by the CI of the host it lives on.

Every product got Forgejo's workflows, so one on GitHub or GitLab had files
nobody ran there, and its authors saw neither green nor red.
"""

import re
import subprocess

import pytest
import yaml
from click.testing import CliRunner

from splent_cli.commands.product.product_drift import product_drift
from splent_cli.commands.product.product_sync_template import product_sync_template
from splent_cli.commands.spl import spl_ci
from splent_cli.services import context, spl_store
from splent_cli.utils import ci_workflow
from splent_cli.utils.template_drift import generated_untouched

FORGEJO = "https://git.splent.io/acme/test_app.git"
GITHUB = "git@github.com:my-team/test_app.git"
GITLAB = "https://gitlab.com/my-team/test_app.git"
GITLAB_FILE = ".gitlab/ci/splent.yml"

CHECKS = [
    "splent product:resolve --prod --strict",
    "splent product:validate",
    "splent product:build --no-image",
    "splent check:images --strict",
    "splent product:frontend-audit",
    "splent product:resolve --dev --strict",
    "splent check:vendor",
    "splent lint --target app",
    "splent feature:pip-install",
    "splent db:upgrade",
    "splent product:test",
]


@pytest.fixture
def product(product_workspace, monkeypatch):
    for name in ("SPLENT_FORGE_HOST", "SPLENT_FORGE_KIND", "SPLENT_FORGE_API"):
        monkeypatch.delenv(name, raising=False)
    path = product_workspace / "test_app"
    path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[tool.splent]\nfeatures = []\n"
    )
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path


def _lives_on(path, url):
    subprocess.run(["git", "remote", "add", "origin", url], cwd=path, check=True)


def _sync(*args):
    result = CliRunner().invoke(product_sync_template, ["--ci", "--yes", *args])
    assert result.exit_code == 0, result.output
    return result.output


def _written(path):
    return sorted(
        str(p.relative_to(path).as_posix())
        for folder in (".forgejo", ".github", ".gitlab")
        for p in (path / folder).rglob("*.yml")
    )


@pytest.mark.parametrize(
    ("origin", "files"),
    [
        (
            None,
            [
                ".forgejo/workflows/splent-upgrade.yml",
                ".forgejo/workflows/splent-validate.yml",
            ],
        ),
        (
            FORGEJO,
            [
                ".forgejo/workflows/splent-upgrade.yml",
                ".forgejo/workflows/splent-validate.yml",
            ],
        ),
        (
            GITHUB,
            [
                ".github/workflows/splent-upgrade.yml",
                ".github/workflows/splent-validate.yml",
            ],
        ),
        (GITLAB, [GITLAB_FILE]),
    ],
)
def test_the_files_are_the_ones_the_host_reads(product, origin, files):
    if origin:
        _lives_on(product, origin)

    _sync()

    assert _written(product) == files
    for name in files:
        text = (product / name).read_text()
        assert generated_untouched(text) is True
        yaml.safe_load(text)
    assert "up to date" in _sync()
    assert CliRunner().invoke(product_drift, ["--check"]).exit_code in (0, 1)
    assert ci_workflow.snapshot("test_app").files.keys() == set(files)


@pytest.mark.parametrize("origin", [FORGEJO, GITHUB, GITLAB])
def test_the_checks_are_the_same_everywhere(product, origin):
    _lives_on(product, origin)
    _sync()

    text = "".join((product / name).read_text() for name in _written(product))

    for check in CHECKS:
        assert check in text, check


def test_the_workspace_default_does_not_decide(product, monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")
    _lives_on(product, FORGEJO)

    _sync()

    assert _written(product)[0].startswith(".forgejo/")


class TestGitHub:
    @pytest.fixture
    def validate(self, product):
        _lives_on(product, GITHUB)
        _sync()
        return product / ".github/workflows/splent-validate.yml"

    def test_nothing_in_it_belongs_to_another_host(self, validate):
        for path in validate.parent.iterdir():
            text = path.read_text()
            for uses in re.findall(r"uses: (\S+)", text):
                assert re.fullmatch(r"[\w-]+/[\w-]+@v\d+", uses)
            assert "/api/v1" not in text

    def test_its_token_only_goes_to_github(self, validate):
        for job in ("validate", "test"):
            env = yaml.safe_load(validate.read_text())["jobs"][job]["env"]
            # GITHUB_TOKEN is also the fallback of the default forge.
            assert env["GITHUB_TOKEN"] == ""
            assert env["SPLENT_TOKEN_github_com"] == "${{ secrets.GITHUB_TOKEN }}"

    def test_the_servers_answer_by_their_names(self, validate):
        steps = yaml.safe_load(validate.read_text())["jobs"]["test"]["steps"]
        run = next(s["run"] for s in steps if "names" in s.get("name", ""))
        assert 'name_server db "${{ job.services.db.id }}"' in run
        assert "/etc/hosts" in run

    def test_the_proposal_is_opened_on_github(self, validate):
        upgrade = yaml.safe_load((validate.parent / "splent-upgrade.yml").read_text())
        assert upgrade["permissions"]["pull-requests"] == "write"
        run = upgrade["jobs"]["upgrade"]["steps"][-1]["run"]
        assert "https://api.github.com/repos/${GITHUB_REPOSITORY}/pulls" in run
        assert "@github.com/${GITHUB_REPOSITORY}.git" in run
        assert "git.splent.io" not in run


class TestGitLab:
    def test_gitlab_starts_there(self, product):
        _lives_on(product, GITLAB)

        output = _sync()

        assert ".gitlab-ci.yml runs" in output
        root = yaml.safe_load((product / ".gitlab-ci.yml").read_text())
        assert root == {"include": [{"local": GITLAB_FILE}]}

    def test_a_file_of_the_products_own_is_kept(self, product):
        _lives_on(product, GITLAB)
        root = product / ".gitlab-ci.yml"
        root.write_text("pages:\n  script: [make]\n")

        output = _sync()

        assert root.read_text() == "pages:\n  script: [make]\n"
        assert "is yours and does not run" in output

    def test_what_it_defines_stays_out_of_the_products_own_jobs(self, product):
        _lives_on(product, GITLAB)
        _sync()

        jobs = yaml.safe_load((product / GITLAB_FILE).read_text())

        assert set(jobs) == {
            ".splent",
            "splent-validate",
            "splent-lint",
            "splent-test",
            "splent-upgrade",
        }

    def test_the_proposal_of_a_fork_stays_in_the_fork(self, product):
        _lives_on(product, GITLAB)
        _sync()

        text = (product / GITLAB_FILE).read_text()

        assert 'merge_request.target_project="$CI_PROJECT_PATH"' in text

    def test_the_scripts_are_valid_shell(self, product):
        _lives_on(product, GITLAB)
        _sync()

        for name, job in yaml.safe_load((product / GITLAB_FILE).read_text()).items():
            script = "\n".join(job.get("before_script", []) + job.get("script", []))
            checked = subprocess.run(
                ["bash", "-n"], input=script, text=True, capture_output=True
            )
            assert checked.returncode == 0, (name, checked.stderr)


class TestLine:
    @pytest.fixture
    def line(self, tmp_path, monkeypatch):
        monkeypatch.setattr(context, "workspace", lambda: tmp_path)
        folder = tmp_path / spl_store.working_copy_dirname("shop_spl")
        folder.mkdir()
        (folder / "metadata.toml").write_text('[spl]\nname = "shop_spl"\n')
        subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
        return folder

    def test_on_github(self, line):
        _lives_on(line, "https://github.com/my-team/shop_spl.git")

        result = CliRunner().invoke(spl_ci.spl_ci, ["shop_spl"])

        assert result.exit_code == 0, result.output
        text = (line / ".github/workflows/splent-line.yml").read_text()
        # Its machines give their jobs Docker.
        assert yaml.safe_load(text)["jobs"]["line"]["runs-on"] == "ubuntu-latest"
        assert "https://api.github.com/repos" in text
        assert "uses: splent-io/splent_ci_alert@v1" in text

    def test_on_gitlab_it_says_so(self, line):
        _lives_on(line, "https://gitlab.com/my-team/shop_spl.git")

        result = CliRunner().invoke(spl_ci.spl_ci, ["shop_spl"])

        assert result.exit_code == 1
        assert "gitlab.com" in result.output
        assert not (line / ".gitlab").exists()
