"""
Raw device writers/readers.

All destructive byte-level writes (ext4 root image onto its partition,
GRUB boot.img/core.img onto boot sectors) go through the ``RawWriter``
protocol, and post-install read-back verification through ``RawReader``.
Implementations:

  * ``FileRawWriter``/``FileRawReader`` — regular file (dev mode, tests)
  * ``WindowsVolumeWriter``/``WindowsVolumeReader`` — ``\\\\.\\X:`` volume
  * ``WindowsDiskWriter``/``WindowsDiskReader`` — ``\\\\.\\PhysicalDriveN``

Windows handles require administrator. Every Win32 call used here has
explicit ``argtypes`` (in particular ``c_void_p`` handles — without them
ctypes marshals Python ints as 32-bit C ints), flush failures are raised
(not swallowed), and volume writes lock the volume for the duration.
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


class RawReader(Protocol):
    def read_at(self, offset: int, length: int) -> bytes:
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
    """Copy ``total`` bytes from ``stream`` to ``writer`` at ``offset``.

    Raises OSError if the stream ends early — a short copy must never be
    reported as a successful full write.
    """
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
    if done != total:
        raise OSError(f"Short raw write: copied {done} of {total} bytes.")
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


class FileRawReader:
    """RawReader over a regular file (seekable)."""

    def __init__(self, path: str, mode: str = "rb"):
        self._fh = open(path, mode)

    def read_at(self, offset: int, length: int) -> bytes:
        self._fh.seek(offset)
        return self._fh.read(length)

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
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ_WRITE = 0x00000003
_OPEN_EXISTING = 3
_FSCTL_LOCK_VOLUME = 0x00090018
_FSCTL_UNLOCK_VOLUME = 0x0009001C


def _kernel32():
    # use_last_error=True gives ctypes a private, call-safe copy of Win32's
    # thread-local last-error value for get_last_error().
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
        ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = ctypes.c_int
    kernel32.WriteFile.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = ctypes.c_int
    kernel32.ReadFile.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
    ]
    kernel32.SetFilePointerEx.restype = ctypes.c_int
    kernel32.SetFilePointerEx.argtypes = [
        ctypes.c_void_p, ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong), ctypes.c_ulong,
    ]
    kernel32.FlushFileBuffers.restype = ctypes.c_int
    kernel32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
    kernel32.DeviceIoControl.restype = ctypes.c_int
    kernel32.DeviceIoControl.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
    ]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    return kernel32


def _last_error() -> str:
    return f"Win32 error {ctypes.get_last_error()}"


def _create_file(path: str, access: int = _GENERIC_WRITE):
    kernel32 = _kernel32()
    handle = kernel32.CreateFileW(
        path, access, _FILE_SHARE_READ_WRITE, None, _OPEN_EXISTING, 0, None,
    )
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise OSError(
            f"CreateFile failed for {path}: {_last_error()} (run as administrator?)"
        )
    return handle


def _ioctl(handle, code: int) -> None:
    kernel32 = _kernel32()
    bytes_returned = ctypes.c_ulong(0)
    ok = kernel32.DeviceIoControl(
        handle, code, None, 0, None, 0, ctypes.byref(bytes_returned), None,
    )
    if not ok:
        raise OSError(f"DeviceIoControl 0x{code:08X} failed: {_last_error()}")


def _write_handle(handle, data: bytes):
    kernel32 = _kernel32()
    written = ctypes.c_ulong(0)
    ok = kernel32.WriteFile(handle, data, len(data), ctypes.byref(written), None)
    if not ok or written.value != len(data):
        raise OSError(f"WriteFile failed ({written.value}/{len(data)} bytes): {_last_error()}")


def _read_handle_at(handle, offset: int, length: int) -> bytes:
    kernel32 = _kernel32()
    _seek_handle(handle, offset)
    buffer = ctypes.create_string_buffer(length)
    read_total = 0
    while read_total < length:
        read_now = ctypes.c_ulong(0)
        chunk_len = length - read_total
        ok = kernel32.ReadFile(
            handle,
            ctypes.cast(ctypes.byref(buffer, read_total), ctypes.c_void_p),
            chunk_len, ctypes.byref(read_now), None,
        )
        if not ok or read_now.value == 0:
            raise OSError(f"ReadFile failed at {read_total}/{length} bytes: {_last_error()}")
        read_total += read_now.value
    return buffer.raw


def _seek_handle(handle, offset: int):
    kernel32 = _kernel32()
    ok = kernel32.SetFilePointerEx(
        handle, ctypes.c_longlong(offset), None, 0,  # FILE_BEGIN
    )
    if not ok:
        raise OSError(f"SetFilePointerEx failed at offset {offset}: {_last_error()}")


def _flush_handle(handle):
    kernel32 = _kernel32()
    if not kernel32.FlushFileBuffers(handle):
        raise OSError(f"FlushFileBuffers failed: {_last_error()}")


def _close_handle(handle):
    if handle and not _kernel32().CloseHandle(handle):
        # Read the ctypes-captured value before doing any other Win32 call.
        raise OSError(f"CloseHandle failed: {_last_error()}")


def _preserve_cleanup_error(primary, cleanup, action: str):
    """Keep the primary failure and retain cleanup details on Python 3.10+."""
    if primary is None:
        return cleanup
    errors = getattr(primary, "cleanup_errors", ())
    primary.cleanup_errors = (*errors, (action, cleanup))
    add_note = getattr(primary, "add_note", None)
    if add_note is not None:
        add_note(f"Cleanup also failed during {action}: {cleanup}")
    return primary


def _run_handle_cleanup(actions):
    """Try every cleanup action, raising the first error without masking it."""
    primary = None
    for action_name, action in actions:
        try:
            action()
        except BaseException as exc:  # always attempt CloseHandle  # noqa: BLE001
            primary = _preserve_cleanup_error(primary, exc, action_name)
    if primary is not None:
        raise primary.with_traceback(primary.__traceback__)


class _WindowsWriterBase:
    def _close_with_flush(self):
        if self._handle:
            handle, self._handle = self._handle, None
            _run_handle_cleanup((
                ("FlushFileBuffers", lambda: _flush_handle(handle)),
                ("CloseHandle", lambda: _close_handle(handle)),
            ))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            self.close()
        except BaseException as close_error:  # noqa: BLE001
            if exc is None:
                raise
            _preserve_cleanup_error(exc, close_error, "context-manager close")
        return False


class _WindowsReaderBase:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            self.close()
        except BaseException as close_error:  # noqa: BLE001
            if exc is None:
                raise
            _preserve_cleanup_error(exc, close_error, "context-manager close")
        return False


class WindowsVolumeWriter(_WindowsWriterBase):
    """Writer over a partition volume (``\\\\.\\E:``).

    Locks the volume for the write so the filesystem driver and other
    processes cannot cache/interfere with the raw image underneath them.
    """

    def __init__(self, letter: str):
        _require_windows(type(self).__name__)
        letter = letter.rstrip("\\").rstrip(":")
        self._handle = _create_file(f"\\\\.\\{letter}:")
        self._locked = False
        try:
            _ioctl(self._handle, _FSCTL_LOCK_VOLUME)
            self._locked = True
        except BaseException as lock_error:  # noqa: BLE001
            # Never raw-write through a volume that Windows refused to lock.
            # Preserve that failure if closing the opened handle also fails.
            handle, self._handle = self._handle, None
            try:
                _close_handle(handle)
            except BaseException as close_error:  # noqa: BLE001
                _preserve_cleanup_error(lock_error, close_error, "CloseHandle")
            raise
        self._pos = 0

    def write_at(self, offset, data, progress=None):
        if offset != self._pos:
            _seek_handle(self._handle, offset)
        _write_handle(self._handle, data)
        self._pos = offset + len(data)

    def close(self):
        if self._handle:
            handle, self._handle = self._handle, None
            actions = [("FlushFileBuffers", lambda: _flush_handle(handle))]
            if self._locked:
                actions.append(("FSCTL_UNLOCK_VOLUME", lambda: _ioctl(handle, _FSCTL_UNLOCK_VOLUME)))
            actions.append(("CloseHandle", lambda: _close_handle(handle)))
            try:
                _run_handle_cleanup(actions)
            finally:
                self._locked = False


class WindowsDiskWriter(_WindowsWriterBase):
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
        self._close_with_flush()


class WindowsVolumeReader(_WindowsReaderBase):
    """Reader over a partition volume (``\\\\.\\E:``) for read-back checks."""

    def __init__(self, letter: str):
        _require_windows(type(self).__name__)
        letter = letter.rstrip("\\").rstrip(":")
        self._handle = _create_file(f"\\\\.\\{letter}:", access=_GENERIC_READ)

    def read_at(self, offset: int, length: int) -> bytes:
        return _read_handle_at(self._handle, offset, length)

    def close(self):
        if self._handle:
            handle, self._handle = self._handle, None
            _close_handle(handle)


class WindowsDiskReader(_WindowsReaderBase):
    """Reader over a physical disk (``\\\\.\\PhysicalDriveN``)."""

    def __init__(self, disk_index: int):
        _require_windows(type(self).__name__)
        self._handle = _create_file(f"\\\\.\\PhysicalDrive{disk_index}", access=_GENERIC_READ)

    def read_at(self, offset: int, length: int) -> bytes:
        return _read_handle_at(self._handle, offset, length)

    def close(self):
        if self._handle:
            handle, self._handle = self._handle, None
            _close_handle(handle)
