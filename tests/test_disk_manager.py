import subprocess
import sys
from types import ModuleType, SimpleNamespace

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


def test_mark_system_disks_unknown_locks_all_fail_closed():
    disks = [make_disk(0), make_disk(1)]
    DiskDetector._mark_system_disks(disks, None, unknown_is_locked=True)
    assert all(d.system_detection_unknown for d in disks)
    assert DiskDetector.selectable(disks) == []


def test_system_disk_index_finds_gpt_system_partition():
    parts = [
        SimpleNamespace(BootPartition=False, Type="GPT: Basic Data", DiskIndex=0, DeviceID="Disk #0, Partition #0"),
        SimpleNamespace(BootPartition=False, Type="GPT: System", DiskIndex=2, DeviceID="Disk #2, Partition #0"),
    ]
    conn = SimpleNamespace(
        Win32_DiskPartition=lambda: parts,
        Win32_LogicalDiskToPartition=lambda: [],
    )
    assert DiskDetector._system_disk_index(conn, system_drive="C:") == 2


def test_system_disk_index_finds_disk_via_system_drive():
    parts = [
        SimpleNamespace(BootPartition=False, Type="GPT: Basic Data", DiskIndex=3, DeviceID="Disk #3, Partition #2"),
    ]
    links = [
        SimpleNamespace(
            Antecedent='Win32_DiskPartition.DeviceID="Disk #3, Partition #2"',
            Dependent='Win32_LogicalDisk.DeviceID="C:"',
        ),
    ]
    conn = SimpleNamespace(
        Win32_DiskPartition=lambda: parts,
        Win32_LogicalDiskToPartition=lambda: links,
    )
    assert DiskDetector._system_disk_index(conn, system_drive="C:") == 3


def test_system_disk_index_none_when_nothing_identifies_it():
    parts = [
        SimpleNamespace(BootPartition=False, Type="GPT: Basic Data", DiskIndex=0, DeviceID="Disk #0, Partition #0"),
    ]
    conn = SimpleNamespace(
        Win32_DiskPartition=lambda: parts,
        Win32_LogicalDiskToPartition=lambda: [],
    )
    assert DiskDetector._system_disk_index(conn, system_drive="C:") is None


def test_rematch_by_serial_and_by_index_model_size():
    target = make_disk(1)
    target.serial = "ABC123"
    same_serial = make_disk(7)
    same_serial.serial = "abc123"
    assert DiskDetector.rematch([make_disk(1), same_serial], target) is same_serial

    target2 = make_disk(1)
    assert DiskDetector.rematch([make_disk(2), make_disk(1)], target2).index == 1
    assert DiskDetector.rematch([make_disk(2)], target2) is None


# --- Temporary Windows stopgap: visible, locked devices only ----------------
def test_detect_all_windows_marks_every_wmi_disk_unknown_and_unselectable(monkeypatch):
    conn = SimpleNamespace(
        Win32_DiskDrive=lambda: [
            SimpleNamespace(
                Index=index,
                Model=f"Disk {index}",
                PNPDeviceID=f"USB\\DISK{index}",
                MediaType="Removable Media",
                InterfaceType="USB",
                Size=64 * 1024**3,
                Manufacturer="Test",
                PartitionStyle="GPT",
                DeviceID=f"\\\\.\\PhysicalDrive{index}",
                SerialNumber=f"SERIAL{index}",
            )
            for index in range(3)
        ],
        Win32_DiskPartition=lambda: [],
        Win32_LogicalDiskToPartition=lambda: [],
    )
    wmi_module = ModuleType("wmi")
    wmi_module.WMI = lambda: conn
    monkeypatch.setitem(sys.modules, "wmi", wmi_module)
    monkeypatch.setattr(disk_manager.sys, "platform", "win32")

    devices = DiskDetector().detect_all()

    assert [device.index for device in devices] == [0, 1, 2]
    assert all(device.system_detection_unknown for device in devices)
    assert all(not device.is_selectable for device in devices)
    assert DiskDetector.selectable(devices) == []


def test_detect_all_windows_wmi_failure_locks_psutil_fallback(monkeypatch):
    wmi_module = ModuleType("wmi")
    wmi_module.WMI = lambda: (_ for _ in ()).throw(RuntimeError("WMI unavailable"))
    monkeypatch.setitem(sys.modules, "wmi", wmi_module)
    monkeypatch.setattr(disk_manager.sys, "platform", "win32")
    monkeypatch.setattr(
        disk_manager.psutil,
        "disk_partitions",
        lambda all=True: [SimpleNamespace(device="E:", mountpoint="E:", fstype="FAT32")],
    )
    monkeypatch.setattr(
        disk_manager.psutil,
        "disk_usage",
        lambda mp: SimpleNamespace(total=8 * 1024**3),
    )

    devices = DiskDetector().detect_all()

    assert devices
    assert all(device.system_detection_unknown for device in devices)
    assert DiskDetector.selectable(devices) == []
