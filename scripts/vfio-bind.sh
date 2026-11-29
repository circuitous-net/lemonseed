#!/usr/bin/env bash
# Runtime VFIO binding for GPU passthrough test VMs (QEMU_GPU=amd|nvidia).
#
# Binds the test dGPUs' PCI functions to vfio-pci without a host reboot.
#
# Per-host device lists, in precedence order (first hit wins):
#   1. exported variables:
#        LEMONSEED_VFIO_AMD_DEVS="0000:03:00.0 0000:03:00.1"
#        LEMONSEED_VFIO_NVIDIA_DEVS="0000:04:00.0 ... every function in the group"
#   2. scripts/vfio-devices.env (gitignored; copy vfio-devices.env.example)
#   3. the built-in defaults below (this dev box: amd Navi 33 RX 7600,
#      nvidia TU116 GTX 1660 SUPER)
#
# vendor:device IDs are NOT configured — they are read from sysfs at bind
# time, so a new card needs no script change.
#
# The appliance's GPU stacks (nixos amd-gpu/nvidia modules + lemond's
# select_backend) do the rest once the device appears in the guest.
#
# Usage:
#   scripts/vfio-bind.sh amd|nvidia            bind to vfio-pci (idempotent)
#   scripts/vfio-bind.sh --unbind amd|nvidia   release back to host drivers
#   scripts/vfio-bind.sh --qemu-args amd|nvidia  print QEMU -device arguments
#
# Runtime binding is deliberate over early binding via vfio-pci.ids= on the
# kernel cmdline: no host reboot, and the host never claims these cards for
# display (nothing else uses them).
set -euo pipefail

# Per-host device lists (see precedence note above). Exported variables win;
# the file only fills what is unset.
VFIO_ENV="${LEMONSEED_VFIO_ENV:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/vfio-devices.env}"
if [[ -f "${VFIO_ENV}" ]]; then
  # shellcheck disable=SC1090
  source "${VFIO_ENV}"
fi

AMD_DEVS=(${LEMONSEED_VFIO_AMD_DEVS:-0000:03:00.0 0000:03:00.1})
NVIDIA_DEVS=(${LEMONSEED_VFIO_NVIDIA_DEVS:-0000:04:00.0 0000:04:00.1 0000:04:00.2 0000:04:00.3})

# vendor:device per function, read from sysfs at bind time (vfio-pci new_id
# needs them explicitly because a GPU group's functions have different device
# IDs; strip the 0x prefix new_id does not accept).
dev_ids() {
  for d in "$@"; do
    v="$(cat "/sys/bus/pci/devices/$d/vendor")"
    p="$(cat "/sys/bus/pci/devices/$d/device")"
    echo "${v#0x} ${p#0x}"
  done
}

devices_for() {
  case "$1" in
    amd)    echo "${AMD_DEVS[@]}" ;;
    nvidia) echo "${NVIDIA_DEVS[@]}" ;;
    *) echo "unknown GPU variant '$1' (expected amd|nvidia)" >&2; exit 2 ;;
  esac
}

variant="${1:-}"; action="bind"
if [[ "${variant}" == "--unbind" ]]; then
  action="unbind"; variant="${2:-}"
fi
[[ -n "${variant}" ]] || { usage="$(basename "$0")"; echo "usage: ${usage} [--unbind] amd|nvidia" >&2; exit 2; }

# --qemu-args is read-only (sysfs checks + printed arguments) and runs as any
# user; bind/unbind need root.
if [[ "${variant}" == "--qemu-args" ]]; then
  variant="${2:-}"
  [[ -n "${variant}" ]] || { echo "usage: $(basename "$0") --qemu-args amd|nvidia" >&2; exit 2; }
  devices=($(devices_for "${variant}"))
  # The GPU must sit behind a pcie-root-port, not the default PCI bus:
  # amdgpu requires PCIe atomics, which only an emulated root port provides
  # — on bus 0 it fails SMU init ("hw_init of IP block <smu> failed -5") and
  # no render node is created (verified on Navi 33).
  args="-device pcie-root-port,id=gpu_rp,chassis=1 "
  for dev in "${devices[@]}"; do
    drv="$(readlink "/sys/bus/pci/devices/${dev}/driver" 2>/dev/null | xargs -r basename || true)"
    if [[ "${drv:-}" != "vfio-pci" ]]; then
      echo "FAIL: ${dev} is not on vfio-pci — run: sudo scripts/vfio-bind.sh ${variant}" >&2
      exit 1
    fi
    args="${args}-device vfio-pci,host=${dev},bus=gpu_rp "
  done
  echo "${args%% }"
  exit 0
