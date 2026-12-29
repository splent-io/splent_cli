"""The neutral app a feature's tests run in (SD-12, SD-13).

The release gate ran a feature's tests inside the active product, so a
feature the product did not declare could not be released, and a template or
a setting of one product (MEDIA_PUBLIC_GALLERY=false) failed the release of a
feature other products use. The neutral app holds the framework, the feature,
the releases of what it needs and the default configuration, and nothing of
the product but its test database.
"""

import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement

from splent_cli.services import neutral_app, registry
from splent_cli.services.neutral_app import Member, NeutralAppError

CACHE = Path(".splent_cache") / "features" / "splent_io"


def _feature(
    root: Path, name: str, *, requires=(), manual=(), refines=None, config=None
):
    """A feature at ROOT: its pyproject and its package directory."""
    lines = ["[project]", f'name = "{name}"', "dependencies = []", ""]
    lines += ["[tool.splent.contract.requires]"]
    lines += [f"features = {list(requires)!r}".replace("'", '"')]
    if manual:
        lines += [f"features_manual = {list(manual)!r}".replace("'", '"')]
    if refines:
        lines += ["", "[tool.splent.refinement]", f'refines = "{refines}"']
    if config:
        lines += ["", "[tool.splent.config]"]
        lines += [f'{key} = "{value}"' for key, value in config.items()]
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text("\n".join(lines) + "\n")
    (root / "src" / "splent_io" / name).mkdir(parents=True, exist_ok=True)
    return root


def _release(workspace: Path, name: str, version: str, **kwargs) -> Path:
    return _feature(workspace / CACHE / f"{name}@{version}", name, **kwargs)


def _tests(root: Path, name: str, source: str) -> Path:
    tests = root / "src" / "splent_io" / name / "tests"
    (tests / "functional").mkdir(parents=True)
    (tests / "functional" / "test_x.py").write_text(source)
    return tests


@pytest.fixture
def forge(monkeypatch):
    """The releases the forge lists, per feature, newest first."""
    tags: dict[str, list[str]] = {}
    monkeypatch.setattr(registry, "github_token", lambda: None)
    monkeypatch.setattr(
        registry,
        "list_semver_tags",
        lambda org, name, token=None, **kw: tags.get(name, []),
    )
    # A dependency named by its short name is looked up as splent-io.
    monkeypatch.setattr(
        neutral_app, "_requirement_namespace", lambda workspace, name: "splent_io"
    )
    return tags


def _keeps_sessions(root: Path, name: str) -> Path:
    package = root / "src" / "splent_io" / name
    (package / "config.py").write_text(
        'def inject_config(app):\n    app.config["SESSION_TYPE"] = "cachelib"\n'
    )
    return root


def _signs_in(root: Path, name: str) -> Path:
    package = root / "src" / "splent_io" / name
    (package / "__init__.py").write_text(
        "from flask_login import LoginManager\n\n\n"
        "def init_feature(app):\n    LoginManager().init_app(app)\n"
    )
    return root


def _draws_shells(root: Path, name: str) -> Path:
    templates = root / "src" / "splent_io" / name / "templates"
    templates.mkdir(parents=True, exist_ok=True)
    (templates / "public_base.html").write_text("{% block content %}{% endblock %}")
    return root


@pytest.fixture
def platform(tmp_path, forge):
    """The platform every product has, released and cached. Each piece is
    known by what it does, so their names are no one's but the test's."""
    for name, version, requires, does in (
        ("splent_feature_sessions_on_disk", "v1.2.0", (), _keeps_sessions),
        ("splent_feature_accounts", "v1.22.0", (), _signs_in),
        ("splent_feature_preferences", "v0.5.0", (), None),
        ("splent_feature_my_theme", "v0.14.0", ("preferences",), _draws_shells),
    ):
        root = _release(tmp_path, name, version, requires=requires)
        if does:
            does(root, name)
        forge[name] = [version]
    return tmp_path


