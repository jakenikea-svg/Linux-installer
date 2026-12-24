"""
Installation engine — orchestrates the full install.

Pipeline (preflight is entirely non-destructive):
  validate/preflight → partition → identify ESP/root letters →
  assemble staging rootfs → generate config (real UUIDs) → grub.cfg into
  staging → swapfile → ext4 image → raw-write image to root partition →
  GRUB (EFI files / BIOS sectors) → verify (failure = failed install).

Every destructive seam (partitioner, writer factories, letter lookup) is
injectable, which is how the pipeline is unit tested without real disks.
Cancellation is honoured between phases and inside the raw writer.
"""

import logging
import os
import re
import shutil
import tempfile
import uuid as uuid_module
from collections.abc import Callable
from enum import Enum
from pathlib import Path

from . import tools
from .disk_manager import DiskDevice, DiskFormatter
from .filesystem import FilesystemInstaller, InstallConfig, dir_size, verify_ext4_image
from .grub_installer import GrubInstaller
from .iso_handler import ISOHandler
from .raw_writer import RawWriteCancelled, WindowsDiskWriter, WindowsVolumeWriter, write_stream
from .validation import ValidationError

log = logging.getLogger(__name__)


class InstallPhase(Enum):
    INITIALIZING = "Initializing"
    PARTITIONING = "Partitioning disk"
    EXTRACTING_OS = "Extracting and installing Linux"
    CONFIGURING = "Configuring system"
    IMAGING = "Creating ext4 image"
    WRITING_DISK = "Writing image to disk"
    INSTALLING_GRUB = "Installing GRUB bootloader"
    VERIFYING = "Verifying installation"
    COMPLETE = "Installation complete"
    FAILED = "Installation failed"


def _mount(letter: str) -> str:
    """Normalize a drive letter or path into a mount directory path."""
    if re.fullmatch(r"[A-Za-z]:", letter or ""):
        return letter + "\\"
    return str(letter).rstrip("/\\") + os.sep


