"""The pieces feature:upgrade plans with.

Everything here is pure or works on a fake: pip runs against a fake report,
PyPI and the forge are never reached, and a product pyproject with comments is
edited in place. What a test pins is what the operator relies on: the set pip
is asked about, what its report means, which migrations an upgrade adds or
loses, and that only the pin strings of pyproject.toml change.
"""

import io
import json
import subprocess
import tarfile
import tomllib
import zipfile

import pytest

from splent_cli.utils import upgrade_plan as up


# ── A product pyproject with comments ─────────────────────────────────

PRODUCT = """\
[project]
name = "shop_app"
version = "0.0.1"
dependencies = []

[project.optional-dependencies]
core = [
    "splent_framework",
]

# Features come first, the order matters to nobody but humans.
[tool.splent]
cli_version = "1.14.0"
features = [
    "splent_io/splent_feature_theme@v0.10.0",   # the look
    # auth gained roles in 1.18.0, see the config below
    "splent_io/splent_feature_auth@v1.6.2",
    'splent-io/splent_feature_mail@v1.4.0',
]
features_dev = ["splent_io/splent_feature_notes"]  # editable while we work on it
features_prod = []
spl = "shop_spl"

[tool.splent.config]
# Read once, by auth's role migration. Was "splent_io/splent_feature_auth@v1.6.2"
# when this comment was written, and the comment must survive the upgrade.
AUTH_MIGRATION_LEGACY_ROLE = "user"
PINNED_ONCE = "splent_io/splent_feature_auth@v1.6.2"
"""


def _changed_lines(before: str, after: str) -> list[tuple[str, str]]:
    old, new = before.splitlines(), after.splitlines()
    assert len(old) == len(new), "lines were added or removed"
    return [(a, b) for a, b in zip(old, new) if a != b]


class TestPinsAreEditedInPlace:
    def test_only_the_pin_strings_change(self):
        after = up.replace_feature_pins(
            PRODUCT,
            {
                "splent_io/splent_feature_auth@v1.6.2": (
                    "splent_io/splent_feature_auth@v1.18.0"
                ),
                "splent_io/splent_feature_theme@v0.10.0": (
                    "splent_io/splent_feature_theme@v0.12.1"
                ),
            },
        )

        assert _changed_lines(PRODUCT, after) == [
            (
                '    "splent_io/splent_feature_theme@v0.10.0",   # the look',
                '    "splent_io/splent_feature_theme@v0.12.1",   # the look',
            ),
            (
                '    "splent_io/splent_feature_auth@v1.6.2",',
                '    "splent_io/splent_feature_auth@v1.18.0",',
            ),
        ]

    def test_every_comment_survives(self):
        after = up.replace_feature_pins(
            PRODUCT,
            {
                "splent_io/splent_feature_auth@v1.6.2": "splent_io/splent_feature_auth@v1.18.0"
            },
        )

        comments = [line for line in PRODUCT.splitlines() if "#" in line]
        for line in comments:
            if "splent_feature_theme" in line:
                continue
            assert line in after.splitlines()

    def test_the_same_string_outside_the_feature_lists_is_left_alone(self):
        after = up.replace_feature_pins(
            PRODUCT,
            {
                "splent_io/splent_feature_auth@v1.6.2": "splent_io/splent_feature_auth@v1.18.0"
            },
        )

        data = tomllib.loads(after)
        assert data["tool"]["splent"]["config"]["PINNED_ONCE"] == (
            "splent_io/splent_feature_auth@v1.6.2"
        )
        assert '"splent_io/splent_feature_auth@v1.6.2"\n# when' in after

    def test_a_literal_string_keeps_its_quotes(self):
        after = up.replace_feature_pins(
            PRODUCT,
            {
                "splent-io/splent_feature_mail@v1.4.0": "splent-io/splent_feature_mail@v1.4.3"
            },
        )

        assert "    'splent-io/splent_feature_mail@v1.4.3'," in after.splitlines()

    def test_an_editable_entry_in_an_inline_list_is_pinned(self):
        after = up.replace_feature_pins(
            PRODUCT,
            {"splent_io/splent_feature_notes": "splent_io/splent_feature_notes@v0.2.0"},
        )

        assert _changed_lines(PRODUCT, after) == [
            (
                'features_dev = ["splent_io/splent_feature_notes"]  '
                "# editable while we work on it",
                'features_dev = ["splent_io/splent_feature_notes@v0.2.0"]  '
                "# editable while we work on it",
            )
        ]

    def test_the_legacy_location_is_edited_too(self):
        legacy = (
            '[project]\nname = "x"\n\n[project.optional-dependencies]\n'
            'features = [\n    "splent_io/splent_feature_auth@v1.0.0",  # old place\n]\n'
        )

        after = up.replace_feature_pins(
            legacy,
            {
                "splent_io/splent_feature_auth@v1.0.0": "splent_io/splent_feature_auth@v1.1.0"
            },
        )

        assert '    "splent_io/splent_feature_auth@v1.1.0",  # old place' in after

    def test_a_declaration_it_cannot_reach_is_refused_not_guessed(self):
        """An inline table hides the list from a line based edit. The result is
        checked against what was asked, so it raises instead of writing a file
        that pins something else."""
        inline = (
            'tool = { splent = { features = ["splent_io/splent_feature_auth@v1.0.0"] } }\n'
            '\n[project]\nname = "x"\n'
        )

        with pytest.raises(up.PinEditError):
            up.replace_feature_pins(
                inline,
                {
                    "splent_io/splent_feature_auth@v1.0.0": (
                        "splent_io/splent_feature_auth@v1.1.0"
                    )
                },
            )

    def test_an_entry_no_feature_list_declares_is_refused(self):
        with pytest.raises(up.PinEditError):
            up.replace_feature_pins(
                PRODUCT,
                {
                    "splent_io/splent_feature_post@v0.1.0": (
                        "splent_io/splent_feature_post@v0.2.0"
                    )
                },
            )

    def test_nothing_to_replace_returns_the_text_unchanged(self):
        assert up.replace_feature_pins(PRODUCT, {}) == PRODUCT