def _under_test(workspace: Path, name: str, **kwargs) -> Member:
    root = _feature(workspace / name, name, **kwargs)
    return Member("splent_io", name, None, root, "under test")


# ── What a feature needs ───────────────────────────────────────────────


def test_the_requirements_are_the_contracts_and_the_base_it_refines(tmp_path):
    root = _feature(
        tmp_path / "f",
        "splent_feature_f",
        requires=["auth>=1.20.0", "media"],
        manual=["media"],
        refines="splent_feature_public",
    )

    assert neutral_app.requirements(root) == [
        "auth>=1.20.0",
        "media",
        "media",
        "splent_feature_public",
    ]


def test_the_features_the_tests_import_are_found_without_running_them(tmp_path):
    tests = _tests(
        tmp_path,
        "splent_feature_recaptcha",
        "from splent_io.splent_feature_auth.repositories import UserRepository\n"
        "import splent_io.splent_feature_captcha.signals\n"
        "from splent_io.splent_feature_recaptcha import hooks\n"
        "from . import helpers\n"
        "import flask_login\n"
        "def test_x():\n"
        "    from splent_io.splent_feature_signup import routes\n",
    )

    found = neutral_app.imported_by_tests(tests, "splent_feature_recaptcha")

    assert found == [
        ("splent_io", "splent_feature_auth"),
        ("splent_io", "splent_feature_captcha"),
        ("splent_io", "splent_feature_signup"),
    ]


def test_a_feature_its_tests_import_by_name_is_found(tmp_path):
    """dataset's tests reach the features above it with import_module, and
    the neutral app left them out."""
    tests = _tests(
        tmp_path,
        "splent_feature_dataset",
        "import importlib\n"
        "import pytest\n"
        'hubfile = importlib.import_module("splent_io.splent_feature_hubfile.models")\n'
        'zenodo = __import__("splent_io.splent_feature_zenodo")\n'
        "def test_x():\n"
        '    signup = pytest.importorskip("splent_io.splent_feature_signup.forms")\n'
        "    built = importlib.import_module(f'splent_io.splent_feature_{name}')\n",
    )

    found = neutral_app.imported_by_tests(tests, "splent_feature_dataset")

    # importorskip skips without the feature, and a name built at run time
    # cannot be read.
    assert found == [
        ("splent_io", "splent_feature_hubfile"),
        ("splent_io", "splent_feature_zenodo"),
    ]


def test_the_features_tool_splent_test_names_come_with_the_tests(platform, forge):
    """What no scan reads, the feature names in [tool.splent.test] features."""
    _release(platform, "splent_feature_uvl", "v0.2.0")
    forge["splent_feature_uvl"] = ["v0.1.0", "v0.2.0"]
    feature = _under_test(platform, "splent_feature_dataset")
    pyproject = feature.root / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text() + '\n[tool.splent.test]\nfeatures = ["uvl>=0.2.0"]\n'
    )

    members = neutral_app.plan(platform, feature, None)

    by_name = {m.short: m for m in members}
    assert by_name["uvl"].version == "v0.2.0"
    assert by_name["uvl"].reason == neutral_app.TESTS_REASON
    assert neutral_app.test_features(feature.root) == ["uvl>=0.2.0"]


def test_a_test_file_that_does_not_parse_is_skipped(tmp_path):
    tests = _tests(tmp_path, "splent_feature_f", "def broken(:\n")

    assert neutral_app.imported_by_tests(tests, "splent_feature_f") == []


# ── Which release ──────────────────────────────────────────────────────


def test_the_newest_release_that_meets_the_specifier(tmp_path, forge):
    forge["splent_feature_auth"] = ["v2.0.0", "v1.22.0", "v1.19.4"]

    assert (
        neutral_app.published_version(tmp_path, "splent_io", "splent_feature_auth")
        == "v2.0.0"
    )
    assert (
        neutral_app.published_version(
            tmp_path, "splent_io", "splent_feature_auth", "<2,>=1.20"
        )
        == "v1.22.0"
    )


