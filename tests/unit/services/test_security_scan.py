"""The SQL and XSS sinks the toolchain refuses (services.security_scan).

The framework escapes what a template prints and the ORM binds values,
but neither sees SQL or markup a feature builds from a string before it
gets there, nor a template the Content-Security-Policy will refuse. Each
rule is checked with code it refuses and code it leaves alone.
"""

import textwrap

import pytest

from splent_cli.services import security_scan as scan
from splent_cli.services.security_scan import (
    AUTOESCAPE,
    HANDLER,
    JS_URL,
    MARKUP,
    ORDER_FIX,
    RULES,
    SCRIPT,
    SQL,
    TEMPLATE,
    scan_directory,
    scan_feature,
    scan_python,
    scan_template,
)


def py(source: str):
    return scan_python(textwrap.dedent(source), "mod.py")


def html(source: str):
    return scan_template(textwrap.dedent(source), "page.html")


def rules(findings):
    return [(f.line, f.rule) for f in findings]


# ── sql-from-string ───────────────────────────────────────────────────


class TestSqlFromString:
    @pytest.mark.parametrize(
        "expr, how",
        [
            ('f"SELECT * FROM t WHERE id = {value}"', "an f-string"),
            ('"SELECT * FROM t WHERE id = %s" % value', "% formatting"),
            ('"SELECT * FROM t WHERE id = " + value', "+ concatenation"),
            ('"SELECT * FROM t WHERE id = {}".format(value)', ".format()"),
        ],
    )
    def test_text_built_from_a_variable(self, expr, how):
        found = py(
            f"""
            from sqlalchemy import text

            def run(conn, value):
                return conn.execute(text({expr}))
            """
        )
        assert rules(found) == [(5, SQL)]
        assert found[0].message == f"text() takes SQL built with {how}"
        assert found[0].fix == RULES[SQL]
        assert "bindparams" in found[0].fix

    @pytest.mark.parametrize(
        "call",
        [
            "sa.text(f'DELETE FROM t WHERE id = {value}')",
            "sqlalchemy.text(f'DELETE FROM t WHERE id = {value}')",
            "db.text(f'DELETE FROM t WHERE id = {value}')",
            "sql_text(f'DELETE FROM t WHERE id = {value}')",
            "literal_column(f'{value}')",
            "conn.execute(f'DELETE FROM t WHERE id = {value}')",
            "conn.exec_driver_sql('DELETE FROM t WHERE id = ' + value)",
            "cursor.execute('DELETE FROM t WHERE id = %s' % value)",
        ],
    )
    def test_every_sink_and_spelling(self, call):
        found = py(
            f"""
            import sqlalchemy
            import sqlalchemy as sa
            from sqlalchemy import literal_column, text as sql_text
            from splent_framework.db import db

            def run(conn, cursor, value):
                return {call}
            """
        )
        assert rules(found) == [(8, SQL)]

    @pytest.mark.parametrize("method", ["filter", "where", "having", "order_by"])
    def test_a_clause_given_a_built_string(self, method):
        found = py(
            f"""
            def run(query, value):
                return query.{method}(f"name = '{{value}}'")
            """
        )
        assert rules(found) == [(3, SQL)]
        assert found[0].message.startswith(f".{method}() takes SQL text built with")

    def test_an_order_chosen_by_a_string_suggests_a_mapping(self):
        found = py(
            """
            def run(query, request):
                return query.order_by(request.args["sort"] + " desc")
            """
        )
        assert rules(found) == [(3, SQL)]
        assert found[0].fix == ORDER_FIX
        assert "sort_by" in found[0].fix

    def test_a_string_built_in_a_local_name(self):
        found = py(
            """
            from sqlalchemy import text

            def run(conn, value):
                sql = "SELECT * FROM t"
                sql += f" WHERE id = {value}"
                return conn.execute(text(sql))
            """
        )
        assert rules(found) == [(7, SQL)]
        assert found[0].message == "text() takes SQL built with an f-string on line 6"

    @pytest.mark.parametrize(
        "source",
        [
            # Bound parameters.
            'conn.execute(text("SELECT * FROM t WHERE id = :id"), {"id": value})',
            'conn.execute(text("SELECT * FROM t WHERE id = :id").bindparams(id=value))',
            # The ORM.
            "query.filter(Model.id == value).order_by(Model.created.desc())",
            "query.filter(Model.name.like(f'%{value}%'))",
            "query.order_by(Model.score + Model.bonus)",
            # Literals and constants.
            "conn.execute(text(f'SELECT * FROM {TABLE} WHERE id = :id'))",
            "conn.execute(text('SELECT * FROM ' + TABLE))",
            "conn.execute(text('SELECT {} FROM t'.format(', '.join(COLUMNS))))",
            "conn.execute(text(f'SELECT * FROM {Model.__tablename__}'))",
            "conn.execute(text(f'SELECT * FROM {Model.__table__.name}'))",
            # A pick from a constant mapping, whatever the request asks.
            "conn.execute(text(f'SELECT * FROM t ORDER BY {ORDER[value]}'))",
            "conn.execute(text(f'SELECT * FROM t ORDER BY {ORDER.get(value, \"id\")}'))",
            'conn.execute(text(f\'SELECT * FROM t ORDER BY id {"DESC" if value else "ASC"}\'))',
            # A plain variable is not a string built here.
            "conn.execute(text(value))",
            "conn.execute(statement)",
        ],
    )
    def test_what_it_leaves_alone(self, source):
        found = py(
            f"""
            from sqlalchemy import text

            TABLE = "dataset"
            COLUMNS = ("id", "title")
            ORDER = {{"new": "created DESC", "old": "created ASC"}}

            def run(conn, query, Model, value, statement):
                return {source}
            """
        )
        assert found == []

    def test_a_local_name_and_a_loop_over_constants(self):
        found = py(
            """
            from sqlalchemy import text

            TABLES = ("a", "b")

            def run(conn, descending):
                direction = "DESC" if descending else "ASC"
                for table in TABLES:
                    conn.execute(text(f"SELECT * FROM {table} ORDER BY id {direction}"))
            """
        )
        assert found == []

    def test_a_class_constant(self):
        found = py(
            """
            from sqlalchemy import text

            class Repo:
                TABLE = "notes"

                def count(self, conn):
                    return conn.execute(text(f"SELECT COUNT(*) FROM {self.TABLE}"))
            """
        )
        assert found == []

    def test_a_parameter_is_a_variable(self):
        found = py(
            """
            from sqlalchemy import text

            def drop(conn, table):
                conn.execute(text(f"DROP TABLE {table}"))
            """
        )
        assert rules(found) == [(5, SQL)]


