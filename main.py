#!/usr/bin/env python3
"""
Linux OS Installer - entry point.

Usage:
    python main.py                     # GUI wizard
    python main.py --check             # report dependency/tool status (exit 1 if missing)
    python main.py --cli --iso ubuntu.iso --disk 1 --boot-mode uefi \
        --hostname box1 --username alice --password-env INSTALLER_PW --assume-yes
    python main.py --cli --dry-run ... # validate and print the plan, change nothing
    python main.py --cli --alongside-windows --linux-size-gb 32 ...  # dual-boot: install alongside Windows

Exit codes: 0 success, 1 install/dependency failure, 2 usage/validation error.
"""

import argparse
import getpass
import os
import sys

from src.core import tools
from src.core.validation import (
    ValidationError,
    validate_hostname,
    validate_password,
    validate_timezone,
    validate_username,
)

__version__ = "2.0.0"


# -- injectable seams (patched by tests) --------------------------------------

def _input(prompt: str = "") -> str:
    return input(prompt)


def _getpass(prompt: str = "") -> str:
    return getpass.getpass(prompt)


def _is_admin() -> bool:
    from src.core.disk_manager import DiskFormatter

    return DiskFormatter.is_admin()


def _make_disk_detector():
    from src.core.disk_manager import DiskDetector

    return DiskDetector()


def _make_engine(**kwargs):
    from src.core.install_engine import InstallEngine

    return InstallEngine(**kwargs)


def _make_iso_handler():
    from src.core.iso_handler import ISOHandler

    return ISOHandler()


def _make_install_config(**kwargs):
    from src.core.filesystem import InstallConfig

    return InstallConfig(**kwargs)


# -- dependency check -----------------------------------------------------------

def check_deps() -> bool:
    """Print dependency status; True only when everything required exists."""
    status = tools.tool_status()
    ok = True
    labels = {
        "7z": "7-Zip",
        "mkfs.ext4": "mkfs.ext4 (e2fsprogs)",
        "wsl": "WSL2 (Windows)",
        "grub-mkimage": "grub-mkimage (asset setup only)",
        "debugfs": "debugfs (image verification, optional)",
    }
    for key, label in labels.items():
        value = status.get(key)
        print(f"  {label:38s} {'OK  ' + value if value else 'missing'}")

    if not status.get("7z"):
        print("Missing: 7-Zip — install from https://7-zip.org")
        ok = False
    if not status.get("mkfs.ext4") and not status.get("wsl"):
        print("Missing: mkfs.ext4 — install e2fsprogs (Linux) or WSL2+e2fsprogs (Windows)")
        ok = False

    try:
        import psutil  # noqa: F401
        print(f"  {'psutil':38s} OK")
    except ImportError:
        print(f"  {'psutil':38s} missing (pip install psutil)")
        ok = False

    try:
        import ttkbootstrap  # noqa: F401
        print(f"  {'ttkbootstrap (GUI)':38s} OK")
    except ImportError:
        print(f"  {'ttkbootstrap (GUI)':38s} missing (GUI unavailable; CLI still works)")

    print("All required dependencies OK." if ok else "Some required dependencies are missing.")
    return ok


# -- CLI -------------------------------------------------------------------------

