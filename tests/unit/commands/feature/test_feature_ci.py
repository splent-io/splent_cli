"""The CI of a feature, on the host the feature lives on.

A feature had no CI: whoever forked one had to ask a product to run its
tests. The file runs them in a neutral app, with no product.
"""

import subprocess

import pytest
import yaml
from click.testing import CliRunner

from splent_cli.commands.feature import (
    feature_create,
    feature_drift,
    feature_sync_template,
)
from splent_cli.commands.feature import feature_test, feature_unlock
from splent_cli.utils.feature_ci import ci_file

NAME = "splent_feature_notes"
FILES = {
    "https://git.splent.io": ".forgejo/workflows/splent-feature.yml",
    "https://github.com": ".github/workflows/splent-feature.yml",
    "https://gitlab.com": ".gitlab/ci/splent.yml",
}


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")
    monkeypatch.delenv("SPLENT_APP", raising=False)
    return tmp_path


def _feature(ws, origin=None, compose=""):
    root = ws / NAME
    (root / "src" / "splent_io" / NAME).mkdir(parents=True)
    (root / "docker").mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{NAME}"\n\n[tool.splent.contract]\n'
    )
    if compose:
        (root / "docker" / "docker-compose.dev.yml").write_text(compose)
    if origin:
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(
            ["git", "-C", str(root), "remote", "add", "origin"]
            + [f"{origin}/my-team/{NAME}.git"],
            check=True,
        )
    return root


def _job(root):
    wf = yaml.safe_load(ci_file(root, NAME).text)
    if "jobs" not in wf:
        job = wf["splent-feature"]
        return job, job["variables"], "\n".join(job["script"])
    job = wf["jobs"]["test"]
    return job, job["env"], "\n".join(s.get("run", "") for s in job["steps"])


def _sync(*args):
    return CliRunner().invoke(
        feature_sync_template.feature_sync_template, [NAME, "--yes", *args]
    )


@pytest.mark.parametrize("origin", FILES)
def test_it_is_the_one_of_the_host_and_asks_for_no_product(ws, origin):
    root = _feature(ws, origin)
    assert ci_file(root, NAME).rel == FILES[origin]

    _, env, script = _job(root)

    assert f"splent feature:test {NAME} --neutral" in script
    assert "splent lint --target features" in script
    assert '"splent_framework[dev]"' in script and "--overrides" in script
    assert "SPLENT_APP" not in env
    assert env["SPLENT_CONTAINER"] == "product"
    assert env["GITHUB_TOKEN"] == "" and env["SPLENT_FORGE_TOKEN"] == ""


@pytest.mark.parametrize("origin", FILES)
def test_the_servers_of_the_feature_run_under_their_names(ws, origin):
    root = _feature(
        ws, origin, "services:\n  notes_redis:\n    image: redis:7.4-alpine\n"
    )
    job, _, script = _job(root)
    services = job["services"]
    names = (
        {s["alias"] for s in services} if isinstance(services, list) else set(services)
    )
    assert names == {"db", "notes_redis"}
    assert ("name_server notes_redis" in script) == ("github" in origin)


def test_a_server_the_ci_does_not_know_is_said_and_can_be_declared(ws):
    compose = "services:\n  broker:\n    image: rabbitmq:4\n"
    root = _feature(ws, compose=compose)
    file = ci_file(root, NAME)
    assert "broker" in file.messages[0]
    assert "# The tests run without a server" in file.text
    assert set(_job(root)[0]["services"]) == {"db"}

    (root / "pyproject.toml").write_text(
        '[tool.splent.ci.services.broker]\nimage = "rabbitmq:4"\n'
    )
    assert ci_file(root, NAME).messages == ()
    assert set(_job(root)[0]["services"]) == {"db", "broker"}


def test_sync_template_writes_it_without_a_product(ws):
    root = _feature(ws, "https://gitlab.com")
    result = _sync("--ci")
    assert result.exit_code == 0, result.output
    assert (root / FILES["https://gitlab.com"]).is_file()
    assert "splent.yml" in (root / ".gitlab-ci.yml").read_text()
    # --ci is that file alone.
    assert not (root / "MANIFEST.in").exists()


def test_drift_says_it_is_missing(ws, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "my_app")
    _feature(ws)
    result = CliRunner().invoke(feature_drift.feature_drift, [NAME])
    assert "splent-feature.yml" in result.output and "missing" in result.output


def test_sync_template_leaves_an_edited_one_alone(ws):
    root = _feature(ws)
    assert _sync().exit_code == 0
    path = root / FILES["https://git.splent.io"]
    written = path.read_text()
    path.write_text(written + "# mine\n")

    result = _sync()
    assert "has changes of yours" in result.output
    assert path.read_text().endswith("# mine\n")

    assert _sync("--ci").exit_code == 0
    assert path.read_text() == written


def test_unlocking_a_fork_says_it_has_no_ci_of_its_host(ws, capsys):
    root = _feature(ws, "https://github.com")
    feature_unlock._say_it_has_no_ci(str(root), NAME)
    said = capsys.readouterr().out
    assert ".github/workflows/splent-feature.yml" in said
    assert "splent feature:sync-template notes --ci" in said

    _sync("--ci")
    feature_unlock._say_it_has_no_ci(str(root), NAME)
    assert capsys.readouterr().out == ""


def test_feature_create_writes_it(ws):
    result = CliRunner().invoke(
        feature_create.make_feature, [f"splent-io/{NAME}", "--no-git"]
    )
    assert result.exit_code == 0, result.output
    path = ws / NAME / FILES["https://git.splent.io"]
    assert path.read_text() == ci_file(ws / NAME, NAME).text


def test_a_job_without_a_product_tests_the_feature_in_a_neutral_app(ws, monkeypatch):
    monkeypatch.setenv("SPLENT_CONTAINER", "product")
    assert feature_test.declaring_product(NAME) is None


def test_the_cli_container_still_asks_for_a_product(ws, monkeypatch):
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    with pytest.raises(SystemExit):
        feature_test.declaring_product(NAME)
