{
  lib,
  stdenv,
  squashfsTools,
  closureInfo,
  toplevel,
  version,
  usrBinLinks ? { },
  lib64Links ? { },
  comp ? "zstd -Xcompression-level 10",
}:

# Hierarchical SquashFS root: full /nix/store closure + /init, suitable for
# mounting as `/` (no store-at-squashfs-root live-CD layout).
stdenv.mkDerivation {
  name = "root-${version}.squashfs";

  nativeBuildInputs = [ squashfsTools ];

  buildCommand = ''
    closure=${closureInfo { rootPaths = [ toplevel ]; }}

    mkdir -p root/{dev,proc,sys,run,tmp,var,etc,boot,home,root,mnt,nix/store,usr/bin,bin,sbin}
    chmod 1777 root/tmp
    ${lib.optionalString (lib64Links != { }) "mkdir -p root/lib64"}

    while IFS= read -r path; do
      cp -a "$path" "root$path"
    done < "$closure/store-paths"

    ln -s "${toplevel}/init" root/init
    mkdir -p root/nix/var/nix/gcroots
    ln -s "${toplevel}" root/nix/var/nix/gcroots/current-system

    cp "$closure/registration" root/nix-path-registration

    # FHS-compat tools for binaries that hardcode /usr/bin or a tiny PATH.
    ${lib.concatStrings (
      lib.mapAttrsToList (name: path: ''
        ln -s ${lib.escapeShellArg path} "root/usr/bin/${name}"
        ${lib.optionalString (builtins.elem name [
          "sh"
          "bash"
        ]) ''ln -s ${lib.escapeShellArg path} "root/bin/${name}"''}
      '') usrBinLinks
    )}

    # /lib64 compat for self-fetched manylinux runtimes: their ELF interpreter
    # is hardcoded to /lib64/ld-linux-*.so.2, which cannot be created at
    # runtime on the read-only root (lemond's HRX backend, 2026-12-09).
    ${lib.concatStrings (
      lib.mapAttrsToList (name: path: ''
        ln -s ${lib.escapeShellArg path} "root/lib64/${name}"
      '') lib64Links
    )}

    # shellcheck disable=SC2086
    SOURCE_DATE_EPOCH=0 mksquashfs root "$out" \
      -noappend \
      -all-root \
      -b 1M \
      -comp ${comp} \
      -processors "$NIX_BUILD_CORES" \
      -root-mode 0755
  '';
}
