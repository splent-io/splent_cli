"""Tests for regex-based extraction helpers in feature_release.py."""

from splent_cli.commands.feature.feature_release import (
    _extract_blueprints,
    _extract_commands,
    _extract_docker,
    _extract_docker_contract,
    _extract_signals,
    _extract_translations,
    _extract_hooks,
    _extract_models,
    _extract_routes,
    _extract_services,
    _scan_dependencies,
    parse_feature_ref,
)


# ---------------------------------------------------------------------------
# parse_feature_ref
# ---------------------------------------------------------------------------


class TestParseFeatureRef:
    def test_full_format(self):
        ns, name, ver = parse_feature_ref("splent-io/auth@v1.2.3")
        assert ns == "splent-io"
        assert name == "auth"
        assert ver == "v1.2.3"

    def test_no_version(self):
        ns, name, ver = parse_feature_ref("splent-io/auth")
        assert ns == "splent-io"
        assert name == "auth"
        assert ver is None

    def test_no_namespace_uses_default(self):
        ns, name, ver = parse_feature_ref("auth@v1.0.0", default_ns="myorg")
        assert ns == "myorg"
        assert name == "auth"
        assert ver == "v1.0.0"

    def test_name_only(self):
        ns, name, ver = parse_feature_ref("auth", default_ns="default_org")
        assert name == "auth"
        assert ver is None
        assert ns == "default_org"

    def test_preserves_namespace_dashes(self):
        ns, name, _ = parse_feature_ref("my-org/myfeature")
        assert ns == "my-org"


# ---------------------------------------------------------------------------
# _extract_routes
# ---------------------------------------------------------------------------


class TestExtractRoutes:
    def test_finds_routes(self, tmp_path):
        f = tmp_path / "routes.py"
        f.write_text(
            '@bp.route("/login")\ndef login(): pass\n'
            '@bp.route("/logout")\ndef logout(): pass\n'
        )
        result = _extract_routes(f)
        assert "/login" in result
        assert "/logout" in result

    def test_returns_empty_when_file_missing(self, tmp_path):
        assert _extract_routes(tmp_path / "missing.py") == []

    def test_deduplicates_routes(self, tmp_path):
        f = tmp_path / "routes.py"
        f.write_text('@bp.route("/login")\n@bp.route("/login")\n')
        result = _extract_routes(f)
        assert result.count("/login") == 1

    def test_result_is_sorted(self, tmp_path):
        f = tmp_path / "routes.py"
        f.write_text('@bp.route("/z")\n@bp.route("/a")\n')
        result = _extract_routes(f)
        assert result == sorted(result)

    def test_finds_single_quoted_routes(self, tmp_path):
        f = tmp_path / "routes.py"
        f.write_text("@bp.route('/profile')\ndef profile(): pass\n")
        result = _extract_routes(f)
        assert "/profile" in result


# ---------------------------------------------------------------------------
# _extract_blueprints
# ---------------------------------------------------------------------------


class TestExtractBlueprints:
    def test_finds_base_blueprint(self, tmp_path):
        f = tmp_path / "__init__.py"
        f.write_text('auth_bp = BaseBlueprint("auth", __name__)\n')
        result = _extract_blueprints(f)
        assert "auth_bp" in result

    def test_finds_blueprint(self, tmp_path):
        f = tmp_path / "__init__.py"
        f.write_text('bp = Blueprint("auth", __name__)\n')
        result = _extract_blueprints(f)
        assert "bp" in result

    def test_finds_create_blueprint(self, tmp_path):
        f = tmp_path / "__init__.py"
        f.write_text("notes_bp = create_blueprint(__name__)\n")
        assert _extract_blueprints(f) == ["notes_bp"]

    def test_returns_empty_when_file_missing(self, tmp_path):
        assert _extract_blueprints(tmp_path / "missing.py") == []

    def test_deduplicates(self, tmp_path):
        f = tmp_path / "__init__.py"
        f.write_text(
            'bp = BaseBlueprint("auth", __name__)\n'
            'bp = BaseBlueprint("auth2", __name__)\n'
        )
        result = _extract_blueprints(f)
        assert result.count("bp") == 1


# ---------------------------------------------------------------------------
# _extract_models
# ---------------------------------------------------------------------------


class TestExtractModels:
    def test_finds_sqlalchemy_model_classes(self, tmp_path):
        f = tmp_path / "models.py"
        f.write_text(
            "class User(db.Model):\n    pass\n"
            "class Post(db.Model):\n    pass\n"
            "class Helper:\n    pass\n"
        )
        result = _extract_models(f)
        assert "User" in result
        assert "Post" in result
        assert "Helper" not in result

    def test_returns_empty_when_file_missing(self, tmp_path):
        assert _extract_models(tmp_path / "missing.py") == []

    def test_deduplicates_class_names(self, tmp_path):
        f = tmp_path / "models.py"
        f.write_text(
            "class User(db.Model):\n    pass\nclass User(db.Model):\n    pass\n"
        )
        result = _extract_models(f)
        assert result.count("User") == 1


