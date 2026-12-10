# BM-2 Playbook — Strix Halo validation for M9 P5 (Lemonade 2026.47.1)

Milestone context: M9 PLAN.md, phases P5.2/P5.3. The CP-side work is landed
and QEMU-verified (CPU smoke + both D+ GPU-passthrough variants). What only
this box can answer is marked **[BM-2]** below. Estimated total time: 45–60 min.

## 0. What this validates

| # | Item | Where it came from |
|---|------|--------------------|
| 1 | Engine on the new pin (2026.47.1) end to end | P5.1 acceptance carry-over |
| 2 | Runtime-discovery catalog: picker + pull/load via HTTP jobs | P5.2 |
| 3 | `no_fetch_executables = true` vs container pulls (**open question #6**) | LEMONADE-26 §4.1 |
| 4 | Container backend load/unload, no orphan containers | P5.3 |
| 5 | Native-pin retirement decision data (drop Vulkan from the image?) | D43 / LEMONADE-26 P4 |
| 6 | MTP speculative decoding VRAM re-check on an HRX model | LEMONADE-26 §4b.3 |

## 1. Install the build

Release set: `out/release-20261209.08/` (version **20261209.08**, signed with
the file/test key, self-verified — manifest sig and installer asset both OK;
GPU-passthrough e2e on this tree passed both variants 2026-12-08,
weights resident amd 7059 MiB / nvidia 4360 MiB; adds lemond unit tar+gzip
for HRX runtime extraction, `programs.nix-ld` + libstdc++ so self-fetched
manylinux runtimes actually exec, and python3 on the root PATH).

**Upgrade in place (recommended).** P5.2/P5.3 touch no provisioning or disk
layout; the A/B update delivers everything (including lemond's new docker
group) on switch, and it exercises the real updater path:

```bash
# From the dev box, serve the release set where the appliance can reach it:
cd ~/src/lemonseed/out/release-20261209.08 && python3 -m http.server 8099

# On the Strix box (root shell), point the updater at it and update — either
# through the portal (Updates → install version 20261209.08) or:
curl -sS http://<dev-box>:8099/manifest.json | head   # sanity: reachable
```

A full reinstall from `lemonseed-installer.iso` is only needed if the box
cannot update (very old release). Nothing in M9 P5 requires it.

## 2. Post-update sanity (~5 min)

```bash
# root shell on the Strix box, after reboot into the new slot:

# P5.3 wiring actually landed on this boot:
id lemonseed-lemond                       # must list docker in groups
systemctl show lemond -p Environment | tr ' ' '\n' | grep CONTAINER_HOST
#   → CONTAINER_HOST=unix:///var/run/docker.sock

# Engine is the new pin; backends are discovered (D fix: docker on PATH):
export KEY=$(grep '^LEMONADE_API_KEY=' /var/lib/lemonseed/lemonade/lemond.env | cut -d= -f2)
curl -sS -H "Authorization: Bearer $KEY" http://127.0.0.1:13305/v1/system-info > /tmp/si.json
python3 -c "
import json; d=json.load(open('/tmp/si.json'))
print('engine version block OK')
for b, m in (d['recipes']['llamacpp']['backends']).items():
    print(f\"{b:12s} state={m.get('state'):14s} tier={m.get('tier'):6s} format={m.get('format')}\")"

docker ps                                 # daemon reachable, no surprises
```

Portal check (browser, admin): the model picker shows the five families with
runtime-discovered sizes — **[BM-2 #2]** the offering comes from lemond's live
catalog, not a fixed list. During a download, Settings → AI Models shows a
live percent row above the cards (**P5.2 progress UI**).

## 3. [BM-2 #1] Engine end-to-end on 2026.47.1 (~10 min)

Portal → pick a model family → watch the interstitial show **real download
percentages** (P5.2 job surface) → chat works. Then from the root shell:

```bash
curl -sS -H "Authorization: Bearer $KEY" http://127.0.0.1:13305/v1/health > /tmp/h.json
python3 -c "
import json; d=json.load(open('/tmp/h.json'))
print('loaded:', d.get('model_loaded'), '| all:', [e if isinstance(e,str) else e.get('model_name') for e in d.get('all_models_loaded',[])])"

# Weights must be GPU-resident (the silent-CPU-fallback guard runs server-side;
# this is the human cross-check):
amd-smi 2>/dev/null || rocm-smi | head
```

## 4. [BM-2 #3] Open question #6 — `no_fetch_executables` vs container pulls

The flag is ON in our defaults (appliance stance). On non-gfx1151 hardware the
device gate refuses first, so this box is where it's answerable:

```bash
# Ask lemond to install a container backend (Strix engines are guest tier):
curl -sS -X POST -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  http://127.0.0.1:13305/v1/install \
  -d '{"recipe":"llamacpp","backend":"halobox"}'

# Watch the pull (backend jobs report percent/bytes):
curl -sS -H "Authorization: Bearer $KEY" http://127.0.0.1:13305/v1/downloads

# Re-check the state after it finishes/fails:
python3 -c "
import json,urllib.request
r=urllib.request.Request('http://127.0.0.1:13305/v1/system-info',
  headers={'Authorization':'Bearer '+'$(grep "^LEMONADE_API_KEY=" /var/lib/lemonseed/lemonade/lemond.env | cut -d= -f2)'})
d=json.load(urllib.request.urlopen(r))
print(d['recipes']['llamacpp']['backends']['halobox'])"
```

**Record which happens:**
- a) the pull runs (`GET /v1/downloads` shows `"type":"backend"` with
  percent/bytes) and `halobox` flips to `state=installed` → open question #6
  answered: the flag does NOT block container pulls. Proceed to §5.
- b) refused with an error mentioning fetching/fetch disabled → the flag DOES
  block pulls. Capture the exact message; that is the decision point (relax
  the flag for the container path vs keep native) — come back before
  continuing.