# ── What the product declares ─────────────────────────────────────────


class TestDeclaredFeatures:
    def test_every_list_once_with_its_declarations(self):
        data = tomllib.loads(
            "[tool.splent]\n"
            'features = ["splent_io/splent_feature_auth@v1.6.2"]\n'
            'features_dev = ["splent_feature_notes"]\n'
            'features_prod = ["splent-io/splent_feature_auth@v1.6.2"]\n'
            "[tool.splent.distributions]\n"
            'splent_feature_notes = "splent-feature-notes-alice"\n'
        )

        features = up.declared_features(data)

        assert [(f.name, f.version, f.dist) for f in features] == [
            ("splent_feature_auth", "v1.6.2", "splent_feature_auth"),
            ("splent_feature_notes", None, "splent-feature-notes-alice"),
        ]
        auth = features[0]
        assert auth.ns_fs == "splent_io"
        assert auth.ns_forge == "splent-io"
        assert auth.entries == (
            ("features", "splent_io/splent_feature_auth@v1.6.2"),
            ("features_prod", "splent-io/splent_feature_auth@v1.6.2"),
        )
        assert auth.short == "auth"
        assert auth.pypi_version == "1.6.2"


class TestFrameworkRequirement:
    def test_the_range_the_product_declares(self):
        data = tomllib.loads(
            '[project.optional-dependencies]\ncore = ["splent_framework>=1.16,<2"]\n'
        )
        assert up.framework_requirement(data) == "splent_framework<2,>=1.16"

    def test_no_range_leaves_it_to_the_features_and_the_cli(self):
        assert up.framework_requirement(tomllib.loads(PRODUCT)) == "splent_framework"


# ── What pip is asked ─────────────────────────────────────────────────


def _features(text: str):
    return up.declared_features(tomllib.loads(text))


SET = (
    "[tool.splent]\nfeatures = ["
    '"splent_io/splent_feature_auth@v1.6.2", '
    '"splent_io/splent_feature_theme@v0.10.0", '
    '"splent_io/splent_feature_notes", '
    '"splent_io/splent_feature_editions@v0.0.1", '
    '"splent_io/splent_feature_mail@v2.0.0"]\n'
)
RELEASES = {
    "splent_feature_auth": ["1.6.2", "1.18.0"],
    "splent_feature_theme": ["0.10.0", "0.12.1"],
    "splent_feature_notes": ["0.1.0", "0.2.0"],
    "splent_feature_editions": None,
    "splent_feature_mail": ["1.0.0"],
}