# ---------------------------------------------------------------------------
# _extract_hooks
# ---------------------------------------------------------------------------


class TestExtractHooks:
    def test_finds_template_hooks(self, tmp_path):
        f = tmp_path / "hooks.py"
        f.write_text(
            'register_template_hook("sidebar", render_sidebar)\n'
            'register_template_hook("navbar", render_navbar)\n'
        )
        result = _extract_hooks(f)
        assert "sidebar" in result
        assert "navbar" in result

    def test_returns_empty_when_file_missing(self, tmp_path):
        assert _extract_hooks(tmp_path / "missing.py") == []

    def test_ignores_examples_in_docstrings_and_comments(self, tmp_path):
        f = tmp_path / "hooks.py"
        f.write_text(
            '"""Examples:\n\n    register_template_hook("layout.scripts", fn)\n"""\n'
            '# register_template_hook("layout.footer", fn)\n'
            'register_template_hook("sidebar", render_sidebar)\n'
        )
        assert _extract_hooks(f) == ["sidebar"]

    def test_deduplicates_hooks(self, tmp_path):
        f = tmp_path / "hooks.py"
        f.write_text(
            'register_template_hook("sidebar", fn1)\n'
            'register_template_hook("sidebar", fn2)\n'
        )
        result = _extract_hooks(f)
        assert result.count("sidebar") == 1


# ---------------------------------------------------------------------------
# _extract_services
# ---------------------------------------------------------------------------


class TestExtractServices:
    def test_finds_base_service_classes(self, tmp_path):
        f = tmp_path / "services.py"
        f.write_text(
            "class AuthService(BaseService):\n    pass\nclass NotAService:\n    pass\n"
        )
        result = _extract_services(f)
        assert "AuthService" in result
        assert "NotAService" not in result

    def test_finds_service_suffix_classes(self, tmp_path):
        f = tmp_path / "services.py"
        f.write_text("class UserService(Service):\n    pass\n")
        result = _extract_services(f)
        assert "UserService" in result

    def test_returns_empty_when_file_missing(self, tmp_path):
        assert _extract_services(tmp_path / "missing.py") == []


# ---------------------------------------------------------------------------
# _scan_dependencies
# ---------------------------------------------------------------------------


