"""feature:test summary counts pytest runs, and says so."""

from types import SimpleNamespace
from unittest.mock import patch

from splent_cli.commands.feature import feature_test


def test_summary_names_what_it_counts(workspace, capsys):
    tests = workspace / "f" / "tests"
    for level in ("unit", "integration"):
        (tests / level).mkdir(parents=True)
        (tests / level / "test_x.py").write_text("def test_x():\n    pass\n")

    with (
        patch.object(feature_test, "_all_feature_src_dirs", return_value=[]),
        patch.object(
            feature_test, "run", return_value=SimpleNamespace(returncode=0)
        ) as run,
    ):
        feature_test._run_pytest(
            [("f", tests, workspace)], ("unit", "integration"), None, False
        )

    assert run.call_count == 2
    assert "Test runs (feature × level): 2 passed." in capsys.readouterr().out
