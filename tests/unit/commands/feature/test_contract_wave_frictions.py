"""feature:contract: a guarded import is optional, a provider registration
is a service, a rewrite keeps the comments, and --write never blocks on a
prompt without a terminal."""

import tomllib

from click.testing import CliRunner

from splent_cli.commands.feature import feature_release
from splent_cli.commands.feature.feature_contract import feature_contract
from splent_cli.commands.feature.feature_release import (
    build_service_map,
    infer_contract,
    write_contract,
)

NAME = "splent_feature_demo"


def _src(root, name=NAME):
    src = root / name / "src" / "splent_io" / name
    src.mkdir(parents=True)
    return src


def _infer(root):
    return infer_contract(
        str(root / NAME),
        "splent_io",
        NAME,
        service_map={},
        table_map={},
        signal_map={},
        slot_map={},
    )


def _contract(path):
    with open(path, "rb") as f:
        return tomllib.load(f)["tool"]["splent"]["contract"]


class TestAStaticImportInATolerantTry:
    """profile imported orcid inside try/except ImportError, and the contract
    said profile requires orcid."""

    def test_it_is_optional(self, tmp_path):
        (_src(tmp_path) / "services.py").write_text(
            "try:\n"
            "    from splent_io.splent_feature_orcid.services import OrcidService\n"
            "except ImportError:\n"
            "    OrcidService = None\n"
        )
        contract = _infer(tmp_path)
        assert contract["requires_features"] == []
        assert contract["requires_features_optional"] == ["orcid"]

    def test_a_plain_import_of_a_module_also_counts(self, tmp_path):
        (_src(tmp_path) / "routes.py").write_text(
            "try:\n"
            "    import splent_io.splent_feature_media.models as media\n"
            "except ModuleNotFoundError:\n"
            "    media = None\n"
        )
        assert _infer(tmp_path)["requires_features_optional"] == ["media"]

    def test_a_handler_that_raises_again_keeps_it_required(self, tmp_path):
        (_src(tmp_path) / "services.py").write_text(
            "try:\n"
            "    from splent_io.splent_feature_auth.models import User\n"
            "except ImportError as e:\n"
            '    raise RuntimeError("auth is required") from e\n'
        )
        contract = _infer(tmp_path)
        assert contract["requires_features"] == ["auth"]
        assert contract["requires_features_optional"] == []

    def test_a_handler_for_something_else_keeps_it_required(self, tmp_path):
        (_src(tmp_path) / "services.py").write_text(
            "try:\n"
            "    from splent_io.splent_feature_auth.models import User\n"
            "except ValueError:\n"
            "    User = None\n"
        )
        assert _infer(tmp_path)["requires_features"] == ["auth"]

    def test_imported_outside_a_try_as_well_it_is_required(self, tmp_path):
        src = _src(tmp_path)
        (src / "services.py").write_text(
            "try:\n"
            "    from splent_io.splent_feature_auth.models import User\n"
            "except ImportError:\n"
            "    User = None\n"
        )
        (src / "routes.py").write_text("from splent_io.splent_feature_auth import x\n")
        contract = _infer(tmp_path)
        assert contract["requires_features"] == ["auth"]
        assert contract["requires_features_optional"] == []


class TestAProviderRegistration:
    """zenodo registers ZenodoProvider through dataset's
    register_deposition_provider, and its contract did not provide it."""

    INIT = (
        "from splent_io.splent_feature_dataset.publication import "
        "register_deposition_provider\n"
        "from splent_io.splent_feature_demo.provider import DemoProvider\n"
        "def init_feature(app):\n"
        '    register_service(app, "DemoService", DemoService)\n'
        "    register_deposition_provider(app, DemoProvider)\n"
        "    register_oauth_provider(app, build_provider(app.config))\n"
    )

    def test_the_class_it_hands_over_is_a_provided_service(self, tmp_path):
        (_src(tmp_path) / "__init__.py").write_text(self.INIT)
        contract = _infer(tmp_path)
        assert contract["services"] == ["DemoProvider", "DemoService"]
        assert contract["extensible_services"] == ["DemoProvider", "DemoService"]

    def test_the_service_map_knows_who_provides_it(self, tmp_path):
        src = _src(tmp_path)
        (src / "__init__.py").write_text(self.INIT)
        (tmp_path / NAME / "pyproject.toml").write_text(
            '[project]\nname = "x"\n\n[tool.splent.contract]\n'
        )
        assert build_service_map(str(tmp_path))["DemoProvider"] == "demo"

    def test_a_provider_built_in_the_call_is_not_named(self, tmp_path):
        (_src(tmp_path) / "__init__.py").write_text(
            "def init_feature(app):\n"
            "    register_oauth_provider(app, github_provider(app.config))\n"
        )
        assert _infer(tmp_path)["services"] == []


