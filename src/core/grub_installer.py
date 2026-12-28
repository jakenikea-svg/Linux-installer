"""
GRUB bootloader installation for the *installed* system.

Order matters: this runs after the rootfs has been assembled. The EFI
binary is taken from bundled assets when present, otherwise from the
extracted system itself (including signed-shim layouts). Missing binaries
are a hard failure — the old version logged a note and reported success.

BIOS boot writes real boot code: ``boot.img[0:446]`` at sector 0 (keeping
the partition table intact) and ``core.img`` at the BIOS boot offset
(sector 1 on MBR, the BIOS-boot partition on GPT), through a RawWriter.
"""

import shutil
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

# grub-bios-setup patches these fields in boot.img (util/setup.c):
_BOOT_KERNEL_SECTOR_OFF = 0x5C  # grub_uint64 LE: first sector of core.img
_BOOT_DRIVE_OFF = 0x64           # grub_uint8: 0xFF = "current boot disk"
_SECTOR = 512
_BLOCKLIST_ENTRY = struct.Struct("<QHH")  # first_sector, len, segment


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_assets_dir(
    explicit=None,
    _frozen: bool = False,
    _meipass=None,
    _exe_dir=None,
    _repo_root=None,
) -> Path:
    """Locate the bundled GRUB assets directory.

    Frozen (PyInstaller) builds look under ``sys._MEIPASS`` first, then
    next to the executable (``_internal`` layout included); a source
    checkout falls back to ``<repo>/assets/grub``.
    """
    if explicit:
        return Path(explicit)
    candidates = []
    if _frozen:
        if _meipass:
            candidates.append(Path(_meipass) / "assets" / "grub")
        if _exe_dir:
            candidates.append(Path(_exe_dir) / "_internal" / "assets" / "grub")
            candidates.append(Path(_exe_dir) / "assets" / "grub")
    candidates.append(Path(_repo_root or _REPO_ROOT) / "assets" / "grub")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[-1]


_REPO_ROOT = _repo_root()
_FROZEN = getattr(sys, "frozen", False)


def _default_assets_dir() -> Path:
    return resolve_assets_dir(
        _frozen=_FROZEN,
        _meipass=getattr(sys, "_MEIPASS", None),
        _exe_dir=str(Path(sys.executable).resolve().parent) if _FROZEN else None,
        _repo_root=str(_REPO_ROOT),
    )


@dataclass
class EfiBootloader:
    """An EFI boot binary found in assets or in the extracted system."""

    boot_binary: Path               # copied to EFI/Boot/BOOTX64.EFI
    grub_binary: Path | None = None   # copied alongside (shim setups)
    modules_dir: Path | None = None
    is_shim: bool = False


