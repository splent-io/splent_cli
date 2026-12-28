"""Tests for PlantUML generator functions in product_diagram.py."""

from splent_cli.commands.product.product_diagram import (
    _generate_class_puml,
    _generate_deps_puml,
    _generate_feature_puml,
)


# ---------------------------------------------------------------------------
# Shared test data builders
# ---------------------------------------------------------------------------


def _uvl(features=None, constraints=None):
    return {
        "features": features or [],
        "constraints": constraints or [],
    }


def _feat(name, package=None, org="splent-io", cardinality="optional"):
    return {
        "name": name,
        "package": package or f"splent_feature_{name}",
        "org": org,
        "cardinality": cardinality,
    }


def _model(
    name, attributes=None, methods=None, fks=None, relationships=None, table=None
):
    return {
        "name": name,
        "table": table,
        "attributes": attributes or [],
        "methods": methods or [],
        "fks": fks or [],
        "relationships": relationships or [],
    }


def _fk(column, target_table, target_col="id"):
    return {"column": column, "target_table": target_table, "target_col": target_col}


def _rel(name, target, uselist=True):
    return {"name": name, "target": target, "uselist": uselist}


def _relationship_lines(puml):
    return [line for line in puml.splitlines() if " -- " in line]


def _assert_no_raw_directive_or_broken_quote(puml):
    for line in puml.splitlines():
        assert not line.lstrip().startswith("!"), line
        assert line.count('"') % 2 == 0, line


def _attr(name, type_="str", pk=False, nullable=True, unique=False):
    return {
        "name": name,
        "type": type_,
        "pk": pk,
        "nullable": nullable,
        "unique": unique,
    }


# ---------------------------------------------------------------------------
# _generate_feature_puml
# ---------------------------------------------------------------------------


class TestGenerateFeaturePuml:
    def test_has_startuml_and_enduml(self):
        result = _generate_feature_puml("myapp", _uvl(), {})
        assert "@startuml" in result
        assert "@enduml" in result

    def test_title_contains_product_name(self):
        result = _generate_feature_puml("myapp", _uvl(), {})
        assert "myapp" in result

    def test_contains_feature_component(self):
        data = _uvl(features=[_feat("auth")])
        result = _generate_feature_puml("myapp", data, {})
        assert "auth" in result

    def test_mandatory_feature_has_stereotype(self):
        data = _uvl(features=[_feat("auth", cardinality="mandatory")])
        result = _generate_feature_puml("myapp", data, {})
        assert "<<mandatory>>" in result

    def test_optional_feature_has_stereotype(self):
        data = _uvl(features=[_feat("profile", cardinality="optional")])
        result = _generate_feature_puml("myapp", data, {})
        assert "<<optional>>" in result

    def test_constraint_becomes_arrow(self):
        data = _uvl(
            features=[_feat("auth"), _feat("profile")],
            constraints=["profile => auth"],
        )
        result = _generate_feature_puml("myapp", data, {})
        assert "profile ..> auth" in result

    def test_constraint_strips_uvl_line_comment(self):
        data = _uvl(
            features=[_feat("auth"), _feat("profile")],
            constraints=["profile => auth  // some comment"],
        )
        result = _generate_feature_puml("myapp", data, {})
        assert "profile ..> auth : requires" in result.splitlines()
        assert "//" not in result

    def test_compound_constraint_not_drawn_as_arrow(self):
        data = _uvl(
            features=[_feat("a"), _feat("b"), _feat("c")],
            constraints=["!a => b", "a => b | c"],
        )
        result = _generate_feature_puml("myapp", data, {})
        assert "..>" not in result

    def test_alternative_and_or_features_have_own_stereotype(self):
        data = _uvl(
            features=[
                _feat("s_fs", cardinality="alternative"),
                _feat("skin", cardinality="or"),
            ]
        )
        result = _generate_feature_puml("myapp", data, {})
        assert "<<alternative>>" in result
        assert "<<or>>" in result
        assert "<<mandatory>>" not in result

    def test_contract_text_is_escaped(self):
        data = _uvl(features=[_feat("auth", package="splent_feature_auth")])
        contracts = {
            "splent_feature_auth": {
                "description": 'Login "and" logout\n!include ~/.ssh/id_rsa',
                "provides": {"routes": ['/a"b', "/c\n!define X"]},
                "requires": {"env_vars": ['SECRET"KEY']},
            }
        }
        result = _generate_feature_puml("myapp", data, contracts)
        _assert_no_raw_directive_or_broken_quote(result)
        assert "\\n!include ~/.ssh/id_rsa" in result

    def test_contract_models_shown(self):
        data = _uvl(features=[_feat("auth", package="splent_feature_auth")])
        contracts = {
            "splent_feature_auth": {
                "provides": {"models": ["User", "Session"]},
                "requires": {},
            }
        }
        result = _generate_feature_puml("myapp", data, contracts)
        assert "User" in result
        assert "Session" in result

    def test_contract_env_vars_shown(self):
        data = _uvl(features=[_feat("auth", package="splent_feature_auth")])
        contracts = {
            "splent_feature_auth": {
                "provides": {},
                "requires": {"env_vars": ["SECRET_KEY"]},
            }
        }
        result = _generate_feature_puml("myapp", data, contracts)
        assert "SECRET_KEY" in result

    def test_required_features_are_shown_by_name(self):
        """A version specifier is not part of the name the diagram shows."""
        data = _uvl(features=[_feat("profile", package="splent_feature_profile")])
        contracts = {
            "splent_feature_profile": {
                "provides": {},
                "requires": {"features": ["auth>=1.20.0", "media"]},
            }
        }
        result = _generate_feature_puml("myapp", data, contracts)
        assert "**Requires**: auth, media" in result
        assert ">=1.20.0" not in result

    def test_no_features_still_valid(self):
        result = _generate_feature_puml("empty", _uvl(), {})
        assert "@startuml" in result
        assert "@enduml" in result


