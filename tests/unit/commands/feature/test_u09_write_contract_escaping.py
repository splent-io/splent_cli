"""write_contract writes valid TOML for any value it preserves or infers.

The preserved fields (description, category, tags, env, features_manual,
routes_manual) used to be emitted with bare f-strings: a quote or a backslash
gave an invalid pyproject, the release committed it, and the next run read
nothing, fell back to defaults and dropped every preserved field silently.
"""

import tomllib
from pathlib import Path

import click
import pytest

from splent_cli.commands.feature.feature_release import write_contract

NAME = "splent_feature_x"

AWKWARD = 'say "hi" to C:\\temp\\new\tand é'


def _contract(**over):
    base = {
        "archetype": "full",
        "routes": ["/x"],
        "blueprints": ["x_bp"],
        "models": [],
        "commands": [],
        "hooks": [],
        "services": [],
        "signals": [],
        "translations": [],
        "docker": [],
        "requires_features": [],
        "requires_features_optional": [],
        "env_vars": [],
        "requires_signals": [],
        "extensible_services": [],
        "extensible_templates": [],
        "extensible_models": [],
        "extensible_hooks": [],
        "extensible_routes": True,
        "docker_contract": {},
    }
    base.update(over)
    return base


def _pyproject(tmp_path, contract_toml: str) -> Path:
    path = tmp_path / "pyproject.toml"
    path.write_text(f'[project]\nname = "{NAME}"\nversion = "1.0.0"\n\n{contract_toml}')
    return path


def _contract_of(path: Path) -> dict:
    return tomllib.loads(path.read_text())["tool"]["splent"]["contract"]


PRESERVED = (
    "[tool.splent.contract]\n"
    'description = "say \\"hi\\" to C:\\\\temp\\\\new\\tand é"\n'
    'category = "a \\"quoted\\" \\\\ category"\n'
    'tags = ["x\\"y", "back\\\\slash"]\n'
    'env = "dev"\n'
    "\n[tool.splent.contract.provides]\n"
    'routes = ["/x"]\n'
    'routes_manual = ["/<path:\\"p\\">", "/c\\\\d"]\n'
    "\n[tool.splent.contract.requires]\n"
    "features = []\n"
    'features_manual = ["media"]\n'
)


class TestRoundTrip:
    def test_write_contract_round_trips_quotes_and_backslashes(self, tmp_path):
        path = _pyproject(tmp_path, PRESERVED)
        assert _contract_of(path)["description"] == AWKWARD

        write_contract(str(path), _contract(), NAME)

        c = _contract_of(path)
        assert c["description"] == AWKWARD
        assert c["category"] == 'a "quoted" \\ category'
        assert c["tags"] == ['x"y', "back\\slash"]
        assert c["env"] == "dev"

    def test_a_second_write_keeps_every_preserved_field(self, tmp_path):
        path = _pyproject(tmp_path, PRESERVED)
        write_contract(str(path), _contract(), NAME)
        first = path.read_text()

        write_contract(str(path), _contract(), NAME)

        assert path.read_text() == first
        c = _contract_of(path)
        assert c["description"] == AWKWARD
        assert c["requires"]["features_manual"] == ["media"]

    def test_write_contract_preserves_env_and_routes_manual(self, tmp_path):
        path = _pyproject(tmp_path, PRESERVED)

        write_contract(str(path), _contract(routes=["/x", "/y"]), NAME)

        c = _contract_of(path)
        assert c["env"] == "dev"
        manual = ['/<path:"p">', "/c\\d"]
        assert c["provides"]["routes_manual"] == sorted(manual)
        assert c["provides"]["routes"] == sorted(["/x", "/y", *manual])
        assert c["requires"]["features"] == ["media"]

    def test_inferred_values_are_escaped_too(self, tmp_path):
        path = _pyproject(tmp_path, "")
        weird = 'a"b\\c'

        write_contract(
            str(path),
            _contract(
                routes=[f"/{weird}"],
                env_vars=["API_KEY"],
                docker=[f"docker-compose.{weird}.yml"],
                docker_contract={
                    "services": [weird],
                    "ports": ['8080:"80"'],
                    "volumes": [],
                    "networks": [],
                    "build": True,
                    "healthcheck": False,
                    "depends_on_services": [],
                },
            ),
            NAME,
        )

        c = _contract_of(path)
        assert c["provides"]["routes"] == [f"/{weird}"]
        assert c["provides"]["docker"] == [f"docker-compose.{weird}.yml"]
        assert c["docker"]["services"] == [weird]
        assert c["docker"]["ports"] == ['8080:"80"']
        assert c["description"] == f"{NAME} feature"


class TestUnreadableFile:
    def test_write_contract_refuses_unparseable_pyproject(self, tmp_path):
        path = _pyproject(
            tmp_path,
            "[tool.splent.contract]\n"
            'description = "broken "quote""\n'
            'category = "kept"\n'
            "\n[tool.splent.contract.requires]\n"
            'features_manual = ["media"]\n',
        )
        before = path.read_text()

        with pytest.raises(click.ClickException) as exc:
            write_contract(str(path), _contract(), NAME)

        assert "not valid TOML" in exc.value.message
        assert path.read_text() == before
