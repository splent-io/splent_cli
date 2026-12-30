"""
Shared pytest fixtures for the SPLENT CLI test suite.

How this works
--------------
- `runner`           → a Click test runner (captures stdout/stderr, no real TTY needed)
- `workspace`        → a real temporary directory acting as /workspace
- `product_workspace`→ workspace + test_app product fully set up
- `env_file`         → helper to write a .env into a workspace

The key trick: set WORKING_DIR to str(tmp_path) and the context.workspace() service
picks it up automatically. No Docker, no real filesystem, no env vars leak between tests.
"""

import os
import shutil

import pytest
from click.testing import CliRunner
from pathlib import Path


# ---------------------------------------------------------------------------
# Core fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_real_workspace(monkeypatch, tmp_path_factory):
    """A test reaches only the workspace it builds.

    Without this, a test that sets no WORKING_DIR reads the developer's real
    workspace (WORKING_DIR, or /workspace in the CLI's container): its result
    depends on what that machine holds, and the contract scan reads every
    feature and snapshot there, once per test.
    """
    missing = tmp_path_factory.getbasetemp() / "no-workspace"
    monkeypatch.setenv("WORKING_DIR", str(missing))
    # The folder of the product a command selected (context.use_app) is
    # restored with it, so no test runs with another test's product folder.
    monkeypatch.delenv("SPLENT_APP_DIR", raising=False)
    # The command index lives in the user's cache; tests keep their own.
    cache = tmp_path_factory.getbasetemp() / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    # Not what another test's app lacked, which sends commands elsewhere.
    shutil.rmtree(cache / "splent" / "app-elsewhere", ignore_errors=True)


@pytest.fixture
def runner():
    """A Click CliRunner that mixes stdout/stderr into a single stream."""
    return CliRunner(mix_stderr=False)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """
    A temporary directory wired up as the SPLENT workspace root.
    Sets WORKING_DIR so context.workspace() returns this path.
    """
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    return tmp_path


@pytest.fixture
def product_workspace(tmp_path, monkeypatch):
    """
    A temporary workspace with a minimal 'test_app' product wired up.

    Layout:
        tmp_path/
          .env
          test_app/
            pyproject.toml
            docker/
              docker-compose.dev.yml
              docker-compose.prod.yml
    """
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.setenv("SPLENT_ENV", "dev")

    product_dir = tmp_path / "test_app"
    docker_dir = product_dir / "docker"
    docker_dir.mkdir(parents=True)

    (product_dir / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[project.optional-dependencies]\nfeatures = []\n"
    )
    (docker_dir / "docker-compose.dev.yml").write_text("services: {}")
    (docker_dir / "docker-compose.prod.yml").write_text("services: {}")

    (tmp_path / ".env").write_text("SPLENT_APP=test_app\nSPLENT_ENV=dev\n")

    return tmp_path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_env_file(workspace_path: Path, content: str) -> Path:
    """Write a .env file into workspace_path and return its path."""
    env_file = workspace_path / ".env"
    env_file.write_text(content)
    return env_file


def link_pinned_feature(
    workspace_path: Path, product: str, name_ver: str, namespace: str = "splent_io"
) -> Path:
    """Link a cached release into the product as product:resolve does.

    <product>/features/<namespace>/<name>@<version> pointing, relatively, at
    .splent_cache/features/<namespace>/<name>@<version>. product:build refuses
    a pinned feature without both.
    """
    target = workspace_path / ".splent_cache" / "features" / namespace / name_ver
    target.mkdir(parents=True, exist_ok=True)
    link_dir = workspace_path / product / "features" / namespace
    link_dir.mkdir(parents=True, exist_ok=True)
    link = link_dir / name_ver
    if not link.is_symlink():
        os.symlink(os.path.relpath(target, link_dir), link)
    return link


def make_cache_entry(
    workspace_path: Path, namespace: str, name: str, version: str | None = None
) -> Path:
    """
    Create a feature cache directory entry.

    version=None  → editable: .splent_cache/features/{namespace}/{name}/
    version="v1"  → versioned: .splent_cache/features/{namespace}/{name}@v1/
    """
    dir_name = f"{name}@{version}" if version else name
    path = workspace_path / ".splent_cache" / "features" / namespace / dir_name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _metadata_toml(
    name: str,
    *,
    doi: str = "",
    concept_doi: str = "",
    version: str = "",
    file: str | None = None,
    description: str = "",
) -> str:
    return (
        "[spl]\n"
        f'name = "{name}"\n'
        f'description = "{description}"\n'
        "\n"
        "[spl.uvl]\n"
        'mirror = "uvlhub.io"\n'
        f'doi = "{doi}"\n'
        f'concept_doi = "{concept_doi}"\n'
        f'version = "{version}"\n'
        f'file = "{file or name + ".uvl"}"\n'
    )


