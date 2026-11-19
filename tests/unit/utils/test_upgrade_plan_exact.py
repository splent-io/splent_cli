"""upgrade_plan, at the edges its other tests walk past.

The exact message of every refusal, the git commands that look for a tag,
the order of migrations no parent decides, and the entries a reader skips
without giving up on the rest.
"""

import dataclasses
import subprocess

import pytest

from splent_cli.utils import upgrade_plan as up
from splent_cli.utils.toml_edit import TomlEditError, array_strings

PRODUCT = """\
[tool.splent]
features = ["splent_io/a@v1.0.0", "splent_io/b@v1.0.0"]
features_dev = ["splent_io/a@v1.0.0"]
"""


class TestReplaceFeaturePinsRefuses:
    def _refused(self, text, replacements):
        with pytest.raises(up.PinEditError) as caught:
            up.replace_feature_pins(text, replacements)
        return str(caught.value)

    def test_an_entry_that_is_not_one(self):
        assert self._refused(PRODUCT, {"splent_io/a@v1.0.0": "a b"}) == (
            "'a b' is not a feature entry"
        )

    def test_a_file_that_does_not_parse(self):
        message = self._refused("[tool\n", {"splent_io/a@v1.0.0": "splent_io/a@v2"})
        assert message.startswith("pyproject.toml does not parse (")

    def test_a_file_that_cannot_be_edited_line_by_line(self, monkeypatch):
        def refuse(text, paths):
            raise TomlEditError("an inline table holds the list")

        monkeypatch.setattr(up, "array_strings", refuse)

        assert self._refused(PRODUCT, {"splent_io/a@v1.0.0": "splent_io/a@v2"}) == (
            "pyproject.toml cannot be edited line by line: "
            "an inline table holds the list"
        )

    def test_entries_in_no_list_are_named_together(self):
        replacements = {
            "splent_io/z@v1.0.0": "splent_io/z@v2.0.0",
            "splent_io/y@v1.0.0": "splent_io/y@v2.0.0",
        }
        assert self._refused(PRODUCT, replacements) == (
            "splent_io/y@v1.0.0, splent_io/z@v1.0.0 is not in a feature list "
            "that can be edited line by line, so the pins were not changed"
        )

    def test_an_occurrence_left_behind(self, monkeypatch):
        def first_list_only(text, paths):
            return [s for s in array_strings(text, paths) if s.path[-1] == "features"]

        monkeypatch.setattr(up, "array_strings", first_list_only)

        assert self._refused(PRODUCT, {"splent_io/a@v1.0.0": "splent_io/a@v2"}) == (
            "the feature lists could not all be reached line by line, "
            "so the pins were not changed"
        )

    def test_an_edit_that_breaks_the_file(self, monkeypatch):
        def one_short(text, paths):
            return [
                dataclasses.replace(s, end=s.end - 1)
                for s in array_strings(text, paths)
            ]

        monkeypatch.setattr(up, "array_strings", one_short)

        message = self._refused(PRODUCT, {"splent_io/b@v1.0.0": "splent_io/b@v2"})
        assert message.startswith("the edited pyproject.toml would not parse (")


def test_the_expected_data_leaves_the_original_alone():
    data = {"tool": {"splent": {"features": ["splent_io/a@v1.0.0"]}}}

    expected = up._expected_after(data, {"splent_io/a@v1.0.0": "splent_io/a@v2"})

    assert expected["tool"]["splent"]["features"] == ["splent_io/a@v2"]
    assert data == {"tool": {"splent": {"features": ["splent_io/a@v1.0.0"]}}}


class Git:
    """git, as editable_work asks it, answering each command from a table."""

    def __init__(self, path, tags=None, counted=("3\n", "", 0), status=("", "", 0)):
        self.path, self.tags = path, tags or {}
        self.counted, self.status = counted, status
        self.asked = []

    def __call__(self, path, *args):
        self.asked.append(args)
        if args == ("rev-parse", "--show-toplevel"):
            return self._answer(f"{self.path}\n", "", 0)
        if args[0] == "rev-parse":
            return self._answer(*self.tags.get(args[-1], ("", "", 1)))
        if args[0] == "rev-list":
            return self._answer(*self.counted)
        return self._answer(*self.status)

    @staticmethod
    def _answer(out, err, rc):
        return subprocess.CompletedProcess([], rc, stdout=out, stderr=err)


def _ref(tag):
    return f"refs/tags/{tag}^{{commit}}"


