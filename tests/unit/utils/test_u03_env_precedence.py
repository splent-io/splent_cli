"""Shell environment > product docker/.env > workspace .env.

dynamic_imports took its "shell" snapshot when it was imported, which is after
cli.py had already loaded the workspace .env, so workspace values counted as
shell values and were put back over the product's docker/.env. A SPLENT_ENV
or MARIADB_* in the workspace .env masked the product's. It now uses the
snapshot the package takes before anything reads a .env (splent_cli.SHELL_ENV).

WORKING_DIR, SPLENT_APP and SPLENT_HOST_PROJECT_DIR are the exception: on the
host they often come only from the workspace .env, and the product .env holds
the container's WORKING_DIR=/workspace/, which must not replace them.
"""

import os
import subprocess
import sys
import textwrap

import pytest

import splent_cli
from splent_cli.utils import dynamic_imports

KEYS = (
    "SPLENT_ENV",
    "SECRET_KEY",
    "MARIADB_HOSTNAME",
    "MARIADB_PASSWORD",
    "SPLENT_HOST_PROJECT_DIR",
)


@pytest.fixture
def product(tmp_path, monkeypatch):
    """A product whose workspace .env has already been loaded by the CLI.

    The shell exported nothing: WORKING_DIR and SPLENT_APP are in os.environ
    only because load_dotenv put them there from the workspace .env.
    """
    docker = tmp_path / "app" / "docker"
    docker.mkdir(parents=True)
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "app")
    shell = {
        k: v
        for k, v in os.environ.items()
        if k not in KEYS and k not in ("WORKING_DIR", "SPLENT_APP")
    }
    monkeypatch.setattr(splent_cli, "SHELL_ENV", shell)
    yield docker
    for key in KEYS:
        os.environ.pop(key, None)


def _loaded_from_workspace_env(monkeypatch, **values):
    """What cli.py's load_dotenv() does before dynamic_imports is imported.

    dynamic_imports used to snapshot os.environ at that point and treat it
    as the shell; it is refreshed here so the old behaviour would show.
    """
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(dynamic_imports, "_shell_env", dict(os.environ), raising=False)


def test_product_env_beats_workspace_env(product, monkeypatch):
    # Loaded from the workspace .env, never exported by the shell.
    _loaded_from_workspace_env(
        monkeypatch, MARIADB_HOSTNAME="workspace_db", SPLENT_ENV="dev"
    )
    (product / ".env").write_text("SPLENT_ENV=prod\nMARIADB_HOSTNAME=product_db\n")

    dynamic_imports._load_product_env()

    assert os.environ["MARIADB_HOSTNAME"] == "product_db"
    assert os.environ["SPLENT_ENV"] == "prod"
    assert dynamic_imports.production_active()


def test_deploy_env_beats_workspace_env_too(product, monkeypatch):
    _loaded_from_workspace_env(monkeypatch, MARIADB_PASSWORD="workspace_pw")
    (product / ".env").write_text("SPLENT_ENV=prod\n")
    (product / ".env.deploy").write_text("SECRET_KEY=s\nMARIADB_PASSWORD=deploy_pw\n")

    path = dynamic_imports._load_product_env()

    assert path.endswith(".env.deploy")
    assert os.environ["MARIADB_PASSWORD"] == "deploy_pw"


def test_the_shell_still_beats_the_product_env(product, monkeypatch):
    monkeypatch.setenv("MARIADB_HOSTNAME", "mine")
    monkeypatch.setattr(
        splent_cli, "SHELL_ENV", {**splent_cli.SHELL_ENV, "MARIADB_HOSTNAME": "mine"}
    )
    (product / ".env").write_text("MARIADB_HOSTNAME=product_db\n")

    dynamic_imports._load_product_env()

    assert os.environ["MARIADB_HOSTNAME"] == "mine"


def test_host_paths_keep_the_workspace_value(product, tmp_path, monkeypatch):
    """The product .env carries the container's paths; on the host they must
    not replace the ones the workspace .env set, exported or not."""
    _loaded_from_workspace_env(monkeypatch, SPLENT_HOST_PROJECT_DIR="/host/project")
    (product / ".env").write_text(
        "WORKING_DIR=/workspace/\nSPLENT_APP=other\n"
        "SPLENT_HOST_PROJECT_DIR=/elsewhere\nMARIADB_HOSTNAME=product_db\n"
    )

    dynamic_imports._load_product_env()

    assert os.environ["WORKING_DIR"] == str(tmp_path)
    assert os.environ["SPLENT_APP"] == "app"
    assert os.environ["SPLENT_HOST_PROJECT_DIR"] == "/host/project"
    assert os.environ["MARIADB_HOSTNAME"] == "product_db"


def test_end_to_end_through_the_real_import_chain(tmp_path):
    """A child process imports the CLI as `splent` does, with find_dotenv
    pointed at a scratch workspace .env (the developer's is never read) and
    nothing exported but PATH and HOME."""
    ws_env = tmp_path / ".env"
    ws_env.write_text(
        f"WORKING_DIR={tmp_path}\nSPLENT_APP=app\n"
        "MARIADB_HOSTNAME=workspace_db\nSPLENT_ENV=dev\n"
    )
    docker = tmp_path / "app" / "docker"
    docker.mkdir(parents=True)
    (docker / ".env").write_text(
        "WORKING_DIR=/workspace/\nMARIADB_HOSTNAME=product_db\nSPLENT_ENV=prod\n"
    )
    (docker / ".env.deploy").write_text("SECRET_KEY=s\n")
    script = textwrap.dedent(
        f"""
        from splent_framework.utils import workspace_env
        workspace_env.find_dotenv = lambda *a, **k: {str(ws_env)!r}
        import os
        import splent_cli.cli
        from splent_cli.utils import dynamic_imports
        print(os.environ["MARIADB_HOSTNAME"])
        print(os.environ["SPLENT_ENV"])
        print(os.environ["WORKING_DIR"])
        """
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.split() == ["product_db", "prod", str(tmp_path)]


def test_get_app_module_never_runs_pip(monkeypatch, tmp_path):
    """Building the app never installs anything implicitly.

    install_features_if_needed read a retired pyproject key and, had it ever
    matched, would have run pip install -e from read-only commands such as
    db:status. Features are linked by product:derive and installed by the
    product pipeline.
    """
    assert not hasattr(dynamic_imports, "install_features_if_needed")

    calls = []
    monkeypatch.setattr("subprocess.run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(dynamic_imports, "module_name", "u03_no_such_app")
    monkeypatch.setattr(dynamic_imports, "_module_cache", None)
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    app = tmp_path / "u03_no_such_app"
    app.mkdir()
    (app / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[project.optional-dependencies]\nfeatures = ["f"]\n'
    )
    (tmp_path / "f").mkdir()
    (tmp_path / "f" / "pyproject.toml").write_text('[project]\nname = "u03-f"\n')

    with pytest.raises(RuntimeError, match="Failed to import module"):
        dynamic_imports.get_app_module()
    assert calls == []


def test_a_workspace_without_env_reads_no_other_workspace_env(tmp_path):
    """WORKING_DIR names the workspace. In the CLI's container the search for
    a .env used to climb from the CLI's own folder to /workspace/.env and
    select that workspace's product for a workspace somewhere else."""
    script = textwrap.dedent(
        """
        import os
        import splent_cli.cli
        from splent_cli.utils import dynamic_imports
        print(repr(os.environ.get("SPLENT_APP")))
        """
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(tmp_path),
            "WORKING_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.split()[-1] == "None"
