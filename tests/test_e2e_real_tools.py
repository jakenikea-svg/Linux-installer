"""End-to-end tests with REAL disk tools (7-Zip, mksquashfs, mkfs.ext4, debugfs).

These build genuine fixture ISOs (pycdlib + mksquashfs) and run the real
assembly pipeline — ISO extraction, squashfs handling (including Fedora's
nested rootfs.img via debugfs), ext4 imaging, GRUB install onto a simulated
shared ESP, and raw writing to a temp "partition" file. Only Windows-only
seams (diskpart, WMI finders, drive letters) are faked.

Skipped unless all tools are present (CI installs 7-Zip/mksquashfs/pycdlib
nowhere, so this module is inert there). Set LINUX_INSTALLER_E2E_TOOLS to a
directory containing 7z/mksquashfs binaries to use non-PATH builds.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pycdlib = pytest.importorskip("pycdlib")

from src.core import tools as core_tools  # noqa: E402
from src.core.disk_manager import DiskDevice  # noqa: E402
from src.core.filesystem import FilesystemInstaller, InstallConfig, verify_ext4_image  # noqa: E402
from src.core.grub_installer import GrubInstaller  # noqa: E402
from src.core.install_engine import InstallEngine  # noqa: E402
from src.core.raw_writer import FileRawWriter  # noqa: E402


def _find_tool(name):
    override_dir = os.environ.get("LINUX_INSTALLER_E2E_TOOLS", "")
    if override_dir:
        candidate = Path(override_dir) / name
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


SEVEN_Z = _find_tool("7z") or _find_tool("7zz")
MKSQUASHFS = _find_tool("mksquashfs")
_tools_dir = os.environ.get("LINUX_INSTALLER_E2E_TOOLS", "")
if _tools_dir:
    # tools.find_7z/find_unsquashfs resolve via PATH at call time.
    os.environ["PATH"] = _tools_dir + os.pathsep + os.environ.get("PATH", "")
MKFS = core_tools.find_mkfs_ext4()
DEBUGFS = core_tools.find_debugfs()

pytestmark = pytest.mark.skipif(
    not all([SEVEN_Z, MKSQUASHFS, MKFS, DEBUGFS]),
    reason="requires real 7z, mksquashfs, mkfs.ext4 and debugfs (set LINUX_INSTALLER_E2E_TOOLS)",
)


def _run(cmd):
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert result.returncode == 0, f"{cmd[0]} failed:\n{result.stdout[-1500:]}\n{result.stderr[-1500:]}"
    return result


def _make_rootfs_tree(base: Path, distro_id: str):
    (base / "etc").mkdir(parents=True)
    (base / "etc/os-release").write_text(
        f'NAME="{distro_id}"\nID={distro_id}\nPRETTY_NAME="Test {distro_id}"\n')
    (base / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/bash\n")
    (base / "usr/bin").mkdir(parents=True)
    (base / "usr/bin/hello").write_text("#!/bin/sh\necho hello\n")
    os.chmod(base / "usr/bin/hello", 0o755)
    os.symlink("/usr/bin/hello", base / "usr/bin/hi")
    (base / "boot").mkdir(exist_ok=True)


def _write_iso(work: Path, isotree: Path, vol_ident: str) -> Path:
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09", vol_ident=vol_ident)
    entries = sorted(isotree.rglob("*"),
                     key=lambda p: (len(p.relative_to(isotree).parts), str(p)))
    for path in entries:
        iso_path = "/" + "/".join(part.upper() for part in path.relative_to(isotree).parts)
        if path.is_dir():
            iso.add_directory(iso_path=iso_path, rr_name=path.name)
        else:
            iso.add_file(str(path), iso_path=iso_path, rr_name=path.name)
    out = work / f"{vol_ident.lower()}.iso"
    iso.write(str(out))
    iso.close()
    # validate_iso() requires >= 100 MB; pad sparsely (readers ignore it).
    with open(out, "r+b") as fh:
        fh.truncate(101 * 1024 * 1024)
    return out


@pytest.fixture(scope="module")
def fedora_iso(tmp_path_factory):
    work = tmp_path_factory.mktemp("fedora")
    tree = work / "tree"
    _make_rootfs_tree(tree, "fedora")
    rootfs_img = work / "rootfs.img"
    _run([MKFS, "-q", "-d", str(tree), str(rootfs_img), "16384"])  # 64 MiB ext4
    wrap = work / "wrap"
    wrap.mkdir()
    (wrap / "rootfs.img").write_bytes(rootfs_img.read_bytes())
    squash = work / "squashfs.img"
    _run([MKSQUASHFS, str(wrap), str(squash), "-noappend"])
    isotree = work / "iso"
    (isotree / "LiveOS").mkdir(parents=True)
    (isotree / "syslinux").mkdir()
    (isotree / "EFI/BOOT").mkdir(parents=True)
    (isotree / "LiveOS/squashfs.img").write_bytes(squash.read_bytes())
    (isotree / "LiveOS/vmlinuz0").write_bytes(b"FAKE-KERNEL-FEDORA")
    (isotree / "LiveOS/initrd0.img").write_bytes(b"FAKE-INITRD-FEDORA")
    (isotree / "syslinux/vmlinuz").write_bytes(b"FAKE-KERNEL-FEDORA")
    (isotree / "syslinux/initrd.img").write_bytes(b"FAKE-INITRD-FEDORA")
    (isotree / "EFI/BOOT/grubx64.efi").write_bytes(b"GRUB-EFI-DUMMY")
    return _write_iso(work, isotree, "FEDORA-E2E")


@pytest.fixture(scope="module")
def casper_iso(tmp_path_factory):
    work = tmp_path_factory.mktemp("casper")
    tree = work / "tree"
    _make_rootfs_tree(tree, "ubuntu")
    squash = work / "filesystem.squashfs"
    _run([MKSQUASHFS, str(tree), str(squash), "-noappend"])
    isotree = work / "iso"
    (isotree / "casper").mkdir(parents=True)
    (isotree / "EFI/BOOT").mkdir(parents=True)
    (isotree / "casper/filesystem.squashfs").write_bytes(squash.read_bytes())
    (isotree / "casper/vmlinuz").write_bytes(b"FAKE-KERNEL-UBUNTU")
    (isotree / "casper/initrd").write_bytes(b"FAKE-INITRD-UBUNTU")
    (isotree / "EFI/BOOT/grubx64.efi").write_bytes(b"GRUB-EFI-DUMMY")
    return _write_iso(work, isotree, "UBUNTU-E2E")


def _assemble(iso_path, staging):
    inst = FilesystemInstaller()
    if SEVEN_Z:
        # Point the app at the exact binary under test.
        orig = core_tools.find_7z
        core_tools.find_7z = lambda: SEVEN_Z
        try:
            return inst.assemble_rootfs(str(iso_path), str(staging))
        finally:
            core_tools.find_7z = orig
    return inst.assemble_rootfs(str(iso_path), str(staging))


def test_assemble_fedora_nested_rootfs_real_tools(fedora_iso, tmp_path):
    stage = tmp_path / "stage"
    ok, msg, distro = _assemble(fedora_iso, stage)
    assert ok is True, msg
    assert distro == "fedora"
    assert "ID=fedora" in (stage / "etc/os-release").read_text()
    assert not (stage / "rootfs.img").exists()
    assert (stage / "boot/vmlinuz").exists()
    assert (stage / "boot/initrd.img").exists()
    assert (stage / "usr/bin/hi").is_symlink()


def test_assemble_casper_real_tools(casper_iso, tmp_path):
    stage = tmp_path / "stage"
    ok, msg, distro = _assemble(casper_iso, stage)
    assert ok is True, msg
    assert distro == "casper"
    assert "ID=ubuntu" in (stage / "etc/os-release").read_text()
    assert (stage / "boot/vmlinuz").read_bytes() == b"FAKE-KERNEL-UBUNTU"
    assert (stage / "usr/bin/hi").is_symlink()


def test_engine_dualboot_real_tools(fedora_iso, tmp_path):
    esp = tmp_path / "esp"
    win_boot = esp / "EFI/Microsoft/Boot"
    win_boot.mkdir(parents=True)
    (win_boot / "bootmgfw.efi").write_bytes(b"WIN-BOOTMGFW-SENTINEL")
    assets = tmp_path / "assets/grub"
    (assets / "x86_64-efi").mkdir(parents=True)
    (assets / "grubx64.efi").write_bytes(b"GRUB-EFI-ASSET")
    (assets / "x86_64-efi/normal.mod").write_text("mod")
    (assets / "unicode.pf2").write_bytes(b"font")

    rootpart = tmp_path / "root-partition.img"
    rootpart.write_bytes(b"\x00" * (2 * 1024 * 1024))
    state = {"partitioned": False}

    def partitioner(disk, boot_mode, config, log):
        state["partitioned"] = True
        return True, "partitioned (fake)"

    def letter_finder(idx):
        return ["C:", str(rootpart)] if state["partitioned"] else ["C:"]

    class EngineNoMin(InstallEngine):
        # Test-only: relax the 8 GB Linux floor (sandbox image is smaller);
        # every other validation runs for real.
        def _validate_dualboot(self):
            saved = self.dualboot_size_mb
            self.dualboot_size_mb = 16 * 1024
            try:
                return super()._validate_dualboot()
            finally:
                self.dualboot_size_mb = saved

    disk = DiskDevice(
        index=0, device_id=r"\\.\PhysicalDrive0", drive_letter="C:", label="Windows",
        size_bytes=128 * 1024**3, model="Test NVMe", vendor="", media_type="Internal",
        bus_type="NVMe", filesystem="NTFS", partition_style="GPT",
        is_removable=False, is_system=True)
    orig_find_7z = core_tools.find_7z
    core_tools.find_7z = lambda: SEVEN_Z
    try:
        eng = EngineNoMin(
            iso_path=str(fedora_iso), target_disk=disk, boot_mode="uefi",
            install_config=InstallConfig(
                hostname="testbox", username="alice", password="password123",
                timezone="Europe/London", swap_size_mb=0),
            install_mode="dualboot", dualboot_size_mb=4096,
            partitioner=partitioner,
            grub_factory=lambda: GrubInstaller(boot_mode="uefi", assets_dir=str(assets)),
            volume_writer_factory=lambda letter: FileRawWriter(str(rootpart), mode="r+b"),
            disk_writer_factory=lambda idx: FileRawWriter(str(rootpart), mode="r+b"),
            letter_finder=letter_finder,
            windows_partition_finder=lambda idx: (3, 100 * 1024**3),
            esp_letter_finder=lambda idx: str(esp),
            volume_serial_reader=lambda letter: 0x1234ABCD,
            require_admin=False)
        ok, msg = eng.run()
    finally:
        core_tools.find_7z = orig_find_7z
    assert ok is True, msg

    head = rootpart.read_bytes()[:2048]
    assert head[1080:1082] == b"\x53\xef"  # ext4 magic
    assert (esp / "EFI/Boot/BOOTX64.EFI").read_bytes() == b"GRUB-EFI-ASSET"
    assert (win_boot / "bootmgfw.efi").read_bytes() == b"WIN-BOOTMGFW-SENTINEL"
    cfg = (esp / "grub/grub.cfg").read_text()
    assert f"root=UUID={eng.root_uuid}" in cfg
    assert "bootmgfw.efi" in cfg

    def debugfs_cat(path):
        r = subprocess.run([DEBUGFS, "-R", f"cat {path}", str(rootpart)],
                           capture_output=True, text=True)
        return r.stdout

    fstab = debugfs_cat("/etc/fstab")
    assert eng.root_uuid in fstab
    assert "1234-ABCD" in fstab
    assert "ID=fedora" in debugfs_cat("/etc/os-release")
    # The built image passes the production verification gate as well.
    img_ok, img_msg = verify_ext4_image(str(rootpart), eng.root_uuid)
    assert img_ok is True, img_msg
    assert sys.platform != "win32"  # real-tools tests are POSIX-only by construction
