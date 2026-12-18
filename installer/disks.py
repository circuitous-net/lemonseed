#!/usr/bin/env python3
"""Eligible install-disk discovery for the Lemonseed USB installer.

Rules (ARCHITECTURE.md M4):
  - Prefer internal SATA/NVMe disks
  - Disallow USB-attached and eMMC
  - Never target the live installer medium
  - Flag existing OS / partition tables for a wipe warning
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _log(message: str) -> None:
    """Installer-journal breadcrumbs (grep 'preserve unavailable' later)."""
    print(f"lemonseed-disks: {message}", file=sys.stderr, flush=True)

SYS_BLOCK = Path("/sys/block")
LVM_PARTTYPE = "e6d6d379-f507-44c2-a33c-2081b433ad87"
STORAGE_PARTLABEL = "lemonseed-user-data"
STORAGE_TAG = "lemonseed.storage=v1"
VG_NAME = "appliance"
LV_NAME = "user-data"
STORAGE_IDENTITY = ".lemonseed-storage.json"

# --- Encryption preflight (M8 P7, ENCRYPTED-USER-DATA.md §4.1) --------------
# TPM is required for encryption, not for the install: a usable TPM 2.0 means
# the checkbox is offered ticked by default, and its absence just degrades the
# offer. A trial seal is proven by opening the kernel's TPM resource manager —
# the cheapest probe that proves /dev/tpmrm0 actually works, not just exists.
TPM_SYSFS = Path("/sys/class/tpm/tpm0")
TPM_RM = Path("/dev/tpmrm0")
ENCRYPT_WARNING = (
    "This PC has no trusted platform module (TPM), so Lemonseed cannot encrypt "
    "the data storage drive. You can still install in unencrypted mode."
)
# Throwaway mapper for trial unlocks: never the contract name, so a probe can
# never collide with (or be mistaken for) the install's own volume.
LUKS_LABEL = "lemonseed-user-data"
TRIAL_MAPPER = "lemonseed-trial"


def tpm2_available() -> bool:
    """True when a TPM 2.0 is present AND /dev/tpmrm0 can actually be opened.

    ``/sys/class/tpm/tpm0`` alone is not enough: the resource-manager device is
    what cryptsetup/systemd-cryptenroll talk to, and a BIOS-disabled TPM still
    shows the sysfs node on some firmware. Opening it is the trial seal.
    """
    if not TPM_SYSFS.is_dir() or not TPM_RM.exists():
        return False
    try:
        fd = os.open(TPM_RM, os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return False
    os.close(fd)
    return True


def encryption_offer(tpm: bool) -> dict[str, Any]:
    """The options-page checkbox state that follows from TPM usability.

    Tickable by default when a usable TPM is present (the user may still untick
    it — a VM whose host volume is already encrypted, for instance) and greyed
    out with the exact warning copy otherwise.
    """
    return {
        "available": bool(tpm),
        "enabled": bool(tpm),
        "checked": bool(tpm),
        "warning": "" if tpm else ENCRYPT_WARNING,
    }


def is_luks(part: str) -> bool:
    """True when ``part`` carries a LUKS header (the P7 user-data shape)."""
    try:
        proc = subprocess.run(
            ["cryptsetup", "isLuks", part], capture_output=True, check=False
        )
    except OSError:
        return False
    return proc.returncode == 0


def _close_mapper(name: str) -> None:
    subprocess.run(["cryptsetup", "close", name], capture_output=True, check=False)


def luks_label(part: str) -> str:
    """The LUKS2 header label, readable without any key (luksDump). Empty when
    absent or unreadable — the installer stamps it at format time so a locked
    volume can be positively identified as Lemonseed's."""
    out = _run_text(["cryptsetup", "luksDump", part])
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith("label:"):
            return stripped.split(":", 1)[1].strip().lower()
    return ""


