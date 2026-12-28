#!/usr/bin/env python3
"""
GRUB asset setup — run on Linux with GRUB installed.

Builds everything the installer bundles for offline GRUB deployment:
  assets/grub/grubx64.efi          (standalone UEFI binary)
  assets/grub/x86_64-efi/          (UEFI modules)
  assets/grub/i386-pc/boot.img     (BIOS boot code)
  assets/grub/i386-pc/core.img     (BIOS core image)
  assets/grub/unicode.pf2          (font, when available)

Returns a non-zero exit code unless both the UEFI and BIOS assets were
created, so build scripts never silently ship an .exe without a bootloader.

Usage: python scripts/setup_grub_assets.py
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
GRUB_DIR = PROJECT / "assets" / "grub"

EFI_MODULES = [
    "all_video", "boot", "btrfs", "cat", "chain", "configfile", "echo",
    "efi_gop", "efi_uga", "ext2", "fat", "font", "gfxmenu", "gfxterm",
    "gzio", "halt", "help", "iso9660", "jpeg", "keystatus", "linux",
    "loadenv", "loopback", "ls", "normal", "ntfs", "ntfscomp", "part_gpt",
    "part_msdos", "png", "probe", "read", "reboot", "regexp", "search",
    "search_fs_file", "search_fs_uuid", "search_label", "sleep", "squash4",
    "terminal", "terminfo", "test", "true", "video", "xfs",
]

BIOS_MODULES = [
    "biosdisk", "part_msdos", "ext2", "fat", "normal", "linux", "configfile",
    "search", "search_fs_file", "search_fs_uuid", "search_label", "gzio",
    "halt", "help", "loopback", "ls", "reboot", "test", "true", "echo",
    "cat", "chain", "loadenv", "sleep", "terminal", "terminfo",
]


def _existing_modules(modules_dir, modules):
    """Drop modules this GRUB build doesn't ship.

    Modules come and go between GRUB releases (e.g. ``efi_uga`` was
    removed in 2.14, merged into ``efi_gop``) and grub-mkimage fails
    hard on the first missing ``.mod`` — so filter to what exists.
    """
    present = [m for m in modules if (Path(modules_dir) / f"{m}.mod").is_file()]
    skipped = [m for m in modules if m not in present]
    if skipped:
        print(f"  Skipping modules not in this GRUB build: {', '.join(skipped)}")
    return present


def _first_dir(candidates):
    for directory in candidates:
        if os.path.isdir(directory):
            return directory
    return None


def _run_mkimage(mkimage, fmt, output: Path, modules, prefix="/grub", config=None):
    cmd = [mkimage, "-O", fmt, "-o", str(output), "-p", prefix]
    config_path = None
    try:
        if config is not None:
            # GRUB 2.14 dropped "-c -" (config from stdin): mkimage now
            # fails with "cannot open `-`". Hand it a real temp file.
            with tempfile.NamedTemporaryFile(
                "wb", suffix=".cfg", delete=False
            ) as fh:
                fh.write(config)
                config_path = fh.name
            cmd += ["-c", config_path]
        result = subprocess.run(cmd + modules, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"  grub-mkimage failed to run: {exc}")
        return False
    finally:
        if config_path is not None:
            Path(config_path).unlink(missing_ok=True)
    if result.returncode == 0 and output.exists():
        print(f"  Created: {output} ({output.stat().st_size / 1024:.0f} KB)")
        return True
    err = result.stderr.decode("utf-8", errors="replace")[:200]
    print(f"  grub-mkimage failed: {err}")
    return False


def setup() -> bool:
    print("Setting up GRUB assets...\n")
    GRUB_DIR.mkdir(parents=True, exist_ok=True)

    grub_mkimage = shutil.which("grub-mkimage") or shutil.which("grub2-mkimage")
    if not grub_mkimage:
        print("grub-mkimage not found. Install GRUB modules, e.g. on Debian/Ubuntu:")
        print("  sudo apt install grub-efi-amd64-bin grub-pc-bin")
        create_placeholder()
        return False

    efi_mods = _first_dir(["/usr/lib/grub/x86_64-efi", "/usr/lib/grub2/x86_64-efi",
                           "/usr/share/grub/x86_64-efi"])
    bios_mods = _first_dir(["/usr/lib/grub/i386-pc", "/usr/lib/grub2/i386-pc"])

    if not efi_mods and not bios_mods:
        print("No GRUB module directories found (/usr/lib/grub/*-efi, *-pc).")
        print("Install grub-efi-amd64-bin and grub-pc-bin, then retry.")
        create_placeholder()
        return False

    efi_ok = False
    if efi_mods:
        print(f"Found EFI modules: {efi_mods}")
        embedded_cfg = b"search --set=root --file /grub/grub.cfg --no-floppy\nset prefix=($root)/grub\n"
        efi_ok = _run_mkimage(
            grub_mkimage, "x86_64-efi", GRUB_DIR / "grubx64.efi",
            _existing_modules(efi_mods, EFI_MODULES),
            config=embedded_cfg,
        )
        mod_dst = GRUB_DIR / "x86_64-efi"
        if mod_dst.exists():
            shutil.rmtree(mod_dst)
        shutil.copytree(efi_mods, mod_dst)
        print(f"  Copied EFI modules to {mod_dst}")
    else:
        print("Warning: no x86_64-efi modules found; UEFI assets will be incomplete.")

    bios_ok = False
    if bios_mods:
        print(f"Found BIOS modules: {bios_mods}")
        pc_dst = GRUB_DIR / "i386-pc"
        pc_dst.mkdir(parents=True, exist_ok=True)
        boot_src = Path(bios_mods) / "boot.img"
        boot_ok = boot_src.is_file()
        if boot_ok:
            shutil.copy2(boot_src, pc_dst / "boot.img")
            print("  Copied boot.img")
        else:
            print(f"  Warning: {boot_src} not found; BIOS install will be unavailable.")
        # Embedded early config (mirrors the EFI one): locate the
        # partition carrying /grub/grub.cfg (boot FAT partition in BIOS
        # mode, ESP in hybrid mode) instead of assuming a fixed prefix
        # filesystem — essential on GPT where core.img sits in the raw
        # BIOS-boot partition.
        bios_cfg = (
            b"search --no-floppy --file /grub/grub.cfg --set=root\n"
            b"set prefix=($root)/grub\n"
            b"configfile ($root)/grub/grub.cfg\n"
        )
        core_ok = _run_mkimage(
            grub_mkimage, "i386-pc", pc_dst / "core.img",
            _existing_modules(bios_mods, BIOS_MODULES), config=bios_cfg,
        )
        bios_ok = bool(boot_ok and core_ok)
        # Ship the full module set too (rescue/manual use, per-target mkimage).
        try:
            shutil.copytree(bios_mods, pc_dst, dirs_exist_ok=True)
        except OSError as exc:
            print(f"  Warning: could not copy i386-pc modules: {exc}")
    else:
        print("Warning: no i386-pc modules found; BIOS assets unavailable.")

    for font_path in ["/usr/share/grub/unicode.pf2", "/usr/lib/grub/unicode.pf2"]:
        if os.path.isfile(font_path):
            shutil.copy2(font_path, GRUB_DIR / "unicode.pf2")
            print(f"  Copied font: {font_path}")
            break

    if efi_ok and bios_ok:
        print("\nGRUB assets ready!")
    else:
        missing = [n for n, ok in (("UEFI", efi_ok), ("BIOS", bios_ok)) if not ok]
        print(f"\nGRUB assets INCOMPLETE (missing: {', '.join(missing)}).")
    # Fail loudly unless *both* boot paths were generated: callers (CI,
    # build scripts) must never silently ship an exe without BIOS GRUB.
    return bool(efi_ok and bios_ok)


def create_placeholder():
    for directory in [GRUB_DIR / "x86_64-efi", GRUB_DIR / "i386-pc"]:
        directory.mkdir(parents=True, exist_ok=True)
    readme = GRUB_DIR / "README.txt"
    if readme.exists():
        return  # never clobber the tracked placeholder README
    readme.write_text(
        "GRUB Assets\n===========\n\n"
        "Required files:\n"
        "  grubx64.efi    - UEFI boot loader\n"
        "  x86_64-efi/    - UEFI modules\n"
        "  i386-pc/       - BIOS modules (boot.img + core.img)\n"
        "  unicode.pf2    - Font\n\n"
        "Run on Linux with GRUB installed:\n"
        "  sudo apt install grub-efi-amd64-bin grub-pc-bin\n"
        "  python scripts/setup_grub_assets.py\n"
    )
    print(f"Created placeholder at {GRUB_DIR}")


if __name__ == "__main__":
    sys.exit(0 if setup() else 1)
