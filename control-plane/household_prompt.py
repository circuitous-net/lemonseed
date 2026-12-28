#!/usr/bin/env python3
"""Canonical household identity prompt — one text, per-surface renderers.

The consolidated Lemonseed persona ships inside ``owui-policy.json``: the
manifest is the canonical store because it already rides the control-plane
package (nix copy list) and is hash-tracked end-to-end (``policy_hash`` →
LKG snapshot / re-seed gating), so a persona edit propagates through the
same audited path as every other managed setting.

Surfaces differ in *how* they consume identity text, and that difference is
encoded here rather than in each consumer:

* **Open WebUI** — row-level ``params.system``. The canonical text goes out
  verbatim; its unspaced ``{{USER_NAME}}`` / ``{{CURRENT_DATE}}`` tokens are
  substituted per request by OWUI's ``prompt_template()`` (exact match —
  spaced variants silently never substitute).
* **Hermes Agent** — ``$HERMES_HOME/SOUL.md`` (M10 proposal). SOUL.md loads
  verbatim (no template variables exist there) and Hermes already injects
  date, time and user context through its own runtime tiers, so the Hermes
  renderer drops the token-bearing sentences entirely and refuses to emit
  leftover brace characters.

Any future surface must add an explicit renderer below. Copy-pasting the
persona text into a new surface is how drift starts; the engine tests pin
all manifest copies identical, and this module is the only sanctioned read
path for consumers outside the manifest itself.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

CP_DIR = Path(__file__).resolve().parent
DEFAULT_MANIFEST = CP_DIR / "owui-policy.json"

# Exact-match OWUI tokens (backend/open_webui/utils/task.py prompt_template).
TOKEN_RE = re.compile(r"\{\{[A-Z][A-Z_]*\}\}")
# Any brace-space-brace shape OWUI would never substitute — reject loudly.
_SPACED_TOKEN_RE = re.compile(r"\{\{\s|\s\}\}")


class PromptError(RuntimeError):
    """The canonical persona cannot be read, or a surface render is unsafe."""


def _collect_sites(manifest: dict) -> list[tuple[str, str]]:
    """Every embedded copy of the persona, as ``(location, text)`` pairs."""
    sites: list[tuple[str, str]] = []
    try:
        seed = manifest["settings"]["entries"]["models.default_params"]["value"]
        sites.append(("settings models.default_params.value.system", seed["system"]))
    except (KeyError, TypeError) as exc:
        raise PromptError(f"manifest lacks the global system seed: {exc}") from exc
    try:
        definitions = manifest["entities"]["models"]["definitions"]
    except (KeyError, TypeError) as exc:
        raise PromptError(f"manifest lacks model definitions: {exc}") from exc
    if not isinstance(definitions, dict) or not definitions:
        raise PromptError("manifest model definitions are empty")
    for model_id, definition in sorted(definitions.items()):
        try:
            sites.append((f"entities.models.definitions.{model_id}.params.system",
                          definition["params"]["system"]))
        except (KeyError, TypeError) as exc:
            raise PromptError(
                f"definition {model_id!r} lacks params.system: {exc}"
            ) from exc
    return sites


def load_canonical(manifest_path: Optional[Path] = None) -> str:
    """Read the persona text, failing loudly if the shipped copies disagree.

    The three manifest sites (global default-params seed + one per model
    definition) must carry byte-identical text; a divergence means the
    manifest was hand-edited inconsistently and no surface may provision
    from it until the copies are reconciled.
    """
    path = Path(manifest_path) if manifest_path is not None else DEFAULT_MANIFEST
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PromptError(f"cannot read manifest {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise PromptError(f"manifest {path} is not valid JSON: {exc}") from exc
    sites = _collect_sites(manifest)
    texts = {text for _, text in sites}
    if len(texts) != 1:
        locations = ", ".join(loc for loc, _ in sites)
        raise PromptError(
            f"persona copies disagree across {len(sites)} manifest sites "
            f"({locations}); reconcile them before provisioning any surface"
        )
    return sites[0][1]


def render_owui(text: Optional[str] = None) -> str:
    """OWUI form-data value: canonical text verbatim, tokens included."""
    persona = load_canonical() if text is None else text
    if _SPACED_TOKEN_RE.search(persona):
        raise PromptError(
            "spaced placeholder forms never substitute in OWUI; "
            "use {{USER_NAME}} / {{CURRENT_DATE}} (exact match, no spaces)"
        )
    return persona


def _strip_token_sentences(persona: str) -> str:
    """Remove token-bearing sentences, line by line, preserving layout.

    Lines without tokens pass through untouched (bullet structure survives);
    within a token-bearing line only the sentences that carry a token are
    dropped. Blank-line runs left behind collapse to a single separator.
    """
    out_lines: list[str] = []
    for line in persona.split("\n"):
        if not TOKEN_RE.search(line):
            out_lines.append(line)
            continue
        fragments = [frag.strip() for frag in re.split(r"(?<=\.)\s+", line)]
        kept = [f for f in fragments if f and not TOKEN_RE.search(f)]
        if kept:
            out_lines.append(" ".join(kept))
    rendered = re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines))
    return rendered.strip("\n") + "\n"


def render_hermes_soul(text: Optional[str] = None) -> str:
    """``SOUL.md`` content for a Hermes Agent profile.

    Drops every sentence carrying a ``{{TOKEN}}`` — Hermes loads SOUL.md
    verbatim (no template variables) and supplies date/time and user
    context through its own runtime tiers — then refuses to emit any
    leftover brace characters: an unrenderable token must fail provisioning
    loudly rather than ship literal braces to the model. Ends with exactly
    one trailing newline (file hygiene for SOUL.md).
    """
    persona = load_canonical() if text is None else text
    rendered = _strip_token_sentences(persona)
    if "{" in rendered or "}" in rendered:
        raise PromptError(
            "token residue survived Hermes rendering; the persona carries a "
            "brace pattern this renderer cannot resolve"
        )
    return rendered