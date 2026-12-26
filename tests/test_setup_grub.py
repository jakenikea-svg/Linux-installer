import os

import setup_grub_assets


def test_missing_module_dirs_is_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_grub_assets, "GRUB_DIR", tmp_path / "grub")
    monkeypatch.setattr(
        setup_grub_assets.shutil, "which",
        lambda name: "/usr/bin/grub-mkimage" if "grub" in name else None,
    )
    real_isdir = os.path.isdir

    def fake_isdir(path):
        text = str(path)
        if "assets" in text:
            return real_isdir(path)
        if "grub" in text:
            return False
        return real_isdir(path)

    monkeypatch.setattr(os.path, "isdir", fake_isdir)
    assert setup_grub_assets.setup() is False


def test_missing_grub_mkimage_is_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_grub_assets, "GRUB_DIR", tmp_path / "grub")
    monkeypatch.setattr(setup_grub_assets.shutil, "which", lambda name: None)
    assert setup_grub_assets.setup() is False
    assert (tmp_path / "grub" / "README.txt").exists()


def test_setup_bios_mkimage_failure_is_overall_failure(tmp_path, monkeypatch):
    grub_dir = tmp_path / "grub"
    efi_mods = tmp_path / "efi-mods"
    efi_mods.mkdir()
    bios_mods = tmp_path / "bios-mods"
    bios_mods.mkdir()
    (bios_mods / "boot.img").write_bytes(b"B" * 512)
    monkeypatch.setattr(setup_grub_assets, "GRUB_DIR", grub_dir)
    monkeypatch.setattr(
        setup_grub_assets.shutil, "which",
        lambda name: "/usr/bin/grub-mkimage" if "grub" in name else None,
    )

    def fake_first_dir(candidates):
        text = " ".join(candidates)
        return str(bios_mods) if "i386-pc" in text else str(efi_mods)

    monkeypatch.setattr(setup_grub_assets, "_first_dir", fake_first_dir)
    captured = {}

    def fake_mkimage(mkimage, fmt, output, modules, prefix="/grub", config=None):
        captured[fmt] = config
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"img")
        return fmt == "x86_64-efi"  # EFI succeeds, BIOS fails

    monkeypatch.setattr(setup_grub_assets, "_run_mkimage", fake_mkimage)
    assert setup_grub_assets.setup() is False
    # BIOS core gets an embedded early config locating /grub/grub.cfg.
    assert captured["i386-pc"] is not None
    assert b"/grub/grub.cfg" in captured["i386-pc"]


def test_placeholder_never_clobbers_existing_readme(tmp_path, monkeypatch):
    grub_dir = tmp_path / "grub"
    grub_dir.mkdir()
    (grub_dir / "README.txt").write_text("ORIGINAL")
    monkeypatch.setattr(setup_grub_assets, "GRUB_DIR", grub_dir)
    setup_grub_assets.create_placeholder()
    assert (grub_dir / "README.txt").read_text() == "ORIGINAL"
