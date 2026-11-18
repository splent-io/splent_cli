"""The scanner under toml_edit reads TOML the way tomllib does.

edit_toml checks its own result against tomllib, so a scanner mistake there
ends as a refusal. array_strings and key_comments have no such check: a key
read with the wrong name or a string cut at the wrong quote goes out as a
wrong pin or a comment on the wrong setting. These tests read files full of
the cases a hand-written scanner gets wrong and compare with tomllib.
"""

import difflib
import tomllib

import pytest

from splent_cli.utils.toml_edit import (
    TomlEditError,
    array_strings,
    edit_toml,
    key_comments,
    write_toml,
)

TRICKY = '''\
"quoted \\"key\\"" = 1
'literal\\key' = 2
"caf\\u00e9" = 3
"tab\\there" = 4
"smile \\U0001F600" = 5
bare-key_9 = 6
"a.b" = 7
multi = """one "two" ""three"" four"""
extra = """ends in quotes"""""
literal = \'\'\'no \\escapes here\'\'\'
escaped = """an \\""" inside"""
hash = "a # and a ] inside"
single = 'a # [ ] , inside'
date = 1979-05-27T07:32:00Z
number = -1_000   # a comment
float = 3.14
flag = true
nested = { a = [1, "x,y"], b = { c = '}' } }

[t]
list = [
    "plain",  # first
    'single',
    """triple""",
    1,
    [2, "inner"],
    { k = "]" },
    "quote \\" inside",
    "backslash \\\\",
    "unicode \\u00f1",
    # a comment between entries
    "last",
]
inline = ["a", 'b',"c" , "d\\"e"]
empty = []
'''


def test_tricky_file_is_valid_toml():
    tomllib.loads(TRICKY)


def test_every_top_level_key_is_read_with_its_real_name():
    expected = {
        k for k, v in tomllib.loads(TRICKY).items() if not isinstance(v, dict)
    } | {"nested"}

    assert set(key_comments(TRICKY, ())) == expected


def test_strings_of_an_array_are_read_as_tomllib_reads_them():
    data = tomllib.loads(TRICKY)["t"]
    paths = {("t", "list"), ("t", "inline"), ("t", "empty")}

    found = array_strings(TRICKY, paths)

    single_line = [
        v for v in data["list"] if isinstance(v, str) and v != "triple"
    ] + data["inline"]
    assert [s.value for s in found] == single_line


def test_array_strings_span_exactly_their_quotes():
    for s in array_strings(TRICKY, {("t", "list"), ("t", "inline")}):
        written = TRICKY[s.start : s.end]
        assert written[0] == written[-1] == s.quote
        assert tomllib.loads(f"v = {written}")["v"] == s.value


def test_array_strings_skip_paths_not_asked_for():
    assert array_strings(TRICKY, {("t", "inline")})[0].path == ("t", "inline")
    assert array_strings(TRICKY, set()) == []


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_a_bom_and_crlf_do_not_change_what_is_read(ending):
    text = "﻿" + TRICKY.replace("\n", ending)

    assert set(key_comments(text, ())) == set(key_comments(TRICKY, ()))
    assert [s.value for s in array_strings(text, {("t", "inline")})] == [
        "a",
        "b",
        "c",
        'd"e',
    ]


def _changed_lines(before: str, after: str) -> list[str]:
    return [
        line
        for line in difflib.ndiff(before.splitlines(), after.splitlines())
        if line[:2] in ("- ", "+ ")
    ]


SCALARS = [
    ('quoted "key"', 10),
    ("literal\\key", 20),
    ("café", 30),
    ("tab\there", 40),
    ("smile \U0001f600", 50),
    ("bare-key_9", 60),
    ("a.b", 70),
    ("multi", "new"),
    ("extra", "new"),
    ("literal", "new"),
    ("escaped", "new"),
    ("hash", "new"),
    ("single", "new"),
    ("number", 5),
    ("float", 1.5),
    ("flag", False),
]


@pytest.mark.parametrize("key,value", SCALARS, ids=[k for k, _ in SCALARS])
def test_changing_a_value_rewrites_only_its_line(key, value):
    data = tomllib.loads(TRICKY)
    data[key] = value

    result = edit_toml(TRICKY, data)

    assert tomllib.loads(result) == data
    changed = _changed_lines(TRICKY, result)
    assert len(changed) == 2, changed


def test_a_trailing_comment_survives_a_value_change():
    data = tomllib.loads(TRICKY)
    data["number"] = 7

    assert "number = 7   # a comment\n" in edit_toml(TRICKY, data)


def test_a_single_quoted_value_keeps_its_quotes():
    data = tomllib.loads(TRICKY)
    data["single"] = "changed"

    assert "single = 'changed'\n" in edit_toml(TRICKY, data)


def test_a_single_quoted_value_that_cannot_stay_single_becomes_double():
    data = tomllib.loads(TRICKY)
    data["single"] = "it's"

    assert 'single = "it\'s"\n' in edit_toml(TRICKY, data)


