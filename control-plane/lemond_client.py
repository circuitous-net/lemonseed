"""Thin client for the Lemonade (lemond) HTTP API.

The control plane talks to lemond over its HTTP API rather than the
`lemond`/`lemonade` CLI wherever possible (see ARCHITECTURE.md "lemond API over
CLI"). We build on the unofficial `lemonade-python-sdk` (pure-Python, depends
only on `requests`) and subclass `LemonadeClient` to add the endpoints it
lacks. Semantics below are verified against a live lemond 2026.47.1 (recorded
in documentation/roadmap/M9/LEMONADE-26.md, "P2 pre-flight verification"):

  - delete_model(name)      POST /v1/delete          (unloads first if loaded)
  - system_info()           GET  /v1/system-info     (model_storage free/total)
  - model_files(name)       GET  /v1/models/{id}/files (per-model size in bytes)
  - loaded_model_names()    GET  /v1/health          (models resident in memory)
  - list_catalog_models()   GET  /api/v1/models?show_all=true
  - start_pull()            POST /v1/pull {stream: true, subscribe: false}
  - downloads()             GET  /v1/downloads       (server-owned download jobs)
  - download_control()      POST /v1/downloads/control {id, action}
  - load_model()            POST /v1/load {model_name, llamacpp_backend, ctx_size}
  - unload_model()          POST /v1/unload

The pull surface only reports server-owned jobs when the pull is started with
``stream: true`` AND ``subscribe: false`` — with either default the call blocks
until completion and nothing ever appears in GET /v1/downloads.
"""

from __future__ import annotations

from typing import Any, Optional

try:  # The SDK ships in the appliance image; unit tests run without it.
    from lemonade_sdk import LemonadeClient
except Exception:  # noqa: BLE001
    LemonadeClient = None  # type: ignore[assignment, misc]

from hardware import lemonade_admin_api_key

# lemond is bound to localhost on the appliance (never a LAN interface).
LEMOND_BASE_URL = "http://127.0.0.1:13305"


def build_load_payload(
    name: str,
    *,
    backend: Optional[str] = None,
    ctx_size: Optional[int] = None,
    llamacpp_args: Optional[str] = None,
) -> dict[str, Any]:
    """POST body for /v1/load. Module-level so tests can verify the wire
    format without the SDK (LemondClient only exists when it imports)."""
    payload: dict[str, Any] = {"model_name": name}
    if backend:
        payload["llamacpp_backend"] = backend
    if ctx_size is not None and int(ctx_size) > 0:
        payload["ctx_size"] = int(ctx_size)
    if llamacpp_args:
        # M10 context tiers: KV cache dtypes (-ctk/-ctv). lemond validates
        # these against its reserved-flag set; -ct* passes.
        payload["llamacpp_args"] = str(llamacpp_args)
    return payload

