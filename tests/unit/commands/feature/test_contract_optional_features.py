"""requires.features_optional: what a rewrite keeps, and what the scan infers.

A rewrite of the contract (feature:contract --write, feature:release) used
to drop every optional dependency the scan could not find, and the scan only
found service_proxy calls inside a tolerant try. captcha_image, profile,
careers and a dozen others declare theirs by hand, and lost them on every
release.

The scan now also reads the three other ways a feature uses another one only
when the product has it: importing it by name inside a tolerant try,
listening to one of its signals, and filling one of its template slots.
"""

import tomllib

from click.testing import CliRunner

from splent_cli.commands.feature.feature_contract import feature_contract
from splent_cli.commands.feature.feature_release import (
    build_signal_map,
    build_slot_map,
    infer_contract,
    write_contract,
)

NAME = "splent_feature_demo"


def _src(root):
    src = root / NAME / "src" / "splent_io" / NAME
    src.mkdir(parents=True)
    return src


def _infer(root, *, signals=None, slots=None, services=None):
    return infer_contract(
        str(root / NAME),
        "splent_io",
        NAME,
        service_map=services or {},
        table_map={},
        signal_map=signals or {},
        slot_map=slots or {},
    )


def _requires(contract):
    return contract["requires_features"], contract["requires_features_optional"]


def _written_requires(path):
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return data["tool"]["splent"]["contract"]["requires"]


PYPROJECT = f"""[project]
name = "{NAME}"
version = "0.1.0"

[tool.splent.contract]
description = "Demo"

[tool.splent.contract.requires]
features = []
features_optional = ["careers", "comments"]
"""


class TestARewriteKeepsTheWrittenOptionalList:
    def test_hand_written_entries_survive_a_write(self, tmp_path):
        src = _src(tmp_path)
        (src / "__init__.py").write_text("")
        path = tmp_path / NAME / "pyproject.toml"
        path.write_text(PYPROJECT)

        write_contract(str(path), _infer(tmp_path), NAME)

        assert _written_requires(path)["features_optional"] == ["careers", "comments"]

    def test_inferred_entries_are_added_to_them(self, tmp_path):
        src = _src(tmp_path)
        (src / "signals.py").write_text(
            "from splent_framework.signals.signal_utils import connect_signal\n"
            '@connect_signal("signup-submitting", "splent_feature_demo")\n'
            "def check(sender, **kw):\n"
            "    pass\n"
        )
        path = tmp_path / NAME / "pyproject.toml"
        path.write_text(PYPROJECT)

        contract = _infer(tmp_path, signals={"signup-submitting": "signup"})
        write_contract(str(path), contract, NAME)

        assert _written_requires(path)["features_optional"] == [
            "careers",
            "comments",
            "signup",
        ]

    def test_an_entry_that_became_required_leaves_the_list(self, tmp_path):
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "from splent_io.splent_feature_careers.models import Offer\n"
        )
        path = tmp_path / NAME / "pyproject.toml"
        path.write_text(PYPROJECT)

        write_contract(str(path), _infer(tmp_path), NAME)

        requires = _written_requires(path)
        assert requires["features"] == ["careers"]
        assert requires["features_optional"] == ["comments"]

    def test_its_specifier_moves_with_it(self, tmp_path):
        """A floor written on an optional entry was lost when the code
        came to require that feature."""
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "from splent_io.splent_feature_careers.models import Offer\n"
        )
        path = tmp_path / NAME / "pyproject.toml"
        path.write_text(
            PYPROJECT.replace(
                '["careers", "comments"]', '["careers>=0.2.0", "comments"]'
            )
        )

        write_contract(str(path), _infer(tmp_path), NAME)

        requires = _written_requires(path)
        assert requires["features"] == ["careers>=0.2.0"]
        assert requires["features_optional"] == ["comments"]

    def test_a_specifier_written_in_features_wins_over_the_optional_one(self, tmp_path):
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "from splent_io.splent_feature_careers.models import Offer\n"
        )
        path = tmp_path / NAME / "pyproject.toml"
        path.write_text(
            PYPROJECT.replace("features = []", 'features = ["careers>=0.3.0"]').replace(
                '["careers", "comments"]', '["careers>=0.2.0", "comments"]'
            )
        )

        write_contract(str(path), _infer(tmp_path), NAME)

        assert _written_requires(path)["features"] == ["careers>=0.3.0"]


