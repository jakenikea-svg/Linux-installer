import ctypes
import io
from types import SimpleNamespace

import pytest

from src.core import raw_writer as raw_writer_module
from src.core.raw_writer import (
    FileRawReader,
    FileRawWriter,
    RawWriteCancelled,
    WindowsVolumeWriter,
    write_stream,
)


def test_write_at_preserves_surrounding_bytes(tmp_path):
    target = tmp_path / "disk.img"
    target.write_bytes(b"A" * 1024)
    with FileRawWriter(str(target), mode="r+b") as writer:
        writer.write_at(512, b"hello")
    data = target.read_bytes()
    assert data[:512] == b"A" * 512
    assert data[512:517] == b"hello"
    assert data[517:] == b"A" * (1024 - 517)


def test_write_stream_reports_progress(tmp_path):
    target = tmp_path / "out.img"
    payload = b"x" * (3 * 1024 * 1024)  # device writer chunks at 1 MiB in impl
    seen = []
    with FileRawWriter(str(target)) as writer:
        write_stream(writer, 0, io.BytesIO(payload), len(payload), lambda done, total: seen.append(done))
    assert target.read_bytes() == payload
    assert seen, "progress callback never fired"
    assert seen[-1] == len(payload)
    assert seen == sorted(seen), "progress must be monotonic"


def test_write_stream_cancellation(tmp_path):
    target = tmp_path / "out.img"
    payload = b"y" * (8 * 1024 * 1024)
    calls = {"n": 0}

    def cancelled():
        calls["n"] += 1
        return calls["n"] > 1

    with FileRawWriter(str(target)) as writer:
        with pytest.raises(RawWriteCancelled):
            write_stream(writer, 0, io.BytesIO(payload), len(payload), None, cancelled=cancelled)
    assert target.stat().st_size < len(payload)


def test_write_at_beyond_eof_extends_file(tmp_path):
    target = tmp_path / "dev.img"
    with FileRawWriter(str(target)) as writer:
        writer.write_at(4096, b"boot")
    assert target.stat().st_size == 4100


def test_write_stream_short_stream_raises(tmp_path):
    target = tmp_path / "out.img"
    with FileRawWriter(str(target)) as writer:
        with pytest.raises(OSError, match="Short raw write"):
            write_stream(writer, 0, io.BytesIO(b"x" * 10), 100)


def test_file_raw_reader_reads_at_offset(tmp_path):
    target = tmp_path / "disk.img"
    target.write_bytes(b"A" * 100 + b"hello" + b"B" * 100)
    with FileRawReader(str(target)) as reader:
        assert reader.read_at(100, 5) == b"hello"
        assert reader.read_at(0, 3) == b"AAA"


def test_windows_volume_writer_lock_failure_closes_handle(monkeypatch):
    handle = object()
    closed = []

    monkeypatch.setattr(raw_writer_module, "_require_windows", lambda factory: None)
    monkeypatch.setattr(raw_writer_module, "_create_file", lambda path: handle)

    def fail_lock(open_handle, code):
        assert open_handle is handle
        assert code == raw_writer_module._FSCTL_LOCK_VOLUME
        raise OSError("busy volume")

    monkeypatch.setattr(raw_writer_module, "_ioctl", fail_lock)
    monkeypatch.setattr(raw_writer_module, "_close_handle", lambda open_handle: closed.append(open_handle))

    with pytest.raises(OSError, match="busy volume"):
        WindowsVolumeWriter("E:")

    assert closed == [handle]


def test_volume_writer_lock_failure_stays_primary_if_close_fails(monkeypatch):
    handle = object()
    closed = []

    monkeypatch.setattr(raw_writer_module, "_require_windows", lambda factory: None)
    monkeypatch.setattr(raw_writer_module, "_create_file", lambda path: handle)
    monkeypatch.setattr(
        raw_writer_module,
        "_ioctl",
        lambda open_handle, code: (_ for _ in ()).throw(OSError("lock primary")),
    )

    def fail_close(open_handle):
        closed.append(open_handle)
        raise OSError("close secondary")

    monkeypatch.setattr(raw_writer_module, "_close_handle", fail_close)

    with pytest.raises(OSError, match="lock primary") as exc_info:
        WindowsVolumeWriter("E:")

    assert closed == [handle]
    assert [(name, str(error)) for name, error in exc_info.value.cleanup_errors] == [
        ("CloseHandle", "close secondary")
    ]


