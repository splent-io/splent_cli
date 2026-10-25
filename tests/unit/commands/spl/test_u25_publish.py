"""spl:publish publishes the working copy, records the DOI it minted, and
says how to reach the command its hint names.

  * With a working copy, only the working copy is published. A model kept
    there under another file name used to send the cache's stale bytes and
    record the new DOI in the working copy, as if the copy had been published.
  * A working copy without metadata.toml crashed with FileNotFoundError right
    after the DOI was minted, so the DOI was not recorded anywhere.
  * spl:publish runs detached and suggested spl:pin, which needs a product.
    It now runs with a product selected too, which it leaves selected, and
    the hint names the product for spl:pin alone (SPLENT_APP=<product>).
"""

import pytest

import splent_cli.commands.spl.spl_publish as mod
from splent_cli.commands.spl.spl_publish import spl_publish
from splent_cli.services import credentials, marketplace_api, spl_store
from splent_cli.services.marketplace_url import REGISTRY_URL_ENV

SPL = "sample_spl"
REGISTRY = "http://localhost:5818"
DOI = "10.5281/zenodo.4242"
UVL_TEXT = "features\n\tsample_spl\n"
CACHED_TEXT = "// OLD cached copy\nfeatures\n\tsample_spl\n"


class FakeClient:
    """The marketplace, as far as spl:publish can tell."""

    calls: list = []
    answer: dict = {}

    def __init__(self, url, token=None):
        self.url = url

    def publish_spl(self, name, data, filename, description=""):
        FakeClient.calls.append((name, data, filename))
        return dict(FakeClient.answer)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.delenv(credentials.TOKEN_ENV, raising=False)
    monkeypatch.setenv(REGISTRY_URL_ENV, REGISTRY)
    monkeypatch.setenv(
        credentials.CREDENTIALS_ENV, str(tmp_path / ".splent" / "credentials.json")
    )
    credentials.save(REGISTRY, token="splent_testtoken", identity="dev@example.com")
    FakeClient.calls = []
    FakeClient.answer = {
        "doi": DOI,
        "uvl": {"mirror": "uvlhub.io", "doi": DOI, "file": f"{SPL}.uvl"},
        "concept_doi": "10.5281/zenodo.4241",
        "version": "v1",
        "verification": "match",
    }
    monkeypatch.setattr(marketplace_api, "MarketplaceClient", FakeClient)
    import splent_cli.services.index_refresh as index_refresh

    monkeypatch.setattr(index_refresh, "request_rebuild", lambda *a, **k: None)


def _out(result):
    return result.output + (result.stderr or "")


def _cache(workspace):
    cached = workspace / ".splent_cache" / "spls" / SPL
    cached.mkdir(parents=True)
    (cached / f"{SPL}.uvl").write_text(CACHED_TEXT, encoding="utf-8")
    return cached


def _working_copy(workspace, filename=f"{SPL}.uvl", metadata=True):
    copy = workspace / "splent_spl_sample"
    copy.mkdir()
    (copy / filename).write_text(UVL_TEXT, encoding="utf-8")
    if metadata:
        spl_store.write_metadata(copy, spl_store.SplPin(name=SPL))
    return copy


