"""feature:release --dry-run: rehearse a release without changing anything.

A dry run goes through every step a real release takes before its first
irreversible one, and then stops:

  * the version, read and bumped exactly as the wizard does it, never written
  * the git state the release commit, tag and push would start from
  * the channel gate, with the same read-only calls the real gate makes
    (who the forge token belongs to, whether the repository accepts a push,
    whether PyPI accepts the credentials and the name, the new-project budget)
  * the lint and tests gate
  * the contract and the package, both produced in a temporary copy of the
    feature, so the artifacts built are the ones a real run would upload

It then prints what a real run would do, step by step, and which of those
steps would be refused today. It never writes to the feature directory, never
runs a git command that changes anything, and never pushes, tags or uploads.
Where the real pipeline stops at the first refusal, the rehearsal records it
and carries on, so one run lists everything that stands in the way.
"""

from __future__ import annotations

import dataclasses
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

import click

from splent_cli.services import registry, release, release_gate, remote
from splent_cli.utils.git import git
from splent_cli.utils.cache_utils import cache_dir


# What a copy of the feature leaves behind: version control, previous builds
# and caches. None of it is part of what `python -m build` packages.
_COPY_IGNORE = shutil.ignore_patterns(
    ".git",
    "dist",
    "build",
    "*.egg-info",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
)


@dataclasses.dataclass
class Rehearsal:
    """What the dry run found. ``blockers`` is what a real run would stop on."""

    blockers: list[str] = dataclasses.field(default_factory=list)
    plan: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    artifacts: list[str] = dataclasses.field(default_factory=list)

    def block(self, reason: str) -> None:
        self.blockers.append(reason)

    def step(self, label: str, text: str) -> None:
        self.plan.append((label, text))


def _line(label: str, text: str, **style) -> None:
    click.secho(f"  {label:<9}{text}", **style)


def _hint(text: str) -> None:
    click.secho(f"           {text}", fg="bright_black")


def _git(path: str, *args: str) -> subprocess.CompletedProcess:
    # --no-optional-locks: a plain `git status` refreshes .git/index, which is
    # a write. A rehearsal only reads.
    return git(path, "--no-optional-locks", *args)


# ── Git ───────────────────────────────────────────────────────────────


@dataclasses.dataclass
class GitState:
    is_repo: bool = False
    origin: str | None = None
    repo: str | None = None
    dirty: list[str] = dataclasses.field(default_factory=list)
    tag_here: bool = False
    tag_elsewhere: bool = False


