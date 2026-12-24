"""
Raw device writers.

All destructive byte-level writes (ext4 root image onto its partition,
GRUB boot.img/core.img onto boot sectors) go through the ``RawWriter``
protocol. Implementations:

  * ``FileRawWriter``      — regular file (dev mode, tests, Linux targets)
  * ``WindowsVolumeWriter``— ``\\\\.\\X:`` volume handle (root partition)
  * ``WindowsDiskWriter``  — ``\\\\.\\PhysicalDriveN`` handle (BIOS sectors)

Windows handles are opened lazily and require administrator; the chunked
streaming loop (progress + cancellation) is shared and OS-independent.
"""

import ctypes
import sys
from collections.abc import Callable
from typing import BinaryIO, Protocol


class RawWriteCancelled(Exception):
    """Raised when a write is cancelled via the cancel callback."""


class RawWriter(Protocol):
    def write_at(
        self,
        offset: int,
        data: bytes,
        progress: Callable[[int, int], None] | None = None,
    ) -> None:
        ...

    def close(self) -> None:
        ...

    def __enter__(self):
        ...

    def __exit__(self, *exc):
        ...


_CHUNK = 1024 * 1024


def write_stream(
    writer: RawWriter,
    offset: int,
    stream: BinaryIO,
    total: int,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> None:
    """Copy ``total`` bytes from ``stream`` to ``writer`` at ``offset``."""
    done = 0
    while True:
        if cancelled and cancelled():
            raise RawWriteCancelled("Write cancelled by user.")
        chunk = stream.read(_CHUNK)
        if not chunk:
            break
        writer.write_at(offset + done, chunk)
        done += len(chunk)
        if progress:
            progress(done, total)
    if total == 0 and progress:
        progress(0, 0)


class FileRawWriter:
    """RawWriter over a regular file (seekable)."""

    def __init__(self, path: str, mode: str = "wb"):
        self._fh = open(path, mode)  # noqa: S151 - file target by design

    def write_at(self, offset, data, progress=None):
        self._fh.seek(offset)
        self._fh.write(data)
        self.flush()

    def flush(self):
        self._fh.flush()

    def close(self):
        self._fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _require_windows(factory: str):
    if sys.platform != "win32":
        raise RuntimeError(f"{factory} is Windows-only; use FileRawWriter for file targets.")


_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ_WRITE = 0x00000003
_OPEN_EXISTING = 3


def _create_file(path: str):
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
        ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
    ]
    handle = kernel32.CreateFileW(
        path, _GENERIC_WRITE, _FILE_SHARE_READ_WRITE, None,
        _OPEN_EXISTING, 0, None,
    )
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise OSError(f"CreateFile failed for {path} (run as administrator?)")
    return handle


def _write_handle(handle, data: bytes):
    kernel32 = ctypes.windll.kernel32
    written = ctypes.c_ulong(0)
    ok = kernel32.WriteFile(handle, data, len(data), ctypes.byref(written), None)
    if not ok or written.value != len(data):
        raise OSError(f"WriteFile failed ({written.value}/{len(data)} bytes)")


def _seek_handle(handle, offset: int):
    ok = ctypes.windll.kernel32.SetFilePointerEx(
        handle, ctypes.c_longlong(offset), None, 0,  # FILE_BEGIN
    )
    if not ok:
        raise OSError(f"SetFilePointerEx failed at offset {offset}")


def _close_handle(handle):
    if handle:
        ctypes.windll.kernel32.CloseHandle(handle)


class WindowsVolumeWriter:
    """Sequential writer over a partition volume (``\\\\.\\E:``)."""

    def __init__(self, letter: str):
        _require_windows(type(self).__name__)
        letter = letter.rstrip("\\").rstrip(":")
        self._handle = _create_file(f"\\\\.\\{letter}:")
        self._pos = 0

    def write_at(self, offset, data, progress=None):
        if offset != self._pos:
            _seek_handle(self._handle, offset)
        _write_handle(self._handle, data)
        self._pos = offset + len(data)

    def close(self):
        if self._handle:
            ctypes.windll.kernel32.FlushFileBuffers(self._handle)
            _close_handle(self._handle)
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class WindowsDiskWriter:
    """Random-access writer over a physical disk (``\\\\.\\PhysicalDriveN``).

    Used for small BIOS writes (boot.img/core.img). Large image writes go
    through the volume writer instead.
    """

    def __init__(self, disk_index: int):
        _require_windows(type(self).__name__)
        self._handle = _create_file(f"\\\\.\\PhysicalDrive{disk_index}")

    def write_at(self, offset, data, progress=None):
        _seek_handle(self._handle, offset)
        _write_handle(self._handle, data)

    def close(self):
        if self._handle:
            ctypes.windll.kernel32.FlushFileBuffers(self._handle)
            _close_handle(self._handle)
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
