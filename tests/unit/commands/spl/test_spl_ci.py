"""spl:ci, the workflow that tests a line and releases it."""

import io
import json
import os
import subprocess

import pytest
import yaml
from click.testing import CliRunner

from splent_cli.commands.spl import spl_ci as command
from splent_cli.services import context, spl_store
from splent_cli.utils.template_drift import generated_untouched


@pytest.fixture(autouse=True)
def _on_the_forge(monkeypatch):
    """These are about the workflows of git.splent.io."""
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")


@pytest.fixture
def line(tmp_path, monkeypatch):
    monkeypatch.setattr(context, "workspace", lambda: tmp_path)
    folder = tmp_path / spl_store.working_copy_dirname("shop_spl")
    folder.mkdir()
    (folder / "metadata.toml").write_text('[spl]\nname = "shop_spl"\n')
    (folder / "shop_spl.uvl").write_text("features\n\tshop_spl\n")
    return folder / ".forgejo/workflows/splent-line.yml"


def _run(*args):
    return CliRunner().invoke(command.spl_ci, ["shop_spl", *args])


def _step(path, job, name):
    steps = yaml.safe_load(path.read_text())["jobs"][job]["steps"]
    return next(s for s in steps if s.get("name") == name)


def test_it_writes_a_workflow_that_says_nobody_edited_it(line):
    result = _run("--runner", "docker", "-j", "3")
    assert result.exit_code == 0, result.output
    text = line.read_text()
    assert generated_untouched(text) is True
    jobs = yaml.safe_load(text)["jobs"]
    assert jobs["line"]["runs-on"] == "docker"
    assert "--jobs 3" in _step(line, "line", "Test the model")["run"]
    assert jobs["line"]["steps"][0]["with"]["path"] == line.parents[2].name


def test_the_line_is_released_once_a_week_unless_told(line):
    _run()
    assert '- cron: "37 5 * * 1"' in line.read_text()
    _run("--schedule", "0 4 * * *")
    assert '- cron: "0 4 * * *"' in line.read_text()


def test_the_same_again_changes_nothing_and_an_edit_is_kept(line):
    _run()
    assert "up to date" in _run().output
    assert _run("-j", "4").exit_code == 0
    line.write_text(line.read_text() + "# mine\n")
    result = _run()
    assert result.exit_code == 1 and "changes of yours" in result.output
    assert line.read_text().endswith("# mine\n")
    assert _run("--force").exit_code == 0
    assert "# mine" not in line.read_text()