class TestEditableWork:
    @pytest.fixture
    def git(self, tmp_path, monkeypatch):
        def install(**answers):
            fake = Git(str(tmp_path), **answers)
            monkeypatch.setattr(up, "_git", fake)
            return fake

        return install

    def test_each_spelling_of_the_tag_is_asked_once(self, git, tmp_path):
        fake = git()

        with pytest.raises(up.LookupFailed):
            up.editable_work(tmp_path, "v1.2.0")

        assert fake.asked[1:] == [
            ("rev-parse", "--verify", "--quiet", _ref("v1.2.0")),
            ("rev-parse", "--verify", "--quiet", _ref("1.2.0")),
        ]

    def test_a_tag_without_the_v_also_tries_it(self, git, tmp_path):
        fake = git()

        with pytest.raises(up.LookupFailed):
            up.editable_work(tmp_path, "1.2.0")

        assert [args[-1] for args in fake.asked[1:]] == [
            _ref("1.2.0"),
            _ref("v1.2.0"),
        ]

    def test_a_failed_lookup_that_printed_is_still_failed(self, git, tmp_path):
        git(tags={_ref("v1.2.0"): ("abc123\n", "", 1)})

        with pytest.raises(up.LookupFailed, match="is not in the git history"):
            up.editable_work(tmp_path, "v1.2.0")

    def test_nothing_counted_is_nothing_ahead(self, git, tmp_path):
        git(tags={_ref("v1.2.0"): ("abc123\n", "", 0)}, counted=("", "", 0))

        assert up.editable_work(tmp_path, "v1.2.0") == up.EditableWork(
            "v1.2.0", 0, False
        )

    def test_a_status_that_fails_says_its_last_line(self, git, tmp_path):
        git(
            tags={_ref("v1.2.0"): ("abc123\n", "", 0)},
            status=("", "warning: one\nwarning: two\nfatal: index broken\n", 128),
        )

        with pytest.raises(up.LookupFailed) as caught:
            up.editable_work(tmp_path, "v1.2.0")

        assert str(caught.value) == (
            "git could not compare the editable copy with v1.2.0 (fatal: index broken)"
        )


def test_git_is_bounded(monkeypatch):
    asked = []

    def git(path, *args, **kwargs):
        asked.append((path, args, kwargs))

    monkeypatch.setattr(up, "git", git)

    up._git("/repo", "status")

    assert asked == [("/repo", ("status",), {"timeout": up.GIT_TIMEOUT})]


def _migration(revision, parents, filename):
    return up.Migration(revision, tuple(parents), revision, filename)


class TestApplyOrder:
    def test_roots_go_by_file_name(self):
        scripts = {
            "b": _migration("b", [], "002_b.py"),
            "a": _migration("a", [], "001_a.py"),
        }

        assert [m.revision for m in up._in_apply_order(scripts)] == ["a", "b"]

    def test_a_cycle_still_comes_out_whole(self):
        scripts = {
            "y": _migration("y", ["x"], "002_y.py"),
            "x": _migration("x", ["y"], "001_x.py"),
        }

        assert [m.revision for m in up._in_apply_order(scripts)] == ["x", "y"]


def test_a_migration_without_parents_has_none():
    migration = up.parse_migration('revision = "a1"\n', "a1_init.py")

    assert migration.down_revisions == ()


class TestRuntimeDependencies:
    def test_a_file_that_does_not_parse_names_its_feature(self):
        with pytest.raises(up.LookupFailed) as caught:
            up.runtime_dependencies("[project\n", "splent_feature_auth")

        assert str(caught.value).startswith(
            "the pyproject.toml of splent_feature_auth does not parse ("
        )

    def test_what_is_not_a_line_is_skipped(self):
        text = '[project]\ndependencies = [1, "flask>=3"]\n'

        assert up.runtime_dependencies(text) == ["flask>=3"]

    def test_a_line_pip_cannot_read(self):
        text = '[project]\ndependencies = ["flask >>> 3"]\n'

        with pytest.raises(up.LookupFailed) as caught:
            up.runtime_dependencies(text, "splent_feature_auth")

        assert str(caught.value) == (
            "splent_feature_auth declares a dependency pip cannot read: flask >>> 3"
        )


class TestContractRequirements:
    def test_a_file_that_does_not_parse_names_its_feature(self):
        with pytest.raises(up.LookupFailed, match="^the pyproject.toml of x "):
            up.contract_requirements("[tool\n", "x")

    def test_an_unreadable_entry_is_skipped(self):
        text = (
            '[tool.splent.contract.requires]\nfeatures = ["", "splent_feature_auth"]\n'
        )

        assert [r.name for r in up.contract_requirements(text)] == [
            "splent_feature_auth"
        ]


def test_an_unreadable_script_does_not_hide_the_others(tmp_path):
    versions = tmp_path / "src" / "splent_io" / "notes" / "migrations" / "versions"
    (versions / "a_broken.py").mkdir(parents=True)
    (versions / "b_init.py").write_text('revision = "b1"\n', encoding="utf-8")

    assert set(up.migrations_in_dir(tmp_path, "notes")) == {"b1"}


class TestEditableMigrations:
    FEATURE = up.DeclaredFeature(
        name="splent_feature_auth",
        ns_fs="splent_io",
        version=None,
        dist="splent_feature_auth",
        entries=(),
    )

    def test_asks_for_the_copy_in_its_namespace(self, tmp_path, monkeypatch):
        asked = []

        def found(*args):
            asked.append(args)
            return None

        monkeypatch.setattr(up, "editable_feature_dir", found)

        with pytest.raises(up.LookupFailed) as caught:
            up.feature_migrations(
                self.FEATURE, None, workspace=tmp_path, cache_root=tmp_path
            )

        assert asked == [(tmp_path, "splent_feature_auth", "splent_io")]
        assert str(caught.value) == (
            "the editable copy of splent_feature_auth is not in the workspace"
        )


@pytest.mark.parametrize("read", [up.runtime_dependencies, up.contract_requirements])
def test_without_a_name_it_is_the_feature(read):
    with pytest.raises(up.LookupFailed, match="^the pyproject.toml of the feature "):
        read("[tool\n")
