"""spl:remove-feature guards, write rules and validation.

The command used to understand only simple "a => b" constraints. A compound
constraint naming the feature was neither seen as a dependency nor dropped,
the "constraints" header went away as soon as no simple constraint was left
(orphaning the compound lines under the features block), and a feature with
children lost only its own line, so the children were re-parented to the
previous sibling. The check after writing was the same regex the command
edits with, so all of that exited 0 with a model the real parser rejects.

Every happy path here is parsed with flamapy, not with that regex.
"""

import pytest

import splent_cli.commands.spl.spl_remove_feature as mod
from splent_cli.commands.spl.spl_remove_feature import spl_remove_feature
from tests.conftest import make_spl_working_copy

SPL = "sample_spl"

MODEL = """\
features
\tSamplePlatform
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tprofile {org 'splent-io', package 'splent_feature_profile'}
\t\t\tnotes {org 'splent-io', package 'splent_feature_notes'}
\t\t\ttags {org 'splent-io', package 'splent_feature_tags'}
\t\t\tmail {org 'splent-io', package 'splent_feature_mail'}
\t\t\tmailhog {org 'splent-io', package 'splent_feature_mailhog'}
constraints
\tnotes => auth & profile
\ttags => auth
\tmailhog => mail
"""

NESTED = """\
features
\tSamplePlatform
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tmail {org 'splent-io', package 'splent_feature_mail'}
\t\t\tevents {org 'splent-io', package 'splent_feature_events'}
\t\t\t\toptional
\t\t\t\t\teditions {org 'splent-io', package 'splent_feature_editions'}
"""


def assert_uvl_parses(path) -> set[str]:
    """Parse *path* with the real UVL parser and return its feature names."""
    pytest.importorskip("flamapy")
    from splent_cli.commands.uvl.uvl_utils import list_all_features_from_uvl

    names, _ = list_all_features_from_uvl(str(path))
    return set(names)


def _model(workspace, text=MODEL):
    copy = make_spl_working_copy(workspace, SPL, text)
    return copy / f"{SPL}.uvl"


def _out(result):
    return result.output + (result.stderr or "")


class TestCompoundConstraints:
    def test_remove_feature_keeps_header_for_compound_constraints(
        self, workspace, runner
    ):
        """Removing tags drops the last simple constraint, the compound one stays."""
        uvl = _model(workspace, MODEL.replace("\tmailhog => mail\n", ""))

        result = runner.invoke(spl_remove_feature, [SPL, "tags", "--force"])

        assert result.exit_code == 0, _out(result)
        lines = uvl.read_text().splitlines()
        assert "constraints" in lines
        header = lines.index("constraints")
        assert "\tnotes => auth & profile" in lines[header + 1 :]
        names = assert_uvl_parses(uvl)
        assert "tags" not in names
        assert {"auth", "profile", "notes", "mail", "mailhog"} <= names

    def test_remove_feature_keeps_header_without_force_too(self, workspace, runner):
        """Removing a feature with only its own constraint needs no --force."""
        uvl = _model(workspace)

        result = runner.invoke(spl_remove_feature, [SPL, "tags"])

        assert result.exit_code == 0, _out(result)
        assert "dropped constraint: tags => auth" in _out(result)
        assert "notes => auth & profile" in uvl.read_text()
        assert_uvl_parses(uvl)

    def test_remove_feature_refuses_when_compound_constraint_names_it(
        self, workspace, runner
    ):
        uvl = _model(workspace)
        before = uvl.read_bytes()

        result = runner.invoke(spl_remove_feature, [SPL, "profile"])

        assert result.exit_code == 1
        out = _out(result)
        assert "profile cannot be removed" in out
        assert "notes => auth & profile" in out
        assert "--force" in out
        assert uvl.read_bytes() == before

    def test_force_drops_the_compound_constraint_naming_it(self, workspace, runner):
        uvl = _model(workspace)

        result = runner.invoke(spl_remove_feature, [SPL, "profile", "--force"])

        assert result.exit_code == 0, _out(result)
        text = uvl.read_text()
        assert "profile" not in text
        assert "notes => auth & profile" not in text
        assert "dropped constraint: notes => auth & profile" in _out(result)
        names = assert_uvl_parses(uvl)
        assert "profile" not in names

    def test_a_compound_constraint_of_its_own_is_dropped_without_force(
        self, workspace, runner
    ):
        """notes => auth & profile is what notes requires, not what needs notes."""
        uvl = _model(workspace)

        result = runner.invoke(spl_remove_feature, [SPL, "notes"])

        assert result.exit_code == 0, _out(result)
        assert "notes => auth & profile" not in uvl.read_text()
        names = assert_uvl_parses(uvl)
        assert "notes" not in names

    def test_the_whole_name_is_matched_not_a_substring(self, workspace, runner):
        """Removing mail must not see mailhog => mail's left side as a match."""
        uvl = _model(workspace)

        result = runner.invoke(spl_remove_feature, [SPL, "mailhog"])

        assert result.exit_code == 0, _out(result)
        text = uvl.read_text()
        assert "mail {org" in text
        assert "mailhog" not in text
        assert_uvl_parses(uvl)

    def test_a_comment_naming_it_does_not_block(self, workspace, runner):
        uvl = _model(
            workspace,
            MODEL.replace(
                "\ttags => auth\n", "\ttags => auth\n\t// profile is optional\n"
            ),
        )

        result = runner.invoke(spl_remove_feature, [SPL, "tags"])

        assert result.exit_code == 0, _out(result)
        assert_uvl_parses(uvl)


