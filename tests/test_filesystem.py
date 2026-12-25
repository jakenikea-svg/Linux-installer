import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from src.core import filesystem, tools
from src.core.filesystem import FilesystemInstaller, InstallConfig

ROOT_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def installer():
    return FilesystemInstaller()


# --- detection ---------------------------------------------------------------

def test_detect_distro_type(installer, tmp_path):
    (tmp_path / "casper").mkdir()
    assert installer.detect_distro_type(str(tmp_path)) == "casper"


def test_detect_distro_type_live(installer, tmp_path):
    (tmp_path / "live").mkdir()
    assert installer.detect_distro_type(str(tmp_path)) == "live"


def test_squashfs_prefers_distro_dir_over_iso_root(installer, tmp_path):
    (tmp_path / "filesystem.squashfs").write_text("stray")
    casper = tmp_path / "casper"
    casper.mkdir()
    (casper / "filesystem.squashfs").write_text("real")
    found = installer.find_squashfs(str(tmp_path), "casper")
    assert found == str(casper / "filesystem.squashfs")


def test_kernel_pairing_ignores_non_exact_names(installer, tmp_path):
    casper = tmp_path / "casper"
    casper.mkdir()
    (casper / "vmlinuz").write_text("kernel")
    (casper / "initrd").write_text("initrd")
    (casper / "linux-firmware.meta").write_text("ignore me")
    (casper / "vmlinuz.old").write_text("ignore me too")
    kernel, initrd = installer.find_kernel_initrd(str(tmp_path))
    assert kernel == str(casper / "vmlinuz")
    assert initrd == str(casper / "initrd")


def test_setup_kernel_copies_pair_and_fails_when_missing(installer, tmp_path):
    iso = tmp_path / "iso"
    (iso / "casper").mkdir(parents=True)
    (iso / "casper" / "vmlinuz").write_text("k")
    (iso / "casper" / "initrd").write_text("i")
    staging = tmp_path / "stage"
    ok, _ = installer.setup_kernel(str(iso), str(staging), "casper")
    assert ok is True
    assert (staging / "boot" / "vmlinuz").read_text() == "k"
    assert (staging / "boot" / "initrd.img").read_text() == "i"

    ok, msg = installer.setup_kernel(str(tmp_path / "empty"), str(staging), "casper")
    assert ok is False


# --- config generation ---------------------------------------------------------

def _stage(tmp_path):
    staging = tmp_path / "stage"
    (staging / "usr" / "share" / "zoneinfo" / "Europe").mkdir(parents=True)
    (staging / "usr" / "share" / "zoneinfo" / "Europe" / "London").write_text("tz")
    return staging


def test_generate_config_fstab_uses_real_uuids(installer, tmp_path):
    staging = _stage(tmp_path)
    config = InstallConfig(
        hostname="testbox", username="alice", password="password123",
        timezone="Europe/London", swap_size_mb=1024,
    )
    installer.generate_system_config(str(staging), config, ROOT_UUID, efi_uuid="AB12-CD34")

    fstab = (staging / "etc" / "fstab").read_text()
    assert f"UUID={ROOT_UUID} / ext4" in fstab
    assert "UUID=AB12-CD34 /boot/efi vfat" in fstab
    assert "/swapfile none swap sw 0 0" in fstab
    assert "PARTUUID=swap" not in fstab
    assert "PARTLABEL=" not in fstab

    assert (staging / "etc" / "hostname").read_text() == "testbox\n"
    assert (staging / "etc" / "timezone").read_text() == "Europe/London\n"
    assert os.readlink(staging / "etc" / "localtime") == "/usr/share/zoneinfo/Europe/London"
    assert "KEYMAP=us" in (staging / "etc" / "vconsole.conf").read_text()

    nm = staging / "etc" / "NetworkManager" / "system-connections" / "wired-auto.nmconnection"
    if os.name == "posix":
        assert nm.stat().st_mode & 0o777 == 0o600


