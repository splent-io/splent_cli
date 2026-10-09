"""A small world for feature:upgrade tests: a PyPI index, pip, the forge.

``FakeIndex`` is what PyPI serves. ``pypi_releases`` reads it, and ``pip``
stands in for ``python -m pip install --dry-run --report``: it picks, for
every requirement it is given, the newest version of the index that satisfies
it, and writes the report pip would write. A version listed in
``incompatible`` is never picked, which is how pip backtracks when a version
does not install with the rest. ``conflict`` makes pip fail with that text.

Feature versions live in the workspace cache, so nothing is cloned, and their
migrations are real files the command reads.
"""

import json
import subprocess
from types import SimpleNamespace

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from splent_cli.commands.feature import feature_upgrade as module
from splent_cli.utils import upgrade_plan


class FakeIndex:
    def __init__(self, versions: dict[str, list[str]]):
        self.versions = versions
        self.incompatible: set[tuple[str, str]] = set()
        self.conflict: str | None = None
        self.asked: list[list[str]] = []

    def releases(self, dist: str):
        return self.versions.get(dist) or None

    def pip(self, cmd, **kwargs):
        report_at = cmd.index("--report")
        requirements = cmd[report_at + 2 :]
        self.asked.append(requirements)
        if self.conflict:
            return subprocess.CompletedProcess(cmd, 1, "", self.conflict)
        install = []
        for line in requirements:
            req = Requirement(line)
            options = [
                v
                for v in self.versions.get(req.name, [])
                if req.specifier.contains(v, prereleases=True)
                and (req.name, v) not in self.incompatible
            ]
            if not options:
                return subprocess.CompletedProcess(
                    cmd, 1, "", f"ERROR: No matching distribution found for {line}"
                )
            best = max(options, key=Version)
            install.append(
                {
                    "metadata": {"name": req.name, "version": best},
                    "download_info": {
                        "url": f"https://files.example/{req.name}-{best}.whl"
                    },
                    "requested": True,
                }
            )
        with open(cmd[report_at + 1], "w") as f:
            json.dump({"version": "1", "install": install}, f)
        return subprocess.CompletedProcess(cmd, 0, "", "")


def script(revision: str, down: str | None = None, doc: str = "A change") -> str:
    return (
        f'"""{doc}"""\n'
        f'revision = "{revision}"\n'
        f"down_revision = {repr(down) if down else 'None'}\n"
    )


def version_dir(workspace, name: str, tag: str, scripts: dict[str, str] | None = None):
    """A cached version of *name* with its package and migration scripts."""
    root = workspace / ".splent_cache" / "features" / "splent_io" / f"{name}@{tag}"
    package = root / "src" / "splent_io" / name
    package.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{tag.lstrip("v")}"\n'
    )
    if scripts:
        versions = package / "migrations" / "versions"
        versions.mkdir(parents=True, exist_ok=True)
        for filename, body in scripts.items():
            (versions / filename).write_text(body)
    return root


def editable_dir(workspace, name: str, scripts: dict[str, str] | None = None):
    """The editable copy of *name* at the workspace root."""
    root = workspace / name
    package = root / "src" / "splent_io" / name
    package.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    if scripts:
        versions = package / "migrations" / "versions"
        versions.mkdir(parents=True, exist_ok=True)
        for filename, body in scripts.items():
            (versions / filename).write_text(body)
    return root


def install(monkeypatch, workspace, versions: dict[str, list[str]]):
    """Wire the fakes in and return what the tests look at."""
    index = FakeIndex(
        {
            "splent_framework": ["1.16.1"],
            "splent_cli": ["1.27.0", "1.27.1"],
            **versions,
        }
    )
    forge_tags: dict[str, str | None] = {}

    def latest(org, repo, token):
        if repo in forge_tags:
            return forge_tags[repo]
        known = index.versions.get(repo)
        return f"v{max(known, key=Version)}" if known else None

    validated: list[bool] = []
    world = SimpleNamespace(
        ws=workspace,
        index=index,
        forge=forge_tags,
        validated=validated,
        validation_result=True,
    )

    def validate():
        validated.append(True)
        return world.validation_result

    monkeypatch.setattr(module, "_latest_remote_version", latest)
    monkeypatch.setattr(upgrade_plan, "pypi_releases", index.releases)
    monkeypatch.setattr(upgrade_plan, "run", index.pip)
    monkeypatch.setattr(module, "_validate_product", validate)
    monkeypatch.setattr(module.registry, "github_token", lambda: "token")

    def no_network(url):
        raise AssertionError(f"tried to download {url}")

    monkeypatch.setattr(upgrade_plan, "download", no_network)
    monkeypatch.setattr(
        upgrade_plan,
        "pypi_file_url",
        lambda dist,
        version: f"https://files.example/{canonicalize_name(dist)}-{version}.whl",
    )
    return world


def git(root, *args) -> str:
    """Run git in *root* with a throwaway identity and no signing."""
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            "-c",
            "init.defaultBranch=main",
            *args,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def git_checkout(root, tag: str | None = None, *, ahead: int = 0, dirty=False):
    """Make *root* a git checkout, tagged *tag*, *ahead* commits past it.

    *dirty* leaves a change to a tracked file uncommitted.
    """
    git(root, "init", "-q")
    (root / "README.md").write_text("released\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "release")
    if tag:
        git(root, "tag", tag)
    for n in range(ahead):
        (root / f"work{n}.txt").write_text(f"{n}\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", f"work {n}")
    if dirty:
        (root / "README.md").write_text("changed\n")
    return root
