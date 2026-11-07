"""feature:pip-install never prints the forge token, whichever variable holds it.

The redaction used to mask GITHUB_TOKEN only, while the git fallback is
authenticated with forge.token(), which prefers SPLENT_FORGE_TOKEN. The
requirement URLs now carry no credential at all (pip's git authenticates
through GIT_CONFIG_* in its environment), and the output is still redacted
as a safety net.
"""

import os
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_pip_install as module
from splent_cli.commands.feature.feature_pip_install import feature_pip_install


PYPI_MISSING = (
    "ERROR: Could not find a version that satisfies the requirement "
    "splent_feature_theme==0.2.1 (from versions: none)\n"
    "ERROR: No matching distribution found for splent_feature_theme==0.2.1"
)
SECRET = "forge_supersecret"


@pytest.fixture(autouse=True)
def no_workspace_credentials(monkeypatch):
    for name in (
        "GITHUB_TOKEN",
        "GITHUB_USER",
        "SPLENT_FORGE_TOKEN",
        "SPLENT_FORGE_USER",
        "GIT_CONFIG_COUNT",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def one_at_a_time(monkeypatch):
    """The one-at-a-time install, whose pip runs go through ``run``."""
    monkeypatch.setattr(module, "_install_together", lambda *a, **k: None)


@pytest.fixture
def product(tmp_path, monkeypatch):
    name = "wiki"
    (tmp_path / name).mkdir()
    (tmp_path / name / "pyproject.toml").write_text(
        '[tool.splent]\nfeatures = ["splent_io/splent_feature_theme@v0.2.1"]\n'
    )
    monkeypatch.setattr(module.context, "require_app", lambda: name)
    monkeypatch.setattr(module.context, "workspace", lambda: tmp_path)
    return tmp_path / name


@pytest.fixture
def pip_calls(monkeypatch):
    """Patch the subprocess layer so _pip_install's own env handling runs."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        spec = cmd[-1]
        if spec.startswith("splent_feature_theme=="):
            return MagicMock(returncode=1, stdout="", stderr=PYPI_MISSING)
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"fatal: could not read Username for 'https://{SECRET}@git.splent.io'",
        )

    monkeypatch.setattr(module, "run", fake_run)
    return calls


@pytest.mark.parametrize("variable", ["SPLENT_FORGE_TOKEN", "GITHUB_TOKEN"])
def test_the_token_never_reaches_the_output(product, pip_calls, monkeypatch, variable):
    monkeypatch.setenv(variable, SECRET)

    result = CliRunner().invoke(feature_pip_install, [])

    assert result.exit_code == 1
    assert SECRET not in result.output
    assert "***" in result.output


def test_requirement_urls_carry_no_credential(product, pip_calls, monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)

    CliRunner().invoke(feature_pip_install, [])

    git_calls = [(c, k) for c, k in pip_calls if "git+" in c[-1]]
    assert git_calls
    for cmd, kwargs in git_calls:
        assert all(SECRET not in str(a) for a in cmd)
        # pip runs git with this environment, so git authenticates per command.
        assert kwargs["env"]["GIT_CONFIG_COUNT"] == "1"
        assert kwargs["env"]["GIT_CONFIG_KEY_0"].endswith(".extraHeader")


def test_without_a_token_pip_inherits_the_environment(product, pip_calls):
    CliRunner().invoke(feature_pip_install, [])
    for _cmd, kwargs in pip_calls:
        assert kwargs.get("env") is None


def test_redacted_masks_a_token_from_any_source(monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", SECRET)
    text = f"https://other:cred@example.org/x and {SECRET}"
    out = module._redacted(text)
    assert SECRET not in out
    assert "other:cred" not in out
    assert os.environ["SPLENT_FORGE_TOKEN"] == SECRET
