"""What a source imports is read once, then kept by its bytes."""

from splent_cli.services import feature_imports
from splent_cli.services.feature_imports import _scan_feature_imports

PACKAGES = {"splent_feature_auth", "splent_feature_spl_registry"}
IMPORT = "from splent_io.splent_feature_spl_registry.models import Spl\n"


def test_an_unchanged_source_is_not_read_again(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    src = tmp_path / "splent_feature_auth" / "src" / "splent_io" / "splent_feature_auth"
    src.mkdir(parents=True)
    (src / "services.py").write_text(IMPORT)
    (src / "routes.py").write_text("import os\n")
    root = str(tmp_path / "splent_feature_auth")
    first = _scan_feature_imports(root, "splent_feature_auth", PACKAGES)

    read = []
    real = feature_imports._bare_imports
    monkeypatch.setattr(
        feature_imports,
        "_bare_imports",
        lambda source: read.append(source) or real(source),
    )
    (src / "routes.py").write_text("import sys\n")

    assert first == ({"splent_feature_spl_registry"}, set())
    assert _scan_feature_imports(root, "splent_feature_auth", PACKAGES) == first
    assert read == ["import sys\n"]
