"""
Filesystem assembly & OS installation.

Pipeline (see install_engine):
  1. Extract the ISO to a private temp dir (7-Zip).
  2. Extract its squashfs root filesystem into a *staging* directory,
     where POSIX semantics (symlinks, modes) are preserved.
  3. Copy the paired kernel/initrd into ``<staging>/boot``.
  4. Generate config (fstab with real UUIDs, hostname, timezone, user...).
  5. Build an ext4 image of the staging tree (mkfs.ext4, native or WSL2)
     that the engine writes raw to the root partition.

Unsupported ISO layouts (no squashfs rootfs) fail explicitly instead of
copying live-media contents and calling it an install.
"""

import hashlib
import os
import secrets
import shlex
import shutil
import string
import subprocess
import sys
import tempfile
import time
import uuid as uuid_module
from collections.abc import Callable
from dataclasses import dataclass, field

from . import tools
from .validation import validate_settings


@dataclass
class InstallConfig:
    """Configuration for the OS installation."""

    hostname: str = "linux"
    username: str = "user"
    full_name: str = "Linux User"
    password: str = field(default="", repr=False)
    timezone: str = "UTC"
    locale: str = "en_US.UTF-8"
    keyboard_layout: str = "us"
    swap_size_mb: int = 2048
    efi_size_mb: int = 512

    def validate(self) -> dict:
        """Validate and normalize the user-editable fields."""
        values = validate_settings(
            self.hostname, self.username, self.password, timezone=self.timezone,
        )
        self.hostname = values["hostname"]
        self.username = values["username"]
        self.password = values["password"]
        self.timezone = values["timezone"]
        if self.swap_size_mb < 0:
            raise ValueError("swap_size_mb must not be negative.")
        if self.efi_size_mb < 100:
            raise ValueError("efi_size_mb must be at least 100.")
        return values


_KERNEL_NAMES = {"vmlinuz", "vmlinuz.efi", "vmlinuz-linux", "linux"}
_INITRD_NAMES = {"initrd", "initrd.img", "initramfs-linux.img", "initrd.gz"}
_SQUASHFS_NAMES = ["filesystem.squashfs", "livefilesystem.squashfs",
                   "rootfs.squashfs", "system.squashfs"]


def _wsl_mkfs_script(staging_wsl: str, image_wsl: str, blocks: int, uuid: str, label: str) -> str:
    """Shell script (run inside WSL) that copies the staging tree to
    WSL-native storage, builds the ext4 image there, and copies it back.

    Feeding ``mkfs.ext4 -d`` a tree on the /mnt/c 9p share is slow and can
    mangle symlinks; on native ext4 (the WSL home VHD) both are faithful.
    """
    return (
        "set -e; "
        "work=\"$HOME/.cache/linux-os-installer\"; "
        "rm -rf \"$work/stage\" \"$work/root.img\"; "
        "mkdir -p \"$work\"; "
        f"cp -a {shlex.quote(staging_wsl)} \"$work/stage\"; "
        f"mkfs.ext4 -q -U {shlex.quote(uuid)} -L {shlex.quote(label[:16])} "
        f"-d \"$work/stage\" \"$work/root.img\" {int(blocks)}; "
        f"cp -a \"$work/root.img\" {shlex.quote(image_wsl)}"
    )


def _ensure_real_dir(path: str) -> str:
    """Return ``path`` as a real directory inside the staging tree.

    A crafted squashfs can plant a symlink (e.g. ``etc -> /host/path``);
    writing config through it while elevated would overwrite host files.
    Symlinked/non-directory entries are replaced with a real directory.
    """
    if os.path.islink(path) or (os.path.lexists(path) and not os.path.isdir(path)):
        os.unlink(path)
    os.makedirs(path, exist_ok=True)
    return path


def _remove_link(path: str) -> None:
    """Unlink ``path`` if it is a symlink, so open()/copy2() cannot be
    redirected outside the staging tree (they follow destination links)."""
    if os.path.islink(path):
        os.unlink(path)