def test_volume_writer_preserves_flush_failure_but_attempts_all_cleanup(monkeypatch):
    handle = object()
    actions = []

    monkeypatch.setattr(raw_writer_module, "_require_windows", lambda factory: None)
    monkeypatch.setattr(raw_writer_module, "_create_file", lambda path: handle)

    def ioctl(open_handle, code):
        if code == raw_writer_module._FSCTL_LOCK_VOLUME:
            actions.append("lock")
            return
        actions.append("unlock")
        raise RuntimeError("unlock secondary")

    def flush(open_handle):
        actions.append("flush")
        raise OSError("flush primary")

    def close(open_handle):
        actions.append("close")
        raise OSError("close secondary")

    monkeypatch.setattr(raw_writer_module, "_ioctl", ioctl)
    monkeypatch.setattr(raw_writer_module, "_flush_handle", flush)
    monkeypatch.setattr(raw_writer_module, "_close_handle", close)

    writer = WindowsVolumeWriter("E:")
    with pytest.raises(OSError, match="flush primary") as exc_info:
        writer.close()

    assert actions == ["lock", "flush", "unlock", "close"]
    assert writer._handle is None
    assert writer._locked is False
    assert [(name, str(error)) for name, error in exc_info.value.cleanup_errors] == [
        ("FSCTL_UNLOCK_VOLUME", "unlock secondary"),
        ("CloseHandle", "close secondary"),
    ]


def test_close_handle_failure_is_reported_when_no_primary_failure(monkeypatch):
    handle = object()
    monkeypatch.setattr(raw_writer_module, "_require_windows", lambda factory: None)
    monkeypatch.setattr(raw_writer_module, "_create_file", lambda path: handle)
    monkeypatch.setattr(raw_writer_module, "_ioctl", lambda open_handle, code: None)
    monkeypatch.setattr(raw_writer_module, "_flush_handle", lambda open_handle: None)
    monkeypatch.setattr(
        raw_writer_module,
        "_close_handle",
        lambda open_handle: (_ for _ in ()).throw(OSError("close primary")),
    )

    writer = WindowsVolumeWriter("E:")
    with pytest.raises(OSError, match="close primary"):
        writer.close()
    assert writer._handle is None


def test_writer_context_preserves_body_failure_if_close_also_fails(monkeypatch):
    handle = object()
    monkeypatch.setattr(raw_writer_module, "_require_windows", lambda factory: None)
    monkeypatch.setattr(raw_writer_module, "_create_file", lambda path: handle)
    monkeypatch.setattr(raw_writer_module, "_ioctl", lambda open_handle, code: None)
    monkeypatch.setattr(raw_writer_module, "_flush_handle", lambda open_handle: None)
    monkeypatch.setattr(
        raw_writer_module,
        "_close_handle",
        lambda open_handle: (_ for _ in ()).throw(OSError("close secondary")),
    )

    with pytest.raises(ValueError, match="body primary") as exc_info:
        with WindowsVolumeWriter("E:"):
            raise ValueError("body primary")

    assert [(name, str(error)) for name, error in exc_info.value.cleanup_errors] == [
        ("context-manager close", "close secondary")
    ]


def test_ioctl_passes_nonnull_dword_pointer_and_succeeds(monkeypatch):
    calls = []

    def device_io_control(handle, code, in_buffer, in_size, out_buffer, out_size, returned, overlapped):
        assert handle == 123
        assert code == raw_writer_module._FSCTL_LOCK_VOLUME
        assert in_buffer is None
        assert in_size == 0
        assert out_buffer is None
        assert out_size == 0
        assert returned is not None
        assert isinstance(returned._obj, ctypes.c_ulong)
        assert overlapped is None
        ctypes.cast(returned, ctypes.POINTER(ctypes.c_ulong)).contents.value = 0
        calls.append("called")
        return 1

    monkeypatch.setattr(
        raw_writer_module,
        "_kernel32",
        lambda: type("Kernel32", (), {"DeviceIoControl": staticmethod(device_io_control)})(),
    )

    raw_writer_module._ioctl(123, raw_writer_module._FSCTL_LOCK_VOLUME)

    assert calls == ["called"]


def _native_proc(function=None):
    class NativeProc:
        restype = None
        argtypes = None

        def __call__(self, *args):
            if function is None:
                return 1
            return function(*args)

    return NativeProc()


def _fake_kernel32(device_io_control=None, close_handle=None, create_file=None):
    return SimpleNamespace(
        CreateFileW=_native_proc(create_file),
        WriteFile=_native_proc(),
        ReadFile=_native_proc(),
        SetFilePointerEx=_native_proc(),
        FlushFileBuffers=_native_proc(),
        DeviceIoControl=_native_proc(device_io_control),
        CloseHandle=_native_proc(close_handle),
    )


