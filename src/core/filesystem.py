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

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid as uuid_module
from collections.abc import Callable
from dataclasses import dataclass

from . import tools
from .validation import validate_settings


@dataclass
class InstallConfig:
    """Configuration for the OS installation."""

    hostname: str = "linux"
    username: str = "user"
    full_name: str = "Linux User"
    password: str = ""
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
# Numbered variants used by Fedora-style layouts (vmlinuz0 / initrd0.img).
# Deliberately strict: "vmlinuz.old" must NOT match.
_KERNEL_RE = re.compile(r"vmlinuz\d*(\.efi)?")
_INITRD_RE = re.compile(r"(initrd|initramfs)\d*(\.img|\.gz|\.xz|\.lz4)?")
_SQUASHFS_NAMES = ["filesystem.squashfs", "livefilesystem.squashfs",
                   "rootfs.squashfs", "system.squashfs", "squashfs.img"]


def _is_kernel_name(name: str) -> bool:
    return name in _KERNEL_NAMES or _KERNEL_RE.fullmatch(name) is not None


def _is_initrd_name(name: str) -> bool:
    return name in _INITRD_NAMES or _INITRD_RE.fullmatch(name) is not None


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


def verify_ext4_image(image_path: str, root_uuid: str) -> tuple[bool, str]:
    """Inspect a built ext4 image (via debugfs) before it is written to disk.

    Checks that /etc/fstab references the expected root UUID and that the
    kernel and GRUB config are present inside the image. When debugfs is
    unavailable the check is skipped (reported, not silent) and the caller
    proceeds — the engine still verifies the target side afterwards.
    """
    debugfs = tools.find_debugfs()
    if not debugfs:
        return True, "debugfs not available; image inspection skipped."
    if not os.path.isfile(image_path):
        return False, f"Image not found: {image_path}"

    def _debugfs(command: str) -> tuple[int, str]:
        try:
            result = subprocess.run(
                [debugfs, "-R", command, image_path],
                capture_output=True, text=True, timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return -1, str(exc)
        return result.returncode, result.stdout or ""

    rc, fstab = _debugfs("cat /etc/fstab")
    if rc != 0 or root_uuid not in fstab:
        return False, f"Image verification failed: /etc/fstab does not reference UUID {root_uuid}."

    for required in ("/boot/vmlinuz", "/boot/grub/grub.cfg"):
        rc, out = _debugfs(f"stat {required}")
        if rc != 0 or "Inode:" not in out:
            return False, f"Image verification failed: {required} missing from the image."

    return True, "Image verified (fstab UUID, kernel and grub.cfg present)."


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
        if os.path.isdir(os.path.join(iso_root, "LiveOS")) or os.path.isdir(
            os.path.join(iso_root, "liveos")
        ):
            return "fedora"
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
        a stray squashfs sitting in the ISO root. Falls back to a bounded
        deep search of the whole extracted tree so less common live layouts
        (derivatives with renamed directories) are still found."""
        by_type = {
            "casper": [os.path.join(iso_root, "casper"), os.path.join(iso_root, "live")],
            "live": [os.path.join(iso_root, "live"), os.path.join(iso_root, "casper")],
            "archiso": [os.path.join(iso_root, "arch", "x86_64"), os.path.join(iso_root, "arch")],
            "fedora": [os.path.join(iso_root, "LiveOS"), os.path.join(iso_root, "liveos")],
            "suse": [os.path.join(iso_root, "boot", "x86_64"), os.path.join(iso_root, "boot")],
        }
        names = list(_SQUASHFS_NAMES)
        if distro_type == "archiso":
            names += ["airootfs.squashfs", "root-image.squashfs"]
        if distro_type == "suse":
            names += ["root"]  # openSUSE live: boot/<arch>/root is the squashfs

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

        # Generic deep fallback (bounded depth, deterministic ranking:
        # known live-media directory names first, then shallowest path).
        candidates = []
        for dirpath, dirnames, filenames in os.walk(iso_root):
            depth = os.path.relpath(dirpath, iso_root).count(os.sep)
            if depth > 4:
                dirnames[:] = []
                continue
            for name in filenames:
                if name in _SQUASHFS_NAMES or name.endswith(".squashfs"):
                    candidates.append(os.path.join(dirpath, name))

        def _rank(path: str):
            parts = os.path.relpath(path, iso_root).split(os.sep)
            known = any(p.lower() in {"casper", "live", "liveos", "arch", "boot"} for p in parts)
            return (0 if known else 1, len(parts), path)

        if candidates:
            return sorted(candidates, key=_rank)[0]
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
                if _is_kernel_name(name):
                    kernels.append(path)
                elif _is_initrd_name(name):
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

    def _run_7z(self, seven_zip: str, artifact: str, out_dir: str) -> tuple[bool, str]:
        try:
            result = subprocess.run(
                [seven_zip, "x", artifact, f"-o{out_dir}", "-y", "-aoa"],
                capture_output=True, text=True, timeout=3600,
            )
        except subprocess.TimeoutExpired:
            return False, f"7-Zip extraction timed out: {os.path.basename(artifact)}"
        except OSError as exc:
            return False, f"7-Zip failed to run: {exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[-300:]
            return False, f"7-Zip extraction failed for {os.path.basename(artifact)}: {detail}"
        return True, ""

    def _extract_ext4_image(self, seven_zip: str, image_path: str, staging_dir: str) -> bool:
        """Extract an ext4 filesystem image (e.g. Fedora's rootfs.img) into
        the staging tree. debugfs ``rdump`` preserves symlinks/modes
        faithfully, so it is tried first; 7-Zip (which can read ext*
        images) is the fallback. Success means an ``etc/`` tree appeared."""
        debugfs = tools.find_debugfs()
        if debugfs:
            try:
                subprocess.run(
                    [debugfs, "-R", f"rdump / {staging_dir}", image_path],
                    capture_output=True, text=True, timeout=3600,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            if os.path.isdir(os.path.join(staging_dir, "etc")):
                return True
        # 7-Zip exits nonzero when it skips absolute symlinks even though
        # the tree itself extracted fine; judge success by the result.
        self._run_7z(seven_zip, image_path, staging_dir)
        return os.path.isdir(os.path.join(staging_dir, "etc"))

    def _extract_squashfs(self, seven_zip: str, squashfs_path: str, dest_dir: str) -> bool:
        """Extract a squashfs into dest_dir. unsquashfs is preferred (it
        preserves absolute symlinks, devices and xattrs); 7-Zip is the
        fallback — modern 7-Zip refuses absolute symlinks and exits
        nonzero while still extracting the rest of the tree, so success
        is judged by the presence of rootfs markers, not the exit code."""
        def _has_marker() -> bool:
            return (
                os.path.isfile(os.path.join(dest_dir, "rootfs.img"))
                or os.path.isdir(os.path.join(dest_dir, "etc"))
            )

        unsquashfs = tools.find_unsquashfs()
        if unsquashfs:
            try:
                result = subprocess.run(
                    [unsquashfs, "-f", "-d", dest_dir, squashfs_path],
                    capture_output=True, text=True, timeout=3600,
                )
                if result.returncode == 0 and _has_marker():
                    return True
                self._log("unsquashfs failed; falling back to 7-Zip.")
            except (OSError, subprocess.TimeoutExpired):
                self._log("unsquashfs could not run; falling back to 7-Zip.")
        ok, _msg = self._run_7z(seven_zip, squashfs_path, dest_dir)
        if _has_marker():
            if not ok:
                self._log(
                    "Warning: 7-Zip reported errors (it skips absolute symlinks); "
                    "the tree was extracted, but dangling absolute links may be missing."
                )
            return True
        return False

    def _extract_squashfs_tree(
        self, seven_zip: str, squashfs_path: str, staging_dir: str
    ) -> tuple[bool, str]:
        """Extract a squashfs rootfs into the staging tree.

        Most layouts unpack directly to a directory tree. Fedora-style
        images wrap an ext4 ``rootfs.img`` inside the squashfs; that image
        is extracted instead so no wrapper artifacts reach the staging tree.
        """
        tmp = tempfile.mkdtemp(prefix="linuxinst_sq_")
        try:
            if not self._extract_squashfs(seven_zip, squashfs_path, tmp):
                return False, (
                    f"Extracting {os.path.basename(squashfs_path)} produced no usable "
                    "root filesystem (7-Zip failed; unsquashfs not available or also failed)."
                )
            nested = os.path.join(tmp, "rootfs.img")
            if os.path.isfile(nested):
                self._log("Nested rootfs.img found inside the squashfs; extracting it...")
                if self._extract_ext4_image(seven_zip, nested, staging_dir):
                    return True, ""
                return False, (
                    "Found a nested ext4 rootfs image (rootfs.img) inside the "
                    "squashfs but could not extract it (needs debugfs/e2fsprogs "
                    "or a 7-Zip with ext support)."
                )
            for entry in os.listdir(tmp):
                src = os.path.join(tmp, entry)
                dst = os.path.join(staging_dir, entry)
                if os.path.lexists(dst):
                    if os.path.isdir(dst) and not os.path.islink(dst):
                        shutil.rmtree(dst, ignore_errors=True)
                    else:
                        os.remove(dst)
                shutil.move(src, dst)
            return True, ""
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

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
            if not ok and not self.find_squashfs(iso_temp, "generic"):
                return False, msg, "generic"
            if not ok:
                self._log(
                    "Warning: 7-Zip reported errors extracting the ISO; continuing "
                    "because a root filesystem image was found."
                )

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
            ok, msg = self._extract_squashfs_tree(seven_zip, squashfs_path, staging_dir)
            if not ok:
                return False, msg, distro_type
            if progress_callback:
                progress_callback(1, 1)

            ok, msg = self.setup_kernel(iso_temp, staging_dir, distro_type)
            if not ok:
                return False, msg, distro_type
            return True, "Root filesystem assembled.", distro_type
        finally:
            shutil.rmtree(iso_temp, ignore_errors=True)

    def setup_kernel(self, iso_root: str, staging_dir: str, distro_type: str) -> tuple[bool, str]:
        # (kernel candidates, initrd candidates) per layout, in preference order.
        known = {
            "casper": (
                (("casper", "vmlinuz"), ("casper", "vmlinuz.efi")),
                (("casper", "initrd"),),
            ),
            "live": (
                (("live", "vmlinuz"),),
                (("live", "initrd.img"),),
            ),
            "fedora": (
                (("LiveOS", "vmlinuz0"), ("syslinux", "vmlinuz"), ("isolinux", "vmlinuz"), ("LiveOS", "vmlinuz")),
                (("LiveOS", "initrd0.img"), ("syslinux", "initrd.img"), ("isolinux", "initrd.img"), ("LiveOS", "initrd.img")),
            ),
            "anaconda": (
                (("isolinux", "vmlinuz"),),
                (("isolinux", "initrd.img"),),
            ),
            "archiso": (
                (("arch", "boot", "x86_64", "vmlinuz-linux"),),
                (("arch", "boot", "x86_64", "initramfs-linux.img"),),
            ),
            "suse": (
                (("boot", "x86_64", "loader", "linux"),),
                (("boot", "x86_64", "loader", "initrd"),),
            ),
        }
        kernel_src = initrd_src = None
        spec = known.get(distro_type)
        if spec:
            kernel_candidates, initrd_candidates = spec
            for rel in kernel_candidates:
                candidate = os.path.join(iso_root, *rel)
                if os.path.isfile(candidate):
                    kernel_src = candidate
                    break
            for rel in initrd_candidates:
                candidate = os.path.join(iso_root, *rel)
                if os.path.isfile(candidate):
                    initrd_src = candidate
                    break
        if not kernel_src or not initrd_src:
            kernel_src, initrd_src = self.find_kernel_initrd(iso_root)

        boot_dir = os.path.join(staging_dir, "boot")
        os.makedirs(boot_dir, exist_ok=True)
        if not kernel_src or not os.path.isfile(kernel_src):
            return False, "Could not find a kernel (vmlinuz) in the ISO."
        if not initrd_src or not os.path.isfile(initrd_src):
            return False, "Could not find an initrd in the ISO."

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

        etc = os.path.join(staging_dir, "etc")
        os.makedirs(etc, exist_ok=True)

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
        with open(os.path.join(etc, "fstab"), "w") as fh:
            fh.write("\n".join(fstab_lines))

        with open(os.path.join(etc, "hostname"), "w") as fh:
            fh.write(f"{config.hostname}\n")
        with open(os.path.join(etc, "hosts"), "w") as fh:
            fh.write("127.0.0.1\tlocalhost\n")
            fh.write(f"127.0.1.1\t{config.hostname}\n")
            fh.write("\n::1\t\tlocalhost ip6-localhost ip6-loopback\n")

        default_dir = os.path.join(etc, "default")
        os.makedirs(default_dir, exist_ok=True)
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

    def _setup_network(self, staging_dir: str, config: InstallConfig):
        nm_dir = os.path.join(staging_dir, "etc", "NetworkManager", "system-connections")
        os.makedirs(nm_dir, exist_ok=True)
        conn_path = os.path.join(nm_dir, "wired-auto.nmconnection")
        with open(conn_path, "w") as fh:
            fh.write(
                "[connection]\nid=Wired Auto\ntype=ethernet\nautoconnect=true\n\n"
                "[ipv4]\nmethod=auto\n\n[ipv6]\nmethod=auto\n"
            )
        try:
            os.chmod(conn_path, 0o600)  # NetworkManager ignores looser modes
        except OSError:
            pass

        network_dir = os.path.join(staging_dir, "etc", "systemd", "network")
        os.makedirs(network_dir, exist_ok=True)
        with open(os.path.join(network_dir, "20-wired.network"), "w") as fh:
            fh.write("[Match]\nName=en*\n\n[Network]\nDHCP=yes\n")

    def _setup_user(self, staging_dir: str, config: InstallConfig):
        """First-boot user creation. Every interpolated value is shell-quoted;
        the script (which contains the password) deletes itself at the end."""
        self.setup_user(staging_dir, config)

    def setup_user(self, staging_dir: str, config: InstallConfig):
        if not config.username:
            return
        script_dir = os.path.join(staging_dir, "opt", "linux-installer")
        os.makedirs(script_dir, exist_ok=True)

        user_q = shlex.quote(config.username)
        name_q = shlex.quote(config.full_name or config.username)
        pass_q = shlex.quote(config.password)
        script = f"""#!/bin/bash
# First-boot setup - created by Linux OS Installer. Self-deleting.
set -e

if ! id -u {user_q} > /dev/null 2>&1; then
    useradd -m -s /bin/bash -c {name_q} -- {user_q}
    printf '%s:%s\\n' {user_q} {pass_q} | chpasswd
    usermod -aG sudo,adm,cdrom,dip,plugdev -- {user_q} 2>/dev/null || true
    usermod -aG wheel -- {user_q} 2>/dev/null || true
fi

# Prepare the swapfile referenced from /etc/fstab
if [ -f /swapfile ]; then
    mkswap /swapfile > /dev/null 2>&1 || true
fi

# Update initramfs if the tools exist
update-initramfs -u 2>/dev/null || dracut --force 2>/dev/null || true

systemctl disable linux-firstboot.service 2>/dev/null || true
rm -f -- /opt/linux-installer/firstboot.sh
"""
        setup_path = os.path.join(script_dir, "firstboot.sh")
        with open(setup_path, "w") as fh:
            fh.write(script)
        try:
            os.chmod(setup_path, 0o755)
        except OSError:
            pass

        service_dir = os.path.join(staging_dir, "etc", "systemd", "system")
        os.makedirs(service_dir, exist_ok=True)
        with open(os.path.join(service_dir, "linux-firstboot.service"), "w") as fh:
            fh.write(
                "[Unit]\nDescription=Linux Installer First Boot Setup\nAfter=network.target\n\n"
                "[Service]\nType=oneshot\nExecStart=/opt/linux-installer/firstboot.sh\nRemainAfterExit=yes\n\n"
                "[Install]\nWantedBy=multi-user.target\n"
            )
        wants_dir = os.path.join(service_dir, "multi-user.target.wants")
        os.makedirs(wants_dir, exist_ok=True)
        link_path = os.path.join(wants_dir, "linux-firstboot.service")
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
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        except subprocess.TimeoutExpired:
            return False, "mkfs.ext4 timed out."
        except OSError as exc:
            return False, f"Failed to run mkfs.ext4: {exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[-300:]
            return False, f"mkfs.ext4 failed: {detail}"
        self._log(f"ext4 image created ({root_uuid}).")
        return True, root_uuid
