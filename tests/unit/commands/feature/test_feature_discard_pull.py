"""feature:discard and feature:pull act on the editable copies at the
workspace root, which is where feature:create, feature:unlock and
feature:install --editable put them.

Both used to look under .splent_cache/features/ for directories without a
version, the place editable copies were kept before, and so never found one.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_discard import feature_discard
from splent_cli.commands.feature.feature_pull import feature_pull
from splent_cli.services import workspace_sync as ws


FEATURE = "splent_feature_notes"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _editable_copy(workspace, name=FEATURE, namespace="splent_io"):
    root = workspace / name
    (root / "src" / namespace / name).mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n\n[tool.splent.contract]\n'
    )
    return root


class TestDiscard:
    def test_it_removes_the_copy_at_the_workspace_root(self, runner, product_workspace):
        copy = _editable_copy(product_workspace)

        result = runner.invoke(feature_discard, [FEATURE])

        assert result.exit_code == 0, result.output
        assert not copy.exists()

    def test_the_short_name_works_too(self, runner, product_workspace):
        copy = _editable_copy(product_workspace)

        runner.invoke(feature_discard, ["notes"])

        assert not copy.exists()

    def test_snapshots_in_the_cache_are_kept(self, runner, product_workspace):
        _editable_copy(product_workspace)
        snapshot = (
            product_workspace
            / ".splent_cache"
            / "features"
            / "splent_io"
            / f"{FEATURE}@v1.0.0"
        )
        snapshot.mkdir(parents=True)

        runner.invoke(feature_discard, [FEATURE])

        assert snapshot.is_dir()

    def test_a_product_declaring_it_editable_is_asked_first(
        self, runner, product_workspace
    ):
        copy = _editable_copy(product_workspace)
        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\n\n'
            f'[tool.splent]\nfeatures = ["splent_io/{FEATURE}"]\n'
        )

        result = runner.invoke(feature_discard, [FEATURE], input="n\n")

        assert result.exit_code == 1
        assert "test_app" in result.output
        assert copy.exists()

    def test_a_product_pinning_a_version_is_not_in_the_way(
        self, runner, product_workspace
    ):
        copy = _editable_copy(product_workspace)
        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\n\n'
            f'[tool.splent]\nfeatures = ["splent_io/{FEATURE}@v1.0.0"]\n'
        )

        result = runner.invoke(feature_discard, [FEATURE])

        assert result.exit_code == 0, result.output
        assert "test_app" not in result.output
        assert not copy.exists()

    def test_nothing_at_the_root_means_nothing_to_discard(
        self, runner, product_workspace
    ):
        result = runner.invoke(feature_discard, [FEATURE])

        assert result.exit_code == 0
        assert "Nothing to discard" in result.output


def _stub_update(monkeypatch, outcome=None, detail=""):
    """Record what feature:pull asks the shared updater to update."""
    pulled = []

    def update_repo(path, kind, *, dry_run=False):
        pulled.append((path, kind, dry_run))
        return ws.Result(path.name, kind, outcome or ws.UPDATED, detail, "a", "b", 1)

    monkeypatch.setattr(ws, "update_repo", update_repo)
    return pulled


class TestPull:
    def test_it_pulls_the_copies_at_the_workspace_root(
        self, runner, product_workspace, monkeypatch
    ):
        copy = _editable_copy(product_workspace)
        pulled = _stub_update(monkeypatch)

        result = runner.invoke(feature_pull, [])

        assert result.exit_code == 0, result.output
        assert pulled == [(copy, ws.KIND_FEATURE, False)]
        assert "1 updated" in result.output

    def test_one_feature_by_namespace_and_name(
        self, runner, product_workspace, monkeypatch
    ):
        wanted = _editable_copy(product_workspace)
        _editable_copy(product_workspace, name="splent_feature_other")
        pulled = _stub_update(monkeypatch)

        result = runner.invoke(feature_pull, [f"splent_io/{FEATURE}"])

        assert result.exit_code == 0, result.output
        assert [p for p, _, _ in pulled] == [wanted]

    def test_nothing_at_the_root_says_so(self, runner, product_workspace):
        result = runner.invoke(feature_pull, [])

        assert result.exit_code == 0
        assert "No editable features" in result.output

    def test_no_product_needs_to_be_selected(self, runner, workspace, monkeypatch):
        copy = _editable_copy(workspace)
        pulled = _stub_update(monkeypatch)

        result = runner.invoke(feature_pull, [])

        assert result.exit_code == 0, result.output
        assert [p for p, _, _ in pulled] == [copy]

    def test_dry_run_reaches_the_updater(self, runner, product_workspace, monkeypatch):
        _editable_copy(product_workspace)
        pulled = _stub_update(monkeypatch, ws.WOULD_UPDATE)

        result = runner.invoke(feature_pull, ["--dry-run"])

        assert result.exit_code == 0, result.output
        assert pulled[0][2] is True
        assert "1 behind" in result.output

    def test_a_skipped_feature_is_reported_not_failed(
        self, runner, product_workspace, monkeypatch
    ):
        _editable_copy(product_workspace)
        _stub_update(monkeypatch, ws.DIRTY, "uncommitted changes")

        result = runner.invoke(feature_pull, [])

        assert result.exit_code == 0
        assert "uncommitted changes" in result.output
        assert "1 skipped" in result.output

    def test_a_failure_exits_1(self, runner, product_workspace, monkeypatch):
        _editable_copy(product_workspace)
        _stub_update(monkeypatch, ws.FAILED, "fetch failed: unreachable")

        result = runner.invoke(feature_pull, [])

        assert result.exit_code == 1
        assert "fetch failed: unreachable" in result.output

    def test_a_gone_feature_is_reported_with_what_to_do_not_failed(
        self, runner, product_workspace, monkeypatch
    ):
        _editable_copy(product_workspace)
        _stub_update(monkeypatch, ws.GONE, "the forge has no it")

        result = runner.invoke(feature_pull, [])

        assert result.exit_code == 0, result.output
        assert "1 gone, 0 failed" in result.output
        assert "point at a repository the forge no longer has" in result.output
