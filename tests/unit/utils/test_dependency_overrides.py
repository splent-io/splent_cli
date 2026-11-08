"""What a product overrides: its own entries and those of its features."""

import click
import pytest

from splent_cli.utils import dependency_overrides as overrides


def _pyproject(path, entries):
    path.mkdir(parents=True, exist_ok=True)
    body = ", ".join(f'"{e}"' for e in entries)
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "x"\n\n[tool.uv]\noverride-dependencies = [{body}]\n'
    )
    return path


def test_features_are_merged_one_per_package():
    merged = overrides.merge_overrides(
        [],
        [
            ("uvl", ["python-sat>=1.8.dev19"]),
            ("factlabel", ["python-sat>=1.8.dev19", "antlr4-python3-runtime==4.13.1"]),
        ],
    )
    assert merged == ["antlr4-python3-runtime==4.13.1", "python-sat>=1.8.dev19"]


def test_the_product_wins_over_its_features():
    merged = overrides.merge_overrides(
        ["python_sat==1.9.dev21"], [("uvl", ["python-sat>=1.8.dev19"])]
    )
    assert merged == ["python_sat==1.9.dev21"]


def test_two_features_that_disagree_are_refused():
    with pytest.raises(click.ClickException) as raised:
        overrides.merge_overrides(
            [], [("uvl", ["python-sat>=1.8"]), ("factlabel", ["python-sat>=1.9"])]
        )
    assert "uvl" in raised.value.message and "factlabel" in raised.value.message


def test_an_invalid_entry_names_itself():
    with pytest.raises(click.ClickException) as raised:
        overrides.merge_overrides(["not a requirement!"], [])
    assert "not a requirement!" in raised.value.message


def test_a_pyproject_without_overrides_declares_none(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n')
    assert overrides.declared_overrides(str(tmp_path / "pyproject.toml")) == []
    assert overrides.declared_overrides(str(tmp_path / "missing.toml")) == []


def test_the_file_is_written_only_on_change_and_removed_when_empty(tmp_path):
    product = tmp_path / "shop"
    assert overrides.write_overrides(str(product), ["python-sat>=1.8.dev19"]) is True
    path = product / "docker" / overrides.OVERRIDES_FILE
    assert path.read_text() == "python-sat>=1.8.dev19\n"
    assert overrides.write_overrides(str(product), ["python-sat>=1.8.dev19"]) is False
    assert overrides.write_overrides(str(product), []) is True
    assert not path.exists()
    assert overrides.write_overrides(str(product), []) is False


def test_main_reads_the_checkouts_it_is_given(tmp_path, capsys):
    product = _pyproject(tmp_path / "shop", [])
    uvl = _pyproject(
        tmp_path / "features" / "splent_feature_uvl", ["python-sat>=1.8.dev19"]
    )

    assert overrides.main([str(product), str(uvl)]) == 0
    assert capsys.readouterr().out == "python-sat>=1.8.dev19\n"


def test_main_reports_a_conflict(tmp_path, capsys):
    product = _pyproject(tmp_path / "shop", [])
    one = _pyproject(tmp_path / "a", ["python-sat>=1.8"])
    two = _pyproject(tmp_path / "b", ["python-sat>=1.9"])

    assert overrides.main([str(product), str(one), str(two)]) == 1
    assert "python-sat" in capsys.readouterr().err


def test_an_overridden_package_leaves_the_constraints():
    lock = "# pinned\nflask==3.1.2\npython_sat==0.1.8.dev17  # old\n-e ./x\n"
    assert (
        overrides.without_overridden(lock, ["python-sat>=1.8.dev19"])
        == "# pinned\nflask==3.1.2\n-e ./x\n"
    )


def test_the_overrides_file_is_read_back(tmp_path):
    path = tmp_path / "requirements.overrides"
    path.write_text("# comment\npython-sat>=1.8.dev19\n\n")
    assert overrides.read_overrides(str(path)) == ["python-sat>=1.8.dev19"]
    assert overrides.read_overrides(str(tmp_path / "missing")) == []


def test_without_overrides_the_container_runs_pip_as_it_was():
    cmd, stdin = overrides.container_install(
        "cid", ["pip", "install", "-e", "/workspace/x"], "/workspace/x", []
    )
    assert cmd == ["docker", "exec", "cid", "pip", "install", "-e", "/workspace/x"]
    assert stdin is None


def test_with_overrides_the_container_gets_them_on_stdin():
    cmd, stdin = overrides.container_install(
        "cid", ["pip", "install", "-e", "/w/x"], "/w/x", ["python-sat>=1.8.dev19"]
    )
    assert cmd[:4] == ["docker", "exec", "-i", "cid"]
    assert cmd[-5:] == ["/w/x", "pip", "install", "-e", "/w/x"]
    assert stdin == "python-sat>=1.8.dev19\n"


def _fake_tools(tmp_path, uv_exit):
    import os

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "log"
    for tool, code in (("uv", uv_exit), ("pip", 0)):
        script = bin_dir / tool
        script.write_text(
            "#!/bin/sh\n"
            f'echo "{tool} $*" >> {log}\n'
            'for a; do [ -f "$a" ] && cat "$a" >> ' + str(log) + "; done\n"
            f"exit {code}\n"
        )
        script.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}, log


