"""toml_edit writes a parsed pyproject back by editing only what changed.

Every command that edits a product's pyproject.toml used to dump the whole
parsed dict with tomli_w, which drops every comment, the blank lines, the
quoting and the layout. The comments in [tool.splent.config] explain
configuration decisions, so losing them loses the reasons. edit_toml takes
the text and the data the command wants, changes the smallest spans that get
there, and refuses unless the result parses to exactly that data.
"""

import copy
import tomllib

import pytest

from splent_cli.utils.toml_edit import TomlEditError, edit_toml, write_toml

TEXT = """\
# Product pyproject. Read the notes in [tool.splent.config] before editing.
[project]
name = "test_app"
version = "1.0.0"

[tool.splent]
spl = 'my_spl'
# Base features, loaded in every environment.
features = [
    # Auth first, everything else needs it.
    "splent_io/splent_feature_auth@v1.0.0",  # pinned for the deploy
    'splent_io/splent_feature_notes',

    # Public pages.
    "splent_io/splent_feature_public@v2.0.0",
]
features_dev = ["splent_io/splent_feature_fakedata"]  # seed data

[tool.splent.config]
# Uploads stay small, the VM disk is tiny.
MAX_UPLOAD_MB = 5  # agreed with ops
"""

COMMENTS = [
    "# Product pyproject. Read the notes in [tool.splent.config] before editing.",
    "# Base features, loaded in every environment.",
    "# Auth first, everything else needs it.",
    "# Public pages.",
    "# seed data",
    "# Uploads stay small, the VM disk is tiny.",
    "# agreed with ops",
]

CONFIG = """\
[tool.splent.config]
# Uploads stay small, the VM disk is tiny.
MAX_UPLOAD_MB = 5  # agreed with ops
"""


def _data():
    return tomllib.loads(TEXT)


def _edit(mutate):
    data = _data()
    mutate(data)
    result = edit_toml(TEXT, data)
    assert tomllib.loads(result) == data
    return result


def _splent(data):
    return data["tool"]["splent"]


def _kept(result, *gone):
    for comment in COMMENTS:
        if comment not in gone:
            assert comment in result, comment
    assert CONFIG in result


class TestNothingChanges:
    def test_same_data_returns_the_text_untouched(self):
        assert edit_toml(TEXT, _data()) == TEXT


class TestReplace:
    def test_a_pin_changes_and_nothing_else(self):
        def mutate(data):
            _splent(data)["features"][0] = "splent_io/splent_feature_auth@v1.1.0"

        result = _edit(mutate)
        assert result == TEXT.replace("auth@v1.0.0", "auth@v1.1.0")

    def test_a_literal_string_keeps_its_quotes(self):
        def mutate(data):
            _splent(data)["features"][1] = "splent_io/splent_feature_notes@v1.0.0"

        result = _edit(mutate)
        assert "'splent_io/splent_feature_notes@v1.0.0'" in result
        _kept(result)

    def test_a_scalar_value_changes_in_place(self):
        def mutate(data):
            data["tool"]["splent"]["config"]["MAX_UPLOAD_MB"] = 10

        result = _edit(mutate)
        assert "MAX_UPLOAD_MB = 10  # agreed with ops" in result


class TestInsert:
    def test_append_to_a_multiline_list(self):
        def mutate(data):
            _splent(data)["features"].append("splent_io/splent_feature_team")

        result = _edit(mutate)
        assert (
            '    "splent_io/splent_feature_public@v2.0.0",\n'
            '    "splent_io/splent_feature_team",\n]'
        ) in result
        _kept(result)

    def test_append_after_an_entry_without_a_trailing_comma(self):
        text = '[tool.splent]\nfeatures = [\n    "a",\n    "b"  # last\n]\n'
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"].append("c")
        result = edit_toml(text, data)
        assert result == (
            '[tool.splent]\nfeatures = [\n    "a",\n    "b",  # last\n    "c",\n]\n'
        )

    def test_append_to_an_inline_list(self):
        def mutate(data):
            _splent(data)["features_dev"].append("splent_io/splent_feature_mail")

        result = _edit(mutate)
        assert (
            'features_dev = ["splent_io/splent_feature_fakedata", '
            '"splent_io/splent_feature_mail"]  # seed data'
        ) in result

    def test_insert_at_the_front(self):
        def mutate(data):
            _splent(data)["features"].insert(0, "splent_io/splent_feature_admin")

        result = _edit(mutate)
        _kept(result)

    def test_append_to_an_empty_inline_list(self):
        text = "[tool.splent]\nfeatures = []  # none yet\n"
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"] = ["a"]
        assert edit_toml(text, data) == '[tool.splent]\nfeatures = ["a"]  # none yet\n'

    def test_append_to_an_empty_multiline_list_keeps_its_comment(self):
        text = "[tool.splent]\nfeatures = [\n    # none yet\n]\n"
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"] = ["a"]
        assert edit_toml(text, data) == (
            '[tool.splent]\nfeatures = [\n    # none yet\n    "a",\n]\n'
        )


