import struct

from src.core.grub_installer import GrubInstaller, resolve_assets_dir
from src.core.raw_writer import FileRawWriter

ROOT_UUID = "11111111-2222-3333-4444-555555555555"


def _assets(tmp_path, *, efi=True, bios=False):
    assets = tmp_path / "assets" / "grub"
    assets.mkdir(parents=True)
    if efi:
        (assets / "grubx64.efi").write_bytes(b"GRUB-EFI")
        mods = assets / "x86_64-efi"
        mods.mkdir()
        (mods / "normal.mod").write_text("mod")
        (assets / "unicode.pf2").write_bytes(b"FONT")
    if bios:
        pc = assets / "i386-pc"
        pc.mkdir()
        (pc / "boot.img").write_bytes(b"B" * 446 + b"P" * 66)
        # Realistic core.img: 1000 bytes with a valid first-sector blocklist
        # entry (first_sector=1, len=2 sectors, segment) at offset 500.
        core = bytearray(1000)
        core[512:] = b"C" * 488
        struct.pack_into("<QHH", core, 500, 1, 2, 0x8020)
        (pc / "core.img").write_bytes(bytes(core))
    return assets


def test_generate_cfg_references_uuid_not_partlabel():
    cfg = GrubInstaller().generate_grub_cfg(ROOT_UUID)
    assert f"root=UUID={ROOT_UUID}" in cfg
    assert "linux /boot/vmlinuz" in cfg
    assert "initrd /boot/initrd.img" in cfg
    assert "PARTLABEL" not in cfg


def test_resolve_assets_prefers_meipass_when_frozen(tmp_path):
    grub = tmp_path / "assets" / "grub"
    grub.mkdir(parents=True)
    found = resolve_assets_dir(_frozen=True, _meipass=str(tmp_path), _exe_dir="/nope", _repo_root="/nope")
    assert str(found) == str(grub)


def test_resolve_assets_explicit_wins(tmp_path):
    explicit = tmp_path / "elsewhere"
    explicit.mkdir()
    found = resolve_assets_dir(explicit, _frozen=False, _repo_root=str(tmp_path))
    assert str(found) == str(explicit)


def test_install_uefi_from_assets(tmp_path):
    assets = _assets(tmp_path)
    staging = tmp_path / "stage"
    staging.mkdir()
    efi = tmp_path / "esp"
    grub = GrubInstaller(boot_mode="uefi", assets_dir=str(assets))
    ok, msg = grub.install_uefi(str(staging), str(efi))
    assert ok is True, msg
    assert (efi / "EFI" / "Boot" / "BOOTX64.EFI").read_bytes() == b"GRUB-EFI"
    assert (efi / "grub" / "x86_64-efi" / "normal.mod").exists()
    assert (efi / "grub" / "fonts" / "unicode.pf2").read_bytes() == b"FONT"


def test_install_uefi_from_staging_when_no_assets(tmp_path):
    assets = _assets(tmp_path, efi=False)
    staging = tmp_path / "stage"
    ubuntu = staging / "boot" / "efi" / "EFI" / "ubuntu"
    ubuntu.mkdir(parents=True)
    (ubuntu / "grubx64.efi").write_bytes(b"STAGED-GRUB")
    efi = tmp_path / "esp"
    grub = GrubInstaller(boot_mode="uefi", assets_dir=str(assets))
    ok, msg = grub.install_uefi(str(staging), str(efi))
    assert ok is True, msg
    assert (efi / "EFI" / "Boot" / "BOOTX64.EFI").read_bytes() == b"STAGED-GRUB"


def test_install_uefi_without_any_binary_fails(tmp_path):
    assets = _assets(tmp_path, efi=False)
    staging = tmp_path / "stage"
    staging.mkdir()
    grub = GrubInstaller(boot_mode="uefi", assets_dir=str(assets))
    ok, msg = grub.install_uefi(str(staging), str(tmp_path / "esp"))
    assert ok is False


def test_install_bios_writes_boot_code_and_preserves_partition_table(tmp_path):
    assets = _assets(tmp_path, bios=True)
    disk = tmp_path / "disk.img"
    seeded = bytearray(b"A" * (1024 * 1024))
    seeded[446:512] = b"P" * 66  # pretend partition table / disk signature
    disk.write_bytes(bytes(seeded))
    grub = GrubInstaller(boot_mode="bios", assets_dir=str(assets))
    assert grub.bios_assets_available() is True
    with FileRawWriter(str(disk), mode="r+b") as writer:
        ok, msg = grub.install_bios(writer, bios_offset=512)
    assert ok is True, msg
    data = disk.read_bytes()
    # boot.img is patched like grub-bios-setup does: kernel_sector at 0x5C
    # points at sector 1 (=offset 512), boot_drive 0xFF at 0x64.
    assert struct.unpack_from("<Q", data, 0x5C)[0] == 1
    assert data[0x64] == 0xFF
    assert data[:0x5C] == b"B" * 0x5C
    assert data[446:512] == b"P" * 66          # partition table preserved
    first, length, _seg = struct.unpack_from("<QHH", data, 512 + 500)
    assert (first, length) == (1, 2)           # core.img blocklist intact at sector 1
    assert data[1512:2000] == b"A" * 488       # untouched beyond core.img


