"""LiteLLM proxy — the appliance's one OpenAI-compatible gateway (M9 P1).

Core component, same supervision model as Postgres/Valkey: the CP is the
authority, the container is disposable, the config is fully generated. lemond
keeps its native name space; everything downstream (OWUI today, other LAN apps
later) consumes the manifest-owned friendly entities through this proxy.

Config is rendered deterministically from the active lemond model and written
to /var/lib/lemonseed/litellm/config.yaml. The container is recreated whenever
the file's hash changes, so "changing the model" is just a file edit plus the
existing supervisor reconcile — no blue/green, no state.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Any, Optional

import chat_ready
import hardware
import health
import image_pins
from data_services import (
    LEMON_NETWORK,
    _docker,
    _ensure_lemon_network,
    _pull_image,
    _resolve_ref,
)

LITELLM_IMAGE_KEY = "litellm"
LITELLM_IMAGE = image_pins.tag_ref(LITELLM_IMAGE_KEY)
LITELLM_CONTAINER = "lemonseed-litellm"
LITELLM_PORT = 4000
LITELLM_HOST_PORT = "127.0.0.1:4000"

# The path OWUI and other consumers point at (Docker DNS on the lemon network).
LITELLM_BASE = f"http://{LITELLM_CONTAINER}:{LITELLM_PORT}/v1"

DATA_ROOT = Path("/var/lib/lemonseed/litellm")
CONFIG_PATH = DATA_ROOT / "config.yaml"
# The config hash the running container was started with. A marker file (not
# CP memory) because the CP restarts far more often than the container does:
# without it, a model switch while the CP was down would never recreate.
APPLIED_HASH_PATH = DATA_ROOT / "config.sha256"
MASTER_KEY_PATH = DATA_ROOT / "master-key"

# The two manifest-owned model entities. LiteLLM serves these names as
# `model_name`; the OWUI model definitions in owui-policy.json are
# override-style rows whose id MUST equal these names (OWUI merges the row
# into the connection model by id), and v0.12+ additionally requires row ids
# to match ^\S+$ — so entity names are slugs and the human-readable display
# names live in owui-policy.json's definition `name` fields. Keep the two
# files in sync (test_litellm.py asserts the policy matches these constants).
ENTITY_PLAIN = "lemonseed-ai"
ENTITY_FILTERED = "lemonseed-ai-with-content-filters"
GUARDRAIL_NAME = "lemonseed-harmful-child-safety"
GUARDRAIL_ID = "litellm_content_filter"
GUARDRAIL_CATEGORY = "harmful_child_safety"

# lemond is reached through the same nginx path OWUI uses today, so LiteLLM
# introduces no new host port and no new exposure.
LEMOND_BASE = "http://host.docker.internal/_lemonseed/lemond/v1"

SUPERVISE_INTERVAL_SEC = 15
LITELLM_GRACE_SEC = 90
# How long a start/restart may block the supervisor thread waiting for the
# proxy port to open. Tests shrink this to keep the suite fast.
START_WAIT_SEC = 45.0
PULL_TIMEOUT_SEC_LITELLM = 900

# Deep-probe accounting (M9 P4): readiness is the health contract for the
# snapshot, and 4 contiguous failures past grace recreate a wedged proxy.
_litellm_health = health.Tracker()

_key_lock = threading.Lock()


def _active_model_id() -> str:
    """The lemond model currently (or last) chosen; empty before first choice."""
    try:
        model_id = chat_ready.read_chat_ready().get("model_id")
    except Exception:  # noqa: BLE001 — a broken state file must not kill the tick
        return ""
    return model_id if isinstance(model_id, str) and model_id else ""


def master_key() -> str:
    """The CP-generated LiteLLM master key, generated once and reused.

    Persisted 0600 under /var/lib/lemonseed/litellm/ so the proxy and every
    future consumer (per-user virtual keys, the OpenAI endpoint toggle) share
    one durable secret that survives reboots and re-provisioning.
    """
    with _key_lock:
        try:
            raw = MASTER_KEY_PATH.read_text(encoding="utf-8").strip()
            if raw:
                return raw
        except OSError:
            pass
        key = "sk-lemonseed-" + secrets.token_urlsafe(32)
        try:
            MASTER_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = MASTER_KEY_PATH.with_suffix(".tmp")
            tmp.write_text(key + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(MASTER_KEY_PATH)
        except OSError:
            # The config render below still carries the key; the next tick
            # regenerates and rewrites the file. Never fail a tick over this.
            pass
        return key


def _lemond_api_key() -> str:
    """The API key LiteLLM uses for the lemond backend (as OWUI has today)."""
    return hardware.lemonade_api_key() or "none"


def _entity_block(model_id: str, guarded: bool) -> list[str]:
    lines = [
        f"  - model_name: {ENTITY_FILTERED if guarded else ENTITY_PLAIN}",
        "    litellm_params:",
        f"      model: openai/{model_id}",
        f"      api_base: {LEMOND_BASE}",
        f"      api_key: {_lemond_api_key()}",
    ]
    if guarded:
        lines.append(f"      guardrails: [{GUARDRAIL_NAME}]")
    return lines


def render_config(
    model_id: str,
    filtered_enabled: bool,
    mcp_servers: Optional[list[dict[str, str]]] = None,
) -> str:
    """The complete config.yaml from two inputs: the active lemond model and
    the enabled plugins' MCP contributions.

    Deterministic (unit-tested byte-for-byte): identical inputs render an
    identical file, so the hash fingerprint below is a safe change signal.
    The filtered entity is the same backend plus the guardrail reference —
    a config-only difference, per D33.

    ``mcp_servers`` is the platform-config contribution surface (MODULES.md
    §6): LiteLLM's ``mcp_servers`` block is a *mapping* keyed by server name,
    and LiteLLM rejects keys containing a hyphen at startup — the catalog
    refuses such names before they can reach this render.
    """
    lines = [
        "# generated by lemonseed-control-plane — do not edit",
        "model_list:",
        *_entity_block(model_id, guarded=False),
    ]
    if filtered_enabled:
        lines += _entity_block(model_id, guarded=True)
        # pre_call only: post_call BLOCK raises HTTPException mid-stream,
        # which LiteLLM cannot convert once response bytes are on the wire —
        # the client sees a truncated TransferEncodingError instead of an
        # error (BM round-6: litellm "Caught handled exception, but response
        # already started"). Upstream MASK is a no-op for conditional
        # categories like harmful_child_safety, so until upstream supports
        # clean mid-stream blocking there is no safe output-side mode.
        # Harmful prompts are still refused before generation.
        #
        # No default_on: the guardrail applies ONLY to the filtered entity,
        # which OWUI's per-user model grants route flagged users onto. The
        # unfiltered entity — everyone's default, admin included — must never
        # run it (D33: per-user visibility through OWUI model configuration).
        lines += [
            "guardrails:",
            f"  - guardrail_name: {GUARDRAIL_NAME}",
            "    litellm_params:",
            f"      guardrail: {GUARDRAIL_ID}",
            "      mode: [pre_call]",
            "      categories:",
            "        - category: harmful_child_safety",
            "          action: BLOCK",
            "          severity_threshold: medium",
        ]
    servers = mcp_servers or []
    if servers:
        lines += ["mcp_servers:"]
        for server in servers:
            lines += [
                f"  {server['name']}:",
                f"    url: {server['url']}",
                "    transport: http",
            ]
    else:
        lines += ["mcp_servers: []"]
    lines += [
        "general_settings:",
        "  master_key: " + master_key(),
    ]
    return "\n".join(lines) + "\n"


def write_config(content: str) -> None:
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(content, encoding="utf-8")
    # 0644, not 0600: the litellm image switched its runtime user from root to
    # uid 65532 (nonroot) at v1.11x, and a 0600 root-owned bind mount is then
    # unreadable — the proxy crash-loops on PermissionError before serving.
    # The file stays protected by /var/lib/lemonseed being root-only.
    os.chmod(tmp, 0o644)
    tmp.replace(CONFIG_PATH)


def config_fingerprint() -> str:
    try:
        return hashlib.sha256(CONFIG_PATH.read_bytes()).hexdigest()
    except OSError:
        return ""


def applied_hash() -> str:
    try:
        return APPLIED_HASH_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _set_applied_hash(value: str) -> None:
    try:
        APPLIED_HASH_PATH.write_text(value + "\n", encoding="utf-8")
    except OSError:
        pass


def _litellm_run_args(ref: str) -> list[str]:
    return [
        "run",
        "-d",
        "--name",
        LITELLM_CONTAINER,
        "--restart",
        "unless-stopped",
        "--network",
        LEMON_NETWORK,
        "--add-host",
        "host.docker.internal:host-gateway",
        "-p",
        f"{LITELLM_HOST_PORT}:{LITELLM_PORT}",
        "-v",
        f"{CONFIG_PATH}:/app/config.yaml:ro",
        ref,
        "--config",
        "/app/config.yaml",
        "--port",
        str(LITELLM_PORT),
    ]


_state: dict[str, Any] = {LITELLM_CONTAINER: {"state": "starting"}}
_lock = threading.Lock()


def _snapshot_locked() -> dict[str, Any]:
    snap = dict(_state[LITELLM_CONTAINER])
    # The gate: never claim healthy while the readiness probe fails (M9 P4).
    hsnap = _litellm_health.snapshot()
    if hsnap["state"] == "unhealthy":
        snap["state"] = "unhealthy"
    snap["health"] = hsnap
    snap["container"] = LITELLM_CONTAINER
    snap["endpoint"] = LITELLM_BASE
    return snap


def litellm_ready() -> bool:
    """True once the proxy is running and its port is serving."""
    snap = _state[LITELLM_CONTAINER]
    return snap.get("state") == "ready"


def litellm_snapshot() -> dict[str, Any]:
    # Deliberately lock-free: /api/data must never block behind the
    # supervisor's docker work. The single writer is the worker thread; a
    # torn read shows at most one stale field for an instant.
    return _snapshot_locked()


def _container_running() -> bool:
    result = _docker(
        ["inspect", "-f", "{{.State.Running}}", LITELLM_CONTAINER], timeout=15
    )
    return result.returncode == 0 and result.stdout.strip().lower() == "true"


def _container_exists() -> bool:
    return _docker(["inspect", "-f", "{{.Name}}", LITELLM_CONTAINER], timeout=15).returncode == 0


def _port_open(timeout: float = 2.0) -> bool:
    import socket

    try:
        with socket.create_connection(("127.0.0.1", LITELLM_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_port_open(timeout: Optional[float] = None) -> bool:
    """Block until the proxy accepts connections (or `timeout` elapses).

    Consumers — OWUI's litellm connection above all — fire within seconds of
    a config change; returning from the supervise tick before the port is
    open leaves them a window where the model registry reads empty.
    """
    deadline = time.monotonic() + (START_WAIT_SEC if timeout is None else timeout)
    while time.monotonic() < deadline:
        if _port_open(timeout=2.0):
            return True
        time.sleep(1.0)
    return False


def _start_litellm() -> None:
    state = _state[LITELLM_CONTAINER]
    if not _ensure_lemon_network():
        state["state"] = "error"
        state["error"] = "Docker network 'lemon' unavailable"
        return
    ok, detail = _pull_image(LITELLM_IMAGE_KEY, "litellm proxy")
    if not ok:
        state["state"] = "waiting"
        state["error"] = detail
        return
    ref = _resolve_ref(LITELLM_IMAGE_KEY)
    result = _docker(_litellm_run_args(ref), timeout=180)
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "docker run failed").strip()
        if "already in use" in err.lower():
            _docker(["rm", "-f", LITELLM_CONTAINER], timeout=60)
            result = _docker(_litellm_run_args(ref), timeout=180)
            err = (result.stderr or result.stdout or err).strip()
        state["state"] = "error"
        state["error"] = err[:500]
        return
    state["state"] = "starting"
    state["since"] = time.monotonic()
    state["image"] = ref
    state.pop("error", None)
    _set_applied_hash(config_fingerprint())
    _litellm_health.mark_starting()
    # "started" must mean serving: a config change (module install/remove,
    # model switch) recreates this container, and an OWUI chat racing the
    # boot window sees an empty model registry ("Model not found").
    if not _wait_port_open():
        state["state"] = "unhealthy"
        state["error"] = "proxy port did not open after start"
        return
    state["state"] = "ready"
    print("litellm supervise: proxy container started", flush=True)


def _module_contributions() -> list[dict[str, str]]:
    """Enabled plugin MCP contributions (§6), best effort: a broken module
    layer degrades to no MCP servers, exactly like a broken litellm module
    degrades the OWUI connection — the chat path must not hard-fail."""
    try:
        from module_manager import litellm_contributions

        return litellm_contributions()
    except Exception as exc:  # noqa: BLE001 — service boundary
        print(f"litellm supervise: module contributions unavailable: {exc}", flush=True)
        return []


def supervise_litellm_once() -> None:
    """One reconcile tick: keep the proxy running under the current config."""
    global _config_hash_seen
    with _lock:
        state = _state[LITELLM_CONTAINER]
        model_id = _active_model_id()
        if not model_id:
            # No model chosen yet — there is no model name to front. Waiting,
            # never erroring: the choice appears on the very first boot.
            state["state"] = "waiting"
            state["reason"] = "no model selected yet"
            return
        state.pop("reason", None)

        # Config is the authority: a model switch (or guardrail toggle, or an
        # installed plugin's MCP contribution) changes the file, and the file
        # change is what the container obeys. Recreate whenever the running
        # container's config is not the current one.
        content = render_config(
            model_id, filtered_enabled=True, mcp_servers=_module_contributions()
        )
        current_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        # Mode floor for files rendered before the 0644 fix: content may be
        # unchanged (so write_config never fires) while the nonroot litellm
        # image still crash-loops on a 0600 bind mount. Docker's restart
        # re-reads it, so fixing the mode alone recovers the container.
        try:
            mode = stat.S_IMODE(CONFIG_PATH.stat().st_mode)
        except FileNotFoundError:
            pass  # first boot: write_config below creates it at the right mode
        else:
            if (mode & 0o444) != 0o444:
                try:
                    os.chmod(CONFIG_PATH, 0o644)
                except OSError as exc:
                    state["state"] = "error"
                    state["error"] = f"cannot fix config mode: {exc}"
                    return
        if config_fingerprint() != current_hash:
            try:
                write_config(content)
                # The smoke asserts this line in the serial log to prove an
                # installed plugin's MCP contribution really reached the
                # rendered config — and that removing it un-registers.
                print(
                    "litellm supervise: wrote config"
                    f" ({len(_module_contributions())} mcp server(s))",
                    flush=True,
                )
            except OSError as exc:
                state["state"] = "error"
                state["error"] = f"cannot write config: {exc}"
                return
        if _container_exists() and applied_hash() != current_hash:
            # Config is bind-mounted, so a `restart` picks it up — and unlike
            # rm+run it keeps the container's IP. Recreating here churned
            # lemonseed-litellm's address on every module install/remove, and
            # an OWUI chat inside that window hit connection-refused against
            # the dead address ("Model not found" via an empty registry).
            print("litellm supervise: config changed; restarting", flush=True)
            if _docker(["restart", LITELLM_CONTAINER], timeout=120).returncode != 0:
                _docker(["rm", "-f", LITELLM_CONTAINER], timeout=60)
            else:
                # Mark applied or the next tick sees a hash mismatch and
                # restarts again — a loop that starves MCP tool discovery.
                _set_applied_hash(current_hash)

        running = _container_running()
        if running and _port_open():
            # Deep check past the socket (M9 P4): LiteLLM's own readiness
            # route reports its database wiring; a 503 here is real.
            ok, detail = health.probe_http(
                f"http://127.0.0.1:{LITELLM_PORT}/health/readiness",
            )
            _litellm_health.record(ok, detail)
            snap = _litellm_health.snapshot()
            since = float(state.get("since") or 0.0)
            within_grace = time.monotonic() - since < LITELLM_GRACE_SEC
            if ok:
                state["state"] = "ready"
                state.pop("error", None)
                return
            if not within_grace and snap["failed_ticks"] >= health.DEFAULT_FAIL_LIMIT:
                print(
                    "litellm supervise: readiness keeps failing ("
                    f"{snap['failed_ticks']} ticks); recreating",
                    flush=True,
                )
                _docker(["rm", "-f", LITELLM_CONTAINER], timeout=60)
            else:
                state["state"] = "unhealthy"
                state["error"] = detail or "readiness probe failing"
            return
        if running:
            # Tolerate the first minutes of a cold start (TCG, first boot).
            since = float(state.get("since") or 0.0)
            if time.monotonic() - since < LITELLM_GRACE_SEC:
                state["state"] = "starting"
                return
            print("litellm supervise: not serving after grace; recreating", flush=True)
            _docker(["rm", "-f", LITELLM_CONTAINER], timeout=60)
        if _container_exists():
            if _docker(["start", LITELLM_CONTAINER], timeout=120).returncode == 0:
                _litellm_health.mark_starting()
            else:
                _docker(["rm", "-f", LITELLM_CONTAINER], timeout=60)
                _start_litellm()
        else:
            _start_litellm()


_lit_worker: Optional[threading.Thread] = None


def ensure_litellm_worker() -> None:
    """Long-lived supervisor thread, same shape as the data-plane worker."""
    global _lit_worker
    if _lit_worker is not None and _lit_worker.is_alive():
        return

    def _run() -> None:
        while True:
            try:
                supervise_litellm_once()
            except Exception as exc:  # noqa: BLE001 — never kill the supervisor
                print(f"litellm supervise: {exc}", flush=True)
            time.sleep(SUPERVISE_INTERVAL_SEC)

    _lit_worker = threading.Thread(target=_run, name="lemonseed-litellm", daemon=True)
    _lit_worker.start()
