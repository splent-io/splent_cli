"""marketplace:index --local and the index consumers (search/info)."""

import json

import pytest

from click.testing import CliRunner

from splent_cli.commands.marketplace.marketplace_index import marketplace_index
from splent_cli.commands.marketplace.marketplace_search import marketplace_search
from splent_cli.commands.feature.feature_info import feature_info
from splent_cli.services import marketplace


@pytest.fixture(autouse=True)
def _no_listings(monkeypatch):
    """No test here reaches a real marketplace for its feature listings."""
    from splent_cli.services import marketplace_api

    monkeypatch.setattr(
        marketplace_api.MarketplaceClient, "list_feature_repositories", lambda self: []
    )


CONTRACT = """
[project]
name = "splent_feature_{short}"
version = "0.2.0"

[tool.splent.contract]
description = "{short} feature for tests"
archetype = "{archetype}"

[tool.splent.contract.provides]
routes = {routes}
services = {services}

[tool.splent.contract.requires]
features = {requires}
env_vars = []
signals = []
"""


def _workspace(tmp_path, monkeypatch):
    for short, archetype, routes, services, requires in (
        ("auth", "full", '["/login"]', '["AuthenticationService"]', "[]"),
        ("mail", "service", "[]", '["MailService"]', "[]"),
        ("contact", "full", '["/contact"]', '["ContactService"]', '["mail"]'),
    ):
        feat = tmp_path / f"splent_feature_{short}"
        feat.mkdir()
        (feat / "pyproject.toml").write_text(
            CONTRACT.format(
                short=short,
                archetype=archetype,
                routes=routes,
                services=services,
                requires=requires,
            )
        )
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    monkeypatch.delenv("SPLENT_INDEX_URL", raising=False)
    return tmp_path


class TestIndexLocal:
    def test_builds_index_from_workspace(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch)
        result = CliRunner().invoke(marketplace_index, ["--local"])
        assert result.exit_code == 0, result.output

        index_path = marketplace.index_cache_path(str(tmp_path))
        assert index_path.is_file()
        index = json.loads(index_path.read_text())
        shorts = [e["short"] for e in index["features"]]
        assert shorts == ["auth", "contact", "mail"]

        by_short = {e["short"]: e for e in index["features"]}
        assert by_short["mail"]["used_by"] == ["contact"]
        assert by_short["contact"]["requires"]["features"] == ["mail"]
        assert by_short["auth"]["archetype"] == "full"

    def test_the_index_carries_each_features_settings(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch)
        pyproject = tmp_path / "splent_feature_mail" / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text()
            + "\n[tool.splent.config]\n"
            + "# The host mail is sent through.\n"
            + 'MAIL_SERVER = "localhost"\n'
            + 'MAIL_PASSWORD = "<SET>"  # The account password.\n'
        )
        result = CliRunner().invoke(marketplace_index, ["--local"])
        assert result.exit_code == 0, result.output

        index = json.loads(marketplace.index_cache_path(str(tmp_path)).read_text())
        by_short = {e["short"]: e for e in index["features"]}
        assert by_short["mail"]["config"] == [
            {
                "key": "MAIL_SERVER",
                "default": "localhost",
                "required": False,
                "help": "The host mail is sent through.",
            },
            {
                "key": "MAIL_PASSWORD",
                "default": "",
                "required": True,
                "help": "The account password.",
            },
        ]
        assert by_short["auth"]["config"] == []

    def test_custom_output_path(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch)
        out = tmp_path / "public" / "index.json"
        result = CliRunner().invoke(
            marketplace_index, ["--local", "--output", str(out)]
        )
        assert result.exit_code == 0, result.output
        assert out.is_file()