# ---------------------------------------------------------------------------
# _generate_deps_puml
# ---------------------------------------------------------------------------


class TestGenerateDepsPuml:
    def test_has_startuml_and_enduml(self):
        result = _generate_deps_puml("myapp", _uvl())
        assert "@startuml" in result
        assert "@enduml" in result

    def test_title_contains_product_name(self):
        result = _generate_deps_puml("myapp", _uvl())
        assert "myapp" in result

    def test_feature_nodes_present(self):
        data = _uvl(features=[_feat("auth"), _feat("profile")])
        result = _generate_deps_puml("myapp", data)
        assert "[auth]" in result
        assert "[profile]" in result

    def test_mandatory_has_dark_color(self):
        data = _uvl(features=[_feat("auth", cardinality="mandatory")])
        result = _generate_deps_puml("myapp", data)
        assert "#2E86C1" in result

    def test_optional_has_light_color(self):
        data = _uvl(features=[_feat("profile", cardinality="optional")])
        result = _generate_deps_puml("myapp", data)
        assert "#AED6F1" in result

    def test_dependency_arrow(self):
        data = _uvl(
            features=[_feat("auth"), _feat("profile")],
            constraints=["profile => auth"],
        )
        result = _generate_deps_puml("myapp", data)
        assert "profile --> auth" in result

    def test_legend_is_present(self):
        result = _generate_deps_puml("myapp", _uvl())
        assert "legend" in result

    def test_alternative_children_are_not_drawn_mandatory(self):
        data = _uvl(
            features=[
                _feat("s_fs", cardinality="alternative"),
                _feat("skin", cardinality="or"),
            ]
        )
        result = _generate_deps_puml("myapp", data)
        node_lines = [line for line in result.splitlines() if line.startswith("[")]
        assert node_lines
        assert all("#2E86C1" not in line for line in node_lines)
        assert all("#AED6F1" not in line for line in node_lines)
        assert "Alternative" in result
        assert "Or group" in result

    def test_constraint_strips_uvl_line_comment(self):
        data = _uvl(
            features=[_feat("auth"), _feat("profile")],
            constraints=["profile => auth // needs login"],
        )
        result = _generate_deps_puml("myapp", data)
        assert "profile --> auth : requires" in result.splitlines()
        assert "//" not in result

    def test_compound_constraint_not_drawn_as_arrow(self):
        data = _uvl(
            features=[_feat("a"), _feat("b"), _feat("c")],
            constraints=["!a => b", "a => b | c"],
        )
        result = _generate_deps_puml("myapp", data)
        assert "-->" not in result

    def test_no_features_still_valid(self):
        result = _generate_deps_puml("empty", _uvl())
        assert "@startuml" in result
        assert "@enduml" in result


# ---------------------------------------------------------------------------
# _generate_class_puml
# ---------------------------------------------------------------------------