def test_a_multi_line_string_becomes_a_basic_one():
    data = tomllib.loads(TRICKY)
    data["multi"] = "short"

    assert 'multi = "short"\n' in edit_toml(TRICKY, data)


class TestInsertLayout:
    def test_in_the_middle_of_a_multiline_list(self):
        text = 'xs = [\n  "a",  # one\n  "c",\n]\n'

        result = edit_toml(text, {"xs": ["a", "b", "c"]})

        assert result == 'xs = [\n  "a",  # one\n  "b",\n  "c",\n]\n'

    def test_after_the_last_entry_with_no_comma_and_a_comment(self):
        text = 'xs = [\n    "a"  # one\n]\n'

        result = edit_toml(text, {"xs": ["a", "b"]})

        assert result == 'xs = [\n    "a",  # one\n    "b",\n]\n'

    def test_after_the_last_line_of_a_file_without_a_final_newline(self):
        text = 'xs = [\n  "a"]'

        result = edit_toml(text, {"xs": ["a", "b"]})

        assert tomllib.loads(result) == {"xs": ["a", "b"]}
        assert result.startswith('xs = [\n  "a"')

    def test_in_the_middle_of_an_inline_list(self):
        result = edit_toml('xs = ["a", "c"]\n', {"xs": ["a", "b", "c"]})

        assert result == 'xs = ["a", "b", "c"]\n'

    def test_at_the_front_of_an_inline_list(self):
        result = edit_toml('xs = ["b"]\n', {"xs": ["a", "b"]})

        assert result == 'xs = ["a", "b"]\n'

    def test_at_the_front_of_a_multiline_list(self):
        result = edit_toml('xs = [\n    "b",\n]\n', {"xs": ["a", "b"]})

        assert result == 'xs = [\n    "a",\n    "b",\n]\n'

    def test_into_an_empty_multiline_list_indented_under_its_key(self):
        text = "[t]\n  xs = [\n  ]\n"

        result = edit_toml(text, {"t": {"xs": ["a", "b"]}})

        assert result == '[t]\n  xs = [\n      "a",\n      "b",\n  ]\n'

    def test_into_an_empty_inline_list(self):
        result = edit_toml("xs = [ ]\n", {"xs": ["a", "b"]})

        assert result == 'xs = ["a", "b"]\n'

    def test_new_entries_use_double_quotes(self):
        result = edit_toml("xs = ['a']\n", {"xs": ["a", "b"]})

        assert result == "xs = ['a', \"b\"]\n"


class TestRemoveLayout:
    def test_from_the_middle_of_an_inline_list(self):
        result = edit_toml('xs = ["a", "b", "c"]\n', {"xs": ["a", "c"]})

        assert result == 'xs = ["a", "c"]\n'

    def test_a_run_from_the_middle_of_a_multiline_list(self):
        text = 'xs = [\n  "a",\n  "b",  # gone\n  "c",\n  "d",\n]\n'

        result = edit_toml(text, {"xs": ["a", "d"]})

        assert result == 'xs = [\n  "a",\n  "d",\n]\n'

    def test_an_entry_that_shares_its_line_goes_alone(self):
        text = 'xs = [\n  "a", "b", "c",  # abc\n]\n'

        result = edit_toml(text, {"xs": ["a", "c"]})

        assert result == 'xs = [\n  "a", "c",  # abc\n]\n'

    def test_the_last_entry_of_a_shared_line_goes_with_its_comma(self):
        text = 'xs = [\n  "a", "b"\n]\n'

        result = edit_toml(text, {"xs": ["a"]})

        assert result == 'xs = [\n  "a"\n]\n'


class TestReplaceLayout:
    def test_two_entries_for_one_on_their_own_lines(self):
        text = 'xs = [\n  "a",\n  "b",  # about b\n  "c",  # about c\n]\n'

        result = edit_toml(text, {"xs": ["a", "x"]})

        assert result == 'xs = [\n  "a",\n  "x",\n]\n'

    def test_one_for_one_rewrites_between_the_quotes(self):
        text = 'xs = [\n  "a",  # about a\n]\n'

        result = edit_toml(text, {"xs": ["z"]})

        assert result == 'xs = [\n  "z",  # about a\n]\n'


