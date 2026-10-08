"""feature:hook:add and feature:hook:remove on the features people edit.

Both commands used to look only in .splent_cache/features/<ns>/<name>, so
they failed for every feature at the workspace root (where feature:create
puts it) and hook:add suggested feature:clone, which makes a pinned copy.
hook:remove rewrote every ``hooks =`` line in pyproject.toml, which wiped
[tool.splent.contract.extensible].hooks and broke multi-line arrays;
hook:add re-serialised the whole file, dropping every comment, and wrote
whatever slot and function name it was given into hooks.py.
"""

import ast
import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_hook_add import feature_hook_add
from splent_cli.commands.feature.feature_hook_remove import feature_hook_remove

NAME = "splent_feature_probe"

PYPROJECT = """[project]
name = "splent_feature_probe"
version = "1.0.0"

# ── Feature Contract (auto-generated) ──
# A comment that must survive.
[tool.splent.contract]
description = "Probe"

[tool.splent.contract.provides]
routes     = ["/probe"]
hooks      = ["layout.footer", "layout.nav"]  # trailing comment
services   = []

[tool.splent.contract.extensible]
# The slots this feature offers to refiners.
hooks     = ["layout.footer", "probe.form_footer"]
routes    = false
"""

HOOKS = """from splent_framework.hooks.template_hooks import register_template_hook


def footer():
    return "f"


def nav():
    return "n"


register_template_hook("layout.footer", footer)
register_template_hook("layout.nav", nav)
"""


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    return tmp_path


def _feature(root, pyproject=PYPROJECT, hooks=HOOKS):
    pkg = root / "src" / "splent_io" / NAME
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    if hooks is not None:
        (pkg / "hooks.py").write_text(hooks)
    (root / "pyproject.toml").write_text(pyproject)
    return root


def _legacy(ws):
    return ws / ".splent_cache" / "features" / "splent_io" / NAME


def _hooks_py(root):
    return root / "src" / "splent_io" / NAME / "hooks.py"


def _contract(root):
    with open(root / "pyproject.toml", "rb") as f:
        return tomllib.load(f)["tool"]["splent"]["contract"]


def _add(*args):
    return CliRunner().invoke(feature_hook_add, list(args))


def _remove(*args):
    return CliRunner().invoke(feature_hook_remove, [*args, "-y"])


class TestResolution:
    def test_hook_add_on_workspace_root_feature(self, ws):
        root = _feature(ws / NAME)

        result = _add(NAME, "layout.sidebar", "sidebar")

        assert result.exit_code == 0, result.output
        assert 'register_template_hook("layout.sidebar", sidebar)' in (
            _hooks_py(root).read_text()
        )
        assert "layout.sidebar" in _contract(root)["provides"]["hooks"]

    def test_hook_remove_on_workspace_root_feature(self, ws):
        root = _feature(ws / NAME)

        result = _remove(NAME, "layout.nav")

        assert result.exit_code == 0, result.output
        assert "layout.nav" not in _hooks_py(root).read_text()
        assert _contract(root)["provides"]["hooks"] == ["layout.footer"]

    def test_legacy_cache_copy_still_works(self, ws):
        root = _feature(ws / ".splent_cache" / "features" / "splent_io" / NAME)

        result = _add(NAME, "layout.sidebar", "sidebar")

        assert result.exit_code == 0, result.output
        assert "layout.sidebar" in _contract(root)["provides"]["hooks"]

    @pytest.mark.parametrize("command", [_add, _remove])
    def test_a_pinned_snapshot_is_refused(self, ws, command):
        snap = ws / ".splent_cache" / "features" / "splent_io" / f"{NAME}@v1.0.0"
        _feature(snap)
        args = ["layout.sidebar", "sidebar"] if command is _add else ["layout.nav"]

        result = command(f"{NAME}@v1.0.0", *args)

        assert result.exit_code == 1
        assert (snap / "pyproject.toml").read_text() == PYPROJECT
        assert _hooks_py(snap).read_text() == HOOKS

    def test_missing_feature_does_not_suggest_clone(self, ws):
        result = _add(NAME, "layout.sidebar", "sidebar")

        assert result.exit_code == 1
        assert "feature:clone" not in result.output
        assert "feature:create" in result.output


