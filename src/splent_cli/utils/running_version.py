"""The version of the CLI that is running.

An editable install records its version once, when it is installed, and the
checkout moves on with every release. So when the CLI runs from a checkout,
the checkout's pyproject.toml is the version; an installed wheel answers
through its metadata.
"""

import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def cli_version() -> str:
    import splent_cli

    pyproject = Path(splent_cli.__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject.is_file():
        try:
            project = tomllib.loads(pyproject.read_text()).get("project", {})
        except (OSError, tomllib.TOMLDecodeError):
            project = {}
        if project.get("name") == "splent_cli" and project.get("version"):
            return str(project["version"])
    try:
        return version("splent_cli")
    except PackageNotFoundError:
        return "dev"
