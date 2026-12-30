"""One workspace, three hosts: a product whose features live on Forgejo,
GitHub and GitLab, with no host chosen for the workspace. Each feature comes
from its own, and each token goes to its own."""

import base64
import subprocess

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_resolve import product_sync
from splent_cli.services import remote

FEATURES = {
    "git.splent.io": ("splent-io", "splent_feature_auth"),
    "github.com": ("acme", "splent_feature_notes"),
    "gitlab.com": ("lab", "splent_feature_events"),
}


def _git(folder, *args):
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


@pytest.fixture
def product(workspace, tmp_path_factory, monkeypatch):
    hosts = tmp_path_factory.mktemp("hosts")
    config = "[user]\n\tname = A\n\temail = a@example.com\n"
    entries = []
    for host, (org, name) in FEATURES.items():
        repo = hosts / host / org / f"{name}.git"
        package = repo / "src" / org.replace("-", "_") / name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "HOST").write_text(host)
        (repo / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "1.0.0"\n'
        )
        _git(repo, "init", "-q")
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.name=A", "-c", "user.email=a@b.c", "commit", "-qm", "x")
        _git(repo, "tag", "v1.0.0")
        config += f'[url "{hosts}/{host}/"]\n\tinsteadOf = https://{host}/\n'
        prefix = "" if host == "git.splent.io" else f"{host}/"
        entries.append(f'"{prefix}{org}/{name}@v1.0.0"')
    (hosts / "gitconfig").write_text(config)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(hosts / "gitconfig"))
    monkeypatch.setenv("SPLENT_CLONE_TRANSPORT", "https")
    monkeypatch.delenv("SPLENT_FORGE_HOST")
    (workspace / "shop").mkdir()
    (workspace / "shop/pyproject.toml").write_text(
        '[project]\nname = "shop"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = [{', '.join(entries)}]\n"
    )
    monkeypatch.setenv("SPLENT_APP", "shop")
    return workspace


def test_each_feature_comes_from_its_host(product):
    result = CliRunner().invoke(product_sync, ["--dev"])

    assert result.exit_code == 0, result.output
    cache = product / ".splent_cache/features"
    for host, (org, name) in FEATURES.items():
        package = org.replace("-", "_")
        found = cache / package / f"{name}@v1.0.0/src" / package / name / "HOST"
        assert found.read_text() == host


def test_each_token_goes_to_its_host(product, monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "of-splent")
    monkeypatch.setenv("GITHUB_TOKEN", "of-github")
    monkeypatch.setenv("GITLAB_TOKEN", "of-gitlab")

    env = remote.git_env({})

    sent = {
        env[f"GIT_CONFIG_KEY_{i}"]: base64.b64decode(
            env[f"GIT_CONFIG_VALUE_{i}"].rsplit(" ", 1)[1]
        )
        .decode()
        .split(":", 1)[1]
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert sent == {
        "http.https://git.splent.io/.extraHeader": "of-splent",
        "http.https://github.com/.extraHeader": "of-github",
        "http.https://gitlab.com/.extraHeader": "of-gitlab",
    }


def test_no_token_is_lent_to_another_host(product, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "of-github")

    owners = {host: remote.at(host, *FEATURES[host]).credential for host in FEATURES}

    assert owners == {
        "git.splent.io": None,
        "github.com": "of-github",
        "gitlab.com": None,
    }
