# GPU-variant QEMU smoke profiles (QEMU_GPU=amd|nvidia build switches).
#
# Extends the base qemu-test profile: keeps every CPU-path force-off rule and
# instead enables exactly one guest GPU stack, so the lemond backend the chat
# path selects (catalog.select_backend → cuda|vulkan) is the passthrough
# device — asserted end-to-end by scripts/qemu-api-smoke-test.sh.
#
# The host side of this contract: scripts/vfio-bind.sh binds the matching PCI
# functions to vfio-pci and run-qemu.sh / qemu-api-smoke-test.sh map them via
# -device vfio-pci (QEMU_GPU=amd|nvidia).

{
  config,
  lib,
  ...
}:

let
  cfg = config.lemonseed.qemuGpu;
in
{
  options.lemonseed.qemuGpu = {
    variant = lib.mkOption {
      type = lib.types.enum [
        "none"
        "amd"
        "nvidia"
      ];
      default = "none";
      description = "Which dGPU the passthrough test VM exercises.";
    };
  };

  config = lib.mkMerge [
    # The base qemu profile force-disables both stacks; a variant re-enables
    # exactly one. mkForce ordering: these run after qemu-test.nix's imports.
    (lib.mkIf (cfg.variant == "amd") {
      # Vulkan/RADV userspace only — no display server, matching bare metal.
      hardware.amd-gpu.enable = lib.mkForce true;
      lemonseed.lemond.llamacppBackend = lib.mkForce "vulkan";
    })
    (lib.mkIf (cfg.variant == "nvidia") {
      lemonseed.nvidia.enable = lib.mkForce true;
      lemonseed.lemond.llamacppBackend = lib.mkForce "cuda";
    })
  ];
}