class TestRequirements:
    def test_a_whole_product_asks_for_anything_at_or_above_each_pin(self):
        features = _features(SET)

        reqs = up.build_requirements(
            features,
            targets={f.name for f in features},
            releases=RELEASES,
            framework="splent_framework",
            cli_version="1.27.1",
        )

        assert reqs.lines == [
            "splent_feature_auth>=1.6.2",
            "splent_feature_theme>=0.10.0",
            "splent_feature_notes",
            "splent_framework",
            "splent_cli==1.27.1",
        ]
        assert set(reqs.excluded) == {"splent_feature_editions", "splent_feature_mail"}
        assert "not on PyPI" in reqs.excluded["splent_feature_editions"]
        assert "v2.0.0" in reqs.excluded["splent_feature_mail"]

    def test_one_feature_keeps_the_others_where_they_are(self):
        features = _features(SET)

        reqs = up.build_requirements(
            features,
            targets={"splent_feature_auth"},
            releases=RELEASES,
            framework="splent_framework",
            cli_version=None,
        )

        assert reqs.lines == [
            "splent_feature_auth>=1.6.2",
            "splent_feature_theme==0.10.0",
            "splent_framework",
            "splent_cli",
        ]
        # An editable feature and one PyPI does not serve at its pin cannot be
        # held in place by pip, so they are left out and said so.
        assert set(reqs.excluded) == {
            "splent_feature_notes",
            "splent_feature_editions",
            "splent_feature_mail",
        }


# ── pip's answer ──────────────────────────────────────────────────────


def _report(*installs):
    return {
        "version": "1",
        "install": [
            {
                "metadata": {"name": name, "version": version},
                "download_info": {"url": f"https://files.example/{name}-{version}.whl"},
                "requested": requested,
            }
            for name, version, requested in installs
        ],
    }


class FakePip:
    """Stands in for ``python -m pip``: writes the report it was given."""

    def __init__(self, report=None, returncode=0, stderr=""):
        self.report = report
        self.returncode = returncode
        self.stderr = stderr
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if self.report is not None:
            path = cmd[cmd.index("--report") + 1]
            with open(path, "w") as f:
                json.dump(self.report, f)
        return subprocess.CompletedProcess(cmd, self.returncode, "", self.stderr)


class TestPipResolution:
    def test_the_report_names_what_installs_together(self, monkeypatch):
        fake = FakePip(
            _report(
                ("splent_feature_auth", "1.18.0", True),
                ("splent_framework", "1.16.1", True),
                ("splent_cli", "1.27.1", True),
                ("Flask", "3.1.0", False),
            )
        )
        monkeypatch.setattr(up, "run", fake)

        resolved = up.resolve_with_pip(["splent_feature_auth>=1.6.2", "splent_cli"])

        assert resolved["splent-feature-auth"].version == "1.18.0"
        assert resolved["splent-framework"].version == "1.16.1"
        assert resolved["splent-cli"].url.endswith("splent_cli-1.27.1.whl")
        cmd = fake.calls[0]
        assert cmd[1:4] == ["-m", "pip", "install"]
        for flag in ("--dry-run", "--ignore-installed", "--report", "--no-cache-dir"):
            assert flag in cmd
        assert cmd[-2:] == ["splent_feature_auth>=1.6.2", "splent_cli"]

    def test_a_conflict_carries_what_pip_said(self, monkeypatch):
        said = (
            "ERROR: Cannot install splent_feature_a and splent_feature_b because "
            "these package versions have conflicting dependencies.\n"
            "The conflict is caused by:\n"
            "    splent_feature_a 1.0 depends on splent_framework>=1.17\n"
        )
        monkeypatch.setattr(up, "run", FakePip(returncode=1, stderr=said))

        with pytest.raises(up.PipFailed) as err:
            up.resolve_with_pip(["splent_feature_a", "splent_feature_b"])

        assert (
            "splent_feature_a 1.0 depends on splent_framework>=1.17" in err.value.output
        )

    def test_the_names_are_compared_the_way_pip_compares_them(self):
        resolved = up.parse_pip_report(_report(("Splent.Feature_Auth", "1.0.0", True)))
        assert list(resolved) == ["splent-feature-auth"]


# ── Migrations ────────────────────────────────────────────────────────

INITIAL = '''"""splent_feature_auth

Revision ID: 990210b54b52
Revises:
"""
revision = "990210b54b52"
down_revision = None
'''

