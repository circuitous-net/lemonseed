"""Model offering: family filters, runtime discovery, and user model choice.

M9 P5.2 replaced the hand-curated model list (13 entries with pinned
checkpoints, ranks, and VRAM tables) with a **runtime discovery** approach:
the control plane carries only per-family *filters* — a name regex, a minimum
model version, and the user-facing description (D44 as revised) — and lemond's
own catalog supplies everything else. lemond already filters its listing by
what can run on this hardware (recipes whose only backends are unsupported or
guest-tier do not appear until they are installable) and reports each model's
size, so the "best model for this box" is the largest family match lemond
lists. A new upstream generation (Qwen3.9, Gemma 5, …) ships to users through
the regex without any control-plane change; the build-time filter check
(``scripts/check-model-filters.py``) fails the image build when a filter has
gone stale against the pinned release.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

import budgets
from hardware import max_gpu_vram_gb

DEFAULT_OFFERING = Path(__file__).resolve().parent / "catalog" / "models.json"
SCORES_PATH = Path(__file__).resolve().parent / "catalog" / "whatmodel-scores.json"

# Durable user model choice (M6.5). Written by the control plane on user-data;
# absent = "automatic" (the planner picks the default family).
CHOICE_FILE = Path("/var/lib/lemonseed/model-choice.json")

# What the control plane last loaded, and at what context: {model_id, ctx}.
# A mismatch with the current plan target means the resident model predates
# the M10 window policy (or hardware changed) — one silent reload trues it up.
SERVED_FILE = Path("/var/lib/lemonseed/served-model.json")

# Discovery TTL: how long one /api/v1/models listing serves repeated reads.
# The picker and prepare passes both read; lemond answers in single-digit
# milliseconds locally, but a portal page load can fire several calls.
_DISCOVERY_TTL_SEC = 10.0

_discovery_lock = threading.Lock()
_discovery_cache: tuple[float, Optional[list[dict[str, Any]]]] = (0.0, None)


def offering_path() -> Path:
    override = os.environ.get("LEMONSEED_CATALOG", "").strip()
    return Path(override) if override else DEFAULT_OFFERING


def load_catalog() -> dict[str, Any]:
    """The family filter config (families + match rules; no model list)."""
    try:
        data = json.loads(offering_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError) as exc:
        return {"version": 0, "families": [], "error": str(exc)}
    return {"version": 0, "families": []}


# --------------------------------------------------------------- discovery


def discover_models(
    client: Any = None,
    *,
    refresh: bool = False,
) -> Optional[list[dict[str, Any]]]:
    """lemond's model listing normalized for filtering, or None when offline.

    Each entry:
      name         canonical lemond model name for pull/load/unload calls
                   (a listing id minus its ``builtin.`` prefix)
      raw_id       the id exactly as lemond listed it
      recipe       e.g. ``llamacpp``
      labels       list[str]
      size_gb      float or None (lemond omits size for user-registered models)
      downloaded   bool
      repo         Hugging Face repo id from the main checkpoint, or ""
      dir_name     on-disk cache directory name (models--<org>--<repo>), or ""

    The listing is already runnability-filtered by lemond — recipes whose only
    backends are unsupported/guest-tier are hidden until installable — and it
    carries each model's size, so this function deliberately adds no fitting
    logic of its own (D43: the control plane never enumerates hardware).
    """
    global _discovery_cache
    with _discovery_lock:
        stamp, cached = _discovery_cache
        if not refresh and cached is not None and time.monotonic() - stamp < _DISCOVERY_TTL_SEC:
            return cached
    if client is None:
        try:
            from lemond_client import get_client  # noqa: PLC0415 — optional dep

            client = get_client()
        except Exception:  # noqa: BLE001
            client = None
    listing = client.list_catalog_models() if client is not None else None
    if listing is None:
        return None
    entries = [_normalize_entry(e) for e in listing]
    with _discovery_lock:
        _discovery_cache = (time.monotonic(), entries)
    return entries


def invalidate_discovery_cache() -> None:
    """Drop the cached listing (tests; a user-model registration)."""
    global _discovery_cache
    with _discovery_lock:
        _discovery_cache = (0.0, None)


def _normalize_entry(raw: dict[str, Any]) -> dict[str, Any]:
    raw_id = str(raw.get("id") or "")
    name = re.sub(r"^builtin\.", "", raw_id)
    repo = ""
    checkpoints = raw.get("checkpoints")
    main = ""
    if isinstance(checkpoints, dict):
        main = str(checkpoints.get("main") or "")
    if not main:
        main = str(raw.get("checkpoint") or "")
    base = main.split(":", 1)[0]
    parts = base.split("/", 1)
    if len(parts) == 2 and parts[0] and parts[1]:
        repo = base
    labels = raw.get("labels")
    size = raw.get("size")
    return {
        "name": name,
        "raw_id": raw_id,
        "recipe": str(raw.get("recipe") or ""),
        "labels": [str(x) for x in labels] if isinstance(labels, list) else [],
        "size_gb": float(size) if isinstance(size, (int, float)) and size else None,
        "downloaded": bool(raw.get("downloaded")),
        "repo": repo,
        "dir_name": f"models--{parts[0]}--{parts[1]}" if repo else "",
        "checkpoint": main,
    }


def same_family(model_id_a: str, model_id_b: str) -> bool:
    """True when two lemond model ids resolve to the same catalog family.

    Used by the M10 switch rule: a Smart/Fast variant swap serves a different
    id while staying inside the user's pinned family. Membership is the
    family's match regex over the raw model name — the same rule discovery
    uses to route offerings. An id no family matches compares equal only to
    itself.
    """
    if model_id_a == model_id_b:
        return True

    def _family_of(model_id: str) -> Optional[str]:
        for family in load_catalog().get("families") or []:
            if not isinstance(family, dict):
                continue
            pattern = str((family.get("match") or {}).get("regex") or "").strip()
            if not pattern:
                continue
            try:
                if re.search(pattern, model_id, re.IGNORECASE):
                    return str(family.get("id") or "")
            except re.error:
                continue
        return None

    fa, fb = _family_of(model_id_a), _family_of(model_id_b)
    return fa is not None and fa == fb


def _pretty_name(name: str) -> str:
    """A human label from a catalog id: ``Gemma-4-E2B-it-GGUF`` → ``Gemma 4 E2B``."""
    tokens = [t for t in name.replace("_", "-").split("-") if t]
    drop = {"gguf", "hrx", "mtp", "it", "instruct"}
    kept = [t for t in tokens if t.lower() not in drop]
    return " ".join(kept) or name


# ------------------------------------------------------- whatmodel scores

_score_lock = threading.Lock()
_scores_cache: tuple[float, Optional[dict[str, dict]]] = (0.0, None)
_SCORES_TTL_SEC = 300.0


def load_scores() -> Optional[dict[str, dict]]:
    """The bundled whatmodel.sh score snapshot keyed by normalized id.

    Fetched at release-build time by scripts/refresh-model-scores.py
    (whatmodel.sh, CC BY-SA 4.0) so the offline appliance never calls out.
    """
    global _scores_cache
    with _score_lock:
        stamp, cached = _scores_cache
        if cached is not None and time.monotonic() - stamp < _SCORES_TTL_SEC:
            return cached
    try:
        data = json.loads(SCORES_PATH.read_text(encoding="utf-8"))
        rows = data.get("models") if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        rows = None
    result: Optional[dict[str, dict]] = None
    if isinstance(rows, list) and rows:
        result = {
            normalize_model_key(str(m.get("id"))): m
            for m in rows
            if isinstance(m, dict) and m.get("id")
        }
    with _score_lock:
        _scores_cache = (time.monotonic(), result)
    return result


def invalidate_scores_cache() -> None:
    global _scores_cache
    with _score_lock:
        _scores_cache = (0.0, None)


def normalize_model_key(name: str) -> str:
    """Normalize a model name for score matching.

    ``Gemma-4-12B-it-GGUF`` and whatmodel's ``gemma-4-12b`` must land on the
    same key: lowercase, dots to dashes (Qwen3.8 → qwen3-8, LFM2.5 → lfm2-5 —
    upstream writes version numbers with dashes too), drop file/recipe tokens.
    Matching is then exact; a wrong-member fuzzy join would show one model's
    score on another and we will not risk that for the sake of coverage.
    """
    lowered = name.lower().replace(".", "-")
    tokens = [t for t in re.split(r"[^a-z0-9]+", lowered) if t]
    drop = {"gguf", "hrx", "mtp", "it", "instruct"}
    return "-".join(t for t in tokens if t not in drop)


# Maker tokens vendors prepend to their own model names (Lemonade renamed
# Nemotron builds to "NVIDIA-Nemotron-…"); score lookup retries without them.
_VENDOR_KEY_TOKENS = {"nvidia", "google", "meta", "microsoft", "mistralai", "qwen"}


def _match_score(entry: dict[str, Any], scores: Optional[dict[str, dict]]) -> Optional[dict]:
    """The whatmodel row for a discovered model, or None (unscored)."""
    if not scores:
        return None
    key = normalize_model_key(entry["name"])
    hit = scores.get(key)
    if hit is not None:
        return hit
    # Lemonade renamed vendor-prefixed builds ("Nemotron-3-Nano…" →
    # "NVIDIA-Nemotron-3.5…") while whatmodel keeps its own unprefixed ids.
    # Retry without a leading maker token before giving up on the score —
    # still exact-match, just tolerant of the prefix the vendor added.
    if "_" in key or "-" in key:
        head, _, rest = key.partition("-")
        if head in _VENDOR_KEY_TOKENS and rest:
            return scores.get(rest)
    return None


# ------------------------------------------------------------- family filters

_VERSION_RE = re.compile(r"\d+(?:\.\d+)?")


def _entry_version(entry: dict[str, Any], regex: re.Pattern[str]) -> Optional[float]:
    """First version number after the family-regex match, or None.

    ``Qwen3.8-27B-GGUF`` matched by /qwen/ → 3.8; a name with no number after
    the family token has no version and fails any min_version requirement.
    """
    m = regex.search(f"{entry['name']} {entry['repo']}")
    if not m:
        return None
    v = _VERSION_RE.search(m.string, m.end())
    if not v:
        return None
    try:
        return float(v.group(0))
    except ValueError:  # pragma: no cover — regex guarantees a float
        return None


def matches_family(family: dict[str, Any], entry: dict[str, Any]) -> bool:
    """True when a discovery entry satisfies one family's match block."""
    m = family.get("match")
    if not isinstance(m, dict):
        return False
    recipe = str(m.get("recipe") or "").strip()
    if recipe and entry["recipe"] != recipe:
        return False
    required = m.get("labels")
    if isinstance(required, list) and not set(str(x) for x in required) <= set(entry["labels"]):
        return False
    pattern = str(m.get("regex") or "").strip()
    if not pattern:
        return False
    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error:
        return False
    text = f"{entry['name']} {entry['repo']}"
    matched = regex.search(text)
    if not matched:
        return False
    for excl in m.get("exclude") or []:
        try:
            if re.search(str(excl), text, re.IGNORECASE):
                return False
        except re.error:
            continue
    min_version = m.get("min_version")
    if min_version is not None:
        version = _entry_version(entry, regex)
        try:
            floor = float(min_version)
        except (TypeError, ValueError):
            floor = None
        if floor is not None and (version is None or version < floor):
            return False
    return True