fi

[[ $EUID -eq 0 ]] || { echo "must run as root (sudo)" >&2; exit 2; }
devices=($(devices_for "${variant}"))

modprobe vfio_pci 2>/dev/null || true

# Safety net before anything moves: every function must sit in an IOMMU
# group that contains no device outside this variant's set. A stray NVMe or
# the host NIC in the same group would be passed through with the GPU.
declare -A allowed_dev=()
for dev in "${devices[@]}"; do
  link="/sys/bus/pci/devices/${dev}/iommu_group"
  [[ -e "${link}" ]] || { echo "FAIL: ${dev} has no IOMMU group (VT-d off?)" >&2; exit 1; }
  allowed_dev[${dev}]=1
done
for dev in "${devices[@]}"; do
  group="$(basename "$(readlink -f "/sys/bus/pci/devices/${dev}/iommu_group")")"
  for member in /sys/kernel/iommu_groups/"${group}"/devices/*; do
    other="$(basename "${member}")"
    if [[ -z "${allowed_dev[${other}]:-}" ]]; then
      echo "FAIL: ${dev}'s IOMMU group ${group} also holds ${other} — passthrough would take it along" >&2
      exit 1
    fi
  done
done

if [[ "${action}" == "unbind" ]]; then
  for dev in "${devices[@]}"; do
    drv="$(readlink "/sys/bus/pci/devices/${dev}/driver" 2>/dev/null | xargs -r basename || true)"
    if [[ "${drv:-}" == "vfio-pci" ]]; then
      echo "${dev}" > /sys/bus/pci/drivers/vfio-pci/unbind 2>/dev/null || true
    fi
    # Let the original drivers claim it again on rescan.
    echo 1 > "/sys/bus/pci/devices/${dev}/remove" 2>/dev/null || true
  done
  echo 1 > /sys/bus/pci/rescan
  echo "OK: ${variant} devices released back to the host"
  exit 0
fi

for dev in "${devices[@]}"; do
  drv="$(readlink "/sys/bus/pci/devices/${dev}/driver" 2>/dev/null | xargs -r basename || true)"
  if [[ "${drv:-}" == "vfio-pci" ]]; then
    echo "== ${dev}: already on vfio-pci"
    continue
  fi
  # Detach the host driver first (snd_hda_intel on audio, amdgpu/nouveau on
  # VGA when the host ever loads them); no driver means nothing to unbind.
  if [[ -n "${drv:-}" ]]; then
    echo "${dev}" > "/sys/bus/pci/drivers/${drv}/unbind"
  fi
  read -r vendor device <<< "$(dev_ids "$dev")"
  if ! grep -q "^${vendor} ${device}$" /sys/bus/pci/drivers/vfio-pci/new_id 2>/dev/null; then
    echo "${vendor} ${device}" > /sys/bus/pci/drivers/vfio-pci/new_id 2>/dev/null || true
  fi
  # new_id claims every matching unbound function; an explicit driver_override
  # guards the rare race where something else probed in between.
  echo "vfio-pci" > "/sys/bus/pci/devices/${dev}/driver_override"
  echo "${dev}" > "/sys/bus/pci/drivers/vfio-pci/bind" 2>/dev/null || true
done

# The smoke (and any QEMU not running as root) must open the group's char
# device /dev/vfio/<N>. It is root:root 0600 by default; a test host opens it
# to the admin user. Done at bind time because the nodes are created when the
# first function binds.
fail=0
for dev in "${devices[@]}"; do
  group="$(basename "$(readlink -f "/sys/bus/pci/devices/${dev}/iommu_group")")"
  node="/dev/vfio/${group}"
  [[ -e "${node}" ]] || { echo "FAIL: ${node} missing after bind" >&2; fail=1; continue; }
  chmod 0666 "${node}"
done

for dev in "${devices[@]}"; do
  drv="$(readlink "/sys/bus/pci/devices/${dev}/driver" 2>/dev/null | xargs -r basename || true)"
  if [[ "${drv:-}" == "vfio-pci" ]]; then
    echo "== ${dev}: on vfio-pci"
  else
    echo "FAIL: ${dev} is on '${drv:-no driver}', not vfio-pci" >&2
    fail=1
  fi
done
exit "${fail}"
