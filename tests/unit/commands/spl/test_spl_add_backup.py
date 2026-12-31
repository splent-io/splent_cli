"""Regression tests for the hardened UVL-editing behavior of the spl:* commands.

Covers spl:add-feature and spl:add-constraints, focusing on the safety net
added during hardening:

  * editing a UVL backs up the original before writing,
  * the result is re-parsed/validated after the atomic write,
  * a malformed / unexpected UVL layout is reported clearly and the original
    file is left untouched (or restored) rather than silently corrupted.

No docker / git / network / DB. The commands resolve the UVL purely from disk
(the working copy at ``WORKING_DIR``/splent_spl_<name>/<spl>.uvl, which is the
first place the resolver looks), so once that file exists no network fetch
happens. Both commands are @requires_detached → SPLENT_APP must be unset (the
``workspace`` fixture in conftest unsets it).
"""

import pytest

from tests.conftest import make_spl_working_copy

from splent_cli.commands.spl.spl_add_feature import (
    spl_add_feature,
    _parse_uvl_packages,
)
from splent_cli.commands.spl.spl_add_constraints import (
    spl_fix,
    _parse_uvl,
    _write_constraints,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SPL = "sample_spl"

WELL_FORMED_UVL = """\
features
\tSamplePlatform
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tnotes {org 'splent-io', package 'splent_feature_notes'}
constraints
\tnotes => auth
"""


def assert_uvl_parses(path) -> set[str]:
    """Parse *path* with the real UVL parser and return its feature names.

    The commands also check their result with _parse_uvl_packages, so a test
    using that same regex cannot see a model the parser rejects.
    """
    pytest.importorskip("flamapy")
    from splent_cli.commands.uvl.uvl_utils import list_all_features_from_uvl

    names, _ = list_all_features_from_uvl(str(path))
    return set(names)


def _make_uvl(workspace, text, spl_name=SPL):
    """Write a UVL file at the location _resolve_spl expects and return its path."""
    copy = make_spl_working_copy(workspace, spl_name, text)
    return copy / f"{spl_name}.uvl"


def _make_feature(workspace, pkg, *, models_src="", py_src=""):
    """Create a minimal feature dir at workspace root with src layout."""
    src_dir = workspace / pkg / "src" / "splent_io" / pkg
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "__init__.py").write_text("", encoding="utf-8")
    if models_src:
        (src_dir / "models.py").write_text(models_src, encoding="utf-8")
    if py_src:
        (src_dir / "routes.py").write_text(py_src, encoding="utf-8")
    return workspace / pkg


# ===========================================================================
# spl:add-feature — hardened behaviors
# ===========================================================================


