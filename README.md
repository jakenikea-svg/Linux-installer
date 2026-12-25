# Linux OS Installer

**Installs Linux from an ISO directly onto a drive** — USB stick, external HDD/SSD, SD card. It extracts the OS, builds a real ext4 filesystem, writes it to the target's root partition, and installs GRUB — like a proper OS installer, not a bootable-USB maker.

> ⚠️ **Erase mode wipes the target disk completely.** Your system disk is detected and locked out of the target list in erase mode, but double-check the drive you select. **Dual-boot mode** instead shrinks your Windows partition on the system disk — Windows files stay intact, but back up anything you care about first either way.

## How it works

| Step | What happens |
|------|--------------|
| 1 | Preflight checks (admin rights, 7-Zip, `mkfs.ext4`/WSL2, space, mode-aware target checks) — nothing destructive happens before these pass |
| 2 | Erase mode: the target is partitioned with diskpart — EFI (FAT32) + Linux root (Hybrid adds a BIOS-boot partition). Dual-boot mode: the Windows partition on the system disk is shrunk and a Linux partition is created in the freed space, sharing the existing EFI system partition |
| 3 | The ISO's squashfs root filesystem is extracted into a staging tree, kernel + initrd are paired and copied to `/boot` |
| 4 | System config is generated against a fresh root UUID: fstab, hostname, timezone, keyboard, network, swapfile, first-boot user script |
| 5 | An ext4 image of the staging tree is built (`mkfs.ext4`) and written raw to the root partition |
| 6 | GRUB is installed **after** extraction: EFI binary + modules on the ESP, `grub.cfg` pointing at `root=UUID=…`; in BIOS modes the real boot code (`boot.img`/`core.img`) is written to the disk |
| 7 | The result is verified (bootloader present, config references the installed UUID, kernel present). **Verification failure = failed install** — the wizard never reports success for an unbootable drive |

## Supported ISOs

Squashfs-based live images on x86_64:

- **Ubuntu family** (casper: Ubuntu, Mint, Pop!_OS, Zorin, Elementary…)
- **Debian-live family** (Debian, Kali, MX…)
- **Archiso** (Arch, Manjaro)
- **Fedora live** (`LiveOS/squashfs.img` wrapping an ext4 `rootfs.img`; the nested image is unwrapped automatically)
- **openSUSE-style live** (`boot/<arch>/root` squashfs) and other layouts found by a generic squashfs search

ISOs **without** a squashfs rootfs (installer-only images such as netinst/DVD installers) fail with a clear "unsupported" message instead of a fake success. That constraint is deliberate — copying live-media files to a partition does not produce an installed system.

### Install modes

- **Erase whole disk** (default): the target drive is wiped and repartitioned (EFI + Linux root). The Windows system disk is locked out and can never be selected in this mode.
- **Install alongside Windows (dual-boot)**: on a UEFI/GPT system disk, the Windows partition shrinks by an amount you choose (8 GB minimum; Windows always keeps at least 16 GB) and Linux is installed into the freed space on the shared EFI partition. GRUB gets a "Windows Boot Manager" menu entry; `\EFI\Microsoft` is never modified. BIOS/MBR dual-boot is refused with an explanation — use erase mode with a separate drive for legacy machines.

## Requirements

- **Windows 10/11** (the packaged .exe targets Windows; partitioning uses diskpart), run elevated — the built .exe requests admin via its UAC manifest
- **7-Zip** — https://7-zip.org
- **`mkfs.ext4`** — on Windows via **WSL2**: install WSL2 (`wsl --install`), then inside it `sudo apt install e2fsprogs`. On Linux, install `e2fsprogs` directly
- A target drive of **8 GB or more** (the extracted system is much larger than the ISO)
- Python 3.10+ only if you run/build from source

## Getting the .exe

### GitHub Actions (easiest)

1. Open the **Actions** tab of this repository and wait for the latest run of *CI + Build Windows .exe* to go green (it runs lint + tests first, then builds).
2. Open the run and download the **`LinuxOSInstaller-exe`** artifact — that's `LinuxOSInstaller.exe`.

### Build it yourself (Windows)

```cmd
pip install -r requirements-build.txt
python build.py --onefile
:: Output: dist\LinuxOSInstaller.exe
```