class TestRemove:
    def test_an_entry_on_its_own_line_goes_with_its_comment(self):
        def mutate(data):
            _splent(data)["features"].remove("splent_io/splent_feature_auth@v1.0.0")

        result = _edit(mutate)
        assert "pinned for the deploy" not in result
        _kept(result, "# pinned for the deploy")
        assert "# Auth first, everything else needs it." in result

    def test_the_last_entry_of_an_inline_list(self):
        text = '[tool.splent]\nfeatures = ["a", "b"]  # two\n'
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"] = ["a"]
        assert edit_toml(text, data) == '[tool.splent]\nfeatures = ["a"]  # two\n'

    def test_the_first_entry_of_an_inline_list(self):
        text = '[tool.splent]\nfeatures = ["a", "b"]\n'
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"] = ["b"]
        assert edit_toml(text, data) == '[tool.splent]\nfeatures = ["b"]\n'

    def test_every_entry_of_an_inline_list(self):
        text = '[tool.splent]\nfeatures = ["a", "b",]\n'
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"] = []
        assert edit_toml(text, data) == "[tool.splent]\nfeatures = []\n"

    def test_a_key_goes_and_its_neighbours_stay(self):
        def mutate(data):
            del _splent(data)["features_dev"]

        result = _edit(mutate)
        assert "features_dev" not in result
        _kept(result, "# seed data")

    def test_a_whole_table_goes(self):
        text = TEXT + '\n[tool.splent.distributions]\nsplent_feature_x = "x-alice"\n'
        data = tomllib.loads(text)
        del data["tool"]["splent"]["distributions"]
        result = edit_toml(text, data)
        assert "distributions" not in result
        assert result.rstrip("\n") == TEXT.rstrip("\n")

    def test_a_legacy_list_goes_and_its_table_stays(self):
        text = (
            "[project]\nname = 'x'\n\n[project.optional-dependencies]\n"
            "# legacy\nfeatures = []\n"
        )
        data = tomllib.loads(text)
        del data["project"]["optional-dependencies"]["features"]
        assert edit_toml(text, data) == (
            "[project]\nname = 'x'\n\n[project.optional-dependencies]\n# legacy\n"
        )


class TestAdd:
    def test_a_new_list_lands_at_the_end_of_its_table(self):
        def mutate(data):
            _splent(data)["features_prod"] = ["splent_io/splent_feature_nginx"]

        result = _edit(mutate)
        assert (
            '  # seed data\nfeatures_prod = [\n    "splent_io/splent_feature_nginx",\n]\n'
        ) in result
        _kept(result)

    def test_a_new_table_lands_after_its_parent(self):
        def mutate(data):
            _splent(data)["distributions"] = {"splent_feature_x": "x-alice"}

        result = _edit(mutate)
        assert result.endswith(
            'agreed with ops\n\n[tool.splent.distributions]\nsplent_feature_x = "x-alice"\n'
        )
        _kept(result)

    def test_a_key_in_a_table_that_has_no_header_yet(self):
        text = "# top\n[project]\nname = 'x'\n"
        data = tomllib.loads(text)
        data["tool"] = {"splent": {"features": ["a"]}}
        result = edit_toml(text, data)
        assert result.startswith("# top\n[project]\nname = 'x'\n")
        assert tomllib.loads(result) == data

    def test_an_empty_table_the_command_only_touched_is_not_written(self):
        text = "[project]\nname = 'x'\n"
        data = tomllib.loads(text)
        data.setdefault("tool", {}).setdefault("splent", {})
        assert edit_toml(text, data) == text

    def test_an_inline_table_is_rewritten_in_place(self):
        text = "[tool]\nsplent = { features = ['a'] }  # inline\n"
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"].append("b")
        result = edit_toml(text, data)
        assert tomllib.loads(result) == data
        assert result.endswith("  # inline\n")