- c) refused with "Unsupported GPU"/family language → the engine image is not
  offered for this box's reported family on 47.1: capture `/v1/system-info`
  `devices` and the full error; that is an upstream-support finding, same
  decision point.

## 5. [BM-2 #4] Container load/unload (~15 min)

```bash
# Load with a container engine explicitly (the CP's picker will do this
# automatically once the backend is installed — the curl pins it for the test):
curl -sS -X POST -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  http://127.0.0.1:13305/v1/load \
  -d '{"model_name":"Gemma-4-12B-it-GGUF","llamacpp_backend":"halobox"}'

# The engine runs as a hardened container:
docker ps --format '{{.ID}} {{.Image}} {{.Names}}'
#   → exactly one lemond-spawned engine container; note its name.

# Chat still served (the CP talks to lemond, never to the container):
curl -sS -X POST -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  http://127.0.0.1:13305/v1/chat/completions \
  -d '{"model":"Gemma-4-12B-it-GGUF","messages":[{"role":"user","content":"ping"}],"max_tokens":5}'

# Unload → no orphans:
curl -sS -X POST -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  http://127.0.0.1:13305/v1/unload -d '{"model_name":"Gemma-4-12B-it-GGUF"}'
sleep 5
docker ps -a --format '{{.Names}}'   # must be empty (or none lemond-spawned)
```

Repeat with a second engine if available (`nathanw` etc.) — acceptance asks
for at least two container engines loaded across the session, one unload
leaving no orphans.

## 6. [BM-2 #5] Native-pin retirement decision data

With containers proven, capture what the native path would be retired:

```bash
ls -la /etc/lemonseed/lemond-backends/ 2>/dev/null   # our Nix-built *_bins
python3 -c "
import json; d=json.load(open('/tmp/si.json'))
for b, m in d['recipes']['llamacpp']['backends'].items():
    if m.get('format') == 'native':
        print(b, m.get('state'))"
```

Decision rule (D43/LEMONADE-26 P4): Vulkan drops from the production image
once a container engine serves chat on this box and no dGPU path needs it.
Record sizes/timings for one model loaded both ways if you want the comparison.

## 7. [BM-2 #6] MTP / HRX VRAM re-check (~10 min)

47.x auto-enables MTP speculative decoding on supported HRX models; the
planner's budget must hold with it active:

```bash
# Load an HRX model (e.g. Qwen3.8-27B-HRX) via the portal or API, then:
curl -sS -H "Authorization: Bearer $KEY" http://127.0.0.1:13305/v1/system-info | jq '.devices.amd_gpu'
# Compare reported free/used against the no-model baseline; note any
# load-memory surprise in the P5 phase notes.
```

## 8. Wrap-up

- Paste the recorded outcomes (esp. §4 a/b/c and §6) back to the session —
  they close open question #6 and set the native-retirement call.
- If anything fails: `journalctl -u lemond --since today` + the exact curl +
  output are enough for me to reproduce.

## 9. First-round results (2026-12-08, release 20261208.16)

