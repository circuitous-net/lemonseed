"""Hardware inventory for M5 catalog planning."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.request import Request, urlopen

import budgets

LEMOND_ENV_FILE = Path("/var/lib/lemonseed/lemonade/lemond.env")
HARDWARE_CACHE = Path("/run/appliance/hardware.json")
MODELS_DIR = Path("/var/lib/lemonseed/models")

# GPU inventory is static for the lifetime of a boot — GPUs cannot appear or
# disappear without a reboot. We therefore probe lemond's /v1/system-info (and
# nvidia-smi for NVIDIA capacity, which 46.2's devices schema does not carry)
# exactly once per boot and serve every later collect_hardware() call from the
# cache. Without this, the portal's 5s /api/status poll + settings page reload
# would re-run nvidia-smi on an AMD box (where it fails and spams the console)
# on every poll.
_GPU_LOCK = threading.Lock()
_GPU_CACHE: list[dict[str, Any]] = []
_GPU_COLLECTED = False


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def lemonade_api_key() -> str:
    raw = _read_text(LEMOND_ENV_FILE)
    if not raw:
        return ""
    for line in raw.splitlines():
        if line.startswith("LEMONADE_API_KEY="):
            return line.removeprefix("LEMONADE_API_KEY=")
    return ""


def lemonade_admin_api_key() -> str:
    """The lemond ADMIN key, falling back to the regular one.

    lemond gates mutating endpoints — /v1/load with explicit backend
    arguments (the M10 context tiers always send -ctk/-ctv) among them — on
    admin authorization. Images provision both keys in lemond.env; older
    ones only carry the plain key, which keeps working for everything the
    control plane did before M10.
    """
    raw = _read_text(LEMOND_ENV_FILE)
    if not raw:
        return ""
    for line in raw.splitlines():
        if line.startswith("LEMONADE_ADMIN_API_KEY="):
            return line.removeprefix("LEMONADE_ADMIN_API_KEY=")
    return lemonade_api_key()


def _lemond_get(path: str, timeout: float = 3.0) -> Optional[dict[str, Any]]:
    key = lemonade_api_key()
    if not key:
        return None
    try:
        req = Request(
            f"http://127.0.0.1:13305{path}",
            headers={"Authorization": f"Bearer {key}"},
        )
        with urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _cpu_info() -> dict[str, Any]:
    name = "unknown"
    cores = 0
    threads = 0
    try:
        out = subprocess.check_output(["lscpu"], text=True, stderr=subprocess.DEVNULL, timeout=5)
        for line in out.splitlines():
            if line.startswith("Model name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("CPU(s):") and "NUMA" not in line:
                try:
                    threads = int(line.split(":", 1)[1].strip().split()[0])
                except ValueError:
                    pass
            elif line.startswith("Core(s) per socket:"):
                try:
                    per = int(line.split(":", 1)[1].strip())
                    socks = 1
                    for l2 in out.splitlines():
                        if l2.startswith("Socket(s):"):
                            socks = int(l2.split(":", 1)[1].strip())
                            break
                    cores = per * socks
                except ValueError:
                    pass
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass
    if not cores and threads:
        cores = threads
    return {"name": name, "cores": cores, "threads": threads}


def _mem_total_gb() -> float:
    try:
        raw = Path("/proc/meminfo").read_text(encoding="utf-8")
        for line in raw.splitlines():
            if line.startswith("MemTotal:"):
                kb = int(line.split()[1])
                # Round to the nearest whole GiB: MemTotal is always below the
                # installed DIMM size (kernel reservation, PCIe/VA space, iGPU
                # GTT carve-out), and 8 GiB boxes report ~7.6–7.7. Nearest-GB
                # keeps fit floors honest without over-crediting.
                return float(round(kb / (1024 * 1024)))
    except (OSError, ValueError):
        pass
    return 0.0


def _nvidia_gpus_smi() -> list[dict[str, Any]]:
    """NVIDIA capacity fallback: 46.2's devices.nvidia_gpu carries no memory
    size, so nvidia-smi fills the planner budget (and serves as the whole GPU
    inventory when lemond is unreachable)."""
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.total,driver_version",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=8,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return []
    gpus: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            idx = int(parts[0])
            vram_mib = float(parts[2])
        except ValueError:
            continue
        gpus.append(
            {
                "index": idx,
                "name": parts[1],
                "vram_gb": round(vram_mib / 1024.0, 2),
                "driver_version": parts[3],
                "vendor": "nvidia",
            }
        )
    return gpus


def _gpus_from_system_info(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize 46.2's devices schema into the planner's GPU list.

    `amd_gpu` entries carry two memory numbers: `vram_gb` (the dedicated
    carve, tiny on APUs) and `virtual_mem_gb` (GTT / shared-memory budget).
    The planner must budget against virtual_mem_gb — that is what a model can
    actually residency-fit into. NVIDIA entries in 46.2 carry no capacity at
    all; nvidia-smi fills it in _collect_gpus.
    """
    devices = info.get("devices") or {}
    out: list[dict[str, Any]] = []
    for vendor, key in (("amd", "amd_gpu"), ("nvidia", "nvidia_gpu")):
        entries = devices.get(key) or []
        if not isinstance(entries, list):
            continue
        for gpu in entries:
            if not isinstance(gpu, dict):
                continue
            # Skip placeholder entries (lemond reports one with
            # available=false when the vendor's GPU is absent).
            if not gpu.get("available", True):
                continue
            if vendor == "amd":
                budget = float(gpu.get("virtual_mem_gb") or 0) or float(gpu.get("vram_gb") or 0)
            else:
                budget = float(gpu.get("vram_gb") or 0)
            out.append(
                {
                    "index": int(gpu.get("index") or len([g for g in out if g["vendor"] == vendor])),
                    "name": str(gpu.get("name") or f"{vendor} GPU".upper()),
                    "vram_gb": round(budget, 2),
                    "driver_version": str(gpu.get("driver_version") or ""),
                    "family": str(gpu.get("family") or ""),
                    "integrated": bool(gpu.get("integrated", False)),
                    "compute_capability": str(gpu.get("compute_capability") or ""),
                    "vendor": vendor,
                    "available": True,
                }
            )
    return out


