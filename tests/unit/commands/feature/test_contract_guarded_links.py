"""A link to another feature's page under has_endpoint is an optional dependency.

A shell's "Cite us!" link, ``{% if has_endpoint("citations.cite_us") %}``
around ``url_for("citations.cite_us")``, renders only in a product that has
the feature serving that page, and the shell works without it. The scan
left it out of the contract, so product:validate's dependency phase asked
for a constraint the model has no reason to hold. It is now added to
``requires.features_optional``.
"""

from splent_cli.commands.feature.feature_release import (
    _extract_guarded_links,
    build_blueprint_map,
    infer_contract,
)

NAME = "splent_feature_frame"
CITATIONS = {"citations": "citations", "notes": "notes", "shop": "shop"}


def _templates(root, **files):
    src = root / NAME / "src" / "splent_io" / NAME
    (src / "templates" / "frame").mkdir(parents=True)
    for name, text in files.items():
        (src / "templates" / "frame" / f"{name}.html").write_text(text)
    return src


def _optional(root, blueprints=CITATIONS):
    contract = infer_contract(
        str(root / NAME),
        "splent_io",
        NAME,
        service_map={},
        table_map={},
        signal_map={},
        slot_map={},
        config_map={},
        blueprint_map=blueprints,
    )
    return contract["requires_features"], contract["requires_features_optional"]


def test_a_link_under_has_endpoint_on_the_same_endpoint(tmp_path):
    _templates(
        tmp_path,
        app=(
            "{% if has_endpoint('citations.cite_us') %}\n"
            "<a href=\"{{ url_for('citations.cite_us') }}\">Cite us!</a>\n"
            "{% endif %}\n"
        ),
    )
    assert _optional(tmp_path) == ([], ["citations"])


def test_has_endpoint_on_the_same_blueprint_guards_its_other_pages(tmp_path):
    _templates(
        tmp_path,
        app=(
            '{% if has_endpoint("citations.index") and current_user %}'
            '<a href="{{ url_for("citations.cite_us") }}">x</a>{% endif %}'
        ),
    )
    assert _optional(tmp_path) == ([], ["citations"])


def test_an_unguarded_link_is_not_made_optional(tmp_path):
    src = _templates(
        tmp_path,
        app=(
            "{% if has_endpoint('shop.index') %}{% endif %}"
            "<a href=\"{{ url_for('notes.index') }}\">x</a>"
            "{% if has_endpoint('shop.index') %}{% else %}"
            "{{ url_for('shop.index') }}{% endif %}"
        ),
    )
    assert _extract_guarded_links(src) == set()


def test_the_else_of_a_negated_guard_and_an_elif(tmp_path):
    src = _templates(
        tmp_path,
        app=(
            "{% if not has_endpoint('notes.index') %}none"
            "{% else %}{{ url_for('notes.index') }}{% endif %}"
            "{% if user %}{% elif has_endpoint('shop.cart') %}"
            "{{ url_for('shop.cart') }}{% endif %}"
        ),
    )
    assert _extract_guarded_links(src) == {"notes", "shop"}


def test_an_inline_condition_and_an_or_that_proves_nothing(tmp_path):
    src = _templates(
        tmp_path,
        app=(
            "{{ url_for('notes.index') if has_endpoint('notes.index') else '#' }}"
            "{% if has_endpoint('shop.a') or has_endpoint('citations.a') %}"
            "{{ url_for('shop.a') }}{% endif %}"
        ),
    )
    assert _extract_guarded_links(src) == {"notes"}


def test_its_own_pages_and_blueprints_of_no_feature_are_left_out(tmp_path):
    _templates(
        tmp_path,
        app=(
            "{% if has_endpoint('frame.about') %}{{ url_for('frame.about') }}"
            "{% endif %}"
            "{% if has_endpoint('my_product.home') %}"
            "{{ url_for('my_product.home') }}{% endif %}"
        ),
    )
    blueprints = {**CITATIONS, "frame": "frame"}
    assert _optional(tmp_path, blueprints) == ([], [])


def test_a_template_that_does_not_parse_is_skipped(tmp_path):
    src = _templates(
        tmp_path,
        broken="{% if has_endpoint('notes.index') %}{{ url_for('notes.index') }}",
        app=(
            "{% trans %}Hello{% endtrans %}{% if has_endpoint('shop.a') %}"
            "{{ url_for('shop.a') }}{% endif %}"
        ),
    )
    assert _extract_guarded_links(src) == {"shop"}


def test_the_blueprint_map_names_the_features_in_reach(tmp_path):
    for name in ("splent_feature_notes", "splent_feature_shop"):
        (tmp_path / name / "src" / "splent_io" / name).mkdir(parents=True)
        (tmp_path / name / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\n\n[tool.splent.contract]\n'
        )

    assert build_blueprint_map(str(tmp_path)) == {"notes": "notes", "shop": "shop"}
