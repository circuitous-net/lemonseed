#!/usr/bin/env python3
"""Verify the model-family filters against the locked Lemonade release.

The offering is discovered at runtime from lemond's catalog, filtered by our
per-family config (name regex + minimum version) — so a filter that matches
nothing in the engine we ship means a family silently vanishes from every
user's picker. This script is the build-time smoke test for exactly that:

    ./scripts/check-model-filters.py          # human report
    ./scripts/check-model-filters.py --check  # exit 1 on any failure

For every family in ``control-plane/catalog/models.json``:
  - its regex matches at least one entry in the pinned release's
    ``server_models.json`` (the same file lemond loads as its built-in
    catalog), and
  - when the family sets ``min_version``, at least one match clears that
    version — a floor above everything upstream offers is a config typo, not
    a marketing choice.

Rows for entries our filters exclude (MTP twins, embeddings) are reported but
never fail the build. Refuses to guess when the pinned file cannot be fetched:
an unreadable catalog must read as failure, never as "no drift".

The release file lives at ``src/cpp/resources/server_models.json`` in the
lemonade repo; the engine pin discipline (scripts/check-engine-pins.py) owns
locating the lock — this script only needs the same flake.lock node.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
LOCK_PATH = ROOT / "flake.lock"
OFFERING_PATH = ROOT / "control-plane" / "catalog" / "models.json"

INPUT_NAME = "nix-amd-ai"
VERSION_FILE = "pkgs/lemonade/version.nix"          # in nix-amd-ai
LEMONADE_PKG_FILE = "pkgs/lemonade/default.nix"      # in nix-amd-ai
SERVER_MODELS_FILE = "src/cpp/resources/server_models.json"  # in the lemonade repo
_LEMONADE_SRC_RE = re.compile(r'owner\s*=\s*"([^"]+)";\s*\n\s*repo\s*=\s*"([^"]+)"')
_VERSION_TAG_RE = re.compile(r'"(\d{4}\.\d+\.\d+)"')
_TIMEOUT = 15

_VERSION_RE = re.compile(r"\d+(?:\.\d+)?")

OK, FAIL = "OK", "FAIL"


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "lemonseed-check-model-filters"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as response:
        return response.read().decode("utf-8")


def locked_nix_amd_ai() -> dict[str, Any]:
    """The flake.lock node for nix-amd-ai: {owner, repo, rev}."""
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    root = lock["nodes"][lock["root"]]
    ref = (root.get("inputs") or {}).get(INPUT_NAME)
    if not ref:
        raise ValueError(f"flake.lock has no '{INPUT_NAME}' input")
    locked = lock["nodes"][ref].get("locked") or {}
    if locked.get("type") != "github":
        raise ValueError(f"'{INPUT_NAME}' is not a github input: {locked}")
    return {"owner": locked["owner"], "repo": locked["repo"], "rev": locked["rev"]}


def resolve_lemonade_source(node: dict[str, Any]) -> tuple[str, str, str]:
    """(owner, repo, tag) of the upstream lemonade source the flake pins.

    Same resolution order as check-engine-pins.py: the engine version comes
    from nix-amd-ai's pkgs/lemonade/version.nix, and the lemonade owner/repo
    from its pkgs/lemonade/default.nix src block; the file lives at tag
    ``v<engine_version>`` in that repo.
    """
    version = _VERSION_TAG_RE.search(
        _fetch(f"https://raw.githubusercontent.com/{node['owner']}/{node['repo']}/"
               f"{node['rev']}/{VERSION_FILE}")
    )
    if not version:
        raise ValueError(f"{VERSION_FILE} at {node['rev'][:10]} carries no version")
    pkg = _fetch(
        f"https://raw.githubusercontent.com/{node['owner']}/{node['repo']}/"
        f"{node['rev']}/{LEMONADE_PKG_FILE}"
    )
    m = _LEMONADE_SRC_RE.search(pkg)
    if not m:
        raise ValueError("cannot resolve the lemonade owner/repo from pkgs/lemonade/default.nix")
    return m.group(1), m.group(2), f"v{version.group(1)}"


def fetch_server_models(owner: str, repo: str, tag: str) -> dict[str, Any]:
    """The pinned release's built-in catalog (name → definition)."""
    url = f"https://raw.githubusercontent.com/{owner}/{repo}/{tag}/{SERVER_MODELS_FILE}"
    data = json.loads(_fetch(url))
    if not isinstance(data, dict):
        raise ValueError(f"{url} did not return an object")
    return data


def _entry_text(name: str, definition: dict[str, Any]) -> tuple[str, str]:
    """(searchable text, recipe) for one built-in catalog entry."""
    checkpoint = str(
        (definition.get("checkpoints") or {}).get("main") or definition.get("checkpoint") or ""
    )
    return f"{name} {checkpoint}", str(definition.get("recipe") or "")


def _entry_version(text: str, regex: re.Pattern[str]) -> float | None:
    m = regex.search(text)
    if not m:
        return None
    v = _VERSION_RE.search(m.string, m.end())
    return float(v.group(0)) if v else None