class TestSearchOverIndex:
    def _build(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch)
        result = CliRunner().invoke(marketplace_index, ["--local"])
        assert result.exit_code == 0, result.output

    def test_search_by_query(self, tmp_path, monkeypatch):
        self._build(tmp_path, monkeypatch)
        result = CliRunner().invoke(marketplace_search, ["contact"])
        assert result.exit_code == 0, result.output
        assert "contact" in result.output
        assert "mail" not in result.output.replace("contact", "")

    def test_search_filter_archetype(self, tmp_path, monkeypatch):
        self._build(tmp_path, monkeypatch)
        result = CliRunner().invoke(marketplace_search, ["--archetype", "service"])
        assert result.exit_code == 0, result.output
        assert "mail" in result.output
        assert "auth" not in result.output

    def test_search_filter_provides(self, tmp_path, monkeypatch):
        self._build(tmp_path, monkeypatch)
        result = CliRunner().invoke(marketplace_search, ["--provides", "MailService"])
        assert result.exit_code == 0, result.output
        assert "mail" in result.output

    def test_search_filter_requires(self, tmp_path, monkeypatch):
        self._build(tmp_path, monkeypatch)
        result = CliRunner().invoke(marketplace_search, ["--requires", "mail"])
        assert result.exit_code == 0, result.output
        assert "contact" in result.output


class TestInfoOverIndex:
    def test_info_shows_contract_card(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch)
        CliRunner().invoke(marketplace_index, ["--local"])
        result = CliRunner().invoke(feature_info, ["contact"])
        assert result.exit_code == 0, result.output
        assert "contact feature for tests" in result.output
        assert "mail" in result.output  # requires
        assert "/contact" in result.output

    def test_info_json(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch)
        CliRunner().invoke(marketplace_index, ["--local"])
        result = CliRunner().invoke(feature_info, ["mail", "--json"])
        assert result.exit_code == 0, result.output
        entry = json.loads(result.output)
        assert entry["short"] == "mail"
        assert entry["used_by"] == ["contact"]

    def test_info_unknown_feature_fails_cleanly(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch)
        CliRunner().invoke(marketplace_index, ["--local"])
        monkeypatch.setattr(
            "splent_cli.services.registry.latest_semver_tag",
            lambda *a, **k: None,
        )
        result = CliRunner().invoke(feature_info, ["ghost"])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_info_live_fallback_without_index(self, tmp_path, monkeypatch):
        # No index anywhere: feature:info reads the pyproject straight from
        # GitHub at the latest released tag.
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.delenv("SPLENT_APP", raising=False)
        monkeypatch.delenv("SPLENT_INDEX_URL", raising=False)
        monkeypatch.setattr(
            "splent_cli.services.registry.latest_semver_tag",
            lambda org, repo, token=None, **kw: "v0.2.0",
        )
        monkeypatch.setattr(
            "splent_cli.services.registry.fetch_file",
            lambda org, repo, path, ref=None, token=None: CONTRACT.format(
                short="mail",
                archetype="service",
                routes="[]",
                services='["MailService"]',
                requires="[]",
            ),
        )
        result = CliRunner().invoke(feature_info, ["mail"])
        assert result.exit_code == 0, result.output
        assert "mail feature for tests" in result.output
        assert "v0.2.0" in result.output
        assert "github.com (live)" in result.output


