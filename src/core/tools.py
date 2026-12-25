"""External tool discovery (7-Zip, mkfs.ext4, WSL, grub-mkimage).

Single home for "is this tool available and where" so the ISO handler, the
filesystem installer and the engine's preflight all agree. Discovery is
path-based only (no executing `--help` probes).
"""

import shutil
import sys
from pathlib import Path

_WIN_7Z_PATHS = [
    r"C:\Program Files\7-Zip\7z.exe",
    r"C:\Program Files (x86)\7-Zip\7z.exe",
]
_POSIX_SBIN = ["/sbin", "/usr/sbin"]


def find_executable(names, extra_paths=()) -> str | None:
    """Return the path of the first available executable, or None."""
    for name in names:
        if "\\" in name or "/" in name:
            if Path(name).is_file():
                return name
            continue
        found = shutil.which(name)
        if found:
            return found
    for extra in extra_paths:
        if Path(extra).is_file():
            return str(extra)
    return None


def find_7z() -> str | None:
    if sys.platform == "win32":
        return find_executable(["7z", "7z.exe"], _WIN_7Z_PATHS)
    return find_executable(["7z", "7za"], _POSIX_SBIN + [str(Path(p) / "7z") for p in _POSIX_SBIN])


def find_mkfs_ext4() -> str | None:
    found = shutil.which("mkfs.ext4") or shutil.which("mke2fs")
    if found:
        return found
    if sys.platform != "win32":
        for directory in _POSIX_SBIN:
            candidate = Path(directory) / "mkfs.ext4"
            if candidate.is_file():
                return str(candidate)
    return None


def find_grub_mkimage() -> str | None:
    return find_executable(["grub-mkimage", "grub2-mkimage"])


def find_unsquashfs() -> str | None:
    """Native unsquashfs (squashfs-tools). Preferred over 7-Zip for squashfs
    extraction where available: it preserves symlinks (including absolute
    ones 7-Zip refuses to create), devices and xattrs faithfully."""
    found = shutil.which("unsquashfs")
    if found:
        return found
    if sys.platform != "win32":
        for directory in _POSIX_SBIN:
            candidate = Path(directory) / "unsquashfs"
            if candidate.is_file():
                return str(candidate)
    return None


def find_debugfs() -> str | None:
    found = shutil.which("debugfs")
    if found:
        return found
    if sys.platform != "win32":
        for directory in _POSIX_SBIN:
            candidate = Path(directory) / "debugfs"
            if candidate.is_file():
                return str(candidate)
    return None


def wsl_available() -> str | None:
    """Path to wsl.exe when running on Windows with WSL present."""
    if sys.platform != "win32":
        return None
    return shutil.which("wsl.exe") or shutil.which("wsl")


def win_path_to_wsl(path) -> str:
    """Translate a Windows path to its WSL mount path.

    ``C:\\Users\\a b`` -> ``/mnt/c/Users/a b``. Raises ValueError for
    relative paths and UNC paths (no drive letter to translate).
    """
    text = str(path).strip()
    if text.startswith("\\\\"):
        raise ValueError(f"UNC paths cannot be translated to WSL paths: {path!r}")
    if len(text) < 2 or text[1] != ":" or not text[0].isalpha():
        raise ValueError(f"Expected an absolute Windows path like C:\\...: {path!r}")
    drive = text[0].lower()
    rest = text[2:].replace("\\", "/")
    return f"/mnt/{drive}{rest}"


def tool_status() -> dict:
    """Snapshot of every external tool the installer depends on."""
    return {
        "7z": find_7z(),
        "mkfs.ext4": find_mkfs_ext4(),
        "wsl": wsl_available(),
        "grub-mkimage": find_grub_mkimage(),
        "debugfs": find_debugfs(),
    }
