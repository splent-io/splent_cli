"""feature:release says which images the feature runs by a tag or latest.

Every product that pins the release would build and deploy whatever the
name points to on the day, so the same version would not be the same
service. The release warns before it changes anything and goes on; the dry
run reports it without blocking.
"""

from unittest.mock import patch

from click.testing import CliRunner

from splent_cli.commands.feature.feature_release import _warn_floating_images

NAME = "splent_feature_cache"
DIGEST = "@sha256:" + "c" * 64


def _feature(root, compose=None):
    feature = root / NAME
    package = feature / "src" / "splent_io" / NAME
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (feature / "pyproject.toml").write_text(
        f'[project]\nname = "{NAME}"\nversion = "1.0.0"\n[tool.splent.contract]\n'
    )
    if compose is not None:
        (feature / "docker").mkdir()
        (feature / "docker" / "docker-compose.yml").write_text(compose)
    return feature


FLOATING = "services:\n  redis:\n    image: redis:latest\n"
PINNED = "services:\n  redis:\n    image: redis:7.4.12" + DIGEST + "\n"


def test_a_floating_image_is_said(tmp_path, capsys):
    _warn_floating_images(str(_feature(tmp_path, FLOATING)), NAME)

    out = capsys.readouterr().out
    assert f"{NAME} runs 1 image(s)" in out
    assert "docker-compose.yml: redis: redis:latest (latest)" in out
    assert "name:1.2.3@sha256:" in out


def test_nothing_is_said_when_every_image_is_pinned(tmp_path, capsys):
    _warn_floating_images(str(_feature(tmp_path, PINNED)), NAME)
    _warn_floating_images(str(_feature(tmp_path / "bare")), NAME)

    assert capsys.readouterr().out == ""


def test_the_release_warns_before_the_version_and_goes_on(tmp_path, monkeypatch):
    from splent_cli.commands.feature import feature_release as module

    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    (tmp_path / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\n'
    )
    (tmp_path / ".env").write_text("SPLENT_APP=test_app\n")
    _feature(tmp_path, FLOATING)

    order = []

    def confirm(*args, **kwargs):
        order.append("confirm")
        raise SystemExit(3)

    with (
        patch.object(module, "_refuse_invalid_requirements"),
        patch.object(
            module,
            "_warn_floating_images",
            side_effect=lambda *a: order.append("images"),
        ),
        patch.object(module.release, "confirm_single_channel", side_effect=confirm),
    ):
        result = CliRunner().invoke(
            module.feature_release, [NAME, "v1.1.0", "--skip-checks"]
        )

    assert result.exit_code == 3, result.output
    assert order == ["images", "confirm"]


def test_the_dry_run_reports_it_without_blocking(tmp_path, capsys):
    from splent_cli.services import release_dry_run

    feature = _feature(tmp_path, FLOATING)
    with (
        patch.object(release_dry_run, "_check_git"),
        patch.object(release_dry_run, "_check_channels"),
        patch.object(release_dry_run, "_build_in_copy"),
    ):
        r = release_dry_run.rehearse_feature_release(
            feature_path=str(feature),
            namespace="splent_io",
            feature_name=NAME,
            version="v1.1.0",
            repo=f"splent-io/{NAME}",
            git_state=release_dry_run.GitState(is_repo=True),
            channels=(),
            skip_checks=True,
            workspace=str(tmp_path),
            product=None,
            attach=False,
        )

    out = capsys.readouterr().out
    assert "redis: redis:latest (latest)" in out
    assert not any("redis" in b for b in r.blockers)
