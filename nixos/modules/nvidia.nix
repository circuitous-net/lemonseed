# Host NVIDIA stack for M5 (open kernel modules + unfree userspace).
#
# GTX 16xx / RTX 20+ (Turing and newer) use the open modules. Older GPUs need
# hardware.nvidia.open = false and possibly branch = "legacy_580".
# Drivers live in the SquashFS base; inference stays on the host (not NCT).

{ config, lib, pkgs, ... }:

let
  cfg = config.lemonseed.nvidia;
in
{
  options.lemonseed.nvidia = {
    enable = lib.mkEnableOption "NVIDIA GPU driver stack (CUDA backend for lemond)";
  };

  config = lib.mkIf cfg.enable {
    # Open modules still pull proprietary userspace (nvidia-x11, etc.).
    nixpkgs.config.allowUnfree = true;

    hardware.graphics.enable = true;

    # Loads the NVIDIA driver stack without enabling a display server.
    services.xserver.enable = false;
    services.xserver.videoDrivers = [ "nvidia" ];

    hardware.nvidia = {
      # Turing+ (GTX 1660, RTX 20/30/40/…). Required choice on driver >= 560.
      open = true;
      modesetting.enable = true;
      nvidiaSettings = false;
      # nvidia-persistenced is disabled: on boxes without an NVIDIA GPU it
      # fails and systemd restarts it in a loop, spamming "NVRM: No NVIDIA
      # GPU found" to the console. lemond (CUDA) manages its own context.
      nvidiaPersistenced = false;
      branch = "production";
    };

    # Only load the NVIDIA modules when the hardware is present (see the
    # matching AMD rule in amd-gpu.nix): PCI class 03 (display/3D) with
    # vendor 10de = NVIDIA. Without it, boxes with only an AMD GPU load the
    # NVIDIA stack at boot and lemond's probe then loops "NVRM: No NVIDIA
    # GPU found" every second, blowing out the dmesg ring buffer.
    # nvidia_uvm MUST be loaded here explicitly (2026-11): the 47.1-era
    # driver dropped its `softdep post: nvidia-uvm` (modinfo shows only the
    # ecdh/ecdsa pre-deps), so `modprobe nvidia` no longer brings it in —
    # and without uvm the first model load fails ggml_cuda_init with a bare
    # "unknown error" and llama.cpp silently serves on CPU. Loading it here
    # keeps the hardware-present constraint; devtmpfs creates /dev/nvidia-uvm
    # when the module registers.
    services.udev.extraRules = ''
      # Two direct-binary RUN+ entries, executed in order per event. Do NOT
      # wrap in `sh -c '...'`: this appliance's udev does not execute
      # shell-form RUN+ (verified 2026-11-30 — the serialized form left
      # nouveau bound to the passthrough card; direct modprobe entries load
      # it). uvm coverage rides on lemond's CUDA warm-up ExecStartPre.
      ACTION=="add", SUBSYSTEM=="pci", ENV{MODALIAS}=="pci:v000010ded*bc03sc*i*", RUN+="${pkgs.kmod}/bin/modprobe nvidia"
      ACTION=="add", SUBSYSTEM=="pci", ENV{MODALIAS}=="pci:v000010ded*bc03sc*i*", RUN+="${pkgs.kmod}/bin/modprobe nvidia_uvm"
    '';

    # Upstream (open driver) loads nvidia_uvm eagerly at boot — headless boxes
    # included — which pulls `nvidia` in on AMD-only machines (kernel taint,
    # "NVRM: No NVIDIA GPU found", and lemond's short probe loop). Our udev
    # rule above loads `nvidia` and nvidia_uvm only when the hardware is
    # present (the driver no longer carries a softdep to bring uvm along —
    # see the rule), so the eager load only ever hurts. A list option cannot
    # drop one element, so restate the merged list (storage.nix: dm-mod/btrfs;
    # nginx: tls; NixOS defaults: the rest) without it — keep this in step
    # when anything new adds boot.kernelModules.
    boot.kernelModules = lib.mkForce [
      "atkbd"
      "br_netfilter"
      "bridge"
      "btrfs"
      "dm-mod"
      "loop"
      "tls"
      "veth"
      "xt_nat"
    ];

    # lemond probes PCI and will need /dev/nvidia* once CUDA backends land.
    users.users.lemonseed-lemond.extraGroups = [
      "video"
      "render"
    ];

    environment.systemPackages = [
      # nvidia-smi and related CLI tools for bring-up / /api/hardware later.
      config.hardware.nvidia.package.bin
    ];
  };
}