def read_git_state(path: str, tag: str) -> GitState:
    """Where the release commit, tag and push would start from. Read only."""
    state = GitState()
    top = _git(path, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or os.path.realpath(top.stdout.strip()) != os.path.realpath(
        path
    ):
        return state
    state.is_repo = True

    origin = _git(path, "config", "--get", "remote.origin.url")
    if origin.returncode == 0 and origin.stdout.strip():
        state.origin = origin.stdout.strip()
        repository = remote.from_url(state.origin)
        if repository is not None:
            state.repo = repository.path

    status = _git(path, "status", "--porcelain")
    state.dirty = [line for line in status.stdout.splitlines() if line.strip()]

    if release.local_tag_exists(path, tag):
        if release.head_is_at_tag(path, tag):
            state.tag_here = True
        else:
            state.tag_elsewhere = True
    return state


def _check_git(r: Rehearsal, state: GitState, tag: str, fallback_repo: str) -> None:
    if not state.is_repo:
        _line("git", "not a git repository of its own", fg="red")
        _hint(
            "A release commits the version bump, tags it and pushes both. "
            "Initialise it with git init, commit, and add the forge repository "
            "as origin."
        )
        r.block("the feature is not a git repository")
        return
    if not state.origin:
        _line("git", "no 'origin' remote", fg="red")
        _hint(
            "The release pushes main and the tag to origin. Add it with: "
            f"git remote add origin {remote.lookup(fallback_repo).ssh_url}"
        )
        r.block("the repository has no 'origin' remote")
    elif not state.repo:
        _line("git", f"origin is not a forge repository URL: {state.origin}", fg="red")
        r.block("origin does not name an org/repo on a forge")
    else:
        _line("git", f"origin is {state.repo}", fg="green")

    if state.dirty:
        _line(
            "git",
            f"{len(state.dirty)} uncommitted change(s), the release commit would "
            "include them all",
            fg="yellow",
        )
        for entry in state.dirty[:10]:
            _hint(entry)
        if len(state.dirty) > 10:
            _hint(f"... and {len(state.dirty) - 10} more")
    else:
        _line("git", "working tree clean", fg="green")

    if state.tag_elsewhere:
        _line("git", f"{tag} already exists locally on another commit", fg="red")
        _hint("A real run refuses to reuse it. Release a new version instead.")
        r.block(f"{tag} already exists locally and points at another commit")
    elif state.tag_here:
        _line("git", f"{tag} already exists locally at HEAD, it would be kept")


# ── Channels ──────────────────────────────────────────────────────────


def _check_channels(
    r: Rehearsal, *, repo: str, package: str, version: str, channels
) -> release_gate.GateReport:
    """The real gate, plus what can still be said when a credential is missing."""
    report = release_gate.run_gate(
        repo=repo, package=package, version=version, channels=channels, deep=True
    )
    release_gate.render(report, header=False)

    if report.unfinished and not report.unfinished_allowed:
        r.block(
            f"the previous release never finished ({report.unfinished.description})"
        )
    for st in report.blocked:
        r.block(f"{st.label}: {st.summary.removeprefix('blocked, ')}")

    fst = report.forge
    repository = remote.lookup(repo) if "/" in repo else None
    if fst is not None and fst.blocked and repository and not repository.credential:
        # No token, so the gate could not ask anything. Whether the repository
        # exists is still public knowledge on a forge that serves it.
        try:
            exists = repository.exists(anonymous=True)
        except registry.RegistryError:
            exists = None
        if exists is True:
            _hint(f"{repo} exists on {repository.host} and can be read anonymously.")
        elif exists is False:
            _hint(
                f"{repo} is not on {repository.host}, or not visible without a token. "
                "A real release needs it to exist and your token to push to it."
            )

    pst = report.pypi
    if pst is not None and pst.blocked and not all(release_gate.pypi_credentials()):
        # Without credentials the gate stops before asking about the name, and
        # the name is the part a reader most needs to know about.
        try:
            taken = registry.pypi_project_exists(package)
        except registry.RegistryError as e:
            _hint(f"PyPI would not say whether {package} exists ({e}).")
        else:
            if taken:
                _hint(
                    f"{package} already exists on PyPI. Only its owners can upload "
                    "a new version. To publish your own, give it a name of your "
                    "own in [project].name."
                )
            else:
                _hint(
                    f"{package} is free on PyPI. A first upload would create the "
                    "project, permanently, under the account that uploads it."
                )
    if pst is not None and (
        pst.new_project or (pst.blocked and not pst.project_exists)
    ):
        from splent_cli.services import pypi_quota

        quota = pypi_quota.check()
        if not quota.allowed:
            _hint(
                f"New-project budget: {quota.reason}. The next creation fits at "
                f"{pypi_quota.format_at(time.time() + quota.wait)}."
            )
    return report


# ── Lint and tests ────────────────────────────────────────────────────


def _check_lint_and_tests(
    r: Rehearsal, name: str, path: str, *, neutral: bool = False
) -> None:
    """The real gate's lint and tests, both run even when the first one fails."""
    click.echo()
    click.secho("  Pre-release checks (lint + tests)", bold=True)
    # Left to themselves, ruff writes a .ruff_cache, pytest a .pytest_cache
    # and Python the bytecode of every module the tests import, all of it in
    # the feature directory. A rehearsal writes nothing there.
    quiet_env = {
        "RUFF_NO_CACHE": "true",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_ADDOPTS": (
            os.environ.get("PYTEST_ADDOPTS", "") + " -p no:cacheprovider"
        ).strip(),
    }
    previous = {k: os.environ.get(k) for k in quiet_env}
    os.environ.update(quiet_env)
    try:
        click.echo("  checks   ruff (lint + format)...")
        if release._lint_path(path):
            click.secho("  checks   lint OK", fg="green")
        else:
            click.secho(
                "  checks   lint FAILED, a real run would stop here "
                "(try `splent lint --fix`)",
                fg="red",
            )
            r.block("lint failed")
        click.echo("  checks   tests...")
        if release._test_entity("feature", name, path, neutral=neutral):
            click.secho("  checks   tests OK", fg="green")
        else:
            click.secho("  checks   tests FAILED, a real run would stop here", fg="red")
            r.block("tests failed")
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ── Frontend bundle ───────────────────────────────────────────────────