# ── markup-from-string ────────────────────────────────────────────────


class TestMarkupFromString:
    @pytest.mark.parametrize(
        "expr, how",
        [
            ('f"<b>{name}</b>"', "an f-string"),
            ('"<b>%s</b>" % name', "% formatting"),
            ('"<b>" + name + "</b>"', "+ concatenation"),
            ('"<b>{}</b>".format(name)', ".format()"),
        ],
    )
    def test_markup_of_a_value_not_escaped(self, expr, how):
        found = py(
            f"""
            from markupsafe import Markup

            def badge(name):
                return Markup({expr})
            """
        )
        assert rules(found) == [(5, MARKUP)]
        assert found[0].message.endswith(how)
        assert "Markup(" in found[0].fix and ".format(value)" in found[0].fix

    @pytest.mark.parametrize(
        "spelling",
        ["Markup", "markupsafe.Markup", "flask.Markup", "M"],
    )
    def test_every_spelling(self, spelling):
        found = py(
            f"""
            import flask
            import markupsafe
            from markupsafe import Markup
            from markupsafe import Markup as M

            def badge(name):
                return {spelling}(f"<b>{{name}}</b>")
            """
        )
        assert rules(found) == [(8, MARKUP)]

    @pytest.mark.parametrize(
        "expr",
        [
            'Markup("<b>{}</b>").format(name)',
            'Markup("<b>%s</b>") % name',
            'Markup(f"<b>{escape(name)}</b>")',
            'Markup(f"<b>{markupsafe.escape(name)}</b>")',
            'Markup("<b>" + escape(name) + "</b>")',
            'Markup("<b>%s</b>" % escape(name))',
            'Markup("<b>{}</b>".format(escape(name)))',
            'Markup(f"<i class=\\"{ICON}\\"></i>")',
            'Markup(f"<input {html_params(name=name)}>")',
            'Markup("<b>ok</b>")',
            "Markup(render_template('x.html'))",
        ],
    )
    def test_what_it_leaves_alone(self, expr):
        found = py(
            f"""
            import markupsafe
            from flask import render_template
            from markupsafe import Markup, escape
            from wtforms.widgets import html_params

            ICON = "bi bi-star"

            def badge(name):
                return {expr}
            """
        )
        assert found == []

    def test_re_escape_is_not_html_escaping(self):
        found = py(
            """
            import re
            from markupsafe import Markup

            def badge(name):
                return Markup(f"<b>{re.escape(name)}</b>")
            """
        )
        assert rules(found) == [(6, MARKUP)]

    def test_built_in_a_local_name(self):
        found = py(
            """
            from markupsafe import Markup

            def link(url):
                html = f'<a href="{url}">x</a>'
                return Markup(html)
            """
        )
        assert rules(found) == [(6, MARKUP)]
        assert "on line 5" in found[0].message


