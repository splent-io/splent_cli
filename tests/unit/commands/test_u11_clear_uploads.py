"""clear:uploads empties the protected uploads the app serves, and never
deletes anything else.

The hub's files (hubfile, dataset) and media's restricted files live in
PROTECTED_UPLOADS_DIR, which production mounts as a named volume, or, when
it is empty, in the app's <instance_path>/protected_uploads. The command
used to empty static/uploads, which none of them writes to, so db:reset left
every uploaded model behind with its rows gone. A path that cannot be an
uploads directory is refused before anything is deleted.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.clear import clear_uploads as mod
from splent_cli.commands.clear.clear_uploads import (
    UploadsDirError,
    clear_product_uploads,
    clear_uploads,
    resolve_uploads_dir,
)
from splent_cli.services import web_container


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def product(tmp_path, monkeypatch):
    """A product named demo_app (not importable) with its usual layout."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "demo_app")
    monkeypatch.delenv("SPLENT", raising=False)
    monkeypatch.delenv("UPLOADS_DIR", raising=False)
    monkeypatch.delenv("PROTECTED_UPLOADS_DIR", raising=False)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    monkeypatch.setattr(web_container, "running", lambda name: False)
    root = tmp_path / "demo_app"
    package = root / "src" / "demo_app"
    (package / "static").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname='demo_app'\n")
    (root / ".git").mkdir()
    (package / "__init__.py").write_text("")
    return root


def _instance_uploads(product):
    return product / "src" / "instance" / "protected_uploads"


def _combined(result):
    return result.output + (result.stderr or "")


def test_an_empty_variable_means_the_instance_folder(runner, product, monkeypatch):
    """The framework's fallback, which development runs on."""
    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", "")
    uploads = _instance_uploads(product)
    (uploads / "hubfile" / "user_1").mkdir(parents=True)
    (uploads / "hubfile" / "user_1" / "a.uvl").write_text("x")
    # Public files are not this command's business any more.
    public = product / "src" / "demo_app" / "static" / "uploads"
    public.mkdir()
    (public / "photo.jpg").write_bytes(b"x")

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 0, _combined(result)
    assert "successfully cleared" in result.output
    assert uploads.is_dir()
    assert list(uploads.iterdir()) == []
    assert (public / "photo.jpg").exists()


def test_the_variable_wins(runner, product, tmp_path, monkeypatch):
    volume = tmp_path / "volume"
    volume.mkdir()
    (volume / "a.uvl").write_text("x")
    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", str(volume))
    fallback = _instance_uploads(product)
    fallback.mkdir(parents=True)
    (fallback / "keep.uvl").write_text("x")

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 0, _combined(result)
    assert list(volume.iterdir()) == []
    assert (fallback / "keep.uvl").exists()


def test_the_app_says_where_when_there_is_one(product, tmp_path, monkeypatch):
    """db:reset has the app, and the order is the framework's
    (protected_uploads_dir): its config, the environment, its instance
    folder."""

    class _App:
        config = {"PROTECTED_UPLOADS_DIR": ""}
        instance_path = str(tmp_path / "elsewhere" / "instance")

    app = _App()
    expected = os.path.join(app.instance_path, "protected_uploads")
    assert resolve_uploads_dir(app) == os.path.realpath(expected)

    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", str(tmp_path / "from_env"))
    assert resolve_uploads_dir(app) == os.path.realpath(tmp_path / "from_env")

    app.config["PROTECTED_UPLOADS_DIR"] = str(tmp_path / "configured")
    assert resolve_uploads_dir(app) == os.path.realpath(tmp_path / "configured")


def _nothing_may_be_deleted(monkeypatch):
    """A refusal that did not happen must not empty the real directory: the
    suite also runs as root in the CLI's container."""

    def refuse(*args, **kwargs):
        raise AssertionError(f"tried to delete {args[0]}")

    monkeypatch.setattr(mod.os, "remove", refuse)
    monkeypatch.setattr(mod.shutil, "rmtree", refuse)
    monkeypatch.setattr(mod.os, "listdir", refuse)


@pytest.mark.parametrize(
    "value", ["/", "/etc", "/home", "/var", "/tmp", "/private", "/Users"]
)
def test_a_system_directory_is_refused(runner, product, monkeypatch, value):
    _nothing_may_be_deleted(monkeypatch)
    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", value)

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 1
    assert "Nothing was deleted" in _combined(result)


def test_a_relative_path_is_refused(runner, product, monkeypatch):
    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", "protected_uploads")

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 1
    assert "not an absolute path" in _combined(result)


