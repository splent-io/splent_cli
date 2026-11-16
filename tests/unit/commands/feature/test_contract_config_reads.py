"""The settings a feature reads from app.config are in its contract (P6).

The contract's requires.env_vars listed os.getenv and os.environ reads only,
so a setting read with current_app.config.get was invisible: auth's
AUTH_LANDING_ENDPOINT could only be found by reading routes.py, and no
product knew the knob existed. A key the feature sets itself, one another
feature sets, and the keys of Flask, the framework and its extensions are
not its parameters, and stay out.

They are listed in requires.config_keys, not among the env_vars:
check:product fails on every env_var a product leaves unset, and most of
these are read with a default, or are lists only a product's config.py can
set (theme's SITE_NAV).
"""

import ast
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_contract as fc
from splent_cli.commands.feature.feature_release import (
    _config_keys,
    build_config_map,
    config_reads,
    infer_contract,
    write_contract,
)


def _keys(code):
    return _config_keys(ast.parse(textwrap.dedent(code)))


def _feature(root: Path, name="splent_feature_demo", files=None):
    src = root / name / "src" / "splent_io" / name
    src.mkdir(parents=True)
    (root / name / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "0.1.0"\n\n[tool.splent.contract]\n'
    )
    for rel, code in (files or {}).items():
        (src / rel).write_text(textwrap.dedent(code))
    return root / name, src


class TestWhatCountsAsARead:
    def test_get_and_subscript_on_the_app_config(self):
        read, written = _keys(
            """
            from flask import current_app
            def view():
                a = current_app.config.get("DEMO_LANDING", "public.index")
                b = current_app.config["DEMO_LIMIT"]
                c = app.config.get("DEMO_TITLE")
                d = self.app.config["DEMO_COLOR"]
                e = flask.current_app.config.get("DEMO_FLAG")
            """
        )
        assert read == {
            "DEMO_LANDING",
            "DEMO_LIMIT",
            "DEMO_TITLE",
            "DEMO_COLOR",
            "DEMO_FLAG",
        }
        assert written == set()

    def test_a_module_constant_names_the_key(self):
        read, _ = _keys(
            """
            _KEY = "DEMO_LANDING"
            value = current_app.config.get(_KEY)
            """
        )
        assert read == {"DEMO_LANDING"}

    def test_writes_are_told_apart(self):
        read, written = _keys(
            """
            def inject_config(app):
                app.config["DEMO_A"] = os.getenv("DEMO_A")
                app.config.setdefault("DEMO_B", 1)
                app.config.update({"DEMO_C": 1}, DEMO_D=2)
                app.config.from_mapping({"DEMO_E": 3})
            """
        )
        assert read == set()
        assert written == {"DEMO_A", "DEMO_B", "DEMO_C", "DEMO_D", "DEMO_E"}

    def test_other_configs_and_lowercase_keys_are_not_settings(self):
        read, _ = _keys(
            """
            a = settings.config.get("DEMO_X")
            b = current_app.config.get("lowercase")
            c = current_app.config.get(name)
            d = config.get("DEMO_Y")
            """
        )
        assert read == set()


