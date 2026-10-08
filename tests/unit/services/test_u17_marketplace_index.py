"""Marketplace index service: what network data may and may not decide.

The SPL lines come from the marketplace, so their names never choose a path,
their version reaches the index, a missing org never yields an empty index,
the index file is replaced atomically, and a feature can be named with either
spelling of its namespace.
"""

import json

import pytest

from splent_cli.services import marketplace, spl_store

UVL_TEXT = (
    "features\n\tdemo_spl\n\t\tmandatory\n\t\t\tbase {package 'splent_feature_base'}\n"
)


def _line(name="demo_spl", doi="10.1234/v2", **extra):
    line = {
        "name": name,
        "description": "Demo SPL",
        "published": True,
        "uvl": {"mirror": "uvlhub.io", "doi": doi, "file": "demo_spl.uvl"},
    }
    line.update(extra)
    return line


def _record_fetch(monkeypatch, calls):
    def _fetch(workspace, pin, **kwargs):
        calls.append(pin)
        target = spl_store.cache_dir(workspace, pin.name, pin.version, pin.doi)
        target.mkdir(parents=True, exist_ok=True)
        path = target / spl_store.uvl_filename(pin.name)
        path.write_text(UVL_TEXT)
        return str(path)

    monkeypatch.setattr(spl_store, "fetch_uvl", _fetch)


# ── P12-04: a line name never chooses a path ─────────────────────────────


class TestLineNamesAreValidated:
    @pytest.mark.parametrize(
        "bad_name",
        ["../../outside/rel_victim", "/tmp/abs_victim", "Demo-SPL", "a/b", "9lives"],
    )
    def test_build_published_spls_skips_line_with_path_name(
        self, tmp_path, monkeypatch, capsys, bad_name
    ):
        calls = []
        _record_fetch(monkeypatch, calls)

        spls = marketplace.build_published_spls(
            str(tmp_path), [_line(bad_name), _line("good_spl")]
        )

        assert [s["name"] for s in spls] == ["good_spl"]
        assert [pin.name for pin in calls] == ["good_spl"]
        out = capsys.readouterr().out
        assert "invalid name" in out
        assert repr(bad_name) in out

    def test_published_pin_rejects_a_path_name(self):
        assert marketplace.published_pin(_line("../escape")) is None


# ── P12-23: each line's version reaches the index ────────────────────────


class TestPublishedVersion:
    def test_published_line_version_reaches_the_index(self, tmp_path, monkeypatch):
        calls = []
        _record_fetch(monkeypatch, calls)

        spls = marketplace.build_published_spls(
            str(tmp_path), [_line(version="v1.2.0")]
        )

        assert spls[0]["uvl"]["version"] == "v1.2.0"
        # The network-supplied version is kept off the cache path for now.
        assert calls[0].version is None

    def test_a_line_without_version_stays_empty(self, tmp_path, monkeypatch):
        _record_fetch(monkeypatch, [])
        spls = marketplace.build_published_spls(str(tmp_path), [_line()])
        assert spls[0]["uvl"]["version"] == ""


# ── P12-12: a missing org never yields an index ──────────────────────────


class TestMissingOrg:
    def test_a_missing_org_raises_instead_of_returning_nothing(self, monkeypatch):
        from splent_cli.services import registry

        monkeypatch.setattr(
            registry,
            "list_org_repos",
            lambda org, token=None: None if org == "splent_io" else [],
        )

        with pytest.raises(marketplace.IndexSourceMissing) as exc:
            marketplace.build_remote_features(
                ["splent-io", "splent_io"], [], token=None
            )

        assert exc.value.orgs == ["splent_io"]
        assert "splent_io" in str(exc.value)


# ── P12-29: the index is replaced atomically ─────────────────────────────


class TestSaveIndexAtomic:
    def test_save_index_is_atomic(self, tmp_path, monkeypatch):
        path = tmp_path / "marketplace" / "index.json"
        good = {"schema": marketplace.INDEX_SCHEMA, "features": [], "spls": []}
        marketplace.save_index(good, path)

        import os

        def _crash(*a, **k):
            raise OSError(28, "No space left on device")

        # The final rename never happens: the old file must stay readable.
        monkeypatch.setattr(os, "replace", _crash)
        with pytest.raises(OSError):
            marketplace.save_index({**good, "features": [{"short": "x"}]}, path)

        assert marketplace.load_index_file(path) == good
        assert json.loads(path.read_text()) == good


# ── P08-25: either spelling of the namespace finds the feature ───────────


class TestFindFeatureNamespace:
    def _index(self):
        return {
            "features": [
                {"short": "auth", "org": "splent-io", "repo": "splent_feature_auth"}
            ]
        }

    def test_find_feature_accepts_underscore_org(self):
        index = self._index()
        found = marketplace.find_feature(index, "splent_io/splent_feature_auth@v1.2.0")
        assert found is not None and found["short"] == "auth"

    def test_find_feature_still_rejects_another_org(self):
        assert marketplace.find_feature(self._index(), "other_org/auth") is None

    def test_an_underscore_index_org_matches_a_dash_ref(self):
        index = {"features": [{"short": "auth", "org": "splent_io"}]}
        assert marketplace.find_feature(index, "splent-io/auth") is not None
