"""Unit tests for services/marketplace.py — index building and querying."""

import json

from splent_cli.services import marketplace
from tests.conftest import make_spl_cache_entry, make_spl_working_copy


CONTRACT_TOML = """
[project]
name = "splent_feature_events"
version = "0.3.0"

[tool.splent]
cli_version = "1.13.0"

[tool.splent.contract]
description = "Events for the public site"
archetype = "full"
category = "content"
tags = ["events", "cms"]

[tool.splent.contract.provides]
routes = ["/events", "/events/<slug>"]
models = ["Event"]
services = ["EventsService"]
hooks = ["layout.authenticated_sidebar"]

[tool.splent.contract.requires]
features = ["auth"]
env_vars = []
signals = []
"""


UVL_TEXT = """features
\tcms_spl
\t\tmandatory
\t\t\ttheme {org 'splent-io', package 'splent_feature_theme'}
\t\t\tsession
\t\t\t\talternative
\t\t\t\t\tsession_filesystem {org 'splent-io', package 'splent_feature_session_filesystem'}
\t\t\t\t\tsession_redis {org 'splent-io', package 'splent_feature_session_redis'}
\t\toptional
\t\t\tevents {org 'splent-io', package 'splent_feature_events'}
\t\t\tmedia {org 'splent-io', package 'splent_feature_media'}
constraints
\tevents => media
\tsession_redis => redis
"""


def _entry(short, requires=(), provides_routes=(), org="splent-io"):
    return {
        "id": f"{org}/splent_feature_{short}",
        "org": org,
        "repo": f"splent_feature_{short}",
        "short": short,
        "version": "v1.0.0",
        "project_version": "1.0.0",
        "description": f"{short} feature",
        "archetype": "full",
        "category": None,
        "tags": [],
        "env": None,
        "provides": {"routes": list(provides_routes), "services": [], "models": []},
        "requires": {"features": list(requires), "env_vars": [], "signals": []},
        "extensible": {},
        "docker": None,
        "refinement": None,
        "source": "github",
        "used_by": [],
        "pypi": None,
        "github": None,
    }


class TestFeatureEntry:
    def test_parses_contract(self):
        entry = marketplace.feature_entry_from_pyproject(
            CONTRACT_TOML,
            org="splent-io",
            repo="splent_feature_events",
            source="github",
            version="v0.3.0",
        )
        assert entry["id"] == "splent-io/splent_feature_events"
        assert entry["short"] == "events"
        assert entry["archetype"] == "full"
        assert entry["category"] == "content"
        assert entry["tags"] == ["events", "cms"]
        assert entry["requires"]["features"] == ["auth"]
        assert entry["provides"]["models"] == ["Event"]
        assert entry["description"] == "Events for the public site"
        assert entry["version"] == "v0.3.0"
        assert entry["project_version"] == "0.3.0"

    def test_a_feature_without_settings_has_an_empty_config(self):
        entry = marketplace.feature_entry_from_pyproject(
            CONTRACT_TOML,
            org="splent-io",
            repo="splent_feature_events",
            source="github",
            version="v0.3.0",
        )
        assert entry["config"] == []

    def test_carries_the_declared_settings(self):
        text = (
            CONTRACT_TOML
            + "\n[tool.splent.config]\n"
            + "# Events shown on the home page.\n"
            + "EVENTS_HOME_LIMIT = 3\n"
            + 'EVENTS_API_KEY = "<SET>"\n'
        )
        entry = marketplace.feature_entry_from_pyproject(
            text,
            org="splent-io",
            repo="splent_feature_events",
            source="github",
            version=None,
        )
        assert entry["config"] == [
            {
                "key": "EVENTS_HOME_LIMIT",
                "default": "3",
                "required": False,
                "help": "Events shown on the home page.",
            },
            {"key": "EVENTS_API_KEY", "default": "", "required": True, "help": ""},
        ]
        # The contract is unchanged by it: requires.env_vars stays what it was.
        assert entry["requires"]["env_vars"] == []

    def test_keeps_commands_help_in_provides(self):
        text = CONTRACT_TOML.replace(
            "[tool.splent.contract.requires]",
            'commands = ["set-role"]\n'
            "\n[tool.splent.contract.provides.commands_help]\n"
            'set-role = { usage = "EMAIL ROLE", help = "Change a user\'s role, by email." }\n'
            '"odd name" = { usage = "", help = "" }\n'
            "\n[tool.splent.contract.requires]",
        )
        entry = marketplace.feature_entry_from_pyproject(
            text,
            org="splent-io",
            repo="splent_feature_events",
            source="github",
            version=None,
        )
        assert entry["provides"]["commands"] == ["set-role"]
        assert entry["provides"]["commands_help"] == {
            "set-role": {
                "usage": "EMAIL ROLE",
                "help": "Change a user's role, by email.",
            },
            "odd name": {"usage": "", "help": ""},
        }
        assert entry["provides"]["routes"] == ["/events", "/events/<slug>"]