ROLE = '''"""Add role to user (shared authorization vocabulary for role_required).

More words.
"""
revision: str = "auth0002_role"
down_revision: str | None = "990210b54b52"
'''

TAGS = '''"""Tags on notes."""
revision = "auth0003_tags"
down_revision = "auth0002_role"
'''

MERGE = """revision = "m1"
down_revision = ("a1", "b1")
"""


def _feature_dir(root, scripts: dict[str, str], name="splent_feature_auth"):
    versions = root / "src" / "splent_io" / name / "migrations" / "versions"
    versions.mkdir(parents=True)
    for filename, body in scripts.items():
        (versions / filename).write_text(body)
    return root


class TestReadingMigrations:
    def test_a_checkout(self, tmp_path):
        root = _feature_dir(
            tmp_path, {"990210b54b52_auth.py": INITIAL, "auth0002_role.py": ROLE}
        )

        found = up.migrations_in_dir(root, "splent_feature_auth")

        assert set(found) == {"990210b54b52", "auth0002_role"}
        role = found["auth0002_role"]
        assert role.down_revisions == ("990210b54b52",)
        assert role.description == (
            "Add role to user (shared authorization vocabulary for role_required)."
        )
        assert role.filename == "auth0002_role.py"

    def test_a_feature_without_migrations_has_none(self, tmp_path):
        (tmp_path / "src" / "splent_io" / "splent_feature_theme").mkdir(parents=True)
        assert up.migrations_in_dir(tmp_path, "splent_feature_theme") == {}

    def test_a_merge_revision_keeps_both_parents(self):
        found = up.parse_migration(MERGE, "m1.py")
        assert found.down_revisions == ("a1", "b1")
        assert found.description == "m1.py"

    def test_a_wheel(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            base = "splent_io/splent_feature_auth/migrations/versions/"
            zf.writestr(base + "990210b54b52_auth.py", INITIAL)
            zf.writestr(base + "auth0002_role.py", ROLE)
            zf.writestr("splent_io/splent_feature_auth/migrations/env.py", "x = 1\n")

        found = up.migrations_in_archive(buf.getvalue(), "splent_feature_auth")

        assert set(found) == {"990210b54b52", "auth0002_role"}

    def test_an_sdist(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            data = ROLE.encode()
            info = tarfile.TarInfo(
                "splent_feature_auth-1.18.0/src/splent_io/splent_feature_auth/"
                "migrations/versions/auth0002_role.py"
            )
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        found = up.migrations_in_archive(buf.getvalue(), "splent_feature_auth")

        assert set(found) == {"auth0002_role"}


class TestContinuity:
    def _scripts(self, *bodies):
        return {
            m.revision: m
            for m in (up.parse_migration(b, f"{i}.py") for i, b in enumerate(bodies))
        }

    def test_new_migrations_are_listed_in_the_order_they_apply(self):
        old = self._scripts(INITIAL)
        new = self._scripts(TAGS, ROLE, INITIAL)

        result = up.check_continuity(old, new)

        assert result.ok
        assert [m.revision for m in result.added] == ["auth0002_role", "auth0003_tags"]

    def test_a_revision_the_new_version_drops_is_refused(self):
        old = self._scripts(INITIAL, ROLE)
        new = self._scripts(INITIAL)

        result = up.check_continuity(old, new)

        assert not result.ok
        assert result.missing == ["auth0002_role"]

    def test_a_revision_that_now_revises_something_else_is_refused(self):
        old = self._scripts(INITIAL, ROLE)
        rewritten = ROLE.replace('"990210b54b52"', '"somethingelse"')
        new = self._scripts(INITIAL, rewritten)

        result = up.check_continuity(old, new)

        assert not result.ok
        assert result.reparented == ["auth0002_role"]

    def test_no_migrations_on_either_side_is_continuous(self):
        result = up.check_continuity({}, {})
        assert result.ok and result.added == []


# ── Where the migrations of a version are read from ──────────────────


def _wheel(name: str, scripts: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"splent_io/{name}/__init__.py", "")
        for filename, body in scripts.items():
            zf.writestr(f"splent_io/{name}/migrations/versions/{filename}", body)
    return buf.getvalue()


AUTH_FEATURE = up.DeclaredFeature(
    name="splent_feature_auth",
    ns_fs="splent_io",
    version="v1.6.2",
    dist="splent_feature_auth",
    entries=(("features", "splent_io/splent_feature_auth@v1.6.2"),),
)


class TestFeatureMigrations:
    def _no_network(self, monkeypatch):
        def refuse(*args, **kwargs):
            raise AssertionError("no network expected")

        monkeypatch.setattr(up, "download", refuse)
        monkeypatch.setattr(up, "pypi_file_url", refuse)

    def test_a_cached_version_is_read_from_the_cache(self, tmp_path, monkeypatch):
        self._no_network(monkeypatch)
        cache = tmp_path / ".splent_cache" / "features"
        _feature_dir(
            cache / "splent_io" / "splent_feature_auth@v1.6.2",
            {"990210b54b52_auth.py": INITIAL},
        )

        found = up.feature_migrations(
            AUTH_FEATURE, "v1.6.2", workspace=tmp_path, cache_root=cache
        )

        assert set(found) == {"990210b54b52"}

    def test_the_file_pip_named_is_read_when_not_cached(self, tmp_path, monkeypatch):
        seen = []
        monkeypatch.setattr(
            up,
            "download",
            lambda url: seen.append(url)
            or _wheel("splent_feature_auth", {"r.py": ROLE}),
        )
        monkeypatch.setattr(up, "pypi_file_url", lambda *a: pytest.fail("asked PyPI"))

        found = up.feature_migrations(
            AUTH_FEATURE,
            "v1.18.0",
            workspace=tmp_path,
            cache_root=tmp_path / "cache",
            url="https://files.example/auth-1.18.0.whl",
        )

        assert set(found) == {"auth0002_role"}
        assert seen == ["https://files.example/auth-1.18.0.whl"]

    def test_pypi_is_asked_for_the_file_of_that_version(self, tmp_path, monkeypatch):
        asked = []
        monkeypatch.setattr(
            up,
            "pypi_file_url",
            lambda dist, version: asked.append((dist, version)) or "https://x/w.whl",
        )
        monkeypatch.setattr(
            up, "download", lambda url: _wheel("splent_feature_auth", {"i.py": INITIAL})
        )

        found = up.feature_migrations(
            AUTH_FEATURE, "v1.6.2", workspace=tmp_path, cache_root=tmp_path / "cache"
        )

        assert asked == [("splent_feature_auth", "1.6.2")]
        assert set(found) == {"990210b54b52"}

    def test_a_version_pypi_does_not_serve_is_read_from_its_tag(
        self, tmp_path, monkeypatch
    ):
        from splent_cli.services import remote

        monkeypatch.setattr(up, "pypi_file_url", lambda dist, version: None)
        cloned = []

        def fake_clone(repo, dest, rev=None, depth=1):
            cloned.append((repo.namespace, repo.name, rev))
            from pathlib import Path

            _feature_dir(Path(dest), {"i.py": INITIAL})
            return remote.CLONE_SUCCESS, "ssh", ""

        monkeypatch.setattr(remote.Repository, "clone", fake_clone)

        found = up.feature_migrations(
            AUTH_FEATURE, "v1.6.2", workspace=tmp_path, cache_root=tmp_path / "cache"
        )

        assert cloned == [("splent-io", "splent_feature_auth", "v1.6.2")]
        assert set(found) == {"990210b54b52"}

    def test_the_editable_copy_stands_for_an_editable_declaration(
        self, tmp_path, monkeypatch
    ):
        self._no_network(monkeypatch)
        root = _feature_dir(tmp_path / "splent_feature_auth", {"i.py": INITIAL})
        (root / "pyproject.toml").write_text(
            '[project]\nname = "x"\n\n[tool.splent.contract]\n'
        )

        found = up.feature_migrations(
            AUTH_FEATURE, None, workspace=tmp_path, cache_root=tmp_path / "cache"
        )

        assert set(found) == {"990210b54b52"}

    def test_no_editable_copy_is_a_lookup_failure_not_an_empty_history(
        self, tmp_path, monkeypatch
    ):
        self._no_network(monkeypatch)

        with pytest.raises(up.LookupFailed):
            up.feature_migrations(
                AUTH_FEATURE, None, workspace=tmp_path, cache_root=tmp_path / "cache"
            )


class TestPyPI:
    def test_a_project_pypi_does_not_have_is_none(self, monkeypatch):
        from splent_cli.services import registry

        monkeypatch.setattr(registry, "pypi_versions", lambda dist, strict: [])
        assert up.pypi_releases("splent_feature_x") is None

    def test_an_unreadable_pypi_is_a_lookup_failure(self, monkeypatch):
        from splent_cli.services import registry

        def boom(dist, strict):
            raise registry.RegistryError("PyPI API error (HTTP 429)", status=429)

        monkeypatch.setattr(registry, "pypi_versions", boom)
        monkeypatch.setattr(up.time, "sleep", lambda seconds: None)
        with pytest.raises(up.LookupFailed) as caught:
            up.pypi_releases("splent_feature_x")
        assert caught.value.reason == "HTTP 429"

    @pytest.mark.parametrize("status", [429, 502, 503])
    def test_a_rate_limit_or_a_server_error_is_retried_once(self, monkeypatch, status):
        """PyPI 429 is a known gotcha; one transient answer is not an outage."""
        from splent_cli.services import registry

        answers = [registry.RegistryError("x", status=status), ["1.0.0"]]
        slept = []

        def flaky(dist, strict):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(registry, "pypi_versions", flaky)
        monkeypatch.setattr(up.time, "sleep", slept.append)
        assert up.pypi_releases("splent_feature_x") == ["1.0.0"]
        assert len(slept) == 1 and slept[0] > 0

    def test_a_client_error_is_not_retried(self, monkeypatch):
        from splent_cli.services import registry

        calls = []

        def forbidden(dist, strict):
            calls.append(dist)
            raise registry.RegistryError("x", status=403)

        monkeypatch.setattr(registry, "pypi_versions", forbidden)
        monkeypatch.setattr(up.time, "sleep", lambda seconds: None)
        with pytest.raises(up.LookupFailed) as caught:
            up.pypi_releases("splent_feature_x")
        assert calls == ["splent_feature_x"]
        assert caught.value.reason == "HTTP 403"

    def test_a_network_failure_says_why(self, monkeypatch):
        from splent_cli.services import registry

        def offline(dist, strict):
            raise registry.RegistryError("PyPI could not be read (timed out)")

        monkeypatch.setattr(registry, "pypi_versions", offline)
        monkeypatch.setattr(up.time, "sleep", lambda seconds: None)
        with pytest.raises(up.LookupFailed) as caught:
            up.pypi_releases("splent_feature_x")
        assert caught.value.reason == "PyPI could not be read (timed out)"

    def test_the_newest_final_release_is_what_upgrade_installs(self):
        assert up.newest_final(["1.27.0", "1.28.0rc1", "1.27.1", "junk"]) == "1.27.1"


class TestPipAvailable:
    def test_the_cli_python_has_pip_here(self):
        assert up.pip_available() is True

    def test_a_python_without_pip_is_reported(self, monkeypatch):
        import importlib.util

        real = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util,
            "find_spec",
            lambda name, *a: None if name == "pip" else real(name, *a),
        )
        assert up.pip_available() is False


class TestEditableWork:
    """What an editable copy holds that the release it would be pinned to lacks."""

    def _git(self, root, *args):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "tag.gpgsign=false",
                *args,
            ],
            cwd=root,
            check=True,
            capture_output=True,
        )

    def _repo(self, tmp_path):
        self._git(tmp_path, "init", "-q")
        (tmp_path / "a.txt").write_text("a\n")
        self._git(tmp_path, "add", "-A")
        self._git(tmp_path, "commit", "-q", "-m", "one")
        self._git(tmp_path, "tag", "v1.0.0")
        return tmp_path

    def test_a_copy_at_the_tag_holds_nothing_more(self, tmp_path):
        work = up.editable_work(self._repo(tmp_path), "v1.0.0")
        assert work.ahead == 0 and not work.dirty and work.unreleased is False

    def test_a_copy_behind_the_tag_holds_nothing_more(self, tmp_path):
        repo = self._repo(tmp_path)
        (repo / "b.txt").write_text("b\n")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "two")
        self._git(repo, "tag", "v1.1.0")
        self._git(repo, "checkout", "-q", "v1.0.0")
        assert up.editable_work(repo, "v1.1.0").unreleased is False

    def test_commits_after_the_tag_are_counted(self, tmp_path):
        repo = self._repo(tmp_path)
        for n in range(3):
            (repo / f"w{n}").write_text("x")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-q", "-m", f"w{n}")
        work = up.editable_work(repo, "v1.0.0")
        assert work.ahead == 3 and work.unreleased is True

    def test_an_untracked_file_counts_as_uncommitted(self, tmp_path):
        repo = self._repo(tmp_path)
        (repo / "new_migration.py").write_text("x")
        assert up.editable_work(repo, "v1.0.0").dirty is True

    def test_an_unknown_tag_is_a_lookup_failure(self, tmp_path):
        with pytest.raises(up.LookupFailed, match="git fetch --tags"):
            up.editable_work(self._repo(tmp_path), "v9.9.9")

    def test_a_copy_outside_git_is_a_lookup_failure(self, tmp_path):
        with pytest.raises(up.LookupFailed, match="not a git checkout"):
            up.editable_work(tmp_path, "v1.0.0")


