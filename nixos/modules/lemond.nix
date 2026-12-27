# Headless embeddable Lemonade runtime.
#
# The lemond package is immutable in the SquashFS. Its configuration, models,
# backend cache and API key live on the durable user-data volume under /var.
# Nothing is exposed on the LAN: the control plane is its only client.

{
  config,
  lib,
  pkgs,
  lemonadePackage,
  nix-amd-ai,
  ...
}:

let
  cfg = config.lemonseed.lemond;

  stateDir = "/var/lib/lemonseed/lemonade";
  modelsDir = "/var/lib/lemonseed/models";
  envFile = "${stateDir}/lemond.env";
  cacheDir = "${stateDir}/cache";
  # lemond <cache_dir> stores config.json directly in cache_dir (not under
  # XDG_CACHE_HOME). Wrong path here silently no-oped all appliance policy.
  configJson = "${stateDir}/config.json";
  nestedConfigJson = "${cacheDir}/lemonade/config.json";
  tmpDir = "${stateDir}/tmp";

  cpuBackendPath = "/etc/lemonseed/lemond-backends/llamacpp-cpu";
  cudaBackendPath = "/etc/lemonseed/lemond-backends/llamacpp-cuda";
  vulkanBackendPath = "/etc/lemonseed/lemond-backends/llamacpp-vulkan";
  # The Vulkan closure also provides llama-cli, which the control plane uses
  # for accurate GPU memory reporting (llama-cli --list-devices reports the
  # real GTT/VRAM size; vulkaninfo does not).
  vulkanLlamaCliPath = "/etc/lemonseed/lemond-backends/llamacpp-vulkan-cli";

  # Which llama-cpp closures to ship in the image. "auto" (the production
  # default) ships both CUDA and Vulkan so the control plane can select the
  # backend at runtime based on detected GPU vendor. Single-backend variants
  # keep the image lean for constrained profiles (QEMU = cpu only).
  enableCuda = cfg.llamacppBackend == "cuda" || cfg.llamacppBackend == "auto";
  enableVulkan = cfg.llamacppBackend == "vulkan" || cfg.llamacppBackend == "auto";

  # The llama.cpp builds we ship MUST match what the pinned Lemonade engine
  # expects. The engine's own backend_versions.json (in lemonade-sdk/lemonade,
  # at the tag nix-amd-ai pins) is the single source of truth for those build
  # numbers; scripts/check-engine-pins.py verifies our tree against it and
  # fails make test on drift — keep that check green rather than editing this
  # block by hand without running it.
  #
  # CPU and Vulkan ride nix-amd-ai's own llama.cpp pin (llamaCppPin in its
  # flake.nix), so re-locking the flake carries them forward.
  #
  # CUDA is built here because nix-amd-ai ships no CUDA build and lemonade's
  # backend_versions.json pairs a DIFFERENT llama.cpp build with cuda than
  # with cpu/vulkan — one shared pin cannot serve both. We swap src onto the
  # engine's expected tag, keeping nixpkgs' packaging expression (its b-number
  # era is irrelevant to us; only flags/deps of the expression matter).
  # scripts/update-engine-pins.py rewrites version + hashes in one pass.
  #
  # Upstream removed tools/ui (the old webui) from the tree after b12xxx;
  # nixpkgs' expression still npm-builds it in fetchNpmDeps and preConfigure.
  # The appliance ships no engine UI (withWebApp = false), so a trivial stub
  # keeps those phases working on newer tags. `patches` is inherited by both
  # consumers, unlike postPatch which fetchNpmDeps never runs.
  llamaCppUiStub = builtins.toFile "llama-cpp-tools-ui-stub.patch" ''
    diff --git a/tools/ui/package.json b/tools/ui/package.json
    new file mode 100644
    --- /dev/null
    +++ b/tools/ui/package.json
    @@ -0,0 +1,8 @@
    +{
    +  "name": "lemonseed-ui-stub",
    +  "version": "0.0.0",
    +  "private": true,
    +  "scripts": {
    +    "build": "true"
    +  }
    +}
    diff --git a/tools/ui/package-lock.json b/tools/ui/package-lock.json
    new file mode 100644
    --- /dev/null
    +++ b/tools/ui/package-lock.json
    @@ -0,0 +1,12 @@
    +{
    +  "name": "lemonseed-ui-stub",
    +  "version": "0.0.0",
    +  "lockfileVersion": 3,
    +  "requires": true,
    +  "packages": {
    +    "": {
    +      "name": "lemonseed-ui-stub",
    +      "version": "0.0.0"
    +    }
    +  }
    +}
  '';
  nixAmdPkgs = nix-amd-ai.packages.${pkgs.stdenv.hostPlatform.system} or nix-amd-ai.packages.x86_64-linux or nix-amd-ai.packages.aarch64-darwin;
  LLAMA_BUILD_NUMBER = 12973;
  LLAMA_BUILD_NUMBER_STR = builtins.toString LLAMA_BUILD_NUMBER;
  llamaCppCuda = (pkgs.llama-cpp.overrideAttrs (final: prev: {
    version = LLAMA_BUILD_NUMBER_STR;
    npmDepsHash = "sha256-J7zo+uBmqdIvWbv4C4inG1SRV5s6aj9P1KCwQX1eQAI=";
    patches = (prev.patches or [ ]) ++ [ llamaCppUiStub ];
    # b12xxx-era ggml-cuda gained <nvml.h>; nixpkgs master added
    # cuda_nvml_dev for it but our locked nixpkgs predates that.
    buildInputs = (prev.buildInputs or [ ]) ++ [ pkgs.cudaPackages.cuda_nvml_dev ];
    # nixpkgs' own fetchNpmDeps call cannot take forceEmptyCache, and the
    # stub lockfile has zero dependencies (nothing to cache). Swap in our
    # own empty-cache fetch; `hash` reads back through npmDepsHash so
    # scripts/update-engine-pins.py --fill-npm keeps rewriting one line.
    npmDeps = pkgs.fetchNpmDeps {
      name = "llama-cpp-${LLAMA_BUILD_NUMBER_STR}-npm-deps";
      inherit (final) src;
      patches = [ llamaCppUiStub ];
      preBuild = ''
        pushd tools/ui
      '';
      forceEmptyCache = true;
      hash = final.npmDepsHash;
    };
    src = pkgs.fetchFromGitHub {
      owner = "ggml-org";
      repo = "llama.cpp";
      tag = "b${LLAMA_BUILD_NUMBER_STR}";
      hash = "sha256-sgTY3x8G5wCiMdUd33k+OYpYAS4Z6Z3jnHBx0GTHZrc=";
      # No leaveDotGit: git-metadata output is not reproducible across
      # fetches, and a nix-gc + refetch then fails with a hash mismatch.
      # The tag commit for b12109 is 13ec8f614cfef964fe97bbf872bc436dbc484a1f
      # (recorded here; the build number in `version` is what everything
      # consumes).
    };
  })).override { cudaSupport = true; };
  llamaCppVulkan = nixAmdPkgs.llama-cpp-vulkan;
  llamaCppCpu = nixAmdPkgs.llama-cpp;

  sourceApiKey = ''
    if [ "''${EUID:-$(id -u)}" -eq 0 ] && [ -r ${envFile} ]; then
      set -a
      # shellcheck disable=SC1090
      . ${envFile}
      set +a
    fi
  '';

  # lemond's config.json backend field: "auto" lets lemond accept any
  # --llamacpp flag the control plane passes at load time. Single-backend
  # profiles (QEMU cpu) pin the backend so a misconfigured load fails fast.
  lemondBackend = if cfg.llamacppBackend == "auto" then "auto" else cfg.llamacppBackend;

  defaults = (pkgs.formats.json { }).generate "lemonseed-lemond-defaults.json" {
    host = "127.0.0.1";
    port = 13305;
    no_broadcast = true;
    # BM-2 finding (open question #6 answered): with this flag on, lemond
    # refuses ALL backend installs — container engines included ("Automatic
    # backend install is disabled") — making the D43 destination unreachable.
    # The owner's stance allows runtime downloads that don't sit on the boot
    # path: backend/image installs happen only at an explicit install or load,
    # never during startup, so the invariant that matters (CP + lemond +
    # gateway come up untouched) is preserved with it off. Nix-built native
    # bins remain on PATH regardless; lemond prefers them when reported.
    no_fetch_executables = false;
    models_dir = modelsDir;
    max_loaded_models = 1;
    # Upstream ships auto_check_model_updates=true, which re-fetches a model
    # whenever its upstream revision moves. On an appliance that turns a reboot
    # into a multi-gigabyte download and can fail outright offline; the cache is
    # the product here, so weights are only ever fetched on an admin's choice.
    auto_check_model_updates = false;
    # Upstream's own default is already disabled; pinning it here documents the
    # appliance stance and guards against an upstream default flip (the same
    # reason auto_check_model_updates is pinned above).
    telemetry.enabled = false;
    llamacpp = {
      backend = lemondBackend;
      prefer_system = false;
      cpu_bin = cpuBackendPath;
    }
    // lib.optionalAttrs enableCuda { cuda_bin = cudaBackendPath; }
    // lib.optionalAttrs enableVulkan { vulkan_bin = vulkanBackendPath; };
  };

  # systemd loads EnvironmentFile= *before* ExecStartPre, so a missing file
  # would fail the unit on first boot (empty @var). Create state + key here,
  # then have ExecStart source the key itself.
  # CUDA warm-up (NVIDIA variant): the driver no longer carries
  # `softdep post: nvidia-uvm`, so on a fresh boot uvm and /dev/nvidia-uvm can
  # be missing even though `nvidia` itself loaded — and the first model load
  # then fails ggml_cuda_init with a bare "unknown error" while llama.cpp
  # silently serves on CPU (Lemonade 2026.47.1, reproduced deterministically).
  # Make sure both are in place before lemond accepts loads; fail loudly
  # rather than degrade.
  cudaWarmup = pkgs.writeShellApplication {
    name = "lemonseed-lemond-cuda-warmup";
    runtimeInputs = with pkgs; [
      coreutils
      gnugrep
      kmod
    ];
    text = ''
      set -euo pipefail
      [[ -x /etc/lemonseed/lemond-backends/llamacpp-cuda ]] || exit 0
      # AMD-only (or GPU-less) machines: nothing to warm up. Loading the NVIDIA
      # stack here anyway produces the nvlink init/unregister loop in dmesg and
      # fails the unit, taking lemond — and therefore all model serving — down.
      if ! grep -q 0x10de /sys/bus/pci/devices/*/vendor 2>/dev/null; then
        echo "cuda warm-up: no NVIDIA PCI device present; nothing to do"
        exit 0
      fi
      modprobe nvidia_uvm 2>/dev/null || true
      for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
        [[ -e /dev/nvidia-uvm ]] && break
        sleep 2
        modprobe nvidia_uvm 2>/dev/null || true
      done
      if [[ ! -e /dev/nvidia-uvm ]]; then
        # devtmpfs lost the race against module registration — create the node.
        major=$(grep -w nvidia-uvm /proc/devices | head -1 | cut -d ' ' -f1)
        if [[ -n "$major" ]]; then
          mknod -m 666 /dev/nvidia-uvm c "$major" 0
        else
          echo "cuda warm-up: nvidia_uvm loaded but no /dev/nvidia-uvm after retries" >&2
          exit 1
        fi
      fi
      # lemond's DevicePolicy=closed resolves its DeviceAllow entries against
      # the udev database when the unit STARTS. Make sure the uvm node has a
      # udev-database entry (a hand-made one never sees a uevent; devtmpfs'
      # can still be racing us) BEFORE this service exits and lemond starts.
      /run/current-system/sw/bin/udevadm trigger --name-match=/dev/nvidia-uvm >/dev/null 2>&1 || true
      /run/current-system/sw/bin/udevadm settle -t 10 >/dev/null 2>&1 || true
      # Persistence mode keeps the RM initialized between clients: with it off,
      # driver state tears down whenever the last CUDA client exits, and a
      # first-context init racing that teardown is our silent-CPU-fallback
      # flake. Best-effort — an old card without the feature must not block.
      /run/current-system/sw/bin/nvidia-smi -pm 1 >/dev/null 2>&1 || true
    '';
  };

  init = pkgs.writeShellApplication {
    name = "lemonseed-lemond-init";
    runtimeInputs = with pkgs; [
      coreutils
      openssl
      jq
    ];
    text = ''
      set -euo pipefail
      install -d -m 0755 -o root -g root /var/lib/lemonseed
      install -d -m 0750 -o lemonseed-lemond -g lemonseed-lemond \
        ${stateDir} ${cacheDir} ${modelsDir} ${tmpDir}
      install -d -m 0750 -o lemonseed-lemond -g lemonseed-lemond \
        ${cacheDir}/lemonade

      if [[ ! -s ${envFile} ]]; then
        umask 077
        # Finite openssl output — avoid `tr | head` SIGPIPE under pipefail.
        key="$(openssl rand -hex 24)"
        admin_key="$(openssl rand -hex 24)"
        printf 'LEMONADE_API_KEY=%s\nLEMONADE_ADMIN_API_KEY=%s\n' "$key" "$admin_key" > ${envFile}.tmp
        chown root:lemonseed-lemond ${envFile}.tmp
        chmod 0640 ${envFile}.tmp
        mv ${envFile}.tmp ${envFile}
      fi

      # Fresh installs write both keys above; an updated appliance keeps its
      # pre-existing envFile, so backfill the admin key when it is missing.
      if ! grep -q '^LEMONADE_ADMIN_API_KEY=' ${envFile}; then
        umask 077
        admin_key="$(openssl rand -hex 24)"
        printf 'LEMONADE_ADMIN_API_KEY=%s\n' "$admin_key" >> ${envFile}
        chown root:lemonseed-lemond ${envFile}
        chmod 0640 ${envFile}
      fi

      # Prefer the real lemond cache_dir config; migrate a mistaken nested path
      # from earlier appliance images if present.
      if [[ ! -f ${configJson} && -f ${nestedConfigJson} ]]; then
        cp -a ${nestedConfigJson} ${configJson}.tmp
        chown lemonseed-lemond:lemonseed-lemond ${configJson}.tmp
        mv ${configJson}.tmp ${configJson}
      fi

      # Mutable config.json overrides LEMONADE_DEFAULTS_PATH; re-apply appliance
      # backend policy on every start so image updates win.
      if [[ ! -f ${configJson} ]]; then
        printf '%s\n' '{}' > ${configJson}.tmp
        chown lemonseed-lemond:lemonseed-lemond ${configJson}.tmp
        chmod 0640 ${configJson}.tmp
        mv ${configJson}.tmp ${configJson}
      fi
      # Usage-log dir for the M10 calibration ingest (created before lemond
      # opens it; the daemon runs with a umask that keeps it private).
      mkdir -p ${stateDir}/usage
      chown lemonseed-lemond:lemonseed-lemond ${stateDir}/usage
      jq \
        --arg backend ${lib.escapeShellArg lemondBackend} \
        --arg cpu ${lib.escapeShellArg cpuBackendPath} \
        --arg cuda ${lib.escapeShellArg cudaBackendPath} \
        --arg vulkan ${lib.escapeShellArg vulkanBackendPath} \
        --arg models ${lib.escapeShellArg modelsDir} \
        --argjson enableCuda ${if enableCuda then "true" else "false"} \
        --argjson enableVulkan ${if enableVulkan then "true" else "false"} \
        '
          .host = "127.0.0.1"
          | .port = 13305
          | .no_broadcast = true
          # BM-2 finding (open question #6): backend/container installs are
          # refused while this is on; see the defaults comment above.
          | .no_fetch_executables = false
          | .models_dir = $models
          | .auto_check_model_updates = false
          | .llamacpp.backend = $backend
          | .llamacpp.prefer_system = false
          | .llamacpp.cpu_bin = $cpu
          | if $enableCuda then .llamacpp.cuda_bin = $cuda else . end
          | if $enableVulkan then .llamacpp.vulkan_bin = $vulkan else . end
          # M10: measured decode t/s per model feeds the calibration table;
          # content stays off (never log prompts to disk).
          | .telemetry.usage_log.enabled = true
          | .telemetry.usage_log.path = "${stateDir}/usage"
          | .telemetry.usage_log.content = "none"
        ' ${configJson} > ${configJson}.tmp
      chown lemonseed-lemond:lemonseed-lemond ${configJson}.tmp
      chmod 0640 ${configJson}.tmp
      mv ${configJson}.tmp ${configJson}
    '';
  };

  # Source the API key after init created it, then exec lemond.
  start = pkgs.writeShellApplication {
    name = "lemonseed-lemond";
    runtimeInputs = [
      lemonadePackage
      pkgs.coreutils
      # Wrapper PATH for lemond probes (lspci / lscpu) — also set on the unit.
      pkgs.pciutils
      pkgs.util-linux
    ];
    text = ''
      set -euo pipefail
      if [[ ! -f ${envFile} ]]; then
        echo "missing ${envFile}" >&2
        exit 1
      fi
      set -a
      # shellcheck disable=SC1091
      source ${envFile}
      set +a
      if [[ -z "''${LEMONADE_API_KEY:-}" ]]; then
        echo "LEMONADE_API_KEY empty in ${envFile}" >&2
        exit 1
      fi
      export HOME=${stateDir}
      export XDG_CACHE_HOME=${cacheDir}
      export TMPDIR=${tmpDir}
      export LEMONADE_DEFAULTS_PATH=${defaults}
      exec ${lemonadePackage}/bin/lemond ${stateDir} --host 127.0.0.1 --port 13305
    '';
  };
in
{
  options.lemonseed.lemond = {
    llamacppBackend = lib.mkOption {
      type = lib.types.enum [
        "cuda"
        "vulkan"
        "cpu"
        "auto"
      ];
      default = "auto";
      description = ''
        Which llama.cpp backend(s) to ship in the image and use for lemond.

        - "auto" (production default): ships both CUDA and Vulkan; the control
          plane selects the backend at runtime from detected GPU vendor.
        - "cuda": ships only the CUDA build (NVIDIA-only, smaller image).
        - "vulkan": ships only the Vulkan build (AMD-only, smaller image).
        - "cpu": ships only the CPU build (QEMU smoke profile).
      '';
    };

    containerEngine.docker = lib.mkOption {
      type = lib.types.bool;
      # On by default (D43 bring-up): the wiring only changes behavior when
      # lemond itself offers a container engine for the detected device
      # family, and BM-2 must exercise it as production will run.
      default = true;
      description = ''
        Container-backend bring-up for lemond: adds the appliance docker group
        to the lemond user and points CONTAINER_HOST at the module daemon's
        socket, so lemond can offer/load its own container engines (D43). The
        accepted risk is documented there: this gives the lemond account
        root-equivalent control of the whole host container surface.
      '';
    };
  };

  config = {
    users.groups.lemonseed-lemond = { };
    users.users.lemonseed-lemond = {
      isSystemUser = true;
      group = "lemonseed-lemond";
      extraGroups = [
        "video"
        "render"
      ] ++ lib.optionals cfg.containerEngine.docker [ "docker" ];
    };

    environment.systemPackages = [
      lemonadePackage
      # lemond probes PCI (lspci) and CPU (lscpu) for /v1/system-info.
      pkgs.pciutils
      pkgs.util-linux
      # Root-shell playbooks (BM validation, the operator runbook) use
      # python3 one-liners over lemond's JSON; a bare NixOS root PATH has
      # no interpreter (observed on the Strix box, 2026-12-09).
      pkgs.python3
    ];

    # lemond self-fetches native runtime binaries at first load of some
    # recipes (llamacpp-hrx). Those are manylinux ELF builds: they need
    # /lib64/ld-linux-x86-64.so.2 to exist and libstdc++ to be resolvable,
    # neither of which a bare NixOS provides — without nix-ld the extracted
    # binary fails with "cannot execute: required file not found" (observed
    # on the Strix box, 2026-12-09). The nix-ld loader has its library set
    # baked in at build time, so lemond's process environment stays clean.
    programs.nix-ld = {
      enable = true;
      libraries = [
        pkgs.stdenv.cc.cc.lib
        pkgs.zlib
      ];
    };

    # Create parents early so ProtectSystem/WorkingDirectory do not race an
    # empty @var mount. Ownership is finalized by ExecStartPre.
    systemd.tmpfiles.rules = [
      "d /var/lib/lemonseed 0755 root root -"
      "d ${stateDir} 0750 lemonseed-lemond lemonseed-lemond -"
      "d ${cacheDir} 0750 lemonseed-lemond lemonseed-lemond -"
      "d ${cacheDir}/lemonade 0750 lemonseed-lemond lemonseed-lemond -"
      "d ${tmpDir} 0750 lemonseed-lemond lemonseed-lemond -"
      "d ${modelsDir} 0750 lemonseed-lemond lemonseed-lemond -"
    ];

    # Stable indirection: persisted Lemonade config must not point directly at
    # a garbage-collectable store path. Also path-hint + root shell key source.
    #
    # Lemonade 11.5.x execs *_bin verbatim as the server binary (file path).
    # Upstream docs say "directory"; that causes EISDIR on this build — see
    # lemonade commit 305af50.
    environment.etc =
      {
        "lemonseed/lemond-backends/llamacpp-cpu".source =
          "${llamaCppCpu}/bin/llama-server";
        "lemonseed/lemond.env-path".text = "${envFile}\n";
        "profile.d/lemonseed-lemond.sh".text = sourceApiKey;
      }
      // lib.optionalAttrs enableCuda {
        "lemonseed/lemond-backends/llamacpp-cuda".source =
          "${llamaCppCuda}/bin/llama-server";
      }
      // lib.optionalAttrs enableVulkan {
        "lemonseed/lemond-backends/llamacpp-vulkan".source =
          "${llamaCppVulkan}/bin/llama-server";
        "lemonseed/lemond-backends/llamacpp-vulkan-cli".source =
          "${llamaCppVulkan}/bin/llama-cli";
      };

    systemd.services.lemond = {
      description = "Lemonseed embedded Lemonade inference API";
      wantedBy = [ "multi-user.target" ];
      after = [
        "local-fs.target"
        "systemd-tmpfiles-setup.service"
        "network-online.target"
      ]
      ++ lib.optionals enableCuda [ "lemond-cuda-warmup.service" ]
      ++ lib.optionals (config.lemonseed.nvidia.enable && config.hardware.nvidia.nvidiaPersistenced) [
        "nvidia-persistenced.service"
      ];
      wants = [ "network-online.target" ]
        ++ lib.optionals enableCuda [ "lemond-cuda-warmup.service" ]
        ++ lib.optionals (config.lemonseed.nvidia.enable && config.hardware.nvidia.nvidiaPersistenced) [
          "nvidia-persistenced.service"
        ];
      # Keep probes on PATH; lemond may still reset PATH to /usr/bin:/bin.
      # The docker CLI is how engine discovery sees Docker (P5.3): without it
      # every container backend reports "podman is not on PATH" and none is
      # offered, even with the socket wired up.
      # gnutar + gzip: lemond extracts runtime-installed native backends
      # itself (llamacpp-hrx does at first load); exit 127 "Could not list
      # tarball contents" without the archiver, and tar execs gzip for .gz.
      path = [
        pkgs.coreutils
        pkgs.gnutar
        pkgs.gzip
        pkgs.pciutils
        pkgs.util-linux
      ] ++ lib.optionals cfg.containerEngine.docker [ pkgs.docker ];
      serviceConfig = {
        Type = "simple";
        User = "lemonseed-lemond";
        Group = "lemonseed-lemond";
        # CUDA context creation pins host memory; the distro-default 8 MiB
        # LimitMEMLOCK makes ggml_cuda_init fail with a bare "unknown error"
        # and llama.cpp silently falls back to CPU inference (observed on the
        # NVIDIA passthrough test VM). Inference servers pin legitimately.
        LimitMEMLOCK = "infinity";
        SupplementaryGroups = [
          "video"
          "render"
        ];
        # Leading '-' : do not fail if @var was empty before init (tmpfiles race).
        WorkingDirectory = "-${stateDir}";
        # Do NOT use EnvironmentFile= here — systemd loads it before ExecStartPre
        # and fails on first boot when the file does not exist yet.
        Environment = [
          "HOME=${stateDir}"
          "LEMONADE_DEFAULTS_PATH=${defaults}"
          "XDG_CACHE_HOME=${cacheDir}"
          # PrivateTmp isolates /tmp and /var/tmp; keep scratch on @var instead.
          "TMPDIR=${tmpDir}"
          # Self-fetched manylinux runtimes (llamacpp-hrx) resolve system
          # libs (libstdc++…) from the nix-ld farm this module enables;
          # they inherit this env through lemond's native spawns. Container
          # engines are unaffected (their docker argv carries its own env).
          "LD_LIBRARY_PATH=/run/current-system/sw/share/nix-ld/lib"
        ] ++ lib.optionals cfg.containerEngine.docker [
          # Deterministic engine discovery: the module docker daemon's socket,
          # already gated on this host by containerEngine.docker.
          "CONTAINER_HOST=unix:///var/run/docker.sock"
        ];
        # '+' runs as root so we can create dirs/key, then drop privileges for start.
        ExecStartPre = [
          "+${init}/bin/lemonseed-lemond-init"
        ];
        ExecStart = "${start}/bin/lemonseed-lemond";
        Restart = "on-failure";
        RestartSec = "3s";
        NoNewPrivileges = true;
        # Backend/model scratch must not use the 128M root tmpfs.
        PrivateTmp = false;
        ProtectSystem = "strict";
        ProtectHome = true;
        # CUDA/Vulkan need writable executable mappings; keep GPU device nodes
        # visible (NVIDIA /dev/nvidia* and AMD /dev/dri/* + /dev/kfd for later
        # ROCm/HRX backends).
        MemoryDenyWriteExecute = false;
        PrivateDevices = false;
        # DevicePolicy=closed resolves these char-* names against the udev
        # database when the unit STARTS, building the cgroup BPF device
        # program then. If lemond starts before udev has processed the
        # freshly-registered nvidia nodes, /dev/nvidia-uvm opens fail with
        # EPERM and every cuInit fails as "unknown error" (silent CPU
        # fallback) until the unit restarts. The fix is ordering on
        # lemond-cuda-warmup.service above: it guarantees a udev-database
        # entry for /dev/nvidia-uvm before this unit starts, and exits 0
        # immediately on machines without NVIDIA hardware (a static
        # dev-nvidia-uvm.device dependency here instead hung AMD-only boots
        # on the ~90 s default device timeout).
        DevicePolicy = "closed";
        DeviceAllow = [
          "char-nvidiactl"
          "char-nvidia-caps"
          "char-nvidia-frontend"
          "char-nvidia-uvm"
          "char-drm"
          "char-kfd"
        ];
        ReadWritePaths = [
          "/var/lib/lemonseed"
          stateDir
          modelsDir
        ];
      };
    };

    # CUDA warm-up as its own ordered oneshot (not lemond's ExecStartPre):
    # it must run to COMPLETION — udev database entry for /dev/nvidia-uvm
    # included — before lemond's unit start resolves DevicePolicy=closed,
    # and it must no-op instantly on machines without NVIDIA hardware.
    systemd.services.lemond-cuda-warmup = lib.mkIf enableCuda {
      description = "Lemonseed CUDA warm-up (uvm node + driver persistence)";
      after = [ "local-fs.target" ];
      before = [ "lemond.service" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${cudaWarmup}/bin/lemonseed-lemond-cuda-warmup";
      };
    };

    # Bring-up convenience: root shells (login + interactive bash) get the API
    # key for the shipped `lemonade` CLI. Non-root shells are unchanged.
    # profile.d is above; interactive bash sources interactiveShellInit.
    environment.interactiveShellInit = lib.mkAfter sourceApiKey;
  };
}
