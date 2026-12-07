#!/usr/bin/env python3
"""Verify our engine dependency graph against the locked Lemonade release.

The appliance's engine is whatever the shared ``nix-amd-ai`` flake carries,
and that engine pairs specific llama.cpp builds with each backend — recorded
in the lemonade repo's own ``src/cpp/resources/backend_versions.json``. Those
pairings are the single source of truth; nothing in our tree duplicates them.
What this script checks is that every llama.cpp build we ship *is* what the
locked engine expects:

    ./scripts/check-engine-pins.py          # human report
    ./scripts/check-engine-pins.py --check  # exit 1 on any mismatch

Rows checked:
  - CUDA build: our in-tree pin (``LLAMA_BUILD_NUMBER`` + src tag in
    lemond.nix) must EQUAL what the locked engine's backend_versions.json
    expects. This is the load-bearing check — we own this pin because
    nix-amd-ai ships no CUDA build, and lemonade pairs a different llama.cpp
    with cuda than with cpu/vulkan.
  - CPU/Vulkan builds: nix-amd-ai rewrites these keys in backend_versions.json
    to its own package versions at build time (its lemonade postPatch), so the
    built engine always expects exactly what the flake's llamaCppPin ships —
    they cannot drift within one lock. What CAN be wrong is shipping a build
    OLDER than upstream lemonade itself expects, so these rows fail only on
    numeric regressions and note deliberate newer-than-upstream overrides.
  - Engine version drift vs the flake's upstream HEAD (the old
    check-lemonade-pin behavior, subsumed here).

llama.cpp backends we do not ship (rocm, metal, ...) and container-digest
backends are reported as WARN rows only.

Refuses to guess when the network or any file is unreadable: a drift report
we could not produce reads as "no drift", which is the one wrong answer it
must never give. Re-locking / re-pinning stays deliberate — this script's
job ends at making the drift visible.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
LOCK_PATH = ROOT / "flake.lock"
LEMOND_NIX = ROOT / "nixos" / "modules" / "lemond.nix"

INPUT_NAME = "nix-amd-ai"
VERSION_FILE = "pkgs/lemonade/version.nix"
LEMONADE_PKG_FILE = "pkgs/lemonade/default.nix"
FLAKE_FILE = "flake.nix"
BACKEND_VERSIONS_FILE = "src/cpp/resources/backend_versions.json"

# The backends the appliance image ships, mapped to how we pin each.
SHIPPED_BACKENDS = ("cpu", "vulkan", "cuda")

_VERSION_RE = re.compile(r'"(\d{4}\.\d+\.\d+)"')
_LEMONADE_SRC_RE = re.compile(r'owner\s*=\s*"([^"]+)";\s*\n\s*repo\s*=\s*"([^"]+)"')
_PIN_TAG_RE = re.compile(r'pinTag\s*=\s*"b?(\d+)"')
_CUDA_BUILD_RE = re.compile(r"LLAMA_BUILD_NUMBER\s*=\s*(\d+)\s*;")
_CUDA_TAG_RE = re.compile(r'tag\s*=\s*"b\$\{LLAMA_BUILD_NUMBER_STR\}"')
_TIMEOUT = 15

OK, DRIFT, WARN = "OK", "MISMATCH", "WARN"


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "lemonseed-check-engine-pins"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as response:
        return response.read().decode("utf-8")


# ---------------------------------------------------------------- lock layer

def locked_nix_amd_ai() -> Dict[str, Any]:
    """The flake.lock node for nix-amd-ai: {owner, repo, rev}."""
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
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
    }


def upstream_head(owner: str, repo: str) -> Dict[str, Any]:
    """HEAD rev + date of the flake's default branch (for drift reporting)."""
    data = json.loads(_fetch(f"https://api.github.com/repos/{owner}/{repo}/commits?per_page=1"))
    if not isinstance(data, list) or not data:
        raise ValueError("GitHub commits API returned no commit")
    head = data[0]
    return {
        "rev": head["sha"],
        "date": head["commit"]["committer"]["date"],
        "message": (head["commit"]["message"] or "").splitlines()[0],
    }