class TestAddFeatureBackupAndValidate:
    def test_backup_created_and_result_parseable(self, workspace, runner):
        """A successful edit creates a .bak of the original and the written
        UVL re-parses to include the new feature package."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        _make_feature(workspace, "splent_feature_tags")

        result = runner.invoke(
            spl_add_feature,
            [SPL, "splent_feature_tags"],
            input="y\n",
        )

        assert result.exit_code == 0, result.output
        assert "Traceback" not in result.output
        assert "Traceback" not in (result.stderr or "")

        # The new feature actually landed and the file still parses.
        written = _parse_uvl_packages(str(uvl_path))
        assert "splent_feature_tags" in set(written.values())
        # Original features survive the edit.
        assert "splent_feature_auth" in set(written.values())
        assert "splent_feature_notes" in set(written.values())
        assert {"auth", "notes", "tags"} <= assert_uvl_parses(uvl_path)

        # A backup of the original content was created during the write.
        bak = uvl_path.with_name(uvl_path.name + ".bak")
        assert bak.exists()
        assert "splent_feature_tags" not in bak.read_text()
        assert "splent_feature_auth" in bak.read_text()

    def test_idempotent_when_already_declared_no_write(self, workspace, runner):
        """Re-adding an already-declared feature is a no-op: no backup, file
        bytes unchanged, clean message."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        before = uvl_path.read_bytes()

        result = runner.invoke(spl_add_feature, [SPL, "splent_feature_notes"])

        assert result.exit_code == 0, result.output
        assert "already declared" in result.output
        assert uvl_path.read_bytes() == before
        assert not uvl_path.with_name(uvl_path.name + ".bak").exists()

    def test_cancelled_confirm_leaves_file_untouched(self, workspace, runner):
        """Declining the confirmation prompt must not edit or back up the UVL."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        _make_feature(workspace, "splent_feature_tags")
        before = uvl_path.read_bytes()

        result = runner.invoke(
            spl_add_feature, [SPL, "splent_feature_tags"], input="n\n"
        )

        assert result.exit_code == 0, result.output
        assert "Cancelled" in result.output
        assert uvl_path.read_bytes() == before
        assert not uvl_path.with_name(uvl_path.name + ".bak").exists()

    def test_missing_feature_dir_clean_error(self, workspace, runner):
        """A feature not present at workspace root is reported clearly with a
        non-zero exit and no traceback; the UVL is never touched."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        before = uvl_path.read_bytes()

        result = runner.invoke(spl_add_feature, [SPL, "splent_feature_ghost"])

        assert result.exit_code == 1
        assert "not found" in result.output.lower()
        assert "Traceback" not in result.output
        assert uvl_path.read_bytes() == before

    def test_missing_constraints_section_is_created_on_demand(self, workspace, runner):
        """When dependencies are detected and the UVL has no 'constraints'
        header, the command creates the section and appends the constraint,
        validating the write and keeping a backup. Refusing outright was the
        old behaviour; creation-on-demand replaced it because UVL rejects an
        empty constraints section but accepts a populated one."""
        # auth owns the 'user' table; tags references it via FK → dependency
        # detected. The UVL deliberately has no 'constraints' section.
        malformed = """\
features
\tSamplePlatform
\t\toptional
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
"""
        uvl_path = _make_uvl(workspace, malformed)
        before = uvl_path.read_bytes()

        _make_feature(
            workspace,
            "splent_feature_auth",
            models_src="class User(db.Model):\n    pass\n",
        )
        _make_feature(
            workspace,
            "splent_feature_tags",
            py_src='fk = db.ForeignKey("user.id")\n',
        )

        result = runner.invoke(
            spl_add_feature, [SPL, "splent_feature_tags"], input="y\n"
        )

        assert result.exit_code == 0
        text = uvl_path.read_text()
        assert "constraints" in text.splitlines()
        assert "tags => auth" in text
        assert "Traceback" not in result.output
        assert uvl_path.read_bytes() != before
        assert "tags" in assert_uvl_parses(uvl_path)
        # The original file was backed up before the edit.
        bak = uvl_path.with_name(uvl_path.name + ".bak")
        assert bak.read_bytes() == before

    def test_add_feature_rejects_invalid_identifier(self, workspace, runner):
        """A short name UVL cannot read is refused before anything is written."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        before = uvl_path.read_bytes()
        _make_feature(workspace, "splent_feature_two-words")

        result = runner.invoke(
            spl_add_feature, [SPL, "splent_feature_two-words"], input="y\n"
        )

        assert result.exit_code == 1
        assert "'two-words' is not a valid UVL feature name" in result.output
        assert "Traceback" not in result.output
        assert uvl_path.read_bytes() == before
        assert not uvl_path.with_name(uvl_path.name + ".bak").exists()

    def test_a_result_the_parser_rejects_is_restored(
        self, workspace, runner, monkeypatch
    ):
        """The regex check alone accepted models flamapy rejects."""
        import click

        import splent_cli.commands.spl.spl_add_feature as mod

        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        before = uvl_path.read_bytes()
        _make_feature(workspace, "splent_feature_tags")

        def _rejects(path):
            raise click.ClickException("Parsing failed due to syntax errors")

        monkeypatch.setattr(mod, "_parsed_features", _rejects)

        result = runner.invoke(
            spl_add_feature, [SPL, "splent_feature_tags"], input="y\n"
        )

        assert result.exit_code == 1
        assert "Parsing failed due to syntax errors" in result.output
        assert "restored" in result.output
        assert uvl_path.read_bytes() == before


class TestAddFeatureLandsInAnOptionalGroup:
    """The sample line ends with a mandatory group (session_type), and adding a
    feature there used to make it mandatory for every product of the line."""

    SAMPLE_SHAPE = """\
