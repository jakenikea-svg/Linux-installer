"""
Disk & media detection plus diskpart partitioning.

Safety invariants enforced here:
  * The disk that hosts the running system's boot partition is flagged
    ``is_system`` and must never be offered as an install target.
  * A disk index is only ever reported when it is positively known
    (``None`` otherwise) — the installer refuses to partition a disk whose
    index is unknown instead of guessing Disk 0.
  * Partition scripts never format the Linux root as NTFS and never assign
    a hardcoded drive letter.
"""

import ctypes
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass

import psutil


@dataclass
class DiskDevice:
    """Represents any writable disk device."""

    index: int | None          # Windows disk index, None when unknown
    device_id: str                # \\.\PhysicalDriveN or partition device
    drive_letter: str             # e.g. "E:" (first partition)
    label: str                    # Volume label
    size_bytes: int               # Total size in bytes
    model: str                    # Drive model
    vendor: str                   # Manufacturer
    media_type: str               # "USB Flash", "USB HDD", "SD Card", ...
    bus_type: str                 # USB, SD, SATA, NVMe
    filesystem: str               # Current filesystem
    partition_style: str          # "GPT" or "MBR"
    is_removable: bool            # Removable media flag
    is_system: bool = False       # Hosts the running OS — never a target
    serial: str = ""
    # Windows only: the system disk could not be positively identified, so
    # this device is locked fail-closed (see DiskDetector._mark_system_disks).
    system_detection_unknown: bool = False

    @property
    def size_gb(self) -> float:
        return self.size_bytes / (1024**3)

    @property
    def display_name(self) -> str:
        size_str = f"{self.size_gb:.1f} GB"
        label_part = f" ({self.label})" if self.label else ""
        model_part = f" - {self.model}" if self.model else ""
        type_icon = {"USB Flash": "[USB]", "USB HDD": "[Ext HDD]",
                     "SD Card": "[SD]", "External HDD": "[Ext HDD]",
                     "Internal": "[HDD]"}.get(self.media_type, "[Disk]")
        return f"{type_icon} {self.drive_letter}{label_part} [{size_str}]{model_part}"

    @property
    def is_selectable(self) -> bool:
        """A disk may be offered as an install target only if it is not the
        system disk, system-disk detection succeeded, and its Windows index
        is positively known."""
        return (
            not self.is_system
            and not self.system_detection_unknown
            and self.index is not None
        )


