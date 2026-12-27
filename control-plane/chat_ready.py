"""Background catalog pull/load and chat-ready state for the portal."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

import catalog
from catalog import plan_model, select_backend
from hardware import (
    MODELS_DIR,
    collect_hardware,
    largest_gpu_index,
    lemonade_api_key,
    persist_hardware,
)
from health import model_weights_resident, probe_gpu_readiness
from lemond_client import get_client
from model_store import ensure_model_space

# How long one prepare pass waits inside the thread for GPU dependencies
# (driver stack + uvm/node state) before handing control back to the poll
# loop, which re-drives prepare on the next portal tick.
_GPU_DEPENDENCY_WAIT_SEC = 120
_GPU_DEPENDENCY_POLL_SEC = 5

CHAT_READY_FILE = Path("/var/lib/lemonseed/chat-ready.json")
SETUP_COMPLETE_FILE = Path("/etc/appliance-setup-complete")
# Written by the amdgpu-kernel-params service just before it reboots to
# apply the GPU memory split; deleted by CP at startup (stale after boot).
REBOOT_PENDING_FILE = Path("/var/lib/lemonseed/reboot-pending.json")

# Spawn lock is only for starting the worker thread — never hold it across pull/load.
_spawn_lock = threading.Lock()
# Prepare lock serializes pull/load; acquire non-blocking so HTTP never waits on it.
_prepare_lock = threading.Lock()
_worker: Optional[threading.Thread] = None
_state_lock = threading.Lock()

# A verified-ready model is NOT re-verified on every UI poll: the chat status
# endpoint kicks a prepare pass each time, and without this gate every ~2 s
# produced a full verify completion (a real 1-token LLM turn) forever. While
# the snapshot says ready we only re-check this often; anything else
# (choice change, lemond restart, download state) re-kicks immediately.
_READY_REVERIFY_SECS = 300.0
_last_ready_pass: float = 0.0


def _stamp_ready() -> None:
    global _last_ready_pass
    _last_ready_pass = time.monotonic()

# Consecutive load/verify failures for the SAME model before we stop retrying.
# lemond's backend watchdog restarts a crashing llamacpp process forever; without
# this cap the CP would re-verify and re-queue the same model in a tight loop.
# The count resets whenever a different model is prepared or a verify succeeds.
_MAX_VERIFY_FAILURES = 3
_verify_failures: dict[str, int] = {}
_verify_failures_lock = threading.Lock()

# A model that has been given up on (terminal load/verify failure) is not
# re-loaded until the user makes a new choice or the hardware reference changes.
# Without this gate, every /api/chat poll would respawn the worker and re-issue
# the same failing `lemonade load` forever (lemond's own Router also retries
# internally, so the loop is visible even without our re-queue).
_gave_up_models: dict[str, str] = {}  # model_id -> hardware_ref that failed
_gave_up_lock = threading.Lock()

# Active lemond download job id ("model:<name>") — cancelled over
# /v1/downloads/control when the user switches model so we don't finish
# downloading a model the user no longer wants.
_pull_job: Optional[str] = None
_pull_lock = threading.Lock()
# What the prepare pass is doing while it holds the prepare lock: "pull",
# "load", or "" (planning, state writes, the readiness verify). Plain str
# assignment is atomic, and the writer always holds the lock, so the power
# interlock reads it without taking anything.
_prepare_phase = ""
# Set by cancel_active_pull so the worker can distinguish a user-initiated
# cancellation from a genuine pull failure (and skip the retry counter).
_pull_cancelled = threading.Event()

# Pull-job poll cadence and overall ceiling. The job lives in lemond's
# registry, so polling is cheap and survives CP restarts.
_PULL_POLL_SEC = 2.0
_PULL_TIMEOUT_SEC = 3600


def _gave_up(model_id: str, href: Any) -> bool:
    """True when `model_id` has a terminal failure on this hardware."""
    with _gave_up_lock:
        return _gave_up_models.get(model_id) == repr(href)


def _mark_gave_up(model_id: str, href: Any) -> None:
    with _gave_up_lock:
        _gave_up_models[model_id] = repr(href)


def _check_hardware_change(href: Any) -> None:
    """If the hardware reference changed, clear give-up decisions (a model that
    failed on the old GPU may load fine on the new one)."""
    with _gave_up_lock:
        current = repr(href)
        # If any stored ref differs from current, hardware changed — clear all.
        if any(ref != current for ref in _gave_up_models.values()):
            _gave_up_models.clear()


def _clear_gave_up(model_id: str) -> None:
    with _gave_up_lock:
        _gave_up_models.pop(model_id, None)


def clear_gave_up() -> None:
    """Clear all give-up decisions (called when the user makes a new model choice)."""
    with _gave_up_lock:
        _gave_up_models.clear()


def cancel_active_pull() -> None:
    """Cancel the in-flight lemond download job so a model switch takes effect
    immediately.

    Safe to call when no pull is active (no-op). The worker thread sees the
    cancelled flag, stops polling without counting a failure against the retry
    cap, and best-effort removes the terminal job from lemond's registry; the
    next ``ensure_chat_worker`` call (from the updated choice) starts a fresh
    pull for the new model.
    """
    _pull_cancelled.set()
    with _pull_lock:
        job = _pull_job
    if job:
        client = get_client()
        if client is not None:
            # cancel → worker unwinds; remove drops it from the registry. A
            # remove of a still-running job degrades to a second cancel, which
            # is harmless — we only send remove after the poll loop exits.
            client.download_control(job, "cancel")
        print("chat-ready: cancelled active model pull (user switched model)", flush=True)


def _default_state() -> dict[str, Any]:
    return {
        "state": "idle",
        "progress": 0,
        "message": "",
        "workflow": "Getting ready",
        "task": "",
        "model_id": None,
        "display_name": None,
        "reason": None,
        "error": None,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def read_chat_ready() -> dict[str, Any]:
    try:
        raw = CHAT_READY_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return _default_state()


def write_chat_ready(payload: dict[str, Any]) -> None:
    payload = dict(payload)
    payload["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with _state_lock:
        try:
            CHAT_READY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = CHAT_READY_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o640)
            tmp.replace(CHAT_READY_FILE)
        except OSError as exc:
            print(f"chat-ready persist: {exc}", flush=True)


def chat_snapshot() -> dict[str, Any]:
    """Portal/API view of chat readiness; reconcile file state with lemond load."""
    state = read_chat_ready()
    if _reboot_pending():
        # The box is about to reboot. The wording depends on who queued it:
        # the GPU memory split service names its reason; a portal reboot is
        # just a reboot (bare-metal review — the GPU text showed for plain
        # reboots and read as a holdover).
        try:
            marker = json.loads(REBOOT_PENDING_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = {}
        message = (
            "Rebooting to apply GPU memory settings…"
            if marker.get("reason") == "amdgpu-kernel-params"
            else "The appliance is rebooting…"
        )
        state = {
            "state": "rebooting",
            "progress": 0,
            "message": message,
            "workflow": "Rebooting",
            "task": message,
            "model_id": None,
            "display_name": None,
            "reason": None,
            "error": None,
        }
    model_id = state.get("model_id")
    if (
        state.get("state") == "ready"
        and isinstance(model_id, str)
        and model_id
        and not _model_is_loaded(model_id)
    ):
        # Stale ready after lemond restart — kick reload without blocking callers.
        label = state.get("display_name") or model_id
        state = {
            **state,
            "state": "preparing",
            "progress": 70,
            "message": f"Reloading {label}…",
            "workflow": "Reloading the Large Language Model",
            "task": f"Reloading {label}",
            "error": None,
        }
        write_chat_ready(state)
        ensure_chat_worker()
    if (
        state.get("state") == "preparing"
        and isinstance(model_id, str)
        and model_id
        and _model_is_loaded(model_id)
    ):
        # Inverse reconciliation (BM-3 feedback): lemond has the requested
        # weights resident but the worker's progress file still says
        # preparing — the load-only switch path parks at a static 75% with
        # nothing writing again until verify completes, so every client sits
        # on a frozen bar. When lemond itself reports loaded, that IS the
        # completion signal: override to ready/100 and persist it.
        label = state.get("display_name") or model_id
        state = {
            **state,
            "state": "ready",
            "progress": 100,
            "message": f"{label} is loaded for local chat.",
            "workflow": "Ready",
            "task": "Ready",
            "error": None,
        }
        write_chat_ready(state)
    # Ensure structured progress fields for the shell bubble.
    if "workflow" not in state:
        state["workflow"] = _workflow_for_state(str(state.get("state") or "idle"))
    if "task" not in state:
        state["task"] = str(state.get("message") or "")
    return state


def _workflow_for_state(state: str) -> str:
    if state in ("ready",):
        return "Ready"
    if state == "awaiting-choice":
        return "Choose a model"
    if state in ("not-ready", "error"):
        return "Local chat unavailable"
    return "Preparing the Large Language Model"


def in_flight_work() -> Optional[str]:
    """A plain-language description of work a reboot would ruin, else ``None``.

    Asked by the power controls before rebooting: a model download killed
    half-way leaves a truncated weights file that the next boot will try to
    load. Reads ``Lock.locked()`` and the job-id marker only, so the HTTP
    handler that asks can never end up waiting behind the work it is asking
    about.

    The prepare lock alone is not the test (bare-metal review): the pass holds
    it through the *readiness verify* too, which is a read — refusing to reboot
    there made the buttons fail right after boot while the model was already
    serving. Only the phases that write the weights volume or flip the serving
    model are ruinable.
    """
    if _prepare_lock.locked():
        if _prepare_phase == "pull":
            return "the Large Language Model is being downloaded"
        if _prepare_phase == "load":
            return "the Large Language Model is being loaded"
    with _pull_lock:
        job = _pull_job
    if job:
        # A download job registered in lemond (e.g. started by a previous CP
        # life) writes the weights volume even without an active prepare pass.
        return "a model download is running"
    return None


def _reboot_pending() -> bool:
    """True while the kernel-params service has queued a reboot (it writes
    this marker right before `systemctl reboot`). The CP deletes it at
    startup, so a stale marker never survives an actual reboot."""
    try:
        return REBOOT_PENDING_FILE.is_file()
    except OSError:
        return False


def _clear_reboot_pending() -> None:
    try:
        REBOOT_PENDING_FILE.unlink()
    except OSError:
        pass


def clear_reboot_pending() -> None:
    """Drop a stale reboot marker (CP startup, tests)."""
    _clear_reboot_pending()


def mark_reboot_pending(reason: str) -> None:
    """Queue the "this box is on its way out" marker, then let the caller reboot.

    Written by the portal's power controls exactly the way
    ``amdgpu-kernel-params.sh`` writes it before its own reboot, so every portal
    poll between the click and the machine disappearing reports ``rebooting``
    instead of looking like the control plane crashed. The CP deletes the marker
    at startup, so it cannot outlive the reboot it describes.

    Failing to write it is not worth cancelling a reboot over: the worst case is
    a progress bar that stops updating, and the person asked for the reboot.
    """
    payload = {
        "state": "rebooting",
        "reason": reason,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        REBOOT_PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
        REBOOT_PENDING_FILE.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"reboot-pending: could not write marker: {exc}", flush=True)


def _user_choice_active(hardware: dict[str, Any], model_id: str) -> bool:
    """True when the user explicitly chose a model (family or exact id) that
    the current plan resolves to — such a pick must survive lemond restarts."""
    try:
        choice = catalog.read_model_choice()
    except Exception:  # noqa: BLE001
        return False
    family = str(choice.get("family") or "auto")
    model = choice.get("model_id")
    if isinstance(model, str) and model:
        # M10: a Smart/Fast switch may legitimately serve a DIFFERENT
        # variant of the pinned family (both downloaded ⇒ silent auto-switch).
        # The pin survives as long as the served model belongs to it.
        try:
            return catalog.same_family(model, model_id)
        except Exception:  # noqa: BLE001 — fall back to exact compare
            return model == model_id
    if family and family != "auto":
        try:
            plan = plan_model(hardware)
        except Exception:  # noqa: BLE001
            return False
        selection = plan.get("selection") if isinstance(plan, dict) else None
        return bool(selection) and selection.get("id") == model_id
    return False


def _auto_plan_stale(hardware: dict[str, Any]) -> bool:
    """True when no user model choice is stored and the automatic plan now
    picks a different model than the one lemond has loaded. Used to re-plan
    after a hardware upgrade; user choices always win."""
    try:
        choice = catalog.read_model_choice()
    except Exception:  # noqa: BLE001
        return False
    if str(choice.get("family") or "auto") != "auto":
        return False
    if isinstance(choice.get("model_id"), str) and choice.get("model_id"):
        return False
    current = read_chat_ready().get("model_id")
    try:
        plan = plan_model(hardware, loaded_model=current or None)
    except Exception:  # noqa: BLE001
        return False
    selection = plan.get("selection") if isinstance(plan, dict) else None
    if not isinstance(selection, dict):
        return False
    current = read_chat_ready().get("model_id")
    planned = selection.get("id")
    return bool(current) and current != planned


def _client_or_raise() -> Any:
    client = get_client()
    if client is None:
        raise RuntimeError("lemond client unavailable (SDK missing?)")
    return client


def _pull_progress(payload: dict[str, Any]) -> tuple[bool, int]:
    """Overall progress of a download-job snapshot.

    ``percent`` is per-file; the whole-download fraction is cumulative bytes
    over the expected total when lemond knows it. Returns (terminal, pct).
    """
    status = str(payload.get("status") or "")
    if status == "completed" or payload.get("complete"):
        return True, 100
    # Resume credit: a re-pull counts bytes already on disk separately from
    # newly-fetched ones — cumulative alone can then never reach the total
    # (BM-2: stalled at 95% with ~5% pre-existing). Sum both candidates and
    # cap sensibly.
    total = payload.get("total_download_size")
    cum = payload.get("cumulative_bytes_downloaded") or 0
    prev = payload.get("bytes_previously_downloaded") or 0
    if isinstance(total, int) and total > 0:
        done = sum(v for v in (cum, prev) if isinstance(v, int) and v > 0)
        return False, min(99, int(100 * done / total))
    pct = payload.get("percent")
    if isinstance(pct, (int, float)):
        return status in ("cancelled", "error"), min(99, int(pct))
    return False, 0


def _run_lemonade_pull(model_id: str, progress_cb: Any = None) -> None:
    """Download `model_id` as a server-owned lemond job; raise on failure.

    The pull is started with ``{stream: true, subscribe: false}`` so it lands
    in GET /v1/downloads immediately (the defaults block until completion and
    never surface a job — see LEMONADE-26.md "P2 pre-flight verification").
    `progress_cb(pct)` fires on each poll with an overall 0-100 percentage
    that is monotonic (BM-2: resume credit + multi-file totals made the raw
    fraction stall and regress). A user-initiated cancel raises
    RuntimeError("pull cancelled…"), which the caller treats as non-failure.
    """
    global _pull_job
    client = _client_or_raise()
    snapshot, err = client.start_pull(model_id)
    if snapshot is None:
        raise RuntimeError(f"model download failed to start: {err}")
    job_id = str(snapshot.get("id") or f"model:{model_id}")
    with _pull_lock:
        _pull_job = job_id
    deadline = time.monotonic() + _PULL_TIMEOUT_SEC
    best_pct = 0
    empty_polls = 0
    try:
        while True:
            if _pull_cancelled.is_set():
                client.download_control(job_id, "cancel")
                raise RuntimeError("pull cancelled (model switched)")
            jobs = [j for j in client.downloads() if isinstance(j, dict) and j.get("id") == job_id]
            payload = jobs[0] if jobs else None
            if payload is None:
                # The job vanished from the registry without a terminal state
                # we observed (lemond prunes completed jobs). Decide by fact,
                # not by the stale snapshot: did the weights actually land?
                empty_polls += 1
                if _model_is_downloaded(model_id):
                    best_pct = 100
                    break
                if empty_polls > 3:
                    # Genuinely gone and nothing downloaded — start over once;
                    # lemond may have dropped it on a transient error.
                    snapshot, err = client.start_pull(model_id)
                    if snapshot is None:
                        raise RuntimeError(f"model download failed to restart: {err}")
                    empty_polls = 0
            else:
                empty_polls = 0
                terminal, pct = _pull_progress(payload)
                best_pct = max(best_pct, pct)
                if progress_cb is not None and not terminal:
                    try:
                        progress_cb(best_pct)
                    except Exception:  # noqa: BLE001 — a UI write must never kill the pull
                        pass
                status = str(payload.get("status") or "")
                running = bool(payload.get("running"))
                if terminal and not running:
                    client.download_control(job_id, "remove")
                    return
                if status == "error" and not running:
                    detail = str(payload.get("error") or "download failed")
                    try:
                        client.download_control(job_id, "remove")
                    except Exception:  # noqa: BLE001 — registry hygiene only
                        pass
                    raise RuntimeError(f"model download failed: {detail}")
                if status == "cancelled":
                    # Cancelled by someone else (another client); not our failure.
                    _pull_cancelled.set()
                    raise RuntimeError("pull cancelled (model switched)")
            if time.monotonic() >= deadline:
                client.download_control(job_id, "cancel")
                raise RuntimeError(f"model download timed out after {_PULL_TIMEOUT_SEC}s")
            time.sleep(_PULL_POLL_SEC)
    finally:
        with _pull_lock:
            if _pull_job == job_id:
                _pull_job = None
    # Success: one last monotonic bump so the UI lands on 100, not 95.
    if progress_cb is not None:
        try:
            progress_cb(100)
        except Exception:  # noqa: BLE001
            pass


def _was_pull_cancelled() -> bool:
    """True when the pull was killed by cancel_active_pull (user switched model)."""
    return _pull_cancelled.is_set()


def _lemonade_load(
    model_id: str,
    backend: str,
    ctx_size: Any,
    llamacpp_args: Optional[str] = None,
) -> tuple[bool, str]:
    """POST /v1/load with the planner's backend and any catalog context size."""
    client = _client_or_raise()
    return client.load_model(
        model_id,
        backend=backend,
        ctx_size=int(ctx_size) if isinstance(ctx_size, int) and ctx_size > 0 else None,
        llamacpp_args=llamacpp_args,
    )


