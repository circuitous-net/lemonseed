"""Per-platform memory budgets and context-tier policy for model fit.

This is CP policy — never `models.json`. The values below are safety margins
against measured/lemond-reported facts, not capability constants: hardware
capability itself always comes from discovery (`hardware.py`, lemond listings,
GGUF metadata). Design record:
documentation/roadmap/M10/2026-12-24.MODEL-SPEED-BIAS.md.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
from typing import Any, Optional

# Dedicated VRAM needs only a small per-card allocation headroom: each
# participating device carries its own CUDA/Vulkan context and scratch
# buffers, and KV follows layers across cards (lemond's default
# --split-mode layer). Subtracting per card — not once from the sum — is what
# keeps two 8 GB cards at 14 usable GiB, not 15.
VRAM_HEADROOM_PER_CARD_GB = 1.0

# UMA pools host the OS and every process in the same memory as the GPU, so
# the pool headroom must cover what LEMONSEED_RESERVE_GB covers on dGPU boxes
# plus GPU compute workspace. Flat floor: conservative for large pools
# (Strix Halo), never credits small ones.
VRAM_HEADROOM_UMA_GB = 4.0

# ram_total − reserve = the spill/RAM budget: what may be occupied by model
# weights, KV and everything else we knowingly place in system RAM.
LEMONSEED_RESERVE_GB = 6.0

# Context-window floor. Derived, not magic: Hermes Agent rejects models below
# its hard-coded MINIMUM_CONTEXT_LENGTH = 64000 (agent/model_metadata.py), and
# 65536 is the next FlashAttention-tile-aligned multiple above it. The 64000
# lives in external code — re-verify on Hermes upgrades.
CTX_FLOOR_TOKENS = 65536

# Round offered windows down to this many tokens: FlashAttention tiles the
# sequence, so a multiple never gets padded and displayed numbers stay clean.
CTX_TILE_TOKENS = 256

# Context tiers are targets, not caps (spare budget extends beyond them).
# Band edges are on the platform capacity (Σ discrete VRAM, or the UMA pool):
# below each edge, that tier applies. KV dtype is universal per band — no
# per-model configs; a model that misbehaves with quantized KV is an upstream
# engine fix, not a shadow catalog.
#
# (capacity_below_gb, kv_k_dtype, kv_v_dtype, target_ctx_tokens)
CONTEXT_TIERS: tuple[tuple[float, str, str, int], ...] = (
    (7.0, "q8_0", "q4_0", 65536),
    (15.0, "q8_0", "q8_0", 65536),
    (48.0, "q8_0", "q8_0", 131072),
    (float("inf"), "q8_0", "q8_0", 262144),
)

# Decode-speed floor for spilled candidates (MODEL-SPEED-BIAS review round 2):
# a spilled pick must beat this *conservative* lower bound to be auto-offered.
MIN_USABLE_TPS = 10.0

# KV cache dtype element sizes vs F16, per GGUF block format: q8_0 stores 32
# values + an fp16 scale (34/32 bytes/elem); q4_0 packs 32 nibbles + fp16 scale
# (18/32). The cache cost model divides the larger of K/V element bytes by
# F16's two — same rule lemond uses (auto_context_llamacpp_kv_bytes_ratio).
KV_DTYPE_ELEMENT_BYTES = {"f16": 2.0, "q8_0": 34.0 / 32.0, "q4_0": 18.0 / 32.0}


def kv_dtype_ratio(k_dtype: str, v_dtype: str) -> float:
    """KV cache cost relative to F16 for a (K, V) dtype pair."""
    element = max(KV_DTYPE_ELEMENT_BYTES.get(k_dtype, 2.0),
                  KV_DTYPE_ELEMENT_BYTES.get(v_dtype, 2.0))
    return element / 2.0


# The size→KV table below is lemond's engine heuristic, which assumes
# 16 KV heads (MHA-era). Every model family we serve today uses GQA with
# roughly a quarter of those heads, so the raw table over-estimates real KV
# cost ~3–4× and would wrongly exclude models on small boxes at the 64k
# floor. One derived correction, documented here — NOT a per-model catalog.
# Revisit when lemond exposes GGUF-derived KV metadata (M10 D41): replace
# the whole estimate with measured bytes/token.
GQA_KV_HEAD_CORRECTION = 4.0


def estimate_kv_bytes_per_token(model_size_gb: float) -> float:
    """KV bytes/token from the on-disk weights size — lemond's own
    model-size heuristic (estimate_kv_bytes_per_token_from_model_size,
    src/cpp/include/lemon/auto_tune.h) with a GQA head-count correction.
    Conservative for MHA-era models, accurate for current GQA families;
    still an upper bound for extreme-MoE attention layouts. 16 KV heads
    assumed before the correction (see GQA_KV_HEAD_CORRECTION).
    """
    size = max(float(model_size_gb or 0.0), 0.0)
    if size < 1.0:
        table = 128.0 * 1024.0
    elif size < 3.0:
        table = 224.0 * 1024.0
    elif size < 8.0:
        table = 256.0 * 1024.0
    elif size < 16.0:
        table = 320.0 * 1024.0
    elif size < 32.0:
        table = 512.0 * 1024.0
    elif size < 64.0:
        table = 640.0 * 1024.0
    else:
        table = 768.0 * 1024.0
    return table / GQA_KV_HEAD_CORRECTION


def llamacpp_kv_args(k_dtype: str, v_dtype: str) -> str:
    """llama-server custom args for the tier's KV cache dtypes.

    Flash attention is NOT set here: our pinned builds default `-fa auto` and
    auto-engage it when a quantized V cache requires it (validated on b13363 /
    b12973 — see MODEL-SPEED-BIAS, engine-pin checklist).
    """
    return f"-ctk {k_dtype} -ctv {v_dtype}"


_BW_LOCK = threading.Lock()
_BW_CACHE: Optional[float] = None
_BW_COLLECTED = False

# DIMM topology is boot-static like the GPU inventory.
_DIMM_LOCK = threading.Lock()
_DIMM_CACHE: list[dict[str, Any]] = []
_DIMM_COLLECTED = False


def discrete_gpus(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Cards lemond's llamacpp split would use: discrete, with capacity.

    lemond excludes unified-memory iGPUs from split accounting and prefers
    discrete cards whenever any exist, so an iGPU beside a dGPU contributes
    nothing to the budget.
    """
    out = []
    for gpu in report.get("gpus") or []:
        if not isinstance(gpu, dict):
            continue
        if gpu.get("integrated"):
            continue
        if float(gpu.get("vram_gb") or 0) > 0:
            out.append(gpu)
    return out