class TestComputedRelations:
    def test_used_by(self):
        entries = [
            _entry("auth"),
            _entry("admin", requires=["auth"]),
            _entry("notes", requires=["auth"]),
        ]
        marketplace.compute_used_by(entries)
        by_short = {e["short"]: e for e in entries}
        assert by_short["auth"]["used_by"] == ["admin", "notes"]
        assert by_short["admin"]["used_by"] == []

    def test_collisions(self):
        entries = [
            _entry("recaptcha", provides_routes=["/admin/captcha"]),
            _entry("cloudflare", provides_routes=["/admin/captcha"]),
            _entry("events", provides_routes=["/events"]),
        ]
        collisions = marketplace.compute_collisions(entries)
        assert len(collisions) == 1
        assert collisions[0]["kind"] == "route"
        assert collisions[0]["item"] == "/admin/captcha"
        assert collisions[0]["features"] == ["cloudflare", "recaptcha"]

    def test_dependency_closure_is_transitive(self):
        index = {
            "features": [
                _entry("auth"),
                _entry("projects", requires=["auth"]),
                _entry("research", requires=["projects"]),
            ]
        }
        assert marketplace.dependency_closure(index, "research") == [
            "auth",
            "projects",
        ]


class TestUvlParser:
    def test_features_and_presence(self):
        model = marketplace.parse_uvl_structure(UVL_TEXT)
        feats = model["features"]
        assert feats["theme"]["presence"] == "mandatory"
        assert feats["events"]["presence"] == "optional"
        assert feats["events"]["package"] == "splent_feature_events"
        assert feats["events"]["org"] == "splent-io"

    def test_alternative_groups(self):
        model = marketplace.parse_uvl_structure(UVL_TEXT)
        groups = model["alternative_groups"]
        assert len(groups) == 1
        assert groups[0]["owner"] == "session"
        assert groups[0]["members"] == ["session_filesystem", "session_redis"]
        assert model["features"]["session_redis"]["group"] == "session"

    def test_constraints(self):
        model = marketplace.parse_uvl_structure(UVL_TEXT)
        assert ["events", "media"] in model["constraints"]
        assert ["session_redis", "redis"] in model["constraints"]


SOLVED_UVL = """features
\tdemo
\t\tmandatory
\t\t\ttheme {org 'splent-io', package 'splent_feature_theme'}
\t\t\tsession
\t\t\t\talternative
\t\t\t\t\tsession_filesystem {org 'splent-io', package 'splent_feature_session_filesystem'}
\t\t\t\t\tsession_redis {org 'splent-io', package 'splent_feature_session_redis'}
\t\toptional
\t\t\tredis {org 'splent-io', package 'splent_feature_redis'}
\t\t\tcaptcha {org 'splent-io', package 'splent_feature_captcha'}
\t\t\t\tmandatory
\t\t\t\t\tcaptcha_check {org 'splent-io', package 'splent_feature_captcha_check'}
\t\t\t\toptional
\t\t\t\t\tcaptcha_on_signup {param 'CAPTCHA_PROTECTED_FORMS', value 'signup'}
\t\t\t\t\tcaptcha_on_login {param 'CAPTCHA_PROTECTED_FORMS', value 'login'}
constraints
\tsession_redis => redis
"""

