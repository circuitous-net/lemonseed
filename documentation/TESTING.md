# Testing strategy

## Why this document exists

Every phase of testing is a trade between two goals:

- **(a)** find new defects as early as possible — a defect found in a 25-second
  unit run costs minutes; the same defect found during a release drill costs a
  day, and the same defect found by a user costs trust;
- **(b)** preserve a fast cycle time for the test/fix iteration — the loop that
  actually fixes defects is *run test → read failure → change code → rerun*, and
  anything that makes one lap slower makes every fix slower.

The levers are different at each level, and the point of this document is to
make the boundary between levels explicit so we neither duplicate effort nor
slow ourselves down. Two rules follow from the trade:

1. **A defect found at a higher level gets pushed down.** When the appliance
   smoke
   or a release drill finds a defect, the fix is accompanied — where possible —
   by a cheaper-level test that would have caught it, so the same class of
   defect is found earlier next time. This is the main lever on (a).
2. **Every phase that can be automated, is.** A big lever on (b) is test
   systems an agent can run without a human in the loop: the agent can iterate
   (fix → rerun) on its own, and a test that needs a human is a test that runs
   rarely enough to rot. The phases below are labeled by who can run them.

This document is the strategy; `AGENTS.md` §1–5 is the sprint protocol that
applies it.

## The matrix

