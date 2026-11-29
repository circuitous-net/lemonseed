#!/usr/bin/env python3
"""Report drift between our nix-amd-ai flake lock and upstream's HEAD.

The appliance's Lemonade version is whatever the shared ``nix-amd-ai`` flake
carries (owner decision, 2026-11: take what the flake carries and re-lock as
each of its weekly bumps lands — never vendor a newer release in-tree). That
makes our engine only as fresh as our lock is, so drift has to be *visible*:

    ./scripts/check-lemonade-pin.py          # human report
    ./scripts/check-lemonade-pin.py --check  # exit 1 when upstream moved

The output names the Lemonade version each side carries (read from the flake's
``pkgs/lemonade/version.nix``, the same single source of truth its bump
workflow writes), because a commit rev alone says nothing about what we would
actually get. Re-locking is deliberate — ``nix flake lock --update-input
nix-amd-ai`` plus the LEMONADE-26 breaking-change checks and the QEMU gate —
never this script's job.

Refuses to guess when the network or either version file is unreadable: a
drift report we could not produce reads as "no drift", which is the one wrong
answer it must never give.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
LOCK_PATH = ROOT / "flake.lock"
INPUT_NAME = "nix-amd-ai"
VERSION_FILE = "pkgs/lemonade/version.nix"
_VERSION_RE = re.compile(r'"(\d{4}\.\d+\.\d+)"')
_TIMEOUT = 15


def _locked_input() -> Dict[str, Any]:
    """The flake.lock node for nix-amd-ai: {owner, repo, rev, lastModified}."""
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    # "root" is the name of the root NODE; its inputs map input names to nodes.
    root = lock["nodes"][lock["root"]]
    ref = (root.get("inputs") or {}).get(INPUT_NAME)
    if not ref:
        raise ValueError(f"flake.lock has no '{INPUT_NAME}' input")
    locked = lock["nodes"][ref].get("locked") or {}
    if locked.get("type") != "github":
        raise ValueError(f"'{INPUT_NAME}' is not a github input: {locked}")
    return {
        "owner": locked["owner"],
        "repo": locked["repo"],
        "rev": locked["rev"],
        "lastModified": int(locked.get("lastModified") or 0),
    }


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "lemonseed-check-lemonade-pin"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as response:
        return response.read().decode("utf-8")


def _version_from_version_nix(owner: str, repo: str, rev: str) -> Optional[str]:
    raw = _fetch(f"https://raw.githubusercontent.com/{owner}/{repo}/{rev}/{VERSION_FILE}")
    m = _VERSION_RE.search(raw)
    return m.group(1) if m else None


def upstream_head(owner: str, repo: str) -> Dict[str, Any]:
    """HEAD rev + commit date of the flake's default branch."""
    data = json.loads(_fetch(f"https://api.github.com/repos/{owner}/{repo}/commits?per_page=1"))
    if not isinstance(data, list) or not data:
        detail = (data.get("message") or "unknown API error") if isinstance(data, dict) else repr(data)[:200]
        raise ValueError(f"GitHub commits API returned no commit: {detail}")
    head = data[0]
    return {
        "rev": head["sha"],
        "date": head["commit"]["committer"]["date"],
        "message": (head["commit"]["message"] or "").splitlines()[0],
    }


def check() -> Dict[str, Any]:
    """Gather locked vs upstream state. Raises on unreadable inputs."""
    locked = _locked_input()
    owner, repo = locked["owner"], locked["repo"]
    head = upstream_head(owner, repo)
    return {
        "input": INPUT_NAME,
        "locked_rev": locked["rev"],
        "locked_version": _version_from_version_nix(owner, repo, locked["rev"]),
        "upstream_rev": head["rev"],
        "upstream_date": head["date"],
        "upstream_message": head["message"],
        "upstream_version": _version_from_version_nix(owner, repo, head["rev"]),
    }


def main(argv: list[str]) -> int:
    argv = [a for a in argv if a not in ("-h", "--help")] or ["--report"]
    strict = "--check" in argv
    try:
        state = check()
    except Exception as exc:  # noqa: BLE001 — the report IS the service boundary
        print(f"FAIL: cannot assess drift ({exc})", file=sys.stderr)
        return 2

    drifted = (
        state["locked_rev"] != state["upstream_rev"]
        or state["locked_version"] != state["upstream_version"]
    )
    print(f"flake input       : {state['input']}")
    print(
        f"locked            : {state['locked_rev'][:10]} "
        f"(Lemonade {state['locked_version'] or 'unknown'})"
    )
    print(
        f"upstream HEAD     : {state['upstream_rev'][:10]} "
        f"(Lemonade {state['upstream_version'] or 'unknown'}, "
        f"{state['upstream_date']} — {state['upstream_message']})"
    )
    if drifted:
        print(
            "DRIFT: upstream carries a newer pin. Re-lock deliberately:\n"
            "  nix flake lock --update-input nix-amd-ai\n"
            "then run the LEMONADE-26 breaking-change checks and make test-qemu."
        )
        return 1 if strict else 0
    print("OK: lock matches upstream HEAD.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
