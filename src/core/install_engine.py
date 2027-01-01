"""
Installation engine — orchestrates the full install.

Pipeline (preflight is entirely non-destructive):
  validate/preflight → assemble and size-check staging rootfs →
  revalidate target → partition → identify ESP/root letters →
  generate config (real UUIDs) → grub.cfg into staging → swapfile →
  ext4 image → raw-write image to root partition → GRUB (EFI files / BIOS
  sectors) → verify (failure = failed install).

Every destructive seam (partitioner, writer factories, letter lookup) is
injectable, which is how the pipeline is unit tested without real disks.
Cancellation is honoured between phases and inside the raw writer.
"""

import logging
import os
import re
import shutil
import sys
import tempfile
import uuid as uuid_module
from collections.abc import Callable
from enum import Enum
from pathlib import Path

from . import tools
from .disk_manager import DiskDetector, DiskDevice, DiskFormatter
from .filesystem import FilesystemInstaller, InstallConfig, dir_size
from .grub_installer import GrubInstaller
from .iso_handler import ISOHandler
from .raw_writer import (
    RawWriteCancelled,
    WindowsDiskReader,
    WindowsDiskWriter,
    WindowsVolumeReader,
    WindowsVolumeWriter,
    write_stream,
)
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
        volume_reader_factory=None,
        disk_reader_factory=None,
        target_revalidator=None,
        letter_finder=None,
        partition_offset_finder=None,
        volume_serial_reader=None,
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
        self._volume_reader_factory = volume_reader_factory or (
            lambda letter: WindowsVolumeReader(letter)
        )
        self._disk_reader_factory = disk_reader_factory or (
            lambda index: WindowsDiskReader(index)
        )
        self._reader_injected = volume_reader_factory is not None or disk_reader_factory is not None
        self._target_revalidator = target_revalidator
        self._letter_finder = letter_finder or DiskFormatter.find_partition_letters
        self._partition_offset_finder = partition_offset_finder or DiskFormatter.get_partition_offset
        self._volume_serial_reader = volume_serial_reader or DiskFormatter.get_volume_serial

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
            if self._cancelled:
                return self._fail("Cancelled.", 0.0)

            # Assemble BEFORE partitioning: an unsupported ISO, a missing
            # kernel, a cancelled extraction, or a rootfs too large for
            # the target must all fail with the target disk untouched.
            staging_dir = tempfile.mkdtemp(prefix="linuxinst_stage_")

            self._update(InstallPhase.EXTRACTING_OS, 0.05, "Extracting Linux OS from ISO...")
            ok, msg, _distro = self.fs_installer.assemble_rootfs(
                self.iso_path, staging_dir,
                progress_callback=lambda done, total: self.callback(
                    self._phase, 0.05 + 0.3 * (done / total if total else 0),
                    "Extracting root filesystem...",
                ),
            )
            if not ok:
                return self._fail(msg, 0.45)
            if self._cancelled:
                return self._fail("Cancelled (target disk untouched).", 0.05)

            # Pre-partition fit check (config + swapfile are generated
            # later; budget for them plus a safety margin).
            staged = dir_size(staging_dir)
            swap_bytes = max(0, self.install_config.swap_size_mb) * 1024 * 1024
            planned_image = self._image_size_bytes()
            if staged + swap_bytes + 512 * 1024 * 1024 > planned_image:
                return self._fail(
                    f"Extracted system ({staged / 2**30:.1f} GB) does not fit "
                    f"the root partition ({planned_image / 2**30:.1f} GB). "
                    "Nothing was erased; use a larger disk.", 0.35,
                )

            self._update(InstallPhase.PARTITIONING, 0.4, "Partitioning target disk...")
            ok, msg = self._partition()
            if not ok:
                return self._fail(msg, 0.42)
            if self._cancelled:
                return self._fail("Cancelled after partitioning (disk is already partitioned).", 0.42)

            efi_mount = _mount(self._efi_letter)

            self._update(InstallPhase.CONFIGURING, 0.5, "Configuring installed system...")
            self.root_uuid = str(uuid_module.uuid4())
            grub = self._grub_factory()
            self.fs_installer.generate_system_config(
                staging_dir, self.install_config, self.root_uuid, efi_uuid=self._efi_uuid,
            )
            grub.write_grub_cfg(Path(staging_dir) / "boot" / "grub", self.root_uuid)
            if self.install_config.swap_size_mb > 0:
                self.fs_installer.create_swapfile(staging_dir, self.install_config.swap_size_mb)
            if self._cancelled:
                return self._fail("Cancelled before writing image (disk is already partitioned).", 0.5)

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

    def _revalidate_target(self) -> tuple[bool, str]:
        """Re-resolve the selected disk immediately before use.

        Disk indices can change when drives are swapped between the
        user's selection and the install; the cached device must be
        positively matched (serial first) or the install refuses.
        Skipped off-Windows unless a revalidator was injected.
        """
        strict_serial = sys.platform == "win32"
        original_serial = DiskDetector.serial_identity(self.target_disk.serial)
        if strict_serial and not original_serial:
            return False, (
                "Refusing to install: this Windows target has no usable stable "
                "device serial. Choose a disk that reports a serial number."
            )
        if self._target_revalidator is None and not strict_serial:
            return True, ""
        if self._target_revalidator is not None:
            fresh = self._target_revalidator(self.target_disk)
        else:
            try:
                devices = DiskDetector().detect_all()
            except Exception as exc:  # noqa: BLE001 - refuse rather than guess
                return False, f"Could not re-check drives before installing: {exc}"
            fresh = DiskDetector.rematch(
                devices, self.target_disk, require_serial=strict_serial,
            )
        if fresh is None:
            return False, (
                "Refusing to install: the selected drive "
                f"({self.target_disk.display_name}) is no longer present or "
                "has changed. Re-select the target drive."
            )
        if strict_serial and DiskDetector.serial_identity(fresh.serial) != original_serial:
            return False, (
                "Refusing to install: the target's stable device serial could "
                "not be confirmed. Re-select the target drive."
            )
        self.target_disk = fresh
        if fresh.is_system or getattr(fresh, "system_detection_unknown", False):
            return False, (
                "Refusing to install: the re-checked target is (or may be) "
                f"the system disk ({fresh.display_name})."
            )
        if fresh.index is None:
            return False, "Refusing to install: re-checked target has no known disk index."
        return True, ""

    def _revalidate_partition_map(self) -> tuple[bool, str]:
        """On Windows, bind saved letters back to the currently matched disk.

        This is a best-effort check, not an atomic guarantee: Windows still
        opens the eventual writer by volume letter after this lookup.
        """
        if sys.platform != "win32":
            return True, ""
        ok, msg = self._revalidate_target()
        if not ok:
            return False, msg
        try:
            letters = self._letter_finder(self.target_disk.index)
        except Exception as exc:  # noqa: BLE001 - fail closed before writing
            return False, f"Could not re-check target partitions before writing: {exc}"
        if (
            not letters or len(letters) < 2
            or letters[0] != self._efi_letter
            or letters[-1] != self._root_letter
        ):
            return False, (
                "Refusing to write: the target's EFI/root drive-letter mapping "
                "changed after partitioning. Reconnect and re-select the target."
            )
        return True, ""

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
        if getattr(self.target_disk, "system_detection_unknown", False):
            return False, (
                "Refusing to install: the system disk could not be positively "
                "identified, so no target can be proven safe. Retry, or "
                "ensure the 'WMI' package is installed on Windows."
            )
        ok, msg = self._revalidate_target()
        if not ok:
            return False, msg
        if self.boot_mode not in ("uefi", "bios", "hybrid"):
            return False, f"Unknown boot mode {self.boot_mode!r}."

        ok, msg = self.iso_handler.validate_iso(self.iso_path)
        if not ok:
            return False, msg
        self.iso_info = self.iso_handler.analyze_iso(self.iso_path)
        iso_bytes = self.iso_info.size_bytes

        if self.iso_info.arch and self.iso_info.arch != "x86_64":
            return False, (
                f"Unsupported ISO architecture {self.iso_info.arch!r}: "
                "only x86_64 images are supported."
            )
        # Only refuse on positive evidence from a listing; "unknown"
        # (no usable 7z listing) is left to the assembly stage's failure.
        if getattr(self.iso_info, "layout_known", False) and not getattr(
            self.iso_info, "has_squashfs", False
        ):
            return False, (
                f"Unsupported ISO ({self.iso_info.display_name}): no squashfs "
                "root filesystem found. Only squashfs-based live images "
                "(Ubuntu/Debian-live/Arch-style) are supported. "
                "Refusing before erasing anything; choose a supported ISO."
            )

        seven_zip = tools.find_7z()
        version = tools.seven_zip_version(seven_zip) if seven_zip else None
        if version is not None and version < (25, 1):
            self._log(
                "Warning: 7-Zip older than 25.01 detected — upgrade from "
                "https://7-zip.org before extracting untrusted ISOs."
            )

        if self.target_disk.size_bytes < 2 * 1024**3:
            return False, "Target disk must be at least 2 GB."
        if self.target_disk.size_bytes < iso_bytes + 2 * 1024**3:
            return False, (
                f"ISO ({self.iso_info.size_gb:.1f} GB) plus extracted system will not fit "
                f"target disk ({self.target_disk.size_gb:.1f} GB). Use a larger disk (8 GB+ recommended)."
            )

        # All tools are checked BEFORE anything destructive happens.
        if not seven_zip:
            return False, "7-Zip is required but was not found. Install it from https://7-zip.org"
        if not tools.find_mkfs_ext4() and not tools.wsl_mkfs_available():
            return False, (
                "mkfs.ext4 not found (also probed inside WSL: wsl.exe alone "
                "is not enough). Install e2fsprogs on Linux, or on Windows "
                "install WSL2 and run: sudo apt install e2fsprogs squashfs-tools"
            )
        if self.boot_mode in ("bios", "hybrid") and not self._grub_factory().bios_assets_available():
            return False, (
                "BIOS/Hybrid boot requires bundled GRUB assets "
                "(i386-pc/boot.img + core.img). Run scripts/setup_grub_assets.py and "
                "rebuild, or choose UEFI boot mode. Refusing before erasing."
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
        # Re-check after extraction and preflight, directly before the first
        # destructive operation. The earlier validation can become stale
        # while a large ISO is being assembled.
        ok, msg = self._revalidate_target()
        if not ok:
            return False, msg

        partition_index = self.target_disk.index
        self._log(f"Partitioning disk index {partition_index}...")
        self._log("WARNING: All data on this disk will be erased!")
        ok, output = self._partitioner(
            self.target_disk, self.boot_mode, self.install_config, self._log,
        )
        if not ok:
            # Tail, not head: diskpart's banner is first, its error is last.
            return False, f"Partitioning failed: {output[-500:]}"

        # Diskpart selects by a mutable disk number. Confirm the selected
        # serial still resolves uniquely before trusting any returned letters.
        ok, msg = self._revalidate_target()
        if not ok:
            return False, f"Partitioned, but target identity changed: {msg}"
        if self.target_disk.index != partition_index:
            return False, (
                "Partitioned, but the target was re-enumerated to a different "
                f"disk index ({partition_index} to {self.target_disk.index}). "
                "Aborting before selecting partition letters."
            )

        try:
            letters = self._letter_finder(partition_index)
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
        ok, msg = self._revalidate_partition_map()
        if not ok:
            return False, msg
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
        ok, msg = self._revalidate_partition_map()
        if not ok:
            return False, msg
        grub = self._grub_factory()
        disk_writer = None
        result: tuple[bool, str]
        try:
            if self.boot_mode in ("bios", "hybrid"):
                if self._bios_offset is None:
                    if self.boot_mode == "bios":
                        self._bios_offset = 512
                    else:
                        return False, (
                            "BIOS boot partition offset unknown; refusing to "
                            "report a hybrid install whose legacy boot path "
                            "was never written."
                        )
                try:
                    disk_writer = self._disk_writer_factory(self.target_disk.index)
                except Exception as exc:  # noqa: BLE001
                    return False, f"Could not open disk for BIOS write: {exc}"
            result = grub.install(
                staging_dir, efi_mount, self.root_uuid,
                disk_writer=disk_writer,
                bios_offset=self._bios_offset or 512,
            )
        finally:
            if disk_writer is not None:
                try:
                    disk_writer.close()
                except Exception as exc:  # noqa: BLE001
                    # A failed flush means boot code may not be on disk.
                    result = (False, f"Flush to disk failed after GRUB install: {exc}")
        return result

    def _readback_applies(self) -> bool:
        """Raw read-back runs on Windows (real disks) or whenever a reader
        factory was injected (tests/file-backed targets)."""
        return self._reader_injected or sys.platform == "win32"

    def _verify_root_readback(self, issues: list[str]) -> None:
        if not self._readback_applies():
            return
        reader = None
        try:
            reader = self._volume_reader_factory(self._root_letter)
            block = reader.read_at(1024, 120)
            if len(block) < 120:
                issues.append("Root partition read-back too short (no ext4 superblock)")
                return
            magic = block[56:58]
            found_uuid = str(uuid_module.UUID(bytes=block[104:120]))
            if magic != b"\x53\xef":
                issues.append("Root partition read-back: ext4 magic missing (image not written?)")
            elif found_uuid != self.root_uuid.lower():
                issues.append(
                    f"Root partition read-back: UUID {found_uuid} != installed {self.root_uuid}"
                )
        except Exception as exc:  # noqa: BLE001
            issues.append(f"Could not read back root partition: {exc}")
        finally:
            if reader is not None:
                try:
                    reader.close()
                except Exception:  # noqa: BLE001
                    pass

    def _verify_bios_readback(self, issues: list[str]) -> None:
        if self._bios_offset is None:
            issues.append("BIOS boot offset unknown; legacy boot path unverified")
            return
        if not self._readback_applies():
            return
        reader = None
        try:
            reader = self._disk_reader_factory(self.target_disk.index)
            sector0 = reader.read_at(0, 512)
            if len(sector0) < 512 or sector0[510:512] != b"\x55\xaa":
                issues.append("BIOS read-back: MBR boot signature (0x55AA) missing")
                return
            grub = self._grub_factory()
            assets_dir = getattr(grub, "assets_dir", None)
            if assets_dir is not None:
                core_path = Path(assets_dir) / "i386-pc" / "core.img"
                if core_path.is_file():
                    expected = core_path.read_bytes()
                    got = reader.read_at(self._bios_offset, len(expected))
                    if got != expected:
                        issues.append("BIOS read-back: core.img on disk does not match installed asset")
                else:
                    issues.append("BIOS assets core.img missing; legacy boot unverified")
        except Exception as exc:  # noqa: BLE001
            issues.append(f"Could not read back BIOS boot sectors: {exc}")
        finally:
            if reader is not None:
                try:
                    reader.close()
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

        cfg_path = Path(efi_mount) / "grub" / "grub.cfg"
        if not cfg_path.is_file():
            issues.append("grub.cfg missing on the boot partition")
        elif self.root_uuid not in cfg_path.read_text(errors="ignore"):
            issues.append("grub.cfg does not reference the installed root UUID")

        if not (Path(staging_dir) / "boot" / "vmlinuz").is_file():
            issues.append("Kernel missing from assembled system (/boot/vmlinuz)")
        if not (Path(staging_dir) / "etc" / "fstab").is_file():
            issues.append("/etc/fstab missing from assembled system")

        # Read back what is actually on the target, not just staging:
        # a truncated USB write or unwritten BIOS sectors must fail here.
        self._verify_root_readback(issues)
        if self.boot_mode in ("bios", "hybrid"):
            self._verify_bios_readback(issues)

        if issues:
            return False, "; ".join(issues)
        return True, "Installation verified."