class TestMixedPins:
    def test_a_feature_pinned_differently_in_two_lists_says_so(self):
        features = up.declared_features(
            tomllib.loads(
                "[tool.splent]\n"
                'features = ["splent_io/splent_feature_x@v1.0.0"]\n'
                'features_prod = ["splent_io/splent_feature_x@v1.2.0"]\n'
            )
        )
        assert len(features) == 1
        assert features[0].mixed_pins == (
            ("features", "v1.0.0"),
            ("features_prod", "v1.2.0"),
        )

    def test_the_same_pin_in_two_lists_is_not_mixed(self):
        features = up.declared_features(
            tomllib.loads(
                "[tool.splent]\n"
                'features_dev = ["splent_io/splent_feature_x@v1.0.0"]\n'
                'features_prod = ["splent-io/splent_feature_x@v1.0.0"]\n'
            )
        )
        assert features[0].mixed_pins == ()

    def test_pip_is_not_asked_about_it(self):
        features = up.declared_features(
            tomllib.loads(
                "[tool.splent]\n"
                'features = ["splent_io/splent_feature_x@v1.0.0"]\n'
                'features_dev = ["splent_io/splent_feature_x"]\n'
            )
        )
        reqs = up.build_requirements(
            features,
            targets={"splent_feature_x"},
            releases={"splent_feature_x": ["1.0.0", "1.1.0"]},
            framework="splent_framework",
            cli_version="1.27.1",
        )
        assert reqs.lines == ["splent_framework", "splent_cli==1.27.1"]
        assert reqs.excluded["splent_feature_x"] == (
            "is pinned at v1.0.0 in features and editable in features_dev"
        )


