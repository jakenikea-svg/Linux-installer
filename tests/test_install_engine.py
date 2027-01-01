import uuid as uuid_module
from pathlib import Path

import pytest

from src.core import install_engine as engine_module
from src.core.disk_manager import DiskDetector, DiskDevice
from src.core.filesystem import InstallConfig
from src.core.install_engine import InstallEngine, InstallPhase
from src.core.raw_writer import FileRawReader, FileRawWriter


@pytest.fixture(autouse=True)
def _deterministic_tools(monkeypatch):
    # Never let real host tool discovery (or a WSL probe) leak into engine
    # tests — especially on the Windows CI job where neither exists.
    monkeypatch.setattr(engine_module.tools, "find_mkfs_ext4", lambda: "/sbin/mkfs.ext4")
    monkeypatch.setattr(engine_module.tools, "wsl_mkfs_available", lambda: None)
    monkeypatch.setattr(engine_module.tools, "seven_zip_version", lambda exe=None: None)


def _iso(tmp_path):
    path = tmp_path / "ubuntu.iso"
    with open(path, "wb") as fh:
        fh.truncate(101 * 1024 * 1024)
        fh.seek(32768)
        fh.write(b"CD001")
    return str(path)


def _disk(**kw):
    base = dict(
        index=1, device_id="\\\\.\\PhysicalDrive1", drive_letter="E:", label="",
        size_bytes=32 * 1024**3, model="Stick", vendor="", media_type="USB Flash",
        bus_type="USB", filesystem="", partition_style="MBR", is_removable=True,
        serial="TEST-DISK-001",
    )
    base154 = {**base, **kw}
    return DiskDevice(**base154)


class FakeFS:
    def __init__(self, calls):
        self.calls = calls
        self.efi_uuid = "unset"
        self.root_uuid = None

    def assemble_rootfs(self, iso_path, staging_dir, progress_callback=None):
        self.calls.append("assemble")
        boot = Path(staging_dir) / "boot"
        boot.mkdir(parents=True, exist_ok=True)
        (boot / "vmlinuz").write_text("kernel")
        (boot / "initrd.img").write_text("initrd")
        return True, "ok", "casper"

    def generate_system_config(self, staging_dir, config, root_uuid, efi_uuid=None):
        self.calls.append("config")
        self.root_uuid = root_uuid
        self.efi_uuid = efi_uuid
        etc = Path(staging_dir) / "etc"
        etc.mkdir(parents=True, exist_ok=True)
        (etc / "fstab").write_text(f"UUID={root_uuid} / ext4 defaults 0 1\n")

    def create_swapfile(self, staging_dir, size_mb):
        self.calls.append("swapfile")
        path = Path(staging_dir) / "swapfile"
        path.write_bytes(b"")
        return str(path)

    def create_ext4_image(self, staging_dir, image_path, size_bytes, label=None, uuid=None):
        self.calls.append("image")
        # Minimal fake ext4 image: EXT4IMAGE prefix (asserted by the
        # happy-path test) plus a superblock at offset 1024 carrying
        # the magic + UUID, so read-back verification passes against
        # the real FileRawReader on every platform (incl. Windows CI).
        data = bytearray(b"EXT4IMAGE" * 100)
        data.extend(b"\x00" * (4096 - len(data)))
        data[1024 + 56:1024 + 58] = b"\x53\xef"
        data[1024 + 104:1024 + 120] = uuid_module.UUID(uuid).bytes
        Path(image_path).write_bytes(bytes(data))
        return True, uuid


class FakeGrub:
    def __init__(self, calls, *, write_efi=True, write_cfg=True):
        self.calls = calls
        self.write_efi = write_efi
        self.write_cfg = write_cfg

    def bios_assets_available(self):
        return True

    def write_grub_cfg(self, grub_dir, root_uuid):
        self.calls.append("grubcfg")
        directory = Path(grub_dir)
        directory.mkdir(parents=True, exist_ok=True)
        cfg = directory / "grub.cfg"
        cfg.write_text(f"linux /boot/vmlinuz root=UUID={root_uuid}\n")
        return cfg

    def install(self, staging_dir, efi_mount, root_uuid, disk_writer=None, bios_offset=512):
        self.calls.append("grub")
        if disk_writer is not None:
            # Leave a valid MBR signature so BIOS read-back passes.
            disk_writer.write_at(510, b"\x55\xaa")
        if self.write_efi:
            boot = Path(efi_mount) / "EFI" / "Boot"
            boot.mkdir(parents=True, exist_ok=True)
            (boot / "BOOTX64.EFI").write_bytes(b"EFI")
        if self.write_cfg:
            self.write_grub_cfg(Path(efi_mount) / "grub", root_uuid)
        return True, "grub ok"