features
\tSamplePlatform
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tredis {org 'splent-io', package 'splent_feature_redis'}
\t\tmandatory
\t\t\tsession_type
\t\t\t\talternative
\t\t\t\t\tsession_redis {org 'splent-io', package 'splent_feature_session_redis'}
constraints
\tsession_redis => redis
"""

    def test_new_feature_joins_the_last_optional_group(self, workspace, runner):
        uvl_path = _make_uvl(workspace, self.SAMPLE_SHAPE)
        _make_feature(workspace, "splent_feature_tags")

        result = runner.invoke(
            spl_add_feature, [SPL, "splent_feature_tags"], input="y\n"
        )

        assert result.exit_code == 0, result.output
        lines = uvl_path.read_text().splitlines()
        tags = next(i for i, line in enumerate(lines) if "splent_feature_tags" in line)
        # Right after redis, inside the optional group, before the mandatory one.
        assert "splent_feature_redis" in lines[tags - 1]
        assert lines[tags + 1] == "\t\tmandatory"
        assert "tags" in assert_uvl_parses(uvl_path)

    def test_a_model_without_optional_group_gets_one(self, workspace, runner):
        only_mandatory = """\
features
\tSamplePlatform
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
"""
        uvl_path = _make_uvl(workspace, only_mandatory)
        _make_feature(workspace, "splent_feature_tags")

        result = runner.invoke(
            spl_add_feature, [SPL, "splent_feature_tags"], input="y\n"
        )

        assert result.exit_code == 0, result.output
        lines = uvl_path.read_text().splitlines()
        tags = next(i for i, line in enumerate(lines) if "splent_feature_tags" in line)
        assert lines[tags - 1] == "\t\toptional"


# ===========================================================================
# spl:add-constraints — _write_constraints unit-level hardening
# ===========================================================================


class TestWriteConstraintsHardening:
    def test_backup_then_restore_on_failed_validation(self, workspace, monkeypatch):
        """If post-write re-parse does not find the new constraint, the original
        file is restored from backup and the error is surfaced (not swallowed)."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        _, _, raw = _parse_uvl(str(uvl_path))
        original = uvl_path.read_text()

        # Force validation to "lose" the constraint by making the re-parse
        # return no constraints, simulating a corrupted/unexpected write.
        import splent_cli.commands.spl.spl_add_constraints as mod

        monkeypatch.setattr(mod, "_parse_uvl", lambda p: ({}, [], ""))

        with pytest.raises(Exception) as exc:
            _write_constraints(str(uvl_path), raw, ["tags => notes"])

        # The exception message names the missing constraint.
        assert "tags => notes" in str(exc.value)
        # The good file was restored, not left corrupted.
        assert uvl_path.read_text() == original
        # Backup is cleaned up (finally block unlinks it).
        assert not uvl_path.with_name(uvl_path.name + ".bak").exists()

    def test_successful_write_appends_and_validates(self, workspace):
        """Happy path: a new constraint is appended, the file re-parses to
        contain it, and the temporary backup is removed afterward."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        _, _, raw = _parse_uvl(str(uvl_path))

        _write_constraints(str(uvl_path), raw, ["notes => extra"])

        _, constraints, _ = _parse_uvl(str(uvl_path))
        assert "notes => extra" in constraints
        # The pre-existing constraint is preserved.
        assert "notes => auth" in constraints
        assert_uvl_parses(uvl_path)
        # Backup removed on success.
        assert not uvl_path.with_name(uvl_path.name + ".bak").exists()

    def test_backup_restored_on_atomic_write_crash(self, workspace, monkeypatch):
        """If the atomic write itself raises mid-operation, the original file
        is restored from the backup — never left half-written."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        _, _, raw = _parse_uvl(str(uvl_path))
        original = uvl_path.read_text()

        import splent_cli.commands.spl.spl_add_constraints as mod

        calls = {"n": 0}

        def boom(path, content, **kw):
            # First call = the real write attempt → crash.
            # Subsequent call = the restore-from-backup → let it through.
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("disk full")
            return original_atomic(path, content, **kw)

        from splent_cli.utils.io_utils import atomic_write as original_atomic

        monkeypatch.setattr(mod, "atomic_write", boom)

        with pytest.raises(RuntimeError, match="disk full"):
            _write_constraints(str(uvl_path), raw, ["notes => extra"])

        # Original content intact via restore path.
        assert uvl_path.read_text() == original
        assert not uvl_path.with_name(uvl_path.name + ".bak").exists()