CAPTCHA_PYPROJECT = """\
[project]
name = "splent_feature_captcha"
version = "1.0.0"

[tool.splent.config]
CAPTCHA_PROTECTED_FORMS = ["signup"]
CAPTCHA_SECRET = ""

[tool.splent.config_schema]
CAPTCHA_PROTECTED_FORMS = { type = "list", choices = ["signup", "login"], bind = "derivation", uvl = true }
CAPTCHA_SECRET = { type = "secret" }
"""


class TestSchemaAndSolvedModel:
    def _captcha(self):
        return marketplace.feature_entry_from_pyproject(
            CAPTCHA_PYPROJECT,
            org="splent-io",
            repo="splent_feature_captcha",
            source="workspace",
            version=None,
        )

    def test_entry_carries_the_schema_without_secret_defaults(self):
        schema = self._captcha()["schema"]
        forms = schema["CAPTCHA_PROTECTED_FORMS"]
        assert forms["type"] == "list"
        assert forms["choices"] == ["signup", "login"]
        assert forms["default"] == ["signup"]
        assert forms["uvl"] is True
        assert "default" not in schema["CAPTCHA_SECRET"]

    def _model(self, tmp_path, features=()):
        path = tmp_path / "demo.uvl"
        path.write_text(SOLVED_UVL)
        return marketplace.spl_model(SOLVED_UVL, str(path), list(features))

    def test_presence_is_core_membership(self, tmp_path):
        feats = self._model(tmp_path)["features"]
        assert feats["theme"]["presence"] == "mandatory"
        # Mandatory under an optional parent is not in every product.
        assert feats["captcha_check"]["presence"] == "optional"
        assert feats["session_redis"]["presence"] == "optional"

    def test_group_required_follows_its_owner(self, tmp_path):
        groups = self._model(tmp_path)["alternative_groups"]
        assert [(g["owner"], g["required"]) for g in groups] == [("session", True)]

    def test_model_carries_its_text_and_parameter_defaults(self, tmp_path):
        model = self._model(tmp_path, [self._captcha()])
        assert model["uvl"] == SOLVED_UVL
        by_node = {p["node"]: p for p in model["parameters"]}
        assert by_node["captcha_on_signup"]["default"] is True
        assert by_node["captcha_on_signup"]["feature"] == "captcha"
        assert by_node["captcha_on_login"]["default"] is False
        assert by_node["captcha_on_login"]["says"] == (
            "CAPTCHA_PROTECTED_FORMS includes login"
        )

    def test_a_parameter_no_feature_declares_selects_nothing(self, tmp_path):
        by_node = {p["node"]: p for p in self._model(tmp_path)["parameters"]}
        assert by_node["captcha_on_signup"] == {
            "node": "captcha_on_signup",
            "key": "CAPTCHA_PROTECTED_FORMS",
            "feature": "",
            "default": False,
            "says": "CAPTCHA_PROTECTED_FORMS = signup",
        }

    def test_an_unreadable_model_keeps_the_structural_reading(self, tmp_path, capsys):
        path = tmp_path / "broken.uvl"
        path.write_text("not a model")
        model = marketplace.spl_model(SOLVED_UVL, str(path), [])
        assert model["features"]["captcha_check"]["presence"] == "mandatory"
        assert model["parameters"] == []
        assert "could not solve the model" in capsys.readouterr().out


SPL_METADATA = """\
[spl]
name = "demo_spl"
description = "Demo SPL"

[spl.uvl]
mirror = "uvlhub.io"
doi = "10.1234/demo"
file = "demo_spl.uvl"
"""


