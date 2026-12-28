import os
import shlex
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


class _FakePopen:
    """Minimal Popen stand-in delegating to a fake_run(cmd) callable."""

    def __init__(self, fake_run):
        self._fake_run = fake_run

    def __call__(self, cmd, **kwargs):
        result = self._fake_run(cmd)

        class Proc:
            def __init__(self):
                self.returncode = result.returncode

            def communicate(self, timeout=None):
                return (getattr(result, "stdout", "") or "", getattr(result, "stderr", "") or "")

            def poll(self):
                return self.returncode

            def kill(self):
                pass

            def terminate(self):
                pass

        return Proc()


def _patch_fake_proc(monkeypatch, fake_run):
    monkeypatch.setattr(filesystem.subprocess, "run", fake_run)
    monkeypatch.setattr(filesystem.subprocess, "Popen", _FakePopen(fake_run))


def test_firstboot_script_quotes_user_input(installer, tmp_path):
    staging = _stage(tmp_path)
    config = InstallConfig(
        username="alice",
        full_name='Alice $(touch /tmp/pwned) "Admin"',
        password="p'as$word123",
    )
    installer.setup_user(str(staging), config)
    setup_path = staging / "opt" / "linux-installer" / "firstboot.sh"
    script = setup_path.read_text()
    # The plaintext password must never be baked into the image; only a
    # $6$ hash in a root-only, trap-deleted script.
    assert config.password not in script
    assert "$6$" in script and "usermod -p" in script
    assert shlex.quote(config.full_name) in script
    assert f"-c {config.full_name}" not in script  # never unquoted
    assert "trap" in script and "firstboot.sh" in script  # self-cleans on any exit
    if os.name == "posix":
        assert setup_path.stat().st_mode & 0o777 == 0o600
    # Password is set unconditionally (not only inside the useradd branch):
    # pre-existing live accounts must still get the requested password.
    assert script.index("usermod -p") > script.index("fi")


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

    _patch_fake_proc(monkeypatch, fake_run)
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
    # POSIX tmp paths pass through unchanged; a real Windows tmp path
    # (C:\...) is translated to its /mnt/c/... WSL form.
    assert str(staging) in script or tools.win_path_to_wsl(str(staging)) in script
    assert script.index("cp -a") < script.index("mkfs.ext4")


def test_create_ext4_image_missing_tool_fails(monkeypatch, installer, tmp_path):
    monkeypatch.setattr(tools, "find_mkfs_ext4", lambda: None)
    monkeypatch.setattr(tools, "wsl_available", lambda: None)
    ok, msg = installer.create_ext4_image(str(tmp_path), str(tmp_path / "r.img"), 16 * 1024 * 1024)
    assert ok is False
    assert "mkfs.ext4" in msg or "WSL" in msg


# --- assembly -------------------------------------------------------------------

