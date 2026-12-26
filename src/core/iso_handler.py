"""
ISO Handler - validation, analysis and distro detection.

Rules: a file is an ISO only if it carries the ISO 9660 signature;
EFI/BIOS capability is reported as unknown (False) when 7-Zip is not
available to inspect the contents — never assumed.
"""

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from . import tools


@dataclass
class ISOInfo:
    """Information about a Linux ISO file."""

    filepath: str
    filename: str
    size_bytes: int
    distro_name: str
    distro_version: str
    arch: str
    has_efi: bool
    has_bios: bool
    distro_type: str     # "casper", "live", "anaconda", "archiso", "suse", "generic"
    label: str
    # Populated only when a 7z listing was actually obtained (unknown
    # otherwise — never guessed). Lets preflight reject unsupported
    # (non-squashfs) images *before* any disk is erased.
    layout_known: bool = False
    has_squashfs: bool = False

    @property
    def size_gb(self) -> float:
        return self.size_bytes / (1024**3)

    @property
    def display_name(self) -> str:
        parts = [p for p in [self.distro_name, self.distro_version, self.arch] if p]
        return " ".join(parts) if parts else self.filename


# Order matters: more specific names first.
_DISTRO_PATTERNS = [
    ("Linux Mint", ["linuxmint", "linux-mint", "linux mint"]),
    ("Ubuntu", ["ubuntu"]),
    ("Debian", ["debian"]),
    ("Pop!_OS", ["pop-os", "popos"]),
    ("Fedora", ["fedora"]),
    ("CentOS", ["centos"]),
    ("Rocky Linux", ["rocky"]),
    ("AlmaLinux", ["almalinux"]),
    ("Arch Linux", ["archlinux", "arch"]),
    ("Manjaro", ["manjaro"]),
    ("openSUSE", ["opensuse", "tumbleweed", "leap"]),
    ("Kali Linux", ["kali"]),
    ("Zorin OS", ["zorin"]),
    ("MX Linux", ["mx-linux", "mxlinux"]),
    ("Alpine Linux", ["alpine"]),
    ("Gentoo", ["gentoo"]),
    ("Void Linux", ["voidlinux", "void"]),
    ("Slackware", ["slackware"]),
    ("Elementary OS", ["elementary"]),
]


class ISOHandler:
    """Handles ISO validation and analysis."""

    def __init__(self, callback: Callable | None = None):
        self.callback = callback or (lambda x: None)

    def _log(self, msg: str):
        self.callback(msg)

    def validate_iso(self, filepath: str) -> tuple[bool, str]:
        if not os.path.isfile(filepath):
            return False, "File does not exist."
        if not filepath.lower().endswith(".iso"):
            return False, "Must be a .iso file."
        size = os.path.getsize(filepath)
        if size < 100 * 1024 * 1024:
            return False, f"File too small ({size / (1024*1024):.0f} MB). Expected a Linux ISO."
        try:
            with open(filepath, "rb") as fh:
                fh.seek(32768)
                if fh.read(5) != b"CD001":
                    return False, "Not an ISO 9660 image (missing CD001 signature)."
        except OSError as exc:
            return False, f"Cannot read file: {exc}"
        return True, "Valid ISO."

    def analyze_iso(self, filepath: str) -> ISOInfo:
        info = ISOInfo(
            filepath=filepath,
            filename=os.path.basename(filepath),
            size_bytes=os.path.getsize(filepath),
            distro_name="", distro_version="", arch="",
            has_efi=False, has_bios=False, distro_type="generic", label="",
        )
        self._parse_filename(info.filename, info)
        self._inspect_contents(filepath, info)
        info.label = self._read_label(filepath)
        return info

    def _parse_filename(self, filename: str, info: ISOInfo):
        lowered = filename.lower()
        tokens = [t for t in re.split(r"[^a-z0-9]+", lowered) if t]

        for distro_name, patterns in _DISTRO_PATTERNS:
            # Require non-alphanumeric boundaries so "archive" does not match
            # "arch" and "minty" does not match "mint"; compound names such
            # as "archlinux"/"voidlinux" are listed as their own patterns.
            if any(
                re.search(rf"(?<![a-z0-9]){re.escape(pattern)}(?![a-z0-9])", lowered)
                for pattern in patterns
            ):
                info.distro_name = distro_name
                break

        version = None
        for pattern in [r"(?<![\d.])(\d+\.\d+(?:\.\d+)?)(?![\d.])", r"[-_](\d{2,4})[-_.]"]:
            match = re.search(pattern, filename)
            if match:
                version = match.group(1)
                break
        info.distro_version = version or ""

        for arch, keys in {
            "x86_64": ["amd64", "x86_64", "x64"],
            "aarch64": ["arm64", "aarch64"],
            "i386": ["i386", "i686"],
        }.items():
            if any(key in tokens or key in lowered for key in keys):
                info.arch = arch
                break
        if not info.arch:
            info.arch = "x86_64"

    def _inspect_contents(self, filepath: str, info: ISOInfo):
        seven_zip = self._find_7z()
        if not seven_zip:
            # Unknown, not assumed: leave has_efi/has_bios False.
            return
        try:
            result = subprocess.run(
                [seven_zip, "l", filepath], capture_output=True, text=True, timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired):
            return
        if result.returncode != 0:
            return  # listing unusable: layout stays unknown, not "unsupported"
        # 7z on Windows lists paths with backslashes; normalize once.
        listing = (result.stdout or "").lower().replace("\\", "/")
        info.layout_known = True
        info.has_squashfs = ".squashfs" in listing

        info.has_efi = any(x in listing for x in ["efi/boot", "grubx64.efi", "bootx64.efi"])
        info.has_bios = any(x in listing for x in ["isolinux", "syslinux", "/boot/grub/"])
        if "casper/" in listing:
            info.distro_type = "casper"
        elif "live/vmlinuz" in listing or "live/initrd" in listing:
            info.distro_type = "live"
        elif "isolinux/" in listing and "vmlinuz" in listing:
            info.distro_type = "anaconda"
        elif "arch/boot/" in listing:
            info.distro_type = "archiso"
        elif "boot/x86_64/loader/" in listing:
            info.distro_type = "suse"

    def _read_label(self, filepath: str) -> str:
        try:
            with open(filepath, "rb") as fh:
                fh.seek(32808)
                return fh.read(32).decode("ascii", errors="ignore").strip(" \t\r\n\x00")
        except OSError:
            return ""

    def _find_7z(self) -> str | None:
        return tools.find_7z()
