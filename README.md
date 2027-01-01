# Linux OS Installer

[![CI + Release](https://github.com/jakenikea-svg/Linux-installer/actions/workflows/ci.yml/badge.svg)](https://github.com/jakenikea-svg/Linux-installer/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/jakenikea-svg/Linux-installer)](https://github.com/jakenikea-svg/Linux-installer/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Installs Linux from an ISO directly onto a drive** — USB stick, external HDD/SSD, SD card. It extracts the OS, builds a real ext4 filesystem, writes it to the target's root partition, and installs GRUB — like a proper OS installer, not a bootable-USB maker.

> ⛔ **TEMPORARY WINDOWS STOPGAP — Windows installs are disabled in this draft.** Known Windows disk-identification failure cases remain unresolved, so Windows disks are shown locked and the install engine rejects every Windows install before validation, staging, partitioning, or writing—even if a target is injected or misclassified. This is not a hardware-binding fix. The stopgap covers the supported GUI/CLI installation flow, including the engine entrypoint used by those flows; it does not claim to block every callable low-level raw-disk API. Previously published releases are unchanged. Do not remove the stopgap until reliable system-volume, boot-disk, and EFI-disk binding is independently designed and reviewed. This stopgap does not alter non-Windows behavior.

> ⚠️ When an install path is supported, **the tool erases the target disk completely.** Double-check the drive you select and back up anything you care about first.

## Download

Prebuilt Windows binaries and source archives are published as GitHub Releases:

- **[Latest versioned release](https://github.com/jakenikea-svg/Linux-installer/releases/latest)** — `LinuxOSInstaller.exe` plus the auto-generated **Source code (zip / tar.gz)** archives.
- **[Rolling `latest` release](https://github.com/jakenikea-svg/Linux-installer/releases/tag/latest)** — refreshed on every green build of `main`.

Every shipped exe is built by CI with bundled GRUB assets (`--require-grub-assets`), passes lint + the full test suite on Linux **and** Windows first, and is smoke-tested (`--version` must exit 0) before publishing. The build is unsigned, so Windows SmartScreen may warn — choose *More info → Run anyway*.

## Features

- Real **ext4 root filesystem** built from the ISO's squashfs rootfs and raw-written to the target — symlinks and POSIX permissions preserved (no NTFS root, no mangled metadata)
- **Temporary Windows safety stopgap (this draft)**: Windows disks are all locked and Windows installs are rejected before staging or destructive operations because reliable system/boot/EFI disk identification is unresolved; this does not claim to solve hardware binding. Non-Windows checks remain unchanged.
- **Preflight before destructive work**: admin rights, 7-Zip (version-checked), `mkfs.ext4` (native or probed inside WSL2), temp space, ISO architecture/layout — and the rootfs is extracted and size-checked *before* the target is erased
- **Honest verification**: the installed drive is read back (ext4 superblock + UUID, MBR signature and `core.img` bytes, ESP contents, kernel/fstab in the image) — verification failure means the install reports failure
- **No plaintext secrets in the image**: first-boot stores only a SHA-512-crypt hash of your password (pure-Python hashing, no `crypt` module); machine-id reset, pre-generated SSH host keys removed
- Real **GRUB installation** for UEFI, BIOS and Hybrid boot (patched `boot.img`/`core.img` for the actual disk layout, signed-shim preference for Secure Boot ISOs)
- 7-step **GUI wizard** (ttkbootstrap) and a scriptable **CLI** with exit codes, `--dry-run` and `--check`

## How it works

| Step | What happens |
|------|--------------|
| 1 | Preflight checks (admin rights, 7-Zip, `mkfs.ext4` probed natively or inside WSL, space, ISO architecture/layout, target re-matched by serial and proven not to be the system disk) — and the rootfs is **assembled and size-checked before partitioning**, so unsupported/oversized images fail with the target untouched |
| 2 | The target is partitioned with diskpart: EFI (FAT32) + Linux root. Hybrid adds a BIOS-boot partition; BIOS boot code is patched (`grub-bios-setup`-style) to point at the embedded `core.img` |
| 3 | The ISO's squashfs root filesystem is extracted into a staging tree, kernel + initrd are paired and copied to `/boot` |
| 4 | System config is generated against a fresh root UUID: fstab, hostname, timezone, keyboard, network, swapfile, first-boot user script |
| 5 | An ext4 image of the staging tree is built (`mkfs.ext4`) and written raw to the root partition |
| 6 | GRUB is installed **after** extraction: EFI binary + modules on the ESP, `grub.cfg` pointing at `root=UUID=…`; in BIOS modes the real boot code (`boot.img`/`core.img`) is written to the disk |
| 7 | The result is verified **by reading the target back**: ext4 superblock magic + UUID on the root partition, MBR signature and `core.img` bytes for BIOS/hybrid, bootloader + `grub.cfg` on the boot partition, kernel/fstab in the image. **Verification failure = failed install** — the wizard never reports success for a drive it could not read back |

## Supported ISOs

Squashfs-based live images on x86_64:

- **Ubuntu family** (casper: Ubuntu, Mint, Pop!_OS, Zorin, Elementary…)
- **Debian-live family** (Debian, Kali, MX…)
- **Archiso** (Arch, Manjaro)

ISOs without a squashfs rootfs (e.g. Fedora's netinstall-style images) now fail with a clear "unsupported" message instead of a fake success. That constraint is deliberate — copying live-media files to a partition does not produce an installed system.

## Requirements

- The packaged **Windows 10/11** installation path is temporarily disabled in this draft. The Windows/elevated, diskpart, and WSL2 requirements formerly listed here apply only to a future reviewed version that re-enables Windows installs.
- **7-Zip** — https://7-zip.org
- **`mkfs.ext4`** — the formerly documented WSL2 setup is future-only. On Linux, source mode is for development/testing; real partitioning remains Windows/diskpart-specific and is not a supported native Linux install path.
- A target drive of **8 GB or more recommended** (the extracted system is much larger than the ISO; the installer hard-refuses disks under 2 GB or smaller than the ISO + 2 GB, and checks the extracted size against the planned root partition before erasing)
- Python 3.10+ only if you run/build from source

## Usage

### GUI

The packaged .exe and GUI install flow are intended for Windows, but **Windows installation is unavailable in this draft**: the wizard clearly reports that all drives are locked. Previously documented Windows installation steps apply only to a future reviewed version. Previously published releases are unchanged.

### CLI

The commands below describe the intended Windows CLI interface for a future reviewed version; **in this draft on native Windows, `--check` exits 1 and `--cli` exits 1 immediately with an unavailable message, before prompting, scanning disks, or doing installation work.** On non-Windows, `--check` continues to check dependencies; the real partition/write path is Windows-specific and not a supported Linux install route.

```cmd
python main.py --check
python main.py --cli --iso ubuntu-24.04.iso --disk 1 --boot-mode hybrid ^
    --hostname box1 --username alice --timezone Europe/London ^
    --password-env INSTALLER_PW --assume-yes
python main.py --cli --dry-run --iso ubuntu-24.04.iso --disk 1 --password-env INSTALLER_PW
```

Exit codes: `0` success · `1` install/dependency failure (including Windows installs unavailable in this draft) · `2` usage/validation error (including CLI flags passed without `--cli`, and EOF on an interactive prompt). The future `--disk` interface refers to a Windows disk index. Prefer `--password-env` over `--password` (shell history).

## Boot modes & Secure Boot

- **Hybrid** (recommended): GPT with both EFI and BIOS-boot partitions. Requires bundled BIOS GRUB assets.
- **UEFI**: GPT, EFI only.
- **BIOS**: MBR. Requires bundled BIOS GRUB assets (`scripts/setup_grub_assets.py`) — the installer checks this *before* partitioning and refuses BIOS/Hybrid mode without them, and a hybrid install whose legacy boot path failed is reported as a failure, not a warning.

Secure Boot: when the ISO ships a signed shim, it is used. A bundled unsigned GRUB may require Secure Boot to be disabled — if the drive doesn't appear in the boot menu, check that first.

## Building from source

```cmd
pip install -e ".[build]"      :: or ".[dev]" for test/lint tooling
python build.py --onefile
:: Output: dist\LinuxOSInstaller.exe
```

CI generates the bundled GRUB assets on Linux (`scripts/setup_grub_assets.py`, needs `grub-efi-amd64-bin` + `grub-pc-bin`), passes them to the Windows build job, and **fails the build if they are missing** (`build.py --require-grub-assets`) — a shipped exe always carries a bootloader. BIOS and Hybrid modes require these assets; without them the installer refuses those modes before erasing anything (UEFI mode falls back to each ISO's own GRUB binaries).

See [docs/RELEASE.md](docs/RELEASE.md) for how releases are cut and what the CI publishes.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| "7-Zip is required but was not found" | Install 7-Zip, then restart the app |
| "mkfs.ext4 not found" | `sudo apt install e2fsprogs` (Linux), or install WSL2 + e2fsprogs (Windows) |
| Disk shows "index ?" / "🔒 LOCKED" / not selectable | Its Windows disk index couldn't be determined (WMI missing), or the system disk could not be positively identified (all drives lock fail-closed). Run `pip install WMI` from source, or use the .exe |
| Drive won't boot, Secure Boot on | Try a shim-providing ISO or disable Secure Boot for the unsigned bundled GRUB |
| Something else failed | Save the installation log (available on the Done screen too), or check the rotating log file: `%LOCALAPPDATA%\LinuxOSInstaller\installer.log` on Windows, `~/.local/state/linux-installer/installer.log` on Linux |

## Known limitations

- Partitioning is Windows-only (diskpart). Running from source on Linux is supported for development/testing of the filesystem/GRUB stages, not for partitioning real disks.
- The Windows raw-write paths are isolated behind testable seams and unit-tested with fakes (including on a Windows CI job), but are **not** exercised against real hardware in CI — first real-hardware reports are welcome. A VM boot smoke test (SeaBIOS + UEFI) of a produced image is the top testing TODO.
- Only squashfs-based live ISOs are supported (see above).

## Roadmap

Ideas parked for future versions:

- **Same-disk dual-boot** — install Linux alongside an existing OS on one disk instead of wiping it (partition shrink + coexisting bootloaders).
- **Broader ISO layout support** — beyond squashfs live images (per-distro installers).
- **VM boot smoke tests** in CI (SeaBIOS + UEFI) for produced images.

## Development

```bash
pip install -e ".[dev]"   # pytest + ruff; ".[build]" adds PyInstaller
ruff check .
python -m pytest -q
```

The version lives in exactly one place: `src/__version__` (`src/__init__.py`) — `pyproject.toml`, the build and the GUI all read it from there. Dependencies are single-sourced in `pyproject.toml` extras (`dev`, `build`). See `CONTRIBUTING.md` for the safety rules that apply to destructive code, and `SECURITY.md` for reporting vulnerabilities.

Project layout:

```
main.py                          # entry point (--check / --cli / GUI), exit codes
build.py                         # single-source PyInstaller build
scripts/setup_grub_assets.py     # generate bundled GRUB binaries (Linux)
src/core/
  validation.py                  # hostname/username/password/timezone rules
  tools.py                       # 7-Zip / mkfs.ext4 / WSL discovery
  disk_manager.py                # disk detection (system-disk lockout), diskpart scripts
  iso_handler.py                 # ISO validation & analysis
  filesystem.py                  # staging assembly, config generation, ext4 imaging, SHA-512-crypt
  grub_installer.py              # EFI/BIOS GRUB installation
  raw_writer.py                  # raw partition/disk writes (file + Windows)
  install_engine.py              # preflight → partition → extract → image → write → GRUB → verify
src/gui/wizard.py                # 7-step wizard (sidebar layout, queued worker updates)
tests/                           # pytest suite — logic tested with fakes at every destructive seam
docs/                            # release process + archived design docs
.github/workflows/ci.yml         # CI (lint + tests on Linux & Windows) and release publishing
```

## License

MIT — see [LICENSE](LICENSE).