def test_kernel32_uses_last_error_and_declares_device_io_abi(monkeypatch):
    loads = []
    kernel = _fake_kernel32()

    def win_dll(name, *, use_last_error):
        loads.append((name, use_last_error))
        return kernel

    monkeypatch.setattr(ctypes, "WinDLL", win_dll, raising=False)

    assert raw_writer_module._kernel32() is kernel

    assert loads == [("kernel32", True)]
    assert kernel.DeviceIoControl.argtypes == [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
    ]
    assert kernel.DeviceIoControl.restype is ctypes.c_int
    assert kernel.CreateFileW.argtypes == [
        ctypes.c_wchar_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
    ]
    assert kernel.CreateFileW.restype is ctypes.c_void_p
    assert kernel.CloseHandle.argtypes == [ctypes.c_void_p]
    assert kernel.CloseHandle.restype is ctypes.c_int


def test_ioctl_reports_captured_native_failure_code(monkeypatch):
    native_calls = []
    error_reads = []
    kernel = _fake_kernel32(
        device_io_control=lambda *args: native_calls.append(args) or 0,
    )
    loads = []

    def win_dll(name, *, use_last_error):
        loads.append((name, use_last_error))
        return kernel

    def get_last_error():
        error_reads.append(True)
        return 87

    monkeypatch.setattr(ctypes, "WinDLL", win_dll, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", get_last_error, raising=False)

    with pytest.raises(OSError, match="Win32 error 87"):
        raw_writer_module._ioctl(123, raw_writer_module._FSCTL_LOCK_VOLUME)

    assert loads == [("kernel32", True)]
    assert len(native_calls) == 1
    assert native_calls[0][6] is not None
    assert isinstance(native_calls[0][6]._obj, ctypes.c_ulong)
    assert error_reads == [True]


def test_create_file_reports_native_failure_code(monkeypatch):
    kernel = _fake_kernel32(create_file=lambda *args: None)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)

    with pytest.raises(OSError, match="CreateFile failed.*Win32 error 5"):
        raw_writer_module._create_file("\\\\.\\E:")


def test_close_handle_reports_native_failure_code(monkeypatch):
    calls = []
    kernel = _fake_kernel32(close_handle=lambda handle: calls.append(handle) or 0)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 6, raising=False)

    with pytest.raises(OSError, match="CloseHandle failed: Win32 error 6"):
        raw_writer_module._close_handle(456)

    assert calls == [456]


def test_windows_volume_writer_unlocks_and_closes_after_successful_lock(monkeypatch):
    handle = object()
    calls = []

    monkeypatch.setattr(raw_writer_module, "_require_windows", lambda factory: None)
    monkeypatch.setattr(raw_writer_module, "_create_file", lambda path: handle)
    monkeypatch.setattr(
        raw_writer_module,
        "_ioctl",
        lambda open_handle, code: calls.append((open_handle, code)),
    )
    monkeypatch.setattr(raw_writer_module, "_flush_handle", lambda open_handle: calls.append("flush"))
    monkeypatch.setattr(raw_writer_module, "_close_handle", lambda open_handle: calls.append("close"))

    writer = WindowsVolumeWriter("E:")
    writer.close()

    assert calls == [
        (handle, raw_writer_module._FSCTL_LOCK_VOLUME),
        "flush",
        (handle, raw_writer_module._FSCTL_UNLOCK_VOLUME),
        "close",
    ]


def test_windows_volume_writer_closes_handle_after_unexpected_unlock_error(monkeypatch):
    handle = object()
    ioctls = []
    closed = []

    monkeypatch.setattr(raw_writer_module, "_require_windows", lambda factory: None)
    monkeypatch.setattr(raw_writer_module, "_create_file", lambda path: handle)

    def ioctl(open_handle, code):
        ioctls.append(code)
        if code == raw_writer_module._FSCTL_UNLOCK_VOLUME:
            raise RuntimeError("unexpected unlock failure")

    monkeypatch.setattr(raw_writer_module, "_ioctl", ioctl)
    monkeypatch.setattr(raw_writer_module, "_flush_handle", lambda open_handle: None)
    monkeypatch.setattr(raw_writer_module, "_close_handle", lambda open_handle: closed.append(open_handle))

    writer = WindowsVolumeWriter("E:")
    with pytest.raises(RuntimeError, match="unexpected unlock failure"):
        writer.close()

    assert ioctls == [raw_writer_module._FSCTL_LOCK_VOLUME, raw_writer_module._FSCTL_UNLOCK_VOLUME]
    assert closed == [handle]
    assert writer._handle is None
    assert writer._locked is False
