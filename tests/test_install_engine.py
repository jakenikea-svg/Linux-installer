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
        fh.write(b"\x01CD001")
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
        self.dualboot_seen = None

    def bios_assets_available(self):
        return True

    def write_grub_cfg(self, grub_dir, root_uuid):
        self.calls.append("grubcfg")
        directory = Path(grub_dir)
        directory.mkdir(parents=True, exist_ok=True)
        cfg = directory / "grub.cfg"
        cfg.write_text(f"linux /boot/vmlinuz root=UUID={root_uuid}\n")
        return cfg

    def install(self, staging_dir, efi_mount, root_uuid, disk_writer=None, bios_offset=512, dualboot=False):
        self.calls.append("grub")
        self.dualboot_seen = dualboot
        if self.write_efi:
            boot = Path(efi_mount) / "EFI" / "Boot"
            boot.mkdir(parents=True, exist_ok=True)
            (boot / "BOOTX64.EFI").write_bytes(b"EFI")
        if self.write_cfg:
            self.write_grub_cfg(Path(efi_mount) / "grub", root_uuid)
        return True, "grub ok"


def _make_engine(tmp_path, calls, *, target=None, grub=None, holder=None, boot_mode="uefi",
                 image_verifier=None, install_mode="erase", dualboot_size_mb=16 * 1024,
                 windows_partition_finder=None, esp_letter_finder=None, letter_finder=None,
                 on_partition=None):
    esp = tmp_path / "esp"
    esp.mkdir(exist_ok=True)
    root_file = tmp_path / "root.img"
    root_file.write_bytes(b"\x00" * (2 * 1024 * 1024))
    fs = FakeFS(calls)
    grub = grub or FakeGrub(calls)

    def partitioner(disk, boot_mode, config, log):
        calls.append("partition")
        if on_partition is not None:
            on_partition()
        if holder is not None:
            holder["engine"].cancel()
        return True, "partitioned"

    phases = []
    engine = InstallEngine(
        iso_path=_iso(tmp_path),
        target_disk=target or _disk(),
        boot_mode=boot_mode,
        install_mode=install_mode,
        dualboot_size_mb=dualboot_size_mb,
        install_config=InstallConfig(password="password123"),
        callback=lambda phase, progress, msg: phases.append(phase),
        partitioner=partitioner,
        fs_installer=fs,
        grub_factory=lambda: grub,
        volume_writer_factory=lambda letter: FileRawWriter(str(root_file), mode="r+b"),
        disk_writer_factory=lambda idx: FileRawWriter(str(root_file), mode="r+b"),
        letter_finder=letter_finder or (lambda idx: [str(esp), str(root_file)]),
        windows_partition_finder=windows_partition_finder,
        esp_letter_finder=esp_letter_finder,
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


# --- dual-boot (alongside Windows, same disk) -----------------------------------

def _dualboot_setup(tmp_path, calls, *, disk_kw=None, size_mb=16 * 1024,
                    win_bytes=100 * 1024**3, boot_mode="uefi"):
    """Engine wired for dual-boot against fakes; returns (engine, grub, state)."""
    state = {"partitioned": False}
    root_file = tmp_path / "root.img"
    root_file.write_bytes(b"\x00" * (2 * 1024 * 1024))
    esp = tmp_path / "esp"
    win_boot = esp / "EFI" / "Microsoft" / "Boot"
    win_boot.mkdir(parents=True, exist_ok=True)
    (win_boot / "bootmgfw.efi").write_bytes(b"WIN")

    def letter_finder(idx):
        return ["C:", str(root_file)] if state["partitioned"] else ["C:"]

    grub = FakeGrub(calls)
    merged = dict(is_system=True, partition_style="GPT", size_bytes=128 * 1024**3)
    merged.update(disk_kw or {})
    engine, _phases, _fs, _ = _make_engine(
        tmp_path, calls,
        target=_disk(**merged),
        grub=grub, boot_mode=boot_mode,
        install_mode="dualboot", dualboot_size_mb=size_mb,
        windows_partition_finder=lambda idx: (3, win_bytes),
        esp_letter_finder=lambda idx: str(esp),
        letter_finder=letter_finder,
        on_partition=lambda: state.update(partitioned=True),
    )
    return engine, grub, state


def test_dualboot_happy_path(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, grub, _ = _dualboot_setup(tmp_path, calls)
    ok, msg = engine.run()
    assert ok is True, msg
    assert calls[0] == "partition"
    assert grub.dualboot_seen is True
    # Windows boot file on the shared ESP survived untouched.
    assert (tmp_path / "esp" / "EFI" / "Microsoft" / "Boot" / "bootmgfw.efi").read_bytes() == b"WIN"


def test_dualboot_refuses_non_system_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _ = _dualboot_setup(tmp_path, calls, disk_kw={"is_system": False})
    ok, msg = engine.run()
    assert ok is False
    assert "system disk" in msg.lower()
    assert "partition" not in calls


def test_dualboot_requires_uefi(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _ = _dualboot_setup(tmp_path, calls, boot_mode="hybrid")
    ok, msg = engine.run()
    assert ok is False
    assert "dual-boot" in msg.lower()
    assert "partition" not in calls


def test_dualboot_requires_gpt(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    engine, _, _ = _dualboot_setup(tmp_path, calls, disk_kw={"partition_style": "MBR"})
    ok, msg = engine.run()
    assert ok is False
    assert "GPT" in msg
    assert "partition" not in calls


def test_dualboot_size_limits_checked_before_shrinking(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module.tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    # 16 GB Linux out of a 24 GB Windows partition would leave < 16 GB reserve.
    engine, _, _ = _dualboot_setup(tmp_path, calls, win_bytes=24 * 1024**3)
    ok, msg = engine.run()
    assert ok is False
    assert "partition" not in calls
    # Below the 8 GB minimum.
    calls = []
    engine, _, _ = _dualboot_setup(tmp_path, calls, size_mb=4 * 1024)
    ok, msg = engine.run()
    assert ok is False
    assert "partition" not in calls


def test_dualboot_image_size_is_partition_minus_safety_margin(tmp_path):
    calls = []
    engine, _, _ = _dualboot_setup(tmp_path, calls, size_mb=20 * 1024)
    assert engine._image_size_bytes() == 20 * 1024 * 1024 * 1024 - 8 * 1024 * 1024
