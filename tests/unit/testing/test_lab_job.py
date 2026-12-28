"""What the lab runs inside its container."""

import json
import subprocess
import sys

import pytest

from splent_cli.testing import lab_job


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(lab_job, "WORKSPACE", tmp_path)
    monkeypatch.setattr(lab_job, "RESULT", tmp_path / "result.json")
    monkeypatch.setattr(lab_job, "OUTCOMES", tmp_path / "outcomes")
    monkeypatch.setattr(lab_job, "SHARED", tmp_path / "shared")
    return lab_job.Job({"product": "shop"})


def test_a_failed_command_ends_the_run_with_its_reason(job, tmp_path):
    fail = "print('starting'); print('❌ auth requires redis'); print(); exit(1)"
    with pytest.raises(lab_job.Failed):
        job.step("validate", [sys.executable, "-c", fail])
    [step] = json.loads((tmp_path / "result.json").read_text())["steps"]
    assert (step["name"], step["ok"]) == ("validate", False)
    assert step["why"] == "auth requires redis"


@pytest.mark.parametrize(
    "lines, said",
    [
        (["one\n", "ERROR: no such thing\n", "bye\n"], "ERROR: no such thing"),
        (["\x1b[31mit broke\x1b[0m\n", "\n"], "it broke"),
        ([], "it printed nothing"),
        (["❌ a imports b\n", "✅ fine\n", "❌ Validation failed.\n"], "a imports b"),
        (["  ❌ a\n", "❌ b\n", "❌ Validation failed.\n"], "a (and 1 more)"),
    ],
)
def test_why(lines, said):
    assert lab_job.why(lines) == said


def _product(tmp_path, features):
    product = tmp_path / "shop"
    product.mkdir()
    listed = "".join(f'  "{f}",\n' for f in features)
    (product / "pyproject.toml").write_text(
        f"# kept\n[tool.splent]\nfeatures = [\n{listed}]\n"
    )
    return product / "pyproject.toml"


def test_only_the_pin_of_the_feature_moves(job, tmp_path):
    path = _product(
        tmp_path, ["splent_io/splent_feature_a@v1", "x/splent_feature_b@v1"]
    )
    job.spec["replace"] = {"splent_feature_a": "splent-io/splent_feature_a@v2"}
    job._published_product()
    text = path.read_text()
    assert "splent-io/splent_feature_a@v2" in text
    assert "x/splent_feature_b@v1" in text
    assert "# kept" in text


def test_a_product_without_the_feature_says_so(job, tmp_path):
    _product(tmp_path, ["splent_io/splent_feature_a@v1"])
    job.spec["replace"] = {"splent_feature_z": "splent-io/splent_feature_z@v2"}
    with pytest.raises(lab_job.Failed, match="does not declare splent_feature_z"):
        job._published_product()


def test_a_working_copy_is_not_looked_for_on_pypi(job, tmp_path, monkeypatch):
    path = _product(tmp_path, ["splent_io/splent_feature_a@v1", "o/splent_feature_b"])
    before = path.read_text()
    job.spec["working"] = ["splent_feature_b"]
    seen = []

    def run(cmd, **_):
        seen.append((cmd, path.read_text()))
        return 0, []

    monkeypatch.setattr(job, "run", run)
    job._install()
    (install, during), (editable, _) = seen
    assert install[1] == "feature:pip-install"
    assert "splent_feature_b" not in during
    assert editable[-1].endswith("splent_feature_b")
    assert path.read_text() == before


def test_a_published_product_runs_on_what_it_pins(job, tmp_path):
    path = _product(tmp_path, ["x/splent_feature_a@v1"])
    pins = '[tool.splent.runtime]\nsplent_framework = "1.20.0"\nsplent_cli = ">=1.4"\n'
    path.write_text(path.read_text() + pins)
    [command] = job._runtime()
    assert command[-2:] == ["splent_framework[dev]==1.20.0", "splent_cli>=1.4"]
    job.spec["line"] = {"uvl": ""}
    assert job._runtime() == []


@pytest.mark.parametrize(
    "text, options",
    [("--jobs --no-ui-audit", ["--no-ui-audit", "-j", "2"]), ("--unit", [])],
)
def test_an_old_cli_gets_only_the_options_it_has(job, monkeypatch, text, options):
    monkeypatch.setattr(job, "run", lambda cmd, **_: (0, [text]))
    assert job._known(["-j", "2"]) == options


def test_releases_are_shared_between_containers(job, tmp_path):
    release = tmp_path / ".splent_cache/features/splent_io/splent_feature_a@v1"
    release.mkdir(parents=True)
    (release / "x").write_text("one")
    lab_job._share_out()
    (release / "x").write_text("two")
    lab_job._share_out()
    shared = tmp_path / "shared/splent_io/splent_feature_a@v1/x"
    assert shared.read_text() == "one"
    assert [p.name for p in shared.parent.parent.iterdir()] == [release.name]