def check_family(family: dict[str, Any], server_models: dict[str, Any]) -> tuple[str, str]:
    """(status, detail) for one family filter against the pinned catalog."""
    match = family.get("match") or {}
    pattern = str(match.get("regex") or "").strip()
    if not pattern:
        return FAIL, "no regex configured"
    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        return FAIL, f"invalid regex: {exc}"
    recipe = str(match.get("recipe") or "").strip()
    labels = [str(x) for x in match.get("labels") or []]
    excludes = [str(x) for x in match.get("exclude") or []]

    matches = 0
    version_ok = 0
    min_version = match.get("min_version")
    floor = float(min_version) if min_version is not None else None
    for name, definition in server_models.items():
        text, entry_recipe = _entry_text(name, definition)
        if recipe and entry_recipe != recipe:
            continue
        m = regex.search(text)
        if not m:
            continue
        if any(re.search(x, text, re.IGNORECASE) for x in excludes):
            continue
        # Labels: lemond derives them from the same definitions; an entry we
        # cannot see labels for (older file shape) counts as matching.
        entry_labels = [str(x) for x in definition.get("labels") or []]
        if labels and entry_labels and not set(labels) <= set(entry_labels):
            continue
        matches += 1
        if floor is None:
            version_ok += 1
            continue
        version = _entry_version(text, regex)
        if version is not None and version >= floor:
            version_ok += 1

    if matches == 0:
        return FAIL, "no entry in the pinned release matches this filter"
    if floor is not None and version_ok == 0:
        return (
            FAIL,
            f"min_version {floor:g} excludes every match ({matches} found below it)",
        )
    detail = f"{matches} match(es)"
    if floor is not None:
        detail += f", {version_ok} at or above min_version {floor:g}"
    return OK, detail


def _release_published_at(owner: str, repo: str, tag: str) -> datetime:
    """When the pinned lemonade release was published (UTC)."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}",
        headers={"User-Agent": "lemonseed-check-model-filters"},
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as response:
        data = json.load(response)
    stamp = (data or {}).get("published_at")
    if not stamp:
        raise ValueError(f"release {tag} carries no published_at")
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def check_score_freshness() -> tuple[str, str]:
    """The bundled SMART snapshot must be newer than the pinned engine release.

    An engine bump ships lemond a new built-in catalog; a scores snapshot that
    predates it ranks the new entries unscored-last and can silently hand
    users a worse best-in-family. This is what forces ``make
    refresh-model-scores`` into every engine-bump session instead of leaving
    it to memory.
    """
    path = ROOT / "control-plane" / "catalog" / "whatmodel-scores.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    retrieved_at = str((snapshot or {}).get("retrieved_at") or "")
    if not retrieved_at:
        return FAIL, f"{path.name} carries no retrieved_at timestamp"
    retrieved = datetime.fromisoformat(retrieved_at.replace("Z", "+00:00"))
    node = locked_nix_amd_ai()
    owner, repo, tag = resolve_lemonade_source(node)
    published = _release_published_at(owner, repo, tag)
    if retrieved < published:
        return (
            FAIL,
            f"SMART snapshot ({retrieved.date()}) predates the pinned lemonade "
            f"{tag} (published {published.date()}) — run `make refresh-model-scores`",
        )
    return OK, f"SMART snapshot from {retrieved.date()} is newer than {tag}"


def main(argv: list[str]) -> int:
    check_only = "--check" in argv
    node = locked_nix_amd_ai()
    try:
        owner, repo, tag = resolve_lemonade_source(node)
        server_models = fetch_server_models(owner, repo, tag)
    except Exception as exc:  # noqa: BLE001 — unreadable catalog must fail loudly
        print(f"FAIL  cannot read pinned {SERVER_MODELS_FILE} "
              f"(lemonade source of {node['owner']}/{node['repo']}@{node['rev'][:12]}): {exc}")
        return 1 if check_only else 0

    offering = json.loads(OFFERING_PATH.read_text(encoding="utf-8"))
    failures = 0
    print(f"Pinned engine: lemonade {owner}/{repo}@{tag} "
          f"({len(server_models)} built-in entries)")
    for family in offering.get("families") or []:
        if not isinstance(family, dict):
            continue
        status, detail = check_family(family, server_models)
        if status == FAIL:
            failures += 1
        print(f"{status}  {family.get('id')}: {detail}")
    try:
        status, detail = check_score_freshness()
    except Exception as exc:  # noqa: BLE001 — unreadable snapshot must fail loudly
        status, detail = FAIL, f"cannot verify SMART snapshot freshness: {exc}"
    if status == FAIL:
        failures += 1
    print(f"{status}  score snapshot: {detail}")
    if failures:
        print(f"\n{failures} family filter / freshness failure(s) against the pinned release.")
        return 1
    print("\nAll family filters match the pinned release; SMART ratings are current.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
