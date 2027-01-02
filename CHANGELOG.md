# Changelog

## [Unreleased]

### Safety

- System-disk detection now fails closed: when the Windows system disk
  cannot be positively identified, all disks are locked (`unknown_is_locked=True`)
  instead of leaving them selectable.
- `_system_disk_index` now prioritizes the disk hosting the Windows system
  volume (via `Win32_LogicalDiskToPartition`) over boot/EFI partition flags,
  because boot files and the Windows volume can live on different disks.

## 2.1.0 — 2026-12-27

### Fixes

- Password hashing no longer uses the deprecated `crypt` module (removed
  in Python 3.13): SHA-512-crypt is now computed in pure Python,
  byte-for-byte identical to glibc/libxcrypt (verified against the
  sha512crypt spec vectors and the system `crypt`). The openssl fallback
  is gone — no external tool is needed.

### Repository

- Tree tidied: the GRUB asset generator moved to
  `scripts/setup_grub_assets.py`; `requirements.txt` /
  `requirements-build.txt` removed — dependencies are single-sourced in
  `pyproject.toml` extras (`dev`, `build`).
- CI + release combined in `.github/workflows/ci.yml`: every green build
  of `main` publishes a versioned GitHub Release
  (`LinuxOSInstaller.exe` + auto-generated source archives, created when
  the version in `src/__init__.py` is new) and refreshes the rolling
  `latest` release; pushing a `v*` tag publishes that tag. Version bumped
  to 2.1.0; see [docs/RELEASE.md](docs/RELEASE.md).

### Safety / correctness

- System-disk detection no longer fails open: it also accepts the GPT
  system partition and the `%SystemDrive%` association, and locks **all**
  drives fail-closed when the system disk cannot be positively
  identified.
- The rootfs is assembled and size-checked **before** partitioning, and
  preflight now rejects unsupported (non-squashfs) ISO layouts and
  non-x86_64 architectures up front — a bad image no longer costs you an
  erased disk.
- The selected target drive is re-matched by serial immediately before
  partitioning; swapped/changed drives abort the install.
- WSL `mkfs.ext4` availability is probed inside the distro instead of
  merely finding `wsl.exe`.
- Verification now reads the target back: ext4 superblock magic + UUID,
  MBR signature, installed `core.img` bytes. Hybrid installs whose BIOS
  path failed are failures, not warnings.
- BIOS `boot.img`/`core.img` are patched for the actual embedding offset
  (`grub-bios-setup` semantics: kernel-sector pointer + core blocklist),
  and generated `core.img` embeds a search-by-file early config.
- First-boot no longer bakes the plaintext password into the image
  (SHA-512-crypt hash, `0600`, trap-deleted); the requested password is
  now set even when a live account already exists. Machine-id is reset
  and pre-generated SSH host keys are removed; `/boot/efi` is created.
- Config generation refuses to write through symlinks planted in the
  staging tree; swapfile/kernel destinations are unlink-guarded.
- On Windows the squashfs is extracted with WSL `unsquashfs` when
  available, preserving POSIX symlinks/permissions host 7-Zip-on-NTFS
  would mangle. Old 7-Zip (< 25.01) produces a warning.
- Windows raw writers: full Win32 prototypes, checked `FlushFileBuffers`,
  volume locking, short-stream detection; cancellable subprocesses for
  extraction/mkfs (Cancel now actually stops them).

### GUI / CLI / DX

- Async ISO/disk workers always report back (generation-tagged, stale
  results ignored); queue polling survives handler exceptions; closing
  during install waits for the cancelled step to stop.
- Save-log is available on the Done screen (with a diagnostics header);
  a rotating log file is configured (`%LOCALAPPDATA%\LinuxOSInstaller\`
  or `~/.local/state/linux-installer/`).
- Settings fields show inline validation errors; internal disks get an
  extra warning.
- CLI flags without `--cli` are refused with exit 2 instead of silently
  launching the GUI; EOF on prompts exits 2 instead of a traceback.
- Version single-sourced in `src/__init__.py`; Ruff `BLE` enabled.
- CI: Windows test job, GRUB-assets job feeding the Windows build
  (`--require-grub-assets` gate), exe `--version` smoke test, loud
  failure if `xvfb-run` is unavailable; Dependabot enabled.