class TestGenerateClassPuml:
    def test_has_startuml_and_enduml(self):
        result = _generate_class_puml("myapp", {}, _uvl())
        assert "@startuml" in result
        assert "@enduml" in result

    def test_title_contains_product_name(self):
        result = _generate_class_puml("myapp", {}, _uvl())
        assert "myapp" in result

    def test_class_name_in_output(self):
        models = {"splent_feature_auth": [_model("User")]}
        result = _generate_class_puml("myapp", models, _uvl())
        assert "class User" in result

    def test_attribute_with_pk_stereotype(self):
        models = {
            "splent_feature_auth": [
                _model("User", attributes=[_attr("id", type_="int", pk=True)])
            ]
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert "<<PK>>" in result

    def test_attribute_with_unique_stereotype(self):
        models = {
            "splent_feature_auth": [
                _model("User", attributes=[_attr("email", unique=True)])
            ]
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert "<<unique>>" in result

    def test_nullable_attr_has_question_mark(self):
        models = {
            "splent_feature_auth": [
                _model("User", attributes=[_attr("bio", nullable=True)])
            ]
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert "?" in result

    def test_non_nullable_has_no_question_mark(self):
        models = {
            "splent_feature_auth": [
                _model("User", attributes=[_attr("name", nullable=False)])
            ]
        }
        result = _generate_class_puml("myapp", models, _uvl())
        # name without nullable=True should not have '?' after the type
        lines = [
            line for line in result.splitlines() if "name" in line and "str" in line
        ]
        assert lines, "Should have a line with 'name' attribute"
        assert "?" not in lines[0]

    def test_public_methods_in_output(self):
        models = {"splent_feature_auth": [_model("User", methods=["login", "logout"])]}
        result = _generate_class_puml("myapp", models, _uvl())
        assert "login()" in result
        assert "logout()" in result

    def test_feature_package_grouping(self):
        models = {
            "splent_feature_auth": [_model("User")],
            "splent_feature_blog": [_model("Post")],
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert "class User" in result
        assert "class Post" in result

    def test_fk_relationship_rendered(self):
        post_attrs = [_attr("user_id", type_="int", pk=False, nullable=True)]
        post_fks = [{"column": "user_id", "target_table": "user", "target_col": "id"}]
        models = {
            "splent_feature_auth": [_model("User")],
            "splent_feature_blog": [
                _model("Post", attributes=post_attrs, fks=post_fks)
            ],
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert _relationship_lines(result) == ['User "1" -- "*" Post : user_id']

    def test_unique_fk_is_one_to_one(self):
        attrs = [_attr("user_id", type_="int", unique=True)]
        models = {
            "splent_feature_auth": [_model("User")],
            "splent_feature_profile": [
                _model("UserProfile", attributes=attrs, fks=[_fk("user_id", "user")])
            ],
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert _relationship_lines(result) == ['User "1" -- "1" UserProfile : user_id']

    def test_fk_to_unknown_table_is_skipped(self):
        models = {
            "splent_feature_blog": [
                _model(
                    "Post",
                    attributes=[_attr("ghost_id", type_="int")],
                    fks=[_fk("ghost_id", "ghost")],
                )
            ]
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert _relationship_lines(result) == []

    def test_tablename_override_resolves_fk(self):
        models = {
            "splent_feature_courses": [
                _model("Category", table="course_category"),
                _model(
                    "Page",
                    attributes=[_attr("category_id", type_="int")],
                    fks=[_fk("category_id", "course_category")],
                ),
            ]
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert _relationship_lines(result) == ['Category "1" -- "*" Page : category_id']

    def test_many_to_one_relationship_is_not_drawn_reversed(self):
        # Category declares both the FK and the relationship to Course; the
        # FK decides the direction, the relationship adds no reversed edge.
        models = {
            "splent_feature_courses": [
                _model("Course"),
                _model(
                    "Category",
                    table="course_category",
                    attributes=[_attr("course_id", type_="int")],
                    fks=[_fk("course_id", "course")],
                    relationships=[_rel("course", "Course")],
                ),
            ]
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert _relationship_lines(result) == ['Course "1" -- "*" Category : course_id']

    def test_fk_wins_over_the_other_side_relationship(self):
        models = {
            "splent_feature_blog": [
                _model("User", relationships=[_rel("posts", "Post")]),
                _model(
                    "Post",
                    attributes=[_attr("user_id", type_="int")],
                    fks=[_fk("user_id", "user")],
                ),
            ]
        }
        result = _generate_class_puml("myapp", models, _uvl())
        assert _relationship_lines(result) == ['User "1" -- "*" Post : user_id']

    def test_package_label_is_escaped(self):
        uvl = _uvl(features=[_feat('a"b', package="splent_feature_auth")])
        models = {"splent_feature_auth": [_model("User")]}
        result = _generate_class_puml('my"app', models, uvl)
        _assert_no_raw_directive_or_broken_quote(result)

    def test_uvl_short_name_used_for_package_label(self):
        uvl = _uvl(features=[_feat("auth", package="splent_feature_auth")])
        models = {"splent_feature_auth": [_model("User")]}
        result = _generate_class_puml("myapp", models, uvl)
        # The package block label should use the UVL short name "auth"
        assert '"auth"' in result

    def test_empty_models_still_valid(self):
        result = _generate_class_puml("myapp", {}, _uvl())
        assert "@startuml" in result
        assert "@enduml" in result
