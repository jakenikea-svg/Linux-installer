import json as _json
import subprocess
from types import SimpleNamespace

from src.core import disk_manager
from src.core.disk_manager import DiskDetector, DiskDevice, DiskFormatter


def make_disk(index=1, is_system=False):
    return DiskDevice(
        index=index,
        device_id=f"\\\\.\\PhysicalDrive{index}" if index is not None else "part-device",
        drive_letter="E:",
        label="",
        size_bytes=32 * 1024**3,
        model="TestDisk",
        vendor="",
        media_type="USB Flash",
        bus_type="USB",
        filesystem="",
        partition_style="MBR",
        is_removable=True,
        is_system=is_system,
    )


# --- diskpart scripts: no NTFS root, no hardcoded letters -------------------

def test_uefi_script_layout():
    script = DiskFormatter.create_diskpart_script_uefi(2, efi_mb=1024)
    assert "select disk 2" in script
    assert "convert gpt" in script
    assert "size=1024" in script
    assert 'format fs=fat32 quick label="EFI"' in script
    assert "ntfs" not in script.lower()
    assert "letter=S" not in script


def test_hybrid_script_has_bios_boot_partition():
    script = DiskFormatter.create_diskpart_script_hybrid(1)
    assert "convert gpt" in script
    assert "21686148-6449-6E6F-744E-656564454649" in script  # BIOS boot GUID
    assert "ntfs" not in script.lower()
    assert "letter=S" not in script


def test_bios_script_layout():
    script = DiskFormatter.create_diskpart_script_bios(3, boot_mb=768)
    assert "convert mbr" in script
    assert "size=768" in script
    assert "active" in script
    assert "ntfs" not in script.lower()


# --- system-disk protection ---------------------------------------------------

def test_mark_system_disks():
    disks = [make_disk(0), make_disk(1)]
    DiskDetector._mark_system_disks(disks, 0)
    assert disks[0].is_system is True
    assert disks[1].is_system is False


def test_selectable_excludes_system_and_unknown_index():
    disks = [make_disk(0, is_system=True), make_disk(None), make_disk(2)]
    assert DiskDetector.selectable(disks) == [disks[2]]


def test_fallback_never_invents_disk_zero(monkeypatch):
    part = SimpleNamespace(device="E:\\", mountpoint="E:\\", fstype="FAT32")
    monkeypatch.setattr(
        disk_manager.psutil,
        "disk_partitions",
        lambda all=True: [part],
    )
    monkeypatch.setattr(
        disk_manager.psutil,
        "disk_usage",
        lambda mp: SimpleNamespace(total=8 * 1024**3),
    )
    devices = DiskDetector()._detect_fallback()
    assert devices
    assert all(d.index is None for d in devices)


# --- drive letter mapping fixed (single pass) --------------------------------

def test_get_drive_letters_maps_only_requested_disk():
    parts = [
        SimpleNamespace(DiskIndex=0, DeviceID="Disk #0, Partition #0"),
        SimpleNamespace(DiskIndex=1, DeviceID="Disk #1, Partition #0"),
    ]
    links = [
        SimpleNamespace(
            Antecedent='Win32_DiskPartition.DeviceID="Disk #0, Partition #0"',
            Dependent='Win32_LogicalDisk.DeviceID="C:"',
        ),
        SimpleNamespace(
            Antecedent='Win32_DiskPartition.DeviceID="Disk #1, Partition #0"',
            Dependent='Win32_LogicalDisk.DeviceID="E:"',
        ),
    ]
    conn = SimpleNamespace(
        Win32_DiskPartition=lambda: parts,
        Win32_LogicalDiskToPartition=lambda: links,
    )
    assert DiskDetector()._get_drive_letters(conn, 1) == ["E:"]


# --- helpers ------------------------------------------------------------------

def test_format_fat_serial():
    assert DiskFormatter.format_fat_serial(0x1A2B3C4D) == "1A2B-3C4D"
    assert DiskFormatter.format_fat_serial(0x0000000A) == "0000-000A"