# ===========================================================================
# spl:add-constraints — command happy path
# ===========================================================================


class TestAddConstraintsCommand:
    def test_no_missing_constraints_reports_clean(self, workspace, runner):
        """When every cross-feature import already has a constraint, the command
        reports success and writes nothing."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)
        before = uvl_path.read_bytes()

        # notes imports auth, and the UVL already has 'notes => auth'.
        _make_feature(workspace, "splent_feature_auth")
        _make_feature(
            workspace,
            "splent_feature_notes",
            py_src="from splent_io.splent_feature_auth import models\n",
        )

        result = runner.invoke(spl_fix, [SPL])

        assert result.exit_code == 0, result.output
        assert "The model rules out every product" in result.output
        assert uvl_path.read_bytes() == before

    def test_missing_constraint_added_and_validated(self, workspace, runner):
        """An undeclared cross-feature import is offered, accepted, written,
        and the resulting UVL re-parses to contain the new constraint."""
        uvl_path = _make_uvl(workspace, WELL_FORMED_UVL)

        # auth imports notes → constraint 'auth => notes' is undeclared.
        _make_feature(
            workspace,
            "splent_feature_auth",
            py_src="from splent_io.splent_feature_notes import models\n",
        )
        _make_feature(workspace, "splent_feature_notes")

        # Prompt: action 'add', then confirm 'y' to write.
        result = runner.invoke(spl_fix, [SPL], input="add\ny\n")

        assert result.exit_code == 0, result.output
        assert "Traceback" not in result.output
        assert "UVL updated" in result.output

        _, constraints, _ = _parse_uvl(str(uvl_path))
        assert "auth => notes" in constraints
        assert "notes => auth" in constraints  # pre-existing preserved
        assert_uvl_parses(uvl_path)

    def test_add_constraints_creates_the_section_when_missing(self, workspace, runner):
        """spl:create plus spl:add-feature with no dependencies leaves a model
        with no constraints section, and the first constraint used to fail
        validation and be rolled back every time."""
        no_section = """\
features
\tSamplePlatform
\t\toptional
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\t\tnotes {org 'splent-io', package 'splent_feature_notes'}
"""
        uvl_path = _make_uvl(workspace, no_section)
        _make_feature(
            workspace,
            "splent_feature_notes",
            py_src="from splent_io.splent_feature_auth import models\n",
        )
        _make_feature(workspace, "splent_feature_auth")

        result = runner.invoke(spl_fix, [SPL], input="add\ny\n")

        assert result.exit_code == 0, result.output
        assert "UVL updated" in result.output
        lines = uvl_path.read_text().splitlines()
        assert lines[-2:] == ["constraints", "\tnotes => auth"]
        _, constraints, _ = _parse_uvl(str(uvl_path))
        assert constraints == ["notes => auth"]
        assert_uvl_parses(uvl_path)

    def test_an_arrow_in_the_features_block_is_not_an_insertion_point(self, workspace):
        """Only lines after the constraints header can anchor the insertion."""
        text = """\
features
\tSamplePlatform
\t\toptional
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\t\t// notes => auth comes later
\t\t\tnotes {org 'splent-io', package 'splent_feature_notes'}
"""
        uvl_path = _make_uvl(workspace, text)

        _write_constraints(str(uvl_path), text, ["notes => auth"])

        lines = uvl_path.read_text().splitlines()
        assert lines[-2:] == ["constraints", "\tnotes => auth"]
        assert {"auth", "notes"} <= assert_uvl_parses(uvl_path)
