# M10 Design: Native diffusion (image generation / editing via lemond sd-cpp)

**Status:** Draft — skeleton capturing the verified state and open decisions;
flesh out before implementation is scheduled.

**Backlog origin:** "Native diffusion" in `BACKLOG.md` (Models & chat UX, [M10]).

---

## 1. Verified state (lemond 47.1, checked live)

- **Recipe and models:** the `sd-cpp` recipe ships with 12 built-in models
  (SD-Turbo, SDXL, Flux-2-Klein, Qwen-Image, …) in the same catalog listing as
  LLMs, entries labeled `["image"]`.
- **Backends:** core-tier native CPU and Vulkan backends.
- **API:** OpenAI-shaped `POST /v1/images/generations`, `b64_json` responses
  only; the model loads on first use.
- **Resource shape (the key fact):** lemond's health endpoint tracks a separate
  **image slot** beside the LLM slot. Swap-on-demand is native behavior — no
  VRAM reservation or coexistence engineering is needed at the engine level;
  what needs testing is the *combined* case on real hardware (§4).

## 2. What P5.2 gives us for free

The M9 runtime-discovery service is modality-agnostic: filter config can carry
diffusion families from day one, and the picker/size-ranking machinery is
shared with LLMs. Nothing in M9 should be built that assumes text-only models.

## 3. Open decisions (the design must settle these)

1. **Backend packaging under `no_fetch_executables = true`.** The flag blocks
   lemond from fetching its own stable-diffusion.cpp binary, so one of:
   - (a) Nix-package sd-cpp like our llama `*_bin`s — offline-safe, but a new
     native build to pin and track;
   - (b) relax the flag for that backend path only — needs an explicit safety
     review against the no-downloads-on-the-boot-path invariant;
   - (c) wait for an upstream sd-cpp **container** and ride P5.3's container
     machinery (digest allowlist, pre-pull off the boot path). Collapses most
     of this design to OWUI wiring.
   *Working answer:* (c) if a container exists when M10 starts; else (a).
2. **OWUI wiring: direct vs through LiteLLM.** Direct-to-lemond reuses lemond's
   OpenAI-shaped route but needs its own key handling; through LiteLLM keeps
   one gateway/key story but depends on LiteLLM proxying `/v1/images/*` well.
   Decide with a spike against the pinned LiteLLM release, same discipline as
   M9 P3's empirical MCP verification.
3. **Portal exposure:** how image generation appears (model picker category?
   dedicated panel? OWUI-native only for v1?), and which policy entries own it.
4. **Editing:** lemond exposes generation; confirm what editing
   (img2img/inpaint) the sd-cpp recipe supports before promising anything.

## 4. Validation plan

- QEMU: catalog listing shows image models; a generation round-trips through
  whatever wiring §3.2 lands.
- **BM (Strix):** an image generation **while the LLM is resident** — BM-2-style
  checkpoint, not QEMU-only. Assert both slots' health states and that neither
  workload degrades the other beyond swap latency.

## 5. Explicitly out of scope

- Video generation: nothing in lemond today; re-evaluate when upstream adds it.
- ComfyUI as a module: gated on this shipping — if sd-cpp covers the household
  need, ComfyUI stays unnecessary (see its backlog entry).