def make_spl_working_copy(
    workspace_path: Path,
    name: str,
    uvl_text: str,
    *,
    doi: str = "",
    concept_doi: str = "",
    version: str = "",
    file: str | None = None,
    description: str = "",
) -> Path:
    """The editable copy of an SPL model: workspace/splent_spl_<name>/.

    This is where a model being authored lives, and it is the first place the
    resolver looks. Mirrors ``splent_feature_<name>/``.
    """
    core = name[: -len("_spl")] if name.endswith("_spl") else name
    path = workspace_path / f"splent_spl_{core}"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.uvl").write_text(uvl_text, encoding="utf-8")
    (path / "metadata.toml").write_text(
        _metadata_toml(
            name,
            doi=doi,
            concept_doi=concept_doi,
            version=version,
            file=file,
            description=description,
        ),
        encoding="utf-8",
    )
    return path


def make_spl_cache_entry(
    workspace_path: Path,
    name: str,
    uvl_text: str,
    *,
    version: str | None = None,
    doi: str = "",
    concept_doi: str = "",
) -> Path:
    """A consumed SPL model: workspace/.splent_cache/spls/<name>[@<version>]/.

    Derived data. Deleting it must never lose anything the product pin cannot
    recreate.
    """
    leaf = f"{name}@{version}" if version else name
    path = workspace_path / ".splent_cache" / "spls" / leaf
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.uvl").write_text(uvl_text, encoding="utf-8")
    (path / "metadata.toml").write_text(
        _metadata_toml(name, doi=doi, concept_doi=concept_doi, version=version or ""),
        encoding="utf-8",
    )
    return path