def luks_token_unlock(part: str) -> bool:
    """Trial-unlock ``part`` by its TPM token against a throwaway mapper.

    Always closes again: this answers "does the seal work?", it does not hold
    the volume. A failed trial (TPM absent, replaced, erased, PCR drift) is
    what sends the options page after the Hardware password (§4.3).
    """
    try:
        opened = _luks_token_open(part)
    except OSError:
        return False
    _close_mapper(TRIAL_MAPPER)
    return opened


def _luks_token_open(part: str) -> bool:
    """Open ``part`` via its TPM token and LEAVE it open (caller closes).

    The PV inside a LUKS container only exists while a mapper is up, so the
    preserve inspection needs the container open across vgchange/lvs/mount;
    closing on return is what made BM round-5 read a healthy volume as
    "VG appliance has no logical volume user-data".
    """
    try:
        proc = subprocess.run(
            ["cryptsetup", "open", "--token-only", part, TRIAL_MAPPER],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    if proc.returncode != 0:
        _close_mapper(TRIAL_MAPPER)
        return False
    return True


def luks_password_unlock(part: str, password: str) -> bool:
    """Trial-unlock ``part`` with a candidate Hardware password; always closes."""
    try:
        proc = subprocess.run(
            ["cryptsetup", "open", "--key-file=-", part, TRIAL_MAPPER],
            input=password,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    if proc.returncode != 0:
        _close_mapper(TRIAL_MAPPER)
        return False
    return True


def luks_preserved_identity(part: str, password: str) -> dict[str, Any] | None:
    """Trial-unlock ``part`` with the Hardware password and read the storage
    identity off its btrfs LV (§4.3). The content check behind the preserve
    offer: an empty LUKS2 container — say, from a failed previous install —
    opens with a perfectly good password yet preserves nothing. Always closes
    everything again; None means "cannot preserve", for any reason."""
    try:
        proc = subprocess.run(
            ["cryptsetup", "open", "--key-file=-", part, TRIAL_MAPPER],
            input=password,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        _close_mapper(TRIAL_MAPPER)
        return None
    try:
        subprocess.run(["vgchange", "-ay", VG_NAME], check=False, capture_output=True)
        lv_path = _run_text(["lvs", "--noheadings", "-o", "lv_path", f"{VG_NAME}/{LV_NAME}"])
        if not lv_path:
            return None
        with tempfile.TemporaryDirectory(prefix="lemonseed-inspect-") as mountpoint:
            mounted = subprocess.run(
                ["mount", "-t", "btrfs", "-o", "ro,subvolid=5", lv_path, mountpoint],
                check=False,
                capture_output=True,
            ).returncode == 0
            if not mounted:
                return None
            try:
                identity = json.loads(
                    (Path(mountpoint) / STORAGE_IDENTITY).read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                return None
            finally:
                subprocess.run(["umount", mountpoint], check=False, capture_output=True)
        if identity.get("format") == "lemonseed-storage-v1" and identity.get("vg") == VG_NAME:
            return identity
        return None
    finally:
        subprocess.run(["vgchange", "-an", VG_NAME], check=False, capture_output=True)
        _close_mapper(TRIAL_MAPPER)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _lsblk_json() -> dict[str, Any]:
    out = subprocess.check_output(
        [
            "lsblk",
            "-J",
            "-b",
            "-o",
            "NAME,PATH,SIZE,TYPE,TRAN,RM,HOTPLUG,MODEL,SERIAL,VENDOR,FSTYPE,LABEL,PARTLABEL,PARTTYPE,MOUNTPOINT,PKNAME",
        ],
        text=True,
    )
    return json.loads(out)


def _is_emmc(name: str, tran: str) -> bool:
    # mmcblk* without boot partitions; TRAN may be "mmc"
    if name.startswith("mmcblk") and "boot" not in name:
        return True
    return tran.lower() == "mmc"


def _is_usb(tran: str, device: Path) -> bool:
    if tran.lower() == "usb":
        return True
    # Walk device symlink for a usb component (covers odd stacks).
    try:
        resolved = (device / "device").resolve()
        return "usb" in resolved.parts
    except OSError:
        return False


def _disk_kind(name: str, tran: str, sysdev: Path) -> str:
    """Rough human type for the picker: one of SSD / HDD / eMMC / USB.

    Only used for labelling — eligibility is decided by the separate
    _is_usb/_is_emmc checks above.
    """
    if _is_emmc(name, tran):
        return "eMMC"
    if _is_usb(tran, sysdev):
        return "USB"
    rotational = sysdev / "queue" / "rotational"
    try:
        return "HDD" if rotational.read_text().strip() == "1" else "SSD"
    except OSError:
        # No queue file (rare): NVMe devices are always SSDs, everything
        # else gets the honest fallback.
        return "SSD" if name.startswith("nvme") else "HDD"


def _installer_backing_devices() -> set[str]:
    """Block devices hosting the live ISO / rootfs (must not be wiped)."""
    banned: set[str] = set()
    for mount in ("/", "/iso", "/dev/.iso"):
        try:
            st = os.stat(mount)
        except OSError:
            continue
        # Major/minor → find matching /sys/dev/block
        maj, min_ = os.major(st.st_dev), os.minor(st.st_dev)
        link = Path(f"/sys/dev/block/{maj}:{min_}")
        if not link.exists():
            continue
        try:
            target = link.resolve()
        except OSError:
            continue
        # .../block/sda/sda1 or .../block/sda
        parts = target.parts
        if "block" in parts:
            i = parts.index("block")
            if i + 1 < len(parts):
                banned.add(parts[i + 1])
    # Also findiso / overlay conventions
    for line in _read(Path("/proc/mounts")).splitlines():
        src = line.split()[0] if line else ""
        if src.startswith("/dev/"):
            base = src.rsplit("/", 1)[-1]
            # strip partition suffix loosely
            for prefix in (base, base.rstrip("0123456789"), base.split("p")[0]):
                if (SYS_BLOCK / prefix).exists():
                    banned.add(prefix)
    return banned


def _child_hints(node: dict[str, Any]) -> dict[str, Any]:
    """Summarize partitions for wipe-warning UI."""
    labels: list[str] = []
    fstypes: list[str] = []
    partlabels: list[str] = []
    has_esp = False
    has_rootish = False
    existing_os = False

    def walk(n: dict[str, Any]) -> None:
        nonlocal has_esp, has_rootish, existing_os
        for key, bucket in (
            ("label", labels),
            ("fstype", fstypes),
            ("partlabel", partlabels),
        ):
            val = (n.get(key) or "").strip()
            if val and val not in bucket:
                bucket.append(val)

        pt = (n.get("parttype") or "").lower()
        pl = (n.get("partlabel") or "").lower()
        fs = (n.get("fstype") or "").lower()
        label = (n.get("label") or "").lower()

        if pt.startswith("c12a7328") or pl in ("esp", "efi") or fs == "vfat" and "efi" in pl:
            has_esp = True
        if pl.startswith("root") or fs in ("ext4", "btrfs", "xfs", "squashfs") or label in (
            "root",
            "nixos",
            "ubuntu",
            "fedora",
            "arch",
        ):
            has_rootish = True
        if fs in ("ext4", "btrfs", "xfs", "ntfs", "lvm2_member") or has_esp:
            existing_os = True

        for ch in n.get("children") or []:
            walk(ch)

    walk(node)
    if has_esp and has_rootish:
        existing_os = True

    return {
        "labels": labels,
        "fstypes": fstypes,
        "partlabels": partlabels,
        "has_esp": has_esp,
        "existing_os": existing_os,
        "has_partition_table": bool(node.get("children")),
    }


def _walk_partitions(node: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def walk(current: dict[str, Any]) -> None:
        if current.get("type") == "part":
            found.append(current)
        for child in current.get("children") or []:
            walk(child)

    walk(node)
    return found


def _run_text(args: list[str]) -> str:
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _preservable_user_data(
    node: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Return (privacy-safe summary | None, why-it-was-not-offered).

    A bare LVM PV or generic label must never expose the preserve switch.
    The reason string is what makes a greyed-out radio diagnosable from the
    installer logs — every rejection path names the check that failed.
    """
    found_partlabel = False
    for part in _walk_partitions(node):
        part_path = part.get("path") or ""
        part_label = (part.get("partlabel") or "").strip()
        part_type = (part.get("parttype") or "").lower()
        if not part_path or part_label != STORAGE_PARTLABEL:
            continue
        found_partlabel = True
        if not part_type.startswith(LVM_PARTTYPE):
            return None, (
                f"{STORAGE_PARTLABEL} partition {part_path} has partition type "
                f"'{part.get('parttype')}', expected LVM {LVM_PARTTYPE}"
            )

        size = int(part.get("size") or 0)
        # P7: the PV may now live inside a LUKS2 container (§4.3). Preserve
        # stays possible when the TPM token unlocks it; when it does not, the
        # summary still offers preserve — the options page collects the
        # Hardware password and the install validates it before touching the
        # disk — but the identity below could not be re-verified unlocked.
        # A locked volume is only positively identified as Lemonseed's by the
        # LUKS2 label the installer stamps at format time; anything else (an
        # empty container from a failed install, a foreign volume) leaves
        # preserve greyed out — we could not examine the contents to know a
        # Lemonseed install is even there.
        luks = is_luks(part_path)
        mapper_open = False
        if luks:
            if luks_token_unlock(part_path):
                # BM round-5 finding: the PV lives INSIDE the container, so it
                # only exists while a mapper is open. The trial-unlock closes
                # it; to inspect we must actually unlock and STAY unlocked —
                # the finally below deactivates the VG and closes the mapper.
                if not _luks_token_open(part_path):
                    return None, f"{part_path} TPM token worked but re-open failed"
                mapper_open = True
            else:
                label = luks_label(part_path)
                if label != LUKS_LABEL:
                    return None, (
                        f"{part_path} is a locked LUKS2 container labelled "
                        f"'{label or '(none)'}', expected '{LUKS_LABEL}'"
                    )
                return {
                    "storage_uuid": None,
                    "size_bytes": size,
                    "luks": True,
                    "locked": True,
                }, ""
        else:
            pv = _run_text(
                ["pvs", "--noheadings", "--separator=|", "-o", "pv_name,vg_name,vg_tags", part_path]
            )
            fields = [field.strip() for field in pv.split("|")]
            if len(fields) != 3 or Path(fields[0]).resolve() != Path(part_path).resolve():
                return None, f"{part_path} is not an LVM physical volume"
            if fields[1] != VG_NAME or STORAGE_TAG not in fields[2].split(","):
                return None, (
                    f"{part_path} PV belongs to VG '{fields[1]}' with tags "
                    f"'{fields[2]}', expected VG '{VG_NAME}' tagged '{STORAGE_TAG}'"
                )

        # Activating the verified target briefly lets us validate the LV,
        # filesystem and top-level btrfs identity. Always deactivate again.
        subprocess.run(["vgchange", "-ay", VG_NAME], check=False, capture_output=True)
        try:
            lv_path = _run_text(["lvs", "--noheadings", "-o", "lv_path", f"{VG_NAME}/{LV_NAME}"])
            if not lv_path:
                return None, f"VG {VG_NAME} has no logical volume {LV_NAME}"
            label = _run_text(["blkid", "-o", "value", "-s", "LABEL", lv_path])
            if label != STORAGE_PARTLABEL:
                return None, (
                    f"{lv_path} filesystem label is '{label}', expected '{STORAGE_PARTLABEL}'"
                )
            with tempfile.TemporaryDirectory(prefix="lemonseed-inspect-") as mountpoint:
                mounted = subprocess.run(
                    ["mount", "-t", "btrfs", "-o", "ro,subvolid=5", lv_path, mountpoint],
                    check=False,
                    capture_output=True,
                ).returncode == 0
                if not mounted:
                    return None, f"{lv_path} could not be mounted read-only for inspection"
                try:
                    root = Path(mountpoint)
                    if not (root / "@etc").is_dir() or not (root / "@var").is_dir():
                        return None, (
                            f"{lv_path} has no @etc/@var subvolumes — not a Lemonseed volume"
                        )
                    identity_path = root / STORAGE_IDENTITY
                    try:
                        identity = json.loads(identity_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        return None, f"{identity_path} is missing or unreadable"
                finally:
                    subprocess.run(["umount", mountpoint], check=False, capture_output=True)

            if (
                identity.get("format") == "lemonseed-storage-v1"
                and identity.get("vg") == VG_NAME
                and identity.get("lv") == LV_NAME
            ):
                return {
                    "storage_uuid": identity.get("storage_uuid"),
                    "size_bytes": size,
                    "luks": luks,
                    "locked": False,
                }, ""
            return None, (
                f"{identity_path} carries format='{identity.get('format')}', "
                "not a recognized Lemonseed storage identity"
            )
        finally:
            subprocess.run(["vgchange", "-an", VG_NAME], check=False, capture_output=True)
            if luks and mapper_open:
                _close_mapper(TRIAL_MAPPER)
    if found_partlabel:
        return None, (
            f"a {STORAGE_PARTLABEL} partition exists but did not pass verification "
            "(see earlier reason)"
        )
    return None, f"no partition labelled {STORAGE_PARTLABEL} on this disk"


def list_candidate_disks() -> list[dict[str, Any]]:
    banned = _installer_backing_devices()
    data = _lsblk_json()
    disks: list[dict[str, Any]] = []

    for node in data.get("blockdevices") or []:
        if (node.get("type") or "") != "disk":
            continue
        name = node.get("name") or ""
        path = node.get("path") or f"/dev/{name}"
        tran = (node.get("tran") or "").strip()
        rm = bool(node.get("rm"))
        size = int(node.get("size") or 0)
        sysdev = SYS_BLOCK / name

        reasons: list[str] = []
        eligible = True

        if name in banned or any(name.startswith(b) for b in banned):
            eligible = False
            reasons.append("installer-medium")
        if _is_usb(tran, sysdev) or rm:
            eligible = False
            reasons.append("usb-or-removable")
        if _is_emmc(name, tran):
            eligible = False
            reasons.append("emmc")
        if size < 20 * 1024**3:
            # Soft floor: ESP + 2×4G roots + userdata + one catalog model.
            eligible = False
            reasons.append("too-small")

        hints = _child_hints(node)
        preserved, preserve_reason = (
            _preservable_user_data(node) if eligible else (None, "disk is ineligible")
        )
        if not preserved and eligible:
            _log(f"{name}: preserve unavailable — {preserve_reason}")
        disks.append(
            {
                "name": name,
                "path": path,
                "size_bytes": size,
                "model": (node.get("model") or "").strip() or None,
                "serial": (node.get("serial") or "").strip() or None,
                "kind": _disk_kind(name, tran, sysdev),
                "tran": tran or None,
                "eligible": eligible,
                "ineligible_reasons": reasons,
                "wipe_warning": hints["existing_os"] or hints["has_partition_table"],
                "existing_os": hints["existing_os"],
                "partition_summary": hints,
                "preservable_user_data": preserved,
                "preserve_unavailable_reason": preserve_reason if not preserved else None,
            }
        )

    disks.sort(key=lambda d: (not d["eligible"], -d["size_bytes"], d["name"]))
    return disks


def pick_default(disks: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    disks = disks if disks is not None else list_candidate_disks()
    for d in disks:
        if d["eligible"]:
            return d
    return None


def main() -> None:
    disks = list_candidate_disks()
    payload = {
        "disks": disks,
        "default": pick_default(disks),
    }
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