def test_install_bios_without_assets_fails():
    grub = GrubInstaller(boot_mode="bios", assets_dir="/nonexistent-assets-xyz")
    assert grub.bios_assets_available() is False
    ok, _ = grub.install_bios(writer=None, bios_offset=512)
    assert ok is False


def test_install_uefi_full_writes_cfg_to_esp_and_staging(tmp_path):
    assets = _assets(tmp_path)
    staging = tmp_path / "stage"
    (staging / "boot").mkdir(parents=True)
    efi = tmp_path / "esp"
    grub = GrubInstaller(boot_mode="uefi", assets_dir=str(assets))
    ok, msg = grub.install(str(staging), str(efi), ROOT_UUID)
    assert ok is True, msg
    assert f"root=UUID={ROOT_UUID}" in (efi / "grub" / "grub.cfg").read_text()
    assert f"root=UUID={ROOT_UUID}" in (staging / "boot" / "grub" / "grub.cfg").read_text()


def test_signed_shim_preferred_over_unsigned_assets(tmp_path):
    assets = _assets(tmp_path)  # assets/grubx64.efi = b"GRUB-EFI" (unsigned)
    staging = tmp_path / "stage"
    shim_dir = staging / "usr" / "lib" / "shim"
    shim_dir.mkdir(parents=True)
    (shim_dir / "shimx64.efi.signed").write_bytes(b"SIGNED-SHIM")
    ubuntu = staging / "boot" / "efi" / "EFI" / "ubuntu"
    ubuntu.mkdir(parents=True)
    (ubuntu / "grubx64.efi").write_bytes(b"STAGED-GRUB")
    efi = tmp_path / "esp"
    grub = GrubInstaller(boot_mode="uefi", assets_dir=str(assets))
    ok, msg = grub.install_uefi(str(staging), str(efi))
    assert ok is True, msg
    # Secure Boot systems need the signed shim as the fallback binary.
    assert (efi / "EFI" / "Boot" / "BOOTX64.EFI").read_bytes() == b"SIGNED-SHIM"
    assert (efi / "EFI" / "Boot" / "grubx64.efi").read_bytes() == b"STAGED-GRUB"


def test_install_bios_patches_boot_code_for_gpt_offset(tmp_path):
    assets = _assets(tmp_path, bios=True)
    disk = tmp_path / "disk.img"
    disk.write_bytes(b"A" * (2 * 1024 * 1024))
    offset = 1024 * 1024  # GPT BIOS-boot partition, sector 2048
    grub = GrubInstaller(boot_mode="hybrid", assets_dir=str(assets))
    with FileRawWriter(str(disk), mode="r+b") as writer:
        ok, msg = grub.install_bios(writer, bios_offset=offset)
    assert ok is True, msg
    data = disk.read_bytes()
    assert struct.unpack_from("<Q", data, 0x5C)[0] == offset // 512
    first, _length, _seg = struct.unpack_from("<QHH", data, offset + 500)
    assert first == offset // 512
    assert data[446:512] == b"A" * 66  # protective MBR table untouched


def test_install_bios_rejects_unpatchable_core(tmp_path):
    assets = _assets(tmp_path, bios=True)
    core = assets / "i386-pc" / "core.img"
    core.write_bytes(b"C" * 1000)  # invalid blocklist (len field absurd)
    grub = GrubInstaller(boot_mode="bios", assets_dir=str(assets))
    (tmp_path / "disk.img").write_bytes(b"A" * 4096)
    with FileRawWriter(str(tmp_path / "disk.img"), mode="r+b") as writer:
        ok, msg = grub.install_bios(writer, bios_offset=512)
    assert ok is False
    assert "patch" in msg.lower()


def test_hybrid_install_fails_when_bios_fails(tmp_path):
    assets = _assets(tmp_path, efi=True, bios=False)  # no i386-pc assets
    staging = tmp_path / "stage"
    staging.mkdir()
    grub = GrubInstaller(boot_mode="hybrid", assets_dir=str(assets))
    ok, msg = grub.install(str(staging), str(tmp_path / "esp"), ROOT_UUID, disk_writer=None)
    assert ok is False, msg