def test_run_diskpart_no_shell_and_cleans_up(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        seen["path"] = cmd[2]
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(disk_manager.subprocess, "run", fake_run)
    ok, _ = DiskFormatter.run_diskpart("select disk 1\n")
    assert ok is True
    assert seen["kwargs"].get("shell", False) is False
    assert not disk_manager.os.path.exists(seen["path"])


def test_run_diskpart_timeout_cleans_up(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["path"] = cmd[2]
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 1))

    monkeypatch.setattr(disk_manager.subprocess, "run", fake_run)
    ok, msg = DiskFormatter.run_diskpart("select disk 1\n")
    assert ok is False
    assert "timed out" in msg
    assert not disk_manager.os.path.exists(seen["path"])


# --- Linux lsblk detection -----------------------------------------------------


def _lsblk_payload():
    return {
        "blockdevices": [
            {
                "name": "sda", "type": "disk", "size": "256060514304",
                "model": "NVME 970", "serial": "S4EWNF0", "tran": "nvme",
                "fstype": None,
                "children": [
                    {"name": "sda1", "type": "part", "size": "512M", "fstype": "vfat",
                     "mountpoints": ["/boot/efi"]},
                    {"name": "sda2", "type": "part", "size": "255G", "fstype": "ext4",
                     "mountpoints": ["/"]},
                ],
            },
            {
                "name": "sdb", "type": "disk", "size": "32001574400",
                "model": "USB Flash Disk", "serial": "USB123", "tran": "usb",
                "fstype": None,
                "children": [
                    {"name": "sdb1", "type": "part", "size": "32001573376", "fstype": "vfat",
                     "mountpoints": ["/media/user/STICK"]},
                ],
            },
        ]
    }


def test_lsblk_detection_marks_system_disk(monkeypatch):
    monkeypatch.setattr(disk_manager.shutil, "which", lambda name: "/usr/bin/lsblk" if name == "lsblk" else None)
    monkeypatch.setattr(
        disk_manager.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=_json.dumps(_lsblk_payload()), stderr=""),
    )
    devices = DiskDetector()._detect_lsblk()
    by_name = {d.device_id: d for d in devices}
    assert set(by_name) == {"/dev/sda", "/dev/sdb"}
    assert by_name["/dev/sda"].is_system is True
    usb = by_name["/dev/sdb"]
    assert usb.is_system is False
    assert usb.is_removable is True
    assert usb.media_type == "USB Flash"
    assert usb.index is None  # Linux: never invented, engine refuses it
    assert usb.size_bytes == 32001574400
    assert usb.serial == "USB123"


def test_lsblk_failure_falls_back_to_psutil(monkeypatch):
    monkeypatch.setattr(disk_manager.shutil, "which", lambda name: "/usr/bin/lsblk")
    monkeypatch.setattr(
        disk_manager.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    )
    part = SimpleNamespace(device="/dev/sdb1", mountpoint="/media/usb", fstype="vfat")
    monkeypatch.setattr(disk_manager.psutil, "disk_partitions", lambda all=True: [part])
    monkeypatch.setattr(
        disk_manager.psutil, "disk_usage",
        lambda mp: SimpleNamespace(total=32 * 1024**3),
    )
    devices = DiskDetector()._detect_lsblk()
    assert devices and devices[0].device_id == "/dev/sdb1"


def test_dualboot_script_shrinks_windows_without_cleaning():
    from src.core.disk_manager import DiskFormatter

    script = DiskFormatter.create_diskpart_script_dualboot(0, 3, 32768)
    assert "clean" not in script
    assert "convert" not in script
    assert "select disk 0" in script
    assert "select partition 3" in script
    assert "shrink desired=32768" in script
    assert "create partition primary size=32768" in script
    assert DiskFormatter.LINUX_FS_GUID in script
    assert "assign" in script


def test_dualboot_script_uses_requested_size_and_guid():
    from src.core.disk_manager import DiskFormatter

    script = DiskFormatter.create_diskpart_script_dualboot(1, 4, 16384)
    assert "select disk 1" in script
    assert "select partition 4" in script
    assert "shrink desired=16384" in script
    assert "set id=0FC63DAF-8483-4772-8E79-3D69D8477DE4" in script