class DiskDetector:
    """Detects disk devices on Windows (WMI) with a psutil fallback."""

    def detect_all(self) -> list[DiskDevice]:
        if sys.platform == "win32":
            try:
                return self._detect_windows()
            except Exception:  # noqa: BLE001 - fallback is safe (unknown indices are never selectable)
                return self._detect_psutil()
        return self._detect_psutil()

    @staticmethod
    def selectable(devices: list[DiskDevice]) -> list[DiskDevice]:
        return [d for d in devices if d.is_selectable]

    @staticmethod
    def serial_identity(serial: str | None) -> str:
        """Return a canonical usable serial, or empty for common placeholders.

        WMI/USB bridges vary punctuation and spacing for placeholder strings,
        so compare an alphanumeric-only form. This is a documented denylist,
        not a complete way to prove that any reported serial is genuine.
        """
        value = str(serial or "").replace(chr(0), "").strip().upper()
        canonical = "".join(char for char in value if char.isalnum())
        placeholders = {
            "", "UNKNOWN", "NA", "NONE", "NULL", "DEFAULT", "DEFAULTSTRING",
            "NOTAVAILABLE", "NOTSPECIFIED", "UNSPECIFIED", "SYSTEMSERIAL",
            "SYSTEMSERIALNUMBER", "TOBEFILLEDBYOEM", "TOBEFILLED", "OEM",
        }
        if canonical in placeholders or set(canonical) <= {"0"}:
            return ""
        return canonical

    @staticmethod
    def rematch(
        devices: list[DiskDevice], target: DiskDevice, *, require_serial: bool = False,
    ) -> DiskDevice | None:
        """Find the currently-present device corresponding to ``target``.

        Matches by serial when known (disk indices can be reassigned when
        drives are swapped), otherwise by index + model + size unless a caller
        explicitly requires a stable serial. Returns None when the previously
        selected drive cannot be uniquely re-identified.
        """
        serial = DiskDetector.serial_identity(target.serial)
        if require_serial and not serial:
            return None
        if serial:
            # USB bridges and some devices expose cloned/placeholder serials.
            # Never pick the first match: with duplicates that could silently
            # redirect an install to a different disk after re-enumeration.
            matches = [
                device for device in devices
                if DiskDetector.serial_identity(device.serial) == serial
            ]
            return matches[0] if len(matches) == 1 else None

        for device in devices:
            if (
                device.index is not None
                and device.index == target.index
                and device.model == target.model
                and device.size_bytes == target.size_bytes
            ):
                return device
        return None

    @staticmethod
    def _mark_system_disks(
        devices: list[DiskDevice], system_index: int | None, *, unknown_is_locked: bool = False
    ) -> None:
        if system_index is None:
            if unknown_is_locked:
                # Fail closed: without a positively identified system disk
                # we cannot prove any of these is safe to erase.
                for device in devices:
                    device.system_detection_unknown = True
            return
        for device in devices:
            if device.index == system_index:
                device.is_system = True

    # -- Windows (WMI) -------------------------------------------------------

    @staticmethod
    def _system_disk_index(wmi_conn, system_drive: str | None = None) -> int | None:
        """Disk index hosting the running Windows, if identifiable.

        ``BootPartition`` alone is not enough: it is the MBR "active"
        concept and is unreliable/absent on GPT. We therefore also accept
        (a) a GPT EFI-system partition (Type ``GPT: System`` or the
        `PARTITION_SYSTEM_GUID`), and (b) the partition that hosts the
        ``SystemDrive`` volume (``Win32_LogicalDiskToPartition``).
        Returns None only when nothing could be positively identified.
        """
        partitions = []
        esp_index: int | None = None
        try:
            partitions = list(wmi_conn.Win32_DiskPartition())
            for partition in partitions:
                boot_flag = partition.BootPartition in (True, "True", "true", 1)
                ptype = str(getattr(partition, "Type", "") or "")
                pguid = str(getattr(partition, "PartitionType", "") or "").upper()
                is_esp = (
                    "GPT: SYSTEM" in ptype.upper()
                    or "C12A7328-F81F-11DC-BA4B-00A0C93EC93B" in pguid
                )
                if is_esp and esp_index is None:
                    esp_index = int(partition.DiskIndex)
                if boot_flag:
                    return int(partition.DiskIndex)
        except Exception:  # noqa: BLE001 - fall through to other signals / unknown
            partitions = partitions or []
        if esp_index is not None:
            return esp_index
        # Association via the system drive letter (e.g. "C:").
        try:
            drive = (system_drive or os.environ.get("SystemDrive") or "C:").upper()
            if not drive.endswith(":"):
                drive += ":"
            index_by_id = {}
            for partition in partitions:
                try:
                    index_by_id[partition.DeviceID] = int(partition.DiskIndex)
                except Exception:  # noqa: BLE001
                    continue
            for logical in wmi_conn.Win32_LogicalDiskToPartition():
                dep = str(getattr(logical, "Dependent", "") or "")
                match = re.search(r'DeviceID="([A-Za-z]:)"', dep)
                if not match or match.group(1).upper() != drive:
                    continue
                ant = re.search(r'DeviceID="([^"]+)"', str(getattr(logical, "Antecedent", "") or ""))
                if ant and ant.group(1) in index_by_id:
                    return index_by_id[ant.group(1)]
        except Exception:  # noqa: BLE001 - unknown stays unknown (fail closed upstream)
            return None
        return None

    def _detect_windows(self) -> list[DiskDevice]:
        import wmi

        c = wmi.WMI()
        devices = []
        for disk in c.Win32_DiskDrive():
            index = int(disk.Index) if disk.Index is not None else None
            model = (disk.Model or "").strip()
            pnp = disk.PNPDeviceID or ""

            media_type = self._classify_media(disk)
            bus_type = disk.InterfaceType or "Unknown"
            is_removable = bool(disk.MediaType and "removable" in disk.MediaType.lower())
            if "USB" in pnp.upper():
                bus_type, is_removable = "USB", True
            if "SD" in pnp.upper():
                bus_type, is_removable = "SD", True

            drive_letters = self._get_drive_letters(c, index) if index is not None else []
            drive_letter = drive_letters[0] if drive_letters else ""

            fs, label = "", ""
            if drive_letter:
                for vol in c.Win32_LogicalDisk(DeviceID=drive_letter):
                    fs = vol.FileSystem or ""
                    label = vol.VolumeName or ""
                    break

            devices.append(DiskDevice(
                index=index,
                device_id=disk.DeviceID or "",
                drive_letter=drive_letter,
                label=label,
                size_bytes=int(disk.Size) if disk.Size else 0,
                model=model,
                vendor=(disk.Manufacturer or "").strip(),
                media_type=media_type,
                bus_type=bus_type,
                filesystem=fs,
                partition_style="GPT" if "GPT" in (disk.PartitionStyle or "") else "MBR",
                is_removable=is_removable,
                serial=(disk.SerialNumber or "").strip(),
            ))

        self._mark_system_disks(devices, self._system_disk_index(c))
        return devices

    def _classify_media(self, disk) -> str:
        model_lower = (disk.Model or "").lower()
        pnp = (disk.PNPDeviceID or "").upper()
        media = (disk.MediaType or "").lower()
        interface = (disk.InterfaceType or "").upper()
        size_gb = (int(disk.Size) if disk.Size else 0) / (1024**3)

        if "SD" in pnp or "MMC" in pnp:
            return "SD Card"
        if "USB" in pnp:
            return "USB HDD" if size_gb >= 256 else "USB Flash"
        if "removable" in media:
            return "USB Flash"
        if interface == "USB":
            return "USB HDD"
        if "EXTERNAL" in model_lower or "EXPANSION" in model_lower or "ELEMENTS" in model_lower:
            return "External HDD"
        return "Internal"

    @staticmethod
    def _partition_number(device_id: str) -> int:
        match = re.search(r"Partition #(\d+)", device_id or "")
        return int(match.group(1)) if match else 0

    def _get_drive_letters(self, wmi_conn, disk_index: int) -> list[str]:
        """Map one disk's partitions to drive letters, in partition order."""
        try:
            wanted = {}
            for partition in wmi_conn.Win32_DiskPartition():
                if partition.DiskIndex == disk_index:
                    wanted[partition.DeviceID] = self._partition_number(partition.DeviceID)

            found = {}
            for logical in wmi_conn.Win32_LogicalDiskToPartition():
                match = re.search(r'DeviceID="([^"]+)"', str(logical.Antecedent))
                if not match or match.group(1) not in wanted:
                    continue
                letter_match = re.search(r'DeviceID="([A-Za-z]:)"', str(logical.Dependent))
                if letter_match:
                    found[wanted[match.group(1)]] = letter_match.group(1)
            return [found[k] for k in sorted(found)]
        except Exception:  # noqa: BLE001 - best-effort WMI mapping; caller treats [] as failure
            return []

    # -- fallback (dev/Linux): partitions, unknown disk index ----------------

    def _detect_psutil(self) -> list[DiskDevice]:
        """Best-effort partition listing. Index is always None here: without
        WMI we cannot know which physical disk a partition belongs to, and
        the installer must refuse unknown targets rather than guess."""
        devices = []
        for partition in psutil.disk_partitions(all=True):
            try:
                usage = psutil.disk_usage(partition.mountpoint)
            except (PermissionError, FileNotFoundError, OSError):
                continue
            devices.append(DiskDevice(
                index=None,
                device_id=partition.device,
                drive_letter=partition.mountpoint.rstrip("\\"),
                label="",
                size_bytes=usage.total,
                model="Disk",
                vendor="",
                media_type="External",
                bus_type="Unknown",
                filesystem=partition.fstype,
                partition_style="MBR",
                is_removable=True,
            ))
        return devices

    # Backwards-compatible private aliases
    _detect_fallback = _detect_psutil
    _detect_linux = _detect_psutil