class TestTheDryRunShowsWhatTheWriteKeeps:
    def _workspace(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("SPLENT_APP", "test_app")
        (tmp_path / "test_app").mkdir()
        src = _src(tmp_path)
        (src / "__init__.py").write_text("")
        path = tmp_path / NAME / "pyproject.toml"
        path.write_text(PYPROJECT)
        return path

    def test_the_dry_run_does_not_report_them_as_removed(self, tmp_path, monkeypatch):
        self._workspace(tmp_path, monkeypatch)

        result = CliRunner().invoke(feature_contract, [NAME])

        assert result.exit_code == 0, result.output
        assert "- requires.features_optional" not in result.output
        assert (
            "Preserving requires.features_optional the scan does not find: "
            "careers, comments" in result.output
        )

    def test_write_keeps_them(self, tmp_path, monkeypatch):
        path = self._workspace(tmp_path, monkeypatch)

        result = CliRunner().invoke(feature_contract, [NAME, "--write"])

        assert result.exit_code == 0, result.output
        assert _written_requires(path)["features_optional"] == ["careers", "comments"]


class TestImportedByName:
    def test_inside_a_tolerant_try_it_is_optional(self, tmp_path):
        src = _src(tmp_path)
        (src / "hooks.py").write_text(
            "import importlib\n"
            "def f():\n"
            "    try:\n"
            '        admin = importlib.import_module("splent_io.splent_feature_admin.hooks")\n'
            "    except Exception:\n"
            "        pass\n"
        )
        assert _requires(_infer(tmp_path)) == ([], ["admin"])

    def test_a_module_constant_and_a_handler_that_returns_first(self, tmp_path):
        """profile's form of it: it raises again only for another module."""
        src = _src(tmp_path)
        (src / "__init__.py").write_text(
            "import importlib\n"
            '_SIGNUP_FORMS = "splent_io.splent_feature_signup.forms"\n'
            "def _signup_forms():\n"
            "    try:\n"
            "        return importlib.import_module(_SIGNUP_FORMS)\n"
            "    except ModuleNotFoundError as e:\n"
            "        if e.name and _SIGNUP_FORMS.startswith(e.name):\n"
            "            return None\n"
            "        raise\n"
        )
        assert _requires(_infer(tmp_path)) == ([], ["signup"])

    def test_from_importlib_import_import_module(self, tmp_path):
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "from importlib import import_module\n"
            "try:\n"
            '    mail = import_module("splent_io.splent_feature_mail.services")\n'
            "except ImportError:\n"
            "    mail = None\n"
        )
        assert _requires(_infer(tmp_path)) == ([], ["mail"])

    def test_the_frameworks_optional_lookups_are_optional(self, tmp_path):
        src = _src(tmp_path)
        (src / "__init__.py").write_text(
            "from splent_framework.optional import optional_attr, optional_module\n"
            'LEGAL = "splent_io.splent_feature_legal.registry"\n'
            "def f():\n"
            "    registry = optional_module(LEGAL)\n"
            '    gate = optional_attr("splent_io.splent_feature_profile.gates", "open")\n'
        )
        assert _requires(_infer(tmp_path)) == ([], ["legal", "profile"])

    def test_outside_a_try_it_is_required(self, tmp_path):
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "import importlib\n"
            'auth = importlib.import_module("splent_io.splent_feature_auth.models")\n'
        )
        assert _requires(_infer(tmp_path)) == (["auth"], [])

    def test_a_handler_that_always_raises_makes_it_required(self, tmp_path):
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "import importlib\n"
            "try:\n"
            '    auth = importlib.import_module("splent_io.splent_feature_auth")\n'
            "except ImportError as e:\n"
            '    raise RuntimeError("auth is required") from e\n'
        )
        assert _requires(_infer(tmp_path)) == (["auth"], [])

    def _handler_with_a_loop(self, tmp_path, loop_body, loop_else=""):
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "import importlib\n"
            "def load(paths):\n"
            "    try:\n"
            '        return importlib.import_module("splent_io.splent_feature_auth")\n'
            "    except ImportError:\n"
            "        for path in paths:\n"
            f"            {loop_body}\n"
            + (f"        else:\n            {loop_else}\n" if loop_else else "")
            + "        raise\n"
        )
        return _requires(_infer(tmp_path))

    def test_a_break_in_a_loop_of_the_handler_only_leaves_the_loop(self, tmp_path):
        """The raise after the loop still runs, so nothing is tolerated."""
        assert self._handler_with_a_loop(tmp_path, "break") == (["auth"], [])

    def test_a_continue_in_a_loop_of_the_handler_only_leaves_the_loop(self, tmp_path):
        assert self._handler_with_a_loop(tmp_path, "continue") == (["auth"], [])

    def test_a_break_in_a_while_of_the_handler_only_leaves_the_loop(self, tmp_path):
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "import importlib\n"
            "try:\n"
            '    auth = importlib.import_module("splent_io.splent_feature_auth")\n'
            "except ImportError:\n"
            "    while True:\n"
            "        break\n"
            "    raise\n"
        )
        assert _requires(_infer(tmp_path)) == (["auth"], [])

    def test_a_return_in_a_loop_of_the_handler_leaves_it(self, tmp_path):
        assert self._handler_with_a_loop(tmp_path, "return None") == ([], ["auth"])

    def test_a_continue_in_the_loops_else_leaves_the_handler(self, tmp_path):
        """A loop's else belongs to the loop around the try."""
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "import importlib\n"
            "def load(names, paths):\n"
            "    for name in names:\n"
            "        try:\n"
            '            importlib.import_module("splent_io.splent_feature_auth")\n'
            "        except ImportError:\n"
            "            for path in paths:\n"
            "                pass\n"
            "            else:\n"
            "                continue\n"
            "            raise\n"
        )
        assert _requires(_infer(tmp_path)) == ([], ["auth"])

    def test_a_find_spec_check_does_not_make_it_optional(self, tmp_path):
        """Only a tolerant try does, as the contract page says."""
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "import importlib\n"
            "import importlib.util\n"
            'if importlib.util.find_spec("splent_io.splent_feature_mail"):\n'
            '    mail = importlib.import_module("splent_io.splent_feature_mail")\n'
        )
        assert _requires(_infer(tmp_path)) == (["mail"], [])

    def test_its_own_package_and_unknown_modules_are_ignored(self, tmp_path):
        src = _src(tmp_path)
        (src / "tasks.py").write_text(
            "import importlib\n"
            "def load(module_name):\n"
            "    importlib.import_module(module_name)\n"
            '    importlib.import_module("splent_io.splent_feature_demo.tasks")\n'
        )
        assert _requires(_infer(tmp_path)) == ([], [])