class TestRegistryFile:
    def test_registry_file_sources_merge_and_dedupe(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        registry_toml = tmp_path / "registry.toml"
        registry_toml.write_text(
            "[registry]\n"
            'orgs = ["third-org", "splent-io"]\n'
            'repos = ["other/splent_feature_x", "splent_feature_sin_org", 123]\n'
        )

        captured = {}

        def _fake_build(orgs, repos, **kwargs):
            captured["orgs"] = orgs
            captured["repos"] = repos
            return [], []

        monkeypatch.setattr(
            "splent_cli.services.marketplace.build_remote_features", _fake_build
        )
        monkeypatch.setattr(
            marketplace, "build_remote_products", lambda *a, **k: ([], [])
        )
        result = CliRunner().invoke(
            marketplace_index,
            [
                "--org",
                "splent-io",
                "--repo",
                "other/splent_feature_x",
                "--registry",
                str(registry_toml),
            ],
        )
        assert result.exit_code == 0, result.output
        # Dedupe against explicit flags; invalid entries silently dropped.
        assert captured["orgs"] == ["splent-io", "third-org"]
        assert captured["repos"] == ["other/splent_feature_x"]

    def test_registry_file_missing_is_clean_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        result = CliRunner().invoke(
            marketplace_index, ["--registry", str(tmp_path / "nope.toml")]
        )
        assert result.exit_code != 0
        assert "registry file" in result.output
        assert "Traceback" not in result.output

    def test_rate_limit_aborts_without_writing_index(self, tmp_path, monkeypatch):
        from splent_cli.services import registry as reg

        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)

        def _limited(*a, **k):
            raise reg.RegistryError(
                "GitHub API error (HTTP 403)", status=403, rate_limited=True
            )

        monkeypatch.setattr("splent_cli.services.registry.list_org_repos", _limited)
        result = CliRunner().invoke(marketplace_index, [])
        assert result.exit_code == 1
        assert "rate limit" in result.output.lower()
        assert "GITHUB_TOKEN" in result.output
        assert "Traceback" not in result.output
        assert not marketplace.index_cache_path(str(tmp_path)).is_file()

    def test_on_a_self_hosted_forge_the_hints_name_its_token(
        self, tmp_path, monkeypatch
    ):
        """The features live on a Forgejo now, which reads SPLENT_FORGE_TOKEN.

        Telling people to set GITHUB_TOKEN there sent them to the wrong
        variable, and calling the source GitHub was simply false.
        """
        from splent_cli.services import registry as reg

        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("SPLENT_FORGE_TOKEN", raising=False)

        def _limited(*a, **k):
            raise reg.RegistryError(
                "API error (HTTP 403)", status=403, rate_limited=True
            )

        monkeypatch.setattr("splent_cli.services.registry.list_org_repos", _limited)
        result = CliRunner().invoke(marketplace_index, [])
        assert result.exit_code == 1
        assert "git.example.org" in result.output
        assert "SPLENT_FORGE_TOKEN" in result.output
        assert "GitHub" not in result.output
        assert "GITHUB_TOKEN" not in result.output


class TestIndexRemoteSpls:
    """Without --local the SPL lines come from the marketplace.

    The features side is stubbed out: what matters here is where the product
    lines come from, and that an index without them is never written.
    """

    LINE = {
        "name": "demo_spl",
        "description": "Demo SPL",
        "published": True,
        "uvl": {"mirror": "uvlhub.io", "doi": "10.1234/v2", "file": "demo_spl.uvl"},
    }

    def _wire(self, tmp_path, monkeypatch, list_spls):
        from splent_cli.services import marketplace_api, spl_store

        _workspace(tmp_path, monkeypatch)
        monkeypatch.setenv("SPLENT_MARKETPLACE_URL", "https://marketplace.example")
        monkeypatch.setattr(
            marketplace, "build_remote_features", lambda *a, **k: ([], [])
        )
        monkeypatch.setattr(
            marketplace, "build_remote_products", lambda *a, **k: ([], [])
        )
        monkeypatch.setattr(
            marketplace_api.MarketplaceClient, "list_spls", lambda self: list_spls()
        )
        monkeypatch.setattr(spl_store, "fetch_uvl", lambda *a, **k: None)

    def test_the_products_reach_the_index(self, tmp_path, monkeypatch):
        self._wire(tmp_path, monkeypatch, lambda: [self.LINE])
        monkeypatch.setattr(
            marketplace,
            "build_remote_products",
            lambda *a, **k: ([{"name": "my_app"}], ["other_app: no released tags"]),
        )

        result = CliRunner().invoke(marketplace_index, [])

        assert result.exit_code == 0, result.output
        index = json.loads(marketplace.index_cache_path(str(tmp_path)).read_text())
        assert [p["name"] for p in index["products"]] == ["my_app"]
        assert "other_app: no released tags" in result.output

    def test_the_lines_come_from_the_marketplace(self, tmp_path, monkeypatch):
        self._wire(tmp_path, monkeypatch, lambda: [self.LINE])

        result = CliRunner().invoke(marketplace_index, [])

        assert result.exit_code == 0, result.output
        index = json.loads(marketplace.index_cache_path(str(tmp_path)).read_text())
        assert [s["name"] for s in index["spls"]] == ["demo_spl"]
        assert index["spls"][0]["uvl"]["doi"] == "10.1234/v2"
        assert index["sources"]["marketplace"] == "https://marketplace.example"

    def test_an_unreachable_marketplace_writes_no_index(self, tmp_path, monkeypatch):
        from splent_cli.services import marketplace_api

        def _down():
            raise marketplace_api.MarketplaceError("The marketplace is down.")

        self._wire(tmp_path, monkeypatch, _down)

        result = CliRunner().invoke(marketplace_index, [])

        assert result.exit_code == 1
        assert "Index NOT written" in result.output
        assert not marketplace.index_cache_path(str(tmp_path)).exists()


