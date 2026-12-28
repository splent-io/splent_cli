"""Rendering of product:diagram diagrams (PlantUML and rsvg-convert stubbed)."""

import os
import subprocess

import pytest

from splent_cli.commands.product import product_diagram as mod


class FakeTools:
    """Stand-in for subprocess.run that mimics plantuml and rsvg-convert.

    ``plantuml`` writes ``<name>.svg`` into the ``-o`` directory, like the
    real tool. ``fail`` maps a tool or a format (``"svg"``, ``"pdf"``,
    ``"png"``) to the failure to simulate: an exit code or ``"missing"``.
    """

    def __init__(self, fail=None):
        self.fail = fail or {}
        self.calls = []
        self.svg_dirs = []

    def _outcome(self, key, cmd):
        how = self.fail.get(key)
        if how == "missing":
            raise FileNotFoundError(cmd[0])
        if how is not None:
            return subprocess.CompletedProcess(cmd, how, "", f"{key} broke here")
        return None

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        tool = cmd[0]
        if tool == "plantuml":
            if "-version" in cmd:
                failed = self._outcome("plantuml", cmd)
                return failed or subprocess.CompletedProcess(cmd, 0, "PlantUML", "")
            failed = self._outcome("svg", cmd)
            if failed:
                return failed
            out_dir = cmd[cmd.index("-o") + 1]
            self.svg_dirs.append(out_dir)
            name = os.path.splitext(os.path.basename(cmd[-1]))[0]
            with open(os.path.join(out_dir, f"{name}.svg"), "w") as f:
                f.write("<svg>new</svg>")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if tool == "rsvg-convert":
            fmt = cmd[cmd.index("-f") + 1]
            failed = self._outcome(fmt, cmd)
            if failed:
                return failed
            out = cmd[cmd.index("-o") + 1]
            with open(out, "w") as f:
                f.write(fmt)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected command {cmd}")


@pytest.fixture
def puml(tmp_path):
    base = tmp_path / "out" / "app"
    base.parent.mkdir()
    path = tmp_path / "out" / "app.puml"
    path.write_text("@startuml\n@enduml\n")
    return str(path), str(base)


@pytest.fixture
def tools(monkeypatch):
    def install(fail=None):
        fake = FakeTools(fail)
        monkeypatch.setattr(subprocess, "run", fake)
        return fake

    return install


def _render(puml, pdf=False, png=False, svg=False):
    path, base = puml
    mod._render_exports(path, base, pdf, png, svg)


def test_plantuml_failure_exits_nonzero_and_shows_its_output(puml, tools, capsys):
    tools({"svg": 1})
    with pytest.raises(SystemExit) as exc:
        _render(puml, pdf=True)
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "PlantUML failed to render diagram" in out
    assert "svg broke here" in out
    assert not os.path.exists(puml[1] + ".pdf")


def test_plantuml_missing_exits_nonzero(puml, tools, capsys):
    tools({"plantuml": "missing"})
    with pytest.raises(SystemExit) as exc:
        _render(puml, svg=True)
    assert exc.value.code == 1
    assert "PlantUML not found" in capsys.readouterr().out


def test_plantuml_render_has_a_timeout(puml, monkeypatch):
    seen = []

    def fake(cmd, **kwargs):
        seen.append(kwargs.get("timeout"))
        return FakeTools()(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake)
    _render(puml, svg=True)
    assert seen and all(t for t in seen)


def test_plantuml_timeout_exits_nonzero(puml, monkeypatch, capsys):
    def fake(cmd, **kwargs):
        if "-tsvg" in cmd:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
        return FakeTools()(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake)
    with pytest.raises(SystemExit) as exc:
        _render(puml, svg=True)
    assert exc.value.code == 1
    assert "timed out" in capsys.readouterr().out


@pytest.mark.parametrize("fmt,label", [("pdf", "PDF"), ("png", "PNG")])
def test_rsvg_failure_is_reported_cleanly(puml, tools, capsys, fmt, label):
    tools({fmt: 1})
    with pytest.raises(SystemExit) as exc:
        _render(puml, pdf=fmt == "pdf", png=fmt == "png")
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert f"Could not export {label}" in out
    assert f"{fmt} broke here" in out


@pytest.mark.parametrize("fmt,label", [("pdf", "PDF"), ("png", "PNG")])
def test_rsvg_missing_exits_nonzero(puml, tools, capsys, fmt, label):
    tools({fmt: "missing"})
    with pytest.raises(SystemExit) as exc:
        _render(puml, pdf=fmt == "pdf", png=fmt == "png")
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert f"Could not export {label}" in out
    assert "rsvg-convert" in out


def test_png_is_still_attempted_after_a_pdf_failure(puml, tools):
    fake = tools({"pdf": 1})
    with pytest.raises(SystemExit):
        _render(puml, pdf=True, png=True)
    assert os.path.isfile(puml[1] + ".png")
    assert any("png" in call for call in fake.calls)


def test_pdf_only_keeps_an_existing_svg(puml, tools):
    path, base = puml
    with open(base + ".svg", "w") as f:
        f.write("<svg>mine</svg>")
    fake = tools()
    _render(puml, pdf=True)
    assert open(base + ".svg").read() == "<svg>mine</svg>"
    assert open(base + ".pdf").read() == "pdf"
    # The intermediate SVG lived in a temporary directory that is gone now.
    assert fake.svg_dirs and not os.path.exists(fake.svg_dirs[0])


def test_svg_requested_is_written_next_to_the_puml(puml, tools):
    path, base = puml
    tools()
    _render(puml, svg=True, png=True)
    assert open(base + ".svg").read() == "<svg>new</svg>"
    assert os.path.isfile(base + ".png")