class TestRefusal:
    def test_invalid_toml_is_refused(self):
        with pytest.raises(TomlEditError):
            edit_toml("[tool\n", {})

    def test_an_array_of_tables_is_not_edited(self):
        text = '[[tool.splent.hooks]]\nname = "a"\n'
        data = tomllib.loads(text)
        data["tool"]["splent"]["hooks"][0]["name"] = "b"
        with pytest.raises(TomlEditError):
            edit_toml(text, data)

    def test_write_toml_leaves_the_file_alone_when_it_refuses(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        text = '[[tool.splent.hooks]]\nname = "a"\n'
        path.write_text(text)
        data = tomllib.loads(text)
        data["tool"]["splent"]["hooks"][0]["name"] = "b"
        with pytest.raises(TomlEditError):
            write_toml(path, data)
        assert path.read_text() == text

    def test_write_toml_writes_the_edit(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text(TEXT)
        data = copy.deepcopy(_data())
        _splent(data)["features"].append("splent_io/splent_feature_team")
        write_toml(path, data)
        result = path.read_text()
        assert tomllib.loads(result) == data
        _kept(result)


LEGACY = """\
# Old product, from before [tool.splent].
[project]
name = "old_app"

[project.optional-dependencies]
# The features it ships.
features = [
    "splent_io/splent_feature_auth@v1.0.0",  # pinned
]

# Sources live under src.
[tool.setuptools.package-dir]
"" = "src"
"""


class TestTablesOnlyImpliedBySubTables:
    """A table with no header of its own, implied by [tool.x.y] headers.

    That is ordinary TOML, not a table written with dotted keys, and the
    editor used to refuse it as if it were.
    """

    def test_a_legacy_product_moves_its_features_to_tool_splent(self):
        from splent_cli.utils.feature_utils import (
            read_feature_list,
            write_features_to_data,
        )

        data = tomllib.loads(LEGACY)
        features = read_feature_list(data) + ["splent_io/splent_feature_notes"]
        write_features_to_data(data, features)

        result = edit_toml(LEGACY, data)

        assert tomllib.loads(result) == data
        assert "# Old product, from before [tool.splent]." in result
        assert (
            '# Sources live under src.\n[tool.setuptools.package-dir]\n"" = "src"\n'
            in result
        )
        assert data["tool"]["splent"]["features"] == [
            "splent_io/splent_feature_auth@v1.0.0",
            "splent_io/splent_feature_notes",
        ]

    def test_a_distribution_on_a_product_without_tool_splent(self):
        from splent_cli.utils.feature_utils import set_feature_distribution

        data = tomllib.loads(LEGACY)
        set_feature_distribution(data, "splent_feature_notes", "notes-alice")

        result = edit_toml(LEGACY, data)

        assert tomllib.loads(result) == data
        assert result.startswith(LEGACY.split("# Sources")[0])
        assert "# Sources live under src.\n[tool.setuptools.package-dir]\n" in result

    def test_tool_splent_implied_by_its_config_table(self):
        text = (
            "[project]\nname = 'x'\n\n"
            "# Why each value is what it is.\n"
            "[tool.splent.config]\n"
            "MAX_UPLOAD_MB = 5  # agreed with ops\n"
        )
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"] = ["splent_io/splent_feature_auth"]

        result = edit_toml(text, data)

        assert tomllib.loads(result) == data
        # The new header goes before the config table and its comment, so the
        # comment still sits right above the table it explains.
        assert result.index("[tool.splent]\n") < result.index("# Why each value")
        assert (
            "# Why each value is what it is.\n[tool.splent.config]\n"
            "MAX_UPLOAD_MB = 5  # agreed with ops\n"
        ) in result

    def test_a_table_really_written_with_dotted_keys_is_still_refused(self):
        text = '[tool]\nsplent.features = ["a"]\n'
        data = tomllib.loads(text)
        data["tool"]["splent"]["distributions"] = {"a": "a-alice"}
        with pytest.raises(TomlEditError, match="dotted keys"):
            edit_toml(text, data)

    def test_dotted_keys_at_the_top_level_are_still_refused(self):
        text = 'tool.splent.features = ["a"]\n'
        data = tomllib.loads(text)
        data["tool"]["splent"]["features_dev"] = ["b"]
        with pytest.raises(TomlEditError, match="dotted keys"):
            edit_toml(text, data)


class TestReplacedEntries:
    def test_a_removed_entry_does_not_hand_its_comment_to_a_new_one(self):
        text = (
            "[tool.splent]\nfeatures = [\n"
            '    "splent_io/splent_feature_a",  # about a\n'
            '    "splent_io/splent_feature_b",\n'
            '    "splent_io/splent_feature_c",\n'
            "]\n"
        )
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"] = [
            "splent_io/splent_feature_z",
            "splent_io/splent_feature_c",
        ]

        result = edit_toml(text, data)

        assert tomllib.loads(result) == data
        assert "# about a" not in result

    def test_one_for_one_keeps_the_comment_with_its_entry(self):
        text = '[tool.splent]\nfeatures = [\n    "a@v1",  # pinned\n    "b",\n]\n'
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"] = ["a@v2", "b"]
        assert edit_toml(text, data) == text.replace("a@v1", "a@v2")

    def test_an_inline_list_replaced_by_a_shorter_one(self):
        text = '[tool.splent]\nfeatures = ["a", "b"]  # inline\n'
        data = tomllib.loads(text)
        data["tool"]["splent"]["features"] = ["z"]
        result = edit_toml(text, data)
        assert tomllib.loads(result) == data
        assert result.endswith("  # inline\n")


class TestLineEndings:
    def test_a_crlf_file_keeps_its_line_endings(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        crlf = TEXT.replace("\n", "\r\n").encode()
        path.write_bytes(crlf)
        data = _data()
        _splent(data)["features"].append("splent_io/splent_feature_team")
        _splent(data)["distributions"] = {"splent_feature_x": "x-alice"}

        write_toml(path, data)

        raw = path.read_bytes()
        assert tomllib.loads(raw.decode()) == data
        assert raw.count(b"\n") == raw.count(b"\r\n"), raw
        assert b"\r\r" not in raw
        for line in crlf.split(b"\r\n"):
            assert line in raw
        assert raw.startswith(crlf[: crlf.index(b"[tool.splent]")])
