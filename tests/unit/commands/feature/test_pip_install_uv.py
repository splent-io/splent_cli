"""feature:pip-install through uv: resolve from what is installed, apply the
product's overrides, install only what is missing."""

import pytest

from splent_cli.commands.feature import feature_pip_install as module


@pytest.fixture
def product(tmp_path, monkeypatch):
    (tmp_path / "shop" / "docker").mkdir(parents=True)
    monkeypatch.setattr(module.context, "require_app", lambda: "shop")
    monkeypatch.setattr(module.context, "workspace", lambda: tmp_path)
    monkeypatch.delenv("PIP_CONSTRAINT", raising=False)
    monkeypatch.delenv("PIP_USER", raising=False)
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    monkeypatch.delenv("PIP_EXTRA_INDEX_URL", raising=False)
    return tmp_path / "shop"


@pytest.fixture
def uv(monkeypatch):
    """Record uv's runs; compile answers with ``state.resolution``."""
    state = type(
        "Uv",
        (),
        {"runs": [], "seeded": None, "resolution": "", "fail": set(), "pip": []},
    )()

    def stream(cmd):
        state.runs.append(cmd)
        step = cmd[2]
        if step == "compile":
            state.constraints = [
                open(cmd[i + 1]).read()
                for i, arg in enumerate(cmd)
                if arg == "--constraints"
            ]
            out = cmd[cmd.index("-o") + 1]
            state.seeded = open(out).read()
            with open(out, "w") as fh:
                fh.write(state.resolution)
        if step == "install":
            state.installed = open(cmd[cmd.index("-r") + 1]).read()
        return step not in state.fail, ""

    monkeypatch.setattr(module, "_stream", stream)
    monkeypatch.setattr(
        module,
        "_installed_versions",
        lambda: {"flask": "3.1.2", "splent-framework": "1.31.0"},
    )
    monkeypatch.setattr(
        module, "_pip_install_many", lambda specs: state.pip.append(specs) or (True, "")
    )
    return state


def test_the_resolution_starts_from_what_is_installed(product, uv):
    uv.resolution = "flask==3.1.2\nsplent-feature-uvl==2.0.0\n"

    ok, _ = module._uv_install_many("uv", ["splent_feature_uvl==2.0.0"])

    assert ok
    assert "flask==3.1.2\n" in uv.seeded and "splent-framework==1.31.0\n" in uv.seeded
    assert uv.installed == "splent-feature-uvl==2.0.0\n"
    install = uv.runs[1]
    assert "--no-deps" in install and "--compile-bytecode" in install
    assert "--prefix" not in install


def test_the_product_overrides_and_pip_constraints_bind_it(
    product, uv, tmp_path, monkeypatch
):
    (product / "docker" / "requirements.overrides").write_text(
        "python-sat>=1.8.dev19\n"
    )
    lock = tmp_path / "constraints.txt"
    lock.write_text("flask==3.1.2\npython-sat==0.1.8.dev17\n")
    empty = tmp_path / "empty.txt"
    empty.write_text("")
    monkeypatch.setenv("PIP_CONSTRAINT", f"{lock} {empty}")
    uv.resolution = "python-sat==1.9.dev21\n"

    module._uv_install_many("uv", ["splent_feature_uvl==2.0.0"])

    compile_cmd = uv.runs[0]
    assert compile_cmd[compile_cmd.index("--overrides") + 1] == str(
        product / "docker" / "requirements.overrides"
    )
    assert compile_cmd.count("--constraints") == 1
    assert uv.constraints == ["flask==3.1.2\n"]


def test_without_overrides_the_constraints_go_as_they_are(
    product, uv, tmp_path, monkeypatch
):
    lock = tmp_path / "constraints.txt"
    lock.write_text("python-sat==0.1.8.dev17\n")
    monkeypatch.setenv("PIP_CONSTRAINT", str(lock))
    uv.resolution = "python-sat==0.1.8.dev17\n"

    module._uv_install_many("uv", ["splent_feature_uvl==2.0.0"])

    compile_cmd = uv.runs[0]
    assert compile_cmd[compile_cmd.index("--constraints") + 1] == str(lock)
    assert "--overrides" not in compile_cmd


def test_pip_user_installs_into_the_user_site(product, uv, monkeypatch, tmp_path):
    import site

    monkeypatch.setenv("PIP_USER", "1")
    monkeypatch.setattr(site, "getuserbase", lambda: str(tmp_path / "userbase"))
    uv.resolution = "splent-feature-uvl==2.0.0\n"

    module._uv_install_many("uv", ["splent_feature_uvl==2.0.0"])

    install = uv.runs[1]
    assert install[install.index("--prefix") + 1] == str(tmp_path / "userbase")


def test_nothing_missing_installs_nothing(product, uv):
    uv.resolution = "flask==3.1.2\n"

    ok, _ = module._uv_install_many("uv", ["flask"])

    assert ok and len(uv.runs) == 1


def test_a_git_requirement_is_always_installed(product, uv):
    line = "splent-feature-uvl @ git+https://git.example/splent_feature_uvl@" + "a" * 40
    uv.resolution = line + "\nflask==3.1.2\n"

    module._uv_install_many("uv", [line])

    assert uv.installed == line + "\n"


def test_pip_takes_over_when_uv_refuses(product, uv, monkeypatch):
    monkeypatch.setattr(module, "_uv_executable", lambda: "uv")
    uv.fail.add("compile")

    ok, _ = module._install_many(["splent_feature_uvl==2.0.0"])

    assert ok
    assert uv.pip == [["splent_feature_uvl==2.0.0"]]


def test_without_uv_pip_installs(product, uv, monkeypatch):
    monkeypatch.setattr(module, "_uv_executable", lambda: None)

    module._install_many(["splent_feature_uvl==2.0.0"])

    assert uv.runs == [] and uv.pip == [["splent_feature_uvl==2.0.0"]]


def test_pip_index_settings_reach_uv(product, uv, monkeypatch):
    monkeypatch.setenv("PIP_INDEX_URL", "https://mirror.example/simple")
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://extra.example/simple")
    uv.resolution = "x==1\n"

    module._uv_install_many("uv", ["x==1"])

    for cmd in uv.runs:
        assert cmd[cmd.index("--index-url") + 1] == "https://mirror.example/simple"
        assert cmd[cmd.index("--extra-index-url") + 1] == "https://extra.example/simple"


def test_a_framework_taken_along_is_said_with_what_asked_for_it(monkeypatch, capsys):
    move = module.core_moves.Move(
        "splent_framework", "1.18.2", "1.38.0", ["splent_feature_a 1.3.1 needs >=1.30"]
    )
    monkeypatch.setattr(module.core_moves, "moves", lambda before: [move])
    module._say_core_moved({"splent_framework": "1.18.2"})
    said = capsys.readouterr().out
    assert "splent_framework moved from 1.18.2 to 1.38.0." in said
    assert "splent_feature_a 1.3.1 needs >=1.30" in said
    assert "[tool.splent.runtime]" in said