class TestScanDependencies:
    def test_finds_feature_imports(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "views.py").write_text(
            "from splent_io.splent_feature_profile import something\n"
        )
        features, _ = _scan_dependencies(src, "splent_feature_auth")
        assert "profile" in features

    def test_excludes_own_feature_name(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "views.py").write_text(
            "from splent_io.splent_feature_auth import something\n"
        )
        features, _ = _scan_dependencies(src, "splent_feature_auth")
        assert "auth" not in features

    def test_finds_env_vars_getenv(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "config.py").write_text('secret = os.getenv("MY_SECRET_KEY")\n')
        _, env_vars = _scan_dependencies(src, "splent_feature_auth")
        assert "MY_SECRET_KEY" in env_vars

    def test_finds_env_vars_environ_get(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "config.py").write_text('val = os.environ.get("DB_URL")\n')
        _, env_vars = _scan_dependencies(src, "splent_feature_auth")
        assert "DB_URL" in env_vars

    def test_finds_env_vars_environ_bracket(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "config.py").write_text('val = os.environ["API_KEY"]\n')
        _, env_vars = _scan_dependencies(src, "splent_feature_auth")
        assert "API_KEY" in env_vars

    def test_scans_subdirectories(self, tmp_path):
        src = tmp_path / "src"
        sub = src / "subpkg"
        sub.mkdir(parents=True)
        (sub / "deep.py").write_text(
            "from splent_io.splent_feature_notes import something\n"
        )
        features, _ = _scan_dependencies(src, "splent_feature_auth")
        assert "notes" in features

    def test_empty_src_dir(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        features, env_vars = _scan_dependencies(src, "splent_feature_auth")
        assert features == []
        assert env_vars == []

    def test_results_are_sorted(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "views.py").write_text(
            "from splent_io.splent_feature_z import a\n"
            "from splent_io.splent_feature_a import b\n"
            'os.getenv("Z_VAR")\nos.getenv("A_VAR")\n'
        )
        features, env_vars = _scan_dependencies(src, "splent_feature_other")
        assert features == sorted(features)
        assert env_vars == sorted(env_vars)


# ---------------------------------------------------------------------------
# _extract_signals, _extract_commands, _extract_translations, _extract_docker
# ---------------------------------------------------------------------------


class TestExtractSignals:
    def test_signals_ignore_docstring_examples(self, tmp_path):
        f = tmp_path / "signals.py"
        f.write_text(
            '"""Signals.\n\n'
            '    item_created = define_signal("item-created", bp)\n'
            '    connect_signal("user-registered", handler)\n'
            '"""\n'
            'note_saved = define_signal("note-saved", bp)\n'
            "connect_signal('user-registered', on_user)\n"
            '# define_signal("commented-out", bp)\n'
        )
        assert _extract_signals(f) == (["note-saved"], ["user-registered"])

    def test_missing_file(self, tmp_path):
        assert _extract_signals(tmp_path / "signals.py") == ([], [])


class TestExtractCommands:
    def test_named_click_commands(self, tmp_path):
        f = tmp_path / "commands.py"
        f.write_text(
            "@click.command('notes-export')\ndef a(): pass\n"
            '@click.command("notes-import")\ndef b(): pass\n'
        )
        assert _extract_commands(f) == ["notes-export", "notes-import"]

    def test_missing_file(self, tmp_path):
        assert _extract_commands(tmp_path / "commands.py") == []


class TestExtractTranslations:
    def test_translations_need_lc_messages(self, tmp_path):
        tr = tmp_path / "translations"
        (tr / "es" / "LC_MESSAGES").mkdir(parents=True)
        (tr / "en" / "LC_MESSAGES").mkdir(parents=True)
        (tr / "fr").mkdir()
        (tr / ".hidden" / "LC_MESSAGES").mkdir(parents=True)
        (tr / "messages.pot").write_text("")
        assert _extract_translations(tr) == ["en", "es"]

    def test_missing_dir(self, tmp_path):
        assert _extract_translations(tmp_path / "translations") == []


class TestExtractDocker:
    def _compose(self, tmp_path):
        d = tmp_path / "docker"
        d.mkdir()
        (d / "docker-compose.yml").write_text(
            "services:\n"
            "  redis:\n"
            "    image: redis\n"
            "    ports: ['6379:6379']\n"
            "    healthcheck: {test: ['CMD', 'redis-cli', 'ping']}\n"
            "    networks: [splent_network]\n"
            "    depends_on: [db]\n"
            "volumes:\n"
            "  redis_data: {}\n"
        )
        (d / "docker-compose.prod.yaml").write_text(
            "services:\n  worker:\n    build: .\n    depends_on: [redis]\n"
        )
        (d / "notes.txt").write_text("")
        return tmp_path

    def test_docker_compose_files_listed(self, tmp_path):
        root = self._compose(tmp_path)
        assert _extract_docker(root) == [
            "docker-compose.prod.yaml",
            "docker-compose.yml",
        ]

    def test_docker_contract(self, tmp_path):
        dc = _extract_docker_contract(self._compose(tmp_path))
        assert dc["services"] == ["redis", "worker"]
        assert dc["ports"] == ["6379:6379"]
        assert dc["volumes"] == ["redis_data"]
        assert dc["networks"] == ["splent_network"]
        assert dc["build"] is True
        assert dc["healthcheck"] is True
        assert dc["depends_on_services"] == ["db"]

    def test_no_docker_dir(self, tmp_path):
        assert _extract_docker(tmp_path) == []
        assert _extract_docker_contract(tmp_path)["services"] == []


# ── commands_help: how each command is called and what it is for ──────


COMMANDS_PY = '''
import click


@click.command("set-role")
@click.argument("email")
@click.argument("role")
def set_role(email, role):
    """Change a user's role, by email.

    More detail the marketplace does not need.
    """


@click.command("create-user", short_help="Create a user who can sign in.")
@click.argument("email")
@click.option("--role", default="user")
def create_user(email, role):
    """A longer docstring that short_help wins over."""


@click.command("prune", help="Delete old rows.\\nSecond line.")
@click.argument("names", nargs=-1)
@click.argument("since", required=False)
def prune(names, since):
    pass


def not_a_command():
    """Ignored."""
'''


def test_command_help_reads_usage_and_help(tmp_path):
    from splent_cli.commands.feature.feature_release import _extract_command_help

    path = tmp_path / "commands.py"
    path.write_text(COMMANDS_PY)
    found = _extract_command_help(path)
    assert found == {
        "create-user": {
            "usage": "EMAIL [OPTIONS]",
            "help": "Create a user who can sign in.",
        },
        "prune": {"usage": "NAMES... [SINCE]", "help": "Delete old rows."},
        "set-role": {"usage": "EMAIL ROLE", "help": "Change a user's role, by email."},
    }


def test_command_help_of_a_missing_or_broken_file_is_empty(tmp_path):
    from splent_cli.commands.feature.feature_release import _extract_command_help

    assert _extract_command_help(tmp_path / "commands.py") == {}
    (tmp_path / "commands.py").write_text("def broken(:\n")
    assert _extract_command_help(tmp_path / "commands.py") == {}


def test_the_commands_help_table_is_valid_toml():
    import tomllib

    from splent_cli.commands.feature.feature_release import _commands_help_block

    block = _commands_help_block(
        {
            "set-role": {
                "usage": "EMAIL ROLE",
                "help": 'Quote "this" and a \\\\ backslash',
            }
        }
    )
    data = tomllib.loads("[tool.splent.contract.provides]\nx = 1\n" + block)
    entry = data["tool"]["splent"]["contract"]["provides"]["commands_help"]["set-role"]
    assert entry == {"usage": "EMAIL ROLE", "help": 'Quote "this" and a \\\\ backslash'}
    assert _commands_help_block({}) == ""