# ── template-from-string ──────────────────────────────────────────────


class TestTemplateFromString:
    def test_a_template_that_is_not_a_literal(self):
        found = py(
            """
            from flask import render_template_string

            def page(body):
                return render_template_string("<h1>Hi</h1>" + body)

            def other(source):
                return render_template_string(source, x=1)
            """
        )
        assert rules(found) == [(5, TEMPLATE), (8, TEMPLATE)]
        assert "render_template()" in found[0].fix

    def test_a_literal_or_a_constant(self):
        found = py(
            """
            import flask

            PAGE = "<h1>{{ title }}</h1>"

            def page(title):
                flask.render_template_string("<p>{{ x }}</p>", x=title)
                return flask.render_template_string(PAGE, title=title)
            """
        )
        assert found == []


# ── The allow comment in Python ───────────────────────────────────────


class TestPythonAllow:
    def test_on_the_line_it_silences_that_rule(self):
        found = py(
            """
            from markupsafe import Markup
            from sqlalchemy import text

            def run(conn, table, name):
                conn.execute(text(f"DROP TABLE {table}"))  # splent: allow sql-from-string
                return Markup(f"<b>{name}</b>")  # splent: allow sql-from-string
            """
        )
        assert rules(found) == [(7, MARKUP)]

    def test_on_any_line_of_the_call(self):
        found = py(
            """
            from sqlalchemy import text

            def run(conn, table):
                conn.execute(
                    text(  # splent: allow sql-from-string
                        f\"\"\"
                        DROP TABLE {table}
                        \"\"\"
                    )
                )
            """
        )
        assert found == []

    def test_on_the_line_a_formatter_moves_it_to(self):
        found = py(
            """
            from sqlalchemy import text

            def run(conn, quote, name):
                conn.execute(
                    text(f"DROP TABLE {quote(name)}")
                )  # splent: allow sql-from-string
            """
        )
        assert found == []

    def test_on_the_header_of_a_block_not_its_body(self):
        found = py(
            """
            from sqlalchemy import text

            def run(conn, table):
                with conn.begin():  # splent: allow sql-from-string
                    conn.execute(text(f"DROP TABLE {table}"))
                if conn.execute(text(f"SELECT {table}")):  # splent: allow sql-from-string
                    pass
            """
        )
        assert rules(found) == [(6, SQL)]

    def test_where_the_string_is_built(self):
        found = py(
            """
            from sqlalchemy import text

            def run(conn, table):
                sql = f"DROP TABLE {table}"  # splent: allow sql-from-string
                conn.execute(text(sql))
            """
        )
        assert found == []

    def test_several_rules_and_a_string_is_not_a_comment(self):
        found = py(
            """
            from flask import render_template_string
            from markupsafe import Markup

            NOTE = "# splent: allow markup-from-string"

            def run(source, name):
                render_template_string(source)  # splent: allow template-from-string, markup-from-string
                return Markup(f"<b>{name}</b>")
            """
        )
        assert rules(found) == [(9, MARKUP)]


# ── Templates ─────────────────────────────────────────────────────────


