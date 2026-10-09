"""feature:refine keeps the refiner's own code and scaffolds what it declares.

config.py and signals.py are replaced only when they are still what
feature:create wrote. An incidental "auto-generated" comment does not make a
file a stub. Declared route extensions get their module, and the migration
scope keeps the refiner's own tables next to the base table.
"""

import os
from unittest.mock import patch

from click.testing import CliRunner

from splent_cli.commands.feature import feature_refine
from splent_cli.commands.feature.feature_create import (
    _build_file_map,
    setup_jinja_env,
)

REFINER = "splent_feature_notes_tags"
ORG = "splent_io"


def _pkg(tmp_path, feature=REFINER):
    pkg = tmp_path / feature / "src" / ORG / feature
    pkg.mkdir(parents=True, exist_ok=True)
    return pkg


def _scaffold(tmp_path, rel, feature=REFINER):
    short = feature.removeprefix("splent_feature_")
    ctx = {
        "feature_name": feature,
        "short_name": short,
        "pascal_name": "".join(w.capitalize() for w in short.split("_")),
        "org_safe": ORG,
        "feature_import": f"{ORG}.{feature}",
        "env_prefix": short.upper(),
        "host_port_ref": "${" + short.upper() + "_HOST_PORT}",
        "cli_version": "0.0.0",
    }
    template = _build_file_map("full", short)[0][rel]
    path = _pkg(tmp_path, feature) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(setup_jinja_env().get_template(template).render(ctx) + "\n")
    return path


REAL_CONFIG = (
    "import os\n\n\ndef inject_config(app):\n"
    "    app.config['TAGS_MAX'] = int(os.getenv('TAGS_MAX', '10'))\n"
)
REAL_SIGNALS = (
    "from splent_framework.signals.signal_utils import define_signal\n\n"
    'tag_added = define_signal("tag-added", "splent_feature_notes_tags")\n'
)


# ── P08-09 ────────────────────────────────────────────────────────────────


def test_refine_keeps_real_config_and_signals(tmp_path, capsys):
    pkg = _pkg(tmp_path)
    (pkg / "config.py").write_text(REAL_CONFIG)
    (pkg / "signals.py").write_text(REAL_SIGNALS)
    feature_refine._clean_scaffold_for_refinement(str(tmp_path / REFINER), ORG, REFINER)
    assert (pkg / "config.py").read_text() == REAL_CONFIG
    assert (pkg / "signals.py").read_text() == REAL_SIGNALS
    out = capsys.readouterr().out
    assert "kept:" in out and "config.py" in out and "signals.py" in out


def test_refine_cleans_scaffold_config_and_signals(tmp_path, capsys):
    config = _scaffold(tmp_path, "config.py")
    signals = _scaffold(tmp_path, "signals.py")
    feature_refine._clean_scaffold_for_refinement(str(tmp_path / REFINER), ORG, REFINER)
    assert config.read_text().startswith("# Refinement features")
    assert signals.read_text().startswith("# Refinement features")
    assert "cleaned:" in capsys.readouterr().out


def test_refine_cleaning_twice_says_nothing_new(tmp_path, capsys):
    _scaffold(tmp_path, "config.py")
    path = str(tmp_path / REFINER)
    feature_refine._clean_scaffold_for_refinement(path, ORG, REFINER)
    capsys.readouterr()
    feature_refine._clean_scaffold_for_refinement(path, ORG, REFINER)
    assert "config.py" not in capsys.readouterr().out


# ── P08-29 ────────────────────────────────────────────────────────────────


def test_is_stub_ignores_incidental_marker():
    models = (
        "from splent_framework.db import db\n\n\n"
        "class Tag(db.Model):\n"
        "    # auto-generated column list, do not reorder\n"
        "    id = db.Column(db.Integer, primary_key=True)\n"
    )
    assert feature_refine._is_stub(models) is False
    service = (
        '"""Service for auto-generated CRUD operations."""\n\nclass S:\n    x = 1\n'
    )
    assert feature_refine._is_stub(service) is False


def test_is_stub_still_accepts_empty_and_legacy_scaffold():
    assert feature_refine._is_stub("")
    assert feature_refine._is_stub("# just a comment\npass\n")
    assert feature_refine._is_stub("# Define your models here\nfrom x import y\n")


