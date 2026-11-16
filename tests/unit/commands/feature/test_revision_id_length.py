"""A revision id longer than alembic_version.version_num holds is refused.

version_num is varchar(32). The upgrade to a longer id ran the migration
and then could not record it, and MariaDB does not roll DDL back: a
feature released with a 33 character revision id could not be applied by
any product, and the next release had to rename it. feature:release, its
dry run and feature:contract refuse it before anyone releases it.
"""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_contract import feature_contract
from splent_cli.commands.feature.feature_release import (
    REVISION_ID_MAX,
    _refuse_long_revision_ids,
    revision_id_problems,
)

NAME = "splent_feature_notes"
FITS = "notes0001_" + "x" * (REVISION_ID_MAX - len("notes0001_"))
TOO_LONG = FITS + "y"


def _feature(root, *revisions):
    """A feature at ROOT/NAME whose migrations declare REVISIONS."""
    feature = root / NAME
    package = feature / "src" / "splent_io" / NAME
    versions = package / "migrations" / "versions"
    versions.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (feature / "pyproject.toml").write_text(
        f'[project]\nname = "{NAME}"\nversion = "1.0.0"\n\n[tool.splent.contract]\n'
    )
    down = None
    for revision in revisions:
        (versions / f"{revision}.py").write_text(
            f'"""{revision}"""\nrevision = {revision!r}\ndown_revision = {down!r}\n'
        )
        down = revision
    return feature


def test_the_limit_is_what_version_num_holds():
    assert REVISION_ID_MAX == 32
    assert len(FITS) == 32
    assert len(TOO_LONG) == 33


def test_an_id_that_fits_is_no_problem(tmp_path):
    feature = _feature(tmp_path, "notes0001_initial", FITS)

    assert revision_id_problems(str(feature), NAME) == []


def test_a_longer_one_is_named_with_its_length(tmp_path):
    feature = _feature(tmp_path, FITS, TOO_LONG)

    problems = revision_id_problems(str(feature), NAME)

    assert problems == [f"{TOO_LONG}.py: {TOO_LONG!r} is 33 characters"]


def test_an_annotated_header_is_read_too(tmp_path):
    feature = _feature(tmp_path)
    versions = feature / "src" / "splent_io" / NAME / "migrations" / "versions"
    (versions / "x.py").write_text(f'revision: str = "{TOO_LONG}"\n')

    assert len(revision_id_problems(str(feature), NAME)) == 1


def test_a_feature_without_migrations_or_package_has_none(tmp_path):
    assert revision_id_problems(str(tmp_path / "nothing"), NAME) == []
    feature = _feature(tmp_path)
    assert revision_id_problems(str(feature), NAME) == []


def test_the_release_stops_before_anything_changes(tmp_path, capsys):
    feature = _feature(tmp_path, TOO_LONG)
    before = (feature / "pyproject.toml").read_text()

    with pytest.raises(SystemExit) as exc:
        _refuse_long_revision_ids(str(feature), NAME)

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "longer than the 32 characters alembic_version.version_num" in out
    assert TOO_LONG in out
    assert "every down_revision that names it" in out
    assert "No version bump, no commit, no tag, no release." in out
    assert (feature / "pyproject.toml").read_text() == before


def test_the_release_goes_on_when_every_id_fits(tmp_path):
    _refuse_long_revision_ids(str(_feature(tmp_path, FITS)), NAME)


def test_the_dry_run_blocks_it(tmp_path):
    from splent_cli.services import release_dry_run

    feature = _feature(tmp_path, TOO_LONG)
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

    assert any("revision id is longer than the 32" in b for b in r.blockers)


@pytest.mark.parametrize("args", [[], ["--write"]])
def test_feature_contract_refuses_it_before_writing(tmp_path, monkeypatch, args):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    feature = _feature(tmp_path, TOO_LONG)
    before = (feature / "pyproject.toml").read_text()

    result = CliRunner().invoke(feature_contract, [NAME, *args])

    assert result.exit_code == 1
    assert "longer than the 32 characters" in result.output
    assert TOO_LONG in result.output
    assert "Traceback" not in result.output
    assert (feature / "pyproject.toml").read_text() == before