def _collect_gpus() -> list[dict[str, Any]]:
    """Probe external tools once per boot and cache the GPU inventory.

    Safe to call from any thread: the first caller does the (slow) probe and
    every later caller returns the cached result. lemond system-info is still
    fetched fresh each time (it is a cheap localhost HTTP call and reflects
    live model/backend state), but the GPU *inventory* is boot-static.

    An empty result is NOT cached: at first boot the GPU driver (nvidia-smi,
    Vulkan ICD) may not be ready when the CP starts. Caching an empty list
    would permanently hide the GPU. We re-probe until a GPU is found or the
    system has been up long enough that the driver will not appear late.
    """
    global _GPU_CACHE, _GPU_COLLECTED
    with _GPU_LOCK:
        if _GPU_COLLECTED:
            return list(_GPU_CACHE)
        system_info = _lemond_get("/v1/system-info", timeout=5.0)
        healthy = isinstance(system_info, dict) and bool(system_info)
        info = system_info if healthy else {}
        # 46.2 enumerates both vendors in one system-info call — the vendor
        # lists are disjoint, so no cross-source de-duplication is needed.
        gpus = _gpus_from_system_info(info) or _nvidia_gpus_smi()
        # Fill NVIDIA capacity lemond does not report (matched by index; both
        # enumerations list the same cards in the same order).
        if any(g["vendor"] == "nvidia" and not g.get("vram_gb") for g in gpus):
            for smi_gpu in _nvidia_gpus_smi():
                for g in gpus:
                    if (
                        g["vendor"] == "nvidia"
                        and not g.get("vram_gb")
                        and int(g.get("index") or 0) == smi_gpu["index"]
                    ):
                        g["vram_gb"] = smi_gpu["vram_gb"]
                        g["driver_version"] = g.get("driver_version") or smi_gpu["driver_version"]
        _GPU_CACHE = gpus
        # Only cache a non-empty result. An empty result means the driver may
        # not be ready yet (first boot race); re-probe on the next call.
        if gpus:
            _GPU_COLLECTED = True
        return list(gpus)


def refresh_gpus() -> list[dict[str, Any]]:
    """Force a fresh GPU probe (used once at CP startup after boot)."""
    global _GPU_CACHE, _GPU_COLLECTED
    with _GPU_LOCK:
        _GPU_COLLECTED = False
    return _collect_gpus()


def _disk_free(path: Path) -> dict[str, int]:
    try:
        usage = shutil.disk_usage(path if path.exists() else path.parent)
        return {
            "path": str(path),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
        }
    except OSError:
        return {"path": str(path), "total_bytes": 0, "used_bytes": 0, "free_bytes": 0}


