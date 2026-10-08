"""
cache:clear validates every user-supplied scope, never deletes outside
.splent_cache/features, honours the documented scope table and survives a
failing deletion.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.cache import cache_clear as clear_mod
from splent_cli.commands.cache.cache_clear import cache_clear


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def ws(workspace):
    """A workspace with features, spls, marketplace data, a product, an
    editable checkout at the root and a sentinel file."""
    cache = workspace / ".splent_cache"
    feats = cache / "features"
    for rel in (
        "splent_io/splent_feature_auth@v1.0.0",
        "splent_io/splent_feature_auth@v1.1.0",
        "splent_io/splent_feature_auth",
        "splent_io/splent_feature_redis@v1.0.0",
        "alice/splent_feature_auth@v1.0.0",
        "alice/splent_feature_other@v2.0.0",
    ):
        (feats / rel).mkdir(parents=True)
    (cache / "spls" / "sample_spl@1.0.0").mkdir(parents=True)
    (cache / "spls" / "sample_spl@1.0.0" / "model.uvl").write_text("features")
    (cache / "marketplace").mkdir()
    (cache / "marketplace" / "index.json").write_text("{}")
    (workspace / "my_app").mkdir()
    (workspace / "my_app" / "pyproject.toml").write_text("[project]\n")
    (workspace / "splent_feature_auth").mkdir()
    (workspace / "splent_feature_auth" / "README.md").write_text("editable")
    (workspace / "sentinel.txt").write_text("keep me")
    return workspace


@pytest.fixture
def outside(tmp_path_factory):
    out = tmp_path_factory.mktemp("outside_ws")
    (out / "precious.txt").write_text("keep me")
    return out


def _feats(ws):
    return ws / ".splent_cache" / "features"


def _alive(ws, outside=None):
    """Everything cache:clear must never delete."""
    assert (ws / ".splent_cache" / "spls" / "sample_spl@1.0.0" / "model.uvl").exists()
    assert (ws / ".splent_cache" / "marketplace" / "index.json").exists()
    assert (ws / "my_app" / "pyproject.toml").exists()
    assert (ws / "splent_feature_auth" / "README.md").exists()
    assert (ws / "sentinel.txt").exists()
    if outside is not None:
        assert (outside / "precious.txt").exists()


def _remaining(ws):
    root = _feats(ws)
    return sorted(
        f"{ns.name}/{e.name}"
        for ns in root.iterdir()
        if ns.is_dir()
        for e in ns.iterdir()
    )


ALL = [
    "alice/splent_feature_auth@v1.0.0",
    "alice/splent_feature_other@v2.0.0",
    "splent_io/splent_feature_auth",
    "splent_io/splent_feature_auth@v1.0.0",
    "splent_io/splent_feature_auth@v1.1.0",
    "splent_io/splent_feature_redis@v1.0.0",
]


# ---------------------------------------------------------------------------
# Rejected values (P01-01, P01-07)
# ---------------------------------------------------------------------------


class TestRejectedNamespace:
    @pytest.mark.parametrize("value", ["..", "../..", "a/b", "a\\b", ".", "", "   "])
    def test_bad_namespace_is_a_usage_error(self, runner, ws, value):
        result = runner.invoke(cache_clear, ["--namespace", value, "--yes"])
        assert result.exit_code == 2, result.output + result.stderr
        assert "--namespace" in result.stderr
        assert _remaining(ws) == ALL
        _alive(ws)

    def test_absolute_namespace_is_rejected(self, runner, ws, outside):
        result = runner.invoke(cache_clear, ["--namespace", str(outside), "--yes"])
        assert result.exit_code == 2
        assert _remaining(ws) == ALL
        _alive(ws, outside)

    def test_traversal_with_feature_is_rejected(self, runner, ws):
        result = runner.invoke(
            cache_clear,
            ["--namespace", "../..", "--feature", "splent_feature_auth", "--yes"],
        )
        assert result.exit_code == 2
        assert _remaining(ws) == ALL
        _alive(ws)

    def test_namespace_naming_a_file_is_not_found(self, runner, ws):
        stray = _feats(ws) / "stray.txt"
        stray.write_text("x")
        result = runner.invoke(cache_clear, ["--namespace", "stray.txt", "--yes"])
        assert result.exit_code == 0
        assert "not found" in result.output.lower()
        assert stray.exists()
        assert "Traceback" not in result.output + result.stderr


class TestRejectedFeature:
    @pytest.mark.parametrize(
        "value",
        [
            "",
            "  ",
            "../splent_feature_auth",
            "..",
            "/etc",
            "a/b/c",
            "splent_feature_auth@",
            "splent_feature_auth@../x",
            "splent_feature_auth@v1/x",
            "../../x/splent_feature_auth",
        ],
    )
    def test_bad_feature_is_a_usage_error(self, runner, ws, value):
        result = runner.invoke(cache_clear, ["--feature", value, "--yes"])
        assert result.exit_code == 2, result.output + result.stderr
        assert "--feature" in result.stderr
        assert _remaining(ws) == ALL
        _alive(ws)

    def test_conflicting_namespaces_are_rejected(self, runner, ws):
        result = runner.invoke(
            cache_clear,
            [
                "--namespace",
                "alice",
                "--feature",
                "splent_io/splent_feature_auth",
                "--yes",
            ],
        )
        assert result.exit_code == 2
        assert _remaining(ws) == ALL


# ---------------------------------------------------------------------------
# Scope table (P01-13) and accepted forms (P01-14)
# ---------------------------------------------------------------------------


class TestScopeTable:
    def test_no_options_clears_every_feature_entry_only(self, runner, ws):
        result = runner.invoke(cache_clear, ["--yes"])
        assert result.exit_code == 0, result.output + result.stderr
        assert _feats(ws).is_dir()
        assert list(_feats(ws).iterdir()) == []
        _alive(ws)

    def test_namespace_clears_only_that_namespace(self, runner, ws):
        result = runner.invoke(cache_clear, ["--namespace", "alice", "--yes"])
        assert result.exit_code == 0
        assert _remaining(ws) == [e for e in ALL if not e.startswith("alice/")]
        _alive(ws)

    def test_dash_namespace_is_normalised(self, runner, ws):
        result = runner.invoke(cache_clear, ["--namespace", "splent-io", "--yes"])
        assert result.exit_code == 0, result.output
        assert _remaining(ws) == [e for e in ALL if e.startswith("alice/")]
        _alive(ws)

    def test_feature_clears_editable_and_all_versions_in_all_namespaces(
        self, runner, ws
    ):
        result = runner.invoke(
            cache_clear, ["--feature", "splent_feature_auth", "--yes"]
        )
        assert result.exit_code == 0
        assert _remaining(ws) == [
            "alice/splent_feature_other@v2.0.0",
            "splent_io/splent_feature_redis@v1.0.0",
        ]
        _alive(ws)

    def test_namespace_and_feature_clear_only_inside_namespace(self, runner, ws):
        result = runner.invoke(
            cache_clear,
            ["--namespace", "splent_io", "--feature", "splent_feature_auth", "--yes"],
        )
        assert result.exit_code == 0
        assert _remaining(ws) == [
            "alice/splent_feature_auth@v1.0.0",
            "alice/splent_feature_other@v2.0.0",
            "splent_io/splent_feature_redis@v1.0.0",
        ]
        _alive(ws)

    def test_versioned_reference_clears_only_that_version(self, runner, ws):
        result = runner.invoke(
            cache_clear, ["--feature", "splent_feature_auth@v1.0.0", "--yes"]
        )
        assert result.exit_code == 0, result.output
        assert _remaining(ws) == [
            "alice/splent_feature_other@v2.0.0",
            "splent_io/splent_feature_auth",
            "splent_io/splent_feature_auth@v1.1.0",
            "splent_io/splent_feature_redis@v1.0.0",
        ]

    def test_namespaced_reference_is_accepted(self, runner, ws):
        result = runner.invoke(
            cache_clear, ["--feature", "splent-io/splent_feature_auth", "--yes"]
        )
        assert result.exit_code == 0, result.output
        assert _remaining(ws) == [
            "alice/splent_feature_auth@v1.0.0",
            "alice/splent_feature_other@v2.0.0",
            "splent_io/splent_feature_redis@v1.0.0",
        ]

    def test_full_reference_clears_one_entry(self, runner, ws):
        result = runner.invoke(
            cache_clear,
            [
                "--namespace",
                "alice",
                "--feature",
                "alice/splent_feature_auth@v1.0.0",
                "--yes",
            ],
        )
        assert result.exit_code == 0, result.output
        assert _remaining(ws) == [
            e for e in ALL if e != "alice/splent_feature_auth@v1.0.0"
        ]

    def test_combined_not_found_label(self, runner, ws):
        result = runner.invoke(
            cache_clear,
            ["--namespace", "alice", "--feature", "splent_feature_redis", "--yes"],
        )
        assert result.exit_code == 0
        assert "'splent_feature_redis' in namespace 'alice'" in result.output
        assert _remaining(ws) == ALL


# ---------------------------------------------------------------------------
# Symlinks never lead outside the cache
# ---------------------------------------------------------------------------


class TestSymlinkedEntries:
    def test_symlinked_namespace_is_refused(self, runner, ws, outside):
        (outside / "splent_feature_x@v1").mkdir()
        (_feats(ws) / "evil").symlink_to(outside)
        result = runner.invoke(cache_clear, ["--namespace", "evil", "--yes"])
        assert result.exit_code == 1
        assert (outside / "splent_feature_x@v1").exists()
        _alive(ws, outside)

    def test_feature_scan_skips_symlinked_namespace(self, runner, ws, outside):
        (outside / "splent_feature_auth@v9").mkdir()
        (_feats(ws) / "evil").symlink_to(outside)
        result = runner.invoke(
            cache_clear, ["--feature", "splent_feature_auth", "--yes"]
        )
        assert result.exit_code == 0
        assert (outside / "splent_feature_auth@v9").exists()

    def test_whole_clear_unlinks_symlink_without_following(self, runner, ws, outside):
        (_feats(ws) / "evil").symlink_to(outside)
        result = runner.invoke(cache_clear, ["--yes"])
        assert result.exit_code == 0
        assert not os.path.lexists(_feats(ws) / "evil")
        _alive(ws, outside)


# ---------------------------------------------------------------------------
# Deletion failures (P01-06)
# ---------------------------------------------------------------------------


class TestDeletionFailures:
    def test_readonly_entry_is_cleared(self, runner, ws):
        entry = _feats(ws) / "splent_io" / "splent_feature_redis@v1.0.0"
        (entry / "f.py").write_text("x")
        os.chmod(entry / "f.py", 0o444)
        os.chmod(entry, 0o555)
        result = runner.invoke(cache_clear, ["--namespace", "splent_io", "--yes"])
        assert result.exit_code == 0, result.output + result.stderr
        assert not entry.exists()

    def test_failure_reported_others_removed_cleanup_runs(
        self, runner, ws, monkeypatch
    ):
        dangling_dir = ws / "my_app" / "features" / "splent_io"
        dangling_dir.mkdir(parents=True)
        dangling = dangling_dir / "splent_feature_gone"
        dangling.symlink_to(ws / "nonexistent")

        real = clear_mod.rmtree_force

        def flaky(path):
            if os.path.basename(str(path)) == "alice":
                raise PermissionError(13, "Permission denied", str(path))
            real(path)

        monkeypatch.setattr(clear_mod, "rmtree_force", flaky)

        result = runner.invoke(cache_clear, ["--yes"])
        out = result.output + result.stderr
        assert result.exit_code == 1
        assert "Permission denied" in out
        assert "Traceback" not in out
        assert (_feats(ws) / "alice").exists()
        assert not (_feats(ws) / "splent_io").exists()
        assert not os.path.lexists(dangling)
        _alive(ws)
