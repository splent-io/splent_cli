"""splent.manifest.json is rewritten atomically.

A full disk or an interrupt in the middle of the write used to leave a
truncated manifest, which every lifecycle command then refused to read.
"""

import errno
import json
import types

import pytest

from splent_cli.utils import manifest
from splent_cli.utils.manifest import read_manifest, set_feature_state


def _seed(product_path):
    set_feature_state(
        str(product_path),
        "app",
        "splent_io/splent_feature_auth",
        "migrated",
        namespace="splent_io",
        name="splent_feature_auth",
    )


def test_a_failed_save_leaves_the_previous_manifest_intact(tmp_path, monkeypatch):
    _seed(tmp_path)
    path = tmp_path / manifest.MANIFEST_FILENAME
    before = path.read_text()

    def partial_dump(data, f, **kwargs):
        # What a write cut short by ENOSPC leaves behind in place.
        f.write('{"features": {"splent_io/a"')
        raise OSError(errno.ENOSPC, "No space left on device")

    fake_json = types.SimpleNamespace(dump=partial_dump, dumps=json.dumps)
    monkeypatch.setattr(manifest, "json", fake_json)

    def no_space(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("splent_cli.utils.io_utils.os.fsync", no_space)

    with pytest.raises(OSError):
        set_feature_state(
            str(tmp_path),
            "app",
            "splent_io/splent_feature_notes",
            "declared",
            namespace="splent_io",
            name="splent_feature_notes",
        )

    assert path.read_text() == before
    monkeypatch.undo()
    data = read_manifest(str(tmp_path))
    assert data["features"]["splent_io/splent_feature_auth"]["state"] == "migrated"
    # No temp file is left next to the manifest.
    assert sorted(p.name for p in tmp_path.iterdir()) == [manifest.MANIFEST_FILENAME]


def test_the_saved_manifest_ends_with_a_newline(tmp_path):
    _seed(tmp_path)
    text = (tmp_path / manifest.MANIFEST_FILENAME).read_text()
    assert text.endswith("}\n")
    assert json.loads(text)["product"] == "app"
