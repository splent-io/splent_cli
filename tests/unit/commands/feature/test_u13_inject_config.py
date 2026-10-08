"""feature:inject-config never replaces a working config.py with a broken one.

The scanner used to read a default with a lazy regex, so a default that is a
call (``os.getcwd()``) lost its closing parenthesis and one that is a name
(``DEFAULT_INDEX_URL``) was copied into a file that never imports it. It
only recognised its own ``"KEY": ...`` style, so a hand-written config.py
counted as declaring nothing and was regenerated, losing what only it read.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_contract as fc
from splent_cli.commands.feature import feature_inject_config as fic
from splent_cli.commands.feature.feature_inject_config import (
    feature_inject_config,
    read_config_env_vars,
)

NAME = "splent_feature_probe"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    return tmp_path


@pytest.fixture
def src(ws):
    pkg = ws / NAME / "src" / "splent_io" / NAME
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    return pkg


def _invoke(*args):
    return CliRunner().invoke(feature_inject_config, [NAME, *args])


def _load(config_path):
    """Run the generated inject_config against a stand-in app."""
    namespace = {}
    exec(compile(config_path.read_text(), str(config_path), "exec"), namespace)

    class App:
        config = {}

    namespace["inject_config"](App)
    return App.config


MARKETPLACE_STYLE = '''"""Hand-written configuration."""

import os

DEFAULT_INDEX_URL = "https://example.org/index.json"


def inject_config(app):
    app.config.setdefault(
        "SPLENT_INDEX_URL", os.getenv("SPLENT_INDEX_URL", DEFAULT_INDEX_URL)
    )
    app.config.setdefault(
        "SPLENT_INDEX_TTL_SECONDS",
        int(os.getenv("SPLENT_INDEX_TTL_SECONDS", "60")),
    )
'''


class TestGeneratedCodeIsValid:
    def test_nested_call_default_generates_valid_python(self, src):
        (src / "services.py").write_text(
            "import os\n"
            "DEFAULT_INDEX_URL = 'x'\n"
            'BASE = os.getenv("WORKING_DIR", os.getcwd())\n'
            'URL = os.getenv("PROBE_INDEX_URL", DEFAULT_INDEX_URL)\n'
            'TTL = os.getenv("PROBE_TTL", str(30))\n'
            'FLAG = os.environ.get("PROBE_FLAG", "true")\n'
            'NEED = os.environ["PROBE_NEED"]\n'
        )

        result = _invoke()

        assert result.exit_code == 0, result.output
        config_path = src / "config.py"
        text = config_path.read_text()
        compile(text, str(config_path), "exec")
        assert 'os.getenv("WORKING_DIR", os.getcwd())' in text
        assert 'os.getenv("PROBE_TTL", str(30))' in text
        # A name the generated file cannot see is not copied as code.
        assert '"PROBE_INDEX_URL": os.getenv("PROBE_INDEX_URL")' in text
        assert "PROBE_INDEX_URL" in result.output
        config = _load(config_path)
        assert set(config) == {
            "PROBE_FLAG",
            "PROBE_INDEX_URL",
            "PROBE_NEED",
            "PROBE_TTL",
            "WORKING_DIR",
        }
        assert config["PROBE_FLAG"] is True

    def test_inject_config_refuses_invalid_output(self, src, monkeypatch):
        (src / "routes.py").write_text('import os\nX = os.getenv("PROBE_X", "a")\n')
        monkeypatch.setattr(fic, "_generate_config", lambda *a: "def broken(:\n")

        result = _invoke()

        assert result.exit_code == 1
        assert not (src / "config.py").exists()
        assert "not valid Python" in result.output


class TestExistingConfigIsRespected:
    def test_existing_setdefault_style_detected(self, src):
        (src / "services.py").write_text(
            'import os\nURL = os.getenv("SPLENT_INDEX_URL", "x")\n'
        )
        (src / "config.py").write_text(MARKETPLACE_STYLE)

        result = _invoke()

        assert result.exit_code == 0, result.output
        assert "already up to date" in result.output
        assert (src / "config.py").read_text() == MARKETPLACE_STYLE

    def test_hand_written_config_is_not_overwritten_without_force(self, src):
        (src / "services.py").write_text(
            'import os\nA = os.getenv("SPLENT_INDEX_URL", "x")\n'
            'B = os.getenv("PROBE_NEW", "y")\n'
        )
        (src / "config.py").write_text(MARKETPLACE_STYLE)

        result = _invoke()

        assert result.exit_code == 1
        assert "--force" in result.output
        assert (src / "config.py").read_text() == MARKETPLACE_STYLE

    def test_force_overwrites_a_hand_written_config(self, src):
        (src / "services.py").write_text('import os\nB = os.getenv("PROBE_NEW", "y")\n')
        (src / "config.py").write_text(MARKETPLACE_STYLE)

        result = _invoke("--force")

        assert result.exit_code == 0, result.output
        assert "PROBE_NEW" in _load(src / "config.py")

    def test_scaffold_config_is_filled_without_force(self, src):
        (src / "config.py").write_text(
            '"""probe feature configuration."""\n\n'
            "import os  # noqa: F401\n\n\n"
            "def inject_config(app):\n"
            "    app.config.update(\n"
            "        {\n"
            "            # Add your feature's env vars here\n"
            "        }\n"
            "    )\n"
        )
        (src / "routes.py").write_text('import os\nX = os.getenv("PROBE_X", "a")\n')

        result = _invoke()

        assert result.exit_code == 0, result.output
        assert _load(src / "config.py") == {"PROBE_X": "a"}

    def test_generated_config_is_updated_without_force(self, src):
        (src / "routes.py").write_text('import os\nX = os.getenv("PROBE_X", "a")\n')
        assert _invoke().exit_code == 0
        (src / "routes.py").write_text(
            'import os\nX = os.getenv("PROBE_X", "a")\nY = os.getenv("PROBE_Y", "5")\n'
        )

        result = _invoke()

        assert result.exit_code == 0, result.output
        assert _load(src / "config.py") == {"PROBE_X": "a", "PROBE_Y": 5}


class TestSharedDetection:
    def test_reads_every_call_style(self, tmp_path):
        path = tmp_path / "config.py"
        path.write_text(
            MARKETPLACE_STYLE
            + '\nZ = os.environ["PROBE_Z"]\nW = os.environ.get("PROBE_W")\n'
        )
        assert read_config_env_vars(path) == {
            "SPLENT_INDEX_URL",
            "SPLENT_INDEX_TTL_SECONDS",
            "PROBE_Z",
            "PROBE_W",
        }

    def test_contract_does_not_prompt_for_vars_a_setdefault_config_reads(
        self, src, monkeypatch, capsys
    ):
        (src / "config.py").write_text(MARKETPLACE_STYLE)
        asked = []
        monkeypatch.setattr(fc.click, "confirm", lambda *a, **k: asked.append(a))

        fc._check_config_py(
            src.parents[2],
            "splent_io",
            NAME,
            {"env_vars": ["SPLENT_INDEX_URL", "SPLENT_INDEX_TTL_SECONDS"]},
        )

        assert asked == []
        assert "missing" not in capsys.readouterr().out