def _make_engine(tmp_path, calls, *, target=None, grub=None, holder=None, boot_mode="uefi", **engine_kwargs):
    esp = tmp_path / "esp"
    esp.mkdir(exist_ok=True)
    root_file = tmp_path / "root.img"
    root_file.write_bytes(b"\x00" * (2 * 1024 * 1024))
    fs = FakeFS(calls)
    grub = grub or FakeGrub(calls)

    def partitioner(disk, boot_mode, config, log):
        calls.append("partition")
        if holder is not None:
            holder["engine"].cancel()
        return True, "partitioned"

    phases = []
    # Revalidation against real hardware must never leak into tests: on
    # Windows the engine would otherwise enumerate real drives and
    # (correctly) refuse the fake target. Tests that exercise the
    # revalidator pass their own via engine_kwargs.
    engine_kwargs.setdefault("target_revalidator", lambda target: target)
    # Likewise file-backed readers: on Windows the default readers are
    # real volume/disk readers and would choke on the fake file paths
    # used as "letters" here. Injecting readers also enables read-back
    # verification on Linux, so the fakes above craft a realistic
    # on-disk image (ext4 superblock + MBR signature).
    engine_kwargs.setdefault(
        "volume_reader_factory", lambda letter: FileRawReader(str(root_file))
    )
    engine_kwargs.setdefault(
        "disk_reader_factory", lambda idx: FileRawReader(str(root_file))
    )
    engine_kwargs.setdefault("letter_finder", lambda idx: [str(esp), str(root_file)])
    engine_kwargs.setdefault(
        "volume_writer_factory", lambda letter: FileRawWriter(str(root_file), mode="r+b")
    )
    engine = InstallEngine(
        iso_path=_iso(tmp_path),
        target_disk=target or _disk(),
        boot_mode=boot_mode,
        install_config=InstallConfig(password="password123"),
        callback=lambda phase, progress, msg: phases.append(phase),
        partitioner=partitioner,
        fs_installer=fs,
        grub_factory=lambda: grub,
        disk_writer_factory=lambda idx: FileRawWriter(str(root_file), mode="r+b"),
        partition_offset_finder=lambda idx, n: 1024 * 1024,
        volume_serial_reader=lambda letter: 0x12345678,
        require_admin=False,
        **engine_kwargs,
    )
    if holder is not None:
        holder["engine"] = engine
    return engine, phases, fs, root_file