class GrubInstaller:
    """Installs GRUB (UEFI and/or BIOS) for an assembled rootfs."""

    def __init__(
        self,
        efi_mount: str = "",
        boot_mode: str = "uefi",
        assets_dir=None,
        callback: Callable | None = None,
    ):
        self.efi_mount = efi_mount
        self.boot_mode = boot_mode
        self.assets_dir = Path(assets_dir) if assets_dir else _default_assets_dir()
        self.callback = callback or (lambda x: None)

    def _log(self, msg: str):
        self.callback(msg)

    # -- locating binaries ------------------------------------------------------

    def locate_efi_bootloader(self, staging_dir: str) -> EfiBootloader | None:
        staging = Path(staging_dir)
        staged_mods = staging / "usr" / "lib" / "grub" / "x86_64-efi"
        modules = staged_mods if staged_mods.is_dir() else None
        staged_grubs = sorted(staging.glob("boot/efi/EFI/*/grubx64.efi"))

        # 1. Signed shim from the ISO itself — the only choice that boots
        #    with Secure Boot enabled, so it outranks bundled assets.
        shim_patterns = [
            "usr/lib/shim/shimx64.efi.signed",
            "usr/lib/shim/shimx64.efi",
            "boot/efi/EFI/*/shimx64.efi",
            "boot/efi/EFI/*/shim.efi.signed",
        ]
        for pattern in shim_patterns:
            for shim in sorted(staging.glob(pattern)):
                grub = shim.parent / "grubx64.efi"
                if not grub.is_file() and staged_grubs:
                    grub = staged_grubs[0]
                return EfiBootloader(
                    boot_binary=shim,
                    grub_binary=grub if grub.is_file() else None,
                    modules_dir=modules,
                    is_shim=True,
                )

        # 2. GRUB shipped in the extracted system's EFI partition.
        for candidate in staged_grubs:
            return EfiBootloader(boot_binary=candidate, modules_dir=modules)

        # 3. Bundled assets.
        assets_efi = self.assets_dir / "grubx64.efi"
        assets_mods = self.assets_dir / "x86_64-efi"
        if assets_efi.is_file():
            return EfiBootloader(
                boot_binary=assets_efi,
                modules_dir=assets_mods if assets_mods.is_dir() else modules,
            )

        # 4. Monolithic binary in the extracted system.
        direct = staging / "usr" / "lib" / "grub" / "x86_64-efi" / "grubx64.efi"
        if direct.is_file():
            return EfiBootloader(boot_binary=direct, modules_dir=modules)
        return None

    def bios_assets_available(self) -> bool:
        pc = self.assets_dir / "i386-pc"
        return (pc / "boot.img").is_file() and (pc / "core.img").is_file()

    # -- UEFI --------------------------------------------------------------------

    def install_uefi(self, staging_dir: str, efi_mount: str) -> tuple[bool, str]:
        located = self.locate_efi_bootloader(staging_dir)
        if located is None:
            return False, (
                "No GRUB EFI binary found (not in bundled assets and not in "
                "the extracted system). Run scripts/setup_grub_assets.py and rebuild, "
                "or use an ISO that ships grubx64.efi."
            )

        esp = Path(efi_mount)
        boot_dir = esp / "EFI" / "Boot"
        boot_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(located.boot_binary, boot_dir / "BOOTX64.EFI")
        if located.grub_binary and located.grub_binary != located.boot_binary:
            shutil.copy2(located.grub_binary, boot_dir / "grubx64.efi")
        self._log("Copied GRUB EFI binary to the EFI system partition.")

        if located.modules_dir:
            mod_dst = esp / "grub" / "x86_64-efi"
            if mod_dst.exists():
                shutil.rmtree(mod_dst)
            shutil.copytree(located.modules_dir, mod_dst)
            self._log("Copied UEFI GRUB modules.")

        font_src = self.assets_dir / "unicode.pf2"
        if not font_src.is_file():
            staged_font = Path(staging_dir) / "usr" / "share" / "grub" / "unicode.pf2"
            font_src = staged_font if staged_font.is_file() else font_src
        if font_src.is_file():
            fonts_dir = esp / "grub" / "fonts"
            fonts_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(font_src, fonts_dir / "unicode.pf2")
        return True, "UEFI GRUB installed."

    # -- BIOS ----------------------------------------------------------------------

    @staticmethod
    def patch_boot_and_core(boot_img: bytes, core_img: bytes, bios_offset: int) -> tuple[bytes, bytes]:
        """Patch template boot.img/core.img for embedding at ``bios_offset``.

        Mirrors what ``grub-bios-setup`` does: point boot.img's
        ``kernel_sector`` (offset 0x5C) at the core image and fill in the
        absolute blocklist in core.img's first sector. Without this a
        GPT BIOS-boot partition (offset ≫ sector 1) is never found.
        Raises ValueError on implausible inputs rather than writing
        boot code that cannot work.
        """
        if bios_offset % _SECTOR != 0:
            raise ValueError(f"BIOS offset {bios_offset} is not sector-aligned.")
        if len(boot_img) < 446:
            raise ValueError(f"boot.img too small ({len(boot_img)} bytes).")
        if len(core_img) < _SECTOR:
            raise ValueError(f"core.img too small ({len(core_img)} bytes).")
        target_sector = bios_offset // _SECTOR

        boot = bytearray(boot_img[:446])
        struct.pack_into("<Q", boot, _BOOT_KERNEL_SECTOR_OFF, target_sector)
        boot[_BOOT_DRIVE_OFF] = 0xFF

        core = bytearray(core_img)
        core_sectors = (len(core) + _SECTOR - 1) // _SECTOR
        entries: list[int] = []
        off = _SECTOR - _BLOCKLIST_ENTRY.size
        while off >= 0:
            _first, length, _segment = _BLOCKLIST_ENTRY.unpack_from(core, off)
            if length == 0:
                break
            if length > core_sectors + 64:
                raise ValueError("core.img blocklist looks invalid; refusing to patch.")
            entries.append(off)
            off -= _BLOCKLIST_ENTRY.size
        if not entries:
            raise ValueError("core.img has no blocklist entry to patch.")
        first_val = _BLOCKLIST_ENTRY.unpack_from(core, entries[0])[0]
        delta = target_sector - first_val
        for entry_off in entries:
            first, length, segment = _BLOCKLIST_ENTRY.unpack_from(core, entry_off)
            _BLOCKLIST_ENTRY.pack_into(core, entry_off, first + delta, length, segment)
        return bytes(boot), bytes(core)

    def install_bios(self, writer, bios_offset: int = 512) -> tuple[bool, str]:
        """Write boot.img (first 446 bytes only) + core.img via a RawWriter."""
        pc = self.assets_dir / "i386-pc"
        boot_img = pc / "boot.img"
        core_img = pc / "core.img"
        if not boot_img.is_file() or not core_img.is_file():
            return False, (
                "BIOS GRUB assets (i386-pc/boot.img, core.img) not found. "
                "Run scripts/setup_grub_assets.py on Linux and rebuild."
            )
        if writer is None:
            return False, "BIOS GRUB install requires a raw disk writer."

        try:
            boot_code, core_code = self.patch_boot_and_core(
                boot_img.read_bytes(), core_img.read_bytes(), bios_offset,
            )
        except ValueError as exc:
            return False, (
                f"Could not patch GRUB BIOS boot code for offset {bios_offset}: {exc} "
                "Regenerate assets with scripts/setup_grub_assets.py."
            )
        writer.write_at(0, boot_code)
        writer.write_at(bios_offset, core_code)
        self._log("Wrote BIOS boot code (boot.img/core.img).")
        return True, "BIOS GRUB installed."

    # -- config ----------------------------------------------------------------------

    def generate_grub_cfg(self, root_uuid: str) -> str:
        return f"""# GRUB configuration - generated by Linux OS Installer
set timeout=10
set default=0
set gfxpayload=keep

insmod all_video
insmod gfxterm
insmod font
insmod part_gpt
insmod part_msdos
insmod ext2
insmod fat
insmod normal
insmod search
insmod search_fs_uuid
insmod linux
insmod chain
insmod configfile

terminal_output gfxterm

if [ -f /grub/fonts/unicode.pf2 ]; then
    loadfont /grub/fonts/unicode.pf2
fi

search --set=root --fs-uuid {root_uuid} --no-floppy

menuentry "Linux (Installed)" {{
    linux /boot/vmlinuz root=UUID={root_uuid} ro quiet splash
    initrd /boot/initrd.img
}}

menuentry "Linux (Recovery Mode)" {{
    linux /boot/vmlinuz root=UUID={root_uuid} ro single
    initrd /boot/initrd.img
}}

menuentry "Linux (Safe Graphics)" {{
    linux /boot/vmlinuz root=UUID={root_uuid} ro nomodeset quiet splash
    initrd /boot/initrd.img
}}

if [ "${{grub_platform}}" = "efi" ]; then
    menuentry "UEFI Firmware Settings" {{
        fwsetup
    }}
fi

menuentry "Reboot" {{
    reboot
}}

menuentry "Power Off" {{
    halt
}}
"""

    def write_grub_cfg(self, grub_dir, root_uuid: str) -> Path:
        directory = Path(grub_dir)
        directory.mkdir(parents=True, exist_ok=True)
        cfg_path = directory / "grub.cfg"
        cfg_path.write_text(self.generate_grub_cfg(root_uuid), encoding="utf-8")
        return cfg_path

    # -- orchestration -----------------------------------------------------------------

    def install(
        self,
        staging_dir: str,
        efi_mount: str,
        root_uuid: str,
        disk_writer=None,
        bios_offset: int = 512,
    ) -> tuple[bool, str]:
        if self.boot_mode not in ("uefi", "bios", "hybrid"):
            return False, f"Unknown boot mode {self.boot_mode!r}."
        if self.boot_mode in ("uefi", "hybrid"):
            ok, msg = self.install_uefi(staging_dir, efi_mount)
            if not ok:
                return False, msg
        if self.boot_mode in ("bios", "hybrid"):
            ok, msg = self.install_bios(disk_writer, bios_offset=bios_offset)
            if not ok:
                # Hybrid was explicitly requested: a silently BIOS-less
                # "success" is how unbootable-on-legacy machines ship.
                return False, msg

        cfg_target = Path(efi_mount) / "grub" if efi_mount else None
        if cfg_target is not None:
            self.write_grub_cfg(cfg_target, root_uuid)
            self._log("Written grub.cfg to the boot partition.")
        self.write_grub_cfg(Path(staging_dir) / "boot" / "grub", root_uuid)
        return True, "GRUB installed."