def _load_options(selection: dict[str, Any], hardware: dict[str, Any]) -> dict[str, Any]:
    """M10 context tiers for this selection (floor window + KV dtypes)."""
    try:
        return catalog.load_options_for(dict(selection), hardware)
    except Exception as exc:  # noqa: BLE001 — never block loading on math
        print(f"chat-ready: load options fallback ({exc})", flush=True)
        return {
            "ctx_size": selection.get("ctx_size"),
            "llamacpp_args": None,
            "below_floor": False,
            "placement": None,
        }


def _lemonade_unload(name: str) -> tuple[bool, str]:
    """POST /v1/unload {model_name}; returns (ok, detail)."""
    client = get_client()
    if client is None:
        return False, "lemond client unavailable"
    ok = client.unload_model(name)
    return ok, "" if ok else f"unload of {name} failed"


def _choice_changed(model_id: str) -> bool:
    """True when the persisted model choice no longer resolves to *model_id*."""
    try:
        choice = catalog.read_model_choice()
    except Exception:  # noqa: BLE001
        return False
    chosen_model = choice.get("model_id")
    if isinstance(chosen_model, str) and chosen_model:
        return chosen_model != model_id
    # Family-level choice: re-plan and see if we still land on the same model.
    # plan_model() honors the stored family choice internally (resolve_plan_choice),
    # so the family does not need to be read again here.
    try:
        hardware = collect_hardware()
        plan = plan_model(hardware)
    except Exception:  # noqa: BLE001
        return False
    selection = plan.get("selection") if isinstance(plan, dict) else None
    if not isinstance(selection, dict):
        return True  # can't confirm — treat as changed (safe: skip the load)
    return str(selection.get("id") or "") != model_id