def family_ctx_size(family: dict[str, Any], entry: dict[str, Any]) -> Optional[int]:
    """Serving-context size for an entry from its family's catalog config.

    A family-level ``ctx_size`` is the floor every model in that family
    serves (lemond's own default of 4096 clips even a small model on the
    first long message); per-entry ``ctx_overrides`` regexes win where a
    specific model wants something different.
    """
    for rule in family.get("ctx_overrides") or []:
        if not isinstance(rule, dict):
            continue
        try:
            regex = re.compile(str(rule.get("regex") or ""), re.IGNORECASE)
        except re.error:
            continue
        if regex.search(entry["name"]):
            size = rule.get("ctx_size")
            if isinstance(size, int) and size > 0:
                return size
    size = family.get("ctx_size")
    if isinstance(size, int) and size > 0:
        return size
    return None


def _family_models(
    family: dict[str, Any],
    entries: list[dict[str, Any]],
    platform_budgets: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """A family's discovery matches, best first, shaped for the portal.

    "Best" is the highest whatmodel.sh quality score (BM-2 feedback: largest
    is not best — Qwen3-Coder-Next out-sizes Qwen3.8 but scores lower);
    unscored models rank by size after scored ones. Each row keeps the field
    names the picker consumes (``weights_gb``, ``display_name``, ``id``,
    ``score``). With ``platform_budgets`` every row also carries its M10
    classification under ``fit`` (placement, speed gate, context window).
    """
    scores = load_scores()
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not matches_family(family, entry):
            continue
        row = dict(entry)
        # Picker/UI compatibility: the cards render display_name + weights_gb
        # (the hand-curated catalog's field names); `family` rides on every
        # selection row as it always has.
        row["display_name"] = _pretty_name(entry["name"])
        row["weights_gb"] = entry["size_gb"]
        row["id"] = entry["name"]
        row["family"] = str(family.get("id") or "")
        wm = _match_score(entry, scores)
        row["_wm"] = wm
        row["score"] = (
            float(wm["score"]) if wm and isinstance(wm.get("score"), (int, float)) else None
        )
        row["ctx_size"] = family_ctx_size(family, entry)
        if platform_budgets is not None:
            try:
                row["fit"] = classify_fit(row, platform_budgets)
                _relax_with_measurement(row)
            except Exception as exc:  # noqa: BLE001 — a math bug must never
                print(f"catalog: classification failed for {row['id']}: {exc}", flush=True)
        out.append(row)
    # Score first (higher is better); unscored after scored, size desc within.
    out.sort(
        key=lambda m: (
            0 if m["score"] is not None else 1,
            -(m["score"] or 0.0),
            -(m["size_gb"] if m["size_gb"] is not None else 0.0),
        )
    )
    return out


# --------------------------------------------------------------- choice file

def dir_key(name: str) -> str:
    """Comparison key for a ``models--<org>--<repo>`` directory name.

    The name on disk is minted by whatever downloaded the weights (lemond,
    using the *upstream* repo id), not by us — casing drift between our filter
    config and upstream is invisible to the download but fatal to the
    disk-space guard, whose protected/loaded sets are compared against real
    directory names. Comparing casefolded makes that class of drift harmless.
    """
    return str(name or "").casefold()


def model_dir_name(model_id: str, catalog: Optional[dict[str, Any]] = None) -> Optional[str]:
    """On-disk cache directory name for a lemond model name.

    With no explicit ``catalog`` (the production path) the answer comes from
    discovery: lemond reports each entry's main checkpoint, whose
    ``owner/repo`` mints the ``models--<org>--<repo>`` directory. Unit tests
    may pass a static ``{"models": [...]}`` fixture where each row carries a
    ``checkpoint``; production never does.
    """
    if catalog is not None:
        for m in catalog.get("models") or []:
            if isinstance(m, dict) and (m.get("id") == model_id or m.get("name") == model_id):
                return _dir_from_checkpoint(str(m.get("checkpoint") or ""))
        return None
    for entry in discover_models() or []:
        if entry["name"] == model_id or entry["raw_id"] == model_id:
            return entry["dir_name"] or None
    return None


def _dir_from_checkpoint(checkpoint: str) -> Optional[str]:
    base = checkpoint.split(":", 1)[0]
    parts = base.split("/", 1)
    if len(parts) == 2 and parts[0] and parts[1]:
        return f"models--{parts[0]}--{parts[1]}"
    return None


def read_model_choice() -> dict[str, Any]:
    try:
        raw = CHOICE_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"family": "auto", "model_id": None}