class TestNewKeys:
    def test_a_key_lands_after_the_last_key_of_its_table(self):
        text = "[a]\nx = 1\n\n[b]\ny = 2\n"

        result = edit_toml(text, {"a": {"x": 1, "z": 3}, "b": {"y": 2}})

        assert result == "[a]\nx = 1\nz = 3\n\n[b]\ny = 2\n"

    def test_a_top_level_key_lands_before_the_first_table(self):
        text = "[a]\nx = 1\n"

        result = edit_toml(text, {"top": 1, "a": {"x": 1}})

        assert result == "top = 1\n[a]\nx = 1\n"

    def test_a_key_at_the_end_of_a_file_without_a_final_newline(self):
        result = edit_toml("x = 1", {"x": 1, "y": 2})

        assert result == "x = 1\ny = 2\n"

    def test_a_new_table_in_an_empty_file(self):
        assert edit_toml("", {"a": {"x": 1}}) == "[a]\nx = 1\n"

    def test_a_new_table_after_a_file_without_a_final_newline(self):
        result = edit_toml("x = 1", {"x": 1, "a": {"y": 2}})

        assert result == "x = 1\n\n[a]\ny = 2\n"

    def test_a_sub_table_lands_after_the_last_table_of_its_parent(self):
        text = "[a]\nx = 1\n\n[a.b]\ny = 2\n\n[c]\nz = 3\n"
        data = tomllib.loads(text)
        data["a"]["d"] = {"w": 4}

        result = edit_toml(text, data)

        assert result == ("[a]\nx = 1\n\n[a.b]\ny = 2\n\n[a.d]\nw = 4\n\n[c]\nz = 3\n")


class TestScannerRefusals:
    @pytest.mark.parametrize(
        "text,line",
        [
            ('a = 1\nb = "never closes\n', 2),
            ("a = 1\n\nb = '''never closes\n", 3),
            ('a = """never closes\n', 1),
            ("a = [1, 2\n", 2),
            ("a = 1\n'unclosed key = 2\n", 2),
            ("a = 'x' 2\n", 1),
            ("[t\na = 1\n", 1),
            ("a = { b = 1 c = 2 }\n", 1),
        ],
    )
    def test_names_the_line(self, text, line):
        with pytest.raises(TomlEditError, match=f"line {line} of the file"):
            key_comments(text, ())


class TestRunsOfEntries:
    def test_a_run_replaced_by_as_many_is_rewritten_in_place(self):
        result = edit_toml('xs = ["a", "b", "c", "d"]\n', {"xs": ["a", "x", "y", "d"]})

        assert result == 'xs = ["a", "x", "y", "d"]\n'

    def test_a_run_replaced_by_more_on_one_line(self):
        result = edit_toml(
            'xs = ["a", "b", "c", "d"]\n', {"xs": ["a", "x", "y", "z", "d"]}
        )

        assert result == 'xs = ["a", "x", "y", "z", "d"]\n'

    def test_a_run_replaced_by_fewer_on_one_line(self):
        result = edit_toml('xs = ["a", "b", "c", "d"]\n', {"xs": ["a", "x"]})

        assert result == 'xs = ["a", "x"]\n'


class TestQuoteStyle:
    def test_a_space_keeps_single_quotes(self):
        assert edit_toml("s = 'a'\n", {"s": "a b"}) == "s = 'a b'\n"

    def test_a_non_ascii_character_keeps_single_quotes(self):
        assert edit_toml("s = 'a'\n", {"s": "a\x80"}) == "s = 'a\x80'\n"

    def test_a_control_character_needs_double_quotes(self):
        assert edit_toml("s = 'a'\n", {"s": "a\x7f"}) == 's = "a\\u007f"\n'


class TestNewValues:
    def test_a_list_of_tables_is_written_inline_and_odd_keys_quoted(self):
        result = edit_toml("x = 1\n", {"x": 1, "deps": [{"name": "a"}], "my key": 2})

        assert result == 'x = 1\ndeps = [{ name = "a" }]\n"my key" = 2\n'

    def test_a_top_level_key_lands_after_a_leading_comment(self):
        result = edit_toml("# file comment\n\n[a]\nx = 1\n", {"top": 1, "a": {"x": 1}})

        assert result == "# file comment\n\ntop = 1\n[a]\nx = 1\n"

    @pytest.mark.parametrize("gap", ["", "\n"])
    def test_an_implied_table_header_is_set_off_by_one_blank_line(self, gap):
        text = f"x = 1\n{gap}[tool.splent.config]\na = 1\n"
        data = {"x": 1, "tool": {"splent": {"spl": "s", "config": {"a": 1}}}}

        result = edit_toml(text, data)

        assert result == (
            'x = 1\n\n[tool.splent]\nspl = "s"\n\n[tool.splent.config]\na = 1\n'
        )


class TestMessages:
    def test_a_refusal_names_the_table(self):
        with pytest.raises(TomlEditError, match=r"^tool\.splent is written"):
            edit_toml("[tool]\nsplent.x = 1\n", {"tool": {"splent": {"x": 1, "y": 2}}})

    def test_an_error_counts_a_leading_blank_line(self):
        with pytest.raises(TomlEditError, match="line 2 of the file"):
            key_comments("\nb = 'never\n", ())

    def test_write_toml_says_how_to_get_past_a_refusal(self, tmp_path):
        path = tmp_path / "pyproject.toml"
        path.write_text("[[a]]\nx = 1\n")

        with pytest.raises(TomlEditError, match="Make the change by hand"):
            write_toml(path, {"a": [{"x": 2}]})


def test_a_comment_on_the_first_line_documents_the_first_key():
    assert key_comments("# about k\nk = 1\n", ()) == {"k": "about k"}