class TestNestedFeatures:
    def test_remove_feature_with_children_does_not_reparent(self, workspace, runner):
        uvl = _model(workspace, NESTED)
        before = uvl.read_bytes()

        result = runner.invoke(spl_remove_feature, [SPL, "events"])

        assert result.exit_code == 1
        out = _out(result)
        assert "events cannot be removed" in out
        assert "editions" in out
        assert uvl.read_bytes() == before

    def test_force_does_not_remove_a_feature_with_children(self, workspace, runner):
        uvl = _model(workspace, NESTED)
        before = uvl.read_bytes()

        result = runner.invoke(spl_remove_feature, [SPL, "events", "--force"])

        assert result.exit_code == 1
        assert uvl.read_bytes() == before

    def test_removing_the_last_child_leaves_a_leaf(self, workspace, runner):
        uvl = _model(workspace, NESTED)

        result = runner.invoke(spl_remove_feature, [SPL, "editions"])

        assert result.exit_code == 0, _out(result)
        names = assert_uvl_parses(uvl)
        assert "editions" not in names
        assert {"events", "mail", "auth"} <= names
        assert "\t\t\t\toptional" not in uvl.read_text().splitlines()


class TestDocumentedGuards:
    def test_remove_refuses_while_dependents_exist(self, workspace, runner):
        uvl = _model(workspace)
        before = uvl.read_bytes()

        result = runner.invoke(spl_remove_feature, [SPL, "mail"])

        assert result.exit_code == 1
        out = _out(result)
        assert "mail cannot be removed: mailhog depends on it." in out
        assert "pass --force" in out
        assert uvl.read_bytes() == before

    def test_force_drops_dependent_constraints(self, workspace, runner):
        uvl = _model(workspace)

        result = runner.invoke(spl_remove_feature, [SPL, "mail", "--force"])

        assert result.exit_code == 0, _out(result)
        assert "dropped constraint: mailhog => mail" in _out(result)
        text = uvl.read_text()
        assert "mailhog => mail" not in text
        assert "mailhog {org" in text
        assert_uvl_parses(uvl)

    def test_unknown_feature_lists_known(self, workspace, runner):
        uvl = _model(workspace)
        before = uvl.read_bytes()

        result = runner.invoke(spl_remove_feature, [SPL, "ghost"])

        assert result.exit_code == 1
        out = _out(result)
        assert "ghost is not declared in sample_spl." in out
        assert "Known: auth, mail, mailhog, notes, profile, tags" in out
        assert uvl.read_bytes() == before

    def test_package_name_is_accepted(self, workspace, runner):
        uvl = _model(workspace)

        result = runner.invoke(spl_remove_feature, [SPL, "splent_feature_tags"])

        assert result.exit_code == 0, _out(result)
        assert "Removed 'tags' from sample_spl." in _out(result)
        assert "tags" not in assert_uvl_parses(uvl)

    def test_last_constraint_removes_header_and_empty_optional_group(
        self, workspace, runner
    ):
        uvl = _model(
            workspace,
            """\
features
\tSamplePlatform
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tnotes {org 'splent-io', package 'splent_feature_notes'}
constraints
\tnotes => auth
""",
        )

        result = runner.invoke(spl_remove_feature, [SPL, "notes"])

        assert result.exit_code == 0, _out(result)
        lines = uvl.read_text().splitlines()
        assert "constraints" not in lines
        assert "\t\toptional" not in lines
        bak = uvl.with_name(uvl.name + ".bak")
        assert bak.is_file()
        assert "notes" in bak.read_text()
        assert assert_uvl_parses(uvl) == {"SamplePlatform", "auth"}

    def test_a_result_that_does_not_parse_is_restored(
        self, workspace, runner, monkeypatch
    ):
        """Whatever goes wrong in the edit, the parser has the last word."""
        pytest.importorskip("flamapy")
        uvl = _model(workspace)
        before = uvl.read_bytes()
        monkeypatch.setattr(
            mod, "_drop_empty_groups", lambda lines: lines + ["\t\t\t-broken-"]
        )

        result = runner.invoke(spl_remove_feature, [SPL, "tags"])

        assert result.exit_code == 1
        out = _out(result)
        assert "did not validate" in out
        assert "restored" in out
        assert "Traceback" not in out
        assert uvl.read_bytes() == before