class TestSignalsOfAnotherFeature:
    def test_listening_to_one_is_optional(self, tmp_path):
        src = _src(tmp_path)
        (src / "signals.py").write_text(
            '@connect_signal("contact-submitting", "splent_feature_demo")\n'
            "def check(sender, **kw):\n"
            "    pass\n"
        )
        contract = _infer(tmp_path, signals={"contact-submitting": "contact"})
        assert _requires(contract) == ([], ["contact"])

    def test_outside_signals_py_too(self, tmp_path):
        src = _src(tmp_path)
        (src / "__init__.py").write_text(
            'connect_signal("user-registered", "splent_feature_demo")(handler)\n'
        )
        contract = _infer(tmp_path, signals={"user-registered": "auth"})
        assert _requires(contract) == ([], ["auth"])

    def test_its_own_and_unknown_signals_are_not_dependencies(self, tmp_path):
        src = _src(tmp_path)
        (src / "signals.py").write_text(
            'demo_done = define_signal("demo-done", "splent_feature_demo")\n'
            '@connect_signal("demo-done", "splent_feature_demo")\n'
            "def a(sender, **kw):\n"
            "    pass\n"
            '@connect_signal("nobody-sends-this", "splent_feature_demo")\n'
            "def b(sender, **kw):\n"
            "    pass\n"
        )
        contract = _infer(tmp_path, signals={"demo-done": "other"})
        assert _requires(contract) == ([], [])

    def test_a_required_feature_is_not_listed_twice(self, tmp_path):
        src = _src(tmp_path)
        (src / "signals.py").write_text(
            "from splent_io.splent_feature_auth.models import User\n"
            '@connect_signal("user-registered", "splent_feature_demo")\n'
            "def a(sender, **kw):\n"
            "    pass\n"
        )
        contract = _infer(tmp_path, signals={"user-registered": "auth"})
        assert _requires(contract) == (["auth"], [])


