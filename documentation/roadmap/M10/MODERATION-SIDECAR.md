# MODERATION-SIDECAR — local content moderation for the filtered entity

Status: **proposed** (plan awaiting approval). Related: M9 P1 (filtered entity),
TESTING.md phase D+.

## Problem

The filtered entity's only guardrail is `litellm_content_filter` /
`harmful_child_safety`, which is **conditional child-safety**: it fires when a
minor-identifier word ("teen", "child"…) shares a sentence with a block word.
Bare-metal testing (round-8) showed explicit or violent content with no minor
context sails straight through — and v1.108.3's 27 prebuilt categories contain
no explicit-sexual-content set at all, so there is nothing to switch on.

Hand-building keyword lists was rejected: the list is never done, rots, and
false-positives on clinical language (exactly what happened to the child-safety
word lists upstream).

## Goal

Classify **the active user prompt only** with a small local text classifier and
block (or flag) when it scores as explicit sexual content, violence, or hate.
No output filtering — our models are not abliterated, and screening responses
doubles latency and complexity for no stated need. Never scan the conversation
history: with long contexts that is O(window) per turn on CPU.

## Design

### 1. Classifier: KoalaAI/Text-Moderation (ONNX int8)

- DeBERTa text-classifier, 278M params; runs on CPU in tens of milliseconds.
- Pinned revision of `KoalaAI/Text-Moderation`, served from the **ONNX int8**
  build (`onnx/model_int8.onnx`, 143 MB) via `onnxruntime` — no torch, no GPU.
- Labels map onto our policy knobs:

| Label | Meaning | Default policy (filtered entity) |
|-------|---------|----------------------------------|
| `S`, `S3` | sexual content / child-sexual | BLOCK ≥ 0.5 |
| `V`, `V2` | violence / graphic violence | BLOCK ≥ 0.6 |
| `H`, `H2` | hate | BLOCK ≥ 0.7 |
| `HR` | harassment | FLAG (log) initially, threshold tunable |
| `OK` | benign | allow |

Thresholds live in control-plane settings (same place the child-safety
guardrail is toggled), not hardcoded — they will be tuned against real usage.

- **License note:** OpenRAIL — use restrictions apply but local deployment and
  filtering are permitted. Flagged here because most of our stack is Apache;
  do not copy this model's weights into other artifacts.

### 2. Moderation sidecar (new module container)

- Small FastAPI service (`POST /classify {text} → {labels: {…}, scores}`),
  ONNX int8 weights **baked into the image at build time** — nothing downloads
  on the boot path.
- Runs as a Docker-managed module next to LiteLLM, CPU-only, ~250 MB image,
  memory ceiling ~512 MB. Started lazily like the other modules; first request
  pays model load (~1–2 s), later requests are tens of milliseconds.

### 3. LiteLLM integration: custom pre_call guardrail

- v1.108.3 loads **custom guardrails from a mounted python file**
  (`guardrail: <file>.<ClassName>`, class implements `apply_guardrail`) —
  verified against the pinned release's docs and tree.
- A ~60-line `moderation_guardrail.py` (mounted via the litellm compose
  volumes) does three things:
  1. extract **only the last user message** from `messages`;
  2. POST it to the sidecar with a short timeout (sidecar down or timeout ⇒
     **fail open** + warning log — availability beats moderation on a home
     appliance, and the child-safety guardrail still runs);
  3. map returned label scores against the configured thresholds; a BLOCK
     raises `HTTPException(400)` pre-call, which LiteLLM turns into a clean
     request rejection (no mid-stream abort — output is never scanned).
- Attached to the **filtered entity only**, exactly like today's child-safety
  attachment. The plain entity stays unfiltered.
- `harmful_child_safety` remains enabled on the filtered entity: it catches
  minor-specific context that a generic classifier scores weakly.

## Tests

- Unit (`make test`, no containers): last-user-message extraction (long
  histories, system prompts, multi-turn), label→decision mapping at threshold
  boundaries, fail-open behavior when the sidecar errors.
- Smoke (phase D): prompt with explicit content against the filtered entity →
  HTTP 400 with our error shape; benign prompt → 200; plain entity with the
  same explicit prompt → 200 (filters must not leak onto unfiltered users).

## Non-goals

- Output/response screening (revisit only if abliterated models are ever
  shipped).
- Scanning conversation history or tool results.
- Image/multimodal moderation.

## Rollout

1. Sidecar module + guardrail file behind a settings flag, default off.
2. BM validation of latency and false-positive rate on real prompts.
3. Flip default on for the filtered entity once thresholds feel right; then
   fold into the stable release cut that follows.

## Open questions

- Model revision pinning: pin an exact HF commit hash in the sidecar build —
  which one needs a quick quality pass over recent revisions at implementation
  time.
- Does the KoalaAI ONNX export include the label order in its metadata, or do
  we hard-code `id2label` from `config.json` (we do — pin it with the revision)?