class TestTemplates:
    def test_autoescape_off(self):
        found = html(
            """
            {% autoescape false %}{{ body }}{% endautoescape %}
            {%- autoescape False -%}x{% endautoescape %}
            {% autoescape true %}{{ body }}{% endautoescape %}
            """
        )
        assert rules(found) == [(2, AUTOESCAPE), (3, AUTOESCAPE)]

    def test_inline_handlers(self):
        found = html(
            """
            <button type="button" onclick="go()">Go</button>
            <form
                method="post"
                onSubmit="return confirm('Sure?')">
            <svg onload="x()"></svg>
            <div data-onclick="x" x-on:click="y" @click="z" class="online"></div>
            """
        )
        assert rules(found) == [(2, HANDLER), (5, HANDLER), (6, HANDLER)]
        assert "onclick=" in found[0].message
        assert "addEventListener" in found[0].fix

    def test_a_handler_inside_jinja_or_a_comment_is_not_markup(self):
        found = html(
            """
            {# <a onclick="x()"> #}
            <!-- <a onclick="x()"> -->
            <p title="{% if a > b %}more{% endif %}" class="x">{{ "onclick=" }}</p>
            <a href="{{ url }}" {% if active %}aria-current="page"{% endif %}>x</a>
            """
        )
        assert found == []

    def test_inline_scripts(self):
        found = html(
            """
            <script>alert(1)</script>
            <script type="module">import x from "/x.js";</script>
            <script type="text/javascript">
              go();
            </script>
            """
        )
        assert rules(found) == [(2, SCRIPT), (3, SCRIPT), (4, SCRIPT)]
        assert "csp_nonce()" in found[0].fix

    def test_scripts_it_leaves_alone(self):
        found = html(
            """
            <script src="{{ url_for('static', filename='x.js') }}"></script>
            <script nonce="{{ csp_nonce() }}">go();</script>
            <script type="application/json" id="config">{{ config | tojson }}</script>
            <script type="application/ld+json">{{ ld | tojson }}</script>
            <script type="x-tmpl-mustache" id="row"><a onclick="x">{{name}}</a></script>
            <script></script>
            <script>{# nothing but a comment #}</script>
            """
        )
        assert found == []

    def test_the_body_of_a_script_is_not_markup(self):
        found = html(
            """
            <script nonce="{{ csp_nonce() }}">
              if (a <b) { el.onclick = go; }
              const html = '<a href="javascript:x()" onclick="y">';
            </script>
            """
        )
        assert found == []

    def test_javascript_urls(self):
        found = html(
            """
            <a href="javascript:void(0)">x</a>
            <a href=" JavaScript:go()">x</a>
            <form action="javascript:send()"></form>
            <iframe src='javascript:alert(1)'></iframe>
            <button formaction="javascript:x()"></button>
            <a href="/javascript:not-a-scheme">x</a>
            <a href="#" data-href="javascript:x()">x</a>
            """
        )
        assert rules(found) == [
            (2, JS_URL),
            (3, JS_URL),
            (4, JS_URL),
            (5, JS_URL),
            (6, JS_URL),
        ]
        assert '<button type="button">' in found[0].fix

    def test_the_allow_comment_on_the_line(self):
        found = html(
            """
            <a href="javascript:void(0)">x</a>{# splent: allow javascript-url #}
            <button onclick="go()">x</button>{# splent: allow javascript-url #}
            {# splent: allow inline-script #}<script>legacy();</script>
            {% autoescape false %}{# splent: allow autoescape-off #}{% endautoescape %}
            <input
                onchange="x()">{# splent: allow inline-handler #}
            """
        )
        assert rules(found) == [(3, HANDLER)]

    def test_the_allow_comment_on_the_line_a_tag_starts(self):
        found = html(
            """
            <input {# splent: allow inline-handler #}
                onchange="x()">
            """
        )
        assert found == []


# ── Files and features ────────────────────────────────────────────────