def _check_bundle(
    r: Rehearsal,
    *,
    feature_path: str,
    namespace: str,
    feature_name: str,
    workspace: str,
    product: str | None,
) -> bool:
    """Whether the real run builds a bundle, and whether it can.

    A feature with assets/js/webpack.config.js has its bundle built in
    production mode, in the product's web container, and carried by the
    release commit, and the release stops when it cannot be built. The
    rehearsal builds nothing (the build rewrites assets/dist); it looks for
    the container webpack would run in.

    A feature with frontend/ builds in the SPLENT toolchain instead, and
    needs no product. Here the rehearsal only makes sure the toolchain is
    there; the build and its gates run in the copy (:func:`_build_in_copy`),
    which nothing serves.
    """
    from splent_cli.commands.feature.feature_compile import webpack_container
    from splent_cli.services import context, frontend
    from splent_cli.utils.feature_utils import normalize_namespace

    if frontend.declares(feature_path):
        click.echo()
        click.secho("  Frontend bundle (frontend/, SPLENT toolchain)", bold=True)
        try:
            image = frontend.ensure_toolchain(
                echo=lambda text: _line("bundle", text.strip())
            )
        except click.ClickException as e:
            _line("bundle", f"cannot be built: {e.format_message()}", fg="red")
            r.block("the frontend bundle cannot be built, and the release ships it")
            return True
        _line(
            "bundle",
            f"the toolchain {image} is here; the bundle and its gates are "
            "rehearsed in the copy below",
            fg="green",
        )
        return True

    config = os.path.join(
        feature_path,
        "src",
        normalize_namespace(namespace),
        feature_name,
        "assets",
        "js",
        "webpack.config.js",
    )
    if not os.path.isfile(config):
        return False
    click.echo()
    click.secho("  Frontend bundle (assets/dist)", bold=True)
    if not product:
        _line("bundle", "no product is selected to build it in", fg="red")
        r.block("no product is selected, and webpack runs in its web container")
        return True
    try:
        webpack_container(product, context.resolve_env(), workspace)
    except click.ClickException as e:
        _line("bundle", f"cannot be built: {e.format_message()}", fg="red")
        r.block("the frontend bundle cannot be built, and the release ships it")
        return True
    _line(
        "bundle",
        f"webpack can build it in production mode, in the web container of {product}",
        fg="green",
    )
    return True


# ── Contract and package, built in a copy ─────────────────────────────


