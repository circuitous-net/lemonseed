#!/usr/bin/env python3
"""Timing-log calibration ingest (M10 MODEL-SPEED-BIAS, phase 3).

lemond's usage log (`telemetry.usage_log`, disabled upstream) appends one JSON
line per completed request to `usage-YYYY-MM-DD.jsonl`. Each line carries the
model and — when the backend reports it — `tokens_per_second`. This module
turns those lines into a measured decode rate per model, keyed by a hardware
signature so measurements never leak across boxes (an image restored onto
different hardware must not inherit the old box's numbers).

Measurements relax the conservative RAM-bandwidth gate in catalog classification:
a model with a real measurement above the speed floor is eligible even when its
derived projection falls short. Until logs exist, projections stay unavailable —
nothing here invents numbers.
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import threading
import time
from pathlib import Path
from typing import Any, Optional

# ~0.75 words per LLM output token (subword tokenizers on English prose);
# WPM display conversion, calibrated against real reply word/token ratios.
WORDS_PER_TOKEN = 0.75

# lemond's appliance state dir (nixos/modules/lemond.nix stateDir); the usage
# log writes usage-YYYY-MM-DD.jsonl beneath the configured path.
USAGE_DIR = Path("/var/lib/lemonseed/lemonade/usage")
CALIBRATION_FILE = Path("/run/appliance/model-calibration.json")

# Requests that measure decode speed (skip embeddings/rerank/health probes).
_SPEEDY_REQUESTS = ("chat", "completions", "responses")
_MAX_SAMPLES_PER_MODEL = 50

_LOCK = threading.Lock()
_INGESTING = {"running": False}
_CACHE: dict[str, Any] = {}


def hardware_signature(report: dict[str, Any]) -> str:
    """Stable id of the compute substrate a measurement was taken on."""
    gpus = sorted(
        (str(g.get("vendor") or ""), round(float(g.get("vram_gb") or 0), 1))
        for g in report.get("gpus") or []
        if isinstance(g, dict)
    )
    platform = budgets_platform(report)
    material = json.dumps(
        {"platform": platform, "gpus": gpus, "ram_gb": round(float(report.get("ram_gb") or 0), 1)},
        sort_keys=True,
    )
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def budgets_platform(report: dict[str, Any]) -> str:
    import budgets

    return str(budgets.compute_budgets(report).get("platform"))


def wpm(tps: float) -> int:
    """Decode tokens/sec as reading-speed words per minute."""
    return int(round(float(tps) * WORDS_PER_TOKEN * 60))


def _iter_records(usage_dir: Path):
    """Newest usage file first; within a file, newest last (append order)."""
    try:
        files = sorted(usage_dir.glob("usage-*.jsonl"), reverse=True)
    except OSError:
        return
    for path in files:
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(record, dict):
                        yield record
        except OSError:
            continue


def ingest(usage_dir: Path = USAGE_DIR, report: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Fold the usage log into a measured-tps table and persist it.

    Returns the written snapshot ({"signature", "models", "ingested_at"}).
    """
    if report is None:
        import hardware

        report = hardware.collect_hardware()
    signature = hardware_signature(report)
    per_model: dict[str, list[float]] = {}
    for record in _iter_records(usage_dir):
        if str(record.get("status") or "") != "ok":
            continue
        request = str(record.get("request") or "")
        if not any(request.endswith(r) or r in request for r in _SPEEDY_REQUESTS):
            continue
        tps = record.get("tokens_per_second")
        model = str(record.get("model") or "")
        if (
            not model
            or not isinstance(tps, (int, float))
            or tps <= 0
            or bool(record.get("tokens_estimated"))
        ):
            continue
        per_model.setdefault(model, []).append(float(tps))

    models = {
        model: {
            "tps_median": round(statistics.median(samples), 2),
            "samples": len(samples),
            # Keep the newest half when a model accumulates history.
            "_last": samples[-_MAX_SAMPLES_PER_MODEL:],
        }
        for model, samples in per_model.items()
    }
    snapshot = {
        "signature": signature,
        "ingested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "models": models,
    }
    try:
        CALIBRATION_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CALIBRATION_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(snapshot), encoding="utf-8")
        os.chmod(tmp, 0o644)
        tmp.replace(CALIBRATION_FILE)
    except OSError as exc:
        print(f"calibration persist: {exc}", flush=True)
    with _LOCK:
        _CACHE.clear()
        _CACHE.update(snapshot)
    return snapshot


def measured_tps(model_id: str) -> Optional[float]:
    """Measured decode t/s for a model on this hardware, else None."""
    snapshot = _CACHE or _load_snapshot()
    if not snapshot or snapshot.get("models") is None:
        return None
    entry = (snapshot.get("models") or {}).get(model_id)
    if not isinstance(entry, dict):
        return None
    return entry.get("tps_median")


def _load_snapshot() -> dict[str, Any]:
    try:
        snapshot = json.loads(CALIBRATION_FILE.read_text(encoding="utf-8"))
        import hardware

        if isinstance(snapshot, dict) and snapshot.get("signature") == hardware_signature(
            hardware.collect_hardware()
        ):
            with _LOCK:
                _CACHE.clear()
                _CACHE.update(snapshot)
            return snapshot
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def ensure_ingest_worker() -> None:
    """Fold the usage log in the background; never blocks a request.

    Same pattern as the other boot workers: non-blocking lock + daemon thread.
    """
    with _LOCK:
        if _INGESTING["running"]:
            return
        _INGESTING["running"] = True

    def _run() -> None:
        try:
            ingest()
        except Exception as exc:  # noqa: BLE001 — service boundary
            print(f"calibration ingest: {exc}", flush=True)
        finally:
            with _LOCK:
                _INGESTING["running"] = False

    threading.Thread(target=_run, name="calibration-ingest", daemon=True).start()