# ------------------------------------------------------------- parse helpers

def version_from_version_nix(raw: str) -> Optional[str]:
    """Engine version from nix-amd-ai's pkgs/lemonade/version.nix content."""
    m = _VERSION_RE.search(raw)
    return m.group(1) if m else None


def lemonade_repo_from_default_nix(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """The owner/repo the flake fetches lemonade from (first src block)."""
    m = _LEMONADE_SRC_RE.search(raw)
    return (m.group(1), m.group(2)) if m else (None, None)


def pin_tag_from_flake_nix(raw: str) -> Optional[str]:
    """nix-amd-ai's llama.cpp build number for CPU/Vulkan (llamaCppPin)."""
    m = _PIN_TAG_RE.search(raw)
    return m.group(1) if m else None


def cuda_pin_from_lemond_nix(raw: str) -> Tuple[Optional[str], bool]:
    """Our in-tree CUDA pin: (build_number, tag_pair_intact).

    tag_pair_intact is False when the src tag no longer derives from
    LLAMA_BUILD_NUMBER — a half-applied edit must fail loudly.
    """
    m = _CUDA_BUILD_RE.search(raw)
    return (m.group(1) if m else None), bool(_CUDA_TAG_RE.search(raw))


def llamacpp_pins_from_backend_versions(raw: str) -> Dict[str, Any]:
    """The engine's llama.cpp expectations, keyed by backend name."""
    data = json.loads(raw)
    pins = data.get("llamacpp")
    if not isinstance(pins, dict):
        raise ValueError("backend_versions.json has no llamacpp table")
    return pins


def build_number(value: Any) -> Optional[str]:
    """'b12109' / '12109' → '12109'; digest-pinned values → None (not a tag)."""
    if isinstance(value, str) and re.fullmatch(r"b?\d+", value):
        return value.lstrip("b")
    return None


# ------------------------------------------------------------------- checks

def _read_lemond_nix() -> str:
    """Module seam so tests can fake the tree without touching the disk."""
    return LEMOND_NIX.read_text(encoding="utf-8")


def check() -> Dict[str, Any]:
    """Gather the full graph. Raises on unreadable inputs — never guesses."""
    nix_amd = locked_nix_amd_ai()
    owner, repo = nix_amd["owner"], nix_amd["repo"]

    engine_version = version_from_version_nix(
        _fetch(f"https://raw.githubusercontent.com/{owner}/{repo}/{nix_amd['rev']}/{VERSION_FILE}")
    )
    if not engine_version:
        raise ValueError(f"{VERSION_FILE} at {nix_amd['rev'][:10]} carries no version")

    lemonade_default = _fetch(
        f"https://raw.githubusercontent.com/{owner}/{repo}/{nix_amd['rev']}/{LEMONADE_PKG_FILE}"
    )
    lemonade_owner, lemonade_repo = lemonade_repo_from_default_nix(lemonade_default)
    if not (lemonade_owner and lemonade_repo):
        raise ValueError("cannot resolve the lemonade owner/repo from pkgs/lemonade/default.nix")

    expected_raw = _fetch(
        f"https://raw.githubusercontent.com/{lemonade_owner}/{lemonade_repo}/v{engine_version}/{BACKEND_VERSIONS_FILE}"
    )
    expected = llamacpp_pins_from_backend_versions(expected_raw)

    shipped_cpu_vulkan = pin_tag_from_flake_nix(
        _fetch(f"https://raw.githubusercontent.com/{owner}/{repo}/{nix_amd['rev']}/{FLAKE_FILE}")
    )
    if not shipped_cpu_vulkan:
        raise ValueError(f"no llamaCppPin pinTag in {owner}'s {FLAKE_FILE} at {nix_amd['rev'][:10]}")

    cuda_build, tag_pair_intact = cuda_pin_from_lemond_nix(_read_lemond_nix())

    rows: List[Dict[str, Any]] = []
    for backend in SHIPPED_BACKENDS:
        want_raw = expected.get(backend)
        want = build_number(want_raw)
        if backend == "cuda":
            have = cuda_build
            detail = None if tag_pair_intact else "src tag no longer derives from LLAMA_BUILD_NUMBER"
            # We own this pin and the engine's expectation is authoritative:
            # any divergence is the bug class that shipped a July-era CUDA
            # llama.cpp against a November engine. A tag no longer derived
            # from LLAMA_BUILD_NUMBER is a half-applied edit — drift even if
            # the number currently agrees.
            status = OK if (not detail and want is not None and have == want) else DRIFT
        else:
            have = shipped_cpu_vulkan
            detail = None
            # nix-amd-ai rewrites these keys to its own package versions, so
            # the built engine cannot disagree with the flake's pin. Fail only
            # on a numeric regression below upstream's expectation.
            if want is not None and have is not None and int(have) < int(want):
                status = DRIFT
            else:
                status = OK
                if want is not None and have != want:
                    detail = f"newer than upstream lemonade's b{want} — nix-amd-ai override"
        rows.append({
            "backend": backend,
            "expected_raw": want_raw,
            "expected": want,
            "shipped": have,
            "status": status,
            "detail": detail,
        })

    # Backends the engine expects that we neither ship nor pin — visibility, not gating.
    for backend, value in sorted(expected.items()):
        if backend not in SHIPPED_BACKENDS:
            rows.append({
                "backend": backend,
                "expected_raw": value,
                "expected": build_number(value),
                "shipped": None,
                "status": WARN if build_number(value) else WARN,
                "detail": "not shipped by the appliance (digest or non-shipped backend)" if not build_number(value)
                else "llama.cpp backend we do not ship",
            })

    head = upstream_head(owner, repo)
    upstream_version = version_from_version_nix(_fetch(f"https://raw.githubusercontent.com/{owner}/{repo}/{head['rev']}/{VERSION_FILE}"))
    engine_drifted = nix_amd["rev"] != head["rev"]

    return {
        "input": INPUT_NAME,
        "locked_rev": nix_amd["rev"],
        "engine_version": engine_version,
        "lemonade_repo": f"{lemonade_owner}/{lemonade_repo}",
        "upstream_rev": head["rev"],
        "upstream_version": upstream_version,
        "upstream_date": head["date"],
        "rows": rows,
        "engine_drifted": engine_drifted,
    }


def main(argv: List[str]) -> int:
    argv = [a for a in argv if a not in ("-h", "--help")] or ["--report"]
    strict = "--check" in argv
    try:
        state = check()
    except Exception as exc:  # noqa: BLE001 — the report IS the service boundary
        print(f"FAIL: cannot assess engine pins ({exc})", file=sys.stderr)
        return 2

    print(f"flake input       : {state['input']} @ {state['locked_rev'][:10]}")
    print(
        f"engine            : Lemonade {state['engine_version']} "
        f"(from {state['lemonade_repo']}, tag v{state['engine_version']})"
    )
    if state["engine_drifted"]:
        print(
            f"upstream HEAD     : {state['upstream_rev'][:10]} "
            f"(Lemonade {state['upstream_version'] or 'unknown'}, {state['upstream_date']} — engine DRIFT, re-lock deliberately)"
        )
    else:
        print("engine lock       : matches flake upstream HEAD")

    worst = 0
    for row in state["rows"]:
        want = row["expected_raw"]
        have = row["shipped"] if row["shipped"] is not None else "—"
        line = f"llama.cpp {row['backend']:<8}: expected {want!s:<10} shipped {have!s:<10} [{row['status']}]"
        if row["detail"]:
            line += f" ({row['detail']})"
        print(line)
        if row["status"] == DRIFT:
            worst = max(worst, 1)

    mismatches = [r for r in state["rows"] if r["status"] == DRIFT]
    if mismatches:
        names = ", ".join(r["backend"] for r in mismatches)
        print(
            f"DRIFT: {names} do not match what Lemonade {state['engine_version']} expects.\n"
            "Run scripts/update-engine-pins.py (or re-lock nix-amd-ai for cpu/vulkan),\n"
            "then make test and the QEMU GPU e2e before shipping."
        )
        return 1 if strict else 0
    print("OK: every shipped llama.cpp build matches the locked engine's expectations.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
