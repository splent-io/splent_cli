"""The CI file of a feature, which runs its tests without a product.

It is the one of the host the feature lives on, and runs what the feature
declares: the servers of its docker compose file and nothing of the features
it requires, which the neutral app loads with their default configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from splent_cli.services import host_ci
from splent_cli.utils import project_toml
from splent_cli.utils.ci_services import feature_test_context
from splent_cli.utils.dependency_overrides import CLI_OVERRIDES
from splent_cli.utils.template_drift import (
    CI_RUFF_VERSION,
    generated_untouched,
    render_template,
)


@dataclass(frozen=True)
class CIFile:
    path: Path
    #: Its path in the feature.
    rel: str
    #: What splent would write.
    text: str
    #: What there is to say about the servers of its tests.
    messages: tuple[str, ...]

    @property
    def edited(self) -> bool:
        """Whether the file there is not one splent wrote, or was changed."""
        if not self.path.is_file():
            return False
        there = self.path.read_text(encoding="utf-8", errors="replace")
        return generated_untouched(there) is not True

    def write(self) -> str | None:
        """Write it and make the host read it. Returns what to tell the
        developer about that."""
        from splent_cli.utils.io_utils import atomic_write

        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(str(self.path), self.text)
        return host_ci.connect(self.path.parents[len(Path(self.rel).parts) - 1])


def ci_file(root: Path, name: str) -> CIFile:
    """The CI file of the feature NAME checked out at ROOT."""
    root = Path(root)
    host = host_ci.host_of(root)
    try:
        with open(root / "pyproject.toml", "rb") as f:
            data = project_toml.load(f)
    except (OSError, ValueError):
        data = {}
    tests = feature_test_context(str(root), name, data)
    ((rel, template),) = host_ci.feature_files(host).items()
    text = render_template(
        template,
        {
            "feature_name": name,
            "cli_overrides": CLI_OVERRIDES,
            "packages": f'"splent_cli[uvl]" "splent_framework[dev]" "ruff=={CI_RUFF_VERSION}"',
            **host_ci.context(host),
            **tests,
        },
    )
    return CIFile(root / rel, rel, text, tuple(tests["ci_messages"]))
