"""env:set edits the workspace .env in place.

The .env scaffolded from .env.example is mostly comments that explain each
variable. update_env used to rebuild the file from a dict, which dropped every
comment and blank line, and it did not recognise an "export KEY=..." line, so
it appended a second definition with the new value next to the old one.
"""

from splent_cli.commands.env.env_set import load_env, update_env

ORIGINAL = """# Forge credentials
# create the token at git.splent.io
SPLENT_FORGE_USER=old

# PyPI
export TWINE_PASSWORD=pypi-old
WORKING_DIR=/workspace
"""


def _write(workspace, text):
    (workspace / ".env").write_text(text)


def _read(workspace):
    return (workspace / ".env").read_text()


class TestUpdateEnvKeepsTheFile:
    def test_comments_blank_lines_and_order_survive(self, workspace):
        _write(workspace, ORIGINAL)
        update_env({"SPLENT_FORGE_USER": "new"})
        assert _read(workspace) == ORIGINAL.replace(
            "SPLENT_FORGE_USER=old", "SPLENT_FORGE_USER=new"
        )

    def test_an_export_line_is_updated_in_place(self, workspace):
        _write(workspace, ORIGINAL)
        update_env({"TWINE_PASSWORD": "pypi-new"})
        content = _read(workspace)
        assert "export TWINE_PASSWORD=pypi-new\n" in content
        assert "pypi-old" not in content
        assert content.count("TWINE_PASSWORD=") == 1

    def test_a_new_variable_is_appended(self, workspace):
        _write(workspace, ORIGINAL)
        update_env({"TWINE_USERNAME": "__token__"})
        content = _read(workspace)
        assert content.startswith(ORIGINAL)
        assert content.endswith("TWINE_USERNAME=__token__\n")

    def test_duplicate_definitions_collapse_to_one(self, workspace):
        _write(workspace, "A=1\n# note\nA=2\nB=3\n")
        update_env({"A": "9"})
        assert _read(workspace) == "A=9\n# note\nB=3\n"

    def test_removed_keys_go_and_comments_stay(self, workspace):
        _write(workspace, ORIGINAL)
        removed = update_env({}, remove=("SPLENT_FORGE_USER", "MISSING"))
        assert removed == ["SPLENT_FORGE_USER"]
        content = _read(workspace)
        assert "SPLENT_FORGE_USER" not in content
        assert "# Forge credentials" in content

    def test_untouched_lines_are_kept_verbatim(self, workspace):
        text = 'KEY="line one\nline two"\nOTHER=x\n'
        _write(workspace, text)
        update_env({"OTHER": "y"})
        assert _read(workspace) == 'KEY="line one\nline two"\nOTHER=y\n'

    def test_creates_the_file_when_missing(self, workspace):
        update_env({"A": "1"})
        assert _read(workspace) == "A=1\n"


class TestLoadEnvReadsExportLines:
    def test_export_prefix_is_not_part_of_the_key(self, workspace):
        _write(workspace, ORIGINAL)
        env = load_env()
        assert env["TWINE_PASSWORD"] == "pypi-old"
        assert "export TWINE_PASSWORD" not in env


def test_the_shell_bootstrap_keeps_the_cwd_off_sys_path():
    from pathlib import Path

    script = Path(__file__).resolve().parents[4] / "scripts" / "setup_prompt.sh"
    assert "python3 -P -c" in script.read_text()
