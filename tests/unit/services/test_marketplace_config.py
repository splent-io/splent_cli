"""The settings a feature declares, as the marketplace index carries them.

``config_declarations`` turns ``[tool.splent.config]`` into the ``config``
list of an index entry. The values come from tomllib and the help from the
comments above each key, which tomllib drops.
"""

import json

import pytest

from splent_cli.services import marketplace
from splent_cli.utils import toml_edit
from splent_cli.utils.toml_edit import TomlEditError, key_comments


def _config(text: str) -> list[dict]:
    return marketplace.config_declarations(text)


def _by_key(text: str) -> dict[str, dict]:
    return {item["key"]: item for item in _config(text)}


# ── Values ────────────────────────────────────────────────────────────


class TestValues:
    def test_each_type_as_the_environment_receives_it(self):
        settings = _by_key(
            "[tool.splent.config]\n"
            "NAV = true\n"
            "FOOTER = false\n"
            "LIMIT = 20\n"
            "RATIO = 0.5\n"
            'PATH = "search"\n'
            "LITERAL = 'C:\\dir'\n"
            'LOCALES = ["es", "en"]\n'
            "FLAGS = [true, 1]\n"
            'EMPTY = ""\n'
        )
        assert {k: v["default"] for k, v in settings.items()} == {
            "NAV": "true",
            "FOOTER": "false",
            "LIMIT": "20",
            "RATIO": "0.5",
            "PATH": "search",
            "LITERAL": "C:\\dir",
            "LOCALES": "es,en",
            "FLAGS": "true,1",
            "EMPTY": "",
        }
        assert not any(v["required"] for v in settings.values())

    def test_set_marks_a_required_value_with_no_default(self):
        settings = _by_key(
            '[tool.splent.config]\nSECRET = "<SET>"\nPADDED = " <SET> "\nNEAR = "<SET>x"\n'
        )
        assert settings["SECRET"] == {
            "key": "SECRET",
            "default": "",
            "required": True,
            "help": "",
        }
        assert settings["PADDED"]["required"] is True
        assert settings["NEAR"] == {
            "key": "NEAR",
            "default": "<SET>x",
            "required": False,
            "help": "",
        }

    def test_keys_keep_their_declaration_order(self):
        text = "[tool.splent.config]\nZ = 1\nA = 2\nM = 3\n"
        assert [item["key"] for item in _config(text)] == ["Z", "A", "M"]

    def test_values_that_never_reach_the_environment_are_left_out(self):
        text = (
            "[tool.splent.config]\n"
            "KEPT = 1\n"
            "TABLE = { a = 1 }\n"
            "DAY = 2026-10-10\n"
            "[tool.splent.config.sub]\n"
            "INNER = 2\n"
        )
        assert [item["key"] for item in _config(text)] == ["KEPT"]

    def test_no_config_table_is_an_empty_list(self):
        assert _config('[project]\nname = "x"\n') == []
        assert _config("[tool.splent.config]\n") == []
        assert _config("[tool.splent]\nconfig = 3\n") == []

    def test_the_parsed_data_is_used_when_given(self):
        text = "[tool.splent.config]\n# Help.\nA = 1\n"
        data = {"tool": {"splent": {"config": {"A": 1}}}}
        assert marketplace.config_declarations(text, data) == [
            {"key": "A", "default": "1", "required": False, "help": "Help."}
        ]

    def test_every_entry_serialises_to_json(self):
        text = '[tool.splent.config]\nA = 1.5\nB = ["x"]\nC = "<SET>"\n'
        assert json.loads(json.dumps(_config(text))) == _config(text)


# ── Help ──────────────────────────────────────────────────────────────