def _prompt_validated(label: str, validator, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        raw = _input(f"  {label}{suffix}: ").strip()
        if not raw and default:
            raw = default
        try:
            return validator(raw)
        except ValidationError as exc:
            print(f"  Invalid: {exc}")


def _resolve_password(args) -> str:
    if args.password_env:
        value = os.environ.get(args.password_env, "")
        if not value:
            raise ValidationError(f"Environment variable {args.password_env} is not set.")
        return value
    if args.password:
        return args.password
    if args.assume_yes or args.dry_run:
        return ""
    while True:
        pw = _getpass("  Password for the new user: ")
        confirm = _getpass("  Confirm password: ")
        try:
            return validate_password(pw, confirm)
        except ValidationError as exc:
            print(f"  Invalid: {exc}")


def run_cli(args) -> int:
    print("=" * 55)
    print("  Linux OS Installer - CLI Mode")
    print("=" * 55)

    if not _is_admin():
        print("\nERROR: Administrator/root privileges are required.")
        return 1

    dualboot = bool(getattr(args, "alongside_windows", False))
    if dualboot:
        if args.linux_size_gb < 8:
            print("\nERROR: --linux-size-gb must be at least 8.")
            return 2
        if args.boot_mode != "uefi":
            print("  Note: dual-boot (alongside Windows) always uses UEFI boot mode; "
                  "the requested boot mode is ignored.")
    boot_mode = "uefi" if dualboot else args.boot_mode

    # --- ISO ---
    handler = _make_iso_handler()
    iso_path = args.iso
    while True:
        if not iso_path:
            iso_path = _input("\n  ISO path: ").strip().strip('"')
        ok, msg = handler.validate_iso(iso_path)
        if ok:
            break
        print(f"  Invalid ISO: {msg}")
        if args.iso or args.assume_yes:
            return 2
        iso_path = ""
    info = handler.analyze_iso(iso_path)
    print(f"  Detected: {info.display_name} ({info.size_gb:.1f} GB)")

    # --- Disk ---
    disks = _make_disk_detector().detect_all()
    if not disks:
        print("  No drives found.")
        return 1
    for disk in disks:
        if disk.is_system:
            marker = " [SYSTEM DISK - dual-boot target]" if dualboot else " [SYSTEM DISK - CANNOT SELECT]"
        else:
            marker = ""
        index_label = disk.index if disk.index is not None else "?"
        print(f"  Disk {index_label}: {disk.display_name}{marker}")

    target = None
    if args.disk is not None:
        if dualboot:
            for disk in disks:
                if disk.index == args.disk and disk.is_system and disk.index is not None:
                    target = disk
            if target is None:
                print(f"\nERROR: Dual-boot (--alongside-windows) requires the system disk; "
                      f"disk {args.disk} is not it (or its index is unknown).")
                return 2
        else:
            for disk in disks:
                if disk.index == args.disk and disk.is_system:
                    print(f"\nERROR: Disk {args.disk} is the system disk and cannot be overwritten.")
                    return 2
            for disk in disks:
                if disk.index == args.disk and disk.is_selectable:
                    target = disk
            if target is None:
                print(f"\nERROR: No selectable disk with index {args.disk}.")
                return 2
    else:
        while target is None:
            raw = _input("\n  Drive number: ").strip()
            try:
                chosen = int(raw)
            except ValueError:
                print("  Please enter a number from the list above.")
                continue
            if dualboot:
                for disk in disks:
                    if disk.index == chosen and disk.is_system and disk.index is not None:
                        target = disk
                if target is None:
                    print("  Dual-boot installs alongside Windows: pick the SYSTEM disk's number.")
                continue
            for disk in disks:
                if disk.index == chosen and disk.is_system:
                    print("  That is the system disk — refusing. Pick another drive.")
                    chosen = None
            if chosen is None:
                continue
            for disk in disks:
                if disk.index == chosen and disk.is_selectable:
                    target = disk
            if target is None:
                print("  No selectable disk with that number.")

    # --- Settings ---
    try:
        # Flag-provided values are validated too — bypassing validation via
        # flags (especially on --dry-run) must not be possible.
        hostname = (
            validate_hostname(args.hostname) if args.hostname
            else _prompt_validated("Hostname", validate_hostname, "linux")
        )
        username = (
            validate_username(args.username) if args.username
            else _prompt_validated("Username", validate_username, "user")
        )
        timezone = (
            validate_timezone(args.timezone) if args.timezone
            else _prompt_validated("Timezone", validate_timezone, "UTC")
        )
        password = _resolve_password(args)
        if password:
            password = validate_password(password)
        elif not args.dry_run:
            print("\nERROR: A password is required (use --password-env VAR or answer the prompt).")
            return 2
    except ValidationError as exc:
        print(f"\nERROR: {exc}")
        return 2

    print(f"\n  ISO:     {os.path.basename(iso_path)}")
    print(f"  Target:  {target.display_name} (Disk {target.index})")
    print(f"  Boot:    {boot_mode}")
    print(f"  Host:    {hostname}  User: {username}  TZ: {timezone}")
    if dualboot:
        print(f"  Mode:    Install alongside Windows (Linux partition {args.linux_size_gb} GB, "
              "taken from the Windows partition)")
        print("  WARNING: The Windows partition will shrink; Windows files are not erased. Back up first!")
    else:
        print("  WARNING: All data on the target disk will be erased!")

    if args.dry_run:
        print("\nDry run: no changes made.")
        return 0

    if not args.assume_yes:
        if _input("\n  Proceed? (type 'yes'): ").strip().lower() != "yes":
            print("  Cancelled.")
            return 0

    config = _make_install_config(
        hostname=hostname, username=username, password=password, timezone=timezone,
    )
    engine = _make_engine(
        iso_path=iso_path,
        target_disk=target,
        boot_mode=boot_mode,
        install_mode="dualboot" if dualboot else "erase",
        dualboot_size_mb=args.linux_size_gb * 1024,
        install_config=config,
        callback=lambda phase, progress, msg: print(f"  [{phase.value}] ({progress * 100:.0f}%) {msg}"),
    )
    ok, msg = engine.run()
    print(f"\n  {'SUCCESS' if ok else 'FAILED'}: {msg}")
    return 0 if ok else 1


def run_gui() -> int:
    from src.gui.wizard import main as gui_main

    gui_main()
    return 0


# -- entry ------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Linux OS Installer")
    parser.add_argument("--check", action="store_true", help="Check dependencies and exit")
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument("--cli", action="store_true", help="Command-line mode")
    parser.add_argument("--iso", help="Path to the Linux ISO")
    parser.add_argument("--disk", type=int, help="Target disk index (system disk refused unless --alongside-windows)")
    parser.add_argument("--alongside-windows", action="store_true",
                        help="Dual-boot: shrink the Windows partition on the system disk and install alongside it (UEFI/GPT)")
    parser.add_argument("--linux-size-gb", type=int, default=32,
                        help="Linux partition size for --alongside-windows, in GB (minimum 8)")
    parser.add_argument("--boot-mode", choices=["uefi", "bios", "hybrid"], default="hybrid")
    parser.add_argument("--hostname")
    parser.add_argument("--username")
    parser.add_argument("--password", help="Password (prefer --password-env; visible in shell history)")
    parser.add_argument("--password-env", metavar="VAR", help="Env var holding the new user's password")
    parser.add_argument("--timezone", default=None)
    parser.add_argument("--assume-yes", action="store_true", help="Skip interactive confirmation")
    parser.add_argument("--dry-run", action="store_true", help="Validate inputs and print the plan only")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.version:
        print(__version__)
        return 0
    if args.check:
        return 0 if check_deps() else 1
    if args.cli:
        return run_cli(args)
    return run_gui()


if __name__ == "__main__":
    sys.exit(main())