def _fake_7z_factory(calls, *, with_squashfs=True, fail=False):
    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        if not any(a.startswith("-o") for a in cmd):
            # Not a 7z invocation (e.g. the WSL `command -v unsquashfs`
            # probe on a real Windows host): report "not found" so the
            # caller falls back to the 7z extraction path under test.
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        target = cmd[2]
        out_arg = next(a for a in cmd if a.startswith("-o"))
        out_dir = out_arg[2:]
        if target.endswith(".squashfs"):
            etc = os.path.join(out_dir, "etc")
            os.makedirs(etc, exist_ok=True)
            with open(os.path.join(etc, "os-release"), "w") as fh:
                fh.write("ID=test\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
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
    _patch_fake_proc(monkeypatch, _fake_7z_factory(calls))
    staging = tmp_path / "stage"
    ok, msg, distro = installer.assemble_rootfs("fake.iso", str(staging))
    assert ok is True, msg
    assert distro == "casper"
    assert (staging / "etc" / "os-release").exists()
    assert (staging / "boot" / "vmlinuz").exists()
    assert (staging / "boot" / "initrd.img").exists()


def test_assemble_rootfs_unsupported_without_squashfs(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    _patch_fake_proc(monkeypatch, _fake_7z_factory([], with_squashfs=False))
    ok, msg, _ = installer.assemble_rootfs("fake.iso", str(tmp_path / "stage"))
    assert ok is False
    assert "squashfs" in msg.lower()


def test_assemble_rootfs_7z_failure_is_fatal(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "find_7z", lambda: "/usr/bin/7z")
    _patch_fake_proc(monkeypatch, _fake_7z_factory([], fail=True))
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


def test_config_repr_hides_password():
    config = InstallConfig(password="hunter2secret")
    assert "hunter2secret" not in repr(config)


def test_generate_config_symlink_etc_cannot_escape_staging(installer, tmp_path):
    staging = _stage(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    os.symlink(victim, staging / "etc")
    config = InstallConfig(username="alice", password="password123")
    installer.generate_system_config(str(staging), config, ROOT_UUID, efi_uuid="AB12-CD34")
    assert not (victim / "fstab").exists()
    assert (staging / "etc" / "fstab").is_file()
    assert not (staging / "etc").is_symlink()


def test_swapfile_symlink_is_replaced_not_followed(installer, tmp_path):
    staging = _stage(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    os.symlink(victim, staging / "swapfile")
    installer.create_swapfile(str(staging), 1)
    assert victim.read_text() == "keep me"
    assert not (staging / "swapfile").is_symlink()
    assert (staging / "swapfile").stat().st_size == 1024 * 1024


def test_setup_kernel_symlink_destination_not_followed(installer, tmp_path):
    iso = tmp_path / "iso"
    (iso / "casper").mkdir(parents=True)
    (iso / "casper" / "vmlinuz").write_text("k")
    (iso / "casper" / "initrd").write_text("i")
    staging = tmp_path / "stage"
    boot = staging / "boot"
    boot.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    os.symlink(victim, boot / "vmlinuz")
    ok, _ = installer.setup_kernel(str(iso), str(staging), "casper")
    assert ok is True
    assert victim.read_text() == "keep me"
    assert (boot / "vmlinuz").read_text() == "k"


def test_generate_config_deliveifies_machine_id_and_host_keys(installer, tmp_path):
    staging = _stage(tmp_path)
    etc = staging / "etc"
    (etc / "ssh").mkdir(parents=True)
    (etc / "machine-id").write_text("cloned-id\n")
    (etc / "ssh" / "ssh_host_rsa_key").write_text("private")
    (staging / "var" / "lib" / "dbus").mkdir(parents=True)
    (staging / "var" / "lib" / "dbus" / "machine-id").write_text("cloned-id\n")
    config = InstallConfig(username="alice", password="password123")
    installer.generate_system_config(str(staging), config, ROOT_UUID, efi_uuid="AB12-CD34")
    assert (etc / "machine-id").read_text() == "uninitialized\n"
    assert not (etc / "ssh" / "ssh_host_rsa_key").exists()
    assert (staging / "boot" / "efi").is_dir()


def test_network_nm_uuid_and_networkd_only_selection(installer, tmp_path):
    staging = _stage(tmp_path)
    wants = staging / "etc" / "systemd" / "system" / "multi-user.target.wants"
    wants.mkdir(parents=True)
    os.symlink("/", wants / "NetworkManager.service")
    config = InstallConfig(username="alice", password="password123")
    installer.generate_system_config(str(staging), config, ROOT_UUID)
    nm = staging / "etc" / "NetworkManager" / "system-connections" / "wired-auto.nmconnection"
    assert "uuid=" in nm.read_text()
    assert not (staging / "etc" / "systemd" / "network" / "20-wired.network").exists()

    staging2 = _stage(tmp_path / "two")
    wants2 = staging2 / "etc" / "systemd" / "system" / "multi-user.target.wants"
    wants2.mkdir(parents=True)
    os.symlink("/", wants2 / "systemd-networkd.service")
    installer.generate_system_config(str(staging2), config, ROOT_UUID)
    assert (staging2 / "etc" / "systemd" / "network" / "20-wired.network").exists()
    assert not (staging2 / "etc" / "NetworkManager" / "system-connections" / "wired-auto.nmconnection").exists()


def test_sha512_crypt_known_vectors():
    # Drepper sha512crypt spec vectors (verified against glibc crypt).
    from src.core.filesystem import sha512_crypt

    assert sha512_crypt("Hello world!", "saltstring") == (
        "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEdFCoEOfaS35inz1"
    )
    assert sha512_crypt("password", "salt") == (
        "$6$salt$IxDD3jeSOb5eB1CX5LBsqZFVkJdido3OUILO5Ifz5iwMuTS4XMS130MTSuDDl3aCI6WouIL9AjRbLCelDCy.g."
    )
    assert sha512_crypt("password123", "abcdefghijklmnop") == (
        "$6$abcdefghijklmnop$d7uhpfHrIKSLTOzTKRLBboNGOi5oZOHPPjFPcu09gKhzbhQta8CHqSzotrcYTTUT8uGNjizJQjyydMajlq7QV1"
    )


def test_sha512_crypt_salt_is_truncated_to_16():
    from src.core.filesystem import sha512_crypt

    assert sha512_crypt("pw", "abcdefghijklmnopqrs") == sha512_crypt("pw", "abcdefghijklmnop")


def test_hash_password_pure_python_no_crypt_module():
    from src.core import filesystem

    hashed = filesystem.hash_password("password123")
    assert hashed is not None and hashed.startswith("$6$")
    assert filesystem.hash_password("") is None
    # Deterministic re-hash of the same salt matches (round-trip sanity).
    salt = hashed.split("$")[2]
    assert filesystem.sha512_crypt("password123", salt) == hashed