# -- SHA-512-crypt (pure Python) -------------------------------------------
#
# ``crypt`` is deprecated (Python 3.12) and removed (Python 3.13), and the
# openssl fallback needed an external binary. This is the sha512crypt
# algorithm (Drepper spec / glibc libxcrypt), verified byte-for-byte against
# libcrypt and passlib.

_SHA512_B64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
# Final digest byte order for sha512crypt encoding.
_SHA512_ORDER = (
    42, 21, 0, 1, 43, 22, 23, 2, 44, 45, 24, 3, 4, 46, 25, 26, 5, 47,
    48, 27, 6, 7, 49, 28, 29, 8, 50, 51, 30, 9, 10, 52, 31, 32, 11, 53,
    54, 33, 12, 13, 55, 34, 35, 14, 56, 57, 36, 15, 16, 58, 37, 38, 17,
    59, 60, 39, 18, 19, 61, 40, 41, 20, 62,
)


def _crypt_b64_encode(digest: bytes) -> str:
    data = bytes(digest[i] for i in _SHA512_ORDER)
    out = []
    for i in range(0, 63, 3):
        n = data[i] | (data[i + 1] << 8) | (data[i + 2] << 16)
        for shift in (0, 6, 12, 18):
            out.append(_SHA512_B64[(n >> shift) & 0x3F])
    last = digest[63]
    out.append(_SHA512_B64[last & 0x3F])
    out.append(_SHA512_B64[last >> 6])
    return "".join(out)


def _replicate(chunk: bytes, length: int) -> bytes:
    """Repeat ``chunk`` and truncate so the result is ``length`` bytes."""
    if length <= 0:
        return b""
    full, rem = divmod(length, len(chunk))
    return chunk * full + chunk[:rem]


def sha512_crypt(password: str, salt: str, rounds: int = 5000) -> str:
    """SHA-512-crypt hash in ``$6$salt$hash`` form (sha512crypt spec)."""
    pw = password.encode("utf-8")
    salt_b = salt.encode("utf-8")[:16]  # libcrypt caps the salt at 16 chars
    phr = len(pw)

    # Alternate digest: phrase + salt + phrase.
    result = hashlib.sha512(pw + salt_b + pw).digest()

    # Main work: phrase + salt, alternate sum replicated across the phrase
    # length, then the bit-length loop (1-bit -> alternate sum, 0-bit ->
    # phrase).
    ctx = hashlib.sha512()
    ctx.update(pw)
    ctx.update(salt_b)
    ctx.update(_replicate(result, phr))
    n = phr
    while n > 0:
        if n & 1:
            ctx.update(result)
        else:
            ctx.update(pw)
        n >>= 1
    result = ctx.digest()  # intermediate result

    # P bytes: SHA512 of the phrase repeated phr_size times, replicated to
    # exactly phr_size bytes (this is what the rounds append).
    p_bytes = _replicate(hashlib.sha512(pw * phr).digest(), phr)

    # S bytes: SHA512 of the salt repeated (16 + result[0]) times, truncated
    # to the salt length.
    sctx = hashlib.sha512()
    for _ in range(16 + result[0]):
        sctx.update(salt_b)
    s_bytes = sctx.digest()[: len(salt_b)]

    for i in range(rounds):
        r = hashlib.sha512()
        if i & 1:
            r.update(p_bytes)
        else:
            r.update(result)
        if i % 3:
            r.update(s_bytes)
        if i % 7:
            r.update(p_bytes)
        if i & 1:
            r.update(result)
        else:
            r.update(p_bytes)
        result = r.digest()
    return "$6$" + salt_b.decode("ascii") + "$" + _crypt_b64_encode(result)


def _random_salt(length: int = 16) -> str:
    alphabet = "./" + string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def hash_password(password: str) -> str | None:
    """SHA-512-crypt hash of ``password``, or None if ``password`` is empty.

    Implemented in pure Python (``crypt`` is deprecated since Python 3.12
    and removed in 3.13), matching glibc/libxcrypt byte-for-byte. The
    plaintext is never baked into the image.
    """
    if not password:
        return None
    return sha512_crypt(password, _random_salt())


def dir_size(path: str) -> int:
    total = 0
    for dirpath, _dirs, filenames in os.walk(path):
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                continue
    return total