# ── FW-6: route extension module ──────────────────────────────────────────


def test_scaffold_route_extension_module(tmp_path):
    pkg = _pkg(tmp_path)
    assert feature_refine._scaffold_routes(
        str(tmp_path / REFINER),
        ORG,
        REFINER,
        base_import="splent_io.splent_feature_notes",
        base_short="notes",
        blueprint="notes_bp",
        module="routes_notes_tags",
    )
    text = (pkg / "routes_notes_tags.py").read_text()
    assert "from splent_io.splent_feature_notes import notes_bp\n" in text
    assert "@notes_bp.route(" in text
    imports = [ln for ln in text.splitlines() if ln.startswith(("import ", "from "))]
    assert imports == ["from splent_io.splent_feature_notes import notes_bp"]
    compile(text, "routes_notes_tags.py", "exec")


def test_scaffold_route_extension_keeps_an_existing_module(tmp_path):
    pkg = _pkg(tmp_path)
    mine = "from splent_io.splent_feature_notes import notes_bp\n# mine\n"
    (pkg / "routes_notes_tags.py").write_text(mine)
    assert not feature_refine._scaffold_routes(
        str(tmp_path / REFINER),
        ORG,
        REFINER,
        base_import="splent_io.splent_feature_notes",
        base_short="notes",
        blueprint="notes_bp",
        module="routes_notes_tags",
    )
    assert (pkg / "routes_notes_tags.py").read_text() == mine


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def test_wizard_scaffolds_the_declared_routes_module(tmp_path, monkeypatch):
    ws = str(tmp_path)
    _write(
        os.path.join(ws, "test_app", "pyproject.toml"),
        "[project]\nname = 'test_app'\nversion = '0.1.0'\n\n[tool.splent]\n"
        "features = ['splent_io/splent_feature_notes', "
        "'splent_io/splent_feature_notes_tags']\n",
    )
    base = os.path.join(ws, "splent_feature_notes")
    os.makedirs(os.path.join(base, "src", ORG, "splent_feature_notes"))
    _write(
        os.path.join(base, "pyproject.toml"),
        "[project]\nname = 'splent_feature_notes'\nversion = '0.1.0'\n\n"
        "[tool.splent]\nnamespace = 'splent_io'\n\n"
        "[tool.splent.contract.provides]\nblueprints = ['notes_bp']\n\n"
        "[tool.splent.contract.extensible]\n"
        "models = []\nservices = []\ntemplates = []\nhooks = []\nroutes = true\n",
    )
    refiner = os.path.join(ws, REFINER)
    os.makedirs(os.path.join(refiner, "src", ORG, REFINER))
    _write(
        os.path.join(refiner, "pyproject.toml"),
        f"[project]\nname = '{REFINER}'\nversion = '0.1.0'\n\n"
        "[tool.splent]\nnamespace = 'splent_io'\n",
    )
    monkeypatch.setenv("WORKING_DIR", ws)
    monkeypatch.setenv("SPLENT_APP", "test_app")
    with patch("splent_cli.commands.feature.feature_contract.update_contract"):
        result = CliRunner(mix_stderr=False).invoke(
            feature_refine.feature_refinement, [REFINER], input="1\ny\n\n"
        )
    assert result.exit_code == 0, result.output
    module = os.path.join(refiner, "src", ORG, REFINER, "routes_notes_tags.py")
    assert os.path.isfile(module), result.output
    with open(module, encoding="utf-8") as f:
        text = f.read()
    assert "from splent_io.splent_feature_notes import notes_bp" in text
    assert (
        'module = "routes_notes_tags"'
        in open(os.path.join(refiner, "pyproject.toml"), encoding="utf-8").read()
    )
    assert "routes_notes_tags.py" in result.output


# ── FW-7: migration scope ─────────────────────────────────────────────────


