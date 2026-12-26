import io

import pytest

from src.core.raw_writer import FileRawReader, FileRawWriter, RawWriteCancelled, write_stream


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
