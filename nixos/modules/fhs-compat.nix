# Minimal /usr/bin and /bin compat for third-party tools (lemond) that hardcode
# FHS paths or reset PATH to /usr/bin:/bin. Baked into the SquashFS because
# activation cannot create these on a read-only root.

{ config, lib, pkgs, ... }:

{
  options.lemonseed.fhsBinLinks = lib.mkOption {
    type = lib.types.attrsOf lib.types.path;
    default = { };
    description = ''
      Basename → store path symlinks created under /usr/bin in the appliance
      SquashFS (and /bin/sh, /bin/bash when named sh/bash).
    '';
  };

  options.lemonseed.fhsLib64Links = lib.mkOption {
    type = lib.types.attrsOf lib.types.path;
    default = { };
    description = ''
      Basename → store path symlinks created under /lib64 in the appliance
      SquashFS. Manylinux binaries hardcode their ELF interpreter as
      /lib64/ld-linux-*.so.2; the read-only root cannot gain that path at
      runtime, so the loader is baked into the image.
    '';
  };

  config.lemonseed.fhsLib64Links = lib.optionalAttrs pkgs.stdenv.hostPlatform.isx86_64 {
    # Plain glibc loader: manylinux binaries expect a real one. Library
    # resolution for self-fetched runtimes comes from lemond's unit env
    # (LD_LIBRARY_PATH → the nix-ld farm, see lemond.nix).
    "ld-linux-x86-64.so.2" = "${pkgs.glibc}/lib/ld-linux-x86-64.so.2";
  };

  config.lemonseed.fhsBinLinks = {
    env = "${pkgs.coreutils}/bin/env";
    lscpu = "${pkgs.util-linux}/bin/lscpu";
    lspci = "${pkgs.pciutils}/bin/lspci";
    sh = "${pkgs.bash}/bin/sh";
    bash = "${pkgs.bashInteractive}/bin/bash";
  }
  // lib.optionalAttrs (builtins.elem "nvidia" config.services.xserver.videoDrivers) {
    # lemond hardcodes /usr/bin/nvidia-smi for GPU inventory.
    nvidia-smi = "${config.hardware.nvidia.package.bin}/bin/nvidia-smi";
  };
}