def test_generate_config_omits_efi_entry_without_uuid(installer, tmp_path):
    staging = _stage(tmp_path)
    config = InstallConfig(password="password123", swap_size_mb=0)
    installer.generate_system_config(str(staging), config, ROOT_UUID)
    fstab = (staging / "etc" / "fstab").read_text()
    assert "/boot/efi" not in fstab
    assert "/swapfile" not in fstab


def test_firstboot_script_quotes_user_input(installer, tmp_path):
    staging = _stage(tmp_path)
    config = InstallConfig(
        username="alice",
        full_name='Alice $(touch /tmp/pwned) "Admin"',
        password="p'as$word123",
    )
    installer.setup_user(str(staging), config)
    script = (staging / "opt" / "linux-installer" / "firstboot.sh").read_text()
    # Every interpolated value must appear only shlex-quoted.
    import shlex

    assert shlex.quote(config.full_name) in script
    assert shlex.quote(config.password) in script
    assert f"-c {config.full_name}" not in script  # never unquoted
    assert "rm -f" in script and "firstboot.sh" in script  # self-cleans the password


def test_config_validate_rejects_shell_metachars():
    from src.core.validation import ValidationError

    config = InstallConfig(username='alice"; reboot', password="password123")
    with pytest.raises(ValidationError):
        config.validate()
    config2 = InstallConfig(password="")
    with pytest.raises(ValidationError):
        config2.validate()


def test_create_swapfile_sparse(installer, tmp_path):
    staging = _stage(tmp_path)
    path = installer.create_swapfile(str(staging), 64)
    assert os.path.getsize(path) == 64 * 1024 * 1024


# --- ext4 image -----------------------------------------------------------------

def _mkfs():
    found = shutil.which("mkfs.ext4")
    if not found:
        for cand in ("/sbin/mkfs.ext4", "/usr/sbin/mkfs.ext4"):
            if os.path.exists(cand):
                return cand
    return found


@pytest.mark.skipif(not _mkfs(), reason="mkfs.ext4 not available")
def test_create_ext4_image_roundtrip(installer, tmp_path):
    staging = _stage(tmp_path)
    (staging / "hello.txt").parent.mkdir(parents=True, exist_ok=True)
    (staging / "hello.txt").write_text("hello ext4")
    image = tmp_path / "root.img"
    ok, msg = installer.create_ext4_image(
        str(staging), str(image), 32 * 1024 * 1024, label="LINUXROOT", uuid=ROOT_UUID,
    )
    assert ok is True, msg
    assert image.stat().st_size > 0
    dumpe2fs = shutil.which("dumpe2fs") or "/usr/sbin/dumpe2fs"
    out = subprocess.run([dumpe2fs, "-h", str(image)], capture_output=True, text=True)
    assert ROOT_UUID in out.stdout


def test_create_ext4_image_wsl_translation(monkeypatch, installer, tmp_path):
    monkeypatch.setattr(tools, "find_mkfs_ext4", lambda: None)
    monkeypatch.setattr(tools, "wsl_available", lambda: "wsl.exe")
    monkeypatch.setattr(sys, "platform", "win32")
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(filesystem.subprocess, "run", fake_run)
    staging = _stage(tmp_path)
    ok, _ = installer.create_ext4_image(
        str(staging), str(tmp_path / "r.img"), 16 * 1024 * 1024, uuid=ROOT_UUID,
    )
    assert ok is True
    cmd = seen["cmd"]
    assert cmd[0] == "wsl.exe"
    assert cmd[1:4] == ["-e", "sh", "-lc"]
    script = cmd[4]
    # Staging is copied to WSL-native storage before mkfs (the /mnt/c 9p
    # share mangles symlinks and is slow), then the image is copied back.
    assert "cp -a" in script
    assert "mkfs.ext4" in script
    assert ROOT_UUID in script
    assert str(staging) in script  # already a WSL path: passed through
    assert script.index("cp -a") < script.index("mkfs.ext4")