@pytest.mark.parametrize("uv_exit", [0, 1])
def test_the_container_script_prefers_uv_and_falls_back_to_pip(tmp_path, uv_exit):
    import subprocess

    env, log = _fake_tools(tmp_path, uv_exit)
    cmd, stdin = overrides.container_install(
        "cid", ["pip", "install", "-e", "/w/x"], "/w/x", ["python-sat>=1.8.dev19"]
    )
    result = subprocess.run(
        cmd[4:], input=stdin, text=True, env=env, capture_output=True
    )

    assert result.returncode == 0
    lines = log.read_text().splitlines()
    assert lines[0].startswith("uv pip install --system -q --overrides ")
    assert lines[1] == "python-sat>=1.8.dev19"
    if uv_exit:
        assert lines[-1] == "pip install -e /w/x"
    else:
        assert not any(line.startswith("pip ") for line in lines)


def test_locally_uv_installs_with_the_overrides(monkeypatch):
    import shutil
    import subprocess

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/uv")
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        if "--overrides" in cmd:
            assert open(cmd[cmd.index("--overrides") + 1]).read() == "a>=1\n"
        return subprocess.CompletedProcess(cmd, 0, "", "")

    overrides.local_install(["python", "-m", "pip"], "/w/x", ["a>=1"], run=run)

    assert len(seen) == 1 and seen[0][:3] == ["/usr/bin/uv", "pip", "install"]
    assert seen[0][-2:] == ["-e", "/w/x"]


def test_locally_without_overrides_pip_installs(monkeypatch):
    import subprocess

    seen = []
    overrides.local_install(
        ["python", "-m", "pip"],
        "/w/x",
        [],
        run=lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0),
    )
    assert seen == [["python", "-m", "pip"]]


def test_the_overrides_of_an_env_come_from_its_features(tmp_path):
    workspace = tmp_path
    (workspace / "shop").mkdir()
    (workspace / "shop" / "pyproject.toml").write_text(
        '[project]\nname = "shop"\n\n[tool.splent]\nfeatures = []\n'
        'features_dev = ["splent_io/splent_feature_uvl"]\n'
    )
    _pyproject(workspace / "splent_feature_uvl", ["python-sat>=1.8.dev19"])

    assert overrides.overrides_for_env(str(workspace), "shop", "dev") == [
        "python-sat>=1.8.dev19"
    ]
    assert overrides.overrides_for_env(str(workspace), "shop", "prod") == []


def test_the_cli_overrides_are_those_of_its_pyproject():
    from pathlib import Path

    pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
    assert list(overrides.CLI_OVERRIDES) == overrides.declared_overrides(str(pyproject))