| # | Phase | Runs | Agent-runnable | Speed | Catches | Must not try to catch |
|---|-------|------|----------------|-------|---------|-----------------------|
| A | Unit tests | `make test` | ✅ | ~25 s | Logic, state machines, config render, migrations | Anything needing real I/O — the fakes are the contract |
| B | Block-device loopback smokes | `make update-test` · `sudo make repart-test` (both need passwordless sudo; block-device ops only) | ✅ | minutes | GPT/repart logic and the A/B layout against a real kernel view of a real (loop) disk | Real NVMe, real UEFI, real ESP refresh |
| C | Gateway error contract | `make test-gateway` | ✅ | seconds | The 5xx/error_page/nginx contract against a real nginx | Anything behind the gateway |
| D | Appliance VM smoke (libvirt) | `make build-installer release && make dev-httpd-start` then `make test-vm VM_STEP=…` | ✅ | ~15–30 min | The appliance contract end to end on real KVM: installer ISO, first boot, CP, portal, nginx gates, containers, data plane, signing — plus a real UEFI boot and a real DHCP lease for the LAN identity; the OpenAI-compatible endpoint toggle, admin-only key mint/revoke, `/v1/` Bearer denials on `:80`, and settings-panel markup (M10 #47) | GPU inference (the D+ passthrough variants and phase G cover those); thermal behavior — the default run also has no model chosen, so a valid endpoint key only proves verification + upstream-unavailable reporting here |
| D+ | GPU-passthrough smoke variants | `make test-qemu-gpu-amd` / `test-qemu-gpu-nvidia` (per-host devices in `scripts/vfio-devices.env`) | ✅ | ~20–30 min per variant, after a one-time image build | The dGPU inference paths end to end on real KVM with the card passed through: vfio bind, backend selection, model weights resident in VRAM, chat served by llama-server on the GPU — and an external HTTP client (Bearer key only, no cookie/JWT) listing models, completing a non-streaming chat and reading SSE chunks to `[DONE]` through `:80 /v1/` (M10 #47) | iGPU paths (Strix Halo), thermal behavior — still G |
| F | Release drill (human) | `documentation/RELEASE.md` part 4 | ❌ (signing hardware) | hours | The real release chain: signing key, channel resolution, rollback on real hardware | Defects the lower phases should have caught |
| G | Bare-metal checkpoints | `M*/PLAN.md` BM-1…4 | ❌ | hours | The GPU paths (gfx1151 Vulkan, CUDA), thermal, real NVMe, real UEFI | Repeatability — run on milestones, not per commit |

## Phase reasoning

### A — Unit tests (`make test`)

The fastest lap possible: ~25 s, offline, no root, no hypervisor — the loop a
fixing agent can run unattended. It proves **logic**: the lifecycle state
machines, the config renders, the migrations, the parsers. Its boundary is the
fakes: Docker's argv surface, the DB rows, the catalog are handed in because
the *spec* is the contract, not the container. A defect that only exists in the
interaction between two real components is invisible here, by design — that is
what phase D is for.

Two things ride along: the runner first runs `scripts/check-untracked.sh`, so a
broken build-input state (a new file Nix has not seen) fails at the cheapest
level; and the control-plane suite runs **every module's self-harness**
(`modules/*/test/test.sh`) — the no-Docker, no-registry contract a new Lemonseed
release runs against every module before it ships.

`make lint` is deliberately outside `make test` (ruff comes from nixpkgs and
needs the network): `make test` must stay offline, so lint is part of the
pre-commit gate instead.

### B — Block-device loopback smokes

The A/B layout and the repart definitions are disk-shape-dependent, and unit
tests fake the disk. A loop device gives the real kernel — the real partition
table, the real mount of a FAT ESP — without hardware. These are slower than
the unit lap and need loop devices (both scripts use passwordless sudo for
block-device operations only), so they
run **when the update/repart code changes**, not every sprint. They must not
pretend to test real NVMe (TRIM, power states, the real UEFI boot of a real
ESP): that is phase D/F/G territory.

### C — Gateway error contract

The gateway's 5xx/error_page contract (`/_lemonseed/cp-down` is `internal`,
the not-ready page is not directly reachable, the 500 carries the right body)
is nginx configuration behavior that no unit test can execute. This phase runs
a real nginx from nixpkgs against the generated config and nothing else — a
seconds-long phase that exists because a wrong error contract is invisible
until a user sees a blank page. Kept out of `make test` (it needs the network).

### Requirements

- **libvirt with the KVM hypervisor on the dev box** (`libvirtd` running, the
  `default` NAT network defined and active). The VMs live there; nothing
  touches any other host's hypervisor.
- **The libvirt Python bindings** (`python3-libvirt`) — the harness talks to
  libvirt natively (`import libvirt`), never through `virsh` callouts. If the
  socket refuses with *Permission denied*: your membership in the `libvirt`
  group was added after this session started, so log out and back in (a running
  desktop session keeps its old supplementary groups).
- **The artifact server** (`make dev-httpd-start`, serving `out/` on
  `192.168.0.83:8083`) — the installer downloads the release set over HTTP from
  it, exactly as a real install would pull from a channel.
- The smoke suite itself needs nothing extra; it runs unchanged through its
  own `SMOKE_SKIP_BOOT` hook (below).

### D — Appliance VM smoke (libvirt)

The appliance contract, end to end, on one block: define + boot a VM under
this host's libvirt from the installer ISO, drive the web installer's own API
to install, then probe `/healthz`, `/api/status`, `/api/boot`, `/api/data`,
the Open WebUI lifecycle, the module lifecycle (install → enable → disable →
settings → both remove paths), the signing smoke and the M6.5/M7/M8 surfaces,
through the real nginx with the real gates — all on real KVM at near-native
speed, which is what makes the long e2e (model pull/load) practical in normal
runs instead of gated behind an opt-in.

This phase replaces the two blocks it used to be: the managed-QEMU boot
harness (`make test-qemu`, TCG emulation, 10–40 min a lap) and the Proxmox VM
phase that existed to close QEMU's lies. KVM on this box closes most of those
lies *and* is fast: real UEFI (OVMF), a real disk layout under the installer,
a real DHCP lease for the LAN identity. What remains hardware-only — GPU
inference, thermal behavior, real NVMe — stays with phase G.

**The harness is `scripts/vm-test.py`, reached with `make test-vm` (opt-in:
it needs the hypervisor and the network). Its five steps:**

1. **`create`** builds a qcow2 disk volume and uploads the installer ISO into
   the default storage pool via the bindings' stream API, then defines the
   domain from XML: 4 vCPU, 16 GiB (the ISO's live `/var` is a tmpfs at 50% of
   RAM — the release set's 4.3 GiB payload must fit while the installer
   extracts it; an 8 GiB guest ran out at 45%), UEFI (`firmware='efi'`
   autoselection), and boot order **hd before cdrom** — so an empty disk falls
   through to the ISO for the install, and after the install the same order
   boots the installed image with no post-install boot rewrite.
2. **`start`** boots the domain and waits for the DHCP lease: the VM's IP is
   read from `net.DHCPLeases()`, keyed on the NIC MAC from the domain's own
   XML. This replaces mDNS discovery outright — a lease maps one machine to
   one IP, while an mDNS name answers with whichever box claimed it last (a
   bare-metal box on the LAN once answered as `lemonseed.local` and every
   assertion against "the VM" looked green while hitting that other machine).
   The install step records this lease IP in `out/vm-state.json`, and later
   steps use **only** that recorded IP.
3. **`install`** waits for the installer to answer on the lease IP, then drives
   its own API: `GET /api/disks` → `POST /api/install` with `channel=dev` and
   `source_url` pointing at the artifact server → wait for the install →
   `POST /api/reboot`.
4. **`smoke`** runs the smoke suite unchanged against the recorded IP: a local
   TCP forward from `127.0.0.1:19080` to the VM's :80, `SMOKE_SKIP_BOOT=1`
   skipping only the suite's boot harness so the assertions hit the live
   appliance.
5. **`delete`** tears the domain down and deletes its disk volume; the ISO
   volume is reused across runs (replaced only when its size changes).

**Allowlist invariant, kept from the Proxmox design:** the harness refuses any
domain outside `LEMONSEED_VM_ALLOWLIST` (default `lemonseed-*`) before every
state-changing call, and only ever creates volumes named after an allowed
domain. A hypervisor is a shared resource; the check fails loudly rather than
guessing.

**mDNS on the NAT segment is tested directly, not assumed.** The host's system
avahid may not listen on `virbr0` at all (and configuring it to do so is out of
scope), so `vm-test.py mdns-probe` proves the appliance's advertising works:
it multicasts a hand-built mDNS query (`lemonseed.local` A plus
`_http._tcp.local` PTR) onto the bridge and decodes every response with a
minimal DNS name reader — responders, names and IPs dumped, failure if nothing
answers. No daemon reconfiguration, no new dependencies; run it while the VM
is up: `make test-vm VM_STEP=mdns-probe`.

**A/B update with real reboots stays cheap here:** libvirt snapshots
(`snapshot-create-as` / `snapshot-revert`) on the qcow2 make the rerunnable
update path a follow-up, not a new harness.

### D+ — The upgrade-path E2E (encrypted user data)

The phase above installs and smokes; the **upgrade-path test** proves the
other half of the release contract: an installed appliance survives
`lemonseed-update apply` with its user data intact. This is the class that
round-6 shipped: a stage-1 initrd closure bug made the provisioner read an
encrypted volume as blank and `pvcreate -ff` over it, and no existing phase
could see it (the loopback smoke never boots; the install path doesn't run
the updated system's provisioner).

**The cycle (`vm-test.py`, ~30 min):**

1. **Test domains carry a TPM** (`<tpm model='tpm-crb'>`, swtpm backend).
   Without one the installer silently drops encryption (it echoes what it
   accepted in the 202 body — the harness verifies that, not just the request)
   and the run tests the wrong path while reading green. Host prerequisite:
   working swtpm; on Ubuntu the packaged `usr.bin.swtpm` apparmor profile
   resolves symlinks, so a symlinked images dir denies mknod even with
   `security_driver = "none"` — allow it in
   `/etc/apparmor.d/local/usr.bin.swtpm` + `apparmor_parser -r`.
2. **Install release A** (the just-superseded build, served by
   `make dev-httpd-start`) with `--encrypt --hardware-password <pw>`: the
   installer enrolls the TPM token and seeds root from that password, which is
   what makes the update drivable over the serial console.
3. **`update`**: log in as root on the console (pexpect over `virsh console`;
   `_console_login` hard-resets with the console attached, waits out boot
   noise, types char-by-char, and verifies success by echoing a unique marker —
   prompt-shape matching produced false "refused" verdicts), plant a sentinel
   in `/var`, run `lemonseed-update apply --url <dev-httpd>/<dir-B> --reboot`.
4. **After reboot**: the version moved (`/api/status`'s `version`), the
   sentinel survived, and the volume is still LUKS. A wipe fails loudly as the
   data-loss class instead of looking like a green update.

**Two standing requirements:** release B must be a **signed set** —
`fetch_manifest` verifies `manifest.json.sig` against the image's baked trust
set, so `SIGN=0` builds install fine but can never be update targets (the
production trust set lists `test.pub`, so E2E works with `SIGN=1`; watch the
version stamp — past midnight UTC the build lands in a new date-versioned
dir). And pick A/B by **extracting both initrds**, never by trusting which
`out/` dir is newer: rebuilds can overwrite a version-named dir, and an 'A'
that already contains the fix tests nothing.

Plain-path boxes get a one-time console credential at install completion
(generated by the installer, shown once, persisted only as an ESP hash the CP
adopts) — so unencrypted installs are console-testable too; the harness
captures it from the install state automatically.

The e2e's 14–16 GiB model load fits in this footprint (a 48 GiB host runs the
16 GiB guest alongside everything else), so the e2e is an explicit opt-in
(`--e2e-chat`) because it is the long pole (~20 min per model pull/load), not
because the host can't afford it.

### D+ — GPU-passthrough smoke variants (`make test-qemu-gpu-amd` / `-nvidia`)

The dGPU inference paths (Vulkan on a Navi 33-class card, CUDA on a TU116) run
here rather than in G: each variant builds the `appliance-qemu-<variant>`
profile — exactly one guest GPU stack, so lemond's `select_backend` picks
vulkan/cuda over cpu — then boots it under QEMU with the matching physical
card's functions passed through vfio-pci at runtime (`scripts/vfio-bind.sh`;
no host reboot — see its header for why that beats `vfio-pci.ids=` on the
kernel cmdline). The smoke then runs the full suite with variant-aware
assertions: readiness, plan state consistent with the catalog (never a
hardcoded model id), **model weights resident in VRAM** (`nvidia-smi` /
amdgpu sysfs ≥ ~2 GiB) and one short completion that must *increase*
lemond's "Inference completed" journal count. The residency + journal gates
are load-bearing: plan/inventory checks pass while inference silently falls
back to CPU, and nothing else catches it.

**Host requirements (package/system prerequisites):**

- **QEMU with KVM** — `qemu-system-x86_64` from PATH, nix, or via `QEMU_BIN`.
  The pcie-root-port the card must sit behind is emitted by
  `vfio-bind.sh --qemu-args` (amdgpu needs PCIe atomics; on QEMU's default
  bus-0 slot SMU init fails and no render node appears).
- **IOMMU enabled** (`/sys/kernel/iommu_groups/` populated; enable in firmware,
  plus the kernel's `amd_iommu=on` / `intel_iommu=on` if not on by default) and
  the `vfio-pci` module available. The bind script verifies group isolation —
  it refuses to pass a card whose group holds any other device.
- **Root for bind/unbind** (`sudo`): rebinding drivers and opening
  `/dev/vfio/<group>` to the invoking user needs it; `--qemu-args` is
  read-only and runs as any user.
- **memlock**: vfio pins *all* guest RAM, so the invoking user needs
  `ulimit -l unlimited` (`limits.d` entry + a *fresh* login shell — a running
  session keeps its old limit; the smoke pre-flights this with the exact fix)
  and the guest's `lemond.service` carries `LimitMEMLOCK=infinity`.
- **Per-host device lists**: copy `scripts/vfio-devices.env.example` to
  `scripts/vfio-devices.env` (gitignored) and list every PCI function of each
  card. Exported `LEMONSEED_VFIO_AMD_DEVS` / `LEMONSEED_VFIO_NVIDIA_DEVS`
  override the file, which overrides the built-in defaults.
  vendor:device IDs are read from sysfs at bind time — a different card needs
  no code change.

Artifacts land in `out/latest-qemu-{amd,nvidia}/`; the NVIDIA (CUDA closure)
image's first build is large and slow. `QEMU_KEEP_VM=1` leaves the guest up
afterwards for browser-based testing. What stays in G: iGPU paths (Strix Halo
gfx1151), thermal behavior, real NVMe.

### F — Release drill (human)

`documentation/RELEASE.md` part 4, per release: production-signed release set,
`make release-verify` against the staged bytes, update a **bare-metal box
running the current stable release from GitHub**, exercise it, then roll back
via the GRUB boot menu. This is the one phase that cannot be automated — the
signing hardware's authorization cannot be bypassed, and the drill's point is
to prove the chain (key → manifest → channel → apply → rollback) exactly as a
user would experience it. Everything the drill finds that a lower phase could
have caught gets pushed down (rule 1); the drill is the last line, not the
first.

### G — Bare-metal checkpoints (BM-1…4)

Human-operated hardware, per milestone checkpoint. The iGPU path (gfx1151
Vulkan on Strix Halo), thermal behavior, real NVMe, real UEFI and model
switching in the panel live here; the dGPU inference paths already run as the
D+ passthrough variants above. Run on
milestones, not per commit: bare metal is the slowest lap, and every defect
that can be found in D or E should be found there first.

## Cadence

| When | Phases |
|------|--------|
| Every commit that changes code | A (+ lint before the commit) |
| End of every sprint | A, plus D when the change touched boot, gateway, CP HTTP, the data plane or modules |
| Update/repart/signing code changes | B |
| Gateway config changes | C |
| Inference / QEMU profile changes | D, plus the matching `test-qemu-gpu-*` variant when a backend path changed |
| Per release | A → B → D → F → G if a GPU path changed |
| Per hardware milestone | G (BM-1…4) |

## Where the current fixes' tests live

| Defect class | Cheapest level that catches it |
|--------------|--------------------------------|
| Module view grouping (an installed module reappearing under Available; card copy like button labels) | **A** — `test_module_manager.CatalogViewTests` asserts one row per state over fakes |
| A catalog-sized serving context reaching the load command (`ctx_size` → `--ctx-size`) | **A** — `test_control_plane.ChatReadyTests.test_catalog_ctx_size_is_passed_to_the_load` (+ the no-`ctx_size` default test) |
| Tool calling end to end (gateway registered, chat uses a tool, OWUI carries the answer) | **D** — the `QEMU_E2E_CHAT=1` M9 e2e block: LiteLLM `/v1/chat/completions` with an explicit MCP tools block (the proxy attaches configured `mcp_servers` only on request), then OWUI's own chat API asserting a tool-derived answer. The OWUI connection itself is policy-managed (`tool_server.connections` → LiteLLM `/mcp`, bearer master key, wildcard read grant) — see the policy engine unit tests |
| Portal JS behavior (banner copy, mid-op re-render freeze, status refresh) | Not unit-tested — it is DOM logic over a real browser; verified in **D** by exercising install/enable/disable/remove through the gateway and reading the served page's assertions |
| Silent CPU fallback under passthrough (`ggml_cuda_init` fails after backend selection; plan/inventory stay green) | **D+** — the GPU variants gate on model weights resident in VRAM + an "Inference completed" journal-count increase, which no cheaper level can execute |
| A llama.cpp build months behind what the locked engine pairs with that backend (the CUDA pin rotted across two engine re-locks; comment prose carried the version and silently went stale) | **A** — `scripts/check-engine-pins.py` in the unit gate reads the locked lemonade's own `backend_versions.json` as authority: cuda demands equality, cpu/vulkan fail only on numeric regressions (nix-amd-ai rewrites those keys at build time); half-applied tag edits fail loudly |
| vfio/memlock misconfiguration (unbound function, non-isolated IOMMU group, 8 MiB memlock) | **D+** pre-flight — `vfio-bind.sh` and the smoke's memlock check fail before boot with the exact remediation, so a bad host state costs seconds, not a debug cycle |
| Self-fetched engine runtimes that cannot exec (manylinux binaries needing `/lib64/ld-linux-*.so.2`, libstdc++; lemond's HRX backend failed twice — once on a missing archiver in the unit PATH, once on the read-only root) | **D** boot + an in-guest direct-exec check — extraction and interpreter availability cannot be seen from the host; verify by running `llama-server --version` over the debug ssh, not by trusting the load path |
| A GPU e2e that times out mid model-pull and reads as a planner regression | **D+** budget discipline — the smoke's whole budget is `QEMU_API_TIMEOUT` (default 1200 s); a cold userdata disk needs ~40 min of pull through user-net, so launch chains pass `QEMU_API_TIMEOUT=3600` explicitly and keep the userdata disk between runs of the same variant to let pulls resume |
| A Type=dbus service sitting green while its daemon is dead (avahi raced dbus-broker startup on 2026-12-19: clean exit in the bus handoff, no restart policy, unit "Started", `lemonseed.local` unreachable all boot) | **D** — the smoke's avahi block probes liveness itself over the debug ssh (unit state, `Restart=always` on the unit, pidfile process alive, bus name owned) plus mDNS presence on the VM net (multicast group joined in `/proc/net/igmp`, a UDP :5353 socket held, own `.local` name resolving). The libvirt phase's `mdns-probe` covers the wire answer side against an installed box; neither trusts `systemctl is-active` alone |

## Escalation when a phase finds a defect

Fix at the source, verify at the level that found it, and add a cheaper-level
test that would have caught the defect (rule 1). A defect found only in phase D
but fixable with a unit test against fakes is a *good* outcome: it
means the boundary between the levels is doing its job.