@pytest.mark.parametrize("owner", ["ana", None])
def test_the_pull_request_is_for_the_owner_of_the_line(line, tmp_path, owner):
    """The script of the step, with the forge replaced."""
    _run()
    script = _step(line, "line", "Open a pull request")["run"]
    code = script.split("<<'PY'\n")[1].split("\nPY")[0]
    said = []

    class Answer:
        def __init__(self, request):
            said.append((request.method, json.loads(request.data or b"null")))

        def __enter__(self):
            return io.BytesIO(b"[]")

        def __exit__(self, *_):
            pass

    folder = line.parents[2]
    if owner:
        with (folder / "metadata.toml").open("a") as f:
            f.write(f'owner = "{owner}"\n')
    (tmp_path / "release.log").write_text("1/1  pass\n")
    env = dict(
        API="https://forge/api/v1/repos",
        GITHUB_REPOSITORY="acme/shop",
        FORGE_TOKEN="t",
        VERSION="1.1.0",
        BASE="main",
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(folder)
        patch.setattr("urllib.request.urlopen", Answer)
        for key, value in env.items():
            patch.setenv(key, value)
        exec(compile(code, "step", "exec"), {})
    method, data = said[-1]
    assert method == "POST" and data["title"] == "Release 1.1.0"
    assert "1/1  pass" in data["body"]
    assert data.get("assignees") == ([owner] if owner else None)


def test_without_the_line_it_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(context, "workspace", lambda: tmp_path)
    result = _run()
    assert result.exit_code == 1 and "no working copy of shop_spl" in result.output


def _on_gitlab(line, *args):
    """The jobs spl:ci writes for a line whose origin is on GitLab."""
    folder = line.parents[2]
    for command_ in (
        ["init", "-q"],
        ["remote", "add", "origin", "https://gitlab.com/my-team/shop.git"],
    ):
        subprocess.run(["git", "-C", str(folder), *command_], check=True)
    result = _run(*args)
    assert result.exit_code == 0, result.output
    path = folder / ".gitlab/ci/splent.yml"
    assert generated_untouched(path.read_text()) is True
    assert "splent.yml" in (folder / ".gitlab-ci.yml").read_text()
    return yaml.safe_load(path.read_text()), result.output


def test_on_gitlab_it_writes_the_jobs_of_gitlab(line):
    jobs, said = _on_gitlab(line, "-j", "3")
    assert not line.exists()
    assert "--jobs 3" in "\n".join(jobs["splent-line-test"]["script"])
    assert jobs["splent-line-release"]["rules"] == [
        {"if": '$CI_PIPELINE_SOURCE == "schedule"'}
    ]
    assert jobs[".splent-line"]["services"][0]["alias"] == "docker"
    # Any runner of the project, unless one is named.
    assert "tags" not in jobs[".splent-line"]
    assert "Add a schedule" in said and "SPLENT_CI_TOKEN" in said


def test_on_gitlab_a_runner_can_be_named(line):
    jobs, _ = _on_gitlab(line, "--runner", "lab")
    assert jobs[".splent-line"]["tags"] == ["lab"]


class TestTheTag:
    """The script of the tag job, on a repository of its own."""

    @pytest.fixture(params=["forge", "gitlab"])
    def repo(self, line, tmp_path, request):
        if request.param == "gitlab":
            jobs, _ = _on_gitlab(line)
            self.script = (
                "SPLENT_CI_TOKEN=t\n" + jobs["splent-line-tag"]["script"][0]
            ).replace(
                "https://oauth2:${SPLENT_CI_TOKEN}@${CI_SERVER_HOST}"
                "/${CI_PROJECT_PATH}.git",
                "origin",
            )
        else:
            _run()
            self.script = _step(line, "tag", "Tag the release")["run"]
        self.origin, self.clone = tmp_path / "origin.git", tmp_path / "clone"
        self._git(tmp_path, "init", "-q", "--bare", str(self.origin))
        self._git(tmp_path, "clone", "-q", str(self.origin), str(self.clone))
        self.release("1.0.0")
        return self

    def _git(self, where, *args):
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        return subprocess.run(
            ["git", *args], cwd=where, env=env, check=True, capture_output=True
        ).stdout.decode()

    def release(self, version, extra=""):
        (self.clone / "splent.line.toml").write_text(
            f'[line]\nname = "shop_spl"\nversion = "{version}"\n{extra}'
            '[features.auth]\nversion = "v3.0.0"\n'
        )
        self._git(self.clone, "add", "-A")
        self._git(self.clone, "commit", "-qm", "x")

    def run(self):
        return subprocess.run(
            ["bash", "-e", "-c", self.script],
            cwd=self.clone,
            capture_output=True,
            text=True,
        )

    def tags(self):
        return self._git(self.origin, "tag").split()

    def test_a_new_release_is_tagged_once(self, repo):
        assert repo.run().returncode == 0
        assert repo.tags() == ["v1.0.0"]
        assert repo.run().returncode == 0
        repo.release("1.1.0")
        assert repo.run().returncode == 0
        assert repo.tags() == ["v1.0.0", "v1.1.0"]

    def test_a_published_release_cannot_change(self, repo):
        repo.run()
        repo.release("1.0.0", 'date = "2027-01-01"\n')
        result = repo.run()
        assert result.returncode == 1
        assert "v1.0.0 is published already" in result.stdout