def test_without_the_forge_the_newest_release_in_the_cache(tmp_path, forge):
    for version in ("v1.9.0", "v1.10.0"):
        _release(tmp_path, "splent_feature_auth", version)
    said = []

    version = neutral_app.published_version(
        tmp_path, "splent_io", "splent_feature_auth", say=said.append
    )

    assert version == "v1.10.0"
    assert "the newest in the cache" in said[0]


def test_no_release_that_meets_it_is_refused(tmp_path, forge):
    forge["splent_feature_auth"] = ["v1.19.4"]

    with pytest.raises(NeutralAppError, match="no release that meets >=1.20.0"):
        neutral_app.published_version(
            tmp_path, "splent_io", "splent_feature_auth", ">=1.20.0"
        )


# ── The plan ───────────────────────────────────────────────────────────


def _names(members):
    return [(m.short, m.version) for m in members]


def test_the_platform_loads_first_and_each_feature_after_what_it_needs(platform, forge):
    _release(platform, "splent_feature_captcha", "v0.1.0")
    forge["splent_feature_captcha"] = ["v0.1.0"]
    feature = _under_test(
        platform, "splent_feature_recaptcha", requires=["captcha", "preferences"]
    )
    tests = _tests(
        feature.root,
        feature.name,
        "from splent_io.splent_feature_accounts.models import User\n",
    )

    members = neutral_app.plan(platform, feature, tests)

    assert _names(members) == [
        ("sessions_on_disk", "v1.2.0"),
        ("accounts", "v1.22.0"),
        ("preferences", "v0.5.0"),
        ("my_theme", "v0.14.0"),
        ("captcha", "v0.1.0"),
        ("recaptcha", None),
    ]
    assert members[-1] is feature
    by_name = {m.short: m.reason for m in members}
    assert by_name["captcha"] == "required by recaptcha"
    assert by_name["sessions_on_disk"] == "platform: where the sessions live"
    assert by_name["accounts"] == "platform: who is signed in"
    assert by_name["my_theme"] == "platform: the shells and the error pages"
    assert (
        members[0].root == platform / CACHE / "splent_feature_sessions_on_disk@v1.2.0"
    )


def test_what_a_release_requires_comes_too(platform, forge):
    _release(platform, "splent_feature_media", "v0.10.0", requires=["accounts"])
    forge["splent_feature_media"] = ["v0.10.0"]
    feature = _under_test(platform, "splent_feature_team", requires=["media"])

    members = neutral_app.plan(platform, feature, None)

    names = [m.short for m in members]
    assert names.index("accounts") < names.index("media") < names.index("team")


def test_a_session_feature_of_the_app_replaces_the_platform_store(platform, forge):
    root = _release(platform, "splent_feature_sessions_in_redis", "v1.2.0")
    _keeps_sessions(root, "splent_feature_sessions_in_redis")
    forge["splent_feature_sessions_in_redis"] = ["v1.2.0"]
    feature = _under_test(platform, "splent_feature_f", requires=["sessions_in_redis"])

    members = neutral_app.plan(platform, feature, None)

    names = [m.short for m in members]
    assert "sessions_on_disk" not in names
    assert names.index("sessions_in_redis") < names.index("accounts")
    by_name = {m.short: m.reason for m in members}
    assert by_name["sessions_in_redis"] == "required by f"


def test_the_feature_under_test_is_its_own_platform_piece(platform):
    feature = _under_test(platform, "splent_feature_my_theme", requires=["preferences"])
    _draws_shells(feature.root, feature.name)

    members = neutral_app.plan(platform, feature, None)

    assert [m.short for m in members].count("my_theme") == 1
    assert members[-1] is feature


