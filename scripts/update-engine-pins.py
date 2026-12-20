#!/usr/bin/env python3
"""Move our in-tree CUDA llama.cpp pin forward to the locked engine's expectation.

The CPU/Vulkan builds ride nix-amd-ai (re-lock the flake and they follow);
CUDA is the one pin we own, and lemonade pairs a different llama.cpp with
cuda than with cpu/vulkan — so after every engine re-lock this must move
with it or we ship an untested permutation. scripts/check-engine-pins.py
detects that drift; this script repairs it:

    ./scripts/update-engine-pins.py              # pin to the locked engine's cuda expectation
    ./scripts/update-engine-pins.py 12109        # pin to a specific build

Two phases, each reviewable:
  1. default: rewrite LLAMA_BUILD_NUMBER + the src hash in lemond.nix and set
     npmDepsHash to a placeholder (it cannot be computed offline).
  2. --fill-npm <build-log>: parse "got: sha256-…" from a failed build's log
     and write the real npmDepsHash.

Never commits; run make test and the QEMU GPU e2e before shipping.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
LEMOND_NIX = ROOT / "nixos" / "modules" / "lemond.nix"

BUILD_RE = re.compile(r"(LLAMA_BUILD_NUMBER\s*=\s*)(\d+)(;)")
SRC_HASH_RE = re.compile(r'(tag\s*=\s*"b\$\{LLAMA_BUILD_NUMBER_STR\}";\s*\n\s*hash\s*=\s*")sha256-[^"]+(")')
NPM_HASH_RE = re.compile(r'(npmDepsHash\s*=\s*")sha256-[^"]+(")')
GOT_HASH_RE = re.compile(r"got:\s*(sha256-[A-Za-z0-9+/=]+)")


def engine_expected_cuda() -> Optional[str]:
    """The cuda build the locked engine expects (via check-engine-pins logic)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_engine_pins", ROOT / "scripts" / "check-engine-pins.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    state = mod.check()
    cuda = next(r for r in state["rows"] if r["backend"] == "cuda")
    return cuda["expected"]


def prefetch_src_hash(build: str) -> Tuple[str, str]:
    """fetchFromGitHub hash for llama.cpp tag b<build> via the flake store."""
    out = subprocess.run(
        ["nix", "flake", "prefetch", f"github:ggml-org/llama.cpp/b{build}", "--json"],
        capture_output=True, text=True, timeout=600, check=False,
    )
    if out.returncode != 0:
        raise RuntimeError(f"nix flake prefetch failed: {out.stderr.strip()[:400]}")
    data = json.loads(out.stdout)
    return data["hash"], data["locked"]["rev"]


def patch_phase(build: str) -> None:
    text = LEMOND_NIX.read_text(encoding="utf-8")
    src_hash, rev = prefetch_src_hash(build)

    new_text, n_build = BUILD_RE.subn(rf"\g<1>{build}\3", text)
    if n_build != 1:
        raise RuntimeError(f"expected exactly one LLAMA_BUILD_NUMBER, found {n_build}")
    new_text, n_src = SRC_HASH_RE.subn(rf"\g<1>{src_hash}\g<2>", new_text)
    if n_src != 1:
        raise RuntimeError("could not locate the CUDA src hash line; lemond.nix layout changed")
    # A structurally valid sha256 SRI (32 bytes → 43 chars + '='): an
    # INVALID one aborts nix eval before npm deps are even fetched, so no
    # 'got:' line is ever printed to fill in.
    placeholder = "sha256-" + "A" * 43 + "="
    new_text, n_npm = NPM_HASH_RE.subn(rf"\g<1>{placeholder}\g<2>", new_text)
    if n_npm != 1:
        raise RuntimeError("could not locate npmDepsHash in lemond.nix")

    LEMOND_NIX.write_text(new_text, encoding="utf-8")
    print(f"pinned CUDA to b{build} (rev {rev[:10]}), src hash updated.")
    print("npmDepsHash set to a placeholder — the first build fails fast and")
    print("prints the real value. Then run:")
    print()
    print("  ./scripts/update-engine-pins.py --fill-npm <build-log>")
    print()


def fill_npm_phase(log_path: str) -> None:
    text = LEMOND_NIX.read_text(encoding="utf-8")
    got = GOT_HASH_RE.search(Path(log_path).read_text(encoding="utf-8", errors="replace"))
    if not got:
        raise RuntimeError(f"no 'got: sha256-…' hash found in {log_path}")
    new_text, n = NPM_HASH_RE.subn(rf"\g<1>{got.group(1)}\g<2>", text)
    if n != 1:
        raise RuntimeError("could not locate npmDepsHash in lemond.nix")
    LEMOND_NIX.write_text(new_text, encoding="utf-8")
    print(f"npmDepsHash = {got.group(1)} — rebuild; the CUDA compile now proceeds.")


def main(argv: list[str]) -> int:
    if "--fill-npm" in argv:
        idx = argv.index("--fill-npm")
        try:
            fill_npm_phase(argv[idx + 1])
        except (IndexError, RuntimeError) as exc:
            print(f"FAIL: {exc}", file=sys.stderr)
            return 2
        return 0

    target = None
    for a in argv:
        if re.fullmatch(r"\d+", a):
            target = a
    try:
        build = target or engine_expected_cuda()
        if not build:
            raise RuntimeError("could not read the expected cuda build from the locked engine")
        patch_phase(build)
    except Exception as exc:  # noqa: BLE001 — the report IS the service boundary
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
