"""feature:clean removes scaffold leftovers, never the developer's code.

Only names feature:create writes are candidates, a module another module of
the package imports is kept, real code (annotated methods, add_url_rule
routes, seeders fed from a variable) is never an "empty stub", and every
target is validated before anything is deleted.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_clean as fc
from splent_cli.commands.feature.feature_create import (
    _build_file_map,
    setup_jinja_env,
)

FEATURE = "splent_feature_demo"
ORG = "splent_io"


def _ctx(feature=FEATURE, org=ORG):
    short = feature.removeprefix("splent_feature_")
    return {
        "feature_name": feature,
        "short_name": short,
        "pascal_name": "".join(w.capitalize() for w in short.split("_")),
        "org_safe": org,
        "feature_import": f"{org}.{feature}",
        "env_prefix": short.upper(),
        "host_port_ref": "${" + short.upper() + "_HOST_PORT}",
        "cli_version": "0.0.0",
    }


@pytest.fixture
def ws(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    (workspace / "my_app").mkdir(parents=True)
    feature = workspace / FEATURE
    src = feature / "src" / ORG / FEATURE
    src.mkdir(parents=True)
    (feature / "pyproject.toml").write_text('[project]\nname = "x"\n')
    (src / "__init__.py").write_text("")
    monkeypatch.setenv("WORKING_DIR", str(workspace))
    monkeypatch.setenv("SPLENT_APP", "my_app")
    import splent_cli.commands.feature.feature_contract as contract

    monkeypatch.setattr(contract, "update_contract", lambda *a, **k: None)
    return src


def _scaffold(src, rel, feature_type="full"):
    short = FEATURE.removeprefix("splent_feature_")
    template = _build_file_map(feature_type, short, js=True)[0][rel]
    path = src / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if template is None:
        path.write_text("")
    else:
        path.write_text(setup_jinja_env().get_template(template).render(_ctx()) + "\n")
    return path


def _write(src, rel, text):
    path = src / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


LIGHT_ROUTES = (
    "from flask import render_template\n"
    f"from {ORG}.{FEATURE} import demo_bp\n"
    f"from {ORG}.{FEATURE}.forms import DemoForm\n"
    "from .decorators import guarded\n\n\n"
    "@demo_bp.route('/demo')\n"
    "@guarded\n"
    "def index():\n"
    "    return render_template('demo/index.html', form=DemoForm())\n"
)


def _run(args, input_text=None):
    return CliRunner().invoke(
        fc.feature_clean, args, input=input_text, catch_exceptions=False
    )


def _removable_names(src):
    archetype = fc._detect_archetype(str(src))
    return {
        os.path.relpath(p, src): reason
        for p, reason in fc._find_removable(str(src), archetype)
    }


# ── P08-01: candidates and imports ────────────────────────────────────────


def test_clean_keeps_imported_modules(ws):
    _write(ws, "routes.py", LIGHT_ROUTES)
    _write(
        ws,
        "forms.py",
        "from flask_wtf import FlaskForm\n\n\nclass DemoForm(FlaskForm):\n    pass\n",
    )
    _write(ws, "decorators.py", "def guarded(f):\n    return f\n")
    result = _run([FEATURE, "--apply"], input_text="y\n")
    assert result.exit_code == 0, result.output
    assert (ws / "forms.py").exists()
    assert (ws / "decorators.py").exists()
    assert (ws / "routes.py").exists()


def test_clean_never_removes_non_scaffold_modules(ws):
    _write(ws, "routes.py", "@demo_bp.route('/x')\ndef x():\n    return ''\n")
    _write(ws, "kinds.py", "KINDS = ('a', 'b')\n")
    _write(ws, "seed_media/logo.png", "png")
    removable = _removable_names(ws)
    assert "kinds.py" not in removable
    assert "seed_media" not in removable
    result = _run([FEATURE, "--apply"], input_text="y\n")
    assert result.exit_code == 0, result.output
    assert (ws / "kinds.py").exists()
    assert (ws / "seed_media" / "logo.png").exists()


def test_clean_keeps_add_url_rule_routes(ws):
    _write(
        ws,
        "routes.py",
        "def register(state):\n    state.app.add_url_rule('/archive', view_func=v)\n",
    )
    assert fc._detect_archetype(str(ws)) == "light"
    assert "routes.py" not in _removable_names(ws)


def test_clean_keeps_nonempty_translations(ws):
    _write(ws, "routes.py", "@demo_bp.route('/x')\ndef x():\n    return ''\n")
    _write(ws, "translations/es/LC_MESSAGES/messages.po", 'msgid "a"\nmsgstr "b"\n')
    _write(ws, "templates/demo/page.html", "<p>mine</p>\n")
    _write(ws, "assets/css/demo.css", "body{}\n")
    removable = _removable_names(ws)
    assert "translations" not in removable
    assert "templates" not in removable
    assert "assets" not in removable


def test_clean_keeps_real_config_in_a_light_feature(ws):
    _write(ws, "routes.py", "@demo_bp.route('/x')\ndef x():\n    return ''\n")
    _write(
        ws,
        "config.py",
        "import os\n\n\ndef inject_config(app):\n"
        "    app.config['DEMO_X'] = os.getenv('DEMO_X', '1')\n",
    )
    _write(ws, "migrations/versions/0001_init.py", "revision = '1'\n")
    removable = _removable_names(ws)
    assert "config.py" not in removable
    assert "migrations" not in removable


def test_clean_still_removes_scaffold_leftovers(ws):
    """A light feature created as full loses only what feature:create wrote."""
    _write(ws, "routes.py", "@demo_bp.route('/x')\ndef x():\n    return ''\n")
    for rel in (
        "config.py",
        "signals.py",
        "commands.py",
        "seeders.py",
        "forms.py",
        "hooks.py",
        "assets/js/scripts.js",
        "assets/js/webpack.config.js",
        "translations/.gitkeep",
        "migrations/env.py",
        "migrations/versions/.gitkeep",
        "tests/integration/__init__.py",
        "tests/integration/test_repositories.py",
    ):
        _scaffold(ws, rel)
    removable = _removable_names(ws)
    for name in (
        "config.py",
        "signals.py",
        "commands.py",
        "seeders.py",
        "forms.py",
        "hooks.py",
        "assets",
        "translations",
        "migrations",
        "tests/integration",
    ):
        assert name in removable, (name, removable)


def test_clean_keeps_real_tests_in_unneeded_test_dirs(ws):
    _write(ws, "routes.py", "@demo_bp.route('/x')\ndef x():\n    return ''\n")
    _write(ws, "tests/integration/__init__.py", "")
    _write(
        ws, "tests/integration/test_real.py", "def test_x():\n    assert 1 + 1 == 2\n"
    )
    assert "tests/integration" not in _removable_names(ws)


# ── P08-02: stub detection ────────────────────────────────────────────────


def test_annotated_repository_is_not_a_stub(ws):
    _write(ws, "models.py", "class Event(db.Model):\n    id = db.Column(db.Integer)\n")
    _write(
        ws,
        "repositories.py",
        "class EventRepository(BaseRepository):\n"
        "    def __init__(self):\n"
        "        super().__init__(Event)\n\n"
        "    def upcoming(self) -> list[Event]:\n"
        "        return self.model.query.all()\n",
    )
    assert "repositories.py" not in _removable_names(ws)


def test_init_only_repository_is_not_a_stub(ws):
    _write(ws, "models.py", "class Event(db.Model):\n    id = db.Column(db.Integer)\n")
    _write(
        ws,
        "repositories.py",
        "class EventRepository(BaseRepository):\n"
        "    def __init__(self):\n"
        "        super().__init__(Event)\n",
    )
    assert "repositories.py" not in _removable_names(ws)


def test_seeders_with_variable_not_stub(ws):
    _write(ws, "models.py", "class User(db.Model):\n    id = db.Column(db.Integer)\n")
    _write(
        ws,
        "seeders.py",
        "class AuthSeeder(BaseSeeder):\n"
        "    def run(self):\n"
        "        users = [User(email='a@b.c')]\n"
        "        self.seed(users)\n",
    )
    assert "seeders.py" not in _removable_names(ws)


def test_annotated_service_feature_keeps_its_service(ws):
    _write(
        ws,
        "services.py",
        "class MailService:\n    def send(self, to: str) -> bool:\n        return True\n",
    )
    assert fc._detect_archetype(str(ws)) == "service"
    assert "services.py" not in _removable_names(ws)


# ── P08-16 and the confirmation ───────────────────────────────────────────


def test_clean_confirm_defaults_to_no(ws):
    _write(ws, "routes.py", "@demo_bp.route('/x')\ndef x():\n    return ''\n")
    _scaffold(ws, "signals.py")
    result = _run([FEATURE, "--apply"], input_text="\n")
    assert result.exit_code == 0, result.output
    assert "[y/N]" in result.output
    assert (ws / "signals.py").exists()


def test_clean_validates_all_before_deleting(ws, tmp_path, monkeypatch):
    _scaffold(ws, "signals.py")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.py").write_text("x = 1\n")
    monkeypatch.setattr(
        fc,
        "_find_removable",
        lambda src_dir, archetype: [
            (os.path.join(src_dir, "signals.py"), "empty stub"),
            (str(outside / "keep.py"), "empty stub"),
        ],
    )
    result = _run([FEATURE, "--apply"], input_text="y\n")
    assert result.exit_code == 1
    assert "Refusing" in result.output
    assert (ws / "signals.py").exists()
    assert (outside / "keep.py").exists()


def test_clean_unlinks_symlinks_without_touching_the_target(ws, tmp_path):
    _write(ws, "routes.py", "@demo_bp.route('/x')\ndef x():\n    return ''\n")
    shared = tmp_path / "shared_templates"
    shared.mkdir()
    (shared / ".gitkeep").write_text("")
    os.symlink(shared, ws / "templates")
    assert "templates" in _removable_names(ws)
    result = _run([FEATURE, "--apply"], input_text="y\n")
    assert result.exit_code == 0, result.output
    assert not os.path.lexists(ws / "templates")
    assert (shared / ".gitkeep").exists()


def test_clean_does_not_descend_into_a_symlinked_tests_dir(ws, tmp_path):
    _write(ws, "routes.py", "@demo_bp.route('/x')\ndef x():\n    return ''\n")
    elsewhere = tmp_path / "elsewhere_tests"
    (elsewhere / "integration").mkdir(parents=True)
    os.symlink(elsewhere, ws / "tests")
    assert "tests/integration" not in _removable_names(ws)


def test_clean_refuses_a_feature_ref_outside_the_workspace(ws, tmp_path):
    # "splent_io/.." names the workspace's parent, whose src/ is not ours.
    pkg = tmp_path / "src"
    (pkg / ORG).mkdir(parents=True)
    (pkg / "signals.py").write_text("")
    result = _run([f"{ORG}/..", "--apply"], input_text="y\n")
    assert result.exit_code == 1
    assert "Refusing" in result.output
    assert (pkg / "signals.py").exists()


# ── P08-01 (review): code the regex checks do not know ────────────────────

LIGHT_ONLY_ROUTES = "@demo_bp.route('/x')\ndef x():\n    return ''\n"


def test_clean_keeps_replace_template_hook(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    _write(
        ws,
        "hooks.py",
        "from flask import render_template\n"
        "from splent_framework.hooks.template_hooks import replace_template_hook\n\n\n"
        "def demo_list():\n"
        "    return render_template('hooks/demo_list.html')\n\n\n"
        "replace_template_hook('notes.index.list', demo_list)\n",
    )
    assert "hooks.py" not in _removable_names(ws)


def test_clean_keeps_blinker_signal_listeners(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    _write(
        ws,
        "signals.py",
        "from flask_login import user_logged_in\n\n\n"
        "def _on_login(sender, user, **kwargs):\n"
        "    user.last_seen = None\n\n\n"
        "user_logged_in.connect(_on_login)\n",
    )
    assert "signals.py" not in _removable_names(ws)


def test_clean_keeps_decorated_listeners_with_trivial_bodies(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    _write(
        ws,
        "signals.py",
        "from sqlalchemy import event\n\n\n"
        "@event.listens_for(Note, 'after_insert')\n"
        "def _noop(mapper, connection, target):\n"
        "    pass\n",
    )
    assert "signals.py" not in _removable_names(ws)


def test_clean_keeps_config_without_getenv(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    _write(
        ws,
        "config.py",
        "def inject_config(app):\n    app.config['DEMO_PAGE_SIZE'] = 25\n",
    )
    assert "config.py" not in _removable_names(ws)


def test_clean_keeps_click_group_commands(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    _write(
        ws,
        "commands.py",
        "import click\n\n\n"
        "@click.group('demo')\n"
        "def demo():\n"
        "    pass\n\n\n"
        "cli_commands = [demo]\n",
    )
    assert "commands.py" not in _removable_names(ws)


def test_clean_keeps_forms_without_field_calls(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    _write(
        ws,
        "forms.py",
        "from .widgets import make_form\n\nDemoForm = make_form('demo')\n",
    )
    assert "forms.py" not in _removable_names(ws)


def test_clean_keeps_regex_files_end_to_end(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    _write(
        ws,
        "hooks.py",
        "from x import replace_template_hook\nreplace_template_hook('a', print)\n",
    )
    _write(ws, "config.py", "def inject_config(app):\n    app.config['A'] = 1\n")
    result = _run([FEATURE, "--apply"], input_text="y\n")
    assert result.exit_code == 0, result.output
    assert (ws / "hooks.py").exists()
    assert (ws / "config.py").exists()


def test_clean_still_removes_code_free_stubs(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    _write(
        ws, "hooks.py", '"""Hooks."""\n\nfrom flask import render_template  # noqa\n'
    )
    _write(ws, "commands.py", "import click\n\ncli_commands = []\n")
    _write(ws, "signals.py", "def later():\n    pass\n")
    removable = _removable_names(ws)
    assert removable.get("hooks.py") == "empty stub"
    assert removable.get("commands.py") == "not needed"
    assert removable.get("signals.py") == "not needed"


# ── P08-01 (review): migrations of a full feature ─────────────────────────

FULL_MODELS = (
    "from splent_framework.db import db\n\n\n"
    "class Demo(db.Model):\n    id = db.Column(db.Integer, primary_key=True)\n"
)


def test_clean_keeps_edited_migrations_of_a_full_feature(ws):
    _write(ws, "models.py", FULL_MODELS)
    env = _scaffold(ws, "migrations/env.py")
    env.write_text(env.read_text().replace("set()", '{"demo", "notes"}'))
    _scaffold(ws, "migrations/versions/.gitkeep")
    assert fc._detect_archetype(str(ws)) == "full"
    assert "migrations" not in _removable_names(ws)


def test_clean_keeps_untouched_migrations_of_a_full_feature(ws):
    # A full feature that has not migrated yet still needs env.py,
    # alembic.ini and script.py.mako: nothing would recreate them.
    _write(ws, "models.py", FULL_MODELS)
    for rel in (
        "migrations/env.py",
        "migrations/alembic.ini",
        "migrations/script.py.mako",
        "migrations/versions/.gitkeep",
    ):
        _scaffold(ws, rel)
    assert fc._detect_archetype(str(ws)) == "full"
    assert "migrations" not in _removable_names(ws)


def test_clean_removes_untouched_migrations_of_a_light_feature(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    for rel in (
        "migrations/env.py",
        "migrations/alembic.ini",
        "migrations/script.py.mako",
        "migrations/versions/.gitkeep",
    ):
        _scaffold(ws, rel)
    assert _removable_names(ws).get("migrations") == "no migrations"


def test_clean_removes_edited_migrations_of_a_light_feature(ws):
    _write(ws, "routes.py", LIGHT_ONLY_ROUTES)
    env = _scaffold(ws, "migrations/env.py")
    env.write_text(env.read_text().replace("set()", '{"demo"}'))
    _scaffold(ws, "migrations/versions/.gitkeep")
    assert _removable_names(ws).get("migrations") == "no migrations"


def test_clean_keeps_route_less_routes_with_code(ws):
    _write(
        ws,
        "routes.py",
        f"from {ORG}.{FEATURE} import demo_bp\n\n\n"
        "@demo_bp.app_context_processor\n"
        "def demo_context():\n"
        "    return {'demo': True}\n",
    )
    assert "routes.py" not in _removable_names(ws)


def test_clean_still_removes_an_import_only_routes(ws):
    _write(ws, "routes.py", f"from {ORG}.{FEATURE} import demo_bp  # noqa: F401\n")
    assert "routes.py" in _removable_names(ws)