def test_the_store_that_needs_the_least_is_chosen(platform, forge):
    """Two stores in the cache: the neutral app takes the one that brings
    nothing with it, whatever its name, and asks each at its newest
    release."""
    redis = _release(
        platform, "splent_feature_aaa_sessions", "v2.0.0", requires=["queue"]
    )
    _keeps_sessions(redis, "splent_feature_aaa_sessions")
    _release(platform, "splent_feature_aaa_sessions", "v1.0.0")
    feature = _under_test(platform, "splent_feature_f")

    members = neutral_app.plan(platform, feature, None)

    assert "sessions_on_disk" in [m.short for m in members]
    assert "aaa_sessions" not in [m.short for m in members]


def test_a_refinement_is_never_the_platform_piece(platform, forge):
    """It is its base's, and would bring the base along."""
    root = _release(
        platform,
        "splent_feature_aaa_accounts_extra",
        "v1.0.0",
        refines="splent_feature_accounts",
    )
    _signs_in(root, "splent_feature_aaa_accounts_extra")

    found = neutral_app.platform_provider(platform, neutral_app.PLATFORM[1])

    assert found == ("splent_io", "splent_feature_accounts")


def _entry(name, *, requires=(), routes=(), templates=(), env=(), refinement=None):
    return {
        "org": "splent-io",
        "repo": name,
        "refinement": refinement,
        "requires": {"features": list(requires), "env_vars": list(env)},
        "provides": {"routes": list(routes)},
        "extensible": {"templates": list(templates)},
    }


@pytest.fixture
def marketplace(monkeypatch):
    """What the index lists, and the code each one turns out to have."""
    from splent_cli.services import workspace_sync

    features, code = [], {}
    monkeypatch.setattr(
        workspace_sync, "load_index", lambda ws: ({"features": features}, "url")
    )

    def fetched(workspace, namespace, name, version):
        root = _release(workspace, name, version)
        if name in code:
            code[name](root, name)
        return root

    monkeypatch.setattr(neutral_app, "ensure_cached", fetched)
    monkeypatch.setattr(
        neutral_app,
        "published_version",
        lambda ws, ns, name, spec="", say=None: "v1.0.0",
    )
    return SimpleNamespace(features=features, code=code)


def test_an_empty_cache_takes_the_platform_from_the_marketplace(
    tmp_path, forge, marketplace
):
    """The CI of a feature starts with nothing but the feature."""
    marketplace.features += [
        _entry("splent_feature_disk", env=["SESSION_FILE_DIR"]),
        # Has a /login of its own and signs nobody in.
        _entry("splent_feature_a_login_page", routes=["/login"]),
        _entry("splent_feature_people", routes=["/login"], requires=["x"]),
        _entry("splent_feature_more", routes=["/login"], refinement={"refines": "x"}),
        _entry("splent_feature_look", templates=["public_base.html"]),
    ]
    marketplace.code.update(
        splent_feature_disk=_keeps_sessions,
        splent_feature_people=_signs_in,
        splent_feature_look=_draws_shells,
    )

    members = neutral_app.plan(
        tmp_path, _under_test(tmp_path, "splent_feature_f"), None
    )

    assert [m.short for m in members] == ["disk", "people", "look", "f"]


def test_a_capability_nobody_provides_is_refused(tmp_path, forge, marketplace):
    with pytest.raises(NeutralAppError) as exc:
        neutral_app.plan(tmp_path, _under_test(tmp_path, "splent_feature_f"), None)

    assert "provides sessions (a feature that sets SESSION_TYPE)" in str(exc.value)
    assert "[tool.splent.test] features" in str(exc.value)


def test_a_marketplace_that_does_not_answer_is_said(tmp_path, forge, monkeypatch):
    from splent_cli.services import workspace_sync

    asked = []
    monkeypatch.setattr(neutral_app.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        workspace_sync, "load_index", lambda ws: asked.append(ws) or (None, "")
    )
    with pytest.raises(NeutralAppError, match="index could not be read"):
        neutral_app.plan(tmp_path, _under_test(tmp_path, "splent_feature_f"), None)
    assert len(asked) == 3