class TestFeatureAtAVersion:
    TEXT = """\
[project]
name = "splent_feature_dataset"
dependencies = ["splent_framework>=1.30.0", "qrcode==7.4.2"]

[tool.splent.contract.requires]
features = ["auth>=1.23.0", "icons"]
features_optional = ["hubfile>=0.5.0", "not a valid entry >= x"]
"""

    def test_runtime_dependencies_are_the_project_dependencies(self):
        assert up.runtime_dependencies(self.TEXT) == [
            "splent_framework>=1.30.0",
            "qrcode==7.4.2",
        ]

    def test_contract_requirements_carry_their_specifiers(self):
        found = up.contract_requirements(self.TEXT)

        assert [(r.name, r.specifier) for r in found] == [
            ("auth", ">=1.23.0"),
            ("icons", ""),
            ("hubfile", ">=0.5.0"),
        ]

    def test_a_pyproject_that_does_not_parse_is_a_lookup_failure(self):
        with pytest.raises(up.LookupFailed):
            up.runtime_dependencies("[project\n")

    def test_inline_features_give_pip_their_dependencies_instead(self):
        feature = up.DeclaredFeature(
            name="splent_feature_dataset",
            ns_fs="splent_io",
            version="v0.17.0",
            dist="splent_feature_dataset",
            entries=(("features", "splent_io/splent_feature_dataset@v0.17.0"),),
        )

        reqs = up.build_requirements(
            [feature],
            targets=set(),
            releases={},
            framework="splent_framework",
            cli_version="1.0.0",
            inline={"splent_feature_dataset": ["qrcode==7.4.2"]},
        )

        assert reqs.lines == ["qrcode==7.4.2", "splent_framework", "splent_cli==1.0.0"]
        assert reqs.checked == ["splent_feature_dataset"]
        assert reqs.excluded == {}
