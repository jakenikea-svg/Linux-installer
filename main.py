#!/usr/bin/env python3
"""
Linux OS Installer - entry point.

Usage:
    python main.py                     # GUI wizard
    python main.py --check             # report dependency/tool status (exit 1 if missing)
    python main.py --cli --iso ubuntu.iso --disk 1 --boot-mode uefi \
        --hostname box1 --username alice --password-env INSTALLER_PW --assume-yes
    python main.py --cli --dry-run ... # validate and print the plan, change nothing

Exit codes: 0 success, 1 install/dependency failure, 2 usage/validation error.
"""

import argparse
import getpass
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from src import __version__  # noqa: E402  (single source of truth)
from src.core import tools
from src.core.validation import (
    ValidationError,
    validate_hostname,
    validate_password,
    validate_timezone,
    validate_username,
)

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


# -- logging --------------------------------------------------------------------

def log_file_path() -> Path:
    """Where the rotating diagnostic log lives (never silently nowhere,
    which is where a --windowed exe's stderr goes)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "LinuxOSInstaller" / "installer.log"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "linux-installer" / "installer.log"


def configure_logging() -> Path:
    """Configure root logging once: stderr + rotating file. Idempotent."""
    path = log_file_path()
    root = logging.getLogger()
    if getattr(root, "_linux_installer_configured", False):
        return path
    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    root.addHandler(stream)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(formatter)
        root.addHandler(handler)
    except OSError:
        pass  # stderr handler still covers console runs
    root._linux_installer_configured = True  # type: ignore[attr-defined]
    return path


# -- dependency check -----------------------------------------------------------

def check_deps() -> bool:
    """Print dependency status; True only when an install can start."""
    if sys.platform == "win32":
        print("Windows installation is temporarily unavailable in this draft.")
        print("Safe Windows system/boot/EFI disk identification is unresolved; no install can start.")
        return False

    status = tools.tool_status()
    ok = True
    labels = {
        "7z": "7-Zip",
        "mkfs.ext4": "mkfs.ext4 (e2fsprogs)",
        "wsl": "WSL2 (Windows)",
        "grub-mkimage": "grub-mkimage (asset setup only)",
    }
    seven_zip = status.get("7z")
    version = tools.seven_zip_version(seven_zip) if seven_zip else None
    version_suffix = f" {'.'.join(map(str, version))}" if version else ""
    if version is not None and version < (25, 1):
        version_suffix += " (upgrade to 25.01+ recommended)"
    for key, label in labels.items():
        value = status.get(key)
        extra = version_suffix if key == "7z" and value else ""
        print(f"  {label:38s} {'OK  ' + value + extra if value else 'missing'}")

    if not seven_zip:
        print("Missing: 7-Zip — install from https://7-zip.org")
        ok = False

    wsl_mkfs = None
    if not status.get("mkfs.ext4"):
        wsl_mkfs = tools.wsl_mkfs_available()
        if wsl_mkfs:
            print(f"  {'mkfs.ext4 via WSL2':38s} OK  {wsl_mkfs} (probed inside distro)")
    if not status.get("mkfs.ext4") and not wsl_mkfs:
        print("Missing: mkfs.ext4 — install e2fsprogs (Linux) or WSL2 + `sudo apt install e2fsprogs squashfs-tools` (Windows)")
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

    if sys.platform == "win32":
        diskpart = tools.find_diskpart()
        print(f"  {'diskpart':38s} {'OK  ' + diskpart if diskpart else 'missing'}")
        if not diskpart:
            ok = False
        try:
            import wmi  # noqa: F401
            print(f"  {'WMI (disk detection)':38s} OK")
        except ImportError:
            print(f"  {'WMI (disk detection)':38s} missing (pip install WMI) — disks will be locked")
        admin = _is_admin()
        print(f"  {'administrator rights':38s} {'OK' if admin else 'missing (run elevated)'}")
        if not admin:
            ok = False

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

    if sys.platform == "win32":
        print("\nERROR: Windows installation is temporarily disabled in this draft.")
        print("Safe system/boot/EFI disk identification is unresolved; no disk was modified.")
        return 1

    if not _is_admin():
        print("\nERROR: Administrator/root privileges are required.")
        return 1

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
            marker = " [SYSTEM DISK - CANNOT SELECT]"
        elif getattr(disk, "system_detection_unknown", False):
            marker = " [LOCKED - system disk could not be positively identified]"
        else:
            marker = ""
        index_label = disk.index if disk.index is not None else "?"
        print(f"  Disk {index_label}: {disk.display_name}{marker}")

    target = None
    if args.disk is not None:
        for disk in disks:
            if disk.index == args.disk and disk.is_system:
                print(f"\nERROR: Disk {args.disk} is the system disk and cannot be overwritten.")
                return 2
            if disk.index == args.disk and getattr(disk, "system_detection_unknown", False):
                print(f"\nERROR: Disk {args.disk} is locked: the system disk could not be positively identified.")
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
            for disk in disks:
                if disk.index == chosen and disk.is_system:
                    print("  That is the system disk — refusing. Pick another drive.")
                    chosen = None
                elif disk.index == chosen and getattr(disk, "system_detection_unknown", False):
                    print("  Drives are locked because the system disk could not be identified — refusing.")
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
    print(f"  Boot:    {args.boot_mode}")
    print(f"  Host:    {hostname}  User: {username}  TZ: {timezone}")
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
        boot_mode=args.boot_mode,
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
    parser.add_argument("--disk", type=int, help="Target disk index (system disk is refused)")
    parser.add_argument("--boot-mode", choices=["uefi", "bios", "hybrid"], default="hybrid")
    parser.add_argument("--hostname")
    parser.add_argument("--username")
    parser.add_argument("--password", help="Password (prefer --password-env; visible in shell history)")
    parser.add_argument("--password-env", metavar="VAR", help="Env var holding the new user's password")
    parser.add_argument("--timezone", default=None)
    parser.add_argument("--assume-yes", action="store_true", help="Skip interactive confirmation")
    parser.add_argument("--dry-run", action="store_true", help="Validate inputs and print the plan only")
    return parser


_CLI_ONLY_PREFIXES = (
    "--iso", "--disk", "--boot-mode", "--hostname", "--username",
    "--password", "--password-env", "--timezone", "--assume-yes", "--dry-run",
)


def main(argv=None) -> int:
    configure_logging()
    argv_list = list(sys.argv[1:]) if argv is None else list(argv)
    # CLI-only flags without --cli would otherwise be silently ignored
    # while the GUI launches — a nasty surprise in scripts/cron.
    if not any(a == "--cli" or a == "--check" or a == "--version" for a in argv_list):
        stray = [a for a in argv_list if any(a == p or a.startswith(p + "=") for p in _CLI_ONLY_PREFIXES)]
        if stray:
            print(f"ERROR: {stray[0]} requires --cli (add --cli or remove the flag).", file=sys.stderr)
            return 2
    try:
        args = build_parser().parse_args(argv_list)
    except SystemExit as exc:  # argparse usage errors / --help
        return int(exc.code or 0)
    try:
        if args.version:
            print(__version__)
            return 0
        if args.check:
            return 0 if check_deps() else 1
        if args.cli:
            return run_cli(args)
        return run_gui()
    except EOFError:
        print("\nERROR: input closed (EOF) — nothing was installed.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nERROR: interrupted by user.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