def write_product_spl_pin(
    workspace_path: Path,
    product: str,
    name: str,
    *,
    doi: str = "",
    concept_doi: str = "",
    version: str = "",
) -> Path:
    """Append a ``[tool.splent.spl_model]`` block to a product's pyproject."""
    path = workspace_path / product / "pyproject.toml"
    block = (
        "\n[tool.splent.spl_model]\n"
        'mirror = "uvlhub.io"\n'
        f'doi = "{doi}"\n'
        f'concept_doi = "{concept_doi}"\n'
        f'version = "{version}"\n'
    )
    path.write_text(path.read_text(encoding="utf-8") + block, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Environment isolation
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def forge_env_is_clean(monkeypatch):
    """No forge configuration reaches a test from the developer's shell.

    Importing the CLI loads the workspace .env, and a workspace pointed at a
    self-hosted forge (SPLENT_FORGE_HOST and friends) would otherwise make
    every test that expects the github.com default fail on that machine and
    nowhere else. Tests that need a forge set it themselves.
    """
    for name in (
        "SPLENT_FORGE_HOST",
        "SPLENT_FORGE_SSH_HOST",
        "SPLENT_FORGE_SSH_PORT",
        "SPLENT_FORGE_API",
        "SPLENT_FORGE_KIND",
        "SPLENT_FORGE_TOKEN",
        "SPLENT_FORGE_USER",
    ):
        monkeypatch.delenv(name, raising=False)
    # Per-host and vendor credentials (SPLENT_TOKEN_<host>, GITHUB_TOKEN...)
    # would otherwise authenticate a test against whatever the shell holds.
    import os

    from splent_cli.utils import forge

    for name in list(os.environ):
        if name.startswith((forge.TOKEN_PREFIX, forge.USER_PREFIX)) or name in (
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "GITLAB_TOKEN",
            "GITHUB_USER",
            "GITLAB_USER",
        ):
            monkeypatch.delenv(name, raising=False)
    # Origins noted by an earlier test, and product state cached from it.
    monkeypatch.setattr(forge, "_noted", {})
    monkeypatch.setattr(forge, "_cache", {})
    # The suite was written against github.com and most tests assert its URL
    # shapes. Pinning it here keeps them meaningful now that the default is
    # git.splent.io; tests of the default clear it themselves.
    monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")


@pytest.fixture(autouse=True)
def the_marketplace_knows_nothing(monkeypatch):
    """Where a feature lives is not looked up in the real marketplace."""
    from splent_cli.services import whereabouts

    monkeypatch.setattr(whereabouts, "_published_index", lambda: None)


@pytest.fixture(autouse=True)
def git_lists_no_tags(monkeypatch, request):
    """A host out of requests is not asked again with git, over the real
    network. ``asks_git`` marks the tests that do it on local repositories."""
    from splent_cli.services import registry

    if not request.node.get_closest_marker("asks_git"):
        monkeypatch.setattr(registry, "_tags_from_git", lambda *a: None)


@pytest.fixture(autouse=True)
def ssh_hosts_are_not_remembered():
    """A host that refused SSH in one test is tried again in the next.

    clone() remembers, for the rest of the process, a host whose SSH refused
    the key. Across tests that would make the order matter.
    """
    from splent_cli.utils import git_url

    git_url.forget_ssh_hosts()
    yield
    git_url.forget_ssh_hosts()


@pytest.fixture(autouse=True)
def splent_env_is_not_inherited(monkeypatch):
    """No SPLENT_ENV reaches a test from the shell that runs the suite.

    The release gate runs pytest from inside the CLI, which has loaded the
    selected product's docker/.env, and that file says SPLENT_ENV=prod once
    the product has been deployed. Every db:rollback test then met the
    production guard and the CLI 1.28.2 release stopped on 32 failures that
    no developer machine reproduced. Tests that need an environment set it.
    """
    monkeypatch.delenv("SPLENT_ENV", raising=False)


@pytest.fixture(autouse=True)
def pypi_is_not_asked(monkeypatch):
    """No test asks PyPI whether the framework or the CLI is published.

    product:build and product:release check the versions the production image
    installs. Here that answer is "could not ask", which neither warns nor
    refuses; tests of the check give their own answer.
    """
    monkeypatch.setattr(
        "splent_cli.commands.product.product_build.pypi_serves",
        lambda package, version: None,
    )


@pytest.fixture(autouse=True)
def no_builtin_spl_pins(monkeypatch):
    """Tests see only the SPLs their own workspace holds.

    The CLI ships a pin for the sample line so a fresh workspace can list and
    fetch it. Left in place it would appear in every listing and resolution
    these tests assert on. Tests of the built-in pin restore it themselves.
    """
    from splent_cli.services import spl_store

    monkeypatch.setattr(spl_store, "BUILTIN_PINS", {})


@pytest.fixture(autouse=True)
def contract_maps_are_not_shared():
    """Each test infers contracts against the features its own workspace has.

    infer_contract memoises the signal and slot maps per process and
    workspace. A test that adds a feature to its workspace after inferring a
    contract, or a later test reusing the path, must not read the map built
    before.
    """
    from splent_cli.commands.feature.feature_release import clear_default_maps

    clear_default_maps()
    yield
    clear_default_maps()


@pytest.fixture(autouse=True)
def cli_forgets_what_it_found():
    """Every test meets the CLI object as a fresh process would.

    One ``cli`` serves every test, and it keeps the feature commands, the
    product's own commands and the help listing it found on itself. A help
    rendered by one test was what the next test's help listed.
    """
    from splent_cli import cli as cli_module

    caches = ("_feature_cmds_cache", "_own_cmds_cache", "_app_listing_cache")
    for cache in caches:
        cli_module.cli.__dict__.pop(cache, None)
    yield
    for cache in caches:
        cli_module.cli.__dict__.pop(cache, None)


# The host programs commands check for before running them. A test replaces
# subprocess.run, but the check looks on PATH, so without these the suite
# passed where Docker is installed and failed in CI, where it is not.
STUBBED_TOOLS = ("docker", "mysqldump", "mysql")


@pytest.fixture(scope="session")
def tool_stubs(tmp_path_factory):
    stubs = tmp_path_factory.mktemp("tool-stubs")
    for name in STUBBED_TOOLS:
        stub = stubs / name
        stub.write_text(
            f"#!/bin/sh\necho 'tests do not run the real {name}' >&2\nexit 127\n"
        )
        stub.chmod(0o755)
    return stubs


@pytest.fixture(autouse=True)
def host_tools_are_stubbed(monkeypatch, tool_stubs):
    """Every test finds the same host programs, whatever the machine has.

    The stubs come first on PATH, so a test that forgets to replace
    subprocess.run fails loudly instead of talking to the developer's Docker.
    Tests of a missing tool replace shutil.which themselves.
    """
    monkeypatch.setenv("PATH", f"{tool_stubs}{os.pathsep}{os.environ['PATH']}")