_HARDWARE_TTL_S = 10.0

# collect_hardware() proxies lemond's /v1/system-info, which is the slow
# round-trip on a busy box — and every picker GET/poll used to pay it. A short
# TTL serves bursts of portal polls from one probe; hardware itself barely
# changes at runtime (GPUs are already cached for the boot), so 10 s of staleness
# is invisible. Tests pass max_age=0 or call invalidate_hardware_cache().
_HW_LOCK = threading.Lock()
_HW_CACHE: Optional[dict[str, Any]] = None
_HW_CACHED_AT = 0.0


def invalidate_hardware_cache() -> None:
    global _HW_CACHE, _HW_CACHED_AT
    with _HW_LOCK:
        _HW_CACHE = None
        _HW_CACHED_AT = 0.0


def collect_hardware(max_age: float = _HARDWARE_TTL_S) -> dict[str, Any]:
    """Build the hardware report, serving a burst of calls from one probe."""
    global _HW_CACHE, _HW_CACHED_AT
    now = time.monotonic()
    with _HW_LOCK:
        if (
            max_age > 0
            and _HW_CACHE is not None
            and (now - _HW_CACHED_AT) < max_age
        ):
            return copy.deepcopy(_HW_CACHE)
        report = _collect_hardware_uncached()
        _HW_CACHE = report
        _HW_CACHED_AT = now
    return copy.deepcopy(report)


def _collect_hardware_uncached() -> dict[str, Any]:
    system_info = _lemond_get("/v1/system-info", timeout=5.0)
    healthy = isinstance(system_info, dict) and bool(system_info)
    info = system_info if healthy else {}

    gpus = _collect_gpus()
    cpu = _cpu_info()
    # Prefer lemond CPU fields when present.
    dev_cpu = (info.get("devices") or {}).get("cpu") or {}
    if isinstance(dev_cpu, dict) and dev_cpu.get("available"):
        cpu = {
            "name": str(dev_cpu.get("name") or cpu["name"]),
            "cores": int(dev_cpu.get("cores") or cpu["cores"] or 0),
            "threads": int(dev_cpu.get("threads") or cpu["threads"] or 0),
            "family": str(dev_cpu.get("family") or ""),
        }

    lemond: dict[str, Any] = {"healthy": healthy}
    if healthy:
        # Lemonade owns this schema — pass it through rather than inventing fields.
        lemond["system_info"] = info

    return {
        "cpu": cpu,
        "ram_gb": _mem_total_gb(),
        "gpus": gpus,
        "models_storage": _disk_free(MODELS_DIR),
        # M10 fit/speed inputs (MODEL-SPEED-BIAS): measured RAM bandwidth and
        # DIMM facts ride in the persisted report so /run/appliance/
        # hardware.json is the one place downstream math reads. Both are
        # boot-cached inside budgets.py — cheap to call every refresh.
        "memory_bandwidth_gbs": budgets.ram_bandwidth_gbs(),
        "memory_modules": budgets.memory_modules(),
        "lemond": lemond,
    }


def persist_hardware(report: dict[str, Any]) -> None:
    try:
        HARDWARE_CACHE.parent.mkdir(parents=True, exist_ok=True)
        # A unique temp name per call: two threads can legitimately persist
        # concurrently (the chat worker and an /api/hardware GET), and a
        # shared .tmp name turns that into rename races — one thread's
        # replace() wins, the other fails with ENOENT on its vanished tmp.
        tmp = HARDWARE_CACHE.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        tmp.replace(HARDWARE_CACHE)
    except OSError as exc:
        print(f"hardware persist: {exc}", flush=True)


def max_gpu_vram_gb(report: dict[str, Any]) -> float:
    gpus = report.get("gpus") or []
    best = 0.0
    for gpu in gpus:
        if isinstance(gpu, dict):
            best = max(best, float(gpu.get("vram_gb") or 0))
    return best


def largest_gpu_index(report: dict[str, Any]) -> Optional[int]:
    """Index of the GPU with the most VRAM, or None if no GPUs."""
    gpus = report.get("gpus") or []
    best_idx: Optional[int] = None
    best_vram = -1.0
    for gpu in gpus:
        if not isinstance(gpu, dict):
            continue
        vram = float(gpu.get("vram_gb") or 0)
        if vram > best_vram:
            best_vram = vram
            try:
                best_idx = int(gpu.get("index"))
            except (TypeError, ValueError):
                best_idx = 0
    return best_idx