def platform_kind(report: dict[str, Any]) -> str:
    """'discrete' | 'uma' | 'cpu_only' — the classification's first branch."""
    if discrete_gpus(report):
        return "discrete"
    for gpu in report.get("gpus") or []:
        if isinstance(gpu, dict) and float(gpu.get("vram_gb") or 0) > 0:
            return "uma"
    return "cpu_only"


def _band_capacity_gb(report: dict[str, Any], platform: str) -> float:
    """The capacity the VRAM tier bands are read against."""
    if platform == "discrete":
        return usable_vram_gb(report)
    if platform == "uma":
        return pool_budget_gb(report)
    return 0.0


def context_tier(capacity_gb: float) -> dict[str, Any]:
    """KV dtype + target ctx for a platform capacity band."""
    for edge, k_dtype, v_dtype, target in CONTEXT_TIERS:
        if capacity_gb < edge:
            return {
                "kv_k_dtype": k_dtype,
                "kv_v_dtype": v_dtype,
                "target_ctx_tokens": target,
            }
    # Unreachable: the last tier's edge is inf.
    raise AssertionError("context tier table has no terminal band")


def round_to_tile(tokens: int) -> int:
    """Round down to a FlashAttention tile multiple, never below one tile."""
    tiles = max(1, int(tokens) // CTX_TILE_TOKENS)
    return tiles * CTX_TILE_TOKENS


def usable_vram_gb(report: dict[str, Any]) -> float:
    total = 0.0
    for gpu in discrete_gpus(report):
        total += max(float(gpu.get("vram_gb") or 0) - VRAM_HEADROOM_PER_CARD_GB, 0.0)
    return round(total, 2)


def pool_budget_gb(report: dict[str, Any]) -> float:
    """UMA single pool: the largest integrated GPU's shared-memory budget.

    There is exactly one memory in an UMA platform; lemond reports the iGPU's
    virtual_mem_gb as that budget (hardware.py already prefers it).
    """
    best = 0.0
    for gpu in report.get("gpus") or []:
        if isinstance(gpu, dict) and float(gpu.get("vram_gb") or 0) > 0:
            best = max(best, float(gpu.get("vram_gb") or 0))
    return round(max(best - VRAM_HEADROOM_UMA_GB, 0.0), 2)


def ram_budget_gb(report: dict[str, Any]) -> float:
    return round(max(float(report.get("ram_gb") or 0) - LEMONSEED_RESERVE_GB, 0.0), 2)


def compute_budgets(report: dict[str, Any]) -> dict[str, Any]:
    """The classification's inputs, resolved per platform.

    `spill_budget_gb` is None on UMA (never spills — the value must not be
    consulted) and `pool_budget_gb` only exists for UMA. `ram_bw_gbs` is a
    measured lower bound from the boot probe; None means unmeasured, in which
    case spilled candidates cannot clear the speed gate.
    """
    platform = platform_kind(report)
    budgets: dict[str, Any] = {
        "platform": platform,
        "usable_vram_gb": 0.0,
        "pool_budget_gb": None,
        "spill_budget_gb": None,
        "ram_bw_gbs": ram_bandwidth_gbs(),
        "knobs": {
            "vram_headroom_per_card_gb": VRAM_HEADROOM_PER_CARD_GB,
            "vram_headroom_uma_gb": VRAM_HEADROOM_UMA_GB,
            "lemonseed_reserve_gb": LEMONSEED_RESERVE_GB,
            "ctx_floor_tokens": CTX_FLOOR_TOKENS,
            "min_usable_tps": MIN_USABLE_TPS,
        },
    }
    if platform == "discrete":
        budgets["usable_vram_gb"] = usable_vram_gb(report)
        budgets["spill_budget_gb"] = ram_budget_gb(report)
        budgets["context_tier"] = context_tier(budgets["usable_vram_gb"])
    elif platform == "uma":
        budgets["pool_budget_gb"] = pool_budget_gb(report)
        budgets["context_tier"] = context_tier(budgets["pool_budget_gb"])
    else:
        budgets["spill_budget_gb"] = ram_budget_gb(report)
        budgets["context_tier"] = context_tier(0.0)
    return budgets


_BW_LINE_RE = re.compile(r"ram_bw_gbs=([0-9]+(?:\.[0-9]+)?)")


def _parse_ram_bw(output: str) -> Optional[float]:
    match = _BW_LINE_RE.search(output or "")
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:  # pragma: no cover — regex guarantees a float
        return None
    # A probe that reports zero or an absurd number failed, not measured.
    if not 0.5 <= value <= 1000.0:
        return None
    return value


def ram_bandwidth_gbs() -> Optional[float]:
    """Measured achievable system-RAM bandwidth (GB/s), once per process.

    The platform is boot-static — memory modules cannot change without a full
    power-down — so ONE measurement attempt is all we ever spend: success is
    cached for the lifetime of the control plane, and a failed/absent probe is
    remembered too (a retry loop would re-run a hanging or broken binary on
    every hardware refresh while holding the collect lock, stalling every
    request behind it). The first call happens during startup's first
    hardware collection; the probe itself takes well under a second.
    """
    global _BW_CACHE, _BW_COLLECTED
    with _BW_LOCK:
        if _BW_COLLECTED:
            return _BW_CACHE
        binary = shutil.which("lemonseed-ram-bw")
        value: Optional[float] = None
        if binary:
            try:
                out = subprocess.check_output(
                    [binary], text=True, stderr=subprocess.DEVNULL, timeout=10
                )
                value = _parse_ram_bw(out)
            except (
                OSError,
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
            ):
                value = None
        if value is not None:
            _BW_CACHE = value
        # Absent or failed: remember the attempt anyway. A later boot gets a
        # fresh try; this process does not re-probe.
        _BW_COLLECTED = True
        return value


def memory_modules() -> list[dict[str, Any]]:
    """Per-DIMM facts for the Info-for-Nerds box and calibration notes.

    Boot-static; lshw may be absent (unit tests, minimal profiles) — an empty
    list is then correct, not an error. SMBIOS reports the *configured* rate:
    without XMP/EXPO a faster kit runs at JEDEC default.
    """
    global _DIMM_CACHE, _DIMM_COLLECTED
    with _DIMM_LOCK:
        if _DIMM_COLLECTED:
            return list(_DIMM_CACHE)
        modules: list[dict[str, Any]] = []
        lshw = shutil.which("lshw")
        if lshw:
            try:
                out = subprocess.check_output(
                    [lshw, "-class", "memory", "-json"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                )
                modules = _parse_lshw_memory(out)
            except (
                OSError,
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
                ValueError,
            ):
                modules = []
        if modules:
            _DIMM_CACHE = modules
            _DIMM_COLLECTED = True
        return list(modules)


def _parse_lshw_memory(output: str) -> list[dict[str, Any]]:
    """Flatten lshw -class memory -json banks into {slot,size_gb,speed_mts}.

    lshw 02.18+ may emit concatenated JSON objects (one per bus class); decode
    with raw_decode until the string is consumed instead of strict json.load.
    """
    import json

    decoder = json.JSONDecoder()
    idx = 0
    modules: list[dict[str, Any]] = []
    while idx < len(output):
        stripped = output[idx:]
        if not stripped.strip():
            break
        try:
            obj, consumed = decoder.raw_decode(stripped)
        except ValueError:
            break
        idx += consumed
        nodes = obj if isinstance(obj, list) else [obj]
        for node in nodes:
            if not isinstance(node, dict) or "children" not in node:
                continue
            for bank in node["children"] or []:
                if not isinstance(bank, dict) or not bank.get("id", "").startswith("bank"):
                    continue
                size_gb = 0.0
                raw_size = str(bank.get("size") or "0")
                # lshw -json reports size in bytes (integer) on modern builds.
                try:
                    size_gb = round(float(raw_size) / (1024 ** 3), 2)
                except ValueError:
                    # Older builds use human strings like "8GiB".
                    match = re.search(r"([0-9.]+)\s*GiB", str(bank.get("size") or ""))
                    if match:
                        size_gb = float(match.group(1))
                speed_mts = 0
                match = re.search(r"([0-9]+)\s*[MG]T/s", str(bank.get("speed") or bank.get("clock") or ""))
                if match:
                    speed_mts = int(match.group(1))
                modules.append(
                    {
                        "slot": str(bank.get("slot") or bank.get("id") or ""),
                        "size_gb": size_gb,
                        "speed_mts": speed_mts,
                        "type": str(bank.get("description") or "").split()[-1] if bank.get("description") else "",
                    }
                )
    return modules
