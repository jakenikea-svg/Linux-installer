from pathlib import Path

from src.core import install_engine as engine_module
from src.core.disk_manager import DiskDevice
from src.core.filesystem import InstallConfig
from src.core.install_engine import InstallEngine, InstallPhase
from src.core.raw_writer import FileRawWriter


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
        Path(image_path).write_bytes(b"EXT4IMAGE" * 100)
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
        if self.write_efi:
            boot = Path(efi_mount) / "EFI" / "Boot"
            boot.mkdir(parents=True, exist_ok=True)
            (boot / "BOOTX64.EFI").write_bytes(b"EFI")
        if self.write_cfg:
            self.write_grub_cfg(Path(efi_mount) / "grub", root_uuid)
        return True, "grub ok"


def _make_engine(tmp_path, calls, *, target=None, grub=None, holder=None, boot_mode="uefi",
                 image_verifier=None):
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
    engine = InstallEngine(
        iso_path=_iso(tmp_path),
        target_disk=target or _disk(),
        boot_mode=boot_mode,
        install_config=InstallConfig(password="password123"),
        callback=lambda phase, progress, msg: phases.append(phase),
        partitioner=partitioner,
        fs_installer=fs,
        grub_factory=lambda: grub,
        volume_writer_factory=lambda letter: FileRawWriter(str(root_file), mode="r+b"),
        disk_writer_factory=lambda idx: FileRawWriter(str(root_file), mode="r+b"),
        letter_finder=lambda idx: [str(esp), str(root_file)],
        partition_offset_finder=lambda idx, n: 1024 * 1024,
        volume_serial_reader=lambda letter: 0x12345678,
        image_verifier=image_verifier or (lambda path, uuid: (True, "verified")),
        require_admin=False,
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
    assert calls == ["partition", "assemble", "config", "grubcfg", "swapfile", "image", "grub", "grubcfg"]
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
    holder = {}
    engine, phases, _, _ = _make_engine(tmp_path, calls, holder=holder)
    ok, msg = engine.run()
    assert ok is False
    assert "cancel" in msg.lower()
    assert "assemble" not in calls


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


def test_bad_image_never_reaches_disk_write(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, phases, _, root_file = _make_engine(
        tmp_path, calls,
        image_verifier=lambda path, uuid: (False, "Image verification failed: kernel missing"),
    )
    ok, msg = engine.run()
    assert ok is False
    assert "verification" in msg.lower()
    assert "grub" not in calls
    # Nothing was written to the target as a result of the bad image.
    assert set(root_file.read_bytes()) == {0}
    assert phases[-1] is InstallPhase.FAILED