def read_served() -> dict[str, Any]:
    """The last load the control plane issued: {"model_id": str, "ctx": int}."""
    try:
        data = json.loads(SERVED_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def switch_intent(choice: dict[str, Any]) -> bool:
    """True when the user changed Smart/Fast since the last CP load.

    The served-state record stores the bias the resident model was loaded
    under; a mismatch with the current preference is the one signal that a
    variant swap should happen without further prompting (and only when the
    target variant is already downloaded — see resolve_plan_choice).
    """
    served = read_served()
    return (
        bool(served.get("bias"))
        and served.get("model_id")
        and served.get("bias") != current_bias(choice)
    )


def write_served(
    model_id: str, ctx_size: Optional[int], bias: Optional[str] = None
) -> None:
    payload = {
        "model_id": model_id,
        "ctx": int(ctx_size) if isinstance(ctx_size, int) and ctx_size > 0 else None,
        # The preference the CP served under. A later read whose bias differs
        # means the user changed Smart/Fast since this load — that (and only
        # that) authorizes a silent variant switch; background re-plans must
        # never move a user on their own.
        "bias": bias if bias in ("smart", "fast") else None,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        SERVED_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SERVED_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o640)
        tmp.replace(SERVED_FILE)
    except OSError as exc:
        print(f"served-model persist: {exc}", flush=True)


def choice_exists() -> bool:
    """True once the user has made an explicit model choice (M6.5).

    An absent file means "no choice yet" (first boot) — distinct from the
    user explicitly picking "Automatic", which writes the file with
    ``family: "auto"``. The download gate in chat_ready waits on this so a
    fresh box shows the picker instead of auto-downloading the default.
    """
    try:
        return CHOICE_FILE.is_file()
    except OSError:
        return False


def write_model_choice(
    family: str, model_id: Optional[str] = None, bias: Optional[str] = None
) -> dict[str, Any]:
    if bias not in ("smart", "fast"):
        # A pin that doesn't name a preference (update-offer flow, picker
        # card click) must PRESERVE the user's Smart/Fast choice — resetting
        # it here silently reverted people to smart.
        bias = current_bias()
    payload = {
        "family": family,
        "model_id": model_id,
        # M10: fast/smart preference rides beside the pick (default smart);
        # empty in the file means smart.
        "bias": bias if bias in ("smart", "fast") else None,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    payload = {k: v for k, v in payload.items() if v is not None}
    try:
        CHOICE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CHOICE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o640)
        tmp.replace(CHOICE_FILE)
    except OSError as exc:
        print(f"model-choice persist: {exc}", flush=True)
    return payload


def current_bias(choice: Optional[dict[str, Any]] = None) -> str:
    """Active fast/smart bias (M10): the choice file's value, default smart."""
    choice = choice if choice is not None else read_model_choice()
    return "fast" if choice.get("bias") == "fast" else "smart"


def update_bias(bias: str) -> dict[str, Any]:
    """Persist a bias change without touching family/model_id (re-plans only)."""
    if bias not in ("smart", "fast"):
        raise ValueError(f"unknown bias: {bias}")
    choice = read_model_choice()
    return write_model_choice(
        str(choice.get("family") or "auto"),
        model_id=choice.get("model_id")
        if isinstance(choice.get("model_id"), str)
        else None,
        bias=bias,
    )


def default_family_id(catalog: Optional[dict[str, Any]] = None) -> str:
    """The family marked `default: true`, else the first family."""
    cat = catalog if catalog is not None else load_catalog()
    for family in cat.get("families") or []:
        if isinstance(family, dict) and family.get("default"):
            return str(family.get("id") or "")
    families = [f for f in (cat.get("families") or []) if isinstance(f, dict)]
    return str(families[0].get("id") or "") if families else ""


def family_label(
    family_id: str, catalog: Optional[dict[str, Any]] = None
) -> Optional[str]:
    """Friendly family label ("Google Gemma") for user-facing messages.

    Returns None when the family id is unknown so callers can fall back to a
    generic phrase rather than showing a raw catalog id.
    """
    cat = catalog if catalog is not None else load_catalog()
    for family in cat.get("families") or []:
        if isinstance(family, dict) and str(family.get("id") or "") == family_id:
            maker = str(family.get("maker") or "").strip()
            name = str(family.get("name") or "").strip()
            if maker and name:
                return f"{maker} {name}"
            return name or None
    return None


def models_for_family(
    family_id: str,
    catalog: Optional[dict[str, Any]] = None,
    entries: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """A family's offered models, best (largest) first.

    With ``entries`` passed (unit-test seam) those are filtered; otherwise a
    discovery round-trip runs. When lemond is unreachable the result is empty —
    callers must treat that as "unknown", never as "family unavailable" for
    destructive decisions.
    """
    cat = catalog if catalog is not None else load_catalog()
    family = next(
        (f for f in (cat.get("families") or []) if isinstance(f, dict) and f.get("id") == family_id),
        None,
    )
    if family is None:
        return []
    if entries is None:
        entries = discover_models() or []
    return _family_models(family, entries)


# ------------------------------------------------------------------ planner


def best_fit_model(
    family_id: str,
    hardware: dict[str, Any],
    catalog: Optional[dict[str, Any]] = None,
    entries: Optional[list[dict[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """Largest model of a family lemond offers on this box.

    lemond already fit-filters its listing (D43: it owns the will-it-fit
    decision), so "best" is simply the largest listed match. Returns None when
    nothing in the family is offered for this hardware.
    """
    models = models_for_family(family_id, catalog, entries)
    return models[0] if models else None


def family_update_offer(
    family_id: str,
    models: list[dict[str, Any]],
    current_name: Optional[str],
) -> Optional[dict[str, Any]]:
    """Offer for a newer, higher-SMART model of the user's chosen family.

    ``current_name`` is what the planner serves right now (explicit choice or
    the resident weights). The offer exists only when the variant the user's
    own preference resolves to (BM round: never push a Dense download at a
    Fast user) has a strictly better-scoring replacement that is NOT already
    on disk — never for equal scores, downgrades, already-downloaded entries,
    or while discovery is offline.
    """
    if not current_name or not models:
        return None
    bias = effective_bias(models, current_bias())
    pick = _variant_pick(models, bias)
    if pick is None or pick["name"] == current_name:
        return None
    if pick.get("downloaded"):
        return None  # already on disk — nothing to offer
    stored = next((m for m in models if m["name"] == current_name), None)
    if stored is None or stored.get("score") is None:
        # The served model left the catalog (or predates scoring): no honest
        # baseline to claim an improvement against.
        return None
    pick_score = pick.get("score")
    if pick_score is None or not pick_score > stored["score"]:
        return None
    delta = round(pick_score - stored["score"], 1)
    return {
        "model_id": str(pick["name"]),
        # Full name for the Settings page; the landing picker leads with the
        # family instead (users don't read "35B-A3B").
        "display_name": str(pick["display_name"]),
        "best_score": round(float(pick_score)),
        "score_delta": int(delta) if float(delta).is_integer() else delta,
        "weights_gb": pick.get("weights_gb"),
    }


def families_view(
    hardware: dict[str, Any],
    catalog: Optional[dict[str, Any]] = None,
    entries: Optional[list[dict[str, Any]]] = None,
    loaded_model: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Picker payload: one entry per family with its offered models for this box.

    ``loaded_model`` is the model id lemond currently has resident (None when
    nothing is loaded): it drives the picker's third state — chosen *and*
    actually live — separately from the persisted choice.
    """
    cat = catalog if catalog is not None else load_catalog()
    choice = read_model_choice()
    offline = entries is None and discover_models() is None
    try:
        platform_budgets = budgets.compute_budgets(hardware)
    except Exception as exc:  # noqa: BLE001 — picker must render without math
        print(f"catalog: budget computation failed ({exc})", flush=True)
        platform_budgets = None
    out: list[dict[str, Any]] = []
    for family in cat.get("families") or []:
        if not isinstance(family, dict):
            continue
        family_id = str(family.get("id") or "")
        models = _family_models(
            family,
            entries if entries is not None else discover_models() or [],
            platform_budgets=platform_budgets,
        )
        # Bias-aware card facts: the SMART:/SIZE: tags and the note describe
        # the variant this preference would serve, so a Fast/Smart switch
        # visibly re-targets the family even before anything reloads. When
        # nothing fits this box the ranked list is empty — fall back to the
        # first listed offering so the card still shows what the family is.
        family_bias = effective_bias(models, current_bias(choice))
        ranked = bias_rank(models, family_bias)
        best = (auto_pick(ranked) if ranked else None) or (models[0] if models else None)
        loaded = bool(loaded_model) and any(
            m.get("name") == loaded_model or m.get("raw_id") == loaded_model
            for m in models
        )
        # The two download-state cells (Smart column / Fast column): each is
        # the family's top pick under that preference, with its downloaded
        # flag so the client can render available-vs-downloaded without math.
        # The columns describe the FAMILY's offerings (which preferences have
        # a variant at all + downloaded state), independent of the active
        # preference — a qualifying gate may leave a family with no Fast.
        variants = {
            pref: _variant_payload(pick)
            for pref, pick in (
                ("smart", _variant_pick(models, "smart")),
                ("fast", _variant_pick(models, "fast")),
            )
        }
        # Baseline for an update offer: the explicit pinned choice, falling
        # back to the resident weights (plain-picker users don't pin — without
        # this their model would swap silently at the next re-plan).
        current = (
            str(choice.get("model_id") or "")
            if str(choice.get("family") or "") == family_id
            and isinstance(choice.get("model_id"), str)
            else ""
        )
        if not current and loaded:
            current = str(loaded_model)
        if not current:
            # No pin, nothing resident — but the family may already have
            # downloaded weights, which is exactly what the planner will
            # serve on the next click (consent rule). The update offer must
            # exist from the moment that download finishes, not only after
            # the first load (BM round: Qwen3.8 downloaded, clicked, old
            # weights served, and no hint anywhere that Qwen4 existed).
            sticky = _sticky_pick(models)
            if sticky is not None and sticky.get("downloaded"):
                current = str(sticky["name"])
        out.append(
            {
                **family,
                "models": models,
                "best_fit": best,
                "variants": variants,
                "fits": best is not None,
                # Discovery offline: the picker must not read as "this family
                # cannot fit" — that phrasing sends users to re-pick. Say why.
                "unavailable": bool(offline and not models),
                "selected": str(choice.get("family") or "auto") == family_id,
                "loaded": loaded,
                "update": family_update_offer(family_id, models, current)
                if str(choice.get("family") or "") == family_id
                else None,
            }
        )
    return out


def _match_by_id(
    models: list[dict[str, Any]], model_id: Any
) -> Optional[dict[str, Any]]:
    if not isinstance(model_id, str) or not model_id:
        return None
    for model in models:
        if model["name"] == model_id or model.get("raw_id") == model_id:
            return model
    return None


# A "Fast" variant must earn its label (BM round: Qwen fast picked a 0.6B —
# technically the quickest thing in the family and an absurd answer). The pick
# must be meaningfully quicker than the Smart pick AND not much worse at the
# job; otherwise the family has no Fast variant and the preference is inert.
FAST_SPEEDUP_MIN = 1.3
FAST_SCORE_MARGIN = 10.0  # ten whatmodel points worse is "just small"


def _fit_number(model: dict[str, Any], key: str) -> Optional[float]:
    value = (model.get("fit") or {}).get(key)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _decode_speedup(
    fast: dict[str, Any], smart: dict[str, Any]
) -> Optional[float]:
    """How many times quicker ``fast`` decodes than ``smart``, or None.

    Projected t/s when both rows have one (spilled / CPU-only rows get those
    from classify_fit). Otherwise — resident platforms like UMA never get a
    projected t/s, and there decode speed IS bandwidth over bytes-moved — fall
    back to the inverse reads-per-token ratio. LFM2 vs LFM2.5: same 1B-active
    shape, near-identical GGUF sizes ⇒ ratio ≈ 1 ⇒ no Fast variant.
    """
    fast_tps = _fit_number(fast, "conservative_tps")
    smart_tps = _fit_number(smart, "conservative_tps")
    if fast_tps and smart_tps:
        return fast_tps / smart_tps
    fast_reads = _fit_number(fast, "weight_reads_per_token_gb")
    smart_reads = _fit_number(smart, "weight_reads_per_token_gb")
    if fast_reads and smart_reads:
        return smart_reads / fast_reads  # fewer bytes/token ⇒ quicker decode
    return None


def _variant_pick(
    models: list[dict[str, Any]], pref: str
) -> Optional[dict[str, Any]]:
    """The family's top usable pick under a preference (Smart / Fast).

    Drawn from candidates that clear the fit gates — an unavailable variant
    renders as an empty cell, not as a broken offer. ``pref == "fast"`` adds
    the qualify gates: if the quickest candidate is not meaningfully quicker
    than the Smart pick, or is much worse at the job, there IS no Fast variant.
    """
    ranked = bias_rank(models, pref)
    fast = auto_pick(ranked) if ranked else None
    if pref != "fast" or fast is None:
        return fast
    smart_ranked = bias_rank(models, "smart")
    smart = auto_pick(smart_ranked) if smart_ranked else None
    if smart is None:
        return fast
    if fast.get("name") == smart.get("name"):
        return None  # the ranking already agrees — no distinct variant
    # A spilled candidate can never out-decode a resident one: whatever the
    # bandwidth math says, resident wins by construction.
    fast_placement = (fast.get("fit") or {}).get("placement")
    smart_placement = (smart.get("fit") or {}).get("placement")
    if fast_placement != "resident" and smart_placement == "resident":
        return None
    speedup = _decode_speedup(fast, smart)
    if speedup is None or speedup < FAST_SPEEDUP_MIN:
        # No demonstrable speed-up (or no data to claim one) — no Fast.
        return None
    fast_score, smart_score = fast.get("score"), smart.get("score")
    if (
        isinstance(fast_score, (int, float))
        and isinstance(smart_score, (int, float))
        and smart_score - fast_score > FAST_SCORE_MARGIN
    ):
        return None  # a much worse model is not "Fast", it's just small
    return fast


def effective_bias(models: list[dict[str, Any]], bias: str) -> str:
    """The preference that actually resolves for this family.

    A "fast" request on a family without a qualifying Fast variant plans
    exactly like "smart" — the selector has no impact there (BM round).
    """
    if bias != "fast":
        return bias
    return "fast" if _variant_pick(models, "fast") is not None else "smart"


def _variant_payload(pick: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not pick:
        return None
    return {
        "id": pick.get("id"),
        "name": pick.get("name"),
        "display_name": pick.get("display_name"),
        "weights_gb": pick.get("weights_gb"),
        "score": pick.get("score"),
        "downloaded": bool(pick.get("downloaded")),
    }


def _sticky_pick(
    models: list[dict[str, Any]],
    loaded_model: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """The model to serve from a family's ranked offerings without asking.

    Consent rule: an engine bump that adds a better-scoring entry must never
    move a user (or start a multi-GB pull) on its own. Preference: the weights
    lemond has resident, else anything already downloaded, else — first boot,
    nothing local — the best fit. ``models`` are score-sorted.
    """
    if not models:
        return None
    if loaded_model:
        for model in models:
            if model["name"] == loaded_model or model.get("raw_id") == loaded_model:
                return model
    for model in models:
        if model.get("downloaded"):
            return model
    return models[0]


def resolve_plan_choice(
    hardware: dict[str, Any],
    catalog: Optional[dict[str, Any]] = None,
    entries: Optional[list[dict[str, Any]]] = None,
    loaded_model: Optional[str] = None,
) -> tuple[str, Optional[dict[str, Any]], str]:
    """(family_id, model to serve, hold note) for the planner.

    ``hold_note`` explains a sticky pick that passed over a better-scoring
    catalog entry (empty when the plan follows the ranking normally).
    """
    cat = catalog if catalog is not None else load_catalog()
    choice = read_model_choice()
    family = str(choice.get("family") or "auto")
    model_id = choice.get("model_id")
    if family and family != "auto":
        matches = models_for_family(family, cat, entries)
        try:
            # M10: sticky picks are drawn from candidates that fit the box —
            # a resident model below the context floor or over budget is not
            # "what the user already has", it is what made the beta box slow.
            attach_fits(matches, budgets.compute_budgets(hardware))
        except Exception as exc:  # noqa: BLE001 — consent rule stands on rank alone
            print(f"catalog: fit attach failed in plan ({exc})", flush=True)
        ranked = bias_rank(matches, effective_bias(matches, current_bias(choice)))
        pinned = _match_by_id(matches, model_id)
        if pinned is not None:
            # M10 switch rule: the preference may re-target a pinned family
            # WITHOUT a prompt when the variant it wants is already on disk
            # (both variants downloaded ⇒ switching is free; nothing starts a
            # download behind the user's back). A target that needs a download
            # keeps serving the pin — the picker offers that switch instead.
            best = auto_pick(ranked)
            if (
                switch_intent(choice)
                and best is not None
                and best is not pinned
                and best.get("fit", {}).get("usable")
                and best.get("downloaded")
            ):
                return family, best, (
                    f" Switched to {_pretty_name(str(best['name']))} "
                    "to match your Smart/Fast preference."
                )
            return family, pinned, ""
        # No usable pin: hold what the user already has rather than adopting
        # whatever a catalog update just made "best" (consent rule above).
        # Sticky holds only among candidates that clear both gates — holding a
        # known-slow or below-floor model is the beta-box bug all over again.
        sticky = _sticky_pick(
            [m for m in ranked if m.get("fit", {}).get("usable")], loaded_model
        )
        if sticky is not None and sticky.get("fit", {}).get("placement"):
            best = auto_pick(ranked)
            # Preference changed since the last serve AND the new pick is
            # already on disk: switch silently. A download-needing target
            # keeps serving — the picker asks first.
            if (
                switch_intent(choice)
                and best is not None
                and best is not sticky
                and best.get("fit", {}).get("usable")
                and best.get("downloaded")
            ):
                return family, best, (
                    f" Switched to {_pretty_name(str(best['name']))} "
                    "to match your Smart/Fast preference."
                )
            note = (
                f" Holding {_pretty_name(str(sticky['name']))} — you already "
                f"have it; switching to {_pretty_name(str(best['name']))} needs "
                "a download. Pick it in the model list when you want it."
                if sticky is not best
                else ""
            )
            return family, sticky, note
        # Preference changed since the last serve and the bias-best needs a
        # download while nothing usable is resident: keep serving whatever we
        # served before (if still offered) — the picker asks before any pull.
        best = auto_pick(ranked)
        if (
            switch_intent(choice)
            and best is not None
            and not best.get("downloaded")
        ):
            prev = _match_by_id(matches, read_served().get("model_id"))
            if prev is not None:
                return family, prev, (
                    f" Holding {_pretty_name(str(prev['name']))} — switching "
                    f"to {_pretty_name(str(best['name']))} needs a download. "
                    "Pick it in the model list when you want it."
                )
        # Chosen family has nothing that fits — return the family id with no
        # explicit model so plan_model can report the fallback in `reason`.
        return family, None, ""
    return "auto", None, ""


def _llamacpp_backend_state(hardware: dict[str, Any], backend: str) -> Optional[str]:
    """Read recipe backend state from proxied lemond /v1/system-info."""
    info = ((hardware.get("lemond") or {}).get("system_info") or {})
    backends = (
        ((info.get("recipes") or {}).get("llamacpp") or {}).get("backends") or {}
    )
    meta = backends.get(backend)
    if isinstance(meta, dict):
        state = meta.get("state")
        return str(state) if state is not None else None
    return None


def _detected_vendors(hardware: dict[str, Any]) -> set[str]:
    vendors = set()
    for gpu in hardware.get("gpus") or []:
        if isinstance(gpu, dict) and gpu.get("vendor"):
            vendors.add(str(gpu["vendor"]))
    return vendors


def _llamacpp_backends(hardware: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The llamacpp backends lemond reports for this host, keyed by id.

    Each meta carries `state` (installed/installable/unsupported/…),
    `tier` (core/experimental/guest) and `format` (native/container) —
    the D43 contract: the control plane reads what lemond reports and adds
    only policy on top.
    """
    info = ((hardware.get("lemond") or {}).get("system_info") or {})
    backends = (
        ((info.get("recipes") or {}).get("llamacpp") or {}).get("backends") or {}
    )
    return {k: v for k, v in backends.items() if isinstance(v, dict)}


def _container_tool_ready() -> bool:
    """True when the docker socket lemond's container engines need is present.

    The appliance runs modules over the same daemon (docker.socket), so its
    presence is the whole preflight — no hardware reasoning here.
    """
    return os.path.exists("/var/run/docker.sock")


def _pick_container_backend(
    installed: dict[str, dict[str, Any]],
) -> Optional[str]:
    """Highest-priority container backend lemond reports as installed.

    Tier preference core > experimental > guest (upstream's own ordering);
    gated on the container-tool preflight. Returns the backend id
    (e.g. ``halobox``) or None.
    """
    if not _container_tool_ready():
        return None
    tier_rank = {"core": 0, "experimental": 1, "guest": 2}
    candidates = [
        (name, meta)
        for name, meta in installed.items()
        if str(meta.get("format") or "") == "container"
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda item: (
            tier_rank.get(str(item[1].get("tier") or "guest"), 3),
            item[0],
        )
    )
    return candidates[0][0]


def select_backend(hardware: dict[str, Any]) -> str:
    """Pick the llamacpp backend to load with, from what lemond reports.

    Preference order (D43): the vendor's native backend when installed
    (NVIDIA CUDA, AMD Vulkan — the Nix-built production path), then a
    container engine lemond itself has installed and offers for this host
    (the destination: new upstream engines arrive as installable containers,
    no repackaging), then CPU. Vendor inference survives only as the
    fallback for hardware fixtures without system-info.
    """
    vendors = _detected_vendors(hardware)
    native_preference: list[str] = []
    if "nvidia" in vendors:
        native_preference.append("cuda")
    if "amd" in vendors:
        native_preference.append("vulkan")

    backends = _llamacpp_backends(hardware)
    if backends:
        installed = {
            name: meta
            for name, meta in backends.items()
            if str(meta.get("state") or "") == "installed"
        }
        native_reported = next(
            (cand for cand in native_preference if cand in backends), None
        )
        if native_reported is not None:
            # The vendor's own backend is lemond's primary answer. Installed →
            # load with it; unsupported/installable → return it anyway so the
            # plan gate refuses loudly WITH lemond's narrative (silently
            # re-routing to CPU is the exact regression the residency guard
            # exists for) — unless an installed container engine can take
            # over, which is the retirement endgame (D43).
            meta = backends.get(native_reported) or {}
            if str(meta.get("state") or "") == "installed":
                return native_reported
            if str(meta.get("state") or "") == "unsupported":
                container = _pick_container_backend(installed)
                if container is not None:
                    return container
            return native_reported
        # No vendor-native backend in lemond's report (e.g. a box whose only
        # engines are containers): best installed container, then CPU.
        container = _pick_container_backend(installed)
        if container is not None:
            return container
        if "cpu" in installed:
            return "cpu"

    if "nvidia" in vendors:
        return "cuda"
    if "amd" in vendors:
        return "vulkan"
    return "cpu"


def plan_model(
    hardware: dict[str, Any],
    catalog: Optional[dict[str, Any]] = None,
    entries: Optional[list[dict[str, Any]]] = None,
    loaded_model: Optional[str] = None,
) -> dict[str, Any]:
    """Pick the model to serve: the user's choice, else the default family's
    largest offering, else a cross-family fallback."""
    cat = catalog if catalog is not None else load_catalog()
    if entries is None:
        discovered = discover_models()
        offline = discovered is None
        entries = discovered or []
    else:
        offline = False
    vram = max_gpu_vram_gb(hardware)
    ram = float(hardware.get("ram_gb") or 0)
    backend = select_backend(hardware)
    backend_state = _llamacpp_backend_state(hardware, backend)

    if backend_state in ("installable", "unsupported"):
        # Surface lemond's own narrative (P5.3): the portal shows WHY the
        # backend is not loadable — a missing container tool, an old kernel,
        # an uninstalled engine — instead of a generic error.
        meta = _llamacpp_backends(hardware).get(backend) or {}
        narrate = " ".join(
            str(meta.get(key) or "").strip()
            for key in ("message", "action")
            if meta.get(key)
        )
        reason = f"llamacpp:{backend} backend is '{backend_state}', expected installed."
        if narrate:
            reason += f" {narrate}"
        return {
            "state": "not-ready",
            "reason": reason,
            "selection": None,
            "catalog_version": cat.get("version"),
            "max_vram_gb": vram,
        }

    family_id, explicit, held_note = resolve_plan_choice(
        hardware, cat, entries, loaded_model=loaded_model
    )
    if explicit is not None:
        if held_note:
            # A sticky hold is not a user selection — say what is being held
            # and why, not "user-selected".
            reason = held_note.strip() + f" (family {family_id})."
        else:
            reason = (
                f"Using user-selected "
                f"{explicit.get('display_name') or explicit.get('name')} "
                f"(family {family_id})."
            )
        return {
            "state": "selected",
            "reason": reason,
            "selection": explicit,
            "family": family_id,
            "catalog_version": cat.get("version"),
            "max_vram_gb": vram,
        }

    # Auto (or a chosen family with nothing offered): walk the families in
    # config order — default first — and take the first with an offering.
    user_bias = current_bias(read_model_choice())
    try:
        platform_budgets = budgets.compute_budgets(hardware)
    except Exception as exc:  # noqa: BLE001 — plan must degrade, not crash
        print(f"catalog: budget computation failed in plan ({exc})", flush=True)
        platform_budgets = None
    ordered = [f for f in (cat.get("families") or []) if isinstance(f, dict)]
    ordered.sort(key=lambda f: not bool(f.get("default")))
    user_chose_family = family_id not in ("auto",) and family_id != default_family_id(cat)
    for family in ordered:
        fid = str(family.get("id") or "")
        models = _family_models(family, entries, platform_budgets=platform_budgets)
        if not models:
            continue
        # M10: auto planning ranks by the active bias and only among candidates
        # that fit the box (placement exists) — a top-scoring model that cannot
        # hold the floor context is not offered to auto users.
        ranked = bias_rank(models, effective_bias(models, user_bias))
        if not ranked:
            continue
        best = ranked[0]
        # Auto users get the same consent rule: hold resident/downloaded
        # weights instead of adopting a catalog update's new best.
        usable_ranked = [m for m in ranked if m.get("fit", {}).get("usable")]
        chosen = _sticky_pick(usable_ranked, loaded_model) or auto_pick(ranked)
        if chosen is None:
            continue
        pretty = _pretty_name(str(chosen["name"]))
        spill_note = (
            " It runs partly from system memory, so replies come back slower."
            if isinstance(chosen.get("fit"), dict)
            and chosen["fit"].get("placement") == "spilled"
            else ""
        )
        hold_note = (
            f" (holding your current model; {_pretty_name(best['name'])} "
            f"is available as an update in the model picker)"
            if chosen is not best
            else ""
        )
        if user_chose_family and fid != family_id:
            reason = (
                f"Falling back to {pretty} (family {fid}) — the chosen family "
                f"has no model offered for this hardware."
            )
        elif vram > 0:
            reason = (
                f"Selected {pretty} (family {fid}) for {vram:g} GiB GPU VRAM "
                f"and {ram:g} GiB system RAM.{hold_note}{spill_note}"
            )
        else:
            reason = (
                f"Selected {pretty} (family {fid}) for CPU inference "
                f"with {ram:g} GiB system RAM.{hold_note}{spill_note}"
            )
        return {
            "state": "selected",
            "reason": reason,
            "selection": chosen,
            "family": fid,
            "catalog_version": cat.get("version"),
            "max_vram_gb": vram,
        }

    if offline:
        return {
            "state": "not-ready",
            "reason": "Cannot reach lemond's model catalog; retrying.",
            "selection": None,
            "family": family_id,
            "catalog_version": cat.get("version"),
            "max_vram_gb": vram,
        }
    return {
        "state": "not-ready",
        "reason": (
            f"No catalog model fits the largest GPU ({vram:g} GiB VRAM, "
            f"{ram:g} GiB RAM)."
        ),
        "selection": None,
        "family": family_id,
        "catalog_version": cat.get("version"),
        "max_vram_gb": vram,
    }


# ------------------------------------------------- M10 fit/speed classification
#
# Pure functions over a picker row (as shaped by _family_models) plus the
# platform budgets (budgets.compute_budgets). Design record:
# documentation/roadmap/M10/2026-12-24.MODEL-SPEED-BIAS.md. Nothing here calls
# out to lemond or the filesystem — classification is testable against plain
# fixtures.

_ACTIVE_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)B-A(\d+(?:\.\d+)?)B", re.IGNORECASE
)

# Fallback bytes-per-parameter for a checkpoint quant suffix, used only when
# lemond's listing omits a size (user-registered models). Rough by design —
# an estimated weight never clears a gate alone.
_QUANT_BYTES_PER_PARAM = (
    ("iq4", 0.5), ("q4", 0.5), ("iq3", 0.4), ("q3", 0.4),
    ("q2", 0.32), ("q5", 0.6), ("q6", 0.72), ("q8", 1.0), ("f16", 2.0),
)

# Smart-bias margin (score points): never trade ~4x decode speed for less.
SCORE_MARGIN = 2.0


def _relax_with_measurement(row: dict[str, Any]) -> None:
    """Fold a real measurement over the derived projection (phase 3).

    A measured decode rate on this box supersedes the conservative RAM-
    bandwidth lower bound: if lemond's usage log shows this model actually
    decoding above the speed floor here, it is eligible — the projection was
    only ever a stand-in for data. Context-floor and native-window gates are
    NOT relaxed by measurements; they are budget facts, not projections.
    """
    fit = row.get("fit")
    if not isinstance(fit, dict) or not fit.get("placement"):
        return
    import calibration

    measured = calibration.measured_tps(str(row.get("raw_id") or row.get("name") or ""))
    if not measured:
        return
    fit["measured_tps"] = round(float(measured), 2)
    if float(measured) >= budgets.MIN_USABLE_TPS and not fit["usable"]:
        fit["meets_speed_floor"] = True
        fit["slow"] = False
        fit["usable"] = fit["ctx_window_tokens"] >= budgets.CTX_FLOOR_TOKENS


def _quant_bytes_per_param(checkpoint: str) -> float:
    suffix = str(checkpoint or "").rsplit(":", 1)[-1].lower()
    for token, bpp in _QUANT_BYTES_PER_PARAM:
        if token in suffix:
            return bpp
    return 0.6


def model_profile(entry: dict[str, Any], wm: Optional[dict]) -> dict[str, Any]:
    """Total/active params and MoE-ness, derived — never hand-listed.

    Total params prefer the whatmodel row (release-time snapshot); active
    params come from the name's ``A..B`` token. A name without one is dense.
    Names that match no score row are flagged ``unknown``: classification then
    treats them as dense-equivalent (never spill-eligible) until lemond exposes
    a queryable attribute (D41).
    """
    m = _ACTIVE_TOKEN_RE.search(str(entry.get("name") or ""))
    total_b = float(wm["params_b"]) if wm and wm.get("params_b") else None
    active_b: Optional[float] = None
    moe = False
    source = "unknown"
    if m:
        try:
            if total_b is None:
                total_b = float(m.group(1))
            active_b = float(m.group(2))
            moe = True
            source = "name-token" + ("+score-row" if wm else "")
        except ValueError:  # pragma: no cover — regex guarantees floats
            pass
    elif wm and wm.get("params_b"):
        source = "score-row"
    return {
        "total_params_b": total_b,
        "active_params_b": active_b,
        "moe": moe,
        "source": source,
        # Unknown shape ⇒ dense-conservative: not spill-eligible.
        "active_unknown": total_b is None or (moe and active_b is None),
    }


def _weights_gb(row: dict[str, Any], profile: dict[str, Any]) -> tuple[float, str]:
    """Authoritative = lemond listing size; estimate only as a fallback.

    An estimated weight is flagged and must never clear a fit/floor gate by
    itself (the caller enforces this via ``weights_source``).
    """
    size = row.get("size_gb")
    if isinstance(size, (int, float)) and float(size) > 0:
        return float(size), "lemond-listing"
    total_b = profile.get("total_params_b") or 0.0
    bpp = _quant_bytes_per_param(str(row.get("checkpoint") or ""))
    return round(total_b * bpp, 2), "estimated"


def classify_fit(row: dict[str, Any], platform_budgets: dict[str, Any]) -> dict[str, Any]:
    """Fit/speed/context classification for one candidate model.

    Returns placement ('resident' | 'spilled'), whether the model fits its
    platform budget at the floor context, whether it meets the conservative
    decode-speed floor when placed outside VRAM, and the offered context
    window (tier target clamped by native max and what the spare budget can
    hold, rounded down to a FlashAttention tile).
    """
    platform = str(platform_budgets.get("platform") or "cpu_only")
    tier = dict(platform_budgets.get("context_tier") or {})
    wm = row.get("_wm")
    profile = model_profile(row, wm)
    weights_gb, weights_source = _weights_gb(row, profile)

    active_ratio = 1.0
    if profile["moe"] and profile["total_params_b"]:
        active_ratio = (profile["active_params_b"] or profile["total_params_b"]) / profile[
            "total_params_b"
        ]

    tier_target = int(tier.get("target_ctx_tokens") or budgets.CTX_FLOOR_TOKENS)
    k_dtype = str(tier.get("kv_k_dtype") or "q8_0")
    v_dtype = str(tier.get("kv_v_dtype") or "q8_0")
    kv_bpt = budgets.estimate_kv_bytes_per_token(weights_gb) * budgets.kv_dtype_ratio(
        k_dtype, v_dtype
    )
    floor_kv_gib = kv_bpt * budgets.CTX_FLOOR_TOKENS / 1024 ** 3

    ram_budget = platform_budgets.get("spill_budget_gb")
    if platform == "discrete":
        capacity = float(platform_budgets.get("usable_vram_gb") or 0.0)
        combined = capacity + (float(ram_budget) if ram_budget else 0.0)
    elif platform == "uma":
        # Never spills: the combined number is exactly the pool.
        capacity = float(platform_budgets.get("pool_budget_gb") or 0.0)
        combined = capacity
    else:
        capacity = 0.0
        combined = float(ram_budget) if ram_budget else 0.0

    fits = weights_gb + floor_kv_gib <= capacity + 1e-9
    if platform == "discrete":
        spilled_ok = (not fits) and weights_gb + floor_kv_gib <= combined + 1e-9
    elif platform == "cpu_only":
        # CPU-only *is* the spill target; fitting RAM is the whole game.
        spilled_ok = not fits and weights_gb + floor_kv_gib <= combined + 1e-9
    else:
        spilled_ok = False  # UMA never spills

    placement = "resident" if fits else ("spilled" if spilled_ok else None)

    # Conservative decode lower bound for anything living in system RAM. A
    # model whose shape is unknown is treated dense (not spill-eligible), and
    # an estimated weight never clears a gate by itself.
    ram_bw = platform_budgets.get("ram_bw_gbs")
    reads_per_token_gb = weights_gb * active_ratio
    conservative_tps: Optional[float] = None
    needs_speed_gate = placement == "spilled" or (
        platform == "cpu_only" and placement is not None
    )
    if needs_speed_gate and ram_bw and reads_per_token_gb > 0:
        conservative_tps = round(ram_bw / reads_per_token_gb, 2)
    meets_speed_floor = (
        placement == "resident"
        if platform != "cpu_only"
        else True  # decided by the speed gate below for CPU-only
    )
    if (platform == "discrete" and placement == "spilled") or platform == "cpu_only":
        meets_speed_floor = bool(
            conservative_tps is not None
            and conservative_tps >= budgets.MIN_USABLE_TPS
            and weights_source != "estimated"
        )

    # Context window: tier target, clamped by the model's native max (when
    # lemond reports one) and by what spare budget can hold at this dtype,
    # rounded down to a tile. Below-floor ⇒ unusable regardless of speed.
    spare_gib = 0.0
    if placement == "resident":
        spare_gib = capacity - weights_gb if platform != "cpu_only" else combined - weights_gb
    elif placement == "spilled":
        spare_gib = combined - weights_gb
    achievable_floor_ctx = (
        budgets.CTX_FLOOR_TOKENS + (spare_gib * 1024 ** 3) / kv_bpt
        if placement and spare_gib >= 0
        else 0.0
    )
    native_max = row.get("max_context_tokens")
    window = min(float(tier_target), float(achievable_floor_ctx))
    if isinstance(native_max, (int, float)) and native_max > 0:
        window = min(window, float(native_max))
    ctx_window_tokens = budgets.round_to_tile(int(window)) if placement else 0

    usable = bool(
        placement
        and meets_speed_floor
        and ctx_window_tokens >= budgets.CTX_FLOOR_TOKENS
        and weights_source != "estimated"
    )
    return {
        "placement": placement,
        "fits": bool(placement),
        "usable": usable,
        "meets_speed_floor": bool(meets_speed_floor) if placement else False,
        "slow": bool(placement and not meets_speed_floor),
        "ctx_window_tokens": ctx_window_tokens,
        "kv_k_dtype": k_dtype,
        "kv_v_dtype": v_dtype,
        "weights_gb": weights_gb,
        "weights_source": weights_source,
        "active_params_b": profile["active_params_b"],
        "total_params_b": profile["total_params_b"],
        "moe": profile["moe"],
        "active_unknown": profile["active_unknown"],
        "weight_reads_per_token_gb": round(reads_per_token_gb, 3),
        "conservative_tps": conservative_tps,
    }


def usable_candidates(
    classified: list[tuple[dict[str, Any], dict[str, Any]]]
) -> list[dict[str, Any]]:
    """Rows that may be offered, with the CPU-only below-floor fallback.

    Everything that clears both gates passes. If *nothing* does and a slow
    candidate exists (CPU-only boxes), the fastest of those is still offered —
    labeled slow — rather than an empty picker.
    """
    good = [fit for row, fit in classified if fit["usable"]]
    if good:
        return good
    slow = [(row, fit) for row, fit in classified if fit["placement"]]
    slow.sort(key=lambda pair: pair[1].get("conservative_tps") or 0.0, reverse=True)
    return [slow[0][1]] if slow else []


def load_options_for(
    selection: dict[str, Any], hardware_report: dict[str, Any]
) -> dict[str, Any]:
    """Context size + KV-cache flags for a load request (M10 context tiers).

    The window is the classification's clamped tier window, but never below
    `CTX_FLOOR_TOKENS`, and a family override may only raise it. A model whose
    native window sits below the floor gets its native maximum: llama-server
    cannot serve what the training run never had, and the picker surfaces that
    model as below-floor rather than silently wasting memory. Classification
    failures fail open (family ctx + tier dtypes) — a math bug must never block
    loading.
    """
    try:
        platform_budgets = budgets.compute_budgets(hardware_report)
        tier = dict(platform_budgets.get("context_tier") or {})
        k_dtype = str(tier.get("kv_k_dtype") or "q8_0")
        v_dtype = str(tier.get("kv_v_dtype") or "q8_0")
        fit = classify_fit(dict(selection, _wm=_match_score(selection, load_scores())),
                           platform_budgets)
    except Exception:  # noqa: BLE001 — fail open with conservative defaults
        return {
            "ctx_size": budgets.CTX_FLOOR_TOKENS,
            "llamacpp_args": "-ctk q8_0 -ctv q8_0",
            "below_floor": False,
            "placement": None,
        }

    family_override = selection.get("ctx_size")
    ctx = max(int(fit["ctx_window_tokens"] or 0), budgets.CTX_FLOOR_TOKENS)
    if isinstance(family_override, int) and family_override > ctx:
        ctx = family_override
    below_floor = bool(
        fit["placement"]
        and fit["ctx_window_tokens"]
        and fit["ctx_window_tokens"] < budgets.CTX_FLOOR_TOKENS
    )
    if below_floor and isinstance(fit["ctx_window_tokens"], int):
        # Native window below the floor on an explicitly chosen model: serve
        # what it was trained for instead of padding past training.
        ctx = min(ctx, fit["ctx_window_tokens"])
    return {
        "ctx_size": int(ctx),
        "llamacpp_args": budgets.llamacpp_kv_args(k_dtype, v_dtype),
        "below_floor": below_floor,
        "placement": fit.get("placement"),
    }


def attach_fits(models: list[dict[str, Any]], platform_budgets: dict[str, Any]) -> None:
    """Ensure every row carries its M10 classification under ``fit``."""
    for m in models:
        if not isinstance(m.get("fit"), dict):
            try:
                m["fit"] = classify_fit(m, platform_budgets)
            except Exception as exc:  # noqa: BLE001 — display math only
                print(f"catalog: classification failed for {m.get('id')}: {exc}", flush=True)
        _relax_with_measurement(m)


def _score_key(m: dict[str, Any]) -> tuple[int, float]:
    return (m.get("score") is None, -(m.get("score") or 0.0))


def bias_rank(models: list[dict[str, Any]], bias: str) -> list[dict[str, Any]]:
    """Order a family's rows for auto-planning under the active M10 bias.

    Only candidates with a placement (they fit their platform budget at the
    floor context) are eligible — a model that cannot be served acceptably is
    never auto-picked, however high it scores. Ranking applies to planning;
    the picker still lists every offering.
    """
    eligible = [
        m for m in models if isinstance(m.get("fit"), dict) and m["fit"].get("placement")
    ]
    usable_first = lambda m: (not m["fit"]["usable"],)  # noqa: E731
    if bias == "fast":
        # Smallest quant-aware weight reads per token wins (Q8 vs UD-Q4 of the
        # same architecture order by bytes read, not active params); score
        # breaks ties.
        eligible.sort(
            key=lambda m: (
                usable_first(m),
                round(float(m["fit"].get("weight_reads_per_token_gb") or 9_999.0), 3),
                *_score_key(m),
            )
        )
        return eligible
    # Smart: quality score first; then the margin rule — a spilled top pick
    # yields to a resident one within SCORE_MARGIN points (never trade ~4x
    # decode speed for a couple of score points).
    eligible.sort(key=lambda m: (usable_first(m), *_score_key(m)))
    if eligible and eligible[0]["fit"].get("placement") == "spilled":
        residents = [
            (i, m)
            for i, m in enumerate(eligible)
            if m["fit"].get("placement") == "resident" and m["fit"]["usable"]
        ]
        if residents:
            i, best_resident = max(residents, key=lambda pair: (pair[1].get("score") or 0.0))
            if (best_resident.get("score") or 0.0) >= (eligible[0].get("score") or 0.0) - SCORE_MARGIN:
                eligible.insert(0, eligible.pop(i))
    return eligible


def auto_pick(ranked: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The model to actually serve from a bias-ranked list.

    Usable candidates win in rank order. If nothing clears both gates (the
    CPU-only case), the fastest slow candidate is still offered — labeled
    slow by its ``fit`` — rather than an empty plan.
    """
    if not ranked:
        return None
    for m in ranked:
        if isinstance(m.get("fit"), dict) and m["fit"].get("usable"):
            return m
    return max(
        ranked,
        key=lambda m: float((m.get("fit") or {}).get("conservative_tps") or 0.0),
    )