class TestTheContract:
    def test_a_config_read_is_a_config_key_not_an_env_var(self, tmp_path):
        root, _ = _feature(
            tmp_path,
            files={
                "routes.py": """
                    import os
                    def landing():
                        os.getenv("DEMO_TIMEOUT", "5")
                        return current_app.config.get("DEMO_LANDING", "public.index")
                """
            },
        )

        contract = infer_contract(
            str(root), "splent_io", root.name, service_map={}, config_map={}
        )

        assert contract["config_keys"] == ["DEMO_LANDING"]
        assert contract["env_vars"] == ["DEMO_TIMEOUT"]

    def test_a_declared_parameter_is_an_env_var(self, tmp_path):
        """The framework reads it from the environment for the feature, so
        no os.getenv is left to find, and a release that refreshed the
        contract dropped it from env_vars."""
        root, _ = _feature(
            tmp_path,
            files={
                "routes.py": """
                    def page():
                        return current_app.config["DEMO_LIMIT"]
                """
            },
        )
        pyproject = root / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text()
            + '[tool.splent.config_schema]\nDEMO_LIMIT = { type = "int" }\n'
        )

        contract = infer_contract(
            str(root), "splent_io", root.name, service_map={}, config_map={}
        )

        assert contract["env_vars"] == ["DEMO_LIMIT"]
        assert contract["config_keys"] == []

    def test_what_the_feature_sets_itself_comes_from_os_getenv(self, tmp_path):
        root, _ = _feature(
            tmp_path,
            files={
                "config.py": """
                    import os
                    def inject_config(app):
                        app.config.update({"DEMO_SIZE": int(os.getenv("DEMO_SIZE_RAW", "3")),
                                           "DEMO_MODE": os.getenv("DEMO_MODE", "a")})
                """,
                "routes.py": """
                    def view():
                        return current_app.config["DEMO_SIZE"], current_app.config["DEMO_MODE"]
                """,
            },
        )

        contract = infer_contract(
            str(root), "splent_io", root.name, service_map={}, config_map={}
        )

        # The environment variables, not the computed key.
        assert contract["env_vars"] == ["DEMO_MODE", "DEMO_SIZE_RAW"]
        assert contract["config_keys"] == []

    def test_the_framework_keys_are_not_the_features(self, tmp_path):
        root, _ = _feature(
            tmp_path,
            files={
                "throttle.py": """
                    key = current_app.config.get("SECRET_KEY")
                    testing = current_app.config["TESTING"]
                    uri = current_app.config["SQLALCHEMY_DATABASE_URI"]
                """
            },
        )

        contract = infer_contract(
            str(root), "splent_io", root.name, service_map={}, config_map={}
        )

        assert contract["env_vars"] == []
        assert contract["config_keys"] == []

    def test_a_key_another_feature_sets_is_that_features(self, tmp_path):
        _feature(
            tmp_path,
            "splent_feature_session_redis",
            files={
                "config.py": """
                    def inject_config(app):
                        app.config["SESSION_REDIS"] = make_client()
                """
            },
        )
        _, src = _feature(
            tmp_path,
            files={
                "routes.py": """
                    client = current_app.config.get("SESSION_REDIS")
                    landing = current_app.config.get("DEMO_LANDING")
                """
            },
        )

        others = build_config_map(str(tmp_path))

        assert others["SESSION_REDIS"] == frozenset({"session_redis"})
        assert config_reads(src, others) == {"DEMO_LANDING"}

    def test_its_own_writes_in_the_map_do_not_hide_its_reads(self, tmp_path):
        _, src = _feature(
            tmp_path,
            files={"routes.py": 'x = current_app.config.get("DEMO_LANDING")\n'},
        )
        others = {"DEMO_LANDING": frozenset({"demo"})}

        assert config_reads(src, others) == {"DEMO_LANDING"}


class TestADictTheConfigIsFilledFrom:
    """theme's inject_config fills a dict and copies it into app.config in
    a loop, so no key was spelled out at the write: SITE_NAME looked read
    and never set, by theme and by zenodo, which only reads it."""

    THEME_CONFIG = """
        import os
        def inject_config(app):
            site_name = os.getenv("SITE_NAME", "").strip()
            values = {}
            if site_name:
                values["SITE_NAME"] = site_name
            values.setdefault("SITE_TAGLINE", "")
            for key, value in values.items():
                app.config.setdefault(key, value)
    """

    def test_the_loop_sets_the_keys_of_the_dict(self):
        _, written = _keys(self.THEME_CONFIG)

        assert written == {"SITE_NAME", "SITE_TAGLINE"}

    def test_update_with_the_dict_too(self):
        _, written = _keys(
            """
            def inject_config(app):
                values = {"DEMO_A": 1}
                values["DEMO_B"] = 2
                extra = dict(DEMO_C=3)
                app.config.update(values)
                app.config.from_mapping(**extra)
            """
        )

        assert written == {"DEMO_A", "DEMO_B", "DEMO_C"}

    def test_a_dict_of_another_function_is_not_this_ones(self):
        _, written = _keys(
            """
            def defaults():
                values = {"DEMO_A": 1}
                return values
            def inject_config(app, values):
                for key, value in values.items():
                    app.config[key] = value
            """
        )

        assert written == set()

    def test_the_keys_are_themes_for_every_reader(self, tmp_path):
        _, theme = _feature(
            tmp_path,
            "splent_feature_theme",
            files={
                "config.py": self.THEME_CONFIG,
                "routes.py": """
                    name = current_app.config.get("SITE_NAME")
                    nav = current_app.config.get("SITE_NAV", [])
                """,
            },
        )
        _, zenodo = _feature(
            tmp_path,
            "splent_feature_zenodo",
            files={"services.py": 'x = current_app.config.get("SITE_NAME")\n'},
        )

        others = build_config_map(str(tmp_path))

        assert others["SITE_NAME"] == frozenset({"theme"})
        assert config_reads(zenodo, others) == set()
        # What only a product's config.py sets stays theme's parameter.
        assert config_reads(theme, others) == {"SITE_NAV"}


class TestTheExtensionKeys:
    def test_the_keys_of_the_extensions_the_framework_sets_up_are_left_out(
        self, tmp_path
    ):
        _, src = _feature(
            tmp_path,
            files={
                "config.py": """
                    def inject_config(app):
                        limit = app.config.get("WTF_CSRF_TIME_LIMIT", 3600)
                        kind = app.config.get("SESSION_TYPE")
                        echo = app.config.get("SQLALCHEMY_ECHO")
                        locale = app.config.get("BABEL_DEFAULT_LOCALE")
                        mine = app.config.get("DEMO_LIFETIME")
                """
            },
        )

        assert config_reads(src, {}) == {"DEMO_LIFETIME"}