class TestHelp:
    def test_the_block_above_is_one_paragraph(self):
        settings = _by_key(
            "[tool.splent.config]\n"
            "# The shell the sign-in page renders in.\n"
            "#Empty means the admin shell,\n"
            "##   which a back office has.\n"
            "#\n"
            'LAYOUT = ""\n'
        )
        assert settings["LAYOUT"]["help"] == (
            "The shell the sign-in page renders in. Empty means the admin shell, "
            "which a back office has."
        )

    def test_a_blank_line_ends_the_block(self):
        settings = _by_key(
            "[tool.splent.config]\n"
            "# About the group below.\n"
            "\n"
            "A = 1\n"
            "# About B, first part.\n"
            "\n"
            "# About B.\n"
            "B = 2\n"
        )
        assert settings["A"]["help"] == ""
        assert settings["B"]["help"] == "About B."

    def test_a_comment_above_the_header_is_not_the_first_keys_help(self):
        settings = _by_key(
            "# ── Configuration ──\n"
            "# What this feature reads from the environment.\n"
            "[tool.splent.config]\n"
            "FIRST = 1\n"
            "# Second.\n"
            "SECOND = 2\n"
        )
        assert settings["FIRST"]["help"] == ""
        assert settings["SECOND"]["help"] == "Second."

    def test_a_comment_right_after_the_header_documents_the_first_key(self):
        settings = _by_key("[tool.splent.config]  # the table\n# First.\nFIRST = 1\n")
        assert settings["FIRST"]["help"] == "First."

    def test_a_trailing_comment_when_there_is_no_block(self):
        settings = _by_key(
            "[tool.splent.config]\n"
            "A = 300  # Seconds between two looks.\n"
            "# Above wins.\n"
            'B = "x" # trailing loses\n'
            "C = true\n"
        )
        assert settings["A"]["help"] == "Seconds between two looks."
        assert settings["B"]["help"] == "Above wins."
        assert settings["C"]["help"] == ""

    def test_a_previous_keys_trailing_comment_is_not_the_next_keys_help(self):
        settings = _by_key("[tool.splent.config]\nA = 1 # about A\nB = 2\n")
        assert settings["A"]["help"] == "about A"
        assert settings["B"]["help"] == ""

    def test_a_hash_or_an_equals_sign_inside_a_string_is_part_of_the_value(self):
        settings = _by_key(
            "[tool.splent.config]\n"
            'URL = "http://x/#a=b" # the url\n'
            "LIT = 'k=v # not a comment'\n"
            'ESC = "quote \\" # still text"\n'
        )
        assert settings["URL"]["default"] == "http://x/#a=b"
        assert settings["URL"]["help"] == "the url"
        assert settings["LIT"] == {
            "key": "LIT",
            "default": "k=v # not a comment",
            "required": False,
            "help": "",
        }
        assert settings["ESC"]["default"] == 'quote " # still text'
        assert settings["ESC"]["help"] == ""

    def test_a_comment_inside_a_multi_line_array_stays_there(self):
        settings = _by_key(
            "[tool.splent.config]\n"
            "# The locales offered.\n"
            "LOCALES = [\n"
            '    "es",  # Spanish first\n'
            "    # English after it\n"
            '    "en",\n'
            "]  # after the array\n"
            "NEXT = 1\n"
        )
        assert settings["LOCALES"]["default"] == "es,en"
        assert settings["LOCALES"]["help"] == "The locales offered."
        assert settings["NEXT"]["help"] == ""

    def test_the_trailing_comment_of_a_multi_line_array(self):
        settings = _by_key('[tool.splent.config]\nA = [\n  "x",\n] # the list\n')
        assert settings["A"]["help"] == "the list"

    def test_hash_lines_inside_a_multi_line_string_are_not_comments(self):
        settings = _by_key(
            "[tool.splent.config]\n"
            '# The banner.\nBANNER = """\n# not a comment\nline"""\n'
            "AFTER = 1\n"
            "LIT = '''\n# also text'''\n"
            "LAST = 2\n"
        )
        assert settings["BANNER"]["default"] == "# not a comment\nline"
        assert settings["BANNER"]["help"] == "The banner."
        assert settings["AFTER"]["help"] == ""
        assert settings["LIT"]["default"] == "# also text"
        assert settings["LAST"]["help"] == ""

    def test_quoted_keys(self):
        settings = _by_key(
            "[tool.splent.config]\n"
            '# Dotted name.\n"A.B" = 1\n'
            "# Literal name.\n'C=D' = 2\n"
            '"E\\u0046" = 3 # escaped\n'
        )
        assert settings["A.B"]["help"] == "Dotted name."
        assert settings["C=D"]["help"] == "Literal name."
        assert settings["EF"]["help"] == "escaped"

    def test_a_section_header_ends_the_table(self):
        text = (
            "[tool.splent.config]\n"
            "# Last.\n"
            "LAST = 1\n"
            "# About the next table.\n"
            "[tool.other]\n"
            "# Not a setting.\n"
            "OTHER = 2\n"
        )
        assert _config(text) == [
            {"key": "LAST", "default": "1", "required": False, "help": "Last."}
        ]

    def test_a_table_written_with_spaces_and_quotes_in_its_header(self):
        settings = _by_key('[ tool . splent . "config" ]\n# Help.\nA = 1\n')
        assert settings["A"]["help"] == "Help."

    def test_a_table_declared_from_its_parent_with_dotted_keys(self):
        settings = _by_key(
            "[tool.splent]\n"
            'cli_version = "1.29.0"\n'
            "# Through a dotted key.\n"
            "config.A = 1\n"
            "config.B = 2 # trailing\n"
        )
        assert settings["A"]["help"] == "Through a dotted key."
        assert settings["B"]["help"] == "trailing"

    def test_crlf_line_endings(self):
        text = "[tool.splent.config]\r\n# One.\r\n# Two.\r\nA = 1\r\n\r\nB = 2 # b\r\n"
        settings = _by_key(text)
        assert settings["A"]["help"] == "One. Two."
        assert settings["B"]["help"] == "b"

    def test_a_layout_the_scanner_cannot_read_costs_only_the_help(self, monkeypatch):
        def refuse(text, table):
            raise TomlEditError("unknown layout")

        monkeypatch.setattr(toml_edit, "key_comments", refuse)
        assert _config('[tool.splent.config]\n# Help.\nA = 1\nB = "<SET>"\n') == [
            {"key": "A", "default": "1", "required": False, "help": ""},
            {"key": "B", "default": "", "required": True, "help": ""},
        ]