class FilesystemInstaller:
    """Assembles an installed root filesystem in a staging directory."""

    def __init__(
        self,
        callback: Callable | None = None,
        cancelled: Callable[[], bool] | None = None,
    ):
        self.callback = callback or (lambda x: None)
        self.cancelled = cancelled or (lambda: False)

    def _log(self, msg: str):
        self.callback(msg)

    def _check_cancelled(self) -> bool:
        return bool(self.cancelled())

    @staticmethod
    def dir_size(path: str) -> int:
        return dir_size(path)

    # -- distro / artifact detection ------------------------------------------

    def detect_distro_type(self, iso_root: str) -> str:
        if os.path.isdir(os.path.join(iso_root, "casper")):
            return "casper"
        if os.path.isdir(os.path.join(iso_root, "live")):
            return "live"
        if os.path.isfile(os.path.join(iso_root, "isolinux", "vmlinuz")):
            return "anaconda"
        if os.path.isdir(os.path.join(iso_root, "arch")):
            return "archiso"
        if os.path.isdir(os.path.join(iso_root, "boot", "x86_64", "loader")):
            return "suse"
        return "generic"

    _detect_distro_type = detect_distro_type

    def find_squashfs(self, iso_root: str, distro_type: str) -> str | None:
        """Find the squashfs rootfs; distro-specific directories win over
        a stray squashfs sitting in the ISO root."""
        by_type = {
            "casper": [os.path.join(iso_root, "casper"), os.path.join(iso_root, "live")],
            "live": [os.path.join(iso_root, "live"), os.path.join(iso_root, "casper")],
            "archiso": [os.path.join(iso_root, "arch", "x86_64"), os.path.join(iso_root, "arch")],
        }
        names = list(_SQUASHFS_NAMES)
        if distro_type == "archiso":
            names += ["airootfs.squashfs", "root-image.squashfs"]

        for directory in by_type.get(distro_type, []) + [iso_root]:
            if not os.path.isdir(directory):
                continue
            for name in names:
                candidate = os.path.join(directory, name)
                if os.path.isfile(candidate):
                    return candidate
            for entry in sorted(os.listdir(directory)):
                if entry.endswith(".squashfs"):
                    return os.path.join(directory, entry)
        return None

    _find_squashfs = find_squashfs

    def find_kernel_initrd(self, search_root: str) -> tuple[str | None, str | None]:
        """Locate a kernel/initrd pair by exact filename.

        Prefers a pair living in the same directory (paired versions);
        deterministic order (sorted walk).
        """
        kernels, initrds = [], []
        for dirpath, dirnames, filenames in os.walk(search_root):
            dirnames.sort()
            for name in sorted(filenames):
                path = os.path.join(dirpath, name)
                if name in _KERNEL_NAMES:
                    kernels.append(path)
                elif name in _INITRD_NAMES:
                    initrds.append(path)
        if not kernels or not initrds:
            return (kernels[0] if kernels else None, initrds[0] if initrds else None)
        initrd_by_dir = {os.path.dirname(p): p for p in initrds}
        for kernel in kernels:
            partner = initrd_by_dir.get(os.path.dirname(kernel))
            if partner:
                return kernel, partner
        return kernels[0], initrds[0]

    _find_kernel_initrd = find_kernel_initrd

    # -- assembly ----------------------------------------------------------------

    def _run_cancellable(
        self, cmd: list[str], timeout: int = 3600
    ) -> tuple[int, str, str, bool, bool]:
        """Run ``cmd`` capturing output, honouring cancellation promptly.

        Returns (returncode, stdout, stderr, cancelled, timed_out).
        Uses communicate(timeout=…) retries so output is drained
        continuously (no pipe deadlock) while still polling the cancel flag.
        """
        start = time.monotonic()
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
        except OSError:
            raise
        while True:
            try:
                out, err = proc.communicate(timeout=0.25)
                return proc.returncode or 0, out or "", err or "", False, False
            except subprocess.TimeoutExpired:
                if self._check_cancelled():
                    proc.kill()
                    try:
                        out, err = proc.communicate(timeout=10)
                    except Exception:  # noqa: BLE001
                        out, err = "", ""
                    return proc.returncode or 0, out or "", err or "", True, False
                if time.monotonic() - start > timeout:
                    proc.kill()
                    try:
                        out, err = proc.communicate(timeout=10)
                    except Exception:  # noqa: BLE001
                        out, err = "", ""
                    return proc.returncode or 0, out or "", err or "", False, True
                continue

    def _run_7z(self, seven_zip: str, artifact: str, out_dir: str) -> tuple[bool, str]:
        try:
            rc, out, err, cancelled, timed_out = self._run_cancellable(
                [seven_zip, "x", artifact, f"-o{out_dir}", "-y", "-aoa"],
            )
        except OSError as exc:
            return False, f"7-Zip failed to run: {exc}"
        if cancelled:
            return False, "Cancelled during extraction."
        if timed_out:
            return False, f"7-Zip extraction timed out: {os.path.basename(artifact)}"
        if rc != 0:
            detail = (err or out or "").strip()[-300:]
            return False, f"7-Zip extraction failed for {os.path.basename(artifact)}: {detail}"
        return True, ""

    def _extract_squashfs(self, squashfs_path: str, staging_dir: str) -> tuple[bool, str]:
        """Extract the squashfs rootfs.

        On Windows, host 7-Zip extracting onto NTFS mangles POSIX
        symlinks/permissions/device nodes *at extraction time* — too late
        for the WSL copy in create_ext4_image to undo. When WSL provides
        ``unsquashfs``, extract there into WSL-native storage instead and
        copy the faithful tree back; fall back to host 7-Zip otherwise.
        """
        wsl = tools.wsl_command_available("unsquashfs") if sys.platform == "win32" else None
        if wsl:
            try:
                artifact_wsl = tools.win_path_to_wsl(squashfs_path)
                staging_wsl = tools.win_path_to_wsl(staging_dir)
            except ValueError:
                artifact_wsl = staging_wsl = None  # UNC/relative: use host 7z
            if artifact_wsl and staging_wsl:
                script = (
                    "set -e; "
                    "work=\"$HOME/.cache/linux-os-installer/extract\"; "
                    "rm -rf \"$work\"; mkdir -p \"$work/stage\"; "
                    f"unsquashfs -quiet -f -dest \"$work/stage\" {shlex.quote(artifact_wsl)}; "
                    f"mkdir -p {shlex.quote(staging_wsl)}; "
                    f"cp -a \"$work/stage/.\" {shlex.quote(staging_wsl)}/"
                )
                wsl = tools.wsl_command_available("unsquashfs")
                try:
                    rc, out, err, cancelled, timed_out = self._run_cancellable(
                        [wsl, "-e", "sh", "-lc", script],
                    )
                except OSError as exc:
                    return False, f"WSL unsquashfs failed to run: {exc}"
                if cancelled:
                    return False, "Cancelled during extraction."
                if timed_out:
                    return False, "unsquashfs extraction timed out."
                if rc != 0:
                    detail = (err or out or "").strip()[-300:]
                    return False, f"unsquashfs extraction failed: {detail}"
                return True, ""
        seven_zip = tools.find_7z()
        if not seven_zip:
            return False, "7-Zip is required but was not found. Install it from https://7-zip.org"
        return self._run_7z(seven_zip, squashfs_path, staging_dir)

    def assemble_rootfs(
        self,
        iso_path: str,
        staging_dir: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> tuple[bool, str, str]:
        """Extract ISO + squashfs into ``staging_dir`` (incl. /boot kernel).

        Returns (ok, message, distro_type).
        """
        seven_zip = tools.find_7z()
        if not seven_zip:
            return False, "7-Zip is required but was not found. Install it from https://7-zip.org", "generic"
        if self._check_cancelled():
            return False, "Cancelled.", "generic"

        os.makedirs(staging_dir, exist_ok=True)
        iso_temp = tempfile.mkdtemp(prefix="linuxinst_iso_")
        try:
            self._log("Extracting ISO contents...")
            ok, msg = self._run_7z(seven_zip, iso_path, iso_temp)
            if not ok:
                return False, msg, "generic"

            distro_type = self.detect_distro_type(iso_temp)
            self._log(f"Detected distro type: {distro_type}")

            squashfs_path = self.find_squashfs(iso_temp, distro_type)
            if not squashfs_path:
                return False, (
                    f"No squashfs root filesystem found (distro type: {distro_type}). "
                    "Only squashfs-based live images (Ubuntu/Debian-live/Arch-style) "
                    "are supported for direct installation."
                ), distro_type

            if self._check_cancelled():
                return False, "Cancelled.", distro_type
            self._log(f"Extracting root filesystem from {os.path.basename(squashfs_path)}...")
            ok, msg = self._extract_squashfs(squashfs_path, staging_dir)
            if not ok:
                return False, msg, distro_type
            if progress_callback:
                progress_callback(1, 1)
            if self._check_cancelled():
                return False, "Cancelled.", distro_type

            ok, msg = self.setup_kernel(iso_temp, staging_dir, distro_type)
            if ok and self._check_cancelled():
                return False, "Cancelled.", distro_type
            if not ok:
                return False, msg, distro_type
            return True, "Root filesystem assembled.", distro_type
        finally:
            shutil.rmtree(iso_temp, ignore_errors=True)

    def setup_kernel(self, iso_root: str, staging_dir: str, distro_type: str) -> tuple[bool, str]:
        known = {
            "casper": (("casper", "vmlinuz"), ("casper", "vmlinuz.efi"), ("casper", "initrd")),
            "live": (("live", "vmlinuz"), ("live", "initrd.img")),
            "anaconda": (("isolinux", "vmlinuz"), ("isolinux", "initrd.img")),
            "archiso": (("arch", "boot", "x86_64", "vmlinuz-linux"), ("arch", "boot", "x86_64", "initramfs-linux.img")),
            "suse": (("boot", "x86_64", "loader", "linux"), ("boot", "x86_64", "loader", "initrd")),
        }
        kernel_src = initrd_src = None
        spec = known.get(distro_type)
        if spec:
            *kernel_candidates, initrd_rel = spec
            for rel in kernel_candidates:
                candidate = os.path.join(iso_root, *rel)
                if os.path.isfile(candidate):
                    kernel_src = candidate
                    break
            candidate = os.path.join(iso_root, *initrd_rel)
            if os.path.isfile(candidate):
                initrd_src = candidate
        if not kernel_src or not initrd_src:
            kernel_src, initrd_src = self.find_kernel_initrd(iso_root)

        boot_dir = _ensure_real_dir(os.path.join(staging_dir, "boot"))
        if not kernel_src or not os.path.isfile(kernel_src):
            return False, "Could not find a kernel (vmlinuz) in the ISO."
        if not initrd_src or not os.path.isfile(initrd_src):
            return False, "Could not find an initrd in the ISO."

        for dest in ("vmlinuz", "initrd.img"):
            _remove_link(os.path.join(boot_dir, dest))
        shutil.copy2(kernel_src, os.path.join(boot_dir, "vmlinuz"))
        shutil.copy2(initrd_src, os.path.join(boot_dir, "initrd.img"))
        self._log("Installed kernel and initrd to /boot.")
        return True, "Kernel installed."

    # -- configuration -------------------------------------------------------------

    def generate_system_config(
        self,
        staging_dir: str,
        config: InstallConfig,
        root_uuid: str,
        efi_uuid: str | None = None,
    ) -> None:
        # Validate the UUID we are about to bake into fstab/GRUB.
        root_uuid = str(uuid_module.UUID(str(root_uuid)))

        etc = _ensure_real_dir(os.path.join(staging_dir, "etc"))
        if efi_uuid:
            _ensure_real_dir(os.path.join(staging_dir, "boot", "efi"))
        self._de_liveify(staging_dir, etc)

        fstab_lines = [
            "# /etc/fstab - generated by Linux OS Installer",
            f"UUID={root_uuid} / ext4 defaults,errors=remount-ro 0 1",
        ]
        if efi_uuid:
            fstab_lines.append(f"UUID={efi_uuid} /boot/efi vfat umask=0077,shortname=winnt 0 2")
        if config.swap_size_mb > 0:
            fstab_lines.append("/swapfile none swap sw 0 0")
        fstab_lines.append("tmpfs /tmp tmpfs defaults,nosuid,nodev 0 0")
        fstab_lines.append("")
        for _name in ("fstab", "hostname", "hosts", "vconsole.conf", "timezone"):
            _remove_link(os.path.join(etc, _name))
        with open(os.path.join(etc, "fstab"), "w") as fh:
            fh.write("\n".join(fstab_lines))

        with open(os.path.join(etc, "hostname"), "w") as fh:
            fh.write(f"{config.hostname}\n")
        with open(os.path.join(etc, "hosts"), "w") as fh:
            fh.write("127.0.0.1\tlocalhost\n")
            fh.write(f"127.0.1.1\t{config.hostname}\n")
            fh.write("\n::1\t\tlocalhost ip6-localhost ip6-loopback\n")

        default_dir = _ensure_real_dir(os.path.join(etc, "default"))
        for _name in ("locale", "keyboard"):
            _remove_link(os.path.join(default_dir, _name))
        with open(os.path.join(default_dir, "locale"), "w") as fh:
            fh.write(f"LANG={config.locale}\n")

        with open(os.path.join(etc, "vconsole.conf"), "w") as fh:
            fh.write(f"KEYMAP={config.keyboard_layout}\n")
        with open(os.path.join(default_dir, "keyboard"), "w") as fh:
            fh.write(f"XKBLAYOUT={config.keyboard_layout}\n")

        # Timezone: file for Debian-likes + symlink when zoneinfo exists.
        with open(os.path.join(etc, "timezone"), "w") as fh:
            fh.write(f"{config.timezone}\n")
        zone_src = os.path.join(staging_dir, "usr", "share", "zoneinfo", *config.timezone.split("/"))
        localtime = os.path.join(etc, "localtime")
        if os.path.isfile(zone_src):
            if os.path.lexists(localtime):
                os.remove(localtime)
            try:
                os.symlink(f"/usr/share/zoneinfo/{config.timezone}", localtime)
            except OSError:
                pass

        self._setup_network(staging_dir, config)
        self._setup_user(staging_dir, config)

        # resolv.conf: symlink to the systemd stub only when resolved is
        # actually part of this system; otherwise a plain file.
        resolv = os.path.join(etc, "resolv.conf")
        has_resolved = os.path.exists(
            os.path.join(staging_dir, "usr", "lib", "systemd", "systemd-resolved")
        )
        if has_resolved and not os.path.lexists(resolv):
            try:
                os.symlink("/run/systemd/resolve/stub-resolv.conf", resolv)
            except OSError:
                has_resolved = False
        if not has_resolved and not os.path.exists(resolv):
            with open(resolv, "w") as fh:
                fh.write("nameserver 1.1.1.1\nnameserver 8.8.8.8\n")

        self._log("System configuration generated.")

    def _de_liveify(self, staging_dir: str, etc: str) -> None:
        """Strip identity a live image must not clone onto an installed
        system: machine-id (regenerated by systemd when uninitialized)
        and any pre-generated SSH host keys."""
        for rel in (("etc", "machine-id"), ("var", "lib", "dbus", "machine-id")):
            path = os.path.join(staging_dir, *rel)
            if os.path.islink(path):
                continue  # dbus id usually links to /etc/machine-id
            if os.path.isfile(path):
                try:
                    with open(path, "w") as fh:
                        fh.write("uninitialized\n")
                except OSError:
                    pass
        ssh_dir = os.path.join(etc, "ssh")
        if os.path.isdir(ssh_dir) and not os.path.islink(ssh_dir):
            for entry in os.listdir(ssh_dir):
                if entry.startswith("ssh_host_"):
                    try:
                        os.unlink(os.path.join(ssh_dir, entry))
                    except OSError:
                        pass

    def _service_enabled(self, staging_dir: str, unit: str) -> bool:
        wants = os.path.join(
            staging_dir, "etc", "systemd", "system", "multi-user.target.wants", unit,
        )
        return os.path.lexists(wants)

    def _setup_network(self, staging_dir: str, config: InstallConfig):
        # Configure whichever stack this image actually enables; writing
        # both NetworkManager and networkd config invites them to fight
        # over the same interfaces. If neither is detectable, default to
        # NetworkManager (the historical behaviour for live images).
        nm_enabled = self._service_enabled(staging_dir, "NetworkManager.service")
        nd_enabled = self._service_enabled(staging_dir, "systemd-networkd.service")
        if not nm_enabled and not nd_enabled:
            nm_enabled = True
        if nm_enabled:
            nm_dir = _ensure_real_dir(
                os.path.join(staging_dir, "etc", "NetworkManager", "system-connections")
            )
            conn_path = os.path.join(nm_dir, "wired-auto.nmconnection")
            _remove_link(conn_path)
            with open(conn_path, "w") as fh:
                fh.write(
                    "[connection]\n"
                    f"id=Wired Auto\nuuid={uuid_module.uuid4()}\ntype=ethernet\nautoconnect=true\n\n"
                    "[ipv4]\nmethod=auto\n\n[ipv6]\nmethod=auto\n"
                )
            try:
                os.chmod(conn_path, 0o600)  # NetworkManager ignores looser modes
            except OSError:
                pass
        if nd_enabled:
            network_dir = _ensure_real_dir(
                os.path.join(staging_dir, "etc", "systemd", "network")
            )
            net_path = os.path.join(network_dir, "20-wired.network")
            _remove_link(net_path)
            with open(net_path, "w") as fh:
                fh.write("[Match]\nName=en*\n\n[Network]\nDHCP=yes\n")

    def _setup_user(self, staging_dir: str, config: InstallConfig):
        """First-boot user creation. Every interpolated value is shell-quoted;
        the script (which contains the password) deletes itself at the end."""
        self.setup_user(staging_dir, config)

    def setup_user(self, staging_dir: str, config: InstallConfig):
        if not config.username:
            return
        script_dir = _ensure_real_dir(os.path.join(staging_dir, "opt", "linux-installer"))

        user_q = shlex.quote(config.username)
        name_q = shlex.quote(config.full_name or config.username)
        # Never bake the plaintext password into the image: store only a
        # SHA-512-crypt hash in a root-only (0600) script. If this host has
        # no hashing tool, fall back to chpasswd with the plaintext — but
        # still 0600, deleted by trap on any exit path.
        pw_hash = hash_password(config.password) if config.password else None
        if pw_hash:
            set_pw = f"usermod -p {shlex.quote(pw_hash)} -- {user_q}"
        elif config.password:
            set_pw = f"printf '%s:%s\\n' {user_q} {shlex.quote(config.password)} | chpasswd"
        else:
            set_pw = "true"
        home_q = shlex.quote(f"/home/{config.username}")
        script = f"""#!/bin/bash
# First-boot setup - created by Linux OS Installer. Self-deleting.
set -e
trap 'rm -f -- /opt/linux-installer/firstboot.sh' EXIT

# Create the account if needed, then ALWAYS set the requested password:
# live images ship a pre-existing live user, and skipping the password
# step for it would silently keep the live credentials.
if ! id -u {user_q} > /dev/null 2>&1; then
    useradd -m -s /bin/bash -c {name_q} -- {user_q} || true
fi
{set_pw}
if [ ! -d {home_q} ]; then
    mkdir -p {home_q} || true
    chown {user_q}:{user_q} {home_q} 2>/dev/null || true
fi
usermod -aG sudo,adm,cdrom,dip,plugdev -- {user_q} 2>/dev/null || true
usermod -aG wheel -- {user_q} 2>/dev/null || true

# Prepare the swapfile referenced from /etc/fstab
if [ -f /swapfile ]; then
    mkswap /swapfile > /dev/null 2>&1 || true
fi

# Update initramfs if the tools exist
update-initramfs -u 2>/dev/null || dracut --force 2>/dev/null || true

systemctl disable linux-firstboot.service 2>/dev/null || true
"""
        setup_path = os.path.join(script_dir, "firstboot.sh")
        _remove_link(setup_path)
        with open(setup_path, "w") as fh:
            fh.write(script)
        try:
            os.chmod(setup_path, 0o600)  # contains a password hash: root-only
        except OSError:
            pass

        service_dir = _ensure_real_dir(os.path.join(staging_dir, "etc", "systemd", "system"))
        svc_path = os.path.join(service_dir, "linux-firstboot.service")
        _remove_link(svc_path)
        with open(svc_path, "w") as fh:
            fh.write(
                "[Unit]\nDescription=Linux Installer First Boot Setup\nAfter=network.target\n\n"
                "[Service]\nType=oneshot\nExecStart=/opt/linux-installer/firstboot.sh\nRemainAfterExit=yes\n\n"
                "[Install]\nWantedBy=multi-user.target\n"
            )
        wants_dir = _ensure_real_dir(os.path.join(service_dir, "multi-user.target.wants"))
        link_path = os.path.join(wants_dir, "linux-firstboot.service")
        if os.path.islink(link_path):
            os.unlink(link_path)
        if not os.path.lexists(link_path):
            try:
                os.symlink("/etc/systemd/system/linux-firstboot.service", link_path)
            except OSError:
                pass

        self._log(f"User '{config.username}' will be created on first boot.")

    def create_swapfile(self, staging_dir: str, size_mb: int) -> str:
        if size_mb <= 0:
            raise ValueError("swapfile size must be positive.")
        path = os.path.join(staging_dir, "swapfile")
        _remove_link(path)
        with open(path, "wb") as fh:
            fh.truncate(size_mb * 1024 * 1024)
        return path

    # -- ext4 imaging ---------------------------------------------------------------

    def create_ext4_image(
        self,
        staging_dir: str,
        image_path: str,
        size_bytes: int,
        label: str = "LINUXROOT",
        uuid: str | None = None,
    ) -> tuple[bool, str]:
        """Build an ext4 image of the staging tree at its final UUID.

        Returns ``(True, uuid)`` on success, ``(False, error_message)`` on failure.
        """
        if size_bytes <= 0:
            return False, "Image size must be positive."
        root_uuid = str(uuid_module.UUID(uuid)) if uuid else str(uuid_module.uuid4())
        blocks = max(16 * 100, size_bytes // 4096)
        parent = os.path.dirname(os.path.abspath(image_path))
        os.makedirs(parent, exist_ok=True)

        mkfs_args = ["-q", "-U", root_uuid, "-L", label[:16], "-d", staging_dir,
                     image_path, str(blocks)]

        mkfs = tools.find_mkfs_ext4()
        if mkfs:
            cmd = [mkfs] + mkfs_args
        elif sys.platform == "win32" and tools.wsl_available():
            def _to_wsl(p):
                try:
                    return tools.win_path_to_wsl(p)
                except ValueError:
                    return str(p)  # already a WSL-native path

            script = _wsl_mkfs_script(
                _to_wsl(staging_dir), _to_wsl(image_path), blocks, root_uuid, label,
            )
            cmd = [tools.wsl_available(), "-e", "sh", "-lc", script]
            self._log("Creating ext4 image via WSL2 (staging copied to WSL-native storage)...")
        else:
            return False, (
                "mkfs.ext4 not found. Install e2fsprogs on Linux, or install "
                "WSL2 with e2fsprogs on Windows (wsl --install, then: sudo apt install e2fsprogs)."
            )

        self._log("Creating ext4 root image (this can take a while)...")
        try:
            rc, out, err, cancelled, timed_out = self._run_cancellable(cmd)
        except OSError as exc:
            return False, f"Failed to run mkfs.ext4: {exc}"
        if cancelled:
            return False, "Cancelled while creating ext4 image."
        if timed_out:
            return False, "mkfs.ext4 timed out."
        if rc != 0:
            detail = (err or out or "").strip()[-300:]
            return False, f"mkfs.ext4 failed: {detail}"
        self._log(f"ext4 image created ({root_uuid}).")
        return True, root_uuid