def _check_params(r: Rehearsal, feature_path: str, feature_name: str, tag: str) -> None:
    """What feature:release refuses about the parameters (P6): a change
    that breaks a product, released without the bump that says so."""
    from splent_cli.services import feature_model
    from splent_cli.utils.feature_params import release_compatibility

    problems = feature_model.problems(feature_path, feature_name)
    for problem in problems:
        _line("model", problem, fg="red")
    if problems:
        r.block(f"a line could not take {feature_model.FEATURE_MODEL}")
    elif os.path.isfile(os.path.join(feature_path, feature_model.FEATURE_MODEL)):
        _line("model", f"{feature_model.FEATURE_MODEL} stands by itself", fg="green")

    compat = release_compatibility(feature_path, feature_name)
    if compat.previous is None:
        _line("params", "no release tag to compare with", fg="bright_black")
        return
    if not compat.changes:
        _line("params", f"compatible with {compat.previous}", fg="green")
        return
    for change in compat.changes:
        _line("params", change, fg="red" if not compat.allows(tag) else "yellow")
    if compat.allows(tag):
        _line("params", f"{tag} bumps the version these changes need", fg="green")
    else:
        r.block(
            f"the parameters changed incompatibly since {compat.previous}, and "
            f"{tag} is not a {compat.required_bump()} bump"
        )


def _check_revision_ids(r: Rehearsal, feature_path: str, feature_name: str) -> None:
    """What feature:release refuses about the migrations: a revision id
    longer than alembic_version.version_num holds."""
    from splent_cli.commands.feature.feature_release import (
        REVISION_ID_MAX,
        revision_id_problems,
    )

    problems = revision_id_problems(feature_path, feature_name)
    if not problems:
        _line(
            "revision",
            f"every id fits in the {REVISION_ID_MAX} characters of version_num",
            fg="green",
        )
        return
    for problem in problems:
        _line("revision", problem, fg="red")
    r.block(
        f"a revision id is longer than the {REVISION_ID_MAX} characters "
        "alembic_version.version_num holds"
    )


def _check_images(feature_path: str) -> None:
    """The images the feature's compose files run by a tag or ``latest``.
    A warning, as in the real run, so it never blocks."""
    from splent_cli.utils import image_pins

    findings = image_pins.feature_findings(feature_path)
    if not findings:
        _line("images", "every image is pinned by digest, or none is run", fg="green")
        return
    for finding in findings:
        _line("images", finding, fg="yellow")
    _hint(
        "pin each one by version and digest (name:1.2.3@sha256:...); the release "
        "only warns"
    )


def _check_security(r: Rehearsal, feature_path: str, feature_name: str) -> None:
    """What feature:release refuses about the sources: SQL or markup built
    from a variable string, and templates that run inline code."""
    from splent_cli.services import security_scan

    findings = security_scan.scan_feature(feature_path)
    if not findings:
        _line("security", "no SQL or XSS sink built from a variable string", fg="green")
        return
    for finding in findings:
        _line("security", str(finding), fg="red")
        _hint(finding.fix)
    r.block(
        f"{feature_name} has {len(findings)} SQL or XSS sink(s) the toolchain refuses"
    )


def _set_version(pyproject_path: str, version: str) -> bool:
    """Write the version the way a real run would. False when it would refuse."""
    with open(pyproject_path, encoding="utf-8") as f:
        content = f.read()
    new_content = release.set_project_version(content, version)
    if new_content is None:
        return False
    with open(pyproject_path, "w", encoding="utf-8") as f:
        f.write(new_content)
    return True


def _contract_section(text: str) -> str:
    m = re.search(r"^# ── Feature Contract\b", text, re.MULTILINE) or re.search(
        r"^\[tool\.splent\.contract\b", text, re.MULTILINE
    )
    return text[m.start() :] if m else ""


def _wheel_metadata(wheel: str) -> dict[str, str]:
    try:
        with zipfile.ZipFile(wheel) as zf:
            meta = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
            text = zf.read(meta).decode("utf-8", errors="replace")
    except (OSError, StopIteration, zipfile.BadZipFile):
        return {}
    fields = {}
    for line in text.splitlines():
        if not line.strip():
            break
        key, _, value = line.partition(":")
        fields.setdefault(key.strip(), value.strip())
    return fields


