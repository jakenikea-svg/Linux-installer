#!/usr/bin/env python3
"""
Build script — the single source of truth for packaging (CI uses this too).

Usage:
    python build.py                # onedir build
    python build.py --onefile      # single-file build (what CI ships)
    python build.py --console      # keep a console (for --cli/--check in the exe)
    python build.py --clean        # remove build artifacts

Notes:
  * Bundled GRUB assets (assets/grub/grubx64.efi ...) are included when
    present. Generate them first with scripts/setup_grub_assets.py on Linux;
    without them the installer falls back to the ISO's own GRUB binaries.
  * On Windows the exe is built with --uac-admin so it always starts
    elevated instead of relying on "Run as administrator".
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
APP_NAME = "LinuxOSInstaller"
ASSETS = PROJECT / "assets"
sys.path.insert(0, str(PROJECT))
APP_VERSION = "unknown"
try:
    from src import __version__ as APP_VERSION
except Exception:  # noqa: BLE001 - build must not fail on version lookup
    pass


def clean():
    print("Cleaning...")
    for directory in [PROJECT / "build", PROJECT / "dist"]:
        if directory.exists():
            shutil.rmtree(directory)
            print(f"  Removed {directory}")
    spec = PROJECT / f"{APP_NAME}.spec"
    if spec.exists():
        spec.unlink()
    print("Done.")


def build(onefile=False, console=False, require_grub_assets=False):
    print(f"Building {APP_NAME} v{APP_VERSION}...")
    ASSETS.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--name", APP_NAME,
        "--noconfirm",
        "--clean",
        "--collect-all", "ttkbootstrap",
    ]
    if not console:
        cmd.append("--windowed")
    if sys.platform == "win32":
        cmd.append("--uac-admin")

    grub_efi = ASSETS / "grub" / "grubx64.efi"
    if require_grub_assets and not grub_efi.is_file():
        print("\nBUILD FAILED: --require-grub-assets set but assets/grub/grubx64.efi is missing.")
        print("Generate assets on Linux first: python scripts/setup_grub_assets.py")
        sys.exit(2)
    if ASSETS.exists() and any(ASSETS.iterdir()):
        separator = os.pathsep  # ';' on Windows, ':' on POSIX
        cmd.extend(["--add-data", f"{ASSETS}{separator}assets"])
        if grub_efi.is_file():
            print(f"  Including bundled GRUB assets from {ASSETS}")
        else:
            print("  WARNING: assets/grub/grubx64.efi not found — the exe will rely on")
            print("           each ISO's own GRUB binaries. Run scripts/setup_grub_assets.py to bundle GRUB.")

    hidden = [
        "psutil",
        "src.core.disk_manager", "src.core.filesystem", "src.core.grub_installer",
        "src.core.install_engine", "src.core.iso_handler", "src.core.validation",
        "src.core.tools", "src.core.raw_writer", "src.gui.wizard",
    ]
    if sys.platform == "win32":
        hidden.append("wmi")
    for module in hidden:
        cmd.extend(["--hidden-import", module])

    cmd.append("--onefile" if onefile else "--onedir")
    cmd.append(str(PROJECT / "main.py"))

    print("\n  Running PyInstaller...\n")
    result = subprocess.run(cmd, cwd=str(PROJECT))
    suffix = ".exe" if sys.platform == "win32" else ""
    out = PROJECT / "dist" / f"{APP_NAME}{suffix}"
    if result.returncode == 0:
        print(f"\n{'=' * 55}\n  BUILD SUCCESSFUL!\n  Output: {out if onefile else out.parent / APP_NAME}\n{'=' * 55}")
    else:
        print(f"\n  BUILD FAILED (exit code {result.returncode})")
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--onefile", action="store_true", help="Single-file build")
    parser.add_argument("--console", action="store_true", help="Keep console instead of --windowed")
    parser.add_argument("--clean", action="store_true", help="Remove build artifacts and exit")
    parser.add_argument(
        "--require-grub-assets", action="store_true",
        help="Fail the build unless bundled GRUB assets exist (release builds)",
    )
    args = parser.parse_args()

    if args.clean:
        clean()
    else:
        build(
            onefile=args.onefile, console=args.console,
            require_grub_assets=args.require_grub_assets,
        )