class TestSlotsOfAnotherFeature:
    def test_filling_one_is_optional(self, tmp_path):
        src = _src(tmp_path)
        (src / "hooks.py").write_text(
            'register_template_hook("signup.form_fields", widget, order=900)\n'
        )
        contract = _infer(tmp_path, slots={"signup.form_fields": "signup"})
        assert _requires(contract) == ([], ["signup"])

    def test_the_products_layout_slots_are_not_dependencies(self, tmp_path):
        src = _src(tmp_path)
        (src / "hooks.py").write_text(
            'register_template_hook("layout.scripts", scripts)\n'
        )
        contract = _infer(tmp_path, slots={"layout.scripts": "theme"})
        assert _requires(contract) == ([], [])

    def test_its_own_slots_are_not_dependencies(self, tmp_path):
        src = _src(tmp_path)
        (src / "templates" / "demo").mkdir(parents=True)
        (src / "templates" / "demo" / "index.html").write_text(
            '{% for hook in get_template_hooks("demo.index.extra") %}{% endfor %}'
        )
        (src / "hooks.py").write_text('register_template_hook("demo.index.extra", x)\n')
        contract = _infer(tmp_path, slots={"demo.index.extra": "other"})
        assert _requires(contract) == ([], [])


def _feature_dir(ws, short, *, signals="", template=""):
    name = f"splent_feature_{short}"
    pkg = ws / name / "src" / "splent_io" / name
    pkg.mkdir(parents=True)
    (ws / name / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n\n[tool.splent.contract]\n'
    )
    if signals:
        (pkg / "signals.py").write_text(signals)
    if template:
        (pkg / "templates").mkdir()
        (pkg / "templates" / "page.html").write_text(template)


def _slots(*names):
    return "".join(f'{{{{ render_template_hooks("{n}") }}}}' for n in names)