if LemonadeClient is not None:

    class LemondClient(LemonadeClient):
        """LemonadeClient extended with the endpoints the SDK does not provide."""

        def __init__(self, base_url: str = LEMOND_BASE_URL, api_key: str = "") -> None:
            super().__init__(base_url=base_url)
            if api_key:
                self.session.headers["Authorization"] = f"Bearer {api_key}"

        def delete_model(self, model_name: str) -> bool:
            """Delete a model via POST /v1/delete.

            lemond unloads the model first if it is loaded, so this is the only
            safe way to remove a model from underneath a running lemond (a raw
            directory delete would race the server). Returns True on success.
            """
            url = f"{self.base_url}/v1/delete"
            try:
                response = self.session.post(
                    url, json={"model_name": model_name}, timeout=30
                )
                response.raise_for_status()
                return True
            except Exception:  # noqa: BLE001
                return False

        def system_info(self) -> Optional[dict[str, Any]]:
            """GET /v1/system-info, or None when lemond is unreachable.

            The payload includes `model_storage: {path, used_bytes, total_bytes,
            free_bytes}` describing the drive that holds the model cache.
            """
            url = f"{self.base_url}/v1/system-info"
            try:
                response = self.session.get(url, timeout=5)
                response.raise_for_status()
                data = response.json()
                return data if isinstance(data, dict) else None
            except Exception:  # noqa: BLE001
                return None

        def model_files(self, model_name: str) -> Optional[list[dict[str, Any]]]:
            """GET /v1/models/{id}/files → the model's file list, or None.

            Each entry carries `size_bytes`; summing them (directories are
            reported recursively by lemond) yields the model's on-disk size.
            """
            url = f"{self.base_url}/v1/models/{model_name}/files"
            try:
                response = self.session.get(url, timeout=10)
                response.raise_for_status()
                data = response.json()
                files = data.get("files") if isinstance(data, dict) else None
                return files if isinstance(files, list) else None
            except Exception:  # noqa: BLE001
                return None

        def loaded_model_names(self) -> set[str]:
            """Names currently resident in lemond (not merely downloaded).

            Reads /v1/health and extracts `model_loaded` plus
            `all_models_loaded[].model_name`. Returns an empty set when lemond
            is unreachable (caller then cannot distinguish loaded from
            unloaded, so it should be conservative).
            """
            data = self._get_json("/v1/health", timeout=5)
            if not isinstance(data, dict):
                return set()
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

        # -------------------------------------------------- generic helpers

        def _get_json(self, path: str, timeout: int = 5) -> Any:
            """GET a lemond path and decode JSON; None on any failure."""
            url = f"{self.base_url}{path}"
            try:
                response = self.session.get(url, timeout=timeout)
                response.raise_for_status()
                return response.json()
            except Exception:  # noqa: BLE001
                return None

        def _post_json(self, path: str, payload: dict[str, Any], timeout: int = 30) -> tuple[bool, Any]:
            """POST a lemond path; (True, decoded body) or (False, error text)."""
            url = f"{self.base_url}{path}"
            try:
                response = self.session.post(url, json=payload, timeout=timeout)
                response.raise_for_status()
                return True, response.json()
            except Exception as exc:  # noqa: BLE001
                detail = ""
                resp = getattr(exc, "response", None)
                if resp is not None:
                    try:
                        detail = str(resp.json())[:500]
                    except Exception:  # noqa: BLE001
                        detail = str(resp.text)[:500] if resp.text else ""
                return False, detail or str(exc)

        # ----------------------------------------------- catalog & jobs

        def list_catalog_models(self) -> Optional[list[dict[str, Any]]]:
            """GET /api/v1/models?show_all=true → the full model listing.

            Returns the raw entry dicts (id, checkpoints, recipe, labels,
            size in GB, downloaded, suggested, …), or None when lemond is
            unreachable. The listing is runnability-filtered by lemond itself:
            recipes whose only backends are unsupported/guest-tier do not
            appear until they are installable.
            """
            data = self._get_json("/api/v1/models?show_all=true", timeout=10)
            if isinstance(data, dict) and isinstance(data.get("data"), list):
                return [e for e in data["data"] if isinstance(e, dict)]
            return None

        def start_pull(self, name: str) -> tuple[Optional[dict[str, Any]], str]:
            """POST /v1/pull as a server-owned job (stream=true, subscribe=false).

            Returns (job_snapshot, "") — the snapshot carries the job `id`
            ("model:<name>"), status and zeroed progress — or (None, error).
            The job then reports through downloads() until it completes.
            """
            ok, body = self._post_json(
                "/v1/pull",
                {"model_name": name, "stream": True, "subscribe": False},
                timeout=30,
            )
            if not ok:
                return None, str(body)
            return (body if isinstance(body, dict) else {}), ""

        def downloads(self) -> list[dict[str, Any]]:
            """GET /v1/downloads → server-owned download jobs."""
            data = self._get_json("/v1/downloads", timeout=5)
            return data if isinstance(data, list) else []

        def download_control(self, job_id: str, action: str) -> tuple[bool, Any]:
            """POST /v1/downloads/control {id, action} — pause/cancel/remove."""
            ok, body = self._post_json(
                "/v1/downloads/control", {"id": job_id, "action": action}, timeout=15
            )
            return ok, body

        def load_model(
            self,
            name: str,
            *,
            backend: Optional[str] = None,
            ctx_size: Optional[int] = None,
            llamacpp_args: Optional[str] = None,
            timeout: int = 600,
        ) -> tuple[bool, str]:
            """POST /v1/load {model_name, llamacpp_backend, ctx_size, llamacpp_args}.

            Blocks until the model is resident (lemond downloads first when
            needed). Returns (True, "") or (False, error detail).
            """
            payload = build_load_payload(
                name,
                backend=backend,
                ctx_size=ctx_size,
                llamacpp_args=llamacpp_args,
            )
            ok, body = self._post_json("/v1/load", payload, timeout=timeout)
            return ok, ("" if ok else str(body))

        def unload_model(self, name: str) -> bool:
            """POST /v1/unload {model_name}. True on success."""
            ok, _ = self._post_json("/v1/unload", {"model_name": name}, timeout=300)
            return ok


def get_client() -> Optional["LemonadeClient"]:
    """Construct a LemondClient wired to the appliance's lemond instance.

    Authenticates with the ADMIN key when one is provisioned: mutating
    endpoints (notably /v1/load with explicit backend arguments, which the M10
    context-tier strategy always sends) are gated on admin authorization, and
    the regular key is rejected there. The plain key remains the fallback so
    pre-M8 images without an admin key keep working.

    Returns None when the SDK is unavailable (e.g. in the unit-test
    environment); callers then use the pure-filesystem path.
    """
    if LemonadeClient is None:
        return None
    return LemondClient(
        base_url=LEMOND_BASE_URL, api_key=lemonade_admin_api_key()
    )
