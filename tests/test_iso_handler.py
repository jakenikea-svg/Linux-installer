from types import SimpleNamespace

from src.core import iso_handler
from src.core.iso_handler import ISOHandler


def _sparse_iso(tmp_path, name="test.iso", cd001=False, label=b""):
    path = tmp_path / name
    with open(path, "wb") as fh:
        fh.truncate(101 * 1024 * 1024)
        if cd001:
            fh.seek(32768)
            fh.write(b"CD001")
        if label:
            fh.seek(32808)
            fh.write(label)
    return str(path)


def test_validate_rejects_file_without_iso_signature(tmp_path):
    handler = ISOHandler()
    ok, msg = handler.validate_iso(_sparse_iso(tmp_path))
    assert ok is False
    assert "ISO 9660" in msg


def test_validate_accepts_iso9660(tmp_path):
    handler = ISOHandler()
    ok, _ = handler.validate_iso(_sparse_iso(tmp_path, cd001=True))
    assert ok is True


def test_analyze_reads_volume_label(tmp_path, monkeypatch):
    monkeypatch.setattr(iso_handler.tools, "find_7z", lambda: None)
    info = ISOHandler().analyze_iso(_sparse_iso(tmp_path, cd001=True, label=b"UBUNTU 24.04"))
    assert info.label == "UBUNTU 24.04"


def test_no_7z_means_unknown_boot_flags_not_assumed(tmp_path, monkeypatch):
    monkeypatch.setattr(iso_handler.tools, "find_7z", lambda: None)
    info = ISOHandler().analyze_iso(_sparse_iso(tmp_path, name="ubuntu-24.04-amd64.iso", cd001=True))
    assert info.has_efi is False
    assert info.has_bios is False
    assert info.distro_name == "Ubuntu"
    assert info.distro_version == "24.04"
    assert info.arch == "x86_64"


def test_windows_7z_listing_with_backslashes(tmp_path, monkeypatch):
    monkeypatch.setattr(iso_handler.tools, "find_7z", lambda: "7z")
    listing = "EFI\\Boot\\bootx64.efi\nisolinux\\isolinux.bin\ncasper\\filesystem.squashfs\n"
    monkeypatch.setattr(
        iso_handler.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout=listing, returncode=0),
    )
    info = ISOHandler().analyze_iso(_sparse_iso(tmp_path, name="x.iso", cd001=True))
    assert info.has_efi is True
    assert info.has_bios is True
    assert info.distro_type == "casper"


def test_filename_parsing_avoids_substring_traps():
    handler = ISOHandler()

    from src.core.iso_handler import ISOInfo

    def parse_name(filename):
        info = ISOInfo(
            filepath=filename, filename=filename, size_bytes=0,
            distro_name="", distro_version="", arch="",
            has_efi=False, has_bios=False, distro_type="generic", label="",
        )
        handler._parse_filename(filename, info)
        return info

    assert parse_name("research-tools-2024.01-amd64.iso").distro_name == ""
    arch = parse_name("archlinux-2026.01.01-x86_64.iso")
    assert arch.distro_name == "Arch Linux"
    assert arch.distro_version != "26.01"
    mint = parse_name("linuxmint-21.3-cinnamon-64bit.iso")
    assert mint.distro_name == "Linux Mint"
    assert mint.distro_version == "21.3"
    pop = parse_name("pop-os_22.04_amd64.iso")
    assert pop.distro_name == "Pop!_OS"
    assert pop.distro_version == "22.04"


def test_filename_parsing_no_prefix_traps():
    from src.core.iso_handler import ISOInfo

    handler = ISOHandler()

    def parse_name(filename):
        info = ISOInfo(
            filepath=filename, filename=filename, size_bytes=0,
            distro_name="", distro_version="", arch="",
            has_efi=False, has_bios=False, distro_type="generic", label="",
        )
        handler._parse_filename(filename, info)
        return info

    assert parse_name("archive-manager-backup.iso").distro_name == ""
    assert parse_name("minty-fresh-theme.iso").distro_name == ""
    assert parse_name("archlinux-2026.01.01-x86_64.iso").distro_name == "Arch Linux"
    assert parse_name("linux-mint-21.3.iso").distro_name == "Linux Mint"
    assert parse_name("voidlinux-2026-x86_64.iso").distro_name == "Void Linux"


def test_layout_known_from_listing_with_squashfs(tmp_path, monkeypatch):
    monkeypatch.setattr(iso_handler.tools, "find_7z", lambda: "7z")
    listing = "casper\\filesystem.squashfs\n"
    monkeypatch.setattr(
        iso_handler.subprocess, "run",
        lambda *a, **k: SimpleNamespace(stdout=listing, returncode=0),
    )
    info = ISOHandler().analyze_iso(_sparse_iso(tmp_path, cd001=True))
    assert info.layout_known is True
    assert info.has_squashfs is True


def test_layout_known_without_squashfs_is_unsupported_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(iso_handler.tools, "find_7z", lambda: "7z")
    listing = "isolinux\\vmlinuz\nEFI\\Boot\\bootx64.efi\n"
    monkeypatch.setattr(
        iso_handler.subprocess, "run",
        lambda *a, **k: SimpleNamespace(stdout=listing, returncode=0),
    )
    info = ISOHandler().analyze_iso(_sparse_iso(tmp_path, cd001=True))
    assert info.layout_known is True
    assert info.has_squashfs is False


def test_layout_unknown_when_7z_listing_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(iso_handler.tools, "find_7z", lambda: "7z")
    monkeypatch.setattr(
        iso_handler.subprocess, "run",
        lambda *a, **k: SimpleNamespace(stdout="ERROR: not an archive", returncode=2),
    )
    info = ISOHandler().analyze_iso(_sparse_iso(tmp_path, cd001=True))
    assert info.layout_known is False
