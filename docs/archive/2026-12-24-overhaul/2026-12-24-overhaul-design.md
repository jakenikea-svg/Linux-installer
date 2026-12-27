# Linux Installer Overhaul — Design

Date: 2026-12-24 · Branch: `arena/36a744fa-linux-installer`
Input: the review in this conversation (critical findings #1–#17) and the
Superpowers skills `brainstorming`, `writing-plans`, `test-driven-development`,
`executing-plans`, `verification-before-completion`.

## Intent

Turn a script that *claimed* to install Linux but produced unbootable media
(and could wipe the host's Disk 0) into a tool whose success means the target
actually boots: real ext4 root, real UUIDs in fstab/GRUB, GRUB written after
extraction, system disk unselectable, failures loud, everything below the
destructive layer covered by tests.

## Approaches considered

1. **Patch in place** — fix NTFS→ext4, labels, ordering piecemeal. Rejected:
   the pipeline shape itself is wrong (extract-to-NTFS, temp-then-hope,
   guess-letters), so patches would preserve the failure modes.
2. **Staging-tree + ext4 image + raw write (chosen)** — assemble the installed
   system in a POSIX staging directory, generate all config against a
   generated root UUID, build an ext4 image with `mkfs.ext4 -d`, write it raw
   to the root partition, then install GRUB (EFI files to the ESP; BIOS
   boot.img/core.img via raw sector writes). Tools (`mkfs.ext4` native or via
   WSL2, 7-Zip) are preflight-checked *before* partitioning.
3. **Live-copy only (Ventoy-style)** — boot the ISO contents loopback-style.
   Rejected: user asked for a real install ("from the UI up to the way it
   works"), and that is a different product.

## Chosen architecture

- `src/core/validation.py` (new) — hostname/username/password/timezone rules,
  shared by GUI, CLI, engine. Password mandatory; never defaulted.
- `src/core/tools.py` (new) — single home for `7z`/`mkfs.ext4`/WSL discovery
  and Windows→WSL path translation. Removes the two divergent `_find_7z`s.
- `src/core/disk_manager.py` — `DiskDevice.index: Optional[int]`,
  `is_system` flag; WMI detector marks the boot disk; fallback never invents
  index 0. Diskpart scripts: EFI=FAT32, root=raw unformatted (no NTFS),
  BIOS-boot GUID partition for hybrid, MBR `active` for BIOS; auto-assigned
  letters (no hardcoded `S:`). `run_diskpart`: no `shell=True`, unique temp
  file, cleanup in `finally`.
- `src/core/raw_writer.py` (new) — `write_at()` protocol with file, Windows
  volume (`\\.\X:`) and Windows physical-disk implementations; chunked
  streaming with progress + cancellation. File implementation makes the
  writer testable on any OS.
- `src/core/filesystem.py` — staging assembly: ISO → temp extract → squashfs
  → staging rootfs (unsupported layouts fail explicitly). Paired
  kernel/initrd selection. Config generation with real UUIDs, swapfile,
  timezone/keyboard applied, NM connection `0600`, `resolv.conf` symlink
  only when systemd-resolved exists. First-boot script `shlex.quote`s every
  interpolated value and deletes itself. `create_ext4_image()` via native
  mkfs.ext4 or WSL2.
- `src/core/grub_installer.py` — assets resolved via `_MEIPASS`/exe dir/repo;
  EFI binary located from assets or the extracted system (incl. shim);
  missing binary = failure. `grub.cfg` boots `root=UUID=<generated>`.
  BIOS: writes `boot.img[0:446]` at sector 0 and `core.img` at the BIOS
  boot offset (sector 1 on MBR); missing assets = failure for BIOS mode.
- `src/core/install_engine.py` — dependency-injected seams (partitioner, fs
  installer, grub factory, writer factory, detector) for tests; order:
  validate/preflight → partition → identify ESP/root letters by disk
  association → extract → kernel → config → grub.cfg-in-image → swapfile →
  ext4 image → raw write → EFI GRUB → BIOS GRUB → verify (failure = failed
  install). Cancellation checked between phases and inside writers/copies.
  `logging` alongside callbacks.
- `src/gui/wizard.py` — sidebar layout, queued thread→UI updates (no Tk calls
  from workers), async ISO analysis/disk refresh, system disks shown locked
  and unselectable, masked password + confirm with inline validation,
  working Cancel, saveable log, close-guard during install.
- `main.py` — `--check` exits non-zero on missing tools and reports tool
  status; `--cli` takes `--iso/--disk/--boot-mode/--hostname/--username/
  --password-env/--timezone/--assume-yes` (interactive prompting as fallback,
  validated loops, no `int()` crashes); `main(argv) -> int` for tests.
- `build.py` / CI — one build definition (`build.py --onefile`), correct
  `--add-data` separator per platform, `--collect-all ttkbootstrap`,
  hidden `wmi`, `--uac-admin`; GitHub workflow gains a lint+test job and a
  `permissions: contents: read` block. `pyproject.toml` (deps incl.
  `WMI; sys_platform=="win32"`, pytest/ruff config), slim `requirements.txt`,
  `requirements-build.txt`, `.gitignore`, MIT `LICENSE`, honest README
  (squashfs live distros, x86_64, >=8 GB recommended, WSL2/e2fsprogs
  requirement, Secure Boot caveat). Stray `src/core/Hdh` removed;
  `setup_grub_assets.py` fixed to fail loudly and produce i386-pc
  `boot.img`/`core.img`.

## Non-goals

- No live testing against real/fused Windows hardware in this sandbox: the
  Windows raw-write and diskpart paths are isolated behind seams and unit
  tested with file fakes; they remain the riskiest untested surface.
- Anaconda/Arch-installer (non-squashfs) ISOs return "unsupported" instead
  of the old fake success; full support is future work.
- Secure Boot: shim is copied when the extracted system provides one;
  unsigned bundled GRUB may still require Secure Boot off — documented.

## Constraints

- Python >=3.10, tkinter/ttkbootstrap GUI (PyInstaller .exe remains the
  Windows deliverable), destructive operations only after preflight.
