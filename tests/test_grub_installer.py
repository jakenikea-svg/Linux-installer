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
        (pc / "core.img").write_bytes(b"C" * 1000)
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
    assert data[:446] == b"B" * 446            # boot code
    assert data[446:512] == b"P" * 66          # partition table preserved
    assert data[512:1512] == b"C" * 1000       # core.img right after MBR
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


def test_dualboot_cfg_includes_windows_chainloader():
    cfg = GrubInstaller().generate_grub_cfg(ROOT_UUID, windows_entry=True)
    assert "chainloader /EFI/Microsoft/Boot/bootmgfw.efi" in cfg
    assert f"root=UUID={ROOT_UUID}" in cfg
    # Default (erase-mode) cfg must not gain a Windows entry.
    plain = GrubInstaller().generate_grub_cfg(ROOT_UUID)
    assert "bootmgfw" not in plain


def test_install_dualboot_preserves_microsoft_esp_files(tmp_path):
    assets = _assets(tmp_path)
    staging = tmp_path / "stage"
    staging.mkdir()
    efi = tmp_path / "esp"
    win = efi / "EFI" / "Microsoft" / "Boot"
    win.mkdir(parents=True)
    (win / "bootmgfw.efi").write_bytes(b"WIN")
    grub = GrubInstaller(boot_mode="uefi", assets_dir=str(assets))
    ok, msg = grub.install(str(staging), str(efi), ROOT_UUID, dualboot=True)
    assert ok is True, msg
    assert (win / "bootmgfw.efi").read_bytes() == b"WIN"
    assert (efi / "EFI" / "Boot" / "BOOTX64.EFI").read_bytes() == b"GRUB-EFI"
    assert "Windows Boot Manager" in (efi / "grub" / "grub.cfg").read_text()
