"""The hook slots a feature opens, for ``extensible.hooks`` of its contract.

A template opens one with ``get_template_hooks`` or ``render_template_hooks``,
and so may the feature's Python: a helper that stacks what the slot's hooks
return and hands it to the templates as a global.
"""

from splent_cli.commands.feature import feature_release as fr

FEATURE = "splent_feature_charts"


def test_a_slot_the_feature_opens_in_python_is_extensible(tmp_path):
    package = tmp_path / "src" / "splent_io" / FEATURE
    (package / "tests").mkdir(parents=True)
    (package / "templates").mkdir()
    (package / "templates" / "x.html").write_text(
        "{{ render_template_hooks('charts.top') }}"
    )
    (package / "stacked.py").write_text(
        'for hook in get_template_hooks("charts.nouns"):\n    pass\n'
        'get_template_hooks("layout.scripts")\n'
    )
    (package / "tests" / "test_x.py").write_text('get_template_hooks("other.slot")\n')
    assert fr._extract_template_hook_slots(package) == ["charts.nouns", "charts.top"]


def test_a_slot_a_template_draws_through_a_helper_is_extensible(tmp_path):
    package = tmp_path / "src" / "splent_io" / "splent_feature_frame"
    (package / "templates" / "frame").mkdir(parents=True)
    (package / "shell.py").write_text(
        "from splent_framework.hooks import template_hooks\n\n\n"
        "def slot_beyond_menus(slot, sections):\n"
        "    return [hook() for hook in template_hooks.get_template_hooks(slot)]\n\n\n"
        "def unrelated(name):\n"
        "    return get_template_hooks('frame.fixed')\n"
    )
    (package / "templates" / "frame" / "app.html").write_text(
        '{% set admin = frame.slot_beyond_menus("layout.authenticated_sidebar", s) %}\n'
        "{% macro stack(where) %}{{ render_template_hooks(where) }}{% endmacro %}\n"
        "{{ stack('frame.footer') }}\n"
        "{{ unrelated('not.a.slot') }}\n"
    )
    assert fr._extract_template_hook_slots(package) == [
        "frame.fixed",
        "frame.footer",
        "layout.authenticated_sidebar",
    ]


def test_a_source_that_names_no_slot_function_is_not_parsed(monkeypatch):
    from splent_cli.commands.feature import feature_release

    def parse(source):
        raise AssertionError("parsed")

    monkeypatch.setattr(feature_release.ast, "parse", parse)
    assert feature_release._python_slot_helpers("def f(x):\n    return x\n") == set()


def test_a_helper_is_found_however_often_it_is_asked():
    from splent_cli.commands.feature.feature_release import _python_slot_helpers

    source = "def slot_of(name):\n    return get_template_hooks(name)\n"
    assert _python_slot_helpers(source) == {"slot_of"}
    assert _python_slot_helpers(source) == {"slot_of"}


def test_a_changed_pyproject_is_read_again(tmp_path):
    import os

    from splent_cli.commands.feature.feature_release import _pyproject_data

    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname = "a"\n')
    assert _pyproject_data(path)["project"]["name"] == "a"
    path.write_text('[project]\nname = "bb"\n')
    os.utime(path, ns=(1, 1))
    assert _pyproject_data(path)["project"]["name"] == "bb"
    path.write_text("not = [toml")
    assert _pyproject_data(path) == {}
