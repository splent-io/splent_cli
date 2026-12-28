"""Archetype detection reads the code the way a developer writes it.

Return annotations, routes registered with add_url_rule and seeders that
pass a variable to self.seed are real code, not scaffold stubs.
"""

from splent_cli.utils import archetype
from splent_cli.utils.archetype import (
    ROUTE_PATTERN,
    detect_archetype,
    has_real_functions,
    has_model_bound_init,
    seeders_are_stub,
)


def _write(src, name, text):
    (src / name).write_text(text, encoding="utf-8")


def test_detect_archetype_annotated_service(tmp_path):
    _write(
        tmp_path,
        "services.py",
        "class MailService:\n"
        "    def send(self, to: str) -> bool:\n"
        "        return True\n",
    )
    assert detect_archetype(str(tmp_path)) == "service"


def test_detect_archetype_multiline_signature_service(tmp_path):
    _write(
        tmp_path,
        "services.py",
        "class MailService:\n"
        "    def send(\n"
        "        self,\n"
        "        to,\n"
        "    ):\n"
        "        return to\n",
    )
    assert detect_archetype(str(tmp_path)) == "service"


def test_detect_archetype_stub_service_is_config(tmp_path):
    _write(
        tmp_path,
        "services.py",
        'class S:\n    def a(self) -> None:\n        """Doc."""\n        ...\n'
        "    def b(self):\n        pass\n",
    )
    assert detect_archetype(str(tmp_path)) == "config"


def test_route_pattern_covers_add_url_rule():
    assert ROUTE_PATTERN.search("state.app.add_url_rule('/x', view_func=f)")
    assert ROUTE_PATTERN.search("@bp.route('/x')")
    assert ROUTE_PATTERN.search('@admin.get("")')
    assert ROUTE_PATTERN.search("@admin.post('/x')")
    assert not ROUTE_PATTERN.search("def route(): pass")


def test_detect_archetype_uses_the_shared_route_pattern(tmp_path):
    _write(tmp_path, "routes.py", "def setup(app):\n    app.add_url_rule('/a')\n")
    assert detect_archetype(str(tmp_path)) == "light"
    assert archetype.ROUTE_PATTERN is ROUTE_PATTERN


def test_has_real_functions_ignores_dunders_and_trivial_bodies():
    assert not has_real_functions("")
    assert not has_real_functions(
        "class R:\n    def __init__(self):\n        super().__init__(M)\n"
    )
    assert has_real_functions("def f() -> list[int]:\n    return [1]\n")
    # Unparsable source is somebody's code, never a stub.
    assert has_real_functions("def f(:\n    return 1\n")


def test_repository_with_model_bound_init_is_real():
    assert has_model_bound_init(
        "class R(BaseRepository):\n"
        "    def __init__(self):\n"
        "        super().__init__(Event)\n"
    )
    assert not has_model_bound_init(
        "class R:\n    def __init__(self):\n        super().__init__()\n"
    )


def test_seeders_with_variable_not_stub():
    real = (
        "class S(BaseSeeder):\n"
        "    def run(self):\n"
        "        users = [User(email='a')]\n"
        "        self.seed(users)\n"
    )
    assert not seeders_are_stub(real)
    assert not seeders_are_stub(
        "class S:\n    def run(self):\n        self.seed(load())\n"
    )


def test_scaffold_seeder_is_stub():
    scaffold = (
        "class S(BaseSeeder):\n"
        "    def run(self):\n"
        "        data = [\n"
        "            # Create any Model object you want to make seed\n"
        "        ]\n"
        "\n"
        "        self.seed(data)\n"
    )
    assert seeders_are_stub(scaffold)
    assert seeders_are_stub("class S:\n    def run(self):\n        self.seed([])\n")


def test_seeder_that_appends_is_real():
    assert not seeders_are_stub(
        "class S:\n"
        "    def run(self):\n"
        "        data = []\n"
        "        data.append(X())\n"
        "        self.seed(data)\n"
    )


def test_has_module_code_skeleton_is_not_code():
    from splent_cli.utils.archetype import has_module_code

    assert not has_module_code("")
    assert not has_module_code(
        '"""Doc."""\n\nimport click\nfrom x import y\n\n'
        "cli_commands = []\nOPTIONS: dict = {}\nNOTHING = set()\n\n\n"
        "def later():\n    '''Soon.'''\n    pass\n"
    )


def test_has_module_code_sees_calls_classes_and_decorators():
    from splent_cli.utils.archetype import has_module_code

    assert has_module_code("replace_template_hook('a', f)\n")
    assert has_module_code("user_logged_in.connect(_on_login)\n")
    assert has_module_code("class F:\n    pass\n")
    assert has_module_code("@click.group()\ndef g():\n    pass\n")
    assert has_module_code("def f(app):\n    app.config['A'] = 1\n")
    assert has_module_code("PAGE_SIZE = 25\n")
    assert has_module_code("def broken(:\n")


def test_migrations_without_a_model_are_a_full_feature(tmp_path):
    """confirmemail dropped its scaffold model and kept the migrations that
    made and dropped its table: it was labelled light, an archetype with no
    migrations, which feature:clean reads as their being unneeded."""
    (tmp_path / "routes.py").write_text(
        "@bp.route('/confirm')\ndef confirm():\n    pass\n"
    )
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "0001_drop_scaffold.py").write_text("revision = '1'\n")
    assert detect_archetype(str(tmp_path)) == "full"


def test_an_empty_versions_directory_is_no_migration(tmp_path):
    (tmp_path / "routes.py").write_text("@bp.route('/x')\ndef x():\n    pass\n")
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / ".gitkeep").write_text("")
    assert detect_archetype(str(tmp_path)) == "light"