Optional but recommended: generate bundled GRUB assets on a Linux machine first (`python setup_grub_assets.py`, needs `grub-efi-amd64-bin` + `grub-pc-bin`). Without them, the installer falls back to each ISO's own GRUB binaries, and BIOS-only mode is unavailable.

## Usage

### GUI

Run the .exe (it requests elevation), then follow the wizard: ISO → install mode + target drive → boot mode + hostname/username/password/timezone → confirm → install. The log can be saved from the install screen for bug reports. On the disk step, choose **Erase whole disk** (system disk locked) or **Install alongside Windows** (system disk unlocked, pick the Linux size in GB).

### CLI

```cmd
python main.py --check
python main.py --cli --iso ubuntu-24.04.iso --disk 1 --boot-mode hybrid ^
    --hostname box1 --username alice --timezone Europe/London ^
    --password-env INSTALLER_PW --assume-yes
python main.py --cli --dry-run --iso ubuntu-24.04.iso --disk 1 --password-env INSTALLER_PW
:: Dual-boot alongside Windows (system disk index from --check/listings; UEFI/GPT):
python main.py --cli --alongside-windows --linux-size-gb 32 --iso fedora.iso --disk 0 ^
    --hostname box1 --username alice --password-env INSTALLER_PW --assume-yes
```

Exit codes: `0` success · `1` install/dependency failure · `2` usage/validation error. `--disk` refers to the Windows disk index printed by the CLI; the system disk is refused unless `--alongside-windows` is given (which also forces UEFI boot mode). Prefer `--password-env` over `--password` (shell history).

## Boot modes & Secure Boot

- **Hybrid** (recommended): GPT with both EFI and BIOS-boot partitions.
- **UEFI**: GPT, EFI only.
- **BIOS**: MBR. Requires bundled BIOS GRUB assets (`setup_grub_assets.py`) — the installer checks this *before* partitioning and refuses BIOS mode without them.

Secure Boot: when the ISO ships a signed shim, it is used. A bundled unsigned GRUB may require Secure Boot to be disabled — if the drive doesn't appear in the boot menu, check that first.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| "7-Zip is required but was not found" | Install 7-Zip, then restart the app |
| "mkfs.ext4 not found" | `sudo apt install e2fsprogs` (Linux), or install WSL2 + e2fsprogs (Windows) |
| Disk shows "index ?" / not selectable | Its Windows disk index couldn't be determined (WMI missing). Run `pip install WMI` from source, or use the .exe |
| Drive won't boot, Secure Boot on | Try a shim-providing ISO or disable Secure Boot for the unsigned bundled GRUB |
| Something else failed | Save the installation log from the wizard and open an issue with it |

## Known limitations

- Partitioning is Windows-only (diskpart). Running from source on Linux is supported for development/testing of the filesystem/GRUB stages, not for partitioning real disks.
- The Windows raw-write paths are isolated behind testable seams but are **not** exercised against real hardware in CI — first real-hardware reports are welcome.
- Only squashfs-based live ISOs are supported (see above); installer-only images without a squashfs rootfs are refused.
- Dual-boot mode is UEFI/GPT only and shares the Windows EFI System Partition; it is not exercised against real hardware in CI (the diskpart/ESP paths are fake-tested) — back up before using it, and verify Windows still boots afterwards.

## Development

```bash
pip install -e ".[dev]"   # or: pip install pytest ruff psutil ttkbootstrap
ruff check .
python -m pytest -q
```

Project layout:

```
main.py                     # entry point (--check / --cli / GUI), exit codes
build.py                    # single-source PyInstaller build
setup_grub_assets.py        # generate bundled GRUB binaries (Linux)
src/core/
  validation.py             # hostname/username/password/timezone rules
  tools.py                  # 7-Zip / mkfs.ext4 / WSL discovery
  disk_manager.py           # disk detection (system-disk lockout), diskpart scripts
  iso_handler.py            # ISO validation & analysis
  filesystem.py             # staging assembly, config generation, ext4 imaging
  grub_installer.py         # EFI/BIOS GRUB installation
  raw_writer.py             # raw partition/disk writes (file + Windows)
  install_engine.py         # preflight → partition → extract → image → write → GRUB → verify
src/gui/wizard.py           # 7-step wizard (sidebar layout, queued worker updates)
tests/                      # pytest suite — logic tested with fakes at every destructive seam
```

## License

MIT — see [LICENSE](LICENSE).