def test_update_env_py_includes_refiner_tables(tmp_path):
    env = _scaffold(tmp_path, "migrations/env.py")
    (env.parent.parent / "models.py").write_text(
        "from splent_framework.db import db\n\n\n"
        "class NotesTagsMixin:\n"
        "    tags = db.Column(db.String(50))\n\n\n"
        "class TagLabel(db.Model):\n"
        '    __tablename__ = "tag_label"\n'
        "    id = db.Column(db.Integer, primary_key=True)\n\n\n"
        "class NoteTag(db.Model):\n"
        "    id = db.Column(db.Integer, primary_key=True)\n\n\n"
        "class Base(db.Model):\n"
        "    __abstract__ = True\n"
    )
    feature_refine._update_env_py(
        str(tmp_path / REFINER), ORG, REFINER, [("Notes", "NotesTagsMixin")]
    )
    assert 'FEATURE_TABLES = {"note_tag", "notes", "tag_label"}' in env.read_text()


def test_update_env_py_with_only_a_mixin_lists_the_base_table(tmp_path):
    env = _scaffold(tmp_path, "migrations/env.py")
    (env.parent.parent / "models.py").write_text("class NotesTagsMixin:\n    pass\n")
    feature_refine._update_env_py(
        str(tmp_path / REFINER), ORG, REFINER, [("Notes", "NotesTagsMixin")]
    )
    assert 'FEATURE_TABLES = {"notes"}' in env.read_text()


def test_update_env_py_merges_into_an_explicit_set(tmp_path):
    env = _scaffold(tmp_path, "migrations/env.py")
    env.write_text(env.read_text().replace("set()", '{"tag_label"}'))
    feature_refine._update_env_py(
        str(tmp_path / REFINER), ORG, REFINER, [("Notes", "NotesTagsMixin")]
    )
    assert 'FEATURE_TABLES = {"notes", "tag_label"}' in env.read_text()


def test_update_env_py_reports_whether_it_wrote(tmp_path):
    _scaffold(tmp_path, "migrations/env.py")
    assert feature_refine._update_env_py(
        str(tmp_path / REFINER), ORG, REFINER, [("Notes", "NotesTagsMixin")]
    )


def test_update_env_py_leaves_a_multiline_set_and_says_so(tmp_path, capsys):
    env = _scaffold(tmp_path, "migrations/env.py")
    original = env.read_text().replace(
        "FEATURE_TABLES = set()", 'FEATURE_TABLES = {\n    "tag_label",\n}'
    )
    env.write_text(original)
    updated = feature_refine._update_env_py(
        str(tmp_path / REFINER), ORG, REFINER, [("Notes", "NotesTagsMixin")]
    )
    assert updated is False
    assert env.read_text() == original

    feature_refine._extend_migration_scope(
        str(tmp_path / REFINER), ORG, REFINER, [("Notes", "NotesTagsMixin")]
    )
    out = capsys.readouterr().out
    assert "updated:" not in out
    assert "kept:       migrations/env.py" in out
    assert "FEATURE_TABLES" in out and "notes" in out


def test_extend_migration_scope_reports_an_update(tmp_path, capsys):
    _scaffold(tmp_path, "migrations/env.py")
    feature_refine._extend_migration_scope(
        str(tmp_path / REFINER), ORG, REFINER, [("Notes", "NotesTagsMixin")]
    )
    assert "updated:    migrations/env.py" in capsys.readouterr().out


def test_extend_migration_scope_says_when_env_py_is_missing(tmp_path, capsys):
    _pkg(tmp_path)
    feature_refine._extend_migration_scope(
        str(tmp_path / REFINER), ORG, REFINER, [("Notes", "NotesTagsMixin")]
    )
    out = capsys.readouterr().out
    assert "skipped:    migrations/env.py (not found)" in out
    assert "kept:" not in out and "updated:" not in out


def test_extend_migration_scope_lists_the_refiner_tables_by_hand(tmp_path, capsys):
    env = _scaffold(tmp_path, "migrations/env.py")
    env.write_text(
        env.read_text().replace(
            "FEATURE_TABLES = set()", 'FEATURE_TABLES = {\n    "notes",\n}'
        )
    )
    (env.parent.parent / "models.py").write_text(
        "from splent_framework.db import db\n\n\n"
        "class TagLabel(db.Model):\n"
        "    id = db.Column(db.Integer, primary_key=True)\n"
    )
    feature_refine._extend_migration_scope(
        str(tmp_path / REFINER), ORG, REFINER, [("Notes", "NotesTagsMixin")]
    )
    out = capsys.readouterr().out
    assert 'kept:       migrations/env.py (add "notes", "tag_label"' in out