def test_a_provider_that_cannot_be_fetched_says_why(
    tmp_path, forge, marketplace, monkeypatch
):
    marketplace.features += [_entry("splent_feature_disk", env=["SESSION_FILE_DIR"])]

    def no_release(*args, **kwargs):
        raise NeutralAppError("splent_feature_disk has no release on the forge.")

    monkeypatch.setattr(neutral_app, "published_version", no_release)
    with pytest.raises(NeutralAppError, match="splent_feature_disk has no release"):
        neutral_app.plan(tmp_path, _under_test(tmp_path, "splent_feature_f"), None)


def test_the_cli_names_no_feature_of_the_platform():
    """What every product needs is a capability, never a catalogue name."""
    for capability in neutral_app.PLATFORM:
        assert "splent_feature_" not in repr(capability)
    assert [c.name for c in neutral_app.PLATFORM] == ["sessions", "accounts", "shells"]


def test_a_working_copy_given_with_replaces_the_release(platform, forge):
    _release(platform, "splent_feature_captcha", "v0.1.0")
    forge["splent_feature_captcha"] = ["v0.1.0"]
    captcha = _feature(platform / "splent_feature_captcha", "splent_feature_captcha")
    signup = _feature(platform / "splent_feature_signup", "splent_feature_signup")
    feature = _under_test(platform, "splent_feature_recaptcha", requires=["captcha"])

    members = neutral_app.plan(
        platform,
        feature,
        None,
        [("splent_feature_captcha", captcha), ("splent_feature_signup", signup)],
    )

    by_name = {m.short: m for m in members}
    assert by_name["captcha"].version is None
    assert by_name["captcha"].root == captcha
    assert by_name["signup"].reason == "--with"


def test_a_specifier_the_release_does_not_meet_is_refused(platform, forge):
    _release(platform, "splent_feature_media", "v0.10.0", requires=["accounts>=2.0"])
    forge["splent_feature_media"] = ["v0.10.0"]
    # accounts is found first, at its newest release, and media asks for more.
    feature = _under_test(
        platform, "splent_feature_team", requires=["accounts", "media"]
    )

    with pytest.raises(NeutralAppError, match="media requires accounts>=2.0"):
        neutral_app.plan(platform, feature, None)


def test_a_release_missing_from_the_cache_is_fetched(platform, forge, monkeypatch):
    forge["splent_feature_captcha"] = ["v0.1.0"]
    fetched = []

    def clone(workspace, namespace, name, version):
        fetched.append((name, version))
        return _release(workspace, name, version)

    monkeypatch.setattr(neutral_app, "ensure_cached", clone)
    feature = _under_test(platform, "splent_feature_recaptcha", requires=["captcha"])

    neutral_app.plan(platform, feature, None)

    assert ("splent_feature_captcha", "v0.1.0") in fetched


def test_the_members_travel_as_entries(platform):
    _feature(platform / "splent_feature_recaptcha", "splent_feature_recaptcha")
    entries = [
        "splent-io/splent_feature_accounts@v1.22.0",
        "splent-io/splent_feature_recaptcha",
    ]

    members = neutral_app.parse_members(platform, entries)

    assert [m.entry for m in members] == entries
    assert members[0].root == platform / CACHE / "splent_feature_accounts@v1.22.0"
    assert members[1].root == platform / "splent_feature_recaptcha"


def test_an_entry_not_in_the_workspace_is_refused(tmp_path):
    with pytest.raises(NeutralAppError, match="not in the workspace"):
        neutral_app.parse_members(tmp_path, ["splent-io/splent_feature_x@v1.0.0"])


# ── The app and its environment ────────────────────────────────────────


