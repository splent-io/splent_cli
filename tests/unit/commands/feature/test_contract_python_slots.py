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
