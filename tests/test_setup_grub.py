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