def test_create_ext4_image_missing_tool_fails(monkeypatch, installer, tmp_path):
    monkeypatch.setattr(tools, "find_mkfs_ext4", lambda: None)
    monkeypatch.setattr(tools, "wsl_available", lambda: None)
    ok, msg = installer.create_ext4_image(str(tmp_path), str(tmp_path / "r.img"), 16 * 1024 * 1024)
    assert ok is False
    assert "mkfs.ext4" in msg or "WSL" in msg


# --- assembly -------------------------------------------------------------------

def _fake_7z_factory(calls, *, with_squashfs=True, fail=False, squashfs_rc=0, squashfs_etc=True):
    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        if "unsquashfs" in str(cmd[0]):
            dest = cmd[cmd.index("-d") + 1]
            etc = os.path.join(dest, "etc")
            os.makedirs(etc, exist_ok=True)
            with open(os.path.join(etc, "os-release"), "w") as fh:
                fh.write("ID=test\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        target = cmd[2]
        out_arg = next(a for a in cmd if a.startswith("-o"))
        out_dir = out_arg[2:]
        if target.endswith(".squashfs"):
            if squashfs_etc:
                etc = os.path.join(out_dir, "etc")
                os.makedirs(etc, exist_ok=True)
                with open(os.path.join(etc, "os-release"), "w") as fh:
                    fh.write("ID=test\n")
            return SimpleNamespace(returncode=squashfs_rc, stdout="", stderr="")
        # ISO extraction
        casper = os.path.join(out_dir, "casper")
        os.makedirs(casper, exist_ok=True)
        if with_squashfs:
            with open(os.path.join(casper, "filesystem.squashfs"), "wb") as fh:
                fh.write(b"SQUASH")
        with open(os.path.join(casper, "vmlinuz"), "wb") as fh:
            fh.write(b"K")
        with open(os.path.join(casper, "initrd"), "wb") as fh:
            fh.write(b"I")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake_run


def test_assemble_rootfs_end_to_end(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    calls = []
    monkeypatch.setattr(filesystem.subprocess, "run", _fake_7z_factory(calls))
    staging = tmp_path / "stage"
    ok, msg, distro = installer.assemble_rootfs("fake.iso", str(staging))
    assert ok is True, msg
    assert distro == "casper"
    assert (staging / "etc" / "os-release").exists()
    assert (staging / "boot" / "vmlinuz").exists()
    assert (staging / "boot" / "initrd.img").exists()


def test_assemble_rootfs_unsupported_without_squashfs(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    monkeypatch.setattr(filesystem.subprocess, "run", _fake_7z_factory([], with_squashfs=False))
    ok, msg, _ = installer.assemble_rootfs("fake.iso", str(tmp_path / "stage"))
    assert ok is False
    assert "squashfs" in msg.lower()


def test_assemble_rootfs_7z_failure_is_fatal(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    monkeypatch.setattr(filesystem.subprocess, "run", _fake_7z_factory([], fail=True))
    ok, msg, _ = installer.assemble_rootfs("fake.iso", str(tmp_path / "stage"))
    assert ok is False


def test_assemble_rootfs_missing_7z(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: None)
    ok, msg, _ = installer.assemble_rootfs("fake.iso", str(tmp_path / "stage"))
    assert ok is False
    assert "7-Zip" in msg or "7z" in msg


def test_dir_size(installer, tmp_path):
    (tmp_path / "a.bin").write_bytes(b"x" * 100)
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.bin").write_bytes(b"y" * 50)
    assert installer.dir_size(str(tmp_path)) == 150


def test_verify_ext4_image_and_integration(installer, tmp_path, monkeypatch):
    from src.core.filesystem import verify_ext4_image
    from src.core.grub_installer import GrubInstaller

    if not _mkfs() or not (shutil.which("debugfs") or os.path.exists("/usr/sbin/debugfs")):
        pytest.skip("mkfs.ext4/debugfs not available")

    # Assemble a full staging tree with the fake 7-Zip (mkfs/debugfs still real).
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    _fake = _fake_7z_factory([])
    _real_run = subprocess.run

    def _dispatch(cmd, **kwargs):
        if "mkfs" in os.path.basename(str(cmd[0])) or "debugfs" in os.path.basename(str(cmd[0])):
            return _real_run(cmd, **kwargs)
        return _fake(cmd, **kwargs)

    monkeypatch.setattr(filesystem.subprocess, "run", _dispatch)
    staging = tmp_path / "stage"
    ok, msg, _ = installer.assemble_rootfs("fake.iso", str(staging))
    assert ok is True, msg

    config = InstallConfig(
        hostname="imgtest", username="alice", password="password123", swap_size_mb=16,
    )
    installer.generate_system_config(str(staging), config, ROOT_UUID, efi_uuid="AB12-CD34")
    GrubInstaller().write_grub_cfg(staging / "boot" / "grub", ROOT_UUID)
    installer.create_swapfile(str(staging), 16)

    image = tmp_path / "root.img"
    ok, _uuid = installer.create_ext4_image(
        str(staging), str(image), 64 * 1024 * 1024, label="LINUXROOT", uuid=ROOT_UUID,
    )
    assert ok is True

    # The image itself must contain the boot-critical files, pre-write.
    ok, msg = verify_ext4_image(str(image), ROOT_UUID)
    assert ok is True, msg

    ok, _ = verify_ext4_image(str(image), "99999999-8888-7777-6666-555555555555")
    assert ok is False  # wrong UUID must be caught


def test_tool_status_includes_debugfs():
    assert "debugfs" in tools.tool_status()


# --- broader ISO layouts (fedora nested, suse, generic deep search) ------------

def test_detect_distro_fedora(installer, tmp_path):
    (tmp_path / "LiveOS").mkdir()
    assert installer.detect_distro_type(str(tmp_path)) == "fedora"


def test_find_squashfs_fedora_squashfs_img(installer, tmp_path):
    liveos = tmp_path / "LiveOS"
    liveos.mkdir()
    (liveos / "squashfs.img").write_bytes(b"S")
    assert installer.find_squashfs(str(tmp_path), "fedora") == str(liveos / "squashfs.img")


def test_find_squashfs_suse_root_file(installer, tmp_path):
    boot = tmp_path / "boot" / "x86_64"
    boot.mkdir(parents=True)
    (boot / "root").write_bytes(b"S")
    assert installer.find_squashfs(str(tmp_path), "suse") == str(boot / "root")


def test_find_squashfs_generic_deep_search(installer, tmp_path):
    deep = tmp_path / "images" / "live"
    deep.mkdir(parents=True)
    (deep / "filesystem.squashfs").write_bytes(b"S")
    assert installer.find_squashfs(str(tmp_path), "generic") == str(deep / "filesystem.squashfs")


def test_kernel_pairing_accepts_numbered_vmlinuz_but_not_vmlinuz_old(installer, tmp_path):
    d = tmp_path / "LiveOS"
    d.mkdir()
    (d / "vmlinuz0").write_text("k")
    (d / "initrd0.img").write_text("i")
    (d / "vmlinuz.old").write_text("ignore")
    kernel, initrd = installer.find_kernel_initrd(str(tmp_path))
    assert kernel == str(d / "vmlinuz0")
    assert initrd == str(d / "initrd0.img")


def test_setup_kernel_fedora_pair(installer, tmp_path):
    iso = tmp_path / "iso"
    liveos = iso / "LiveOS"
    liveos.mkdir(parents=True)
    (liveos / "vmlinuz0").write_text("k")
    (liveos / "initrd0.img").write_text("i")
    staging = tmp_path / "stage"
    ok, _ = installer.setup_kernel(str(iso), str(staging), "fedora")
    assert ok is True
    assert (staging / "boot" / "vmlinuz").read_text() == "k"
    assert (staging / "boot" / "initrd.img").read_text() == "i"


def _fake_7z_fedora(calls):
    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "unsquashfs" in str(cmd[0]):
            dest = cmd[cmd.index("-d") + 1]
            with open(os.path.join(dest, "rootfs.img"), "wb") as fh:
                fh.write(b"EXT4IMG")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "debugfs" in str(cmd[0]):
            return SimpleNamespace(returncode=1, stdout="", stderr="not a real ext4 image")
        target = cmd[2]
        out_dir = next(a for a in cmd if a.startswith("-o"))[2:]
        if target.endswith("squashfs.img"):
            # Fedora layout: the squashfs wraps an ext4 rootfs.img.
            with open(os.path.join(out_dir, "rootfs.img"), "wb") as fh:
                fh.write(b"EXT4IMG")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if target.endswith("rootfs.img"):
            etc = os.path.join(out_dir, "etc")
            os.makedirs(etc, exist_ok=True)
            with open(os.path.join(etc, "os-release"), "w") as fh:
                fh.write("ID=fedora\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        # ISO extraction
        liveos = os.path.join(out_dir, "LiveOS")
        os.makedirs(liveos, exist_ok=True)
        with open(os.path.join(liveos, "squashfs.img"), "wb") as fh:
            fh.write(b"SQUASH")
        with open(os.path.join(liveos, "vmlinuz0"), "wb") as fh:
            fh.write(b"K")
        with open(os.path.join(liveos, "initrd0.img"), "wb") as fh:
            fh.write(b"I")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake_run


def test_assemble_rootfs_fedora_nested_image(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    monkeypatch.setattr(filesystem.subprocess, "run", _fake_7z_fedora([]))
    staging = tmp_path / "stage"
    ok, msg, distro = installer.assemble_rootfs("fedora.iso", str(staging))
    assert ok is True, msg
    assert distro == "fedora"
    assert (staging / "etc" / "os-release").read_text() == "ID=fedora\n"
    assert (staging / "boot" / "vmlinuz").exists()
    assert (staging / "boot" / "initrd.img").exists()
    assert not (staging / "rootfs.img").exists()


# --- extraction tolerance (found by sandbox E2E with real 7-Zip) ----------------
# Modern 7-Zip refuses absolute symlinks ("Dangerous link path") and exits 2
# while still extracting the rest of the tree. That must not abort installs.

def test_assemble_tolerates_7z_squashfs_link_errors(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    monkeypatch.setattr(tools, "find_unsquashfs", lambda: None)
    monkeypatch.setattr(filesystem.subprocess, "run", _fake_7z_factory([], squashfs_rc=2))
    staging = tmp_path / "stage"
    ok, msg, _ = installer.assemble_rootfs("fake.iso", str(staging))
    assert ok is True, msg
    assert (staging / "etc/os-release").exists()


def test_assemble_fails_when_squashfs_extraction_produces_nothing(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    monkeypatch.setattr(tools, "find_unsquashfs", lambda: None)
    monkeypatch.setattr(
        filesystem.subprocess, "run",
        _fake_7z_factory([], squashfs_rc=2, squashfs_etc=False),
    )
    ok, msg, _ = installer.assemble_rootfs("fake.iso", str(tmp_path / "stage"))
    assert ok is False
    assert "root filesystem" in msg


def test_assemble_prefers_unsquashfs_when_available(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    monkeypatch.setattr(tools, "find_unsquashfs", lambda: "/usr/bin/unsquashfs")
    calls = []
    monkeypatch.setattr(filesystem.subprocess, "run", _fake_7z_factory(calls))
    staging = tmp_path / "stage"
    ok, msg, _ = installer.assemble_rootfs("fake.iso", str(staging))
    assert ok is True, msg
    assert any("unsquashfs" in str(c[0]) for c in calls)
    assert not any(
        str(c[2]).endswith(".squashfs") for c in calls if "unsquashfs" not in str(c[0])
    )
