"""Contract inference checked against the published features.

Every feature of the marketplace index is cloned at a fixed tag and given
what ``feature:contract --write`` writes. contracts.json holds that result
from the last time it was reviewed, so a change to the inference shows here
as the real features whose contract it changes, field by field.

    python tests/ecosystem/run.py             # compare with contracts.json
    python tests/ecosystem/run.py --update    # latest tags, rewrite it

A difference the change meant is accepted with --update, and the new
contracts.json goes in the same commit, where the review reads it.
"""

import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / "contracts.json"


def _clone(entry: dict, dest: Path) -> str | None:
    if dest.exists():
        return None
    url = f"https://{entry['host']}/{entry['org']}/{entry['repo']}.git"
    proc = subprocess.run(
        [
            "git",
            "clone",
            "--quiet",
            "--depth",
            "1",
            "--branch",
            entry["tag"],
            url,
            str(dest),
        ],
        capture_output=True,
        text=True,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
    )
    if proc.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        return f"{entry['repo']}@{entry['tag']}: {proc.stderr.strip()}"
    return None


def _written_contract(feature: Path, namespace: str, scratch: Path) -> dict:
    """The contract table ``feature:contract --write`` leaves in pyproject.

    It writes into a copy: the clones are the workspace every other feature's
    inference reads, and must stay as released.
    """
    from splent_cli.commands.feature.feature_contract import update_contract

    copy = scratch / feature.name
    shutil.copytree(feature, copy, ignore=shutil.ignore_patterns(".git"))
    try:
        update_contract(str(copy), namespace, feature.name)
        data = tomllib.loads((copy / "pyproject.toml").read_text())
    finally:
        shutil.rmtree(copy, ignore_errors=True)
    return data.get("tool", {}).get("splent", {}).get("contract", {})


def _flat(table: dict, prefix: str = "") -> dict:
    out = {}
    for key, value in table.items():
        if isinstance(value, dict) and key != "commands_help":
            out.update(_flat(value, f"{prefix}{key}."))
        else:
            out[prefix + key] = value
    return out


def _entries_from_index() -> dict:
    from splent_cli.services import marketplace, workspace_sync

    index = marketplace.fetch_remote_index(workspace_sync.index_url())
    if index is None:
        sys.exit(f"could not read the index at {workspace_sync.index_url()}")
    return {
        f["repo"]: {
            "host": f["host"],
            "org": f["org"],
            "repo": f["repo"],
            "tag": f["version"],
        }
        for f in index["features"]
        if f.get("version")
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--update",
        action="store_true",
        help="take the latest tags and rewrite contracts.json",
    )
    parser.add_argument("--corpus", type=Path, help="keep the clones here between runs")
    args = parser.parse_args()

    golden = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
    if args.update:
        entries = _entries_from_index()
    else:
        if not golden:
            sys.exit(f"{GOLDEN.name} is missing; run with --update first")
        entries = {name: g["source"] for name, g in golden.items()}

    corpus = args.corpus or Path(tempfile.mkdtemp(prefix="splent_ecosystem_"))
    corpus.mkdir(parents=True, exist_ok=True)
    # Inference reads the other features of the workspace (the signals they
    # send, the slots they open), so the corpus is the workspace. A tag
    # changes the folder, so a kept corpus never mixes two versions.
    dirs = {name: corpus / e["tag"] / name for name, e in entries.items()}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        errors = [
            e for e in pool.map(lambda n: _clone(entries[n], dirs[n]), entries) if e
        ]
    if errors:
        print("could not clone:\n  " + "\n  ".join(errors), file=sys.stderr)
        return 2

    workspace = corpus / "workspace"
    shutil.rmtree(workspace, ignore_errors=True)
    workspace.mkdir()
    for name, path in dirs.items():
        (workspace / name).symlink_to(path)
    os.environ["WORKING_DIR"] = str(workspace)

    scratch = Path(tempfile.mkdtemp(prefix="splent_ecosystem_write_"))
    found = {}
    for name in sorted(entries):
        namespace = entries[name]["org"].replace("-", "_")
        found[name] = {
            "source": entries[name],
            "contract": _written_contract(workspace / name, namespace, scratch),
        }
    shutil.rmtree(scratch, ignore_errors=True)
    if not args.corpus:
        shutil.rmtree(corpus, ignore_errors=True)

    if args.update:
        GOLDEN.write_text(json.dumps(found, indent=1, sort_keys=True) + "\n")
        print(f"{GOLDEN.name}: {len(found)} features")
        return 0

    changed = 0
    for name in sorted(found):
        before = _flat(golden[name]["contract"])
        after = _flat(found[name]["contract"])
        keys = [
            k for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)
        ]
        if not keys:
            continue
        changed += 1
        print(f"{name}@{entries[name]['tag']}")
        for key in keys:
            print(f"  {key}")
            print(f"    - {json.dumps(before.get(key))}")
            print(f"    + {json.dumps(after.get(key))}")
    if changed:
        print(
            f"\nThe inferred contract changed for {changed} of {len(found)} published "
            "features. If the change is meant, run tests/ecosystem/run.py --update "
            "and commit contracts.json with it."
        )
        return 1
    print(f"Inferred contracts unchanged for all {len(found)} published features.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