class DiskFormatter:
    """
    Partitions a target disk for Linux installation via diskpart.

    Layouts (root is left raw/unformatted — the ext4 image is written to it
    later; Windows cannot format ext4 and must not touch the root with NTFS):

    UEFI (GPT):   EFI FAT32 | root (raw)
    BIOS (MBR):   boot FAT32 (active) | root (raw)
    Hybrid (GPT): EFI FAT32 | BIOS-boot 16MB | root (raw)
    """

    EFI_LABEL = "EFI"
    BOOT_LABEL = "BOOT"
    BIOS_BOOT_GUID = "21686148-6449-6E6F-744E-656564454649"

    @staticmethod
    def create_diskpart_script_uefi(disk_index: int, efi_mb: int = 512) -> str:
        return f"""select disk {disk_index}
clean
convert gpt
create partition efi size={efi_mb}
format fs=fat32 quick label="{DiskFormatter.EFI_LABEL}"
assign
create partition primary
assign
exit
"""

    @staticmethod
    def create_diskpart_script_bios(disk_index: int, boot_mb: int = 512) -> str:
        return f"""select disk {disk_index}
clean
convert mbr
create partition primary size={boot_mb}
format fs=fat32 quick label="{DiskFormatter.BOOT_LABEL}"
active
assign
create partition primary
assign
exit
"""

    @staticmethod
    def create_diskpart_script_hybrid(disk_index: int, efi_mb: int = 512, bios_boot_mb: int = 16) -> str:
        return f"""select disk {disk_index}
clean
convert gpt
create partition efi size={efi_mb}
format fs=fat32 quick label="{DiskFormatter.EFI_LABEL}"
assign
create partition primary size={bios_boot_mb}
set id={DiskFormatter.BIOS_BOOT_GUID}
create partition primary
assign
exit
"""

    @staticmethod
    def run_diskpart(script: str, callback: Callable | None = None) -> tuple[bool, str]:
        """Execute a diskpart script (Windows, admin required)."""
        script_path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".txt", prefix="linuxinst_diskpart_",
                delete=False, dir=os.environ.get("TEMP", "/tmp"),
            ) as handle:
                handle.write(script)
                script_path = handle.name

            if callback:
                callback("Partitioning disk...")
            result = subprocess.run(
                ["diskpart", "/s", script_path],
                capture_output=True, text=True, timeout=120,
            )
            success = result.returncode == 0
            output = (result.stdout or "") + (result.stderr or "")
            if callback:
                # Keep the tail: diskpart's banner comes first, its error last.
                callback("Partitioning complete." if success else f"Partitioning failed: {output[-300:]}")
            return success, output
        except subprocess.TimeoutExpired:
            return False, "Diskpart timed out."
        except FileNotFoundError:
            return False, "diskpart not found (partitioning is Windows-only)."
        except Exception as exc:  # noqa: BLE001 - surfaced to the user as text
            return False, str(exc)
        finally:
            if script_path:
                try:
                    os.remove(script_path)
                except OSError:
                    pass

    # -- post-partition identification ----------------------------------------

    @staticmethod
    def format_fat_serial(serial: int) -> str:
        """Format a FAT volume serial the way fstab expects: XXXX-XXXX."""
        return f"{(serial >> 16) & 0xFFFF:04X}-{serial & 0xFFFF:04X}"

    @staticmethod
    def get_volume_serial(letter: str) -> int:
        """Volume serial number for a drive letter (Windows only)."""
        if sys.platform != "win32":
            raise RuntimeError("Volume serials are only available on Windows.")
        serial = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            f"{letter}\\".rstrip("\\") + "\\", None, 0,
            ctypes.byref(serial), None, None, None, 0,
        )
        if not ok:
            raise OSError(f"GetVolumeInformation failed for {letter}")
        return serial.value

    @staticmethod
    def find_partition_letters(disk_index: int) -> list[str]:
        """Drive letters of a disk's partitions, in partition order (WMI)."""
        if sys.platform != "win32":
            raise RuntimeError("Partition lookup is Windows-only.")
        import wmi

        return DiskDetector()._get_drive_letters(wmi.WMI(), disk_index)

    @staticmethod
    def get_partition_offset(disk_index: int, partition_number: int) -> int | None:
        """Byte offset of a partition (1-based number) via WMI, if known."""
        if sys.platform != "win32":
            return None
        try:
            import wmi

            for partition in wmi.WMI().Win32_DiskPartition():
                if partition.DiskIndex != disk_index:
                    continue
                if DiskDetector._partition_number(partition.DeviceID) == partition_number - 1:
                    return int(partition.StartingOffset)
        except Exception:  # noqa: BLE001 - best-effort WMI lookup; caller treats None as unknown
            return None
        return None

    # -- privileges ------------------------------------------------------------

    @staticmethod
    def is_admin() -> bool:
        try:
            if sys.platform == "win32":
                return ctypes.windll.shell32.IsUserAnAdmin() != 0
            return os.geteuid() == 0
        except Exception:  # noqa: BLE001 - privilege probe must never raise into callers
            return False

    @staticmethod
    def relaunch_as_admin() -> bool:
        """Request UAC elevation. Returns True only if actually launched."""
        if sys.platform != "win32":
            return False
        try:
            result = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", sys.executable,
                subprocess.list2cmdline(sys.argv), None, 1,
            )
            return int(result) > 32
        except Exception:  # noqa: BLE001 - elevation is best-effort; caller handles False
            return False