@pytest.mark.parametrize("where", ["workspace", "product", "src", "package", "inside"])
def test_the_product_and_what_holds_it_are_refused(
    runner, product, tmp_path, monkeypatch, where
):
    target = {
        "workspace": tmp_path,
        "product": product,
        "src": product / "src",
        "package": product / "src" / "demo_app",
        "inside": product / "src" / "demo_app" / "static",
    }[where]
    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", str(target))

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 1
    assert "Nothing was deleted" in _combined(result)
    assert (product / "pyproject.toml").exists()
    assert (product / ".git").is_dir()
    assert (product / "src" / "demo_app" / "__init__.py").exists()


def test_a_directory_of_code_is_refused(runner, product, tmp_path, monkeypatch):
    checkout = tmp_path / "other_checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text("")
    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", str(checkout))

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 1
    assert "holds code" in _combined(result)
    assert (checkout / "pyproject.toml").exists()


def test_a_symlink_to_the_product_is_refused(runner, product, tmp_path, monkeypatch):
    link = tmp_path / "uploads_link"
    os.symlink(product, link)
    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", str(link))

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 1
    assert "resolves to" in _combined(result)
    assert (product / "pyproject.toml").exists()


def test_uploads_dir_variable_cannot_redirect_the_deletion(
    runner, product, monkeypatch
):
    """UPLOADS_DIR empty or escaping used to empty the product root."""
    for value in ("", ".", "..", "/"):
        monkeypatch.setenv("UPLOADS_DIR", value)
        result = runner.invoke(clear_uploads, ["--yes"])
        assert result.exit_code == 0, _combined(result)
    assert (product / "pyproject.toml").exists()
    assert (product / ".git").is_dir()