PYPROJECT = f"""[project]
name = "{NAME}"
version = "0.1.0"

# ── Feature Contract (auto-generated) ────────────────────────────────────────
[tool.splent.contract]
# What the marketplace shows.
description = "Demo"

[tool.splent.contract.provides]
routes = []

# The requirements, as the scan and the maintainer see them.
[tool.splent.contract.requires]
features = []
# media stores the photos through its admin screen, which no import shows.
features_manual = ["media"]
env_vars = []  # none: the feature reads no variable
signals  = []

# Comments about the configuration stay too.
[tool.splent.config]
DEMO = "x"
"""


class TestARewriteKeepsTheComments:
    def test_they_stay_above_and_after_what_they_are_about(self, tmp_path):
        (_src(tmp_path) / "__init__.py").write_text("")
        path = tmp_path / NAME / "pyproject.toml"
        path.write_text(PYPROJECT)

        write_contract(str(path), _infer(tmp_path), NAME)

        text = path.read_text()
        assert (
            "# media stores the photos through its admin screen, which no import "
            'shows.\nfeatures_manual = ["media"]\n'
        ) in text
        assert "env_vars = []  # none: the feature reads no variable\n" in text
        assert (
            "# The requirements, as the scan and the maintainer see them.\n"
            "[tool.splent.contract.requires]\n"
        ) in text
        assert '# What the marketplace shows.\ndescription = "Demo"\n' in text
        assert (
            "# Comments about the configuration stay too.\n[tool.splent.config]" in text
        )
        # Written once, and still a valid pyproject.
        assert text.count("# media stores the photos") == 1
        assert _contract(path)["requires"]["features_manual"] == ["media"]

    def test_a_second_rewrite_changes_nothing(self, tmp_path):
        (_src(tmp_path) / "__init__.py").write_text("")
        path = tmp_path / NAME / "pyproject.toml"
        path.write_text(PYPROJECT)

        write_contract(str(path), _infer(tmp_path), NAME)
        once = path.read_text()
        write_contract(str(path), _infer(tmp_path), NAME)

        assert path.read_text() == once

    def test_a_hash_inside_a_string_is_not_a_comment(self, tmp_path):
        (_src(tmp_path) / "__init__.py").write_text("")
        path = tmp_path / NAME / "pyproject.toml"
        path.write_text(
            PYPROJECT.replace('description = "Demo"', 'description = "Demo #1"')
        )

        write_contract(str(path), _infer(tmp_path), NAME)

        assert _contract(path)["description"] == "Demo #1"
        assert 'description = "Demo #1"\n' in path.read_text()


class TestWriteWithoutATerminal:
    """--write asked whether to run feature:inject-config, and without a
    terminal click.confirm aborted the command."""

    def _workspace(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("SPLENT_APP", "test_app")
        (tmp_path / "test_app").mkdir()
        (_src(tmp_path) / "services.py").write_text(
            "import os\nKEY = os.getenv('DEMO_KEY')\n"
        )
        (tmp_path / NAME / "pyproject.toml").write_text(
            f'[project]\nname = "{NAME}"\nversion = "0.1.0"\n\n[tool.splent.contract]\n'
        )

    def test_it_is_not_asked_and_says_how_to_run_it(self, tmp_path, monkeypatch):
        self._workspace(tmp_path, monkeypatch)
        monkeypatch.setattr(feature_release, "_interactive", lambda: False)
        import splent_cli.commands.feature.feature_contract as mod

        monkeypatch.setattr(mod, "_interactive", lambda: False)

        result = CliRunner().invoke(feature_contract, [NAME, "--write"])

        assert result.exit_code == 0, result.output
        assert "Not asked without a terminal" in result.output
        assert f"splent feature:inject-config {NAME}" in result.output
        assert not (tmp_path / NAME / "src" / "splent_io" / NAME / "config.py").exists()

    def test_the_flag_runs_it_without_asking(self, tmp_path, monkeypatch):
        self._workspace(tmp_path, monkeypatch)
        import splent_cli.commands.feature.feature_contract as mod
        import splent_cli.commands.feature.feature_inject_config as inject_mod

        monkeypatch.setattr(mod, "_interactive", lambda: False)
        ran = []
        monkeypatch.setattr(
            inject_mod.feature_inject_config,
            "callback",
            lambda **kwargs: ran.append(kwargs),
        )

        result = CliRunner().invoke(
            feature_contract, [NAME, "--write", "--inject-config"]
        )

        assert result.exit_code == 0, result.output
        assert ran and ran[0]["feature_ref"] == NAME

    def test_no_inject_config_never_runs_it(self, tmp_path, monkeypatch):
        self._workspace(tmp_path, monkeypatch)
        import splent_cli.commands.feature.feature_contract as mod

        monkeypatch.setattr(mod, "_interactive", lambda: True)
        result = CliRunner().invoke(
            feature_contract, [NAME, "--write", "--no-inject-config"]
        )

        assert result.exit_code == 0, result.output
        assert "Run feature:inject-config" not in result.output