def _members(workspace: Path) -> list[Member]:
    auth = _release(
        workspace, "splent_feature_auth", "v1.22.0", config={"AUTH_X": "feature"}
    )
    recaptcha = _feature(
        workspace / "splent_feature_recaptcha",
        "splent_feature_recaptcha",
        config={"RECAPTCHA_SITE_KEY": "test-key", "AUTH_X": "later"},
    )
    return [
        Member("splent_io", "splent_feature_auth", "v1.22.0", auth),
        Member("splent_io", "splent_feature_recaptcha", None, recaptcha),
    ]


def test_the_app_is_a_new_product_with_the_members_in_order(tmp_path):
    members = _members(tmp_path)
    out = tmp_path / "run"

    product = neutral_app.write_app(out, members)

    assert product == out / neutral_app.APP_NAME
    data = tomllib.loads((product / "pyproject.toml").read_text())
    splent = data["tool"]["splent"]
    assert splent["features"] == [
        "splent-io/splent_feature_auth@v1.22.0",
        "splent-io/splent_feature_recaptcha",
    ]
    assert "spl" not in splent
    assert splent["layout"]["base_template"] == "base_template.html"
    package = product / "src" / neutral_app.APP_NAME
    assert "create_splent_app" in (package / "__init__.py").read_text()
    assert (package / "templates" / "base_template.html").is_file()
    links = product / "features" / "splent_io"
    assert (links / "splent_feature_auth@v1.22.0").resolve() == members[0].root
    assert (links / "splent_feature_recaptcha").resolve() == members[1].root


def test_the_environment_keeps_the_database_and_nothing_of_the_product(tmp_path):
    members = _members(tmp_path)
    source = {
        "PATH": "/usr/bin",
        "MARIADB_HOSTNAME": "db",
        "MARIADB_TEST_DATABASE": "shop_db_test",
        "MEDIA_PUBLIC_GALLERY": "false",
        "SITE_NAME": "acmehub",
        "SPLENT_APP": "shop",
        "WORKING_DIR": "/workspace",
        "SPLENT_FEATURE_SOURCES": "x=/y",
        "PYTHONPATH": "/workspace/shop/src",
        "SPLENT_ENV": "dev",
    }

    env = neutral_app.environment(tmp_path / "run", members, source)

    assert "MEDIA_PUBLIC_GALLERY" not in env
    assert "SITE_NAME" not in env
    assert "SPLENT_FEATURE_SOURCES" not in env
    assert env["MARIADB_HOSTNAME"] == "db"
    assert env["MARIADB_TEST_DATABASE"] == "shop_db_test"
    assert env["PATH"] == "/usr/bin"
    assert env["SPLENT_APP"] == neutral_app.APP_NAME
    assert env["WORKING_DIR"] == str(tmp_path / "run")
    assert env["SPLENT_ENV"] == "dev"
    # Each feature's defaults, the later feature winning.
    assert env["RECAPTCHA_SITE_KEY"] == "test-key"
    assert env["AUTH_X"] == "later"
    # The app first, then the feature under test, which is the last member.
    paths = env["PYTHONPATH"].split(":")
    assert paths[0] == str(tmp_path / "run" / neutral_app.APP_NAME / "src")
    assert paths[1] == str(members[1].root / "src")
    assert "/workspace/shop/src" not in paths


def test_a_feature_default_never_moves_the_database(tmp_path):
    root = _feature(
        tmp_path / "f", "splent_feature_f", config={"MARIADB_TEST_DATABASE": "prod"}
    )
    members = [Member("splent_io", "splent_feature_f", None, root)]

    env = neutral_app.environment(
        tmp_path, members, {"MARIADB_TEST_DATABASE": "shop_db_test"}
    )

    assert env["MARIADB_TEST_DATABASE"] == "shop_db_test"