class InstallEngine:
    def __init__(
        self,
        iso_path: str,
        target_disk: DiskDevice,
        boot_mode: str = "uefi",
        install_config: InstallConfig | None = None,
        callback: Callable[[InstallPhase, float, str], None] | None = None,
        *,
        partitioner=None,
        fs_installer=None,
        grub_factory=None,
        volume_writer_factory=None,
        disk_writer_factory=None,
        letter_finder=None,
        partition_offset_finder=None,
        volume_serial_reader=None,
        image_verifier=None,
        require_admin: bool = True,
    ):
        self.iso_path = iso_path
        self.target_disk = target_disk
        self.boot_mode = boot_mode
        self.install_config = install_config or InstallConfig()
        self.callback = callback or (lambda p, pr, m: None)
        self.require_admin = require_admin

        self._partitioner = partitioner or self._default_partition
        self.fs_installer = fs_installer or FilesystemInstaller(
            callback=self._log, cancelled=lambda: self._cancelled,
        )
        self._grub_factory = grub_factory or (
            lambda: GrubInstaller(boot_mode=boot_mode, callback=self._log)
        )
        self._volume_writer_factory = volume_writer_factory or (
            lambda letter: WindowsVolumeWriter(letter)
        )
        self._disk_writer_factory = disk_writer_factory or (
            lambda index: WindowsDiskWriter(index)
        )
        self._letter_finder = letter_finder or DiskFormatter.find_partition_letters
        self._partition_offset_finder = partition_offset_finder or DiskFormatter.get_partition_offset
        self._volume_serial_reader = volume_serial_reader or DiskFormatter.get_volume_serial
        self._image_verifier = image_verifier or verify_ext4_image

        self.iso_handler = ISOHandler(callback=self._log)
        self.iso_info = None
        self._phase = InstallPhase.INITIALIZING
        self._progress = 0.0
        self._cancelled = False
        self._efi_letter = ""
        self._root_letter = ""
        self._efi_uuid: str | None = None
        self._bios_offset: int | None = None
        self.root_uuid = ""

    # -- plumbing -------------------------------------------------------------

    def _log(self, msg: str):
        log.info(msg)
        self.callback(self._phase, self._progress, msg)

    def _update(self, phase: InstallPhase, progress: float, msg: str = ""):
        self._phase = phase
        self._progress = progress
        self.callback(phase, progress, msg)

    def cancel(self):
        self._cancelled = True

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def _fail(self, msg: str, progress: float | None = None):
        self._update(InstallPhase.FAILED, self._progress if progress is None else progress, msg)
        return False, msg

    # -- main ------------------------------------------------------------------

    def run(self) -> tuple[bool, str]:
        staging_dir = None
        image_path = None
        try:
            self._update(InstallPhase.INITIALIZING, 0.0, "Validating inputs and checking tools...")
            ok, msg = self._validate()
            if not ok:
                return self._fail(msg, 0.0)

            self._update(InstallPhase.PARTITIONING, 0.05, "Partitioning target disk...")
            ok, msg = self._partition()
            if not ok:
                return self._fail(msg, 0.1)
            if self._cancelled:
                return self._fail("Cancelled after partitioning (disk is already partitioned).", 0.1)

            staging_dir = tempfile.mkdtemp(prefix="linuxinst_stage_")
            efi_mount = _mount(self._efi_letter)

            self._update(InstallPhase.EXTRACTING_OS, 0.15, "Extracting Linux OS from ISO...")
            ok, msg, _distro = self.fs_installer.assemble_rootfs(
                self.iso_path, staging_dir,
                progress_callback=lambda done, total: self.callback(
                    self._phase, 0.15 + 0.3 * (done / total if total else 0),
                    "Extracting root filesystem...",
                ),
            )
            if not ok:
                return self._fail(msg, 0.45)

            self._update(InstallPhase.CONFIGURING, 0.5, "Configuring installed system...")
            self.root_uuid = str(uuid_module.uuid4())
            grub = self._grub_factory()
            self.fs_installer.generate_system_config(
                staging_dir, self.install_config, self.root_uuid, efi_uuid=self._efi_uuid,
            )
            grub.write_grub_cfg(Path(staging_dir) / "boot" / "grub", self.root_uuid)
            if self.install_config.swap_size_mb > 0:
                self.fs_installer.create_swapfile(staging_dir, self.install_config.swap_size_mb)

            self._update(InstallPhase.IMAGING, 0.6, "Creating ext4 image...")
            image_path = self._make_image_path()
            image_size = self._image_size_bytes()
            needed = dir_size(staging_dir) + 512 * 1024 * 1024
            if needed > image_size:
                return self._fail(
                    f"Extracted system ({dir_size(staging_dir) / 2**30:.1f} GB) does not fit "
                    f"the root partition ({image_size / 2**30:.1f} GB).", 0.6,
                )
            ok, msg = self.fs_installer.create_ext4_image(
                staging_dir, image_path, image_size, label="LINUXROOT", uuid=self.root_uuid,
            )
            if not ok:
                return self._fail(msg, 0.65)

            # Inspect the image itself before writing a single byte to disk.
            img_ok, img_msg = self._image_verifier(image_path, self.root_uuid)
            self._log(img_msg)
            if not img_ok:
                return self._fail(img_msg, 0.65)

            self._update(InstallPhase.WRITING_DISK, 0.7, "Writing image to disk...")
            ok, msg = self._write_image(image_path)
            if not ok:
                return self._fail(msg, 0.85)

            self._update(InstallPhase.INSTALLING_GRUB, 0.9, "Installing GRUB bootloader...")
            ok, msg = self._install_grub(staging_dir, efi_mount)
            if not ok:
                return self._fail(msg, 0.92)

            self._update(InstallPhase.VERIFYING, 0.97, "Verifying installation...")
            ok, msg = self._verify(staging_dir, efi_mount)
            if not ok:
                return self._fail(f"Verification failed: {msg}", 0.97)

            self._update(InstallPhase.COMPLETE, 1.0, "Linux installed successfully!")
            return True, "Installation complete."
        except Exception as exc:  # noqa: BLE001 - top-level guard for the UI
            log.exception("Install failed")
            return self._fail(f"Error: {exc}")
        finally:
            if staging_dir:
                shutil.rmtree(staging_dir, ignore_errors=True)
            if image_path:
                try:
                    os.remove(image_path)
                except OSError:
                    pass

    # -- stages ------------------------------------------------------------------

    def _validate(self) -> tuple[bool, str]:
        try:
            self.install_config.validate()
        except (ValidationError, ValueError) as exc:
            return False, str(exc)

        if self.require_admin and not DiskFormatter.is_admin():
            return False, "Administrator privileges required. Right-click → Run as administrator."

        if self.target_disk.is_system:
            return False, (
                "Refusing to install: the selected disk is the system disk "
                f"({self.target_disk.display_name}). Choose another disk."
            )
        if self.target_disk.index is None:
            return False, (
                "Refusing to install: this disk's index is unknown, so it "
                "cannot be partitioned safely. On Windows, install the 'WMI' "
                "package and retry."
            )
        if self.boot_mode not in ("uefi", "bios", "hybrid"):
            return False, f"Unknown boot mode {self.boot_mode!r}."

        ok, msg = self.iso_handler.validate_iso(self.iso_path)
        if not ok:
            return False, msg
        self.iso_info = self.iso_handler.analyze_iso(self.iso_path)
        iso_bytes = self.iso_info.size_bytes

        if self.target_disk.size_bytes < 2 * 1024**3:
            return False, "Target disk must be at least 2 GB."
        if self.target_disk.size_bytes < iso_bytes + 2 * 1024**3:
            return False, (
                f"ISO ({self.iso_info.size_gb:.1f} GB) plus extracted system will not fit "
                f"target disk ({self.target_disk.size_gb:.1f} GB). Use a larger disk (8 GB+ recommended)."
            )

        # All tools are checked BEFORE anything destructive happens.
        if not tools.find_7z():
            return False, "7-Zip is required but was not found. Install it from https://7-zip.org"
        if not tools.find_mkfs_ext4() and not tools.wsl_available():
            return False, (
                "mkfs.ext4 not found. Install e2fsprogs on Linux, or on Windows "
                "install WSL2 and run: sudo apt install e2fsprogs"
            )
        if self.boot_mode == "bios" and not self._grub_factory().bios_assets_available():
            return False, (
                "BIOS boot requires bundled GRUB assets (i386-pc/boot.img + core.img). "
                "Run setup_grub_assets.py and rebuild, or choose UEFI/Hybrid boot mode."
            )

        try:
            free = shutil.disk_usage(tempfile.gettempdir()).free
        except OSError:
            free = None
        # Peak temp usage overlaps: extracted ISO tree (~1x ISO) plus the
        # unpacked staging rootfs (typically 2-3x ISO) at the same time.
        if free is not None and free < iso_bytes * 5 // 2:
            return False, (
                "Not enough free space in the temp directory: extraction needs "
                f"roughly 2.5x the ISO size ({iso_bytes * 5 // 2 / 2**30:.1f} GB) free."
            )

        return True, "Validation passed."

    def _default_partition(self, disk, boot_mode, config, log_cb) -> tuple[bool, str]:
        if boot_mode == "uefi":
            script = DiskFormatter.create_diskpart_script_uefi(disk.index, efi_mb=config.efi_size_mb)
        elif boot_mode == "bios":
            script = DiskFormatter.create_diskpart_script_bios(disk.index)
        else:
            script = DiskFormatter.create_diskpart_script_hybrid(disk.index, efi_mb=config.efi_size_mb)
        return DiskFormatter.run_diskpart(script, callback=log_cb)

    def _partition(self) -> tuple[bool, str]:
        self._log(f"Partitioning disk index {self.target_disk.index}...")
        self._log("WARNING: All data on this disk will be erased!")
        ok, output = self._partitioner(
            self.target_disk, self.boot_mode, self.install_config, self._log,
        )
        if not ok:
            return False, f"Partitioning failed: {output[:300]}"

        try:
            letters = self._letter_finder(self.target_disk.index)
        except Exception as exc:  # noqa: BLE001
            return False, f"Partitioned, but partition letters could not be read: {exc}"
        if not letters or len(letters) < 2:
            return False, (
                "Partitioned, but the EFI/boot and root partitions could not be "
                f"identified (letters found: {letters}). Aborting before writing the OS."
            )
        self._efi_letter = letters[0]
        self._root_letter = letters[-1]
        self._log(f"EFI/boot partition: {self._efi_letter} | Root partition: {self._root_letter}")

        try:
            self._efi_uuid = DiskFormatter.format_fat_serial(
                self._volume_serial_reader(self._efi_letter)
            )
        except Exception:  # noqa: BLE001 - fstab EFI entry is optional
            self._efi_uuid = None
            self._log("Warning: could not read EFI volume serial; fstab will omit the EFI entry.")

        if self.boot_mode == "bios":
            self._bios_offset = 512
        elif self.boot_mode == "hybrid":
            self._bios_offset = self._partition_offset_finder(self.target_disk.index, 2)
        return True, "Disk partitioned."

    def _make_image_path(self) -> str:
        fd, path = tempfile.mkstemp(prefix="linuxinst_root_", suffix=".img")
        os.close(fd)
        return path

    def _image_size_bytes(self) -> int:
        # Reserve whatever the non-root partitions take in this layout
        # (BIOS boot is a fixed 512 MB in the diskpart script; Hybrid adds
        # the 16 MB BIOS-boot partition), regardless of efi_size_mb.
        if self.boot_mode == "bios":
            overhead_mb = 512 + 64
        elif self.boot_mode == "hybrid":
            overhead_mb = self.install_config.efi_size_mb + 16 + 64
        else:
            overhead_mb = self.install_config.efi_size_mb + 64
        usable = self.target_disk.size_bytes - overhead_mb * 1024 * 1024
        # Round down to whole MiB.
        return max(0, (usable // (1024 * 1024)) * 1024 * 1024)

    def _write_image(self, image_path: str) -> tuple[bool, str]:
        total = os.path.getsize(image_path)
        try:
            writer = self._volume_writer_factory(self._root_letter)
        except Exception as exc:  # noqa: BLE001
            return False, f"Could not open root partition for writing: {exc}"
        try:
            with writer, open(image_path, "rb") as stream:
                write_stream(
                    writer, 0, stream, total,
                    progress=lambda done, tot: self.callback(
                        self._phase, 0.7 + 0.2 * (done / tot if tot else 0),
                        f"Writing to disk: {done / 2**30:.1f} / {tot / 2**30:.1f} GB",
                    ),
                    cancelled=lambda: self._cancelled,
                )
        except RawWriteCancelled:
            return False, "Cancelled while writing to disk. The target disk is incomplete!"
        except OSError as exc:
            return False, f"Writing to disk failed: {exc}"
        return True, "Image written."

    def _install_grub(self, staging_dir: str, efi_mount: str) -> tuple[bool, str]:
        grub = self._grub_factory()
        disk_writer = None
        try:
            if self.boot_mode in ("bios", "hybrid"):
                if self._bios_offset is None:
                    if self.boot_mode == "bios":
                        self._bios_offset = 512
                    else:
                        self._log("Warning: BIOS boot partition offset unknown; skipping BIOS sector write.")
                if self._bios_offset is not None:
                    try:
                        disk_writer = self._disk_writer_factory(self.target_disk.index)
                    except Exception as exc:  # noqa: BLE001
                        if self.boot_mode == "bios":
                            return False, f"Could not open disk for BIOS write: {exc}"
                        self._log(f"Warning: BIOS write unavailable ({exc}); UEFI boot remains.")
            return grub.install(
                staging_dir, efi_mount, self.root_uuid,
                disk_writer=disk_writer,
                bios_offset=self._bios_offset or 512,
            )
        finally:
            if disk_writer is not None:
                try:
                    disk_writer.close()
                except Exception:  # noqa: BLE001
                    pass

    def _verify(self, staging_dir: str, efi_mount: str) -> tuple[bool, str]:
        issues = []

        if self.boot_mode in ("uefi", "hybrid"):
            efi_boot = Path(efi_mount) / "EFI" / "Boot"
            if not efi_boot.is_dir():
                issues.append("EFI/Boot directory missing (no BOOTX64.EFI)")
            elif not any(p.suffix.upper() == ".EFI" for p in efi_boot.iterdir()):
                issues.append("No .EFI boot file in EFI/Boot")
        # In BIOS-only mode there is no ESP binary by design; boot.img/core.img
        # were written to the disk sectors during the GRUB phase and the
        # grub.cfg/kernel checks below cover the rest.

        cfg_path = Path(efi_mount) / "grub" / "grub.cfg"
        if not cfg_path.is_file():
            issues.append("grub.cfg missing on the boot partition")
        elif self.root_uuid not in cfg_path.read_text(errors="ignore"):
            issues.append("grub.cfg does not reference the installed root UUID")

        if not (Path(staging_dir) / "boot" / "vmlinuz").is_file():
            issues.append("Kernel missing from assembled system (/boot/vmlinuz)")
        if not (Path(staging_dir) / "etc" / "fstab").is_file():
            issues.append("/etc/fstab missing from assembled system")

        if issues:
            return False, "; ".join(issues)
        return True, "Installation verified."