class TestTheWrittenContract:
    def _write(self, tmp_path, config_keys):
        root, _ = _feature(tmp_path)
        pyproject = root / "pyproject.toml"
        maps = dict.fromkeys(
            ("service_map", "table_map", "signal_map", "slot_map", "config_map"), {}
        )
        contract = infer_contract(str(root), "splent_io", root.name, **maps)
        contract["env_vars"] = ["DEMO_TIMEOUT"]
        contract["config_keys"] = config_keys
        write_contract(str(pyproject), contract, "splent_feature_demo")
        import tomllib

        data = tomllib.loads(pyproject.read_text())
        return data["tool"]["splent"]["contract"]["requires"]

    def test_the_keys_are_listed_apart_from_the_env_vars(self, tmp_path):
        requires = self._write(tmp_path, ["DEMO_LANDING"])

        assert requires["env_vars"] == ["DEMO_TIMEOUT"]
        assert requires["config_keys"] == ["DEMO_LANDING"]

    def test_no_line_without_a_key(self, tmp_path):
        requires = self._write(tmp_path, [])

        assert "config_keys" not in requires


class TestWhatFeatureContractSays:
    def _run(self, fn):
        import click

        @click.command()
        def run():
            fn()

        return CliRunner().invoke(run)

    def test_the_keys_are_reported_without_offering_inject_config(
        self, tmp_path, monkeypatch
    ):
        """feature:inject-config writes os.getenv reads only, so it is not
        offered for a key read from app.config."""
        root, _ = _feature(
            tmp_path, files={"config.py": "def inject_config(app):\n    pass\n"}
        )
        monkeypatch.setattr(
            "click.confirm", lambda *a, **k: pytest.fail("must not offer")
        )
        inferred = {"env_vars": [], "config_keys": ["DEMO_LANDING"]}

        result = self._run(
            lambda: (
                fc._check_config_py(root, "splent_io", root.name, inferred),
                fc._report_config_keys(inferred),
            )
        )

        assert result.exit_code == 0, result.output
        assert "read from app.config that no feature sets" in result.output
        assert "DEMO_LANDING" in result.output
        assert "config.py is missing" not in result.output

    def test_a_list_is_not_sent_to_the_pyproject(self, tmp_path):
        """A line in [tool.splent.config] for theme's SITE_NAV, a list of
        tables, would stop product:env --merge (P5): the declared-config
        check asks for env vars only, and the note says where a list goes."""
        root, _ = _feature(tmp_path)
        inferred = {"env_vars": [], "config_keys": ["SITE_NAV"]}

        result = self._run(
            lambda: (
                fc._check_declared_config(root, inferred),
                fc._report_config_keys(inferred),
            )
        )

        assert "not declared in [tool.splent.config]" not in result.output
        assert "Add one line per variable" not in result.output
        assert "the only place for a list" in result.output


class TestParamReads:
    """param("feature", "KEY") is a read too, in Python and in templates,
    and a key the feature declares in [tool.splent.config_schema] is its
    own, set by the framework on its behalf."""

    def test_param_in_python(self):
        read, written = _keys(
            """
            from splent_framework.params import param, runtime
            LIMIT = "DEMO_LIMIT"
            def view():
                a = param("demo", "DEMO_GALLERY")
                b = runtime.param("demo", LIMIT)
            """
        )
        assert read == {"DEMO_GALLERY", "DEMO_LIMIT"}
        assert written == set()

    def test_param_in_a_template(self, tmp_path):
        root, src = _feature(tmp_path)
        (src / "templates").mkdir()
        (src / "templates" / "page.html").write_text(
            "{% if param('media', 'MEDIA_PUBLIC_GALLERY') %}x{% endif %}"
        )
        assert config_reads(src) == {"MEDIA_PUBLIC_GALLERY"}

    def test_a_declared_parameter_is_not_a_requirement(self, tmp_path):
        root, src = _feature(
            tmp_path,
            files={
                "__init__.py": (
                    "from splent_framework.params import param\n"
                    "def f():\n"
                    '    return param("demo", "DEMO_GALLERY"), param("x", "X_LIMIT")\n'
                )
            },
        )
        (root / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_demo"\nversion = "0.1.0"\n\n'
            "[tool.splent.contract]\n"
            '[tool.splent.config_schema]\nDEMO_GALLERY = { type = "bool" }\n'
        )
        contract = infer_contract(
            str(root), "splent_io", "splent_feature_demo", config_map={}
        )
        assert contract["config_keys"] == ["X_LIMIT"]

    def test_another_features_parameter_is_its_own(self, tmp_path):
        _feature(tmp_path, "splent_feature_media")
        (tmp_path / "splent_feature_media" / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_media"\n\n'
            "[tool.splent.contract]\n"
            '[tool.splent.config_schema]\nMEDIA_PUBLIC_GALLERY = { type = "bool" }\n'
        )
        assert build_config_map(str(tmp_path))["MEDIA_PUBLIC_GALLERY"] == {"media"}