def _feature(root, name="splent_feature_notes"):
    package = root / name / "src" / "splent_io" / name
    (package / "templates" / "notes").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (root / name / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    return root / name, package


def test_a_feature_its_python_and_its_templates(tmp_path):
    root, package = _feature(tmp_path)
    (package / "routes.py").write_text(
        "from sqlalchemy import text\n\n"
        "def run(conn, q):\n"
        "    return conn.execute(text(f'SELECT {q}'))\n"
    )
    (package / "templates" / "notes" / "index.html").write_text(
        '<button onclick="go()">x</button>\n'
    )
    (package / "templates" / "notes" / "icon.svg").write_text(
        '<svg onload="x()"></svg>\n'
    )

    found = scan_feature(root)

    assert [str(f) for f in found] == [
        "routes.py:4 [sql-from-string] text() takes SQL built with an f-string",
        "templates/notes/icon.svg:1 [inline-handler] <svg onload=> runs inline "
        "code, which the Content-Security-Policy blocks",
        "templates/notes/index.html:1 [inline-handler] <button onclick=> runs "
        "inline code, which the Content-Security-Policy blocks",
    ]


def test_tests_and_markup_outside_templates_are_left_out(tmp_path):
    root, package = _feature(tmp_path)
    (package / "tests").mkdir()
    (package / "tests" / "test_x.py").write_text(
        "from sqlalchemy import text\ntext(f'SELECT {x}')\n"
    )
    (package / "tests" / "templates").mkdir()
    (package / "tests" / "templates" / "x.html").write_text("<a onclick='x'>")
    (package / "assets").mkdir()
    (package / "assets" / "demo.html").write_text("<a onclick='x'>")
    (package / "broken.py").write_text("def (:\n")

    assert scan_feature(root) == []


def test_a_snapshot_is_read_by_its_name(tmp_path):
    root, package = _feature(tmp_path)
    (package / "hooks.py").write_text(
        "from markupsafe import Markup\n\ndef h(x):\n    return Markup(f'{x}')\n"
    )
    snapshot = tmp_path / "splent_feature_notes@v1.0.0"
    root.rename(snapshot)

    assert rules(scan_feature(snapshot)) == [(4, MARKUP)]


def test_python_only_for_a_library(tmp_path):
    (tmp_path / "lib" / "templates").mkdir(parents=True)
    (tmp_path / "lib" / "q.py").write_text(
        "from sqlalchemy import text\ntext(f'SELECT {x}')\n"
    )
    (tmp_path / "lib" / "templates" / "x.html").write_text("<a onclick='x'>")

    found = scan_directory(tmp_path, templates=False)

    assert [f.location for f in found] == ["lib/q.py:2"]


def test_every_rule_has_a_fix():
    assert set(RULES) == {
        SQL,
        MARKUP,
        TEMPLATE,
        AUTOESCAPE,
        HANDLER,
        SCRIPT,
        JS_URL,
    }
    assert all(fix.endswith(".") for fix in RULES.values())


def test_a_product_scan_reads_the_copy_it_loads(tmp_path, monkeypatch):
    clean, _ = _feature(tmp_path, "splent_feature_clean")
    dirty, package = _feature(tmp_path, "splent_feature_dirty")
    (package / "templates" / "notes" / "x.html").write_text("<script>x()</script>")

    result = scan.scan_product(
        str(tmp_path),
        [
            "splent-io/splent_feature_clean",
            "splent-io/splent_feature_dirty",
            "splent-io/splent_feature_dirty",
            "splent-io/splent_feature_gone@v1.0.0",
        ],
    )

    assert result.checked == ["clean", "dirty"]
    assert result.unchecked == ["gone"]
    assert list(result.findings) == ["dirty"]
    assert result.count == 1 and not result.ok


def test_a_finding_in_a_pinned_release_does_not_fail_the_scan(tmp_path):
    cached = tmp_path / ".splent_cache" / "features" / "splent_io"
    _, package = _feature(cached, "splent_feature_theme")
    (package / "templates" / "notes" / "x.html").write_text("<script>x()</script>")
    (cached / "splent_feature_theme").rename(cached / "splent_feature_theme@v0.16.0")

    result = scan.scan_product(
        str(tmp_path), ["splent-io/splent_feature_theme@v0.16.0"]
    )

    assert result.pinned == {"theme": "v0.16.0"}
    assert list(result.findings) == ["theme"]
    assert result.ok


def test_an_unchanged_file_is_not_read_again(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root, package = _feature(tmp_path / "a")
    sql = "from sqlalchemy import text\n\ndef run(c, q):\n    return c.execute(text(f'{q}'))\n"
    (package / "routes.py").write_text(sql)
    (package / "views.py").write_text("X = 1\n")
    first = [str(f) for f in scan_feature(root)]

    parsed = []
    real = scan._PythonScan
    monkeypatch.setattr(scan, "_PythonScan", lambda *a: parsed.append(a[1]) or real(*a))
    other_root, other = _feature(tmp_path / "b")
    (other / "api.py").write_text(sql)  # the same bytes, another file
    (package / "views.py").write_text("Y = 2\n")

    assert [str(f) for f in scan_feature(root)] == first
    assert [str(f) for f in scan_feature(other_root)] == [
        first[0].replace("routes.py", "api.py")
    ]
    assert parsed == ["views.py"]