# ── A real declaration ────────────────────────────────────────────────

AUTH_LIKE = """\
[project]
name = "splent_feature_auth"
version = "1.19.1"

[tool.splent.contract.requires]
features = []
env_vars = ["AUTH_LOGIN_LAYOUT", "AUTH_LOGIN_WINDOW_SECONDS", "AUTH_NAV_LOGIN"]
signals  = []

# ── Configuration ─────────────────────────────────────────────────────────
[tool.splent.config]
# "Log in" in the public header. A site where staff reach the panel by
# typing the URL turns it off.
AUTH_NAV_LOGIN = true
# The shell the sign-in page renders in. Empty means the admin shell.
AUTH_LOGIN_LAYOUT = ""
# The window the three budgets are counted over, in seconds.
AUTH_LOGIN_WINDOW_SECONDS = 900
# Shared by the web container and the agent.
AUTH_SECRET = "<SET>"
"""


def test_a_declaration_written_like_the_auth_feature():
    assert _config(AUTH_LIKE) == [
        {
            "key": "AUTH_NAV_LOGIN",
            "default": "true",
            "required": False,
            "help": '"Log in" in the public header. A site where staff reach the '
            "panel by typing the URL turns it off.",
        },
        {
            "key": "AUTH_LOGIN_LAYOUT",
            "default": "",
            "required": False,
            "help": "The shell the sign-in page renders in. Empty means the admin shell.",
        },
        {
            "key": "AUTH_LOGIN_WINDOW_SECONDS",
            "default": "900",
            "required": False,
            "help": "The window the three budgets are counted over, in seconds.",
        },
        {
            "key": "AUTH_SECRET",
            "default": "",
            "required": True,
            "help": "Shared by the web container and the agent.",
        },
    ]


# ── key_comments on its own ───────────────────────────────────────────


class TestKeyComments:
    def test_only_the_keys_written_directly_in_the_table(self):
        text = "[a]\n# x\nx = 1\n[a.b]\n# y\ny = 2\n[[a.list]]\n# z\nz = 3\n"
        assert key_comments(text, ("a",)) == {"x": "x"}
        assert key_comments(text, ("a", "b")) == {"y": "y"}
        assert key_comments(text, ("a", "list")) == {}

    def test_a_key_with_no_comment_maps_to_empty(self):
        assert key_comments("[t]\nk = 1\n", ("t",)) == {"k": ""}

    def test_a_file_that_opens_with_a_byte_order_mark(self):
        assert key_comments("\ufeff# Top.\nk = 1\n", ()) == {"k": "Top."}

    def test_text_the_scanner_cannot_read_raises(self):
        with pytest.raises(TomlEditError):
            key_comments("[t]\nk = \n", ("t",))
