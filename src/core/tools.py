"""External tool discovery (7-Zip, mkfs.ext4, WSL, grub-mkimage).

Single home for "is this tool available and where" so the ISO handler, the
filesystem installer and the engine's preflight all agree. Discovery is
path-based, plus explicit WSL command probes where merely finding
``wsl.exe`` proves nothing about what is installed inside the distro.
"""

import re
import shutil
import subprocess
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


def find_diskpart() -> str | None:
    if sys.platform != "win32":
        return None
    return find_executable(["diskpart", "diskpart.exe"])


def seven_zip_version(seven_zip: str | None = None) -> tuple[int, ...] | None:
    """Parsed 7-Zip version (e.g. ``(25, 1)``), or None if undeterminable.

    Versions before 25.01 mishandle malicious symlink entries during
    extraction, which matters because we extract untrusted images while
    elevated — callers surface this as a warning, not a hard failure.
    """
    exe = seven_zip or find_7z()
    if not exe:
        return None
    try:
        result = subprocess.run([exe, "i"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"7-Zip\s+(\d+(?:\.\d+)+)", result.stdout or "")
    if not match:
        return None
    return tuple(int(p) for p in match.group(1).split("."))


def _wsl_command(command: str, timeout: int = 20) -> str | None:
    """Return the wsl.exe path if ``command`` exists inside the default
    WSL distro, else None. Finding wsl.exe alone proves nothing."""
    wsl = wsl_available()
    if not wsl:
        return None
    try:
        result = subprocess.run(
            [wsl, "-e", "sh", "-lc", f"command -v {command}"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0 and (result.stdout or "").strip():
        return wsl
    return None


def wsl_mkfs_available() -> str | None:
    """wsl.exe path only if mkfs.ext4 is actually installed in the distro."""
    return _wsl_command("mkfs.ext4")


def wsl_command_available(command: str) -> str | None:
    """wsl.exe path only if ``command`` exists inside the WSL distro."""
    return _wsl_command(command)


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
    }
