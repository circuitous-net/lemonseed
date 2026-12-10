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

Release set: `out/release-20261207.1/` (version **20261207.1**, signed with
the file/test key, self-verified — manifest sig and installer asset both OK).

**Upgrade in place (recommended).** P5.2/P5.3 touch no provisioning or disk
layout; the A/B update delivers everything (including lemond's new docker
group) on switch, and it exercises the real updater path:

```bash
# From the dev box, serve the release set where the appliance can reach it:
cd ~/src/lemonseed/out/release-20261207.1 && python3 -m http.server 8099

# On the Strix box (root shell), point the updater at it and update — either
# through the portal (Updates → install version 20261207.1) or:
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

## Rollback

The previous slot is retained (N-1). Portal → power/update UI selects it, or
select the old SquashFS alias at boot. The release set's rollback floor is
`20261107.00`.
