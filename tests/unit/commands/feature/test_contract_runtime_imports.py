"""importlib.import_module with a name built at run time, and under a guard.

The scan read the module given to import_module only when it was a literal
or a module-level constant, so ``f"splent_io.splent_feature_x.{module}"``
and a name the function binds named no feature at all, optional or not.
And a call under an ``if`` that asks whether the product has the feature
(``"splent_feature_x" in current_app.extensions``) was read as a hard
dependency, although it runs only where the feature is there. The feature's
own segment spelled out is now enough, and such a guard makes it optional.
A check of importlib.util.find_spec still does not: an installed package is
not a feature the product loads.
"""

from splent_cli.commands.feature.feature_release import (
    _named_features,
    infer_contract,
)

NAME = "splent_feature_demo"


def _source(root, text):
    src = root / NAME / "src" / "splent_io" / NAME
    src.mkdir(parents=True)
    (src / "services.py").write_text(text)


def _requires(root):
    contract = infer_contract(
        str(root / NAME),
        "splent_io",
        NAME,
        service_map={},
        table_map={},
        signal_map={},
        slot_map={},
        config_map={},
        blueprint_map={},
    )
    return contract["requires_features"], contract["requires_features_optional"]


class TestANameBuiltAtRunTime:
    def test_an_f_string_that_spells_the_feature_out(self, tmp_path):
        _source(
            tmp_path,
            "import importlib\n"
            "def load(module):\n"
            '    return importlib.import_module(f"splent_io.splent_feature_notes.{module}")\n',
        )
        assert _requires(tmp_path) == (["notes"], [])

    def test_a_constant_inside_an_f_string(self, tmp_path):
        _source(
            tmp_path,
            "import importlib\n"
            'SHOP = "splent_feature_shop"\n'
            "def load():\n"
            "    try:\n"
            '        return importlib.import_module(f"splent_io.{SHOP}")\n'
            "    except ImportError:\n"
            "        return None\n",
        )
        assert _requires(tmp_path) == ([], ["shop"])

    def test_a_name_the_function_binds(self, tmp_path):
        _source(
            tmp_path,
            "from importlib import import_module\n"
            "def load(module):\n"
            '    qualified = f"splent_io.splent_feature_notes.{module}"\n'
            "    try:\n"
            "        return import_module(qualified)\n"
            "    except ModuleNotFoundError:\n"
            "        return None\n",
        )
        assert _requires(tmp_path) == ([], ["notes"])

    def test_a_concatenation(self, tmp_path):
        _source(
            tmp_path,
            "import importlib\n"
            "def load(module):\n"
            '    return importlib.import_module("splent_io.splent_feature_notes." + module)\n',
        )
        assert _requires(tmp_path) == (["notes"], [])

    def test_a_feature_only_known_at_run_time_names_none(self, tmp_path):
        _source(
            tmp_path,
            "import importlib\n"
            "def load(name, module_name):\n"
            '    importlib.import_module(f"splent_io.splent_feature_{name}.models")\n'
            '    importlib.import_module(f"splent_io.splent_feature_notes{name}")\n'
            "    importlib.import_module(module_name)\n",
        )
        assert _requires(tmp_path) == ([], [])

    def test_whole_segments_only(self):
        assert _named_features("splent_io.splent_feature_notes.models", NAME) == {
            "notes"
        }
        assert _named_features("splent_io.splent_feature_notes\0", NAME) == set()
        assert _named_features(f"splent_io.{NAME}.services", NAME) == set()


class TestAGuardThatAsksForTheFeature:
    def test_an_import_module_under_one_is_optional(self, tmp_path):
        _source(
            tmp_path,
            "import importlib\n"
            "from flask import current_app\n"
            "def load():\n"
            '    if "splent_feature_notes" in current_app.extensions:\n'
            '        return importlib.import_module("splent_io.splent_feature_notes.services")\n',
        )
        assert _requires(tmp_path) == ([], ["notes"])

    def test_through_a_constant_and_with_and(self, tmp_path):
        _source(
            tmp_path,
            "import importlib\n"
            'NOTES = "splent_feature_notes"\n'
            "def load(features, ready):\n"
            "    if ready and NOTES in features:\n"
            '        return importlib.import_module(f"splent_io.{NOTES}")\n',
        )
        assert _requires(tmp_path) == ([], ["notes"])

    def test_the_else_of_not_in(self, tmp_path):
        _source(
            tmp_path,
            "import importlib\n"
            "def load(features):\n"
            '    if "splent_feature_notes" not in features:\n'
            "        return None\n"
            "    else:\n"
            '        return importlib.import_module("splent_io.splent_feature_notes")\n',
        )
        assert _requires(tmp_path) == ([], ["notes"])

    def test_an_import_statement_under_one_is_optional(self, tmp_path):
        _source(
            tmp_path,
            "def load(app):\n"
            '    if "splent_feature_notes" in app.extensions:\n'
            "        from splent_io.splent_feature_notes.services import NotesService\n"
            "        return NotesService\n",
        )
        assert _requires(tmp_path) == ([], ["notes"])

    def test_a_guard_on_another_feature_proves_nothing(self, tmp_path):
        _source(
            tmp_path,
            "import importlib\n"
            "def load(features):\n"
            '    if "splent_feature_shop" in features:\n'
            '        importlib.import_module("splent_io.splent_feature_notes")\n'
            '    if "splent_feature_shop" in features or True:\n'
            '        importlib.import_module("splent_io.splent_feature_shop")\n',
        )
        assert _requires(tmp_path) == (["notes", "shop"], [])

    def test_one_hard_use_anywhere_keeps_it_required(self, tmp_path):
        _source(
            tmp_path,
            "import importlib\n"
            "from splent_io.splent_feature_notes import models\n"
            "def load(features):\n"
            '    if "splent_feature_notes" in features:\n'
            '        importlib.import_module("splent_io.splent_feature_notes.services")\n',
        )
        assert _requires(tmp_path) == (["notes"], [])