def _build_in_copy(
    r: Rehearsal,
    *,
    path: str,
    namespace: str,
    feature_name: str,
    package: str,
    version: str,
) -> None:
    """Write the version and the contract into a copy and build the package there.

    A feature with frontend/ has its bundle built and gated in the copy
    first (:func:`_rehearse_frontend`), so the contract projects its
    manifest and the package carries it. That copy is made inside the
    workspace, where the toolchain's container can mount it.
    """
    from splent_cli.commands.feature.feature_contract import update_contract
    from splent_cli.services import context, frontend

    own_frontend = frontend.declares(path)
    parent = None
    if own_frontend:
        parent = str(cache_dir(str(context.workspace()), "tmp"))
        os.makedirs(parent, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="splent-dry-run-", dir=parent)
    try:
        copy = os.path.join(tmp, os.path.basename(path.rstrip(os.sep)))
        shutil.copytree(path, copy, ignore=_COPY_IGNORE, symlinks=True)
        pyproject = os.path.join(copy, "pyproject.toml")
        if own_frontend:
            _rehearse_frontend(r, copy, namespace, feature_name, version)

        with open(pyproject, encoding="utf-8") as f:
            before = f.read()
        if not _set_version(pyproject, version):
            _line(
                "version",
                "no version under [project], a real run would stop here",
                fg="red",
            )
            r.block("pyproject.toml has no version under [project]")
        try:
            update_contract(copy, namespace, feature_name)
        except Exception as e:  # the real run would crash on the same thing
            _line("contract", f"could not be inferred ({e})", fg="red")
            r.block("the contract could not be inferred from the source")
        else:
            with open(pyproject, encoding="utf-8") as f:
                after = f.read()
            if _contract_section(before) == _contract_section(after):
                _line("contract", "up to date with the source", fg="green")
            else:
                _line(
                    "contract",
                    "out of date, a real run would rewrite it in pyproject.toml",
                    fg="yellow",
                )
                _hint(f"Review it first with: splent feature:contract {feature_name}")

        click.echo("  build    building the package in a temporary copy...")
        out_dir = os.path.join(tmp, "dist")
        built = subprocess.run(
            [sys.executable, "-m", "build", "--outdir", out_dir, copy],
            capture_output=True,
            text=True,
            check=False,
        )
        if built.returncode != 0:
            tail = [
                line
                for line in (built.stderr or built.stdout or "").splitlines()
                if line.strip()
            ][-6:]
            _line("build", "FAILED, a real run would stop here", fg="red")
            for line in tail:
                _hint(line)
            r.block("the package does not build")
            return

        files = sorted(glob.glob(os.path.join(out_dir, "*")))
        for f in files:
            r.artifacts.append(os.path.basename(f))
            _line(
                "build",
                f"{os.path.basename(f)}  ({os.path.getsize(f) / 1024:.1f} KiB)",
                fg="green",
            )
        wheels = [f for f in files if f.endswith(".whl")]
        if wheels:
            meta = _wheel_metadata(wheels[0])
            got_name, got_version = meta.get("Name"), meta.get("Version")
            if _canonical(got_name) != _canonical(package) or got_version != version:
                _line(
                    "build",
                    f"the wheel says {got_name} {got_version}, expected "
                    f"{package} {version}",
                    fg="red",
                )
                r.block("the built package does not carry the expected name/version")

        if shutil.which("twine") or _has_module("twine"):
            checked = subprocess.run(
                [sys.executable, "-m", "twine", "check", "--strict", *files],
                capture_output=True,
                text=True,
                check=False,
            )
            if checked.returncode == 0:
                _line("build", "twine check passed, PyPI would accept the metadata")
            else:
                _line("build", "twine check found problems:", fg="yellow")
                for line in (checked.stdout + checked.stderr).splitlines()[-6:]:
                    if line.strip():
                        _hint(line.strip())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _rehearse_frontend(
    r: Rehearsal, copy: str, namespace: str, feature_name: str, version: str
) -> None:
    """The release's frontend build and gates (npm ci, npm audit, the
    production build, the manifest, the licences), run on COPY. What would
    stop the real run is a blocker here."""
    from splent_cli.services import frontend

    click.echo(
        "  bundle   building the frontend in the copy, in the SPLENT toolchain..."
    )
    try:
        built = frontend.release_build(
            copy,
            namespace,
            feature_name,
            version,
            echo=lambda text: _line("bundle", text.strip().removeprefix("npm").strip()),
        )
    except click.ClickException as e:
        _line("bundle", f"FAILED: {e.format_message()}", fg="red")
        r.block("the frontend bundle does not build")
        return
    for warning in built.warnings:
        _line("bundle", warning, fg="yellow")
    if "the production build failed" in built.problems:
        _line(
            "bundle",
            "the production build FAILED, a real run would stop here",
            fg="red",
        )
        for line in [x for x in built.output.splitlines() if x.strip()][-8:]:
            _hint(line)
        r.block("the frontend bundle does not build")
        return
    for problem in built.problems:
        _line("bundle", problem, fg="red")
        r.block(f"frontend: {problem}")
    if built.problems:
        return
    licences = ", ".join(
        f"{name} x{count}" for name, count in sorted(built.licenses.items())
    )
    _line(
        "bundle",
        f"built: {len(built.files)} file(s) in assets/dist and assets/meta, "
        f"{len(built.bundled)} package(s) shipped"
        + (f" ({licences})" if licences else ""),
        fg="green",
    )
    for entry in built.bundled:
        _hint(
            f"{entry['name']} {entry['version']}  {entry.get('license')}  ({entry.get('origin')})"
        )
    if built.audit and built.audit.ran:
        _line(
            "audit",
            f"npm audit: {built.audit.counts.get('total', 0)} known vulnerabilities",
            fg="green" if not built.audit.findings else "yellow",
        )
    elif built.audit:
        _line(
            "audit",
            "nothing to audit, the feature has no dependency",
            fg="bright_black",
        )