class TestBuildSpls:
    """build_spls auto-fetches missing UVLs best-effort: a fetch failure must
    warn, never fail the build and never stay silent, and a locally present
    UVL must mean zero network.

    The models come from the three homes spl_store knows about, so the index
    covers a model being edited, one already cached, and one that only a
    product's pin names.
    """

    def _pinning_product(self, tmp_path, name="demo_spl", doi="10.1234/demo"):
        """A product that names the SPL and records its DOI, and nothing else."""
        product = tmp_path / "demo_app"
        product.mkdir(parents=True)
        (product / "pyproject.toml").write_text(
            '[project]\nname = "demo_app"\n\n'
            "[tool.splent]\n"
            f'spl = "{name}"\n\n'
            "[tool.splent.spl_model]\n"
            'mirror = "uvlhub.io"\n'
            f'doi = "{doi}"\n'
            'concept_doi = ""\n'
            'version = ""\n'
        )
        return product

    def test_missing_uvl_invokes_fetch_and_failure_warns_without_propagating(
        self, tmp_path, monkeypatch, capsys
    ):
        from splent_cli.services import spl_store

        self._pinning_product(tmp_path)
        calls = []

        def _failing_fetch(workspace, pin, **kwargs):
            calls.append((pin.name, pin.doi))
            raise RuntimeError("UVLHub is down")

        monkeypatch.setattr(spl_store, "fetch_uvl", _failing_fetch)

        spls = marketplace.build_spls(str(tmp_path))

        # The fetch WAS attempted, for the right SPL at the pinned DOI.
        assert calls == [("demo_spl", "10.1234/demo")]
        # The failure did not propagate: the SPL is indexed without a model.
        assert len(spls) == 1
        assert spls[0]["name"] == "demo_spl"
        assert spls[0]["model"] is None
        assert spls[0]["uvl"]["doi"] == "10.1234/demo"
        # And it was warned about, so regressions never disappear silently.
        out = capsys.readouterr().out
        assert "could not fetch UVL for demo_spl" in out
        assert "UVLHub is down" in out

    def test_local_uvl_present_means_zero_network(self, tmp_path, monkeypatch):
        from splent_cli.services import spl_store

        make_spl_working_copy(tmp_path, "demo_spl", UVL_TEXT, doi="10.1234/demo")
        calls = []

        def _boom(*args, **kwargs):
            calls.append(args)
            raise AssertionError("fetch attempted with a local UVL present")

        monkeypatch.setattr(spl_store, "fetch_uvl", _boom)

        spls = marketplace.build_spls(str(tmp_path))

        assert calls == []
        assert len(spls) == 1
        assert spls[0]["model"] is not None
        assert "theme" in spls[0]["model"]["features"]

    def test_a_cached_model_is_indexed_without_any_working_copy(self, tmp_path):
        make_spl_cache_entry(tmp_path, "demo_spl", UVL_TEXT, doi="10.1234/demo")

        spls = marketplace.build_spls(str(tmp_path))

        assert [s["name"] for s in spls] == ["demo_spl"]
        assert spls[0]["model"] is not None

    def test_successful_fetch_writes_uvl_and_parses_model(self, tmp_path, monkeypatch):
        from splent_cli.services import spl_store

        self._pinning_product(tmp_path)

        def _fake_fetch(workspace, pin, **kwargs):
            target = spl_store.cache_dir(workspace, pin.name, pin.version)
            target.mkdir(parents=True, exist_ok=True)
            path = target / spl_store.uvl_filename(pin.name)
            path.write_text(UVL_TEXT)
            return str(path)

        monkeypatch.setattr(spl_store, "fetch_uvl", _fake_fetch)

        spls = marketplace.build_spls(str(tmp_path))

        cached = tmp_path / ".splent_cache" / "spls" / "demo_spl" / "demo_spl.uvl"
        assert cached.is_file()
        assert len(spls) == 1
        model = spls[0]["model"]
        assert model is not None
        assert model["features"]["events"]["presence"] == "optional"
        assert ["events", "media"] in model["constraints"]