def test_happy_path_order_and_completion(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, phases, fs, root_file = _make_engine(tmp_path, calls)
    ok, msg = engine.run()
    assert ok is True, msg
    # Assembly (and its failure modes) now happen BEFORE anything is erased.
    assert calls == ["assemble", "partition", "config", "grubcfg", "swapfile", "image", "grub", "grubcfg"]
    assert phases[-1] is InstallPhase.COMPLETE
    assert fs.efi_uuid == "1234-5678"
    assert root_file.read_bytes()[:9] == b"EXT4IMAGE"


def test_verify_failure_means_install_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, phases, _, _ = _make_engine(tmp_path, calls, grub=FakeGrub(calls, write_efi=False))
    ok, msg = engine.run()
    assert ok is False
    assert "BOOTX64" in msg or "EFI" in msg
    assert phases[-1] is InstallPhase.FAILED


def test_system_disk_rejected_before_partitioning(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _, _ = _make_engine(tmp_path, calls, target=_disk(is_system=True))
    ok, msg = engine.run()
    assert ok is False
    assert "system disk" in msg.lower()
    assert "partition" not in calls


def test_unknown_index_disk_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _, _ = _make_engine(tmp_path, calls, target=_disk(index=None))
    ok, _ = engine.run()
    assert ok is False
    assert "partition" not in calls


def test_missing_7z_rejected_before_partitioning(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: None)
    calls = []
    engine, _, _, _ = _make_engine(tmp_path, calls)
    ok, msg = engine.run()
    assert ok is False
    assert "7-Zip" in msg or "7z" in msg
    assert "partition" not in calls


def test_cancellation_stops_before_extraction(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, phases, _, _ = _make_engine(tmp_path, calls)
    engine.cancel()
    ok, msg = engine.run()
    assert ok is False
    assert "cancel" in msg.lower()
    assert "assemble" not in calls
    assert "partition" not in calls


def test_cancellation_during_assembly_never_partitions(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, phases, fs, _ = _make_engine(tmp_path, calls)
    real_assemble = fs.assemble_rootfs

    def cancelling_assemble(*a, **kw):
        engine.cancel()
        return real_assemble(*a, **kw)

    fs.assemble_rootfs = cancelling_assemble
    ok, msg = engine.run()
    assert ok is False
    assert "cancel" in msg.lower()
    assert "partition" not in calls


def test_invalid_config_rejected_before_partitioning(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _, _ = _make_engine(tmp_path, calls)
    engine.install_config = InstallConfig(password="")  # no password -> invalid
    ok, _ = engine.run()
    assert ok is False
    assert "partition" not in calls


def test_bios_mode_verification_does_not_require_efi_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    # BIOS installs write grub.cfg to the boot partition but no EFI binary.
    grub = FakeGrub(calls, write_efi=False, write_cfg=True)
    engine, phases, _, _ = _make_engine(tmp_path, calls, grub=grub, boot_mode="bios")
    ok, msg = engine.run()
    assert ok is True, msg
    assert phases[-1] is InstallPhase.COMPLETE


def test_bios_image_size_reserves_boot_partition(tmp_path):
    engine = InstallEngine(
        iso_path="x.iso", target_disk=_disk(), boot_mode="bios",
        install_config=InstallConfig(password="password123", efi_size_mb=100),
    )
    size = engine._image_size_bytes()
    # BIOS layout has a fixed 512 MB boot partition + 64 MB slack, regardless
    # of the (UEFI-only) efi_size_mb setting.
    expected = (32 * 1024**3 - (512 + 64) * 1024**2) // (1024 * 1024) * (1024 * 1024)
    assert size == expected


def test_low_temp_space_rejected_before_partitioning(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    # ~200 MB free is plenty for the 101 MB ISO itself, but extraction needs
    # the ISO tree plus the unpacked staging tree at the same time.
    monkeypatch.setattr(
        engine_module.shutil, "disk_usage",
        lambda path: NS(total=10 * 1024**3, used=0, free=200 * 1024 * 1024),
    )
    calls = []
    engine, _, _, _ = _make_engine(tmp_path, calls)
    ok, msg = engine.run()
    assert ok is False
    assert "space" in msg.lower()
    assert "partition" not in calls


def _fake_iso_info(tmp_path, **kw):
    from src.core.iso_handler import ISOInfo

    base = dict(
        filepath=_iso(tmp_path), filename="ubuntu.iso", size_bytes=101 * 1024 * 1024,
        distro_name="Ubuntu", distro_version="24.04", arch="x86_64",
        has_efi=True, has_bios=True, distro_type="casper", label="",
        layout_known=True, has_squashfs=True,
    )
    return ISOInfo(**{**base, **kw})


def test_unsupported_iso_layout_rejected_before_any_erasure(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _, _ = _make_engine(tmp_path, calls)
    engine.iso_handler.analyze_iso = lambda path: _fake_iso_info(tmp_path, has_squashfs=False)
    ok, msg = engine.run()
    assert ok is False
    assert "squashfs" in msg.lower() and "unsupported" in msg.lower()
    assert "partition" not in calls and "assemble" not in calls


def test_non_x86_iso_rejected_before_any_erasure(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _, _ = _make_engine(tmp_path, calls)
    engine.iso_handler.analyze_iso = lambda path: _fake_iso_info(tmp_path, arch="aarch64")
    ok, msg = engine.run()
    assert ok is False
    assert "aarch64" in msg
    assert "partition" not in calls


def test_oversized_rootfs_rejected_before_partitioning(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    monkeypatch.setattr(engine_module, "dir_size", lambda path: 40 * 1024**3)
    calls = []
    engine, _, _, _ = _make_engine(tmp_path, calls)
    ok, msg = engine.run()
    assert ok is False
    assert "does not fit" in msg and "Nothing was erased" in msg
    assert "partition" not in calls


def test_system_detection_unknown_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _, _ = _make_engine(tmp_path, calls, target=_disk(system_detection_unknown=True))
    ok, msg = engine.run()
    assert ok is False
    assert "positively" in msg
    assert "partition" not in calls


def test_target_changed_since_selection_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _, _ = _make_engine(
        tmp_path, calls, target_revalidator=lambda target: None,
    )
    ok, msg = engine.run()
    assert ok is False
    assert "re-select" in msg or "no longer present" in msg
    assert "partition" not in calls


def test_duplicate_serial_appearing_during_assembly_blocks_partition(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    target = _disk(serial="CLONED-SERIAL")
    first = _disk(index=4, serial="cloned-serial")
    second = _disk(index=7, serial="CLONED-SERIAL", model="Different disk")
    second.size_bytes *= 2
    snapshots = [[target], [first, second]]

    def revalidate(selected):
        return DiskDetector.rematch(snapshots.pop(0), selected)

    engine, _, _, _ = _make_engine(
        tmp_path, calls, target=target, target_revalidator=revalidate,
    )
    ok, msg = engine.run()

    assert ok is False
    assert "re-select" in msg or "no longer present" in msg
    assert calls == ["assemble"]


def test_partition_index_drift_aborts_before_partition_letter_lookup(tmp_path):
    calls = []
    letter_lookups = []
    target = _disk(index=1)
    replacement = _disk(index=2, serial=target.serial)
    snapshots = [target, replacement]

    def revalidate(selected):
        return snapshots.pop(0)

    engine, _, _, _ = _make_engine(
        tmp_path,
        calls,
        target=target,
        target_revalidator=revalidate,
        letter_finder=lambda index: letter_lookups.append(index) or ["X:", "Y:"],
    )

    ok, msg = engine._partition()

    assert ok is False
    assert "different disk index" in msg
    assert calls == ["partition"]
    assert letter_lookups == []


def test_duplicate_serial_after_partition_blocks_followup_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    target = _disk(serial="CLONED-SERIAL")
    first = _disk(index=4, serial="cloned-serial")
    second = _disk(index=7, serial="CLONED-SERIAL", model="Different disk")
    snapshots = [[target], [target], [first, second]]

    def revalidate(selected):
        return DiskDetector.rematch(snapshots.pop(0), selected)

    engine, _, _, _ = _make_engine(
        tmp_path, calls, target=target, target_revalidator=revalidate,
    )
    ok, msg = engine.run()

    assert ok is False
    assert "re-select" in msg or "no longer present" in msg
    assert calls == ["assemble", "partition"]


def test_windows_target_without_stable_serial_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.sys, "platform", "win32")
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    target = _disk(serial="00000000")
    engine, _, _, _ = _make_engine(
        tmp_path, calls, target=target,
        target_revalidator=lambda selected: calls.append("revalidated") or selected,
    )

    ok, msg = engine.run()

    assert ok is False
    assert "serial" in msg.lower()
    assert "revalidated" not in calls
    assert "partition" not in calls


def test_windows_revalidator_rejects_serial_substitution(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.sys, "platform", "win32")
    calls = []
    target = _disk(serial="SERIAL-ONE")
    replacement = _disk(serial="SERIAL-TWO")
    engine, _, _, _ = _make_engine(
        tmp_path, calls, target=target,
        target_revalidator=lambda selected: replacement,
    )

    ok, msg = engine._revalidate_target()

    assert ok is False
    assert "serial" in msg.lower()


def test_windows_root_write_aborts_if_partition_letters_change(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.sys, "platform", "win32")
    calls = []
    target = _disk(serial="SERIAL-ONE")
    image = tmp_path / "image.img"
    image.write_bytes(b"mock image")
    opened = []
    engine, _, _, _ = _make_engine(
        tmp_path, calls, target=target,
        letter_finder=lambda index: ["X:", "Y:"],
        volume_writer_factory=lambda letter: opened.append(letter) or FileRawWriter(
            str(image), mode="r+b",
        ),
    )
    engine._efi_letter = "E:"
    engine._root_letter = "F:"

    ok, msg = engine._write_image(str(image))

    assert ok is False
    assert "mapping changed" in msg.lower()
    assert opened == []


def test_hybrid_grub_failure_fails_install(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []

    class FailingGrub(FakeGrub):
        def install(self, *a, **kw):
            self.calls.append("grub")
            return False, "BIOS GRUB assets (i386-pc/boot.img, core.img) not found."

    engine, phases, _, _ = _make_engine(
        tmp_path, calls, grub=FailingGrub(calls), boot_mode="hybrid",
    )
    ok, msg = engine.run()
    assert ok is False
    assert "BIOS" in msg
    assert phases[-1] is InstallPhase.FAILED


def _prepared_staging(tmp_path):
    staging = tmp_path / "stage"
    (staging / "boot").mkdir(parents=True)
    (staging / "boot" / "vmlinuz").write_text("k")
    (staging / "etc").mkdir()
    (staging / "etc" / "fstab").write_text("UUID=x / ext4 defaults 0 1\n")
    esp = tmp_path / "esp"
    (esp / "grub").mkdir(parents=True)
    return staging, esp


def test_verify_root_readback_detects_missing_ext4(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    root_file = tmp_path / "root.img"
    root_file.write_bytes(b"\x00" * 4096)
    engine, _, _, _ = _make_engine(
        tmp_path, calls,
        volume_reader_factory=lambda letter: FileRawReader(str(root_file)),
    )
    engine.root_uuid = str(uuid_module.uuid4())
    engine._root_letter = "E:"
    staging, esp = _prepared_staging(tmp_path)
    (esp / "grub" / "grub.cfg").write_text(f"root=UUID={engine.root_uuid}\n")
    ok, msg = engine._verify(str(staging), str(esp))
    assert ok is False
    assert "ext4" in msg.lower()


def test_verify_readback_passes_with_real_superblock_and_mbr(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    root_uuid = str(uuid_module.uuid4())
    root_block = bytearray(4096)
    root_block[1024 + 56:1024 + 58] = b"\x53\xef"
    root_block[1024 + 104:1024 + 120] = uuid_module.UUID(root_uuid).bytes
    root_file = tmp_path / "root-check.img"
    root_file.write_bytes(bytes(root_block))
    disk_file = tmp_path / "disk-check.img"
    disk = bytearray(4096)
    disk[510:512] = b"\x55\xaa"
    disk_file.write_bytes(bytes(disk))
    engine, _, _, _ = _make_engine(
        tmp_path, calls, boot_mode="bios",
        volume_reader_factory=lambda letter: FileRawReader(str(root_file)),
        disk_reader_factory=lambda idx: FileRawReader(str(disk_file)),
    )
    engine.root_uuid = root_uuid
    engine._root_letter = "E:"
    engine._bios_offset = 512
    staging, esp = _prepared_staging(tmp_path)
    (esp / "grub" / "grub.cfg").write_text(f"root=UUID={root_uuid}\n")
    ok, msg = engine._verify(str(staging), str(esp))
    assert ok is True, msg


def test_verify_bios_readback_detects_missing_signature(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    disk_file = tmp_path / "disk.img"
    disk_file.write_bytes(b"\x00" * 4096)
    engine, _, _, _ = _make_engine(
        tmp_path, calls, boot_mode="bios",
        disk_reader_factory=lambda idx: FileRawReader(str(disk_file)),
        volume_reader_factory=lambda letter: FileRawReader(str(disk_file)),
    )
    engine.root_uuid = str(uuid_module.uuid4())
    engine._bios_offset = 512
    staging, esp = _prepared_staging(tmp_path)
    (esp / "grub" / "grub.cfg").write_text(f"root=UUID={engine.root_uuid}\n")
    ok, msg = engine._verify(str(staging), str(esp))
    assert ok is False
    assert "55AA" in msg or "ext4" in msg.lower()