class TestHookAddContractEdit:
    def test_hook_add_preserves_comments(self, ws):
        root = _feature(ws / NAME)

        assert _add(NAME, "layout.sidebar", "sidebar").exit_code == 0

        text = (root / "pyproject.toml").read_text()
        assert "# A comment that must survive." in text
        assert "# The slots this feature offers to refiners." in text
        assert "# trailing comment" in text
        contract = _contract(root)
        assert contract["provides"]["hooks"] == [
            "layout.footer",
            "layout.nav",
            "layout.sidebar",
        ]
        assert contract["extensible"]["hooks"] == [
            "layout.footer",
            "probe.form_footer",
        ]

    def test_provides_without_hooks_key_gets_one(self, ws):
        root = _feature(
            ws / NAME,
            pyproject=PYPROJECT.replace(
                'hooks      = ["layout.footer", "layout.nav"]  # trailing comment\n',
                "",
            ),
        )

        assert _add(NAME, "layout.sidebar", "sidebar").exit_code == 0

        contract = _contract(root)
        assert contract["provides"]["hooks"] == ["layout.sidebar"]
        assert contract["provides"]["services"] == []
        assert contract["extensible"]["hooks"] == [
            "layout.footer",
            "probe.form_footer",
        ]

    def test_hooks_py_is_created_when_missing(self, ws):
        root = _feature(ws / NAME, hooks=None)

        result = _add(NAME, "layout.sidebar", "sidebar")

        assert result.exit_code == 0, result.output
        ast.parse(_hooks_py(root).read_text())


class TestHookAddValidation:
    """In the legacy cache location, which the old resolver reached too."""

    @pytest.mark.parametrize("function_name", ["x-y", "class", "1abc", ""])
    def test_hook_add_rejects_invalid_identifier(self, ws, function_name):
        root = _feature(_legacy(ws))

        result = _add(NAME, "layout.sidebar", function_name)

        assert result.exit_code != 0
        assert _hooks_py(root).read_text() == HOOKS
        assert (root / "pyproject.toml").read_text() == PYPROJECT

    @pytest.mark.parametrize("slot", ['bad"slot', "bad'slot", "bad\\slot", "a b"])
    def test_hook_add_rejects_unsafe_slot(self, ws, slot):
        root = _feature(_legacy(ws))

        result = _add(NAME, slot, "fine")

        assert result.exit_code != 0
        assert _hooks_py(root).read_text() == HOOKS
        assert (root / "pyproject.toml").read_text() == PYPROJECT

    def test_invalid_pyproject_leaves_hooks_py_untouched(self, ws):
        root = _feature(_legacy(ws), pyproject="[project\nname = 'broken'\n")

        result = _add(NAME, "layout.sidebar", "sidebar")

        assert result.exit_code != 0
        assert "Traceback" not in result.output
        assert _hooks_py(root).read_text() == HOOKS


class TestHookRemoveContractEdit:
    def test_hook_remove_only_touches_provides_hooks(self, ws):
        root = _feature(ws / NAME)

        assert _remove(NAME, "layout.footer").exit_code == 0

        text = (root / "pyproject.toml").read_text()
        assert "# A comment that must survive." in text
        assert "# The slots this feature offers to refiners." in text
        contract = _contract(root)
        assert contract["provides"]["hooks"] == ["layout.nav"]
        assert contract["extensible"]["hooks"] == [
            "layout.footer",
            "probe.form_footer",
        ]
        assert contract["provides"]["routes"] == ["/probe"]

    def test_hook_remove_multiline_array_stays_valid_toml(self, ws):
        multiline = PYPROJECT.replace(
            'hooks      = ["layout.footer", "layout.nav"]  # trailing comment\n',
            'hooks = [\n    "layout.footer",  # kept\n    "layout.nav",\n]\n',
        )
        root = _feature(ws / NAME, pyproject=multiline)

        result = _remove(NAME, "layout.nav")

        assert result.exit_code == 0, result.output
        contract = _contract(root)
        assert contract["provides"]["hooks"] == ["layout.footer"]
        assert contract["extensible"]["hooks"] == [
            "layout.footer",
            "probe.form_footer",
        ]


SHARED = """from splent_framework.hooks.template_hooks import register_template_hook


def cached(fn):
    return fn


@cached
def shared():
    return "s"


@cached
def solo():
    return "o"


def keep_me():
    return "k"


register_template_hook("y.one", shared)
register_template_hook("y.two", shared)
register_template_hook("y.solo", solo)
register_template_hook("y.keep", keep_me)
"""


class TestWithFunction:
    def test_with_function_keeps_shared_callback(self, ws):
        root = _feature(
            ws / NAME,
            pyproject=PYPROJECT.replace(
                '["layout.footer", "layout.nav"]', '["y.one", "y.two"]'
            ),
            hooks=SHARED,
        )

        result = _remove(NAME, "y.one", "--with-function")

        assert result.exit_code == 0, result.output
        text = _hooks_py(root).read_text()
        assert "def shared()" in text
        assert 'register_template_hook("y.two", shared)' in text
        assert 'register_template_hook("y.one"' not in text
        assert "still used" in result.output
        exec(compile(text, "hooks.py", "exec"), {"register_template_hook": print})

    def test_with_function_removes_its_decorators(self, ws):
        root = _feature(ws / NAME, hooks=SHARED)

        result = _remove(NAME, "y.solo", "--with-function")

        assert result.exit_code == 0, result.output
        text = _hooks_py(root).read_text()
        assert "def solo" not in text
        tree = ast.parse(text)
        keep = next(
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "keep_me"
        )
        assert keep.decorator_list == []