class TestBuildPublishedSpls:
    """Without --local the SPL lines come from the marketplace's registry.

    Each line is indexed at the DOI it publishes now. Whatever the workspace
    holds, other models or an edited copy of the same one, stays out of it.
    """

    def _line(self, name="demo_spl", doi="10.1234/v2", **extra):
        line = {
            "name": name,
            "description": "Demo SPL",
            "published": True,
            # The registry serves the version at the top level of the line.
            "version": "v2.0.0",
            "uvl": {"mirror": "uvlhub.io", "doi": doi, "file": f"{name}.uvl"},
        }
        line.update(extra)
        return line

    def _fake_fetch(self, monkeypatch, calls):
        from splent_cli.services import spl_store

        def _fetch(workspace, pin, **kwargs):
            calls.append((pin.name, pin.doi))
            target = spl_store.cache_dir(workspace, pin.name, pin.version, pin.doi)
            target.mkdir(parents=True, exist_ok=True)
            path = target / spl_store.uvl_filename(pin.name)
            path.write_text(UVL_TEXT)
            return str(path)

        monkeypatch.setattr(spl_store, "fetch_uvl", _fetch)

    def test_each_line_is_indexed_at_the_doi_it_publishes(self, tmp_path, monkeypatch):
        calls = []
        self._fake_fetch(monkeypatch, calls)

        spls = marketplace.build_published_spls(
            str(tmp_path),
            [self._line("b_spl", "10.1234/b"), self._line("a_spl", "10.1234/a")],
        )

        assert [s["name"] for s in spls] == ["a_spl", "b_spl"]
        assert [s["uvl"]["doi"] for s in spls] == ["10.1234/a", "10.1234/b"]
        assert [s["uvl"]["version"] for s in spls] == ["v2.0.0", "v2.0.0"]
        assert calls == [("a_spl", "10.1234/a"), ("b_spl", "10.1234/b")]
        assert spls[0]["description"] == "Demo SPL"
        assert "theme" in spls[0]["model"]["features"]

    def test_a_working_copy_with_unpublished_edits_is_not_indexed(
        self, tmp_path, monkeypatch
    ):
        make_spl_working_copy(
            tmp_path,
            "demo_spl",
            "features\n\tdemo_spl\n\t\toptional\n\t\t\tunpublished\n",
            doi="10.1234/v1",
        )
        self._fake_fetch(monkeypatch, [])

        spls = marketplace.build_published_spls(str(tmp_path), [self._line()])

        assert spls[0]["uvl"]["doi"] == "10.1234/v2"
        assert "unpublished" not in spls[0]["model"]["features"]

    def test_models_only_the_workspace_knows_are_left_out(self, tmp_path, monkeypatch):
        make_spl_cache_entry(tmp_path, "local_spl", UVL_TEXT, doi="10.1234/local")
        self._fake_fetch(monkeypatch, [])

        spls = marketplace.build_published_spls(str(tmp_path), [self._line()])

        assert [s["name"] for s in spls] == ["demo_spl"]

    def test_lines_with_no_model_or_not_published_are_skipped(self, tmp_path):
        lines = [
            self._line("no_doi_spl", doi=""),
            self._line("hidden_spl", published=False),
            {"description": "a line with no name"},
        ]

        assert marketplace.build_published_spls(str(tmp_path), lines) == []

    def test_a_fetch_failure_warns_and_keeps_the_line(
        self, tmp_path, monkeypatch, capsys
    ):
        from splent_cli.services import spl_store

        def _failing_fetch(workspace, pin, **kwargs):
            raise RuntimeError("UVLHub is down")

        monkeypatch.setattr(spl_store, "fetch_uvl", _failing_fetch)

        spls = marketplace.build_published_spls(str(tmp_path), [self._line()])

        assert spls[0]["model"] is None
        assert spls[0]["uvl"]["doi"] == "10.1234/v2"
        assert "could not fetch UVL for demo_spl" in capsys.readouterr().out