class TestTheWorkingCopyIsWhatGetsPublished:
    def test_publish_never_falls_back_to_the_cache_while_a_working_copy_exists(
        self, workspace, runner
    ):
        _cache(workspace)
        copy = _working_copy(workspace, filename="sample_splent_app.uvl")
        meta_before = (copy / "metadata.toml").read_bytes()

        result = runner.invoke(spl_publish, [SPL])

        assert result.exit_code == 1
        out = _out(result)
        assert FakeClient.calls == []
        assert "sample_splent_app.uvl" in out
        assert f"Rename the model to {SPL}.uvl" in out
        assert "Traceback" not in out
        assert (copy / "metadata.toml").read_bytes() == meta_before

    def test_a_working_copy_with_no_model_is_not_covered_by_the_cache(
        self, workspace, runner
    ):
        _cache(workspace)
        copy = _working_copy(workspace)
        (copy / f"{SPL}.uvl").unlink()

        result = runner.invoke(spl_publish, [SPL])

        assert result.exit_code == 1
        out = _out(result)
        assert FakeClient.calls == []
        assert "splent_spl_sample" in out
        assert f"Put the model there as {SPL}.uvl" in out

    def test_the_working_copy_wins_when_both_hold_the_model(self, workspace, runner):
        _cache(workspace)
        _working_copy(workspace)

        result = runner.invoke(spl_publish, [SPL])

        assert result.exit_code == 0, _out(result)
        assert FakeClient.calls == [(SPL, UVL_TEXT.encode(), f"{SPL}.uvl")]

    def test_without_a_working_copy_the_cache_is_still_published(
        self, workspace, runner
    ):
        _cache(workspace)

        result = runner.invoke(spl_publish, [SPL])

        assert result.exit_code == 0, _out(result)
        assert FakeClient.calls == [(SPL, CACHED_TEXT.encode(), f"{SPL}.uvl")]

    def test_the_dry_run_names_the_missing_file_too(self, workspace, runner):
        _cache(workspace)
        _working_copy(workspace, filename="sample_splent_app.uvl")

        result = runner.invoke(spl_publish, [SPL, "--dry-run"])

        assert result.exit_code == 1
        assert "sample_splent_app.uvl" in _out(result)


class TestTheDoiIsRecorded:
    def test_publish_creates_metadata_when_the_working_copy_has_none(
        self, workspace, runner
    ):
        copy = _working_copy(workspace, metadata=False)

        result = runner.invoke(spl_publish, [SPL])

        out = _out(result)
        assert result.exit_code == 0, out
        assert "Traceback" not in out
        pin = spl_store.pin_from_metadata(
            SPL, spl_store._load_toml(copy / "metadata.toml")
        )
        assert pin.name == SPL
        assert pin.doi == DOI
        assert pin.file == f"{SPL}.uvl"
        assert pin.concept_doi == "10.5281/zenodo.4241"
        assert pin.version == "v1"
        assert "Recorded" in out

    def test_a_failure_recording_the_doi_still_reports_it(
        self, workspace, runner, monkeypatch
    ):
        _working_copy(workspace)

        def _fails(*args, **kwargs):
            raise OSError("read-only file system")

        monkeypatch.setattr(mod, "_update_metadata_uvl", _fails)

        result = runner.invoke(spl_publish, [SPL])

        out = _out(result)
        assert result.exit_code == 0, out
        assert "Traceback" not in out
        assert "read-only file system" in out
        assert f'doi = "{DOI}"' in out
        assert f'file = "{SPL}.uvl"' in out
        assert f"published (DOI {DOI})" in out


class TestTheModeSwitchIsInTheHint:
    def test_pin_hint_includes_the_mode_switch(self, workspace, runner):
        _working_copy(workspace)
        product = workspace / "demo_app"
        product.mkdir()
        (product / "pyproject.toml").write_text(
            f'[project]\nname = "demo_app"\n\n[tool.splent]\nspl = "{SPL}"\n\n'
            '[tool.splent.spl_model]\ndoi = "10.5281/zenodo.OLD"\nversion = "v0"\n'
        )

        result = runner.invoke(spl_publish, [SPL])

        out = _out(result)
        assert result.exit_code == 0, out
        assert f"SPLENT_APP=<product> splent spl:pin {SPL}" in out
        assert "product:select" not in out


class TestAProductMayBeSelected:
    """Publishing the model is the workspace's business, not a product's:
    deselecting to publish changed the product of every other command, agent
    and release gate of the workspace."""

    def test_it_publishes_with_a_product_selected(self, workspace, runner, monkeypatch):
        _working_copy(workspace)
        (workspace / "demo_app").mkdir()
        (workspace / ".env").write_text("SPLENT_APP=demo_app\n")
        monkeypatch.setenv("SPLENT_APP", "demo_app")

        result = runner.invoke(spl_publish, [SPL])

        out = _out(result)
        assert result.exit_code == 0, out
        assert "product:deselect" not in out
        assert FakeClient.calls and FakeClient.calls[0][0] == SPL
        assert (workspace / ".env").read_text() == "SPLENT_APP=demo_app\n"
