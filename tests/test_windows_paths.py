"""Windows-only code paths, exercised with fake ctypes/WMI (no hardware)."""

import ctypes
import sys
from types import SimpleNamespace

import pytest

from src.core import disk_manager
from src.core.raw_writer import WindowsDiskWriter, WindowsVolumeWriter


class FakeKernel32:
    """Plain functions (not bound methods) so .restype/.argtypes assignment
    behaves like on real CDLL function objects."""

    def __init__(self):
        self.calls = []
        self.serial = 0x1A2B3C4D
        calls = self.calls

        def CreateFileW(path, access, share, security, disposition, flags, template):
            calls.append(("CreateFileW", path))
            return 777

        def WriteFile(handle, data, length, written_ref, reserved):
            ctypes.cast(written_ref, ctypes.POINTER(ctypes.c_ulong)).contents.value = length
            calls.append(("WriteFile", handle, bytes(data)))
            return 1

        def SetFilePointerEx(handle, offset, result, whence):
            calls.append(("Seek", handle, offset.value))
            return 1

        def FlushFileBuffers(handle):
            calls.append(("Flush", handle))
            return 1

        def CloseHandle(handle):
            calls.append(("Close", handle))
            return 1

        def GetVolumeInformationW(root, name, name_size, serial_ref, a, b, c, d):
            ctypes.cast(serial_ref, ctypes.POINTER(ctypes.c_ulong)).contents.value = self.serial
            return 1

        self.CreateFileW = CreateFileW
        self.WriteFile = WriteFile
        self.SetFilePointerEx = SetFilePointerEx
        self.FlushFileBuffers = FlushFileBuffers
        self.CloseHandle = CloseHandle
        self.GetVolumeInformationW = GetVolumeInformationW


@pytest.fixture
def fake_win32(monkeypatch):
    kernel32 = FakeKernel32()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)
    return kernel32


def test_volume_writer_seek_tracking(fake_win32):
    writer = WindowsVolumeWriter("E:")
    assert fake_win32.calls[0] == ("CreateFileW", r"\\.\E:")
    writer.write_at(0, b"abc")
    writer.write_at(3, b"de")
    writer.write_at(100, b"x")
    writer.close()
    kinds = [c[0] for c in fake_win32.calls]
    assert kinds.count("Seek") == 1  # only the non-sequential write seeks
    assert ("Seek", 777, 100) in fake_win32.calls
    assert "Flush" in kinds and "Close" in kinds


def test_disk_writer_opens_physical_drive(fake_win32):
    writer = WindowsDiskWriter(2)
    assert fake_win32.calls[0] == ("CreateFileW", r"\\.\PhysicalDrive2")
    writer.write_at(512, b"core")
    assert ("Seek", 777, 512) in fake_win32.calls
    writer.close()


def test_get_volume_serial(fake_win32):
    assert disk_manager.DiskFormatter.get_volume_serial("E:") == 0x1A2B3C4D


def test_get_partition_offset_and_letters(fake_win32, monkeypatch):
    parts = [
        SimpleNamespace(DiskIndex=1, DeviceID="Disk #1, Partition #1", StartingOffset="1048576"),
        SimpleNamespace(DiskIndex=1, DeviceID="Disk #1, Partition #0", StartingOffset="20480"),
    ]
    links = [
        SimpleNamespace(
            Antecedent='Win32_DiskPartition.DeviceID="Disk #1, Partition #1"',
            Dependent='Win32_LogicalDisk.DeviceID="F:"',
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
    fake_wmi = SimpleNamespace(WMI=lambda: conn)
    monkeypatch.setitem(sys.modules, "wmi", fake_wmi)

    assert disk_manager.DiskFormatter.get_partition_offset(1, 1) == 20480
    assert disk_manager.DiskFormatter.get_partition_offset(1, 2) == 1048576
    assert disk_manager.DiskFormatter.find_partition_letters(1) == ["E:", "F:"]