def _canonical(name: str | None) -> str:
    return re.sub(r"[-_.]+", "-", (name or "")).lower()


def _has_module(name: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(name) is not None


# ── The rehearsal ─────────────────────────────────────────────────────


def rehearse_feature_release(
    *,
    feature_path: str,
    namespace: str,
    feature_name: str,
    version: str,
    repo: str,
    git_state: GitState,
    channels,
    skip_checks: bool,
    workspace: str,
    product: str | None,
    attach: bool,
    neutral: bool = False,
) -> Rehearsal:
    """Run everything up to the first irreversible step, and print the plan."""
    r = Rehearsal()
    # The real run refuses this before anything else (require_release_version).
    if not release._RELEASE_VERSION_RE.fullmatch(version or ""):
        r.block(
            f"'{version or ''}' is not a release version. Use MAJOR.MINOR.PATCH, "
            "for example 1.4.0 or v1.4.0."
        )
    normalized = version.lstrip("v")
    tag = f"v{normalized}"
    pyproject = os.path.join(feature_path, "pyproject.toml")
    package = release.read_project_name(pyproject) or feature_name
    current = release.read_project_version(pyproject)
    to_pypi = release_gate.PYPI in channels
    to_forge = release_gate.FORGE in channels

    click.echo()
    click.secho(
        f"  Rehearsing the release of {namespace}/{feature_name} {tag}", bold=True
    )

    click.echo()
    click.secho("  Git", bold=True)
    _check_git(r, git_state, tag, repo)

    click.echo()
    click.secho("  Release gate (channels), read-only", bold=True)
    _check_channels(
        r, repo=repo, package=package, version=normalized, channels=channels
    )

    builds_bundle = _check_bundle(
        r,
        feature_path=feature_path,
        namespace=namespace,
        feature_name=feature_name,
        workspace=workspace,
        product=product,
    )

    if skip_checks:
        click.echo()
        click.secho(
            "  WARNING  skipping the lint and tests gate (--skip-checks).",
            fg="yellow",
        )
    else:
        _check_lint_and_tests(
            r, f"{namespace}/{feature_name}", feature_path, neutral=neutral
        )

    click.echo()
    click.secho("  Migrations (alembic revision ids)", bold=True)
    _check_revision_ids(r, feature_path, feature_name)

    click.echo()
    click.secho("  Parameters ([tool.splent.config_schema])", bold=True)
    _check_params(r, feature_path, feature_name, tag)

    click.echo()
    click.secho("  Security (SQL and XSS sinks)", bold=True)
    _check_security(r, feature_path, feature_name)

    click.echo()
    click.secho("  Images (docker/docker-compose*.yml)", bold=True)
    _check_images(feature_path)

    click.echo()
    click.secho("  Contract and package (in a temporary copy)", bold=True)
    _build_in_copy(
        r,
        path=feature_path,
        namespace=namespace,
        feature_name=feature_name,
        package=package,
        version=normalized,
    )

    # ── What a real run would do ──────────────────────────────────────
    from splent_cli.utils.feature_utils import normalize_namespace

    from splent_cli.services import frontend

    if builds_bundle and frontend.declares(feature_path):
        r.step(
            "bundle",
            "built in production mode in the SPLENT toolchain into an emptied "
            "assets/dist and assets/meta, with its licences and npm audit gated, "
            "before the tests, and carried by the release commit",
        )
    elif builds_bundle:
        r.step(
            "bundle",
            "built in production mode into an emptied assets/dist, before the "
            "tests, and carried by the release commit",
        )
    r.step(
        "version",
        f"{current or 'none'} -> {normalized} in [project].version of pyproject.toml",
    )
    r.step("contract", "refreshed from the source in pyproject.toml")
    r.step(
        "commit",
        f'"chore: release {namespace}/{feature_name} to {tag}", locally'
        + (
            f", with {len(git_state.dirty)} uncommitted change(s)"
            if git_state.dirty
            else ""
        ),
    )
    if to_pypi:
        files = ", ".join(r.artifacts) if r.artifacts else "the built package"
        r.step("pypi", f"upload {package} {normalized} to PyPI ({files}), permanent")
    else:
        r.step("pypi", "nothing, the PyPI channel is off for this release")
    if to_forge:
        repository = remote.lookup(repo)
        r.step("forge", f"push main to {repository.web_url}")
        r.step("tag", f"create {tag} and push it to origin")
        r.step("release", f"create the release {tag} on {repository.host}")
        r.step(
            "snapshot",
            os.path.join(
                ".splent_cache",
                "features",
                normalize_namespace(namespace),
                f"{feature_name}@{tag}",
            )
            + " (read-only clone of the tag)",
        )
    else:
        r.step("tag", f"create {tag} locally, nothing is pushed (the forge is off)")
    if product:
        how = "pin" if attach else "ask whether to pin"
        r.step(
            "attach",
            f"{how} {feature_name}@{tag} in {product}/pyproject.toml",
        )

    click.echo()
    click.secho("  A real release would", bold=True)
    for label, text in r.plan:
        _line(label, text)

    click.echo()
    click.secho(
        "  Dry run. Nothing was changed: no file, no commit, no tag, nothing "
        "pushed or uploaded.",
        fg="cyan",
    )
    if r.blockers:
        click.secho("  A real release would be refused right now:", fg="red", bold=True)
        for reason in r.blockers:
            click.secho(f"    - {reason}", fg="red")
    else:
        click.secho(
            f"  Ready. The same command without --dry-run would release {tag}.",
            fg="green",
            bold=True,
        )
    click.echo()
    return r