class TestTheMapsAreBuiltOncePerWorkspace:
    """Each map reads the sources and templates of every feature in reach,
    and was built again for every contract inferred."""

    def _count(self, monkeypatch, fr):
        built = []
        for name in ("build_signal_map", "build_slot_map"):
            real = getattr(fr, name)

            def counting(workspace, facts=None, real=real, name=name):
                built.append((name, workspace))
                return real(workspace, facts)

            monkeypatch.setattr(fr, name, counting)
        return built

    def test_once_for_many_contracts(self, tmp_path, monkeypatch):
        from splent_cli.commands.feature import feature_release as fr

        built = self._count(monkeypatch, fr)
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        _feature_dir(tmp_path, "signup", template=_slots("signup.form_fields"))
        src = _src(tmp_path)
        (src / "hooks.py").write_text(
            'register_template_hook("signup.form_fields", widget)\n'
        )

        for _ in range(3):
            contract = infer_contract(
                str(tmp_path / NAME), "splent_io", NAME, service_map={}, table_map={}
            )
            assert _requires(contract) == ([], ["signup"])

        assert sorted(built) == [
            ("build_signal_map", str(tmp_path)),
            ("build_slot_map", str(tmp_path)),
        ]

    def test_again_for_another_workspace(self, tmp_path, monkeypatch):
        from splent_cli.commands.feature import feature_release as fr

        built = self._count(monkeypatch, fr)
        for ws in (tmp_path / "a", tmp_path / "b"):
            ws.mkdir()
            monkeypatch.setenv("WORKING_DIR", str(ws))
            _src(ws)
            infer_contract(
                str(ws / NAME), "splent_io", NAME, service_map={}, table_map={}
            )

        assert sorted(w for _, w in built) == [
            str(tmp_path / "a"),
            str(tmp_path / "a"),
            str(tmp_path / "b"),
            str(tmp_path / "b"),
        ]

    def test_the_workspace_is_the_one_the_context_gives(self, tmp_path, monkeypatch):
        from splent_cli.commands.feature import feature_release as fr
        from splent_cli.services import context

        built = self._count(monkeypatch, fr)
        monkeypatch.setattr(context, "workspace_in_reach", lambda: tmp_path)
        monkeypatch.setenv("WORKING_DIR", str(tmp_path / "elsewhere"))
        _src(tmp_path)

        infer_contract(
            str(tmp_path / NAME), "splent_io", NAME, service_map={}, table_map={}
        )

        assert {w for _, w in built} == {str(tmp_path)}

    def test_without_a_workspace_nothing_is_printed(
        self, tmp_path, monkeypatch, capsys
    ):
        """context.workspace() said "Workspace not found" for every map of
        every contract inferred out of a workspace."""
        from splent_cli.commands.feature import feature_release as fr

        built = self._count(monkeypatch, fr)
        monkeypatch.setenv("WORKING_DIR", str(tmp_path / "nowhere"))
        _src(tmp_path)

        contract = infer_contract(str(tmp_path / NAME), "splent_io", NAME)

        assert _requires(contract) == ([], [])
        assert built == []
        out = capsys.readouterr()
        assert out.out == "" and out.err == ""


class TestMaps:
    def test_signals_map_to_the_feature_that_defines_them(self, tmp_path):
        _feature_dir(
            tmp_path, "signup", signals='s = define_signal("signup-submitting", "x")\n'
        )
        _feature_dir(tmp_path, "one", signals='a = define_signal("shared", "x")\n')
        _feature_dir(tmp_path, "two", signals='b = define_signal("shared", "x")\n')

        assert build_signal_map(str(tmp_path)) == {"signup-submitting": "signup"}

    def test_a_signal_a_snapshot_contract_declares(self, tmp_path):
        snap = tmp_path / ".splent_cache" / "features" / "splent_io"
        snap = snap / "splent_feature_comments@v1.0.0"
        snap.mkdir(parents=True)
        (snap / "pyproject.toml").write_text(
            '[tool.splent.contract.provides]\nsignals = ["comment-submitting"]\n'
        )
        assert build_signal_map(str(tmp_path)) == {"comment-submitting": "comments"}

    def test_slots_map_to_the_feature_whose_templates_open_them(self, tmp_path):
        _feature_dir(tmp_path, "signup", template=_slots("signup.form_fields"))
        _feature_dir(tmp_path, "public", template=_slots("home.hero"))
        _feature_dir(tmp_path, "theme", template=_slots("layout.scripts"))

        assert build_slot_map(str(tmp_path)) == {
            "home.hero": "public",
            "signup.form_fields": "signup",
        }

    def test_a_slot_several_open_belongs_to_the_one_it_names(self, tmp_path):
        _feature_dir(tmp_path, "auth", template=_slots("auth.login.providers"))
        _feature_dir(tmp_path, "signup_x", template=_slots("auth.login.providers"))
        _feature_dir(tmp_path, "a", template=_slots("shared.slot"))
        _feature_dir(tmp_path, "b", template=_slots("shared.slot"))

        assert build_slot_map(str(tmp_path)) == {"auth.login.providers": "auth"}
