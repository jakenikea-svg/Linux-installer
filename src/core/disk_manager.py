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
import json
import os
import re
import shutil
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
        system disk and its Windows index is positively known."""
        return not self.is_system and self.index is not None


class DiskDetector:
    """Detects disk devices on Windows (WMI) with a psutil fallback."""

    def detect_all(self) -> list[DiskDevice]:
        if sys.platform == "win32":
            try:
                return self._detect_windows()
            except Exception:
                return self._detect_psutil()
        return self._detect_lsblk()

    @staticmethod
    def selectable(devices: list[DiskDevice]) -> list[DiskDevice]:
        return [d for d in devices if d.is_selectable]

    @staticmethod
    def _mark_system_disks(devices: list[DiskDevice], system_index: int | None) -> None:
        if system_index is None:
            return
        for device in devices:
            if device.index == system_index:
                device.is_system = True

    # -- Windows (WMI) -------------------------------------------------------

    @staticmethod
    def _system_disk_index(wmi_conn) -> int | None:
        """Disk index hosting the boot partition, if identifiable."""
        try:
            for partition in wmi_conn.Win32_DiskPartition():
                if partition.BootPartition in (True, "True", "true", 1):
                    return int(partition.DiskIndex)
        except Exception:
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
        except Exception:
            return []

    # -- Linux: lsblk (real disks, system disk marked) --------------------------

    def _detect_lsblk(self) -> list[DiskDevice]:
        """Detect physical disks via lsblk on Linux.

        Index stays None (Linux partitioning is unsupported by the engine,
        which refuses unknown indexes), but model/serial/transport are real
        and the disk hosting / or /boot is flagged is_system so dev runs
        can never mistake it for a removable target.
        """
        lsblk = shutil.which("lsblk")
        if not lsblk:
            return self._detect_psutil()
        try:
            result = subprocess.run(
                [lsblk, "-J", "-b", "-o",
                 "NAME,TYPE,SIZE,MODEL,SERIAL,TRAN,RM,FSTYPE,MOUNTPOINTS"],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr or "lsblk failed")
            payload = json.loads(result.stdout)
        except Exception:
            return self._detect_psutil()

        devices = []
        for dev in payload.get("blockdevices", []):
            if dev.get("type") != "disk":
                continue
            children = dev.get("children") or []
            mounts = [
                mp for child in children
                for mp in (child.get("mountpoints") or []) if mp
            ]
            is_system = any(mp == "/" or mp.startswith("/boot") for mp in mounts)
            tran = (dev.get("tran") or "").lower()
            try:
                size = int(dev.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            if tran == "usb":
                media_type = "USB HDD" if size >= 256 * 1024**3 else "USB Flash"
            elif tran == "mmc":
                media_type = "SD Card"
            elif tran in ("nvme", "sata", "ata", "scsi"):
                media_type = "Internal"
            else:
                media_type = "External"
            first_child = children[0] if children else {}
            first_mount = (first_child.get("mountpoints") or [None])[0]
            devices.append(DiskDevice(
                index=None,
                device_id=f"/dev/{dev.get('name', '')}",
                drive_letter=first_mount or "",
                label=os.path.basename(first_mount) if first_mount else "",
                size_bytes=size,
                model=(dev.get("model") or "").strip(),
                vendor="",
                media_type=media_type,
                bus_type=tran.upper() or "Unknown",
                filesystem=first_child.get("fstype") or dev.get("fstype") or "",
                partition_style="",
                is_removable=tran == "usb" or bool(dev.get("rm")),
                is_system=is_system,
                serial=(dev.get("serial") or "").strip(),
            ))
        return devices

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
    # GPT partition-type GUIDs: Linux filesystem data; EFI System Partition.
    LINUX_FS_GUID = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
    ESP_GUID = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"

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
    def create_diskpart_script_dualboot(
        disk_index: int, windows_partition: int, linux_mb: int
    ) -> str:
        """Same-disk dual-boot layout: shrink the Windows partition by
        ``linux_mb`` and create a raw Linux partition in the freed space.
        Never cleans or converts the disk — Windows keeps booting."""
        return f"""select disk {disk_index}
select partition {windows_partition}
shrink desired={linux_mb}
create partition primary size={linux_mb}
set id={DiskFormatter.LINUX_FS_GUID}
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
                callback("Partitioning complete." if success else f"Partitioning failed: {output[:200]}")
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
    def _letters_by_partition(wmi_conn, disk_index: int) -> dict[int, str]:
        """Map 0-based WMI partition numbers to drive letters for one disk."""
        wanted = {}
        for partition in wmi_conn.Win32_DiskPartition():
            if partition.DiskIndex == disk_index:
                wanted[partition.DeviceID] = DiskDetector._partition_number(partition.DeviceID)
        found = {}
        for logical in wmi_conn.Win32_LogicalDiskToPartition():
            match = re.search(r'DeviceID="([^"]+)"', str(logical.Antecedent))
            if not match or match.group(1) not in wanted:
                continue
            letter_match = re.search(r'DeviceID="([A-Za-z]:)"', str(logical.Dependent))
            if letter_match:
                found[wanted[match.group(1)]] = letter_match.group(1)
        return found

    @staticmethod
    def get_windows_os_partition(disk_index: int) -> tuple[int, int] | None:
        """(1-based diskpart partition number, size_bytes) of the partition
        hosting the running Windows OS, or None when not identifiable."""
        if sys.platform != "win32":
            return None
        try:
            import wmi

            for partition in wmi.WMI().Win32_DiskPartition():
                if partition.DiskIndex != disk_index:
                    continue
                if partition.BootPartition in (True, "True", "true", 1):
                    number = DiskDetector._partition_number(partition.DeviceID) + 1
                    return number, int(partition.Size or 0)
        except Exception:
            return None
        return None

    @staticmethod
    def get_esp_letter(disk_index: int) -> str | None:
        """Drive letter of the disk's EFI System Partition (GPT), assigning
        one via diskpart when the ESP has none. None when no ESP is found."""
        if sys.platform != "win32":
            return None
        try:
            import wmi

            conn = wmi.WMI()
            esp_number = None
            for partition in conn.Win32_DiskPartition():
                if partition.DiskIndex != disk_index:
                    continue
                ptype = str(getattr(partition, "Type", "") or "")
                if "EFI" in ptype.upper():
                    esp_number = DiskDetector._partition_number(partition.DeviceID)
                    break
            if esp_number is None:
                return None
            letter = DiskFormatter._letters_by_partition(conn, disk_index).get(esp_number)
            if letter:
                return letter
            script = (
                f"select disk {disk_index}\n"
                f"select partition {esp_number + 1}\n"
                "assign\nexit\n"
            )
            DiskFormatter.run_diskpart(script)
            return DiskFormatter._letters_by_partition(conn, disk_index).get(esp_number)
        except Exception:
            return None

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
        except Exception:
            return None
        return None

    # -- privileges ------------------------------------------------------------

    @staticmethod
    def is_admin() -> bool:
        try:
            if sys.platform == "win32":
                return ctypes.windll.shell32.IsUserAnAdmin() != 0
            return os.geteuid() == 0
        except Exception:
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
        except Exception:
            return False
