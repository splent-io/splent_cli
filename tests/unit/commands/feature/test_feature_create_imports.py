"""feature:create writes no import of a module it does not write.

``--type service`` wrote the services.py of a full feature, which imports
the feature's repositories module, and a service feature has no models and
no repositories: the new feature's package did not import.
"""

import ast
import subprocess
import sys

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_create import FEATURE_TYPES, make_feature

_CHOWN = "splent_cli.commands.feature.feature_create.os.chown"
PACKAGE = "src/splent_io/splent_feature_demo"
OWN = "splent_io.splent_feature_demo"


@pytest.fixture
def create(workspace, monkeypatch):
    monkeypatch.setattr(_CHOWN, lambda *a, **k: None)

    def run(*args):
        result = CliRunner().invoke(
            make_feature, ["splent-io/splent_feature_demo", "--no-git", *args]
        )
        assert result.exit_code == 0, result.output
        return workspace / "splent_feature_demo" / PACKAGE

    return run


def _own_imports(package):
    """``(file, module)`` for each import of the feature's own modules."""
    found = []
    for path in sorted(package.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                f"{OWN}."
            ):
                found.append((path.relative_to(package), node.module))
    return found


@pytest.mark.parametrize("feature_type", FEATURE_TYPES)
def test_every_own_import_names_a_module_the_scaffold_wrote(create, feature_type):
    package = create("--type", feature_type)

    for path, module in _own_imports(package):
        rel = module.removeprefix(f"{OWN}.").replace(".", "/")
        assert (package / f"{rel}.py").is_file() or (
            package / rel / "__init__.py"
        ).is_file(), f"{path} imports {module}, which feature:create did not write"


def test_a_service_feature_has_a_service_without_a_repository(create):
    package = create("--type", "service")

    assert not (package / "repositories.py").exists()
    source = (package / "services.py").read_text()
    assert "repositories" not in source
    namespace = {}
    exec(compile(source, "services.py", "exec"), namespace)
    assert isinstance(namespace["DemoService"](), namespace["DemoService"])


def test_a_service_feature_imports(create):
    package = create("--type", "service")
    src = package.parents[1]

    result = subprocess.run(
        [sys.executable, "-c", f"import {OWN}.services, {OWN}"],
        cwd=src,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
