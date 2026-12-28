"""product:deploy warns of a folder whose files the next redeploy throws away."""

import pytest

from splent_cli.commands.product.product_deploy import (
    _warn_unmounted_persistence_dirs,
)

STORAGE = "/workspace/shop/storage"


def _said(tmp_path, capsys, volumes, env):
    compose = tmp_path / "docker-compose.yml"
    lines = "".join(f"      - {volume}\n" for volume in volumes)
    compose.write_text(
        "services:\n  web:\n    image: shop\n"
        + (f"    volumes:\n{lines}" if lines else "")
    )
    _warn_unmounted_persistence_dirs(str(compose), env)
    return capsys.readouterr().out


def test_a_storage_no_volume_mounts_is_said(tmp_path, capsys):
    """Every feature keeps its files there, and it was the one not looked at."""
    said = _said(
        tmp_path,
        capsys,
        ["uploads:/workspace/shop/uploads"],
        {"SPLENT_STORAGE_DIR": STORAGE},
    )
    assert f"SPLENT_STORAGE_DIR is set to '{STORAGE}'" in said
    assert "lost on every redeploy" in said
    assert "remove SPLENT_STORAGE_DIR" not in said


@pytest.mark.parametrize(
    "volume",
    [
        f"files:{STORAGE}",
        f"files:{STORAGE}/",
        "files:${SPLENT_STORAGE_DIR:-/somewhere/else}",
    ],
)
def test_a_mounted_storage_says_nothing(tmp_path, capsys, volume):
    assert not _said(tmp_path, capsys, [volume], {"SPLENT_STORAGE_DIR": STORAGE})


def test_a_folder_the_app_may_not_use_can_be_removed(tmp_path, capsys):
    said = _said(tmp_path, capsys, [], {"ARCHIVE_DIR": "/data/archive"})
    assert "or remove ARCHIVE_DIR from deploy/.env" in said