| # | Item | Outcome |
|---|------|---------|
| 1 | Engine e2e on 2026.47.1 | **Pass.** Chat served; §3 note: `amd-smi`/`rocm-smi` do not exist on this box — residency cross-check must read sysfs (`mem_info_vram_used` + `mem_info_gtt_used`, summed). |
| 2 | Runtime-discovery catalog | **Pass.** Five families, sizes from lemond's live listing; halobox + nathanw offered as `format=container`, `state=installable`. |
| 3 | Open question #6 (`no_fetch_executables` vs container pulls) | **Already answered in round 1: with `true`, installs ARE blocked** ("Automatic backend install is disabled") — which is why the appliance ships the flag as `false`. This round's install test ran on .16, where the flag IS `false` (lemond.nix sets it and boot-time jq re-asserts it), so it re-proves only the shipped configuration: container installs work, POST `/v1/install` blocks until the pull finishes, backend flips to `state=installed`. |
| 4 | Container load/unload, no orphans | **Partially proven — procedure needs a rework.** Direct `lemond` loads race the appliance's model manager: lemond's single `standard/llm` slot auto-evicts the resident model (container spawned at :15, evicted again 4 s later by the control plane's reconcile of its own plan), so `docker ps` looks empty and `lemonade status` flips back to the CP-chosen model. The container DID spawn and serve chat when nothing competed with it (slow first token = cold 31B load). See "Round-2 procedure" below. |
| 5 | Native-pin retirement data | **Collected, decision pending #4 closure.** Native bins on disk: `llamacpp-cpu`, `llamacpp-cuda`, `llamacpp-vulkan`, `llamacpp-vulkan-cli`. Backend states: cpu installed, cuda unsupported, metal unsupported, rock installable, system unsupported, vulkan installed. **Benchmark (2026-12-09, Gemma-4-12B @16k ctx, 3 runs, `~/tmp/lemonade-bench.dec-9.txt`): halobox vs native Vulkan — decode tps a wash (28.2/28.5 vs 27.9/27.7), prompt processing +30–35% for halobox (pp 171.7/249.0 vs 127.5/191.1), mem peak 12.8 vs 11.0 GB.** So halobox wins prefill-bound workloads; native Vulkan remains a sound default for steady-state chat. |
| 6 | MTP / HRX VRAM re-check | **Blocked twice on appliance defects, then PASSED E2E (2026-12-09, release 20261209.04→08 chain).** Round 1: extract failed with exit 127 — lemond's unit PATH had no archiver (fixed: `gnutar`+`gzip`). Round 2 (.01): the manylinux `llama-server` fails to exec — no `/lib64` interpreter guarantee and no `libstdc++.so.6` on a bare NixOS (`ldd`: "not found"; bash: "cannot execute: required file not found"). Round 3 (.04): still failing — a bare NixOS has no `/lib64` **and cannot gain one at runtime (read-only SquashFS)**; nix-ld alone was insufficient. Round 4 fix verified in the test VM, then BM-confirmed on 20261209.08: `/lib64/ld-linux-x86-64.so.2` → glibc loader is **baked into the squashfs** (`lemonseed.fhsLib64Links` → `build-root-squashfs.nix`), and lemond's unit exports `LD_LIBRARY_PATH=/run/current-system/sw/share/nix-ld/lib` so self-fetched runtimes resolve libstdc++/zlib. MiniCPM5-1B-HRX loads, `llamacpp-hrx` is the selected engine, chat works end to end. Note: no HRX model is currently *offered* — every family filter pins `recipe: llamacpp`, so HRX stays opt-in (direct lemond API) until the engine-panel/HRX-offering decision lands. |

### Round-2 procedure for #4/#5 (container backends through the supported surface)

The direct-`lemonade load` route can never pass while the control plane is
up: it owns model selection and will evict anything that is not its plan.
And **native backends cannot be uninstalled at runtime** — they are Nix-built
bins baked into the read-only SquashFS (a runtime uninstall silently no-ops,
observed on this box) — so "retire Vulkan on the box first" is not available;
retirement is a build-time decision. Remaining options:

1. **Make the CP's backend policy prefer a container engine over native
   Vulkan where hardware says so** (Strix Halo detection) — then the portal
   picker drives halobox loads itself with no image change.
2. Or rebuild a test image without the native Vulkan bins, so lemond reports
   Vulkan unsupported/absent and `select_backend` falls through to the
   installed container engine.
3. Or, for engine-level isolation only: keep the control plane stopped while
   driving manual loads — then bring it back and confirm the reconcile
   reclaims the slot cleanly (that behavior is by design, not a bug).

## Rollback

The previous slot is retained (N-1). Portal → power/update UI selects it, or
select the old SquashFS alias at boot. The release set's rollback floor is
`20261107.00`.