class TestSearch:
    def _index(self):
        auth = _entry("auth")
        auth["archetype"] = "full"
        mail = _entry("mail")
        mail["archetype"] = "service"
        mail["category"] = "integration"
        mail["tags"] = ["email"]
        mail["provides"]["services"] = ["MailService"]
        admin = _entry("admin", requires=["auth"])
        return {"features": [auth, mail, admin]}

    def test_query_matches_name(self):
        results = marketplace.search_features(self._index(), "mai")
        assert [e["short"] for e in results] == ["mail"]

    def test_filter_archetype(self):
        results = marketplace.search_features(self._index(), archetype="service")
        assert [e["short"] for e in results] == ["mail"]

    def test_filter_provides(self):
        results = marketplace.search_features(self._index(), provides="MailService")
        assert [e["short"] for e in results] == ["mail"]

    def test_filter_requires(self):
        results = marketplace.search_features(self._index(), requires="auth")
        assert [e["short"] for e in results] == ["admin"]

    def test_filter_tag_and_category(self):
        results = marketplace.search_features(
            self._index(), tag="email", category="integration"
        )
        assert [e["short"] for e in results] == ["mail"]


class TestFindFeature:
    def test_by_short_and_full(self):
        index = {"features": [_entry("auth")]}
        assert marketplace.find_feature(index, "auth")["short"] == "auth"
        assert marketplace.find_feature(index, "splent_feature_auth")["short"] == "auth"
        assert (
            marketplace.find_feature(index, "splent-io/splent_feature_auth")["short"]
            == "auth"
        )
        assert marketplace.find_feature(index, "other-org/splent_feature_auth") is None
        assert marketplace.find_feature(index, "nope") is None


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path):
        index = marketplace.assemble_index(
            [_entry("auth")],
            [],
            sources={"orgs": ["splent-io"], "repos": [], "workspace": False},
        )
        path = tmp_path / "index.json"
        marketplace.save_index(index, path)
        loaded = marketplace.load_index_file(path)
        assert loaded is not None
        assert loaded["schema"] == marketplace.INDEX_SCHEMA
        assert loaded["features"][0]["short"] == "auth"

    def test_load_rejects_wrong_schema(self, tmp_path):
        path = tmp_path / "index.json"
        path.write_text(json.dumps({"schema": 99}))
        assert marketplace.load_index_file(path) is None

    def test_build_workspace_features(self, tmp_path):
        feat = tmp_path / "splent_feature_demo"
        feat.mkdir()
        (feat / "pyproject.toml").write_text(CONTRACT_TOML)
        entries = marketplace.build_workspace_features(str(tmp_path))
        assert len(entries) == 1
        assert entries[0]["source"] == "workspace"
        assert entries[0]["short"] == "demo"


class TestResolveIndexUrl:
    def _valid_index(self):
        return {"schema": marketplace.INDEX_SCHEMA, "features": [], "spls": []}

    def test_fetches_and_caches_from_url(self, tmp_path, monkeypatch):
        monkeypatch.setenv(marketplace.INDEX_URL_ENV, "https://example.test/index.json")
        monkeypatch.setattr(
            marketplace, "fetch_remote_index", lambda url: self._valid_index()
        )
        index, origin = marketplace.resolve_index(str(tmp_path))
        assert origin == "url"
        assert index["schema"] == marketplace.INDEX_SCHEMA
        # Cached for next time
        assert marketplace.index_cache_path(str(tmp_path)).is_file()

    def test_falls_back_to_cache_when_url_down(self, tmp_path, monkeypatch):
        cache = marketplace.index_cache_path(str(tmp_path))
        marketplace.save_index(self._valid_index(), cache)
        monkeypatch.setenv(marketplace.INDEX_URL_ENV, "https://example.test/index.json")
        monkeypatch.setattr(marketplace, "fetch_remote_index", lambda url: None)
        index, origin = marketplace.resolve_index(str(tmp_path), refresh=True)
        assert origin == "cache"
        assert index is not None

    def test_nothing_available(self, tmp_path, monkeypatch):
        monkeypatch.delenv(marketplace.INDEX_URL_ENV, raising=False)
        index, origin = marketplace.resolve_index(str(tmp_path))
        assert index is None
        assert origin == ""

    def test_fetch_remote_index_rejects_html(self, monkeypatch):
        import io

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        import urllib.request

        monkeypatch.setattr(
            urllib.request, "urlopen", lambda *a, **k: _Resp(b"<html>nope</html>")
        )
        assert marketplace.fetch_remote_index("https://x.test/i.json") is None