def test_a_product_takes_the_name_of_its_package(job, tmp_path, monkeypatch):
    """The marketplace lists uvlhub, whose package is uvlhub_splent."""
    monkeypatch.setenv("SPLENT_APP", "shop")
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "pyproject.toml").write_text(
        '[project]\nname = "shop_app"\n[tool.splent]\n'
        'features = ["splent_io/splent_feature_a@v1"]\n'
    )
    job.spec["replace"] = {"splent_feature_a": "splent_io/splent_feature_a@v2"}
    job._published_product()
    assert job.name == "shop_app" == lab_job.os.environ["SPLENT_APP"]
    assert "splent_feature_a@v2" in (tmp_path / "shop_app/pyproject.toml").read_text()
    # The next phase runs in another process, and reads it from the result.
    job.save()
    saved = json.loads((tmp_path / "result.json").read_text())
    assert saved["product"] == "shop_app"


def test_a_product_sees_only_the_releases_it_declares(job, tmp_path):
    """An old CLI takes the newest release in the cache, so another
    product's would be tested in place of the one this one pins."""
    for name in ("splent_feature_a@v1", "splent_feature_a@v2", "splent_feature_b@v1"):
        (tmp_path / "shared/splent_io" / name).mkdir(parents=True)
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop/pyproject.toml").write_text(
        "[tool.splent]\n"
        'features = ["splent_io/splent_feature_a@v1"]\n'
        'features_dev = ["splent_io/splent_feature_c@v3"]\n'
    )
    lab_job._share_in(job._pins())
    cache = tmp_path / ".splent_cache/features/splent_io"
    assert [p.name for p in cache.iterdir()] == ["splent_feature_a@v1"]


def test_the_plugin_and_the_job_agree_on_every_kind_of_outcome(tmp_path, monkeypatch):
    """A real pytest run, read back as the lab reads it."""
    root = tmp_path / "src" / "splent_io" / "splent_feature_a" / "tests"
    (root / "unit").mkdir(parents=True)
    (root / "functional").mkdir()
    (root / "unit" / "test_ones.py").write_text(
        "import pytest\n"
        "def test_ok(): pass\n"
        "def test_no(): assert 1 == 2, 'one is not two'\n"
        "@pytest.mark.skip\ndef test_later(): pass\n"
        "@pytest.fixture\ndef torn():\n    yield\n    raise RuntimeError('torn')\n"
        "def test_torn(torn): pass\n"
    )
    (root / "functional" / "test_import.py").write_text("import nothing_like_this\n")
    outcomes = tmp_path / "outcomes"
    subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-q", "--rootdir=."),
            *("-p", "splent_cli.testing.outcome_plugin"),
            *(str(root / "unit"), str(root / "functional")),
            "--continue-on-collection-errors",
        ],
        cwd=tmp_path / "src",
        env={**__import__("os").environ, "SPLENT_TEST_OUTCOMES_DIR": str(outcomes)},
        capture_output=True,
    )
    monkeypatch.setattr(lab_job, "OUTCOMES", outcomes)
    found = {(t["level"], t["test"]): t for t in lab_job._outcomes()}
    assert {t["feature"] for t in found.values()} == {"a"}
    assert {k: t["outcome"] for k, t in found.items()} == {
        ("unit", "test_ones.py::test_ok"): "passed",
        ("unit", "test_ones.py::test_no"): "failed",
        ("unit", "test_ones.py::test_later"): "skipped",
        ("unit", "test_ones.py::test_torn"): "failed",
        ("functional", "test_import.py"): "failed",
    }
    assert "one is not two" in found["unit", "test_ones.py::test_no"]["why"]
    assert "nothing_like_this" in found["functional", "test_import.py"]["why"]


@pytest.mark.parametrize("pinned", [True, False])
def test_a_framework_the_features_change_is_recorded(
    job, tmp_path, monkeypatch, pinned
):
    """Counted from what the product pins, once that is installed."""
    from splent_cli.utils import core_moves

    path = _product(tmp_path, ["x/splent_feature_a@v1"])
    if pinned:
        pins = '[tool.splent.runtime]\nsplent_framework = "1.18.2"\n'
        path.write_text(path.read_text() + pins)
    now = {"splent_framework": "1.38.0"}

    def run(cmd, **_):
        now["splent_framework"] = "1.18.2" if cmd[0] == "uv" else "1.39.0"
        return 0, []

    monkeypatch.setattr(job, "run", run)
    monkeypatch.setattr(core_moves, "installed", lambda: dict(now))
    monkeypatch.setattr(core_moves, "_refusing", lambda *_: ["a 1 needs >=1.39"])
    job._install()
    assert job.extra["moved"] == (
        [
            {
                "package": "splent_framework",
                "before": "1.18.2",
                "after": "1.39.0",
                "because": ["a 1 needs >=1.39"],
            }
        ]
        if pinned
        else []
    )