def test_missing_product_dir_exits_1_without_traceback(runner, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "nover_app")
    monkeypatch.setattr(web_container, "running", lambda name: False)

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 1
    out = _combined(result)
    assert "Product directory not found" in out
    assert "Traceback" not in out
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_symlinked_entry_is_unlinked_not_followed(runner, product, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    uploads = _instance_uploads(product)
    uploads.mkdir(parents=True)
    os.symlink(outside, uploads / "link")

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 0, _combined(result)
    assert not os.path.lexists(uploads / "link")
    assert (outside / "precious.txt").exists()


@pytest.mark.parametrize("name", ["..", ".", "../demo_app", "a/b"])
def test_invalid_product_name_is_refused(runner, product, monkeypatch, name):
    monkeypatch.setenv("SPLENT_APP", name)

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 1
    assert "not a valid product name" in _combined(result)
    assert (product / "pyproject.toml").exists()


def test_refuses_without_product(runner, product, monkeypatch):
    monkeypatch.delenv("SPLENT_APP", raising=False)
    uploads = _instance_uploads(product)
    uploads.mkdir(parents=True)
    (uploads / "a.jpg").write_bytes(b"x")

    result = runner.invoke(clear_uploads, ["--yes"])

    assert result.exit_code == 1
    assert "No product selected" in _combined(result)
    assert (uploads / "a.jpg").exists()


class TestTheWebContainer:
    """In production the directory is a named volume of the web container,
    which the CLI container does not mount."""

    def test_runs_there_when_it_is_up(self, runner, product, monkeypatch):
        monkeypatch.setenv("SPLENT_CONTAINER", "cli")
        monkeypatch.setattr(web_container, "running", lambda name: True)
        calls = []
        monkeypatch.setattr(
            web_container,
            "delegate",
            lambda product, argv, container=None: calls.append(
                (product, argv, container)
            )
            or 0,
        )
        uploads = _instance_uploads(product)
        uploads.mkdir(parents=True)
        (uploads / "a.uvl").write_text("x")

        result = runner.invoke(clear_uploads, ["--yes"])

        assert result.exit_code == 0
        assert calls == [("demo_app", ["clear:uploads", "--yes"], "demo_app_web")]
        # Nothing was deleted from here.
        assert (uploads / "a.uvl").exists()

    def test_the_question_is_asked_there(self, runner, product, monkeypatch):
        monkeypatch.setenv("SPLENT_CONTAINER", "cli")
        monkeypatch.setattr(web_container, "running", lambda name: True)
        calls = []
        monkeypatch.setattr(
            web_container,
            "delegate",
            lambda product, argv, container=None: calls.append(argv) or 1,
        )

        result = runner.invoke(clear_uploads, [])

        assert result.exit_code == 1
        assert calls == [["clear:uploads"]]

    @pytest.mark.parametrize(
        "args, env", [(["--yes", "--prod"], None), (["--yes"], "prod")]
    )
    def test_in_production_it_is_the_deploy_container(
        self, runner, product, monkeypatch, args, env
    ):
        """The prod compose names it <product>_web_deploy. Looking for
        <product>_web only, the command ran in the CLI container on a path
        the app does not use, and said nothing was there."""
        monkeypatch.setenv("SPLENT_CONTAINER", "cli")
        if env:
            monkeypatch.setenv("SPLENT_ENV", env)
        else:
            monkeypatch.delenv("SPLENT_ENV", raising=False)
        asked = []
        monkeypatch.setattr(
            web_container,
            "running",
            lambda name: asked.append(name) or name == "demo_app_web_deploy",
        )
        calls = []
        monkeypatch.setattr(
            web_container,
            "delegate",
            lambda product, argv, container=None: calls.append((argv, container)) or 0,
        )

        result = runner.invoke(clear_uploads, args)

        assert result.exit_code == 0, _combined(result)
        assert asked == ["demo_app_web_deploy"]
        # The container's own CLI may be older, and know no --prod.
        assert calls == [(["clear:uploads", "--yes"], "demo_app_web_deploy")]

    def test_in_production_without_it_nothing_is_deleted_here(
        self, runner, product, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_CONTAINER", "cli")
        monkeypatch.setenv("PROTECTED_UPLOADS_DIR", str(product.parent / "files"))
        uploads = product.parent / "files"
        uploads.mkdir()
        (uploads / "a.uvl").write_text("x")
        monkeypatch.setattr(
            web_container, "delegate", lambda *a, **k: pytest.fail("not running")
        )

        result = runner.invoke(clear_uploads, ["--yes", "--prod"])

        assert result.exit_code == 0, _combined(result)
        assert "demo_app_web_deploy is not running" in _combined(result)
        assert "Nothing was deleted" in _combined(result)
        assert (uploads / "a.uvl").exists()

    def test_in_development_a_running_deployment_is_mentioned(
        self, runner, product, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_CONTAINER", "cli")
        monkeypatch.setenv("SPLENT_ENV", "dev")
        monkeypatch.setattr(
            web_container, "running", lambda name: name == "demo_app_web_deploy"
        )
        monkeypatch.setattr(
            web_container, "delegate", lambda *a, **k: pytest.fail("not the dev one")
        )
        uploads = _instance_uploads(product)
        uploads.mkdir(parents=True)
        (uploads / "a.uvl").write_text("x")

        result = runner.invoke(clear_uploads, ["--yes"])

        assert result.exit_code == 0, _combined(result)
        assert "clear:uploads --prod" in _combined(result)
        assert list(uploads.iterdir()) == []

    def test_dev_and_prod_together_are_refused(self, runner, product):
        result = runner.invoke(clear_uploads, ["--dev", "--prod"])

        assert result.exit_code == 1

    def test_inside_it_runs_here(self, runner, product, monkeypatch):
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        monkeypatch.setattr(web_container, "running", lambda name: True)
        monkeypatch.setattr(
            web_container,
            "delegate",
            lambda *a: pytest.fail("must not delegate from inside"),
        )
        uploads = _instance_uploads(product)
        uploads.mkdir(parents=True)
        (uploads / "a.uvl").write_text("x")

        result = runner.invoke(clear_uploads, ["--yes"])

        assert result.exit_code == 0, _combined(result)
        assert list(uploads.iterdir()) == []


class TestTheContainerName:
    def test_each_environment_has_its_own(self):
        assert web_container.name("demo_app") == "demo_app_web"
        assert web_container.name("demo_app", "dev") == "demo_app_web"
        assert web_container.name("demo_app", "prod") == "demo_app_web_deploy"

    def test_the_exec_goes_to_the_container_named(self, monkeypatch):
        seen = []

        class Done:
            returncode = 0
            stdout = stderr = ""

        monkeypatch.setattr(
            web_container, "run", lambda cmd, **kw: seen.append(cmd) or Done()
        )

        web_container.delegate(
            "demo_app", ["clear:uploads"], container="demo_app_web_deploy"
        )
        web_container.delegate("demo_app", ["clear:uploads"])

        # The commands themselves, not the lookup of the workspace's owner.
        execs = [cmd for cmd in seen if "-lc" in cmd]
        assert "demo_app_web_deploy" in execs[0]
        assert "demo_app_web" in execs[1]
        assert "demo_app_web_deploy" not in execs[1]


def test_helper_returns_errors_instead_of_exiting(product, monkeypatch):
    """db:reset calls the helper after dropping the schema: it must not exit."""
    uploads = _instance_uploads(product)
    uploads.mkdir(parents=True)
    (uploads / "a.jpg").write_bytes(b"x")

    def boom(path):
        raise PermissionError("denied")

    monkeypatch.setattr(mod.os, "remove", boom)
    errors = clear_product_uploads()

    assert len(errors) == 1
    assert "a.jpg" in errors[0]


def test_helper_reports_unresolvable_dir_without_exiting(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "nover_app")

    errors = clear_product_uploads()

    assert errors and "Product directory not found" in errors[0]


def test_resolve_raises_the_named_error(product, monkeypatch):
    monkeypatch.setenv("PROTECTED_UPLOADS_DIR", "/")
    with pytest.raises(UploadsDirError):
        resolve_uploads_dir()
