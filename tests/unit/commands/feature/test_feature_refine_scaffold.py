"""The refine wizard recognises what feature:create just wrote.

A refiner is created with feature:create and the wizard runs right after, so
every source file it replaces is still the scaffold. It used to ask about each
one with default No, and keeping the scaffold __init__.py broke the app.
"""

from splent_cli.commands.feature import feature_refine
from splent_cli.commands.feature.feature_create import (
    _build_file_map,
    setup_jinja_env,
)


def _scaffold(tmp_path, rel, feature="splent_feature_notes_tags", org="splent_io"):
    short = feature.removeprefix("splent_feature_")
    ctx = {
        "feature_name": feature,
        "short_name": short,
        "pascal_name": "".join(w.capitalize() for w in short.split("_")),
        "org_safe": org,
        "feature_import": f"{org}.{feature}",
        "env_prefix": short.upper(),
        "host_port_ref": "${" + short.upper() + "_HOST_PORT}",
        "cli_version": "0.0.0",
    }
    template = _build_file_map("full", short)[0][rel]
    path = tmp_path / feature / "src" / org / feature / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(setup_jinja_env().get_template(template).render(ctx) + "\n")
    return path


def test_scaffold_files_are_overwritten_without_asking(tmp_path, monkeypatch):
    def _no_prompt(*args, **kwargs):
        raise AssertionError("asked to overwrite a scaffold file")

    monkeypatch.setattr(feature_refine.click, "confirm", _no_prompt)
    for rel in ("__init__.py", "models.py", "services.py", "repositories.py"):
        path = _scaffold(tmp_path, rel)
        assert feature_refine._confirm_overwrite(str(path), rel)


def test_an_edited_file_still_asks(tmp_path, monkeypatch):
    path = _scaffold(tmp_path, "models.py")
    path.write_text(path.read_text() + "\n# my own change\n")
    asked = []
    monkeypatch.setattr(
        feature_refine.click, "confirm", lambda *a, **k: asked.append(a) or False
    )
    assert feature_refine._confirm_overwrite(str(path), "models.py") is False
    assert asked


def test_hooks_scaffold_is_filled_and_stubs_accept_the_slot_context(tmp_path):
    path = _scaffold(tmp_path, "hooks.py")
    feature_refine._scaffold_hooks(
        str(tmp_path / "splent_feature_notes_tags"),
        "splent_io",
        "splent_feature_notes_tags",
        ["notes.index.note_extra"],
    )
    text = path.read_text()
    assert "def notes_index_note_extra(*args, **kwargs):" in text
    assert 'register_template_hook("notes.index.note_extra"' in text


def test_hooks_that_register_something_are_kept(tmp_path):
    path = _scaffold(tmp_path, "hooks.py")
    mine = path.read_text() + '\nregister_template_hook("x.y", lambda: "")\n'
    path.write_text(mine)
    feature_refine._scaffold_hooks(
        str(tmp_path / "splent_feature_notes_tags"),
        "splent_io",
        "splent_feature_notes_tags",
        ["notes.index.note_extra"],
    )
    assert path.read_text() == mine


def test_hook_stubs_come_with_their_templates(tmp_path):
    path = _scaffold(tmp_path, "hooks.py")
    assert feature_refine._scaffold_hooks(
        str(tmp_path / "splent_feature_notes_tags"),
        "splent_io",
        "splent_feature_notes_tags",
        ["notes.index.note_extra"],
    )
    tpl = path.parent / "templates" / "hooks" / "notes_index_note_extra.html"
    assert tpl.read_text().startswith("{#")


def test_rerun_on_own_code_neither_asks_nor_claims_to_scaffold(
    tmp_path, monkeypatch, capsys
):
    def _no_prompt(*args, **kwargs):
        raise AssertionError("asked to overwrite")

    root = str(tmp_path / "splent_feature_notes_tags")
    args = (root, "splent_io", "splent_feature_notes_tags", "notes")
    models = [("Notes", "NotesTagsMixin")]
    services = [("NotesService", "NotesServiceWithTags")]
    assert feature_refine._scaffold_init(*args, models, services)
    assert feature_refine._scaffold_mixin(root, *args[1:3], *models[0])

    monkeypatch.setattr(feature_refine.click, "confirm", _no_prompt)
    assert not feature_refine._scaffold_init(*args, models, services)
    assert not feature_refine._scaffold_mixin(root, *args[1:3], *models[0])
    out = capsys.readouterr().out
    assert "unchanged:  __init__.py" in out
    assert "kept:       models.py (NotesTagsMixin already there)" in out