def _health() -> dict[str, Any]:
    key = lemonade_api_key()
    if not key:
        return {}
    try:
        req = Request(
            "http://127.0.0.1:13305/v1/health",
            headers={"Authorization": f"Bearer {key}"},
        )
        with urlopen(req, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _loaded_model_names(health: Optional[dict[str, Any]] = None) -> set[str]:
    """Names currently resident in lemond (not merely downloaded)."""
    data = health if health is not None else _health()
    names: set[str] = set()
    single = data.get("model_loaded")
    if isinstance(single, str) and single:
        names.add(single)
    multi = data.get("all_models_loaded")
    if isinstance(multi, list):
        for entry in multi:
            if isinstance(entry, str) and entry:
                names.add(entry)
            elif isinstance(entry, dict):
                for key in ("model_name", "model", "id", "name"):
                    value = entry.get(key)
                    if isinstance(value, str) and value:
                        names.add(value)
                        break
    return names


def _model_is_loaded(model_id: str) -> bool:
    return model_id in _loaded_model_names()


def _model_is_downloaded(model_id: str) -> bool:
    """True when lemond reports the model's weights already on disk.

    ``GET /v1/models/{id}`` carries a ``downloaded`` flag, which is the cheap way
    to skip ``lemonade pull`` after a reboot. Pulling a cached model transfers no
    bytes but still re-hashes the whole file (~90 s for a 7 GB GGUF), which the
    portal reported as a download that was never happening. Fails closed: when
    lemond is unreachable we take the slow but certain path.
    """
    key = lemonade_api_key()
    if not key:
        return False
    try:
        req = Request(
            f"http://127.0.0.1:13305/v1/models/{quote(model_id, safe='')}",
            headers={"Authorization": f"Bearer {key}"},
        )
        with urlopen(req, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return False
    return isinstance(payload, dict) and bool(payload.get("downloaded"))


def _wait_for_gpu_dependencies(hardware: dict[str, Any]) -> bool:
    """True when the detected dGPU's driver stack is ready for loads.

    Bounded wait inside this prepare pass (progress published each poll);
    on timeout returns False and hands control back — the next
    ensure_chat_worker tick (every portal poll) re-drives prepare, so the
    household sees 'Waiting for the GPU…' until dependencies go green,
    never a silent CPU fallback.
    """
    budget = time.monotonic() + _GPU_DEPENDENCY_WAIT_SEC
    detail = ""
    while True:
        ok, detail = probe_gpu_readiness(hardware.get("gpus"))
        if ok:
            return True
        if time.monotonic() >= budget:
            break
        write_chat_ready(
            _progress_payload(
                state="preparing",
                progress=70,
                message=f"Waiting for the GPU to become ready… ({detail})",
                workflow="Preparing local chat",
                task="GPU driver initialization",
                model_id=None,
                display=None,
                reason=None,
                error=None,
                plan=None,
                href=_hardware_ref(hardware),
            )
        )
        time.sleep(_GPU_DEPENDENCY_POLL_SEC)
    print(f"chat-ready: GPU dependencies still pending after wait: {detail}", flush=True)
    return False


def _unload_other_models(
    model_id: str, health_snapshot: Optional[dict[str, Any]] = None
) -> None:
    """Unload any resident models other than `model_id`.

    lemond refuses to load a new pinned model while another pinned model is
    resident, so an intentional model switch must evict the old one first.
    """
    for name in sorted(_loaded_model_names(health_snapshot)):
        if name == model_id:
            continue
        ok, detail = _lemonade_unload(name)
        if not ok:
            print(f"chat-ready unload {name}: {detail}", flush=True)


def _record_verify_failure(model_id: str) -> int:
    """Count consecutive load/verify failures for `model_id`; reset others."""
    with _verify_failures_lock:
        if model_id in _verify_failures:
            _verify_failures[model_id] += 1
        else:
            _verify_failures.clear()
            _verify_failures[model_id] = 1
        return _verify_failures[model_id]


def _record_load_failure(model_id: str) -> int:
    """Count consecutive load failures (pull/load/health) for `model_id`."""
    with _verify_failures_lock:
        if model_id in _verify_failures:
            _verify_failures[model_id] += 1
        else:
            _verify_failures.clear()
            _verify_failures[model_id] = 1
        return _verify_failures[model_id]


def _record_verify_success(model_id: str) -> None:
    with _verify_failures_lock:
        _verify_failures.pop(model_id, None)
    with _lemond_restart_lock:
        _lemond_restarted.discard(model_id)


# Set(model_id) of lemond restarts already spent this failure cycle. A
# daemon restart is the deepest repair we attempt before giving up, so it
# must not loop; a full verify success resets the budget for next time.
_lemond_restarted: set[str] = set()
_lemond_restart_lock = threading.Lock()


def _escalate_lemond_restart(model_id: str) -> bool:
    """Restart lemond once when in-place repairs cannot clear a load fault.

    Re-issuing loads spawns a fresh llama.cpp child, but some faults live in
    the daemon's own context rather than the child's — e.g. DevicePolicy=closed
    resolves its cgroup device program at unit start, and if that ran before
    udev processed /dev/nvidia-uvm every cuInit fails with EPERM until the
    unit restarts (observed as the silent-CPU-fallback flake under vfio).
    Returns True when a restart happened: the caller may keep retrying.
    """
    with _lemond_restart_lock:
        if model_id in _lemond_restarted:
            return False
        _lemond_restarted.add(model_id)
    try:
        proc = subprocess.run(
            ["systemctl", "restart", "lemond.service"],
            check=False, capture_output=True, timeout=90,
        )
        ok = proc.returncode == 0
    except OSError:
        ok = False
    if ok:
        # The fresh daemon has no models loaded; the next prepare pass starts
        # clean. Reset consecutive-failure accounting for this cycle.
        with _verify_failures_lock:
            _verify_failures.pop(model_id, None)
        print(
            f"chat-ready: restarting lemond to clear a persistent {model_id} load fault",
            flush=True,
        )
    return ok


def _verify_completion(model_id: str) -> tuple[bool, str]:
    """Minimal chat completion to prove the loaded model answers."""
    key = lemonade_api_key()
    if not key:
        return False, "Lemonade API key missing"
    body = json.dumps(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "stream": False,
        }
    ).encode("utf-8")
    try:
        req = Request(
            "http://127.0.0.1:13305/v1/chat/completions",
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urlopen(req, timeout=120) as response:
            payload = json.loads(response.read().decode("utf-8"))
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if isinstance(choices, list) and choices:
            return True, "ok"
        return False, "empty completion response"
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        return False, str(exc)


def _hardware_ref(hardware: dict[str, Any]) -> dict[str, Any]:
    """Point at /api/hardware rather than duplicating GPU inventory."""
    return {
        "gpu_index": largest_gpu_index(hardware),
        "ram_gb": hardware.get("ram_gb"),
    }


def _progress_payload(
    *,
    state: str,
    progress: int,
    message: str,
    workflow: str,
    task: str,
    model_id: Optional[str],
    display: Optional[str],
    reason: Any,
    error: Any,
    plan: Any,
    href: Any,
) -> dict[str, Any]:
    return {
        "state": state,
        "progress": progress,
        "message": message,
        "workflow": workflow,
        "task": task,
        "model_id": model_id,
        "display_name": display,
        "reason": reason,
        "error": error,
        "plan": plan,
        "hardware_ref": href,
    }


def prepare_local_chat(*, force: bool = False) -> dict[str, Any]:
    """Plan, pull, and load the catalog model. Safe to call from a worker thread.

    Never call this from an HTTP handler — it can take minutes. HTTP paths only
    read chat_snapshot() / ensure_chat_worker().
    """
    if not _prepare_lock.acquire(blocking=False):
        # Another prepare is in flight; leave HTTP free to poll state.
        return read_chat_ready()

    global _prepare_phase
    try:
        hardware = collect_hardware()
        persist_hardware(hardware)
        href = _hardware_ref(hardware)
        # M6.5 picker-first gate: never download a model until the user has
        # made a choice (including an explicit "Automatic"). A fresh box has
        # no choice file — show the picker instead of auto-downloading the
        # default family.
        if not force and not catalog.choice_exists():
            payload = _progress_payload(
                state="awaiting-choice",
                progress=0,
                message="Choose a model to get started",
                workflow="Choose a model",
                task="Pick a model family in Settings to start the download.",
                model_id=None,
                display=None,
                reason=None,
                error=None,
                plan=None,
                href=href,
            )
            write_chat_ready(payload)
            return payload
        # Consent rule: plan against what lemond already holds so a catalog
        # update can never start a pull behind the user's back (sticky picks
        # live in resolve_plan_choice / _sticky_pick).
        try:
            resident = sorted(_loaded_model_names())
        except Exception:  # noqa: BLE001 — no health data: plan without the hint
            resident = []
        plan = plan_model(hardware, loaded_model=resident[0] if resident else None)
        if plan.get("state") != "selected" or not plan.get("selection"):
            payload = _progress_payload(
                state="not-ready",
                progress=0,
                message="Local chat is not ready",
                workflow="Local chat unavailable",
                task=str(plan.get("reason") or "No suitable model for this hardware"),
                model_id=None,
                display=None,
                reason=plan.get("reason"),
                error=None,
                plan=plan,
                href=href,
            )
            write_chat_ready(payload)
            return payload

        selection = plan["selection"]
        model_id = str(selection.get("id") or "")
        display = str(selection.get("display_name") or model_id)
        # A hardware change invalidates prior give-up decisions (a model that
        # failed on the old GPU may load fine on the new one).
        _check_hardware_change(href)
        # Terminal gate: a model that already failed deterministically on this
        # hardware is not re-loaded on every poll. Cleared when the user makes
        # a new model choice (stub.py) or the hardware reference changes.
        if not force and _gave_up(model_id, href):
            payload = _progress_payload(
                state="error",
                progress=0,
                message="Local chat failed to prepare",
                workflow="Local chat unavailable",
                task=f"{display} failed to load on this hardware. Try a different model family in Settings.",
                model_id=model_id,
                display=display,
                reason=plan.get("reason"),
                error=f"{display} previously failed to load; not retrying automatically",
                plan=plan,
                href=href,
            )
            write_chat_ready(payload)
            return payload
        # User-facing label: "Google Gemma" (maker + family name) instead of
        # the raw catalog id, with the model size appended when known.
        family_id = str(plan.get("family") or selection.get("family") or "")
        family_name = catalog.family_label(family_id)
        friendly = family_name or display
        weights_gb = selection.get("weights_gb")
        size_note = f" (~{float(weights_gb):g} GB)" if weights_gb else ""
        # A user-picked model (M6.5) is an intentional override — never let the
        # automatic planner re-plan it away after a lemond restart.
        user_chosen = _user_choice_active(hardware, model_id)
        workflow = "Downloading the Large Language Model"

        # File state alone is not enough — lemond forgets loads across restart.
        repair_residency = False
        if not force and _model_is_loaded(model_id) and (user_chosen or not _auto_plan_stale(hardware)):
            ok, detail = _verify_completion(model_id)
            resident, vram_detail = True, ""
            load_backend_now = select_backend(hardware)
            if ok and load_backend_now != "cpu":
                # Continuous health: a model that verified earlier can silently
                # fall back to CPU at any point afterwards (the CUDA-init flake).
                # Repair by evicting + re-issuing the load below; the full pass's
                # own residency gate counts consecutive failures and escalates.
                resident, vram_detail = model_weights_resident(hardware.get("gpus"))
            if ok and resident:
                _record_verify_success(model_id)
                payload = _progress_payload(
                    state="ready",
                    progress=100,
                    message="Local chat ready",
                    workflow="Ready",
                    task=f"{display} is ready",
                    model_id=model_id,
                    display=display,
                    reason=plan.get("reason"),
                    error=None,
                    plan=plan,
                    href=href,
                )
                _stamp_ready()
                write_chat_ready(payload)
                return payload
            if not ok:
                print(f"chat-ready verify retry: {detail}", flush=True)
            else:
                repair_residency = True
                print(
                    f"chat-ready: {model_id} is serving from CPU ({vram_detail}); "
                    "reloading onto the GPU",
                    flush=True,
                )

        # Weights outlive lemond's load table, so consult the catalog before
        # announcing a download: a cached model only needs to be loaded.
        on_disk = _model_is_downloaded(model_id)
        if on_disk:
            workflow = "Preparing the Large Language Model"

        write_chat_ready(
            _progress_payload(
                state="preparing",
                progress=5,
                message=f"Preparing {display}…",
                workflow=workflow,
                task=f"Preparing {display}",
                model_id=model_id,
                display=display,
                reason=plan.get("reason"),
                error=None,
                plan=plan,
                href=href,
            )
        )

        try:
            if on_disk:
                step_message = f"{friendly} is already on disk{size_note} — loading it…"
                step_task = f"Loading {model_id} onto the GPU"
            else:
                # Real download progress: the pull runs as a server-owned
                # lemond job and each poll maps its cumulative-bytes fraction
                # into this pass's 20-70 band.
                step_message = f"Downloading {friendly} for your hardware{size_note}…"
                step_task = f"{model_id} ({float(weights_gb):g} GB)" if weights_gb else model_id
            write_chat_ready(
                _progress_payload(
                    state="preparing",
                    progress=20,
                    message=step_message,
                    workflow=workflow,
                    task=step_task,
                    model_id=model_id,
                    display=display,
                    reason=plan.get("reason"),
                    error=None,
                    plan=plan,
                    href=href,
                )
            )

            def _pull_progress_cb(pct: int) -> None:
                if on_disk:
                    return  # no download expected; nothing to overwrite
                write_chat_ready(
                    _progress_payload(
                        state="preparing",
                        progress=max(0, min(100, pct)),
                        message=f"Downloading {friendly}… {pct}%",
                        workflow=workflow,
                        task=step_task,
                        model_id=model_id,
                        display=display,
                        reason=plan.get("reason"),
                        error=None,
                        plan=plan,
                        href=href,
                    )
                )

            if not on_disk:
                _prepare_phase = "pull"
                # Guard against filling the user-data volume: verify there is room
                # for this download before starting it. Evicts LRU models to make
                # room (always keeping the most-recent prior model as a fallback);
                # raises RuntimeError with a user-facing message when the model
                # cannot fit while preserving that fallback.
                if weights_gb:
                    ensure_model_space(
                        MODELS_DIR,
                        needed_bytes=int(float(weights_gb) * (1024 ** 3)),
                        target_name=model_id,
                        client=get_client(),
                    )
                _pull_cancelled.clear()
                try:
                    _run_lemonade_pull(model_id, progress_cb=_pull_progress_cb)
                except RuntimeError as exc:
                    # A cancelled pull (user switched model) is not a real failure —
                    # don't count it against the retry cap; the new choice will
                    # spawn a fresh worker for the correct model.
                    if _was_pull_cancelled():
                        raise RuntimeError("pull cancelled (model switched)") from None
                    failures = _record_load_failure(model_id)
                    if failures >= _MAX_VERIFY_FAILURES and not _escalate_lemond_restart(model_id):
                        _mark_gave_up(model_id, href)
                    raise RuntimeError(f"model download failed: {exc}") from exc
                # The user may have switched model while the pull was in flight and
                # it happened to finish before we could cancel it. Re-check the
                # choice so we don't load a model the user no longer wants.
                if _choice_changed(model_id):
                    print(f"chat-ready: choice changed during pull; skipping load of {model_id}", flush=True)
                    raise RuntimeError("model choice changed during download")

            write_chat_ready(
                _progress_payload(
                    state="preparing",
                    progress=100,
                    message=f"Loading {friendly} onto the GPU…",
                    workflow=workflow,
                    task=f"Loading {model_id} onto the GPU",
                    model_id=model_id,
                    display=display,
                    reason=plan.get("reason"),
                    error=None,
                    plan=plan,
                    href=href,
                )
            )
            # Dependencies before load: the GPU driver stack must be up, or
            # llama.cpp silently serves on CPU (the exact regression the e2e's
            # VRAM-residency gate exists to catch). Vendor list is derived from
            # detected hardware — it follows the machine as hardware changes.
            # Wait here (bounded); if still pending, hand control back and let
            # the next ensure_chat_worker tick re-drive this pass.
            if not _wait_for_gpu_dependencies(hardware):
                return read_chat_ready()
            # A model switch must evict the previously loaded (pinned) model
            # first — lemond refuses a new pinned load while one is resident.
            _prepare_phase = "load"
            _unload_other_models(model_id)
            if repair_residency:
                # lemond treats re-loading the same id as a no-op while it is
                # resident; evicting it forces a fresh llama-server spawn,
                # which is what re-runs CUDA init.
                ok, detail = _lemonade_unload(model_id)
                if not ok:
                    print(
                        f"chat-ready residency unload {model_id}: {detail}",
                        flush=True,
                    )

            load_backend = select_backend(hardware)
            # Not pinned: lemond restores pinned models at startup, which
            # races driver bring-up on 47.x and can pin a CPU-fallback
            # instance into the llm slot. The CP re-issues the load once GPU
            # dependencies are green (probe above), so restore-at-boot buys
            # nothing and costs a silent fallback.
            # lemond defaults every llama.cpp load to its own 4096-token
            # serving context, which makes even a small model's chat clip on
            # the first long message. A family filter may size the context
            # deliberately (LFM2.5-1.2B: a native 32k window with tiny KV cost
            # from its hybrid attention) — pass it through so what we chose to
            # ship is what actually serves.
            # M10 context tiers: the offered window (floor, tier-clamped) and
            # the band's KV cache dtypes ride on every load — never lemond's
            # auto-tune, which collapses to 4096 when weights exceed VRAM.
            options = _load_options(selection, hardware)
            ctx_size = options["ctx_size"]
            # Stamp what this load actually requests into the plan so
            # Info-for-nerds reports the SERVED window (the tier math), not
            # the catalog's legacy 16k family default.
            selection["serve_ctx_size"] = int(ctx_size) if ctx_size else None
            selection["serve_kv_args"] = options.get("llamacpp_args")
            if options.get("below_floor"):
                print(
                    f"chat-ready: {model_id} native context is below the "
                    "appliance floor; serving its trained maximum",
                    flush=True,
                )
            load_ok, load_detail = _lemonade_load(
                model_id, load_backend, ctx_size, options.get("llamacpp_args")
            )
            if load_ok:
                catalog.write_served(
                    model_id, ctx_size, catalog.current_bias()
                )
            if not load_ok and on_disk:
                # lemond says the weights are on disk but refused to load them
                # (truncated or corrupted snapshot). One `pull` re-hashes and
                # re-fetches only what is missing; then retry the load once.
                print(f"chat-ready: cached {model_id} would not load; pulling to repair", flush=True)
                workflow = "Downloading the Large Language Model"
                _prepare_phase = "pull"
                write_chat_ready(
                    _progress_payload(
                        state="preparing",
                        progress=50,
                        message=f"Repairing the cached copy of {friendly}…",
                        workflow=workflow,
                        task=f"Repairing {model_id}",
                        model_id=model_id,
                        display=display,
                        reason=plan.get("reason"),
                        error=None,
                        plan=plan,
                        href=href,
                    )
                )
                try:
                    _run_lemonade_pull(model_id)
                except RuntimeError as exc:
                    if not _was_pull_cancelled():
                        failures = _record_load_failure(model_id)
                        if failures >= _MAX_VERIFY_FAILURES and not _escalate_lemond_restart(model_id):
                            _mark_gave_up(model_id, href)
                        raise RuntimeError(f"model repair download failed: {exc}") from exc
                    raise RuntimeError("pull cancelled (model switched)") from None
                _prepare_phase = "load"
                load_ok, load_detail = _lemonade_load(
                    model_id, load_backend, ctx_size, options.get("llamacpp_args")
                )
            if not load_ok:
                failures = _record_load_failure(model_id)
                if failures >= _MAX_VERIFY_FAILURES and not _escalate_lemond_restart(model_id):
                    _mark_gave_up(model_id, href)
                raise RuntimeError(f"lemonade load failed: {load_detail or 'unknown error'}")

            if not _model_is_loaded(model_id):
                failures = _record_load_failure(model_id)
                if failures >= _MAX_VERIFY_FAILURES and not _escalate_lemond_restart(model_id):
                    _mark_gave_up(model_id, href)
                raise RuntimeError(
                    f"lemonade load returned success but {model_id} is not in /v1/health"
                )

            # Residency gate: lemond reports success while llama.cpp silently
            # serves from CPU (the CUDA-init flake under vfio — no kernel log,
            # no non-zero exit). Re-issue the load so a fresh spawn re-runs
            # CUDA init; the consecutive-failure cap escalates a persistent
            # flake into a visible error instead of an invisible 20× slowdown.
            if load_backend != "cpu":
                resident, vram_detail = model_weights_resident(hardware.get("gpus"))
                if not resident:
                    failures = _record_load_failure(model_id)
                    if failures >= _MAX_VERIFY_FAILURES and not _escalate_lemond_restart(model_id):
                        _mark_gave_up(model_id, href)
                    raise RuntimeError(
                        f"{display} loaded but is serving from CPU ({vram_detail}); retrying"
                    )

            # The load command has returned and the model is serving: a reboot
            # from here on ruins nothing, so the phase clears before the read-only
            # verification (the fast path never sets it at all).
            _prepare_phase = ""

            write_chat_ready(
                _progress_payload(
                    state="preparing",
                    progress=100,
                    message=f"Verifying {friendly}…",
                    workflow=workflow,
                    task=f"Verifying {model_id}",
                    model_id=model_id,
                    display=display,
                    reason=plan.get("reason"),
                    error=None,
                    plan=plan,
                    href=href,
                )
            )
            ok, detail = _verify_completion(model_id)
            if not ok:
                failures = _record_verify_failure(model_id)
                if failures >= _MAX_VERIFY_FAILURES:
                    # The model loads but cannot serve — e.g. a backend crash
                    # loop (llamacpp aborting after each inference). Stop
                    # retrying; the user can pick a different model.
                    _mark_gave_up(model_id, href)
                    raise RuntimeError(
                        f"{display} keeps failing to load on this hardware "
                        f"({detail}). Try a different model family in Settings."
                    )
                raise RuntimeError(f"model verification failed: {detail}")

            # Full success (loaded, resident, serving): the consecutive-failure
            # counters only exist to cap retries — clear them so a later,
            # unrelated failure starts its count from zero.
            _record_verify_success(model_id)

            payload = _progress_payload(
                state="ready",
                progress=100,
                message="Local chat ready",
                workflow="Ready",
                task=f"{display} is ready",
                model_id=model_id,
                display=display,
                reason=plan.get("reason"),
                error=None,
                plan=plan,
                href=href,
            )
            _stamp_ready()
            write_chat_ready(payload)
            return payload
        except Exception as exc:  # noqa: BLE001
            # A transient pull/load/verify failure is recoverable — the worker
            # may retry on the next poll. A terminal failure (cap reached) is
            # marked above; the gate at the top of prepare_local_chat() then
            # stops re-issuing loads until the user picks a different model or
            # the hardware changes.
            payload = _progress_payload(
                state="error",
                progress=0,
                message="Local chat failed to prepare",
                workflow="Local chat unavailable",
                task=str(exc),
                model_id=model_id,
                display=display,
                reason=plan.get("reason"),
                error=str(exc),
                plan=plan,
                href=href,
            )
            write_chat_ready(payload)
            return payload
    finally:
        # The interlock reads the phase while the lock is held; clearing before
        # the release keeps a verify-phase reader from seeing a stale phase.
        _prepare_phase = ""
        _prepare_lock.release()


def ensure_chat_worker() -> None:
    """Kick a background prepare pass; returns immediately (never waits on pull/load)."""
    global _worker
    if not SETUP_COMPLETE_FILE.is_file():
        return
    # Backoff gate reads OUTSIDE _spawn_lock: chat_snapshot() may re-enter
    # ensure_chat_worker (stale-ready reconciliation), which would deadlock
    # on this same lock. Benign race — the worst case is one extra spawn.
    if (
        _worker is None
        and chat_snapshot().get("state") == "ready"
        and (time.monotonic() - _last_ready_pass) < _READY_REVERIFY_SECS
    ):
        return  # verified recently; let the model just serve
    with _spawn_lock:
        if _worker is not None and _worker.is_alive():
            # A just-cancelled worker is about to exit (its pull was killed);
            # give it a moment to release the prepare lock, then replace it.
            if _pull_cancelled.is_set():
                deadline = time.monotonic() + 3.0
                while _worker.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.1)
                if _worker.is_alive():
                    return  # old worker is stuck; don't double-start
            else:
                return

        def _run() -> None:
            # Wait briefly for lemond after boot / setup.
            time.sleep(2)
            try:
                prepare_local_chat(force=False)
            except Exception as exc:  # noqa: BLE001
                print(f"chat worker: {exc}", flush=True)

        _worker = threading.Thread(target=_run, name="lemonseed-chat-ready", daemon=True)
        _worker.start()