class TestListedFeatures:
    """Features listed in the marketplace join the index on their own."""

    def _wire(self, tmp_path, monkeypatch, listings):
        from splent_cli.services import marketplace_api

        _workspace(tmp_path, monkeypatch)
        monkeypatch.setenv("SPLENT_MARKETPLACE_URL", "https://marketplace.example")
        monkeypatch.setattr(
            marketplace_api.MarketplaceClient,
            "list_feature_repositories",
            lambda self: listings(),
        )
        monkeypatch.setattr(
            marketplace_api.MarketplaceClient, "list_spls", lambda self: []
        )
        captured = {}

        def _fake_build(orgs, repos, **kwargs):
            captured.update(kwargs)
            return [], []

        monkeypatch.setattr(marketplace, "build_remote_features", _fake_build)
        monkeypatch.setattr(
            marketplace, "build_remote_products", lambda *a, **k: ([], [])
        )
        return captured

    def test_the_listings_are_indexed(self, tmp_path, monkeypatch):
        listed = ["github.com/acme/splent_feature_notes"]
        captured = self._wire(tmp_path, monkeypatch, lambda: listed)

        result = CliRunner().invoke(marketplace_index, [])

        assert result.exit_code == 0, result.output
        assert captured["listed_repos"] == listed
        assert "listed   1 in https://marketplace.example" in result.output
        index = json.loads(marketplace.index_cache_path(str(tmp_path)).read_text())
        assert index["sources"]["listed"] == listed

    def test_unreadable_listings_write_no_index(self, tmp_path, monkeypatch):
        from splent_cli.services import marketplace_api

        def _down():
            raise marketplace_api.MarketplaceError("The marketplace is down.")

        captured = self._wire(tmp_path, monkeypatch, _down)

        result = CliRunner().invoke(marketplace_index, [])

        assert result.exit_code == 1
        assert "Index NOT written" in result.output
        assert captured == {}
        assert not marketplace.index_cache_path(str(tmp_path)).exists()


class TestMissingOrgAborts:
    """P12-12: an org that is not there must not replace a good index."""

    def test_index_not_written_when_org_inaccessible(self, tmp_path, monkeypatch):
        from splent_cli.services import marketplace_api

        _workspace(tmp_path, monkeypatch)
        good = {"schema": marketplace.INDEX_SCHEMA, "features": [{"short": "x"}]}
        cache = marketplace.index_cache_path(str(tmp_path))
        marketplace.save_index(good, cache)

        monkeypatch.setattr(
            "splent_cli.services.registry.list_org_repos",
            lambda org, token=None: None,
        )
        monkeypatch.setattr(
            marketplace_api.MarketplaceClient,
            "list_spls",
            lambda self: pytest.fail("no SPL lines are read once an org is missing"),
        )

        result = CliRunner().invoke(marketplace_index, ["--org", "splent_io"])

        assert result.exit_code == 1
        assert "splent_io" in result.output
        assert "Index NOT written" in result.output
        assert "Index written" not in result.output.replace("Index NOT written", "")
        assert json.loads(cache.read_text()) == good


class TestLocalHelp:
    """D07-18: --local downloads missing SPL models, so it is not 'no network'."""

    def test_local_help_does_not_promise_no_network(self):
        result = CliRunner().invoke(marketplace_index, ["--help"])
        assert result.exit_code == 0
        assert "no network" not in result.output
        assert "downloaded by DOI" in " ".join(result.output.split())
