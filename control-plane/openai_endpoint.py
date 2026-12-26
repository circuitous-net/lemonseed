"""OpenAI-compatible endpoint toggle and client-key management (M10 #47).

The appliance serves its two LiteLLM entities (`lemonseed-ai`,
`lemonseed-ai-with-content-filters`) to other LAN apps under ``/v1`` on the
same :80 gateway. Access is by a CP-owned client key, not by an OWUI session:
nginx runs an internal ``auth_request`` against this module's verify route and
injects LiteLLM's master key upstream only after the client key checks out.

Design constraints recorded in ARCHITECTURE.md:

* The toggle never touches Open WebUI's managed ``auth.enable_api_keys`` flag.
  That switch is Lemonseed-managed because the CP's own OWUI machine key
  depends on it, and per-user keys inside chat stay user-owned. Client keys
  here are a separate admin-only surface; disabling the endpoint does not
  revoke anybody's chat keys.
* LiteLLM has no database (deliberately, M9 record), so its virtual-key API is
  unavailable: client keys live in ``lemonseed_cp.endpoint_keys`` as SHA-256
  digests and are verified by the CP. Plaintext exists only once at creation.
* Keys grant every entity the proxy serves; per-key model masking is not built
  (it would need LiteLLM virtual keys or a streaming CP proxy). Stated plainly
  in ARCHITECTURE.md rather than implied.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Any, Optional

import audit
import db
import litellm

SETTING_KEY = "openai_endpoint_enabled"
BASE_PATH = "/v1"
KEY_PREFIX = "lemonseed-endpoint-"
MAX_LABEL = 64
# Response header nginx reads (via auth_request_set) to pick the client-facing
# error body; the subrequest's own status is what allows/denies access.
DENIAL_HEADER = "X-Endpoint-Error"
UPSTREAM_KEY_HEADER = "X-Lemonseed-Upstream-Key"

ERROR_INVALID = "invalid_api_key"
ERROR_DISABLED = "endpoint_disabled"
ERROR_UNAVAILABLE = "endpoint_unavailable"


def models() -> list[str]:
    """The manifest-owned entities LiteLLM serves (filtered always rendered)."""
    return [litellm.ENTITY_PLAIN, litellm.ENTITY_FILTERED]


def _iso(value: Any) -> str:
    if value is None or value == "":
        return ""
    try:
        return value.isoformat()
    except AttributeError:
        return str(value)


def _public_key(row: dict[str, Any]) -> dict[str, Any]:
    """Metadata only — the digest never leaves the database layer."""
    return {
        "id": str(row.get("id") or ""),
        "label": str(row.get("label") or ""),
        "prefix": str(row.get("prefix") or ""),
        "created_at": _iso(row.get("created_at")),
        "last_used_at": _iso(row.get("last_used_at")),
        "request_count": int(row.get("request_count") or 0),
    }


def view() -> dict[str, Any]:
    """Portal payload: toggle state, model names, active keys (never secrets)."""
    snapshot: dict[str, Any] = {"enabled": False, "keys": []}
    error: Optional[str] = None
    try:
        snapshot = db.endpoint_snapshot(SETTING_KEY)
    except Exception as exc:  # noqa: BLE001 — service boundary reports, never raises
        error = str(exc)[:200]
    keys = [_public_key(row) for row in (snapshot.get("keys") or []) if isinstance(row, dict)]
    return {
        "enabled": bool(snapshot.get("enabled")),
        "base_path": BASE_PATH,
        "models": models(),
        "keys": keys,
        "error": error,
    }


def set_enabled(value: bool, actor: str) -> dict[str, Any]:
    """Flip the toggle. ``value`` must be a real JSON boolean."""
    if not isinstance(value, bool):
        raise ValueError("enabled must be true or false")
    ok = db.cp_set_meta(SETTING_KEY, value)
    if not ok:
        return {"state": "error", "reason": "could not save the setting"}
    audit.record(
        actor or audit.ACTOR_CP,
        "appliance",
        f"endpoint.{'enable' if value else 'disable'}",
        {},
    )
    return {"state": "ok", "view": view()}


def _label_error(label: str) -> Optional[str]:
    if not label:
        return "Give the key a label so you can recognise it later."
    if len(label) > MAX_LABEL:
        return f"A label must be at most {MAX_LABEL} characters."
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in label):
        return "A label cannot contain control characters."
    return None


def create_key(label: str, actor: str) -> dict[str, Any]:
    """Mint a client key. The plaintext is returned exactly once.

    Only the SHA-256 digest and a display prefix are persisted; audit detail
    carries the label/id, never the token or digest (audit D-37 rule).
    """
    clean = str(label or "").strip()
    problem = _label_error(clean)
    if problem:
        raise ValueError(problem)
    token = KEY_PREFIX + secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    prefix = f"{token[: len(KEY_PREFIX) + 4]}…"
    key_id = "ek-" + secrets.token_hex(6)
    try:
        db.endpoint_key_insert(key_id, clean, digest, prefix)
    except Exception:  # noqa: BLE001 — service boundary
        return {"state": "error", "reason": "could not store the key"}
    audit.record(
        actor or audit.ACTOR_CP,
        f"endpoint-key:{key_id}",
        "endpoint.key.create",
        {"label": clean},
    )
    key: dict[str, Any] = {
        "id": key_id,
        "label": clean,
        "prefix": prefix,
        "created_at": "",
        "last_used_at": "",
        "request_count": 0,
    }
    return {"state": "ok", "token": token, "key": key}


def revoke_key(key_id: str, actor: str) -> dict[str, Any]:
    """Revoke immediately (no verify cache; the next request is denied)."""
    clean = str(key_id or "").strip()
    if not clean:
        return {"state": "not_found"}
    try:
        label = db.endpoint_key_revoke(clean)
    except Exception:  # noqa: BLE001 — service boundary
        return {"state": "error", "reason": "could not revoke the key"}
    if label is None:
        return {"state": "not_found"}
    audit.record(
        actor or audit.ACTOR_CP,
        f"endpoint-key:{clean}",
        "endpoint.key.revoke",
        {"label": str(label)},
    )
    return {"state": "ok", "view": view()}


def _bearer(authorization: str) -> Optional[str]:
    raw = str(authorization or "").strip()
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def authorize(authorization: str) -> dict[str, Any]:
    """Verify one client request for the nginx auth_request route.

    Returns ``{"state": "ok", "upstream_key": ...}`` plus the three denial
    states the gateway maps to OpenAI-shaped errors. Fail-closed everywhere:
    an unreachable database or store is ``unavailable``, never allowed.
    """
    token = _bearer(authorization)
    if token is None:
        return {"state": ERROR_INVALID}
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    try:
        info = db.endpoint_auth_check(SETTING_KEY, digest)
    except Exception:  # noqa: BLE001 — fail closed on any store failure
        return {"state": ERROR_UNAVAILABLE}
    if not info.get("enabled"):
        return {"state": ERROR_DISABLED}
    key_id = str(info.get("key_id") or "")
    if not key_id or info.get("revoked_at") is not None:
        return {"state": ERROR_INVALID}
    try:
        db.endpoint_key_touch(key_id)
    except Exception as exc:  # noqa: BLE001 — usage accounting must not deny access
        print(f"openai endpoint: last-used update failed: {exc}", flush=True)
    return {"state": "ok", "upstream_key": litellm.master_key()}
