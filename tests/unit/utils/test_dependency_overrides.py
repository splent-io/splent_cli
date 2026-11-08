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