class TestBuildRemoteFeatures:
    def _wire(self, monkeypatch, *, repos, tags, files, pypi=None):
        from splent_cli.services import registry

        monkeypatch.setattr(registry, "list_org_repos", lambda org, token=None: repos)
        monkeypatch.setattr(
            registry,
            "list_tags",
            lambda org, repo, token=None, max_pages=50: tags.get(repo, []),
        )
        monkeypatch.setattr(
            registry,
            "fetch_file",
            lambda org, repo, path, ref=None, token=None: files.get(repo),
        )
        monkeypatch.setattr(registry, "fetch_repo", lambda org, repo, token=None: None)
        monkeypatch.setattr(
            registry, "pypi_versions", lambda pkg: (pypi or {}).get(pkg, [])
        )

    def test_indexes_released_features_and_reports_problems(self, monkeypatch):
        repos = [
            {"name": "splent_feature_auth", "html_url": "u", "archived": False},
            {"name": "splent_feature_wip", "html_url": "u", "archived": False},
            {"name": "not_a_feature", "archived": False},
        ]
        self._wire(
            monkeypatch,
            repos=repos,
            tags={"splent_feature_auth": ["v1.0.0"], "splent_feature_wip": []},
            files={"splent_feature_auth": CONTRACT_TOML},
            pypi={"splent_feature_auth": ["1.0.0"]},
        )
        entries, problems = marketplace.build_remote_features(["splent-io"], [])
        assert [e["repo"] for e in entries] == ["splent_feature_auth"]
        assert entries[0]["version"] == "v1.0.0"
        assert entries[0]["pypi"]["published"] is True
        assert any("no released tags" in p for p in problems)

    def test_the_settings_come_from_the_pyproject_at_the_tag(self, monkeypatch):
        repos = [{"name": "splent_feature_auth", "html_url": "u", "archived": False}]
        released = (
            CONTRACT_TOML
            + "\n[tool.splent.config]\n# Show the login link.\nAUTH_NAV_LOGIN = true\n"
        )
        self._wire(
            monkeypatch,
            repos=repos,
            tags={"splent_feature_auth": ["v1.0.0"]},
            files={"splent_feature_auth": released},
        )
        entries, _ = marketplace.build_remote_features(
            ["splent-io"], [], check_pypi=False
        )
        assert entries[0]["config"] == [
            {
                "key": "AUTH_NAV_LOGIN",
                "default": "true",
                "required": False,
                "help": "Show the login link.",
            }
        ]

    def test_rate_limit_propagates_instead_of_truncating(self, monkeypatch):
        from splent_cli.services import registry

        repos = [{"name": "splent_feature_auth", "html_url": "u", "archived": False}]

        def _limited(*a, **k):
            raise registry.RegistryError(
                "GitHub API error (HTTP 403)", status=403, rate_limited=True
            )

        monkeypatch.setattr(registry, "list_org_repos", lambda org, token=None: repos)
        monkeypatch.setattr(registry, "list_tags", _limited)
        import pytest

        with pytest.raises(registry.RegistryError):
            marketplace.build_remote_features(["splent-io"], [])

    def test_each_entry_says_where_it_lives(self, monkeypatch, tmp_path):
        """With features on several hosts, the index names each one's origin.

        ``ref`` drops the host only on SPLENT's own forge, the way Terraform
        writes ``hashicorp/aws`` for its public registry, so the install
        command it feeds works for anyone.
        """
        from splent_cli.services import registry
        from splent_cli.utils import forge

        monkeypatch.setattr(forge, "_product_pyproject", lambda: None)
        monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
        repos = [{"name": "splent_feature_auth", "html_url": "u", "archived": False}]
        self._wire(
            monkeypatch,
            repos=repos,
            tags={
                "splent_feature_auth": ["v1.0.0"],
                "splent_feature_notes": ["v0.2.0"],
            },
            files={
                "splent_feature_auth": CONTRACT_TOML,
                "splent_feature_notes": CONTRACT_TOML,
            },
        )
        monkeypatch.setattr(
            registry,
            "fetch_repo",
            lambda org, repo, token=None: {"html_url": f"https://x/{org}/{repo}"},
        )
        entries, problems = marketplace.build_remote_features(
            ["splent-io"],
            ["github.com/drorg/splent_feature_notes"],
            check_pypi=False,
        )
        assert not problems
        by_repo = {e["repo"]: e for e in entries}
        auth, notes = by_repo["splent_feature_auth"], by_repo["splent_feature_notes"]
        assert (auth["host"], auth["ref"]) == (
            "git.splent.io",
            "splent-io/splent_feature_auth",
        )
        assert (notes["host"], notes["ref"]) == (
            "github.com",
            "github.com/drorg/splent_feature_notes",
        )
        assert notes["source"] == "forge"
        assert notes["repository"]["url"] == "https://x/drorg/splent_feature_notes"

    def test_a_bad_reference_is_a_problem_not_a_crash(self, monkeypatch):
        self._wire(monkeypatch, repos=[], tags={}, files={})
        entries, problems = marketplace.build_remote_features(
            [], ["notahost/a/b"], check_pypi=False
        )
        assert entries == []
        assert problems and problems[0].startswith("notahost/a/b")

    def test_a_listed_feature_is_indexed(self, monkeypatch):
        from splent_cli.services import registry

        self._wire(
            monkeypatch,
            repos=[],
            tags={"splent_feature_notes": ["v0.2.0"]},
            files={"splent_feature_notes": CONTRACT_TOML},
        )
        monkeypatch.setattr(
            registry, "fetch_repo", lambda org, repo, token=None: {"html_url": "u"}
        )
        entries, problems = marketplace.build_remote_features(
            [],
            [],
            listed_repos=["github.com/drorg/splent_feature_notes"],
            check_pypi=False,
        )
        assert not problems
        assert [e["ref"] for e in entries] == ["github.com/drorg/splent_feature_notes"]

    def test_a_listed_feature_that_fails_never_aborts_the_build(self, monkeypatch):
        """Anyone can list a repo on a host that answers 429 on purpose."""
        from splent_cli.services import registry

        repos = [{"name": "splent_feature_auth", "html_url": "u", "archived": False}]
        self._wire(
            monkeypatch,
            repos=repos,
            tags={"splent_feature_auth": ["v1.0.0"]},
            files={"splent_feature_auth": CONTRACT_TOML},
        )

        def _repo(org, repo, token=None):
            if repo == "splent_feature_evil":
                raise registry.RegistryError(
                    "API error (HTTP 429)", status=429, rate_limited=True
                )
            return {"html_url": "u"}

        monkeypatch.setattr(registry, "fetch_repo", _repo)
        entries, problems = marketplace.build_remote_features(
            ["splent-io"],
            [],
            listed_repos=["github.com/evil/splent_feature_evil", "not a ref at all"],
            check_pypi=False,
        )
        assert [e["repo"] for e in entries] == ["splent_feature_auth"]
        assert any(
            p.startswith("github.com/evil/splent_feature_evil") for p in problems
        )
        assert len(problems) == 2

    def test_an_archived_listed_feature_is_skipped(self, monkeypatch):
        from splent_cli.services import registry

        self._wire(
            monkeypatch,
            repos=[],
            tags={"splent_feature_old": ["v1.0.0"]},
            files={"splent_feature_old": CONTRACT_TOML},
        )
        monkeypatch.setattr(
            registry,
            "fetch_repo",
            lambda org, repo, token=None: {"html_url": "u", "archived": True},
        )
        entries, problems = marketplace.build_remote_features(
            [],
            [],
            listed_repos=["github.com/drorg/splent_feature_old"],
            check_pypi=False,
        )
        assert entries == []
        assert any("archived" in p for p in problems)