@pytest.mark.parametrize(
    "env, problem",
    [
        (
            {"MARIADB_TEST_DATABASE": "shop_db_test", "MARIADB_DATABASE": "shop_db"},
            None,
        ),
        ({}, "MARIADB_TEST_DATABASE is not set"),
        ({"MARIADB_TEST_DATABASE": "shop_db"}, "'test' in its name"),
        (
            {"MARIADB_TEST_DATABASE": "test_db", "MARIADB_DATABASE": "test_db"},
            "other than",
        ),
    ],
)
def test_only_a_test_database_is_reset(env, problem):
    found = neutral_app.database_problem(env)

    if problem is None:
        assert found is None
    else:
        assert problem in found


def test_a_dependency_this_python_lacks_is_named(tmp_path):
    root = tmp_path / "f"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        "[project]\n"
        'dependencies = ["packaging>=1", "packaging<1", '
        '"surely-not-installed-anywhere>=1", '
        "\"surely-not-installed-either; python_version < '3'\"]\n"
    )

    problems = neutral_app.missing_distributions(
        [Member("splent_io", "splent_feature_f", None, root)]
    )

    assert len(problems) == 2
    assert problems[0].startswith("packaging<1 (f needs it,")
    assert "surely-not-installed-anywhere>=1 (f needs it, not installed)" in problems


def test_only_what_is_not_splents_may_be_installed(tmp_path):
    root = tmp_path / "f"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        "[project]\n"
        'dependencies = ["splent_framework>=99", "splent-feature-auth>=99", '
        '"surely-not-installed-anywhere>=1"]\n'
    )

    unmet = neutral_app.unmet_requirements(
        [Member("splent_io", "splent_feature_f", None, root)]
    )

    assert [(u.requirement.name, u.installable) for u in unmet] == [
        ("splent_framework", False),
        ("splent-feature-auth", False),
        ("surely-not-installed-anywhere", True),
    ]
    assert unmet[0].installed is not None


# ── What the image lacks (SD-13) ─────────────────────────────────────────


def _unmet(*requirements):
    return [neutral_app.Unmet(Requirement(r), "backup", None) for r in requirements]


def test_what_the_image_lacks_goes_to_a_venv_over_the_image(tmp_path, monkeypatch):
    from splent_cli.utils import proc

    calls = []
    monkeypatch.setattr(
        proc,
        "run",
        lambda cmd, **kw: calls.append((cmd, kw)) or SimpleNamespace(returncode=0),
    )

    venv_dir = neutral_app.install_requirements(
        tmp_path, _unmet("pyrage>=1.2.0", "boto3>=1.34")
    )

    assert venv_dir == tmp_path / neutral_app.VENV_DIR
    # It sees the image's packages, and pip comes from there too.
    config = (venv_dir / "pyvenv.cfg").read_text()
    assert "include-system-site-packages = true" in config
    [(cmd, kwargs)] = calls
    assert cmd[:4] == [str(venv_dir / "bin" / "python"), "-m", "pip", "install"]
    assert cmd[-2:] == ["pyrage>=1.2.0", "boto3>=1.34"]
    assert kwargs["timeout"] == neutral_app.PIP_TIMEOUT


def test_a_failed_install_says_what_pip_said(tmp_path, monkeypatch):
    from splent_cli.utils import proc

    monkeypatch.setattr(
        proc,
        "run",
        lambda cmd, **kw: SimpleNamespace(
            returncode=1, stdout="", stderr="ERROR: No matching distribution"
        ),
    )

    with pytest.raises(NeutralAppError, match="No matching distribution"):
        neutral_app.install_requirements(tmp_path, _unmet("pyrage>=99"))


def test_the_venv_goes_first_on_the_path(tmp_path):
    members = _members(tmp_path)
    venv_dir = tmp_path / "run" / "venv"

    env = neutral_app.environment(
        tmp_path / "run", members, {"PATH": "/usr/bin"}, venv_dir=venv_dir
    )

    assert env["PATH"] == f"{venv_dir / 'bin'}:/usr/bin"
    assert env["VIRTUAL_ENV"] == str(venv_dir)
